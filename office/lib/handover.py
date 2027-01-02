"""申请权限、执行、通知和岗位交还；状态由 Core 的事务持有。"""
import hashlib
import json
import os
import re
import sqlite3
import stat
from itertools import groupby
from pathlib import Path

import storage
from delivery import due
from lib import host_discovery, shared_tools, work_flow, work_result
from lib.fields import BOOL, fields, one_of


class HandoverOperations:
    """申请从提交、核对、审批到执行和撤回，以及岗位交还（在 Core 的显式契约上）。"""

    #: Every kind of request, with what its `params` may hold. A project takes what `_project_insert` takes.
    _REQUEST_KINDS = {
        "holder": {"target_session_ref"}, "manager": {"manager"}, "project": None, "project_archive": {"archived"},
        "project_parent": {"parent_project_ref"},
        "deactivate": set(), "retire": {"cancel_work"}, "unbind": {"target_generation"}, "pause": set(), "resume": set(),
        "broadcast": {"body"}, "read_mail": {"letter_ids"}, "join": {"session_ref"},
        "workspace": {"path", "project_ref", "expected_path", "remove"},
        "shared_tool": {"description", "params", "run", "service", "maintainer", "test_args", "expected_version"},
    }
    _REQUEST_TIERS = {"manager": 0, "admin": 1, "user": 2}

    def _session_facts(self, conn, session_ref, actor=None):
        """受控登记的会话事实（凭据关联用）：只认 `bindings` 里同 `host_session_ref` 的
        active 行；多个登记代次/实例不一致 ⇒ None（不可核，不按最近活动挑一个）。"""
        rows = conn.execute(
            "SELECT binding_id, actor, generation, instance FROM bindings b WHERE host_session_ref=? AND state='active'"
            " AND revoked_at IS NULL AND (? IS NULL OR actor=?)"
            " AND NOT EXISTS (SELECT 1 FROM position_holders p WHERE p.position=b.actor) ORDER BY binding_id",
            (session_ref, actor, actor)).fetchall()
        if not rows:
            return None
        pairs = {(r["binding_id"], r["actor"], r["generation"], r["instance"]) for r in rows}
        if len(pairs) > 1:
            return None                     # 同一会话两套凭据 ⇒ 不可核，不猜
        binding, actor, gen, inst = pairs.pop()
        return {"binding_id": binding, "generation": gen, "instance": inst, "sessions": [session_ref]}

    def _holder_bind_target(self, conn, to_ref, rparams=None, now_ts=None):
        """解析 holder 交接的目标会话：申请里已有 `target_session_ref` ⇒ 只重核那一个
        （代次/实例对不上 ⇒ `target_session_changed`，绝不悄悄换新会话）；`to_ref` 是人时翻他
        **唯一**的受控活会话（0 个 ⇒ no_live_session；多个 ⇒ ambiguous_session）。
        不按最近活动/心跳挑，不自动升级给上级。"""
        recorded = (rparams or {}).get("target_session_ref")
        if recorded:
            target = to_ref.strip().lstrip("@")
            person = target if target != recorded and not self._is_position_address(conn, target) else None
            facts = self._session_facts(conn, recorded, person)
            if facts is None:
                raise self.CoreError("stale",
                                     f"原申请的目标会话 {recorded!r} 已不可核（换代/撤权）：请重新提交申请",
                                     en=f"The request's target session {recorded!r} is no longer verifiable; submit a new request",
                                     reason_code="target_session_changed")
            want_g = (rparams or {}).get("target_generation")
            want_i = (rparams or {}).get("target_instance")
            want_b = (rparams or {}).get("target_binding_id")
            if (want_b is not None and want_b != facts["binding_id"]) or \
                    (want_g is not None and want_g != facts["generation"]) or \
                    (want_i is not None and want_i != facts["instance"]):
                raise self.CoreError("stale",
                                     "原申请的目标会话代次/实例已变化：不按新会话顶替，请重新提交申请",
                                     en="The request's target session generation/instance changed; refusing to substitute another session",
                                     reason_code="target_session_changed")
            if target != recorded and not conn.execute(
                    "SELECT 1 FROM bindings WHERE host_session_ref=? AND actor=? AND state='active' AND revoked_at IS NULL",
                    (recorded, target)).fetchone():
                raise self.CoreError("invalid_request", "目标会话不属于该接任人",
                                     en="The selected session does not belong to the proposed successor",
                                     reason_code="target_session_mismatch")
            return {"session_ref": recorded, **facts}
        ref = (to_ref or "").strip().lstrip("@")
        if self._is_position_address(conn, ref):
            raise self.CoreError("invalid_request",
                                 f"@{ref} 现在没有人在岗，或那个会话不在线。target 换成在线的人或 @岗位。",
                                 en=f"Nobody holds @{ref} now, or that session is offline. Set target to someone online, or a position that somebody holds.",
                                 reason_code="holder_target_is_position")
        if not self._is_registered_principal(ref, conn):
            raise self.CoreError("not_found", f"交接目标 {ref!r} 不是已登记主体", en=f"Handover target {ref!r} is not a registered principal",
                                 reason_code="unknown_person")
        rows = conn.execute(
            "SELECT DISTINCT host_session_ref FROM bindings WHERE actor=? AND state='active'"
            " AND revoked_at IS NULL AND host_session_ref IS NOT NULL AND host_session_ref<>''"
            " ORDER BY host_session_ref", (ref,)).fetchall()
        sessions = [r[0] for r in rows]
        if not sessions:
            raise self.CoreError("conflict",
                                 f"{ref!r} 此刻没有受控活会话：请按宿主报到流程取得受信会话引用后重提（申请保持待批）；"
                                 "或由受控入口用 target_session_ref 指定",
                                 en=f"{ref!r} has no controlled live session; obtain a trusted session ref via the host report-in flow and retry, or name target_session_ref from a controlled entry",
                                 reason_code="no_live_session")
        if len(sessions) > 1:
            raise self.CoreError("conflict",
                                 f"{ref!r} 有多个受控活会话：{sessions}；请用 target_session_ref 明确目标",
                                 en=f"{ref!r} has several controlled live sessions: {sessions}; name the target with target_session_ref",
                                 reason_code="ambiguous_session", sessions=sessions)
        facts = self._session_facts(conn, sessions[0], ref)
        if facts is None:
            raise self.CoreError("conflict",
                                 f"{ref!r} 的会话 {sessions[0]!r} 凭据不可核（登记冲突）",
                                 en=f"The session {sessions[0]!r} of {ref!r} has unverifiable credentials",
                                 reason_code="session_credentials_ambiguous")
        return {"session_ref": sessions[0], **facts}

    @classmethod
    def _request_person(cls, conn, actor):
        if not cls._is_position_address(conn, actor):
            return actor
        row = conn.execute(
            "SELECT p.holder FROM position_holders p JOIN bindings b ON b.binding_id=p.position"
            " JOIN bindings h ON h.actor=p.holder AND h.host_session_ref=b.host_session_ref"
            " AND h.state='active' AND h.revoked_at IS NULL"
            " WHERE p.position=? AND b.state='active' AND b.revoked_at IS NULL"
            " AND b.host_session_ref IS NOT NULL AND b.host_session_ref<>''", (actor,)).fetchone()
        return row[0] if row else None

    def _request_operator(self, conn, actor):
        person = self._request_person(conn, actor)
        if person is None:
            raise self.CoreError("unauthorized_attempt", "无法核实岗位会话的经办人", en="Cannot verify the person operating this position session", reason_code="operator_unverifiable")
        return person

    def _request_is_own(self, conn, actor, applicant, person=None):
        current = self._request_person(conn, actor)
        if person:
            return bool(current and current == person)
        if self._is_position_address(conn, applicant):
            return actor == applicant or bool(current and current == self._request_person(conn, applicant))
        return current == applicant

    def _request_user(self):
        """用户 = 服务端 `config.panel.operator`（老板的个人主体，也是老板信箱的名字）；没配置 ⇒ None。"""
        panel = self._config().get("panel")
        op = panel.get("operator") if isinstance(panel, dict) else None
        return op.strip() if isinstance(op, str) and op.strip() else None

    def _approval_authority(self, conn):
        row = conn.execute("SELECT v FROM meta WHERE k='admin_approval_enabled'").fetchone()
        operator = self._request_user()
        admins = {}
        for position in sorted(self._governance_positions()):
            if self._is_position_address(conn, position):
                holder = self._request_person(conn, position)
                if holder and holder != operator:
                    admins[position] = holder
        enabled = bool(admins) and (row is None or row[0] == "true")
        return operator, enabled, admins

    def _admin_approval(self, conn):
        _, enabled, admins = self._approval_authority(conn)
        status = {"enabled": enabled, "available": bool(admins)}
        if admins:
            status["position"] = "office.admin" if "office.admin" in admins else next(iter(admins))
        return status

    @fields(enabled=BOOL)
    def request_admin_set(self, actor, *, enabled, act_key, now_ts=None):
        self._check_actor(actor)
        with self._txn() as conn:
            if actor != self._request_user():
                raise self.CoreError("forbidden", "只有老板可以设置管理员审批", en="Only the Boss can set admin approval")

            def act():
                _, was_enabled, admins = self._approval_authority(conn)
                if enabled and not admins:
                    raise self.CoreError("conflict", "请先为管理员岗位指定已登记的会话",
                                         en="Assign a registered session to the admin position first",
                                         reason_code="no_admin_session")
                before = self._pending_approval_routes(conn) if enabled != was_enabled else ()
                conn.execute("INSERT INTO meta(k,v) VALUES('admin_approval_enabled',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                             ("true" if enabled else "false",))
                self._reroute_pending_approvals(conn, before, now_ts)
                return {"ok": True, **self._admin_approval(conn)}

            return self.storage.once(conn, actor, "request.admin_set", act_key, {"enabled": enabled}, now_ts, act)

    def _request_item(self, conn, kind, position, rparams):
        """这条申请批的是什么 `(名称, 项目|None, 严格)`：一条申请只归一个人批。
        项目 = 归哪个项目的经理批：项目里面的事归它自己，项目本身的事（建、归档、换上级、谁来管）归它上面那个。
        没有就是组织层面的事（管理员批，拿不准交上一级）；
        严格 = 只有用户能批（给已有的经理岗、组织岗任命接任人；撤岗和新建岗位不算）。
        岗位归属项目只看 Core 的统一判定 `_position_management_project`，这里不另写一份。"""
        if kind == "read_mail":
            roles = ([position] if self._is_position_address(conn, position)
                     else self._positions_of(conn, position))
            projects = {self._position_management_project(conn, role) for role in roles}
            project, = projects if len(projects) == 1 else (None,)
            return kind, project, False
        if kind == "workspace":
            return kind, self._workspace_project(conn, position, rparams), False
        if kind == "project":
            return kind, self._new_project_over(conn, rparams), False
        if kind == "project_archive":
            return kind, self._project_over(conn, position), False
        if kind == "project_parent":
            parent = rparams["parent_project_ref"]
            return kind, parent and self._project_over(conn, position, parent), False
        if kind == "manager":
            return kind, self._project_over(conn, self._position_project(conn, position)), False
        if kind not in ("holder", "retire"):
            return kind, None, kind == "broadcast"
        create = rparams.get("create") or {}
        spec = create.get("position") or {}
        project = self._position_management_project(conn, position, project_ref=spec.get("project_ref"))
        strict = kind == "holder" and (position in self._governance_positions() or (project is None
                  and self._is_position_address(conn, position)))
        if create.get("project"):
            return "project", self._new_project_over(conn, create["project"]), strict
        if spec.get("manager"):
            return "manager", self._project_over(conn, spec.get("project_ref")), strict
        return "position", project, strict

    def _new_project_over(self, conn, fields):
        """Whose managers may set this one up under theirs: the project it goes under, or, when it asks for a folder that
        one has not got, the nearest above that is also over every project using it."""
        parent = fields.get("parent_project_ref")
        has = {ref for (ref,) in conn.execute("SELECT ref FROM project_refs WHERE project_ref=? AND kind='workspace'", (parent,))}
        users = {user for ref in fields.get("workspace_refs") or () if ref not in has for user in self._folder_users(conn, ref)} if parent else ()
        return parent and self._nearest_over(conn, (parent, *self._projects_above(conn, parent)), users)

    def _folder_users(self, conn, ref, path=None):
        """The projects this folder concerns: those that list it, or whose folder is it, holds it or lies in it."""
        from lib import resource
        path = path or storage.read_workspace_map(self.home, conn).get(ref)
        return {user for user, name, root in self._resource_workspaces(conn)
                if name == ref or path and root is not None and (
                    resource._inside(root, Path(path)) or resource._inside(Path(path), root))}

    def _item_power(self, conn, actor, item, authority):
        """actor 凭什么能批：`manager`（本项目的经理）/ `admin`（管理员）/ `user`（用户）/ None。"""
        kind, project, strict = item
        user, enabled, admins = authority
        if actor == user:
            return "user"
        if strict:
            return None
        if project and self._can_manage_project(conn, actor, project):
            return "manager"
        if project and kind == "read_mail":
            return None
        return "admin" if enabled and (actor in admins or actor in admins.values()) else None

    def _request_power(self, conn, actor, row, authority):
        self._request_hard_refusal(conn, actor, row["kind"], row["to_ref"], request_ref=row["request_ref"])
        item = self._request_item(conn, row["kind"], row["position"], json.loads(row["params_json"]))
        return self._item_power(conn, actor, item, authority)

    def request_create(self, actor, *, kind, reason, target=None, position=None, params=None,
                       quotes=None, create=None, act_key, now_ts=None):
        """有权当场执行，否则待批；每项审批、版本和重试都保存在同一申请。"""
        self._check_actor(actor)
        if kind not in self._REQUEST_KINDS:
            raise self.CoreError("invalid_request", "kind 只能是 %s" % " / ".join(self._REQUEST_KINDS),
                                 en="kind must be one of %s" % list(self._REQUEST_KINDS), field="kind")
        appoint_self = kind == "holder" and target is None
        if target is None and kind == "deactivate":
            target = actor
        elif target is None and kind in ("unbind", "pause", "resume"):
            target = (self._pending_ctx_ctx() or {}).get("binding_id")
        unnamed = target is None and kind == "project"                       # Nobody has to think up an address: it goes by the project's name.
        if unnamed:
            target = re.sub(r"[\s/\\@]+", "-", str((params if isinstance(params, dict) else {}).get("name") or "project").strip()).lower() + ".manager"
        target = (actor if appoint_self else
                  ((target if isinstance(target, str) else "") or (position if kind == "retire" else "") or "").strip())
        target = target.removeprefix("@") if kind in ("retire", "read_mail", "project", "manager", "pause", "resume") else target
        if not target:
            raise self.CoreError("invalid_request", "target 必填", en="target is required", field="target")
        reason = reason.strip() if isinstance(reason, str) else ""
        if not reason:
            raise self.CoreError("invalid_request", "reason 必填：批准的人要知道为什么",
                                 en="reason is required", field="reason")
        for field, value in (("params", params), ("create", create)):
            if value is not None and not isinstance(value, dict):
                raise self.CoreError("invalid_request", f"{field} 必须是对象",
                                     en=f"{field} must be an object", field=field)
        if create and kind != "holder":
            raise self.CoreError("invalid_request", "create 仅用于岗位申请",
                                 en="create is only for an appointment request", field="create")
        if create:
            spec, project = create.get("position", {}), create.get("project")
            if not isinstance(spec, dict) or (project is not None and not isinstance(project, dict)):
                raise self.CoreError("invalid_request", "create.position 和 create.project 须为对象",
                                     en="create.position and create.project must be objects", field="create")
            for name, got, known in (("create", create, ("position", "project")),
                                     ("create.position", spec, ("project_ref", "manager", "duties", "reports_to")),
                                     ("create.project", project or {}, ("name", "owner_ref", "workspace_refs", "description", "visibility", "parent_project_ref"))):
                unknown = sorted(got.keys() - set(known))
                if unknown:
                    hint = ('经理岗写成 {position:{project_ref:"prj-2", manager:true}}。', 'For a manager position: {position:{project_ref:"prj-2", manager:true}}.')
                    hint = hint if "manager" in unknown else ("", "")
                    raise self.CoreError("invalid_request", "%s 里没有这些字段：%s。可填：%s。%s" % (name, "、".join(unknown), "、".join(known), hint[0]),
                                         en=("%s has no field %s. It takes %s. %s" % (name, ", ".join(unknown), ", ".join(known), hint[1])).strip(),
                                         field=name, unknown=unknown)
            project_ref = spec.get("project_ref")
            if (not project and "project_ref" not in spec) or (
                    project_ref is not None and (not isinstance(project_ref, str) or not project_ref.strip())):
                raise self.CoreError("invalid_request", "请用 office_lookup 查项目编号并填 project_ref；组织岗位明确填 null",
                                     en="Use office_lookup for the project reference, or set project_ref to null for an organization position",
                                     field="create.position.project_ref")
        rparams = dict(params or {})
        holder = rparams.pop("holder", None) if kind == "project" else None
        if holder is not None and not (isinstance(holder, str) and holder.strip()):
            raise self.CoreError("invalid_request", "holder 写谁来当经理：信箱或 @岗位", en="holder is who is to be the manager: a mailbox or an @position", field="holder")
        if kind == "project":
            self._validate_payload(self._project_insert, rparams, skip_first=2, satisfied=("owner_ref",))
            if "owner_ref" in rparams or "now_ts" in rparams:
                raise self.CoreError("invalid_request", "负责人由 target 指定", en="Specify the owner as target")
        else:
            unknown = sorted(rparams.keys() - self._REQUEST_KINDS[kind])
            if unknown:
                known = sorted(self._REQUEST_KINDS[kind])
                hint = ("要让一个人当某个项目的经理：kind=holder，position 写那个项目的经理岗位，target 写这个人。",
                        " To put someone in charge of a project: kind=holder, position is that project's manager position, target is the person.") if kind == "manager" else ("", "")
                raise self.CoreError("invalid_request", "kind=%s 的 params 没有这些字段：%s。可填：%s。%s" % (kind, "、".join(unknown), "、".join(known) or "无", hint[0]),
                                     en="params for kind=%s has no field %s. It takes %s.%s" % (kind, ", ".join(unknown), ", ".join(known) or "none", hint[1]),
                                     unknown=unknown)
        if "cancel_work" in rparams and type(rparams["cancel_work"]) is not bool:
            raise self.CoreError("invalid_request", "cancel_work 必须是布尔值", en="cancel_work must be a boolean",
                                 field="cancel_work")
        rparams["quotes"] = [q for q in (quotes or ()) if isinstance(q, dict)]
        if create:
            rparams["create"] = create
            if project and project_ref:
                raise self.CoreError("invalid_request", "到现有项目任职和新建项目请分两份申请",
                                     en="Joining an existing project and creating a new one need two separate requests",
                                     field="create", reason_code="two_requests")
        payload = {"kind": kind, "position": position, "target": target,
                   "params": rparams, "reason": reason, **({"holder": holder} if holder else {})}
        with self._authority_lock():
            with self._txn() as conn:
                def this_session():
                    ctx = self._pending_ctx_ctx()
                    binding = ctx and conn.execute(
                        "SELECT host_session_ref FROM bindings WHERE binding_id=?", (ctx["binding_id"],)).fetchone()
                    session = binding and binding["host_session_ref"]
                    if not session or rparams.get("target_session_ref", session) != session:
                        raise self.CoreError("invalid_request", "申请本人上岗须从当前会话提交；指定接任人请填 target",
                                             en="Apply from your current session or use target to name a successor",
                                             reason_code="self_appointment_session_required")
                    return session

                if appoint_self:
                    rparams["target_session_ref"] = this_session()
                replay, digest = self.storage.action_replay(
                    conn, actor, "request.create", act_key, payload)
                if replay is not None:
                    return replay
                if unnamed and (taken := conn.execute("SELECT position, project_ref FROM position_holders WHERE position=? COLLATE NOCASE", (target,)).fetchone()):
                    where = " (%s)" % taken[1] if taken[1] else ""
                    raise self.CoreError("conflict", "@%s 已经有了%s。同一个项目不用再建；要另建一个，target 写别的经理岗位名" % (taken[0], where),
                                         en="@%s already exists%s. If it is the same project, there is nothing more to do; for another one, name its manager position in target" % (taken[0], where),
                                         field="target", reason_code="position_exists")
                if kind == "project" and (holder or actor != self._request_user()) and not self._is_position_address(conn, target):
                    # The position that is to manage it is new as well: whoever is named, or else whoever asks, takes it up in the same request.
                    project, project_ref = {k: v for k, v in rparams.items() if k != "quotes"} | {"owner_ref": target}, None
                    create = {"position": {}, "project": project}
                    rparams = {"quotes": rparams["quotes"], "create": create, **({} if holder else {"target_session_ref": this_session()})}
                    kind, position, target = "holder", target, holder.strip() if holder else actor
                elif holder:
                    raise self.CoreError("invalid_request", "@%s 已经有了。写了 holder 时，target 不填，或写一个新的经理岗位名" % target,
                                         en="@%s already exists. With holder, leave target out or give a new manager position name" % target, field="target")
                applicant_person = self._request_operator(conn, actor)
                if kind == "holder" and "target_session_ref" not in rparams and self._is_position_address(conn, target.removeprefix("@")):
                    # "Let @x take it" means whoever holds @x now.
                    target = self._request_person(conn, target.removeprefix("@")) or target
                now = self._now(now_ts)
                pos = ""
                if kind in ("holder", "retire"):
                    if position is None:
                        raise self.CoreError("invalid_request", "position 必填：写要上任的岗位，如 @x.dev；target 写谁来当",
                                             en="position is required: the position to take up, e.g. @x.dev; target is who takes it", field="position")
                    pos = self._check_box_name(position.strip().removeprefix("@").strip()
                                         if isinstance(position, str) else position, "position")
                self._request_prepare(conn, actor, kind, pos, target, rparams, now_ts)
                personal_join = kind == "join" and not rparams.get("rejoin_actor")
                params_json = self.canonical_json(rparams)
                dup = conn.execute(
                    "SELECT request_ref, state, version FROM handover_requests WHERE applicant=? AND kind=? AND position=?"
                    " AND to_ref=? AND params_json=? AND (state='pending' OR (state='done' AND ?))",
                    (actor, kind, pos or target, target, params_json, 1 if create or personal_join else 0)).fetchone()
                # The native entry already validated the candidate; joining issues only a new personal mailbox.
                completing = personal_join and dup is not None and dup["state"] == "pending"
                if dup is not None and not completing:    # 同一个申请重复提交，只算一次
                    result = {"ok": True, "request_ref": dup["request_ref"], "state": dup["state"],
                              "kind": kind, "target": target, "version": dup["version"], "duplicate": True}
                    self.storage.record_action(conn, actor, "request.create", act_key, digest, result, now_ts)
                    return result
                if kind == "holder":
                    if create:
                        self._require_new_position(conn, pos)
                    if not create:
                        self._require_appointment_position(conn, pos)
                    elif project:
                        self._validate_payload(self._project_insert, project, skip_first=2)
                        owner = project["owner_ref"]
                        if isinstance(owner, str) and owner.strip().removeprefix("@") == pos:
                            if project_ref is not None or pos in self._governance_positions():
                                raise self.CoreError("invalid_request", "新项目的经理岗不能已属于其他项目或担任组织管理员",
                                                     en="The new project manager cannot belong to another project or be an organization administrator",
                                                     reason_code="position_project_mismatch")
                        else:
                            self._check_project_owner(conn, owner)
                        self._project_fields(conn, **{k: v for k, v in project.items() if k not in ("description", "owner_ref", "now_ts")})
                ref = dup["request_ref"] if completing else self._next_ref(conn, "handover_requests", "HR", "request_ref")
                version = dup["version"] + 1 if completing else 1
                authority = self._approval_authority(conn)
                user = authority[0]
                pausing = kind in ("pause", "resume")
                own = (kind == "deactivate" and target == actor) or (
                    pausing and self._request_person(conn, target) == actor) or ((kind == "unbind" or pausing) and conn.execute(
                    "SELECT 1 FROM bindings WHERE binding_id=? AND actor=?", (target, actor)).fetchone())
                power = "user" if personal_join or own else self._item_power(
                    conn, actor, self._request_item(conn, kind, pos or target, rparams), authority)
                execution = None
                # 管理员批管理员自己的申请不算：转用户。暂停和恢复收信除外，管理员直接开关。
                if power in ("manager", "user") or power and pausing:
                    execution = self._request_execute(conn, actor, kind, pos, target, rparams, now, now_ts,
                                                      "request-execute:%s" % ref)
                elif kind == "project":
                    self._check_project_owner(conn, target)
                    self._project_fields(conn, **{k: v for k, v in rparams.items() if k not in ("quotes", "description")})
                state = "done" if execution is not None else "pending"
                outcome = self.canonical_json({"applicant_person": applicant_person, **({"execution": execution, "by_user": actor == user} if execution else {})})
                if completing:
                    conn.execute(
                        "UPDATE handover_requests SET state=?,updated_at=?,result_json=?,"
                        " decided_by=?,decided_at=?,version=? WHERE request_ref=?",
                        (state, now, outcome, actor, now, version, ref))
                else:
                    conn.execute(
                        "INSERT INTO handover_requests(request_ref, kind, position, to_ref, params_json,"
                        " reason, applicant, state, created_at, updated_at, result_json, decided_by, decided_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (ref, kind, pos or target, target, params_json, reason,
                         actor, state, now, now, outcome,
                         actor if execution else None, now if execution else None))
                if execution is None:
                    row = self._request_row(conn, ref)
                    self._request_notify(conn, row, self._request_route(conn, row, authority)[1], now_ts)
                result = {"ok": True, "request_ref": ref, "state": state,
                          "kind": kind, "target": target, "version": version}
                if execution is not None:
                    result["executed"] = execution
                self.storage.record_action(conn, actor, "request.create", act_key, digest, result, now_ts)
                return result

    @fields(decision=one_of("approve", "refuse", "escalate"))
    def request_decide(self, actor, *, request_ref, decision, reason="", quotes=None,
                       expected_version=None, act_key, now_ts=None):
        """按现有权限、版本和事务决定申请；不能决定自己提交的申请。"""
        with self._authority_lock():
            self._check_actor(actor)
            params = {"request_ref": request_ref, "decision": decision, "reason": reason or "",
                      "expected_version": expected_version,
                      "quotes": list(quotes) if isinstance(quotes, (list, tuple)) else None}
            with self._txn() as conn:
                replay, digest = self.storage.action_replay(
                    conn, actor, "request.decide", act_key, params)
                if replay is not None:
                    return replay
                self._request_operator(conn, actor)
                row = self._request_row(conn, request_ref)
                person = json.loads(row["result_json"] or "{}").get("applicant_person")
                if self._request_is_own(conn, actor, row["applicant"], person):
                    raise self.CoreError("unauthorized_attempt",
                                          "不能决定自己的申请", en="you cannot decide your own request",
                                          request_ref=request_ref, reason_code="own_request")
                rparams = json.loads(row["params_json"] or "{}")
                result = json.loads(row["result_json"] or "{}")
                now = self._now(now_ts)
                authority = self._approval_authority(conn)
                power = self._request_power(conn, actor, row, authority)
                if row["state"] != "pending":
                    if not power:
                        self._request_pending(row, request_ref)
                    out = {"ok": True, "request_ref": request_ref, "state": row["state"], "version": row["version"],
                           "already_decided": True, "decided_by": row["decided_by"]}
                    self.storage.record_action(conn, actor, "request.decide", act_key, digest, out, now_ts)
                    return out
                if not power:
                    ask = "、".join("@" + name if name != authority[0] else name for name in self._request_route(conn, row, authority)[1])
                    raise self.CoreError("unauthorized_attempt", f"{actor!r} 批不了申请 {request_ref}，现在该由 {ask or '管理员'} 批",
                                         en=f"{actor!r} cannot decide {request_ref}; it is now up to {ask or 'the admin'}",
                                         reason_code="not_approver", ask=ask, request_ref=request_ref)
                tier, names = self._request_route(conn, row, authority)
                routed = not work_result.principals(conn, actor).isdisjoint(names)
                if not routed and (self._REQUEST_TIERS[power] < result.get("tier", 0)
                                   or not work_result.principals(conn, actor).isdisjoint(result.get("passed", ()))):
                    raise self.CoreError("conflict", "这条申请已经交给上一级",
                                         en="This request has been escalated to a higher approver",
                                         reason_code="with_higher_approver", request_ref=request_ref)
                version = row["version"]
                if expected_version is not None and (type(expected_version) is not int or expected_version != version):
                    raise self.CoreError("conflict", f"申请 {request_ref} 已更新（当前版本 {version}）",
                                         en=f"request {request_ref} has changed (current version {version})",
                                         reason_code="version_conflict", current_version=version)
                version += 1
                if decision == "escalate":
                    over, higher = self._request_route(conn, row, authority, passed=names) if routed else (None, ())
                    if not higher:
                        raise self.CoreError("conflict", "当前没有可转办的上一级审批人",
                                             en="No higher approver is available", reason_code="no_next_approver",
                                             request_ref=request_ref)
                    conn.execute("UPDATE handover_requests SET result_json=? WHERE request_ref=?",
                                 (self.canonical_json({**result, "tier": min(tier + 1, over), "passed": sorted({*result.get("passed", ()), *names})}),
                                  request_ref))
                    self._reroute_pending_approvals(conn, [(row, names)], now_ts, f"\n{self._shown_as(conn, actor)}: {reason}" if reason else "")
                    out = {"ok": True, "request_ref": request_ref, "state": "pending", "version": version,
                           "escalated_to": higher}
                    self.storage.record_action(conn, actor, "request.decide", act_key, digest, out, now_ts)
                    return out
                result.update(decision=decision, reason=reason or "", by_user=actor == authority[0])
                state = "done" if decision == "approve" else "refused"
                # Decided first, carried out second: an appointment re-reads who decides what is still
                # pending, and this request must no longer be among it.
                cur = conn.execute(
                    "UPDATE handover_requests SET state=?, decided_by=?, decided_at=?,"
                    " updated_at=?, version=? WHERE request_ref=? AND state='pending'",
                    (state, actor, now, now, version, request_ref))
                if cur.rowcount != 1:
                    raise self.CoreError("conflict", f"申请 {request_ref} 刚被别人处理",
                                         en="decided concurrently")
                if state == "done":
                    execution = self._request_execute(conn, actor, row["kind"], row["position"], row["to_ref"], rparams,
                                                      now, now_ts, "request-decide:%s" % request_ref)
                    result["execution"] = execution
                conn.execute("UPDATE handover_requests SET result_json=? WHERE request_ref=?",
                             (self.canonical_json(result), request_ref))
                # A session coming back has its old mailbox again the moment it is approved.
                applicant = state == "done" and rparams.get("rejoin_actor") or row["applicant"]
                if state != "done" or row["kind"] != "shared_tool":      # That one hears once it was tried.
                    self._request_letter(conn, applicant, request_ref, "done" if state == "done" else "refused",
                                         now_ts, by=actor, reason=reason or "-")
                out = {"ok": True, "request_ref": request_ref, "state": state, "version": version}
                if state == "done":
                    out.update(executed=execution)
                self.storage.record_action(conn, actor, "request.decide", act_key, digest, out, now_ts)
                return out

    def request_withdraw(self, actor, *, request_ref, act_key, now_ts=None):
        """申请人收回自己的待批申请。只有 pending 可收。"""
        self._check_actor(actor)
        params = {"request_ref": request_ref}
        with self._txn() as conn:
            def act():
                row = self._request_row(conn, request_ref)
                if row["applicant"] != actor:
                    raise self.CoreError("unauthorized_attempt",
                                         "只有申请人可以收回自己的申请",
                                         en="only the applicant may withdraw their own request",
                                         request_ref=request_ref, reason_code="not_applicant")
                self._request_pending(row, request_ref)
                now = self._now(now_ts)
                conn.execute(
                    "UPDATE handover_requests SET state='withdrawn', decided_by=?, decided_at=?,"
                    " updated_at=? WHERE request_ref=? AND state='pending'",
                    (actor, now, now, request_ref))
                return {"ok": True, "request_ref": request_ref, "state": "withdrawn"}

            return self.storage.once(conn, actor, "request.withdraw", act_key, params, now_ts, act)

    def request_revoke(self, actor, *, request_ref, act_key, now_ts=None):
        """撤销已批的读信权限，保留原审批人、审批时间和获批范围。"""
        self._check_actor(actor)
        with self._txn() as conn:
            def act():
                row = self._request_row(conn, request_ref)
                if actor not in (row["decided_by"], self._request_user()):
                    raise self.CoreError("unauthorized_attempt", "只有原审批人或老板可以撤销读信批准",
                                         en="Only the original approver or the user may revoke mail approval",
                                         reason_code="not_approver", request_ref=request_ref)
                if row["kind"] != "read_mail" or row["state"] != "done":
                    raise self.CoreError("conflict", "这条申请没有可撤销的读信批准",
                                         en="This request has no mail approval to revoke", request_ref=request_ref)
                conn.execute("UPDATE handover_requests SET state='revoked', version=version+1, updated_at=?"
                             " WHERE request_ref=?", (self._now(now_ts), request_ref))
                return {"ok": True, "request_ref": request_ref, "state": "revoked", "version": row["version"] + 1}

            return self.storage.once(conn, actor, "request.revoke", act_key, {"request_ref": request_ref}, now_ts, act)

    def _request_pending(self, row, request_ref):
        """已决定的记录是历史、不改写：两处（decide / withdraw）共用一个措辞。"""
        if row["state"] != "pending":
            raise self.CoreError("conflict", f"申请 {request_ref} 已经是 {row['state']}",
                                 en=f"request {request_ref} is already {row['state']}",
                                 state=row["state"])

    def _request_row(self, conn, request_ref):
        """取一纸申请；不存在就是 `not_found`（决定/收回共用，不各写一份措辞）。"""
        row = conn.execute("SELECT * FROM handover_requests WHERE request_ref=?",
                           (request_ref,)).fetchone()
        if row is None:
            raise self.CoreError("not_found", f"申请 {request_ref!r} 不存在",
                                 en=f"request {request_ref!r} does not exist",
                                 request_ref=request_ref)
        return row

    def request_list(self, actor, *, state="pending", limit=20, cursor=None, now_ts=None):
        self._check_actor(actor)
        for field, valid in (
            ("state", state in ("all", "pending", "done", "refused", "withdrawn", "revoked")),
            ("limit", type(limit) is int and 1 <= limit <= 100),
            ("cursor", cursor is None or (type(cursor) is int and 1 <= cursor < 2**63)),
        ):
            if not valid:
                raise self.CoreError("invalid_request", "申请列表筛选或分页参数无效",
                                     en="Invalid request-list filter or page parameter", field=field)
        requests, next_cursor = [], None
        with self._txn(read_only=True) as conn:
            authority = self._approval_authority(conn)
            rows = conn.execute(
                "SELECT rowid, * FROM handover_requests WHERE rowid<? AND (?='all' OR state=?) ORDER BY rowid DESC",
                (cursor or 2**63 - 1, state, state))
            for row in rows:
                params = json.loads(row["params_json"])
                result = json.loads(row["result_json"] or "{}")
                person = result.get("applicant_person")
                own = self._request_is_own(conn, actor, row["applicant"], person)
                power = None
                if not own:
                    try:
                        power = self._request_power(conn, actor, row, authority)
                    except self.CoreError:
                        pass  # A retired/moved target or a hard refusal does not confer visibility.
                pending = row["state"] == "pending"
                if pending and power:
                    routed = work_result.principals(conn, actor).intersection(self._request_route(conn, row, authority)[1])
                    if not routed and (state == "pending" or self._REQUEST_TIERS[power] < result.get("tier", 0)):
                        power = None
                if not own and not power:
                    continue
                if len(requests) == limit:
                    next_cursor = last_rowid
                    break
                requests.append({
                    **{k: row[k] for k in ("request_ref", "state", "version", "kind", "position",
                                            "applicant", "reason", "decided_by")},
                    "target": row["to_ref"],
                    "params": self._request_asked(params),
                    "can_decide": bool(pending and power),
                    **({"facts": shared_tools.facts(conn, row["position"], params, self._locale_of(self._config(), actor))}
                       if row["kind"] == "shared_tool" and actor == authority[0] else {}),
                })
                last_rowid = row["rowid"]
        return {"ok": True, "requests": requests, "next_cursor": next_cursor}

    @staticmethod
    def _request_asked(params):
        """What the applicant filled in, without what Office adds to carry it out."""
        return {k: v for k, v in params.items() if k not in (
            "quotes", "session_ref", "target_session_ref", "target_instance", "target_generation",
            "target_binding_event", "target_binding_id", "project_version", "rejoin_actor", "rejoin_prev_generation")}

    def _request_as_op(self, actor, op, kind, target, params, act_key, now_ts):
        """公开的 `project.create` 只提申请：管理员直办等于批了自己的申请。
        用户自己提的、经理在自己项目下面建的，当场办；别人的待批由上面那级的经理或管理员判断，拿不准往上转。真正执行只在申请批准的事务里。
        返回：办成 ⇒ 执行结果的字段加上申请号；待批 ⇒ 申请本身。"""
        got = self.request_create(actor, kind=kind, target=target, reason=op, params=params, act_key=act_key, now_ts=now_ts)
        return {**(got.get("executed") or {}), **got}

    def _refuse_position(self, position, project):
        """岗位事务没有项目可管（组织岗位，或最外层项目的经理岗位）：只能走申请。"""
        if project is None:
            raise self.CoreError("unauthorized_attempt",
                                 f"@{position} 是经理岗位或组织岗位：这类变动只能走申请（request.create），转老板裁定",
                                 en=f"@{position} is a manager or organization position; changes go through a request",
                                 reason_code="position_via_request", tier=3, ask="管理员 / 用户")
        raise self.CoreError("unauthorized_attempt", f"要是 {project} 的经理（第 2 档），找本项目的经理",
                             en=f"needs to manage {project} (tier 2); ask its manager",
                             reason_code="no_project_manage", tier=2, ask="经理")

    def _request_hard_refusal(self, conn, actor, kind, target, **ids):
        """硬拒绝：自己的岗位当不当经理岗，可以申请，不能自己批。"""
        if kind == "manager" and target in work_result.principals(conn, actor):
            raise self.CoreError("unauthorized_attempt", "自己的岗位要不要管项目，不能由自己批：这是硬拒绝",
                                 en="you cannot decide whether your own position manages a project",
                                 reason_code="self_expand", tier=3, **ids)

    def _request_execute(self, conn, actor, kind, position, target, rparams, now, now_ts, act_key):
        """申请的执行（`request.create` 当场执行与 `request.decide` 批准共用，同一事务）。"""
        if kind == "workspace":
            return self._workspace_apply(conn, actor, target, rparams, now, act_key)
        if kind == "shared_tool":                            # 只记下获批；提交后由 officed 试跑，跑通才登记
            return shared_tools.approve(conn, act_key.partition(":")[2], target, actor)
        if kind == "manager":
            manager = rparams.get("manager", True)
            project = self._check_manager_change(conn, target, manager)
            self._set_manager(conn, target, manager, now_ts)
            return {"op": "position.manager", "position": target, "project_ref": project, "manager": manager}
        if kind == "project":
            return {"op": "project.create", **self._project_insert(
                conn, actor, owner_ref=target, now_ts=now_ts, **{k: v for k, v in rparams.items() if k != "quotes"})}
        if kind == "project_archive":
            return self._project_archive(conn, target, rparams, now)
        if kind == "project_parent":
            parent = self._check_parent_project(conn, rparams["parent_project_ref"], target)
            before = self._pending_approval_routes(conn)
            if conn.execute("UPDATE projects SET parent_ref=?, version=version+1 WHERE project_ref=? AND version=?",
                            (parent, target, rparams["project_version"])).rowcount != 1:
                raise self.CoreError("conflict", "项目已变化，请刷新后再申请",
                                     en="The project changed. Refresh and submit a new request.")
            # Somebody else is over it now: what still waits for a decision goes to them.
            from delivery import coord
            self._reroute_pending_approvals(conn, before, now_ts)
            coord.reroute_blocked(self, conn, target, now_ts)
            return {"op": "project.parent", "project_ref": target, "parent_project_ref": parent}
        if kind == "deactivate":
            return {"op": "identity.deactivate", **self._identity_deactivate_apply(conn, actor, target, act_key, now_ts)}
        if kind == "retire":
            return {"op": "position.retire", **self._position_retire_apply(
                conn, actor, position, bool(rparams.get("cancel_work")), act_key, now_ts)}
        if kind == "read_mail":                              # 只记下获批的信；不回灌正文、不通知信箱主人
            return {"op": "mail.read", "box": target, "letter_ids": rparams["letter_ids"]}
        if kind == "join":                                   # 记录个人登记；提交后由 officed 签发，失败可重试
            surface, ref = self._join_check(conn, target, target, rparams)
            execution = {"op": "identity.join", "binding_id": target, "surface": surface, "session_ref": ref}
            if rparams.get("rejoin_actor"):
                actor, session = rparams["rejoin_actor"], ref
                positions = [row[0] for row in conn.execute(
                    "SELECT position FROM position_holders WHERE holder=? ORDER BY position", (actor,))]
                stale = [row[0] for row in conn.execute(
                    "SELECT b.binding_id FROM bindings b WHERE b.host_session_ref=? AND b.state='active'"
                    " AND b.revoked_at IS NULL AND b.binding_id IN (SELECT position FROM position_holders)"
                    " ORDER BY b.binding_id", (session,))]
                before = self._pending_position_approval_routes(conn, set(positions) | set(stale))
                for position in stale:
                    self._binding_revoke_apply(conn, position, now_ms=self._now_ms(now_ts), now=now,
                                               vacate=True, reroute=False)
                conn.execute("UPDATE position_holders SET holder=NULL, updated_at=? WHERE holder=?", (now, actor))
                self._reroute_pending_approvals(conn, before, now_ts)
                execution.update(rejoin=True, actor=actor,
                                 generation=self._binding_high_water(conn, target) + 1)
            return execution
        if kind == "unbind":
            return {"op": "binding.revoke", **self._unbind_apply(conn, target, rparams, now, now_ts)}
        if kind in ("pause", "resume"):
            return {"op": "session." + kind, **self._pause_apply(conn, target, kind == "pause", now_ts)}
        if kind == "broadcast":
            return {"op": "broadcast.send", **self._broadcast_apply(conn, target, rparams, act_key, now_ts)}
        return self._holder_execute(conn, actor, position, target, rparams, now, now_ts)

    def _request_prepare(self, conn, actor, kind, position, target, rparams, now_ts):
        """提交时的核对与锁定。unbind：目标仍有效，锁定它的代次（批准时再核）。
        broadcast：正文必填（`target` 是标题）；需要具体行动的部分不放进广播，另外发给责任人。"""
        if kind == "project":                                # 批准或转交前再核（`_project_fields`）
            return
        if kind == "retire":
            if not self._position_exists(conn, position):
                raise self.CoreError("not_found", "没有岗位 %r" % position, en="There is no position %r" % position, field="position")
            return
        if kind == "deactivate":
            if self._is_position_address(conn, target) or not self._is_registered_principal(target, conn):
                raise self.CoreError("not_found", "%r 不是已登记的个人" % target, en="%r is not a registered person" % target, field="target")
            return
        if kind == "manager":
            self._check_manager_change(conn, target, rparams.get("manager", True))
            return
        if kind == "holder":
            if create := rparams.get("create"):
                spec = create.get("position", {})
                self._position_create_fields(conn, position, spec)
                if spec.get("manager") and (position in self._governance_positions()
                                            or not (create.get("project") or spec.get("project_ref"))):
                    self._refuse_manager()
            session = self._holder_bind_target(conn, target, rparams, now_ts=now_ts)
            rparams.update(target_session_ref=session["session_ref"], target_binding_id=session["binding_id"],
                           target_generation=session["generation"], target_instance=session["instance"])
            return
        if kind == "workspace":
            self._workspace_check(conn, target, rparams)
            return
        if kind == "shared_tool":
            rules = shared_tools.Registration(self)
            rparams["run"] = rules.run(rparams.get("run"))
            if rparams.get("service"):
                rparams["service"] = rules.service(rparams["service"])
            if "mcp" not in rparams["run"]:
                rparams["params"] = rules.parameters(rparams.get("params"))
                rules.fits(rparams)
            return
        if kind in ("project_archive", "project_parent"):
            if not self._runs_office(conn, actor) and not self._can_manage_project(conn, actor, target):
                raise self.CoreError("forbidden", "只有本项目经理或组织管理者能申请归档、恢复或换上级项目",
                                     en="Only the project manager or Office governance can request archiving, restoration or another parent")
            row = conn.execute("SELECT version FROM projects WHERE project_ref=?", (target,)).fetchone()
            if row is None:
                raise self.CoreError("not_found", "找不到该项目", en="Project not found")
            rparams["project_version"] = row["version"]
            if kind == "project_parent":
                if "parent_project_ref" not in rparams:
                    raise self.CoreError("invalid_request", "params 里填 parent_project_ref：上级项目的编号；填 null 就不再属于谁",
                                         en="Give params.parent_project_ref: the parent project's ID, or null for none", field="params")
                self._check_parent_project(conn, rparams["parent_project_ref"], target)
            elif type(rparams.setdefault("archived", True)) is not bool:
                raise self.CoreError("invalid_request", "archived 必须是布尔值", en="archived must be a boolean")
            return
        if kind == "join":
            self._join_check(conn, target, actor, rparams)
            return
        if kind == "read_mail":
            ids = rparams.get("letter_ids")
            if not (isinstance(ids, list) and ids and all(isinstance(i, str) and i for i in ids)):
                raise self.CoreError("invalid_request", "letter_ids 要点名几封信", en="letter_ids must name the letters", field="letter_ids")
            if target in work_result.principals(conn, actor) or self._on_duty(conn, actor, target):
                raise self.CoreError("invalid_request", "本人、本岗、下级的信箱直接读，不用申请", en="your own, your position's and your reports' mailboxes are read directly",
                                     reason_code="read_directly", field="target")
            have = {r[0] for r in conn.execute("SELECT letter_id FROM letter_states WHERE box=?", (target,))}
            if not set(ids) <= have:
                raise self.CoreError("invalid_request", "这些信不在该信箱里", en="these letters are not in that mailbox", field="letter_ids",
                                     missing=sorted(set(ids) - have))
            rparams["letter_ids"] = sorted(set(ids))
            return
        if kind == "broadcast":
            if not isinstance(rparams.get("body"), str) or not rparams["body"].strip():
                raise self.CoreError("invalid_request", "广播需要正文 params.body", en="a broadcast needs params.body", field="body")
            return
        if kind in ("pause", "resume"):
            self._pause_bindings(conn, target)
            return
        row = conn.execute("SELECT actor, generation FROM bindings WHERE binding_id=? AND state='active' AND revoked_at IS NULL",
                           (target,)).fetchone()
        if row is None:
            raise self.CoreError("not_found", f"没有有效的绑定 {target!r}", en=f"There is no live binding {target!r}", field="target")
        expected = rparams.get("target_generation")
        if expected is not None and (type(expected) is not int or expected != row["generation"]):
            raise self.CoreError("conflict", "会话刚有变化，请刷新后重新确认", en="This session has just changed; refresh and confirm again", reason_code="binding_changed", expected=expected, current=row["generation"])
        rparams["target_generation"] = row["generation"]
        rparams["target_binding_event"] = self._last_binding_event(conn, target)

    def _project_archive(self, conn, target, rparams, now):
        key = storage.PROJECT_ARCHIVE_PREFIX + target
        archived = rparams["archived"]
        row = conn.execute("SELECT version FROM projects WHERE project_ref=?", (target,)).fetchone()
        if row is None or row["version"] != rparams["project_version"]:
            raise self.CoreError("conflict", "项目已变化，请刷新后再申请",
                                 en="The project changed. Refresh and submit a new request.")
        if archived and conn.execute("SELECT 1 FROM work WHERE project_ref=? AND state NOT IN ('Done','Cancelled') LIMIT 1",
                                     (target,)).fetchone():
            raise self.CoreError("conflict", "项目还有未结清的 Work", en="The project still has open Work",
                                 reason_code="project_has_open_work")
        below = [] if not archived else [ref for (ref,) in conn.execute(
            "SELECT project_ref FROM projects WHERE parent_ref=? AND NOT EXISTS(SELECT 1 FROM meta WHERE k=?||project_ref)",
            (target, storage.PROJECT_ARCHIVE_PREFIX))]
        if below:
            raise self.CoreError("conflict", "下面还有没归档的子项目：%s。先归档它们，或给它们换上级" % "、".join(below),
                                 en="It still has sub-projects: %s. Archive them or give them another parent first" % ", ".join(below),
                                 reason_code="project_has_sub_projects")
        if not archived:
            self._check_parent_project(conn, conn.execute("SELECT parent_ref FROM projects WHERE project_ref=?", (target,)).fetchone()[0])
        if archived:
            change = conn.execute("INSERT OR IGNORE INTO meta(k,v) VALUES(?,?)", (key, json.dumps(now)))
        else:
            change = conn.execute("DELETE FROM meta WHERE k=?", (key,))
        if change.rowcount:
            conn.execute("UPDATE projects SET version=version+1 WHERE project_ref=?", (target,))
        return {"op": "project.archive", "project_ref": target, "archived": archived}

    def _workspace_check(self, conn, target, rparams):
        """工作区申请提交与批准执行各核一次：命名、真实目录、项目与显式改指都只能是已存在的事实。"""
        from lib import native_resources
        self.check_ref(target, "workspace_ref")
        path, project_ref = rparams.get("path"), rparams.get("project_ref")
        expected = rparams.get("expected_path")
        if "remove" in rparams:
            if rparams["remove"] is not True or not project_ref or path is not None or expected is not None:
                raise self.CoreError("invalid_request", "移除项目文件夹只填 project_ref 和 remove:true",
                                     en="To remove a project folder, send only project_ref and remove:true", field="params")
            self._workspace_removal(conn, target, project_ref)
            return None, None
        if path is None and project_ref is None:
            raise self.CoreError("invalid_request", "项目文件夹申请至少要填 path 或 project_ref",
                                 en="A project folder request needs path or project_ref", field="params")
        mapping = storage.read_workspace_map(self.home, conn)
        old_raw = mapping.get(target)
        old = str(Path(old_raw).expanduser().resolve()) if isinstance(old_raw, str) and old_raw else None
        if expected is not None:
            if not isinstance(expected, str) or not expected.strip():
                raise self.CoreError("invalid_request", "expected_path 必须是非空绝对目录",
                                     en="expected_path must be a non-empty absolute directory",
                                     field="expected_path")
            expected = str(Path(expected).expanduser().resolve())
            rparams["expected_path"] = expected
            if old != expected:
                raise self.CoreError("conflict", "这个项目文件夹在待批期间已变化",
                                     en="The project folder changed while this request was pending",
                                     reason_code="workspace_changed", current_path=old_raw)
        if path is not None:
            if not isinstance(path, str) or not path.strip() or not Path(path).is_absolute():
                raise self.CoreError("invalid_request", "path 必须是绝对目录",
                                     en="path must be an absolute directory", field="path")
            resolved = Path(path).expanduser().resolve()
            if not resolved.is_dir():
                raise self.CoreError("invalid_request", "文件夹不存在: %s" % resolved,
                                     en="The folder does not exist: %s" % resolved,
                                     field="path")
            blocked = {Path("/").resolve(), native_resources.user_home().resolve(), self.home.resolve()}
            if resolved in blocked:
                raise self.CoreError("invalid_request", "不能用 /、用户家目录或 Office home 作为项目文件夹",
                                     en="The root, your home directory and the Office home cannot be project folders",
                                     field="path")
            test_root = os.environ.get("OFFICE_TEST_ROOT")
            if test_root and not resolved.is_relative_to(Path(test_root).resolve()):
                raise self.CoreError("invalid_request", "测试用的项目文件夹必须位于 OFFICE_TEST_ROOT 内",
                                     en="A test project folder must live under OFFICE_TEST_ROOT", field="path")
            rparams["path"] = str(resolved)
            if old is not None and old != rparams["path"] and expected is None:
                affected = [row[0] for row in conn.execute(
                    "SELECT project_ref FROM project_refs WHERE kind='workspace' AND ref=?"
                    " ORDER BY project_ref", (target,))]
                raise self.CoreError("conflict", "名称 %r 已用于 %s。添加请换个名称；要换它的位置，请用“修改”" % (target, old_raw),
                                     en="The name %r is already used for %s. To add another folder, use a different name; to move this one, use Change" % (target, old_raw),
                                     reason_code="workspace_exists", current_path=old_raw,
                                     affected_projects=affected)
        elif old is None:
            raise self.CoreError("not_found", "没有登记过项目文件夹 %r" % target,
                                 en="No project folder is registered as %r" % target, field="target")
        if project_ref is not None:
            if not isinstance(project_ref, str) or not project_ref.strip():
                raise self.CoreError("invalid_request", "project_ref 必须是项目编号",
                                     en="project_ref must be a project reference", field="project_ref")
            if not conn.execute("SELECT 1 FROM projects WHERE project_ref=?", (project_ref,)).fetchone():
                raise self.CoreError("not_found", "没有项目 %r" % project_ref,
                                     en="There is no project %r" % project_ref, field="project_ref")
        return old, rparams.get("path")

    def _workspace_apply(self, conn, actor, target, rparams, now, act_key):
        """Same authority lock and SQL transaction: validate, mount, publish the map last."""
        old, resolved = self._workspace_check(conn, target, rparams)
        project_ref = rparams.get("project_ref")
        if rparams.get("remove"):
            return self._workspace_remove(conn, actor, target, project_ref, now, act_key)
        if project_ref:
            conn.execute("INSERT OR IGNORE INTO project_refs(project_ref, kind, ref) VALUES(?, 'workspace', ?)",
                         (project_ref, target))
        if resolved is not None and old != resolved:
            try:
                storage.workspace_set(conn, target, resolved)
            except sqlite3.Error as exc:
                raise self.CoreError("busy", "项目文件夹写入失败，请重试",
                                     en="Saving the project folder failed; retry") from exc
        return {"op": "workspace.set", "workspace_ref": target,
                "path": resolved or old, "project_ref": project_ref}

    def _workspace_project(self, conn, target, rparams):
        """The project whose manager settles this: the nearest one that every project the folder concerns is, or is under.
        None when there is none."""
        project = rparams.get("project_ref")
        if not project or rparams.get("remove"):
            return project
        return self._nearest_over(conn, (project, *self._projects_above(conn, project)), self._folder_users(conn, target, rparams.get("path")))

    def _workspace_removal(self, conn, target, project_ref):
        """Open Work that lists this workspace among others and delivered nothing there: it only drops the name.

        Work that has nowhere else to deliver, awaits review or already delivered there keeps the workspace.
        """
        refs = {row[0] for row in conn.execute(
            "SELECT ref FROM project_refs WHERE project_ref=? AND kind='workspace'", (project_ref,))}
        if target not in refs:
            raise self.CoreError("not_found", "项目 %s 没有文件夹 %r" % (project_ref, target),
                                 en="Project %s has no folder %r" % (project_ref, target), field="target")
        if len(refs) == 1:
            raise self.CoreError("conflict", "项目至少要有一个文件夹；要换位置请用“修改”",
                                 en="A project needs at least one folder; to use another one, choose Change",
                                 reason_code="last_workspace")

        def here(path):
            return work_result.scope_covers((target,), path.strip("/"))
        shared, busy = [], []
        for row in conn.execute("SELECT * FROM work WHERE project_ref=? AND state NOT IN ('Done','Cancelled')"
                                " ORDER BY created_at", (project_ref,)).fetchall():
            scopes = work_result._scopes(row)
            left = [scope for scope in scopes if not here(scope)]
            if len(left) == len(scopes):
                continue
            delivered = any(here(str(item.get("ref") or "")) for sub in conn.execute(
                "SELECT change_set_json FROM subs WHERE work_ref=?", (row["work_ref"],))
                for item in work_result.change_set_of(sub[0]))
            if left and row["state"] != "Submitted" and not delivered:
                shared.append((row, left))
            else:
                busy.append(row["work_ref"])
        if busy:
            names = busy[:5]
            more = len(busy) - len(names)
            raise self.CoreError("conflict", "还有 Work 在用这个文件夹：%s%s。先做完、取消或改派到别的文件夹" % (
                                     "、".join(names), " 等 %d 件" % len(busy) if more else ""),
                                 en="Open Work still uses this folder: %s%s. Finish it, cancel it or assign it to another folder first" % (
                                     ", ".join(names), " and %d more" % more if more else ""),
                                 reason_code="workspace_in_use", works=busy)
        return shared

    def _workspace_remove(self, conn, actor, target, project_ref, now, act_key):
        """Unregister only: files, past deliveries and host settings in the folder stay as they are."""
        from lib import resource
        for row, left in self._workspace_removal(conn, target, project_ref):
            work_flow._bump(conn, row, "work.assign", {"from": row["assignee_ref"], "to": row["assignee_ref"], "scope": left},
                            actor, now, act_key + ":" + row["work_ref"],
                            {"scope_ref": left[0], "resource_scope_json": json.dumps(left, ensure_ascii=False)})
        conn.execute("DELETE FROM project_refs WHERE project_ref=? AND kind='workspace' AND ref=?", (project_ref, target))
        if not conn.execute("SELECT 1 FROM project_refs WHERE kind='workspace' AND ref=?", (target,)).fetchone():
            conn.execute("DELETE FROM workspaces WHERE ref=?", (target,))
        for resource_id, scopes in resource._mcp_pending(conn).items():
            if f"{project_ref}/{target}" in scopes:
                resource._save_mcp_pending(conn, resource._MCP_PENDING_PREFIX + resource_id, scopes - {f"{project_ref}/{target}"})
        return {"op": "workspace.remove", "workspace_ref": target, "project_ref": project_ref}

    @staticmethod
    def _last_binding_event(conn, binding_id):
        return conn.execute("SELECT MAX(seq) FROM binding_events WHERE binding_id=?", (binding_id,)).fetchone()[0]

    def _mail_read_approved(self, conn, actor, box, letter_id):
        """`letter.read` 在原判据不过时问这一处：申请人 = actor、kind=read_mail、已批未撤销（state=done）、这封信在获批名单里。"""
        return conn.execute("SELECT 1 FROM handover_requests WHERE applicant=? AND kind='read_mail' AND state='done' AND to_ref=?"
                            " AND EXISTS (SELECT 1 FROM json_each(result_json, '$.execution.letter_ids') WHERE value=?)",
                            (actor, box, letter_id)).fetchone() is not None

    @staticmethod
    def _pi_session_ref(value, expected=None):
        path = Path(value)
        if not path.is_absolute():
            raise ValueError("session must be absolute")
        path = path.resolve(strict=True)
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("not a regular session file")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as src:
            info = os.fstat(src.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("not a regular session file owned by this user")
            line = src.readline(65537)
        if len(line) > 65536:
            raise ValueError("session header too large")
        header = json.loads(line)
        ident = header.get("id")
        if header.get("type") != "session" or not isinstance(ident, str) or not ident or (expected and ident != expected):
            raise ValueError("not the expected Pi session")
        return str(path), ident

    def _join_check(self, conn, binding_id, applicant, rparams):
        m = (re.fullmatch(r"(claude|codex|pi|agy)-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", binding_id)
             or re.fullmatch(r"(dsh)-((?:session-)?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", binding_id)
             or re.fullmatch(r"(opencode)-(ses_[A-Za-z0-9]+)", binding_id)
             or host_discovery.OTHER.fullmatch(binding_id))
        if not (m and binding_id == applicant):
            raise self.CoreError("invalid_request", "加入申请只能指向自己的候选会话", en="A join request can only name your own session", reason_code="join_self_only", field="target")
        surface, ref = m.groups()
        if surface in host_discovery.HOSTS and host_discovery.checks_own_mail(ref):
            raise self.CoreError("invalid_request", f"邮局在 {surface} 里有自己的工具，用它加入才能被信叫醒：在会话里调 office_request_create，kind=join",
                                 en=f"Office has its own tools in {surface}, and joining there lets letters wake you: call office_request_create with kind=join in the session",
                                 reason_code="join_in_host", field="target")
        if surface == "pi":
            try:
                ref, _ = self._pi_session_ref(rparams["session_ref"], ref)
                rparams["session_ref"] = ref
            except (KeyError, OSError, ValueError, TypeError, AttributeError):
                raise self.CoreError("invalid_request", "Pi 会话文件与申请身份不符", en="The Pi session file does not match the requesting session", reason_code="join_session_mismatch")
        locked_actor, locked_generation = rparams.get("rejoin_actor"), rparams.get("rejoin_prev_generation")
        if locked_actor is not None or locked_generation is not None:
            current = conn.execute(
                "SELECT actor, generation FROM bindings WHERE binding_id=? AND host_session_ref=?"
                " AND state='revoked' AND revoked_at IS NOT NULL", (binding_id, ref)).fetchone()
            if (not current or current["actor"] != locked_actor
                    or current["generation"] != locked_generation):
                raise self.CoreError("conflict", "原绑定已变化，请重新提交重连申请",
                                     en="The original binding changed; submit the rejoin request again",
                                     reason_code="binding_changed")
        history = conn.execute("SELECT 1 FROM binding_events WHERE host_session_ref=?", (ref,)).fetchone()
        if history:
            revoked = conn.execute(
                "SELECT actor, generation FROM bindings WHERE binding_id=? AND host_session_ref=?"
                " AND state='revoked' AND revoked_at IS NOT NULL", (binding_id, ref)).fetchone()
            actor = revoked["actor"] if revoked else None
            archived = actor and conn.execute("SELECT 1 FROM box_archive WHERE box=?", (actor,)).fetchone()
            is_position = self._is_position_address(conn, actor)
            occupied = conn.execute(
                "SELECT 1 FROM bindings WHERE host_session_ref=? AND binding_id<>? AND state='active'"
                " AND revoked_at IS NULL AND binding_id NOT IN (SELECT position FROM position_holders)",
                (ref, binding_id)).fetchone()
            if (revoked and host_discovery.is_issued(actor, binding_id, ref)
                    and not archived and not is_position and not occupied):
                rparams["rejoin_actor"] = actor
                rparams["rejoin_prev_generation"] = revoked["generation"]
                return surface, ref
            raise self.CoreError("conflict", "这个会话已经签发过身份", en="this session has already been issued an identity",
                                 reason_code="already_issued")
        return surface, ref

    def _unbind_apply(self, conn, binding_id, rparams, now, now_ts):
        """撤绑定：执行时对照申请锁定的绑定事实，变了就指出冲突、申请留在原地；真正撤销复用 `_binding_revoke_apply`。"""
        row = conn.execute("SELECT generation, actor, host_session_ref FROM bindings WHERE binding_id=? AND state='active' AND revoked_at IS NULL",
                           (binding_id,)).fetchone()
        now_gen = row["generation"] if row is not None else None
        if (now_gen is None or now_gen != rparams["target_generation"]
                or self._last_binding_event(conn, binding_id) != rparams["target_binding_event"]):
            raise self.CoreError("conflict", f"绑定 {binding_id!r} 已变（申请时代次 {rparams.get('target_generation')}，现在 {now_gen}）：这条申请不再执行，请核实后重新提",
                                 en=f"binding {binding_id!r} changed since the request (generation {rparams.get('target_generation')} then, {now_gen} now); not executed",
                                 reason_code="binding_changed", expected=rparams.get("target_generation"), current=now_gen)
        vacate = self._is_position_address(conn, binding_id)
        if not vacate and row["host_session_ref"]:
            # The session itself goes offline: a position it still held would go on taking letters nobody can read.
            for (seat,) in conn.execute(
                    "SELECT binding_id FROM bindings JOIN position_holders ON position=binding_id WHERE host_session_ref=? AND holder=?"
                    " AND state='active' AND revoked_at IS NULL ORDER BY binding_id",
                    (row["host_session_ref"], row["actor"])).fetchall():
                self._binding_revoke_apply(conn, seat, now_ms=self._now_ms(now_ts), now=now, vacate=True)
        return self._binding_revoke_apply(conn, binding_id, now_ms=self._now_ms(now_ts), now=now,
                                          vacate=vacate)

    def _pause_bindings(self, conn, target):
        """The live sessions behind a mailbox, a position or a binding ID."""
        who = self._request_person(conn, target)
        rows = conn.execute("SELECT binding_id, generation FROM bindings WHERE (binding_id=? OR actor=?) AND state='active'"
                            " AND revoked_at IS NULL AND host_session_ref<>''", (who, who)).fetchall()
        if not rows:
            raise self.CoreError("not_found", f"{target!r} 没有在线的会话", en=f"{target!r} has no live session", field="target")
        return [tuple(row) for row in rows]

    def _pause_apply(self, conn, target, paused, now_ts):
        """暂停：信照收，不叫醒。恢复：积压的信一起送到，额度用完的暂停也一并结束。与额度用完走同一处判断（`quota_state`）。"""
        from delivery.worker import quota_bindings
        at = due.now() if now_ts is None else now_ts
        bindings = list({peer for binding in self._pause_bindings(conn, target) for peer in quota_bindings(conn, *binding)})
        before = self._pending_approval_routes(conn)
        if paused:
            conn.executemany("INSERT OR REPLACE INTO binding_state(binding_id,generation,key,value_json,updated_at)"
                             " VALUES(?,?,'paused','true',?)", [(*binding, at) for binding in bindings])
        else:
            conn.executemany("DELETE FROM binding_state WHERE binding_id=? AND generation=? AND key='paused'", bindings)
            # Resuming also ends a hold that ran out of quota: it is the same stop with another reason. The episode
            # stays, so running out again is a new one and is reported again.
            for binding in bindings:
                state = self._binding_state(conn, binding, "quota")
                if state.get("blocked"):
                    state.update(blocked=False, recovered_at=float(at), recovered_by="resume")
                    self._save_binding_state(conn, binding, "quota", state, float(at))
        self._reroute_pending_approvals(conn, before, at)
        if not paused:
            self._release_pending_mail(conn, bindings, at)
        return {"paused": paused, "bindings": [binding[0] for binding in bindings]}

    def _broadcast_apply(self, conn, subject, rparams, act_key, now_ts):
        """全员广播：同一事务里经受控的系统信发给每个有绑定的人和每个岗位。用 FYI 标明无需行动。"""
        boxes = [r[0] for r in conn.execute("SELECT actor FROM bindings WHERE state='active' AND revoked_at IS NULL"
                                            " UNION SELECT position FROM position_holders"
                                            " EXCEPT SELECT box FROM box_archive ORDER BY 1")]
        if not boxes:
            raise self.CoreError("invalid_request", "当前没有可收信的登记信箱",
                                 en="There are no registered mailboxes available for this broadcast")
        key = "broadcast:" + act_key
        sent = self.system_letter(letter_id="broadcast-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16], boxes=boxes,
                                  subject=subject, body=rparams["body"], need="FYI", kind="broadcast",
                                  fact_key=key, conn=conn, now_ts=now_ts)
        return {"letter_id": sent["letter_id"], "recipients": len(boxes)}

    def _request_letter(self, conn, to, ref, what, now_ts, **fields):
        """申请相关的系统信（同一事务；按 种类 + 申请号 + 收件人 去重）。`what` 是 messages.json 里 request_ 后的键。"""
        if conn.execute("SELECT 1 FROM handover_requests WHERE request_ref=? AND kind='join' AND applicant=?", (ref, to)).fetchone():
            return                                           # 这个会话现在没有信箱：写了也送不到
        fact, letter = self._request_notice_id(what, ref, to, fields.get("version", 1))
        self.notice_letter("request_" + what, [to], {"ref": ref, **fields}, letter_id=letter,
                           kind="request." + what, fact_key=fact, conn=conn, now_ts=now_ts)

    @staticmethod
    def _request_notice_id(what, ref, recipient, version):
        fact = f"request-{what}:{ref}:{recipient}"
        if what == "pending" and version > 1:
            fact += f":{version}"
        return fact, "request-" + hashlib.sha256(fact.encode("utf-8")).hexdigest()[:16]

    def _request_route(self, conn, row, authority, passed=()):
        """现在该谁批 `(第几级, 收件人)`：项目经理 → 上级项目的经理，一级一级 → 管理员 → 老板，取第一个有人能批的一级。
        `passed`：再跳过这些岗位所在的那一级，看往上是谁；同一个人在更上面还有岗位，也不再问 TA。"""
        result = json.loads(row["result_json"] or "{}")
        try:
            item = self._request_item(conn, row["kind"], row["position"], json.loads(row["params_json"]))
        except self.CoreError:
            return None, []
        operator, enabled, admins = authority
        applicant, kind, target = row["applicant"], row["kind"], row["to_ref"]
        person = result.get("applicant_person") or self._request_person(conn, applicant)
        passed = {*passed, *result.get("passed", ())}
        asked = {self._request_person(conn, name) for name in passed}
        floor = result.get("tier", 0)
        chain = self._chain_of_command(conn, item[1], operator=operator, approval=True)
        level = self._project_managers(conn)
        for (tier, _), candidates in groupby(chain, key=lambda entry: (entry[0], entry[0] == self.MANAGER and level.get(entry[1]))):
            candidates = list(candidates)
            if tier < floor or tier == self.ADMIN and not enabled or passed.intersection(name for _, name in candidates):
                continue
            # The final tier is the human Boss/operator, not a model session; quota
            # exhaustion of model hosts must never hide Boss App's pending approval.
            require_carrier = tier != self.USER
            valid, holders = [], set()
            for _, name in candidates:
                holder = self._request_person(conn, name)
                if (not holder or holder in holders or holder in asked or self._request_is_own(conn, name, applicant, person)
                        or kind == "read_mail" and target in work_result.principals(conn, name)):
                    continue
                try:
                    self._request_hard_refusal(conn, name, kind, target)
                except self.CoreError:
                    continue
                if require_carrier and (holder in result.get("absent", ()) or not self._responder_available(conn, name)):
                    continue
                if self._item_power(conn, name, item, authority):
                    valid.append(name)
                    holders.add(holder)
            if valid:
                return tier, valid
        return None, []

    def _request_notify(self, conn, row, names, now_ts, note=""):
        params = json.loads(row["params_json"])
        item, _, _ = self._request_item(conn, row["kind"], row["position"], params)
        if item == "position":
            item = row["kind"]
        # Whoever decides sees the whole ask here, without looking anything up.
        position = "@" + row["position"] if row["kind"] in ("holder", "retire") else row["position"]
        person = None if row["kind"] == "retire" else row["to_ref"]
        target = " → ".join(part for part in dict.fromkeys((person, position)) if part)
        asked = self._request_asked(params)
        for name in names:
            what = target
            if row["kind"] == "shared_tool":
                what += "\n" + shared_tools.asked(conn, row["position"], params, self._locale_of(self._config(), name), name != self._request_user())
            elif asked:
                what += "\n" + json.dumps(asked, ensure_ascii=False)
            # The Boss decides with the buttons in the App or on the phone; a session needs the tool's name.
            how = "" if name == self._request_user() else self.notice_text(name, "request_how").format(
                ref=row["request_ref"], version=row["version"])
            self._request_letter(conn, name, row["request_ref"], "pending", now_ts, applicant=row["applicant"],
                                 item=self.notice_text(name, "request_items")[item], target=what,
                                 reason=row["reason"] + note + how, version=row["version"])

    def _pending_position_approval_routes(self, conn, roles):
        roles = set(roles)
        if roles.intersection(self._governance_positions()):
            return self._pending_approval_routes(conn)
        return self._pending_approval_routes(conn) if roles & self._project_managers(conn).keys() else ()

    def _pending_approval_routes(self, conn):
        rows = conn.execute("SELECT * FROM handover_requests WHERE state='pending'").fetchall()
        if not rows:
            return ()
        authority = self._approval_authority(conn)
        return [(row, self._request_route(conn, row, authority)[1]) for row in rows]

    def _reroute_pending_approvals(self, conn, before, now_ts, note=""):
        """谁能接手变了：没人接的信早点再看一眼，好去找下一个人；审批人也变了的，原来那一级的信作废，现在这一级补一封。"""
        due.look_sooner(conn, due.now() if now_ts is None else now_ts)
        if not before:
            return
        authority = self._approval_authority(conn)
        for row, old in before:
            ref = row["request_ref"]
            row = self._request_row(conn, ref)
            new = self._request_route(conn, row, authority)[1]
            changed = set(old) ^ set(new)
            if not changed:
                continue
            for box in changed:
                fact, _ = self._request_notice_id("pending", ref, box, 1)
                # Versioned facts extend the exact box key with a colon. ";" ends that prefix range.
                key = "CASE WHEN json_valid(meta_json) THEN json_extract(meta_json,'$.fact_key') END"
                conn.execute("UPDATE letter_states SET state_reason='request_rerouted' WHERE box=?"
                             " AND state IN ('delivered','read') AND state_reason IS NOT 'replied'"
                             f" AND letter_id IN (SELECT letter_id FROM letters WHERE from_actor=? AND {key}=?"
                             f" UNION ALL SELECT letter_id FROM letters WHERE from_actor=? AND {key}>=? AND {key}<?)",
                             (box, self.SYSTEM_MAIL_SENDER, fact, self.SYSTEM_MAIL_SENDER, fact + ":", fact + ";"))
            conn.execute("UPDATE handover_requests SET updated_at=?,version=version+1 WHERE request_ref=?",
                         (self._now(now_ts), ref))
            self._request_notify(conn, self._request_row(conn, ref), [box for box in new if box in changed], now_ts, note)

    def _skip_absent_approver(self, conn, box, letter_id, now_ts):
        """待批的信一直没送到：这条申请跳过这个人，找下一个能批的。没有别人能批就不动。"""
        fact = conn.execute("SELECT CASE WHEN json_valid(meta_json) THEN json_extract(meta_json,'$.fact_key') END"
                            " FROM letters WHERE letter_id=? AND from_actor=?",
                            (letter_id, self.SYSTEM_MAIL_SENDER)).fetchone()
        if fact is None or not str(fact[0]).startswith("request-pending:"):
            return False
        row, authority = self._request_row(conn, fact[0].split(":")[1]), self._approval_authority(conn)
        names = self._request_route(conn, row, authority)[1]
        result = json.loads(row["result_json"] or "{}")
        result["absent"] = sorted({*result.get("absent", ()), self._request_person(conn, box) or box})
        skipped = {**dict(row), "result_json": self.canonical_json(result)}
        if row["state"] != "pending" or box not in names or not self._request_route(conn, skipped, authority)[1]:
            return False
        conn.execute("UPDATE handover_requests SET result_json=? WHERE request_ref=?",
                     (skipped["result_json"], row["request_ref"]))
        self._reroute_pending_approvals(conn, [(row, names)], now_ts)
        return True

    def _holder_execute(self, conn, actor, position, target, rparams, now, now_ts):
        """holder 申请的执行（`request.create` 当场执行与 `request.decide` 批准共用，同一事务）：
        先核接任目标；带 `create` ⇒ 先建岗位（和项目）；再绑定，上岗信随绑定发出。"""
        tgt = self._holder_bind_target(conn, target, rparams, now_ts=now_ts)
        before = self._pending_position_approval_routes(conn, (position,))
        made = {}
        if rparams.get("create"):
            holder = (target or "").strip().lstrip("@")
            if not self._is_registered_principal(holder, conn):
                raise self.CoreError("invalid_request", "create 需要接任人的名字（target 不是已登记的人）",
                                     en="create needs the successor's name (target is not a registered person)", field="target")
            made = {"created": self._position_install(conn, actor, position, holder, rparams["create"], now_ts)}
        bound = self._position_bind_apply(conn, actor, position, tgt["session_ref"], tgt["instance"],
                                          now_ms=self._now_ms(now_ts), now=now, now_ts=now_ts)
        if bound["changed"]:
            self._reroute_pending_approvals(conn, before, now_ts)
        return {"op": "position.bind", **bound, **made}

    def _handover_return_to_binding(self, conn, actor, position, act_key, digest, now_ts=None):
        """交还（产品 §2）：现任本人交还自己的岗位，直接办，什么岗位都一样（组织岗、经理岗也是）。结果是岗位空缺：
        岗位绑定失效、现任清空；信、Work、待办和岗位的管理权都留在岗位上，新任到岗后接着办。交还不做换任
        （不绑回任何旧会话）：任命接任人是另一件事，走申请。"""
        holder = conn.execute("SELECT holder FROM position_holders WHERE position=?", (position,)).fetchone()
        if actor != position and (holder is None or holder["holder"] != actor):
            raise self.CoreError("unauthorized_attempt", f"{actor!r} 不是 @{position} 的现任：只有现任本人能交还；任命接任人走申请",
                                 en=f"{actor!r} is not the current holder of @{position}; only the holder can step down, appointing a successor goes through a request",
                                 reason_code="not_holder", tier=2, ask="现任")
        now = self._now(now_ts)
        self._binding_revoke_apply(conn, position, now_ms=self._now_ms(now_ts), now=now, vacate=True)
        out = {"ok": True, "position": position, "vacated": True}
        self.storage.record_action(conn, actor, "handover.return", act_key, digest, out, now_ts)
        return out

    def handover_return(self, actor, *, position, act_key, now_ts=None):
        """现任本人交还岗位 ⇒ 岗位空缺（一个事务；没有活绑定 ⇒ `position_not_bound`）。"""
        with self._authority_lock():
            self._check_actor(actor)
            position = self._check_box_name(position.strip().removeprefix("@").strip()
                                            if isinstance(position, str) else position, "position")
            with self._txn() as conn:
                replay, digest = self.storage.action_replay(conn, actor, "handover.return", act_key,
                                            {"position": position})
                if replay is not None:
                    return replay
                if self._position_active_binding(conn, position) is None:
                    raise self.CoreError(
                        "not_found",
                        f"@{position} 此刻没有可交还的绑定（没有活绑定就没有可交还的对象）",
                        en=f"@{position} has no live binding to relinquish",
                        reason_code="position_not_bound", position=position)
                return self._handover_return_to_binding(conn, actor, position, act_key, digest, now_ts)
