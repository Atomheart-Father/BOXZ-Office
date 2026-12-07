"""申请权限、执行、通知和岗位交还；状态由 Core 的事务持有。"""
import hashlib
import json
import os
import re
import sqlite3
import stat
from pathlib import Path

import storage
from delivery import due

with open(__file__[:-3] + "_text.json", encoding="utf-8") as _f:      # 系统信的文字在文字文件里
    TEXT = json.load(_f)


class HandoverOperations:
    """交还与岗位绑定事实（在 Core 的显式契约上）；申请/审批本体已退役。"""

    _REQUEST_TIERS = {"grant": 0, "admin": 1, "user": 2}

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
                                 f"交接目标 {ref!r} 是岗位：请给出接任的人或直接给目标会话（target_session_ref）",
                                 en=f"Handover target {ref!r} is a position; name the successor person or pass target_session_ref",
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

    _TEXT_NO_OPERATOR = TEXT["no_operator"]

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

    def request_admin_set(self, actor, *, enabled, act_key, now_ts=None):
        self._check_actor(actor)
        if type(enabled) is not bool:
            raise self.CoreError("invalid_request", "enabled 必须是布尔值", field="enabled")
        with self._txn() as conn:
            if actor != self._request_user():
                raise self.CoreError("forbidden", "只有老板可以设置管理员审批")
            replay, digest = self.storage.action_replay(conn, actor, "request.admin_set", act_key, {"enabled": enabled})
            if replay is not None:
                return replay
            _, was_enabled, admins = self._approval_authority(conn)
            if enabled and not admins:
                raise self.CoreError("conflict", "请先为管理员岗位指定已登记的会话",
                                     en="Assign a registered session to the admin position first",
                                     reason_code="no_admin_session")
            before = self._pending_approval_routes(conn, now_ts) if enabled != was_enabled else ()
            conn.execute("INSERT INTO meta(k,v) VALUES('admin_approval_enabled',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                         ("true" if enabled else "false",))
            self._reroute_pending_approvals(conn, before, now_ts)
            out = {"ok": True, **self._admin_approval(conn)}
            self.storage.record_action(conn, actor, "request.admin_set", act_key, digest, out, now_ts)
            return out

    def _request_items(self, conn, kind, position, rparams, now_ts=None):
        """申请里分别要批的项 `(项名, 项目|None, 严格)`：持有某一项权的人只批那一项。
        项目 = 这一项落在哪个项目里（经理凭 `project.manage` 批）；严格 = 只有用户能批
        （给已有的经理岗、组织岗任命接任人；撤岗和新建岗位不算）。组织层面的项归管理员，拿不准转用户。
        岗位归属项目只看 Core 的统一判定 `_position_management_project`，这里不另写一份。"""
        if kind == "read_mail":
            roles = ([position] if self._is_position_address(conn, position)
                     else [row["role"] for row in self._positions_of(conn, position)])
            projects = {self._position_management_project(conn, role, now_ts=now_ts) for role in roles}
            project, = projects if len(projects) == 1 else (None,)
            return [(kind, project, False)]
        if kind not in ("holder", "retire"):                 # 授权给/收回、建项目、停用别人、撤别人的绑定：第 3 档，一项，管理员批；全员广播是严格项，只有用户批
            return [(kind, None, kind == "broadcast")]
        create = rparams.get("create") or {}
        project = self._position_management_project(
            conn, position, project_ref=(create.get("position") or {}).get("project_ref"), now_ts=now_ts)
        strict = kind == "holder" and (position in self._governance_positions() or (project is None
                  and self._is_position_address(conn, position)))
        items = [("position", project, strict)]              # 岗位这一项归它所在项目的经理；组织岗位归管理员
        if create.get("project"):                            # 新项目（负责人批准时拿 project.manage）另是一项：第 3 档，管理员
            items.append(("project", None, False))
        return items

    def _item_power(self, conn, actor, item, now_ts, authority):
        """actor 对这一项有什么权：`user`（用户）/ `grant`（本项目的经理）/ `admin`（管理员）/ None。"""
        kind, project, strict = item
        user, enabled, admins = authority
        if actor == user:
            return "user"
        if strict:
            return None
        if project and self._can_manage_project(conn, actor, project, now_ts):
            return "grant"
        if project and kind == "read_mail":
            return None
        return "admin" if enabled and (actor in admins or actor in admins.values()) else None

    def _request_power(self, conn, actor, kind, position, rparams, now_ts, authority):
        """actor 办这条申请的全部项各有什么权（`{项名: 权}`）；所有项都有权才能自己直接办。"""
        items = self._request_items(conn, kind, position, rparams, now_ts)
        return items, {i[0]: self._item_power(conn, actor, i, now_ts, authority) for i in items}

    def _valid_approvals(self, conn, approved, items, now_ts, authority):
        return {item[0]: approved[item[0]] for item in items if item[0] in approved
                and self._item_power(conn, approved[item[0]]["by"], item, now_ts, authority)}

    def request_list(self, actor, *, state="pending", limit=20, cursor=None, now_ts=None):
        self._check_actor(actor)
        for field, valid in (
            ("state", state in ("all", "pending", "done", "refused", "withdrawn", "revoked")),
            ("limit", type(limit) is int and 1 <= limit <= 100),
            ("cursor", cursor is None or (type(cursor) is int and 1 <= cursor < 2**63)),
        ):
            if not valid:
                raise self.CoreError("invalid_request", TEXT["list_invalid"]["zh"],
                                     en=TEXT["list_invalid"]["en"], field=field)
        requests, next_cursor = [], None
        with self._txn(read_only=True) as conn:
            authority = self._approval_authority(conn)
            operator = authority[0]
            rows = conn.execute(
                "SELECT rowid, * FROM handover_requests WHERE rowid<? AND (?='all' OR state=?) ORDER BY rowid DESC",
                (cursor or 2**63 - 1, state, state))
            for row in rows:
                params = json.loads(row["params_json"])
                result = json.loads(row["result_json"] or "{}")
                person = result.get("applicant_person")
                own = self._request_is_own(conn, actor, row["applicant"], person)
                items, power = (), {}
                if not own and (row["decider_ref"] in (None, actor) or actor == operator):
                    try:
                        self._request_hard_refusal(conn, actor, row["kind"], row["to_ref"])
                        items, power = self._request_power(conn, actor, row["kind"], row["position"], params, now_ts, authority)
                    except self.CoreError:
                        pass  # A retired/moved target or a hard refusal does not confer visibility.
                pending = row["state"] == "pending"
                approved = self._valid_approvals(conn, result.get("approved") or {}, items, now_ts, authority) if pending else {}
                actionable = [item for item, allowed in power.items() if allowed and item not in approved]
                if pending and actionable and not row["decider_ref"]:
                    escalated = result.get("escalated") or {}
                    routes = self._request_routes(conn, row["applicant"], row["kind"], row["to_ref"], items,
                                                  now_ts, escalated, authority=authority, person=person)
                    principals = self._principals(actor, conn)
                    routed = [item for item in actionable if principals.intersection(routes[item][1])]
                    actionable = routed if routed or state == "pending" else [
                        item for item in actionable if self._REQUEST_TIERS[power[item]] >= escalated.get(item, 0)]
                if not own and not (actionable if pending else any(power.values())):
                    continue
                if len(requests) == limit:
                    next_cursor = last_rowid
                    break
                requests.append({
                    **{k: row[k] for k in ("request_ref", "state", "version", "kind", "position",
                                            "applicant", "reason", "decider_ref", "decided_by")},
                    "target": row["to_ref"],
                    "params": {k: v for k, v in params.items() if k not in (
                        "quotes", "session_ref", "target_session_ref", "target_instance", "target_generation",
                        "target_binding_event", "target_binding_id",
                        "rejoin_actor", "rejoin_prev_generation")},
                    "actionable_items": actionable if pending else [],
                })
                last_rowid = row["rowid"]
        return {"ok": True, "requests": requests, "next_cursor": next_cursor}

    def _request_as_op(self, actor, op, kind, target, params, act_key, now_ts):
        """公开的 `project.create` / `grant.create` / `grant.revoke`（第 3 档）只提申请：管理员直办等于批了自己的申请（§3 硬规则）。
        用户自己提的由他自己批、当场办；别人的待批由管理员独立判断，拿不准转用户。真正执行只在申请批准的事务里。
        返回：办成 ⇒ 执行结果的字段加上申请号；待批 ⇒ 申请本身。"""
        got = self.request_create(actor, kind=kind, target=target, reason=op, params=params, act_key=act_key, now_ts=now_ts)
        done = got.get("executed") or {}
        return {**done.get("result", done), **got}

    def _refuse_position(self, position, project):
        """岗位事务没有项目可管（组织岗位或经理岗位）：只能走申请。"""
        if project is None:
            raise self.CoreError("unauthorized_attempt",
                                 f"@{position} 是经理岗位或组织岗位：这类变动只能走申请（request.create），转老板裁定",
                                 en=f"@{position} is a manager or organization position; changes go through a request",
                                 reason_code="position_via_request", tier=3, ask="管理员 / 用户")
        raise self.CoreError("unauthorized_attempt", f"要持有 {project} 的 project.manage（第 2 档），找本项目的经理",
                             en=f"needs project.manage on {project} (tier 2); ask the manager",
                             reason_code="no_project_manage", tier=2, ask="经理")

    def _request_hard_refusal(self, conn, actor, kind, target, **ids):
        """硬拒绝（不看谁批）：给自己或自己的岗位授权。申请人提交时、审批人批准时各核一次。"""
        if kind == "grant" and target in self._principals(actor, conn):
            raise self.CoreError("unauthorized_attempt", "不能给自己（或自己的岗位）授权：这是硬拒绝",
                                 en="you cannot grant yourself (or your own position) anything",
                                 reason_code="self_expand", tier=3, **ids)

    def _request_execute(self, conn, actor, kind, position, target, rparams, now, now_ts, act_key):
        """六种申请的执行（`request.create` 当场执行与 `request.decide` 批准共用，同一事务）。"""
        if kind == "workspace":
            return self._workspace_apply(conn, target, rparams)
        if kind == "grant":
            made = self._grant_insert(conn, actor, {"subject_ref": target, **{
                k: v for k, v in rparams.items() if k != "quotes"}}, now_ts)
            return {"op": "grant.create", "result": made}
        if kind == "revoke":
            return {"op": "grant.revoke", **self._grant_revoke_in_txn(conn, actor, target, now, now_ts)}
        if kind == "project":
            return {"op": "project.create", **self._project_insert(
                conn, actor, owner_ref=target, now_ts=now_ts, **{k: v for k, v in rparams.items() if k != "quotes"})}
        if kind == "project_archive":
            return self._project_archive(conn, target, rparams, now)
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
                before = self._pending_position_approval_routes(conn, now_ts, set(positions) | set(stale))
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
        if kind == "broadcast":
            return {"op": "broadcast.send", **self._broadcast_apply(conn, target, rparams, act_key, now_ts)}
        return self._holder_execute(conn, actor, position, target, rparams, now, now_ts)

    def _request_prepare(self, conn, actor, kind, target, rparams):
        """提交时的核对与锁定。unbind：目标是别人的、仍有效的绑定，锁定它的代次（批准时再核）；自己的绑定本人直接撤（第 0 档）。
        broadcast：正文必填（`target` 是标题）；需要具体行动的部分不放进广播，另外发给责任人。"""
        if kind == "workspace":
            self._workspace_check(conn, target, rparams)
            return
        if kind == "project_archive":
            if (actor != self._request_user() and not self._is_governance(conn, actor)
                    and not self._can_manage_project(conn, actor, target)):
                raise self.CoreError("forbidden", "只有本项目经理或组织管理者能申请归档或恢复",
                                     en="Only the project manager or Office governance can request archiving or restoration")
            archived = rparams.setdefault("archived", True)
            if type(archived) is not bool:
                raise self.CoreError("invalid_request", "archived 必须是布尔值", en="archived must be a boolean")
            row = conn.execute("SELECT version FROM projects WHERE project_ref=?", (target,)).fetchone()
            if row is None:
                raise self.CoreError("not_found", "找不到该项目", en="Project not found")
            rparams["project_version"] = row["version"]
            return
        if kind == "join":
            self._join_check(conn, target, actor, rparams)
            return
        if kind == "read_mail":
            ids = rparams.get("letter_ids")
            if not (isinstance(ids, list) and ids and all(isinstance(i, str) and i for i in ids)):
                raise self.CoreError("invalid_request", "letter_ids 要点名几封信", en="letter_ids must name the letters", field="letter_ids")
            if target in self._principals(actor, conn) or self._on_duty(conn, actor, target):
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
        row = conn.execute("SELECT actor, generation FROM bindings WHERE binding_id=? AND state='active' AND revoked_at IS NULL",
                           (target,)).fetchone()
        if row is None:
            raise self.CoreError("not_found", f"没有有效的绑定 {target!r}", en=f"There is no live binding {target!r}", field="target")
        expected = rparams.get("target_generation")
        if expected is not None and (type(expected) is not int or expected != row["generation"]):
            raise self.CoreError("conflict", "绑定已换代，请刷新后重新确认", en="Binding generation changed; refresh and confirm again", reason_code="binding_changed", expected=expected, current=row["generation"])
        if row["actor"] == actor:
            raise self.CoreError("invalid_request", "自己的绑定直接撤（binding.revoke），不用申请",
                                 en="revoke your own binding directly (binding.revoke); no request needed", reason_code="own_binding")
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
        if path is None and project_ref is None:
            raise self.CoreError("invalid_request", "工作区申请至少要填 path 或 project_ref",
                                 en="A workspace request needs path or project_ref", field="params")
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
                raise self.CoreError("conflict", "工作区映射在待批期间已变化",
                                     en="The workspace mapping changed while this request was pending",
                                     reason_code="workspace_changed", current_path=old_raw)
        if path is not None:
            if not isinstance(path, str) or not path.strip() or not Path(path).is_absolute():
                raise self.CoreError("invalid_request", "path 必须是绝对目录",
                                     en="path must be an absolute directory", field="path")
            resolved = Path(path).expanduser().resolve()
            if not resolved.is_dir():
                raise self.CoreError("invalid_request", "工作区目录不存在: %s" % resolved,
                                     en="The workspace directory does not exist: %s" % resolved,
                                     field="path")
            blocked = {Path("/").resolve(), native_resources.user_home().resolve(), self.home.resolve()}
            if resolved in blocked:
                raise self.CoreError("invalid_request", "不能用 /、用户家目录或 Office home 作为工作区",
                                     en="The root, your home directory and the Office home cannot be workspaces",
                                     field="path")
            test_root = os.environ.get("OFFICE_TEST_ROOT")
            if test_root and not resolved.is_relative_to(Path(test_root).resolve()):
                raise self.CoreError("invalid_request", "测试工作区必须位于 OFFICE_TEST_ROOT 内",
                                     en="A test workspace must live under OFFICE_TEST_ROOT", field="path")
            rparams["path"] = str(resolved)
            if old is not None and old != rparams["path"] and expected is None:
                affected = [row[0] for row in conn.execute(
                    "SELECT project_ref FROM project_refs WHERE kind='workspace' AND ref=?"
                    " ORDER BY project_ref", (target,))]
                raise self.CoreError("conflict", "工作区名已被其他项目映射；改指请先读取并填写 expected_path",
                                     en="This workspace name is already mapped; read it and send expected_path to repoint",
                                     reason_code="workspace_exists", current_path=old_raw,
                                     affected_projects=affected)
        elif old is None:
            raise self.CoreError("not_found", "工作区映射里没有工作区 %r" % target,
                                 en="The workspace mapping has no workspace %r" % target, field="target")
        if project_ref is not None:
            if not isinstance(project_ref, str) or not project_ref.strip():
                raise self.CoreError("invalid_request", "project_ref 必须是项目编号",
                                     en="project_ref must be a project reference", field="project_ref")
            if not conn.execute("SELECT 1 FROM projects WHERE project_ref=?", (project_ref,)).fetchone():
                raise self.CoreError("not_found", "没有项目 %r" % project_ref,
                                     en="There is no project %r" % project_ref, field="project_ref")
        return old, rparams.get("path")

    def _workspace_apply(self, conn, target, rparams):
        """Same authority lock and SQL transaction: validate, mount, publish the map last."""
        old, resolved = self._workspace_check(conn, target, rparams)
        project_ref = rparams.get("project_ref")
        if project_ref:
            conn.execute("INSERT OR IGNORE INTO project_refs(project_ref, kind, ref) VALUES(?, 'workspace', ?)",
                         (project_ref, target))
        if resolved is not None and old != resolved:
            try:
                storage.workspace_set(conn, target, resolved)
            except sqlite3.Error as exc:
                raise self.CoreError("busy", "工作区映射写入失败，请重试",
                                     en="The workspace map write failed; retry") from exc
        return {"op": "workspace.set", "workspace_ref": target,
                "path": resolved or old, "project_ref": project_ref}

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
             or re.fullmatch(r"(opencode)-(ses_[A-Za-z0-9]+)", binding_id))
        if not (m and binding_id == applicant):
            raise self.CoreError("invalid_request", "加入申请只能指向自己的候选会话", reason_code="join_self_only", field="target")
        surface, ref = m.groups()
        if surface == "pi":
            try:
                ref, _ = self._pi_session_ref(rparams["session_ref"], ref)
                rparams["session_ref"] = ref
            except (KeyError, OSError, ValueError, TypeError, AttributeError):
                raise self.CoreError("invalid_request", "Pi 会话文件与申请身份不符", reason_code="join_session_mismatch")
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
            is_position = actor and conn.execute(
                "SELECT 1 FROM position_holders WHERE position=?", (actor,)).fetchone()
            occupied = conn.execute(
                "SELECT 1 FROM bindings WHERE host_session_ref=? AND binding_id<>? AND state='active'"
                " AND revoked_at IS NULL AND binding_id NOT IN (SELECT position FROM position_holders)",
                (ref, binding_id)).fetchone()
            if (revoked and actor and re.fullmatch(r"employee-[0-9a-f]{32}", actor)
                    and not archived and not is_position and not occupied):
                rparams["rejoin_actor"] = actor
                rparams["rejoin_prev_generation"] = revoked["generation"]
                return surface, ref
            raise self.CoreError("conflict", "这个会话已经签发过身份", en="this session has already been issued an identity",
                                 reason_code="already_issued")
        return surface, ref

    def _unbind_apply(self, conn, binding_id, rparams, now, now_ts):
        """撤别人的绑定：执行时对照申请锁定的绑定事实，变了就指出冲突、申请留在原地；真正撤销复用 `_binding_revoke_apply`。"""
        row = conn.execute("SELECT generation FROM bindings WHERE binding_id=? AND state='active' AND revoked_at IS NULL",
                           (binding_id,)).fetchone()
        now_gen = row["generation"] if row is not None else None
        if (now_gen is None or now_gen != rparams["target_generation"]
                or self._last_binding_event(conn, binding_id) != rparams["target_binding_event"]):
            raise self.CoreError("conflict", f"绑定 {binding_id!r} 已变（申请时代次 {rparams.get('target_generation')}，现在 {now_gen}）：这条申请不再执行，请核实后重新提",
                                 en=f"binding {binding_id!r} changed since the request (generation {rparams.get('target_generation')} then, {now_gen} now); not executed",
                                 reason_code="binding_changed", expected=rparams.get("target_generation"), current=now_gen)
        vacate = conn.execute("SELECT 1 FROM position_holders WHERE position=?", (binding_id,)).fetchone() is not None
        return self._binding_revoke_apply(conn, binding_id, now_ms=self._now_ms(now_ts), now=now,
                                          vacate=vacate)

    def _broadcast_apply(self, conn, subject, rparams, act_key, now_ts):
        """全员广播：同一事务里经受控的系统信发给每个有绑定的人和每个岗位。用 FYI 标明无需行动（产品 §7）。"""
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

    def _request_letter(self, conn, to, ref, what, now_ts, *, approval_items=None, **fields):
        """申请相关的系统信（同一事务；按 种类 + 申请号 + 收件人 去重）。`what` 是文字文件里的键。"""
        if fields.get("kind") == "read_mail" and fields["target"] in self._principals(to, conn):
            return
        if conn.execute("SELECT 1 FROM handover_requests WHERE request_ref=? AND kind='join' AND applicant=?", (ref, to)).fetchone():
            return                                           # 新人还没有信箱：批复不写给他
        t = TEXT[what]
        fact, letter = self._request_notice_id(what, ref, to, fields.get("version", 1))
        self.system_letter(
            letter_id=letter, boxes=[to],
            subject=t["subject"].format(ref=ref, **fields), body=t["body"].format(ref=ref, **fields),
            need=t.get("need", ""), kind="request." + what, fact_key=fact, conn=conn, now_ts=now_ts,
            approval_items=approval_items)

    @staticmethod
    def _request_notice_id(what, ref, recipient, version):
        fact = f"request-{what}:{ref}:{recipient}"
        if what == "pending" and version > 1:
            fact += f":{version}"
        return fact, "request-" + hashlib.sha256(fact.encode("utf-8")).hexdigest()[:16]

    def _request_routes(self, conn, applicant, kind, target, items, now_ts, escalated=None, *, authority, person=None):
        """Each item goes to the first eligible tier: project manager, admin, then Boss."""
        operator, enabled, admins = authority
        user = (operator,) if operator else ()
        gov = admins if enabled else ()
        person = person or self._request_person(conn, applicant)
        routes = {}
        for item in items:
            routes[item[0]] = (None, ())
            managers = {g["subject_ref"] for g in self._project_grants(conn, item[1], now_ts)} if item[1] else set()
            for tier, candidates in enumerate((managers, gov, user)):
                if tier < (escalated or {}).get(item[0], 0):
                    continue
                # The final tier is the human Boss/operator, not a model session; quota
                # exhaustion of model hosts must never hide Boss App's pending approval.
                require_carrier = tier < 2
                valid, holders = [], set()
                for name in sorted(candidates):
                    holder = self._request_person(conn, name)
                    if (not holder or holder in holders or self._request_is_own(conn, name, applicant, person)
                            or kind == "read_mail" and target in self._principals(name, conn)):
                        continue
                    try:
                        self._request_hard_refusal(conn, name, kind, target)
                    except self.CoreError:
                        continue
                    if require_carrier and not self._responder_available(conn, name):
                        continue
                    if self._item_power(conn, name, item, now_ts, authority):
                        valid.append(name)
                        holders.add(holder)
                if valid:
                    routes[item[0]] = (tier, valid)
                    break
        return routes

    def _responder_available(self, conn, name):
        """Check whether a verified responder has an available carrier."""
        if self._delivery_unit_quota_blocked(conn, name):
            return False
        if self._is_position_address(conn, name):
            return True  # _request_person already verified the position's active carrier binding.
        return conn.execute(
            "SELECT 1 FROM bindings WHERE actor=? AND state='active' AND revoked_at IS NULL",
            (name,)).fetchone() is not None

    @staticmethod
    def _request_notice_groups(routes, approved=()):
        who = {}
        for item, (tier, recipients) in routes.items():
            if item not in approved:
                for recipient in recipients:
                    who.setdefault(recipient, {})[item] = tier
        return who

    def _request_notify(self, conn, ref, applicant, kind, target, reason, groups, now_ts, *, version=1):
        for name, mine in sorted(groups.items()):
            if name != applicant:
                self._request_letter(conn, name, ref, "pending", now_ts, applicant=applicant, kind=kind,
                                     target=target, reason=reason, items="、".join(TEXT["items"][i] for i in mine),
                                     version=version, approval_items=mine)

    def _pending_position_approval_routes(self, conn, now_ts, roles):
        roles = set(roles)
        if roles.intersection(self._governance_positions()):
            return self._pending_approval_routes(conn, now_ts)
        if not roles:
            return ()
        projects = {grant["project_ref"] for grant in self._project_grants(conn, now_ts=now_ts)
                    if grant["subject_ref"] in roles}
        return self._pending_approval_routes(conn, now_ts, projects=projects)

    def _pending_approval_routes(self, conn, now_ts, *, projects=None, from_notices=False):
        query = "SELECT r.* FROM handover_requests r WHERE r.state='pending' AND r.decider_ref IS NULL"
        args = ()
        if projects is not None:
            if not projects:
                return ()
            refs = json.dumps(sorted(projects))
            query += (" AND r.kind IN ('holder','retire','read_mail') AND ("
                      " json_extract(r.params_json,'$.create.position.project_ref') IN (SELECT value FROM json_each(?)) OR EXISTS"
                      " (SELECT 1 FROM position_holders p WHERE p.project_ref IN (SELECT value FROM json_each(?))"
                      " AND (p.position=r.position OR (r.kind='read_mail' AND p.holder=r.position))))")
            args = (refs, refs)
        rows = conn.execute(query, args).fetchall()
        if from_notices:
            return [(row, None) for row in rows]
        if not rows:
            return ()
        authority = self._approval_authority(conn)
        return [(row, self._approval_route(conn, row, now_ts, authority)[1]) for row in rows]

    def _approval_route(self, conn, row, now_ts, authority):
        result = json.loads(row["result_json"] or "{}")
        try:
            items = self._request_items(conn, row["kind"], row["position"], json.loads(row["params_json"]), now_ts)
        except self.CoreError:
            return result, {}, result.get("approved") or {}
        routes = self._request_routes(conn, row["applicant"], row["kind"], row["to_ref"], items, now_ts,
                                      result.get("escalated"), authority=authority, person=result.get("applicant_person"))
        return result, routes, self._valid_approvals(conn, result.get("approved") or {}, items, now_ts, authority)

    def _live_approval_notices(self, conn, ref, approved, reopened):
        # On expiry or reopening a partial decision, compare with the notice people actually saw.
        prefix = f"request-pending:{ref}:"
        key = "CASE WHEN json_valid(l.meta_json) THEN json_extract(l.meta_json,'$.fact_key') END"
        groups = {}
        for row in conn.execute(
            "SELECT s.box,s.state,s.state_reason,s.accepted_at,l.meta_json FROM letters l JOIN letter_states s USING(letter_id)"
            f" WHERE l.from_actor=? AND {key}>=? AND {key}<?"
            " AND s.state_reason IS NOT 'request_rerouted' ORDER BY l.rowid",
            (self.SYSTEM_MAIL_SENDER, prefix, prefix[:-1] + ";")):
            items = json.loads(row["meta_json"]).get("approval_items")
            if isinstance(items, dict) and items:
                items = {item: tier for item, tier in items.items() if item not in approved}
                if not items:
                    groups.pop(row["box"], None)
                    continue
                if row["accepted_at"] is not None or row["state"] != "delivered" or row["state_reason"] == "replied":
                    # A consumed notice cannot wake its approver for an item newly reopened.
                    items = {item: tier for item, tier in items.items() if item not in reopened}
            groups[row["box"]] = items
        return groups

    def _reroute_pending_approvals(self, conn, before, now_ts):
        """Replace changed assignments using the existing per-box letters."""
        if not before:
            return
        authority = self._approval_authority(conn)
        for row, old_routes in before:
            ref, previous = row["request_ref"], row["version"]
            result, routes, approved = self._approval_route(conn, row, now_ts, authority)
            old_approved = result.get("approved") or {}
            reopened = old_approved.keys() - approved.keys()
            from_notices = old_routes is None or bool(reopened)
            old = (self._live_approval_notices(conn, ref, approved, reopened) if from_notices else
                   self._request_notice_groups(old_routes, old_approved))
            new = self._request_notice_groups(routes, approved)
            if from_notices:
                new.pop(row["applicant"], None)
                if row["kind"] == "read_mail":
                    new = {box: items for box, items in new.items()
                           if row["to_ref"] not in self._principals(box, conn)}
            changed = {box for box in old.keys() | new.keys() if old.get(box) != new.get(box)}
            if not changed and approved == old_approved:
                continue
            if reopened:
                at = due.now() if now_ts is None else now_ts
                for box, items in new.items():
                    if box not in changed and reopened.intersection(items):
                        # The unaccepted notice may have left the batch while its item was approved.
                        pending = due.get(conn, due.due_key("batch", box))
                        if pending is None or pending["state"] != "armed" or pending["due_at"] > at:
                            due.arm_batch(conn, box, at, now_ts=at)
            for box in changed:
                fact, _ = self._request_notice_id("pending", ref, box, 1)
                # Versioned facts extend the exact box key with a colon. ";" ends that prefix range.
                key = "CASE WHEN json_valid(meta_json) THEN json_extract(meta_json,'$.fact_key') END"
                conn.execute("UPDATE letter_states SET state_reason='request_rerouted' WHERE box=?"
                             " AND state IN ('delivered','read') AND state_reason IS NOT 'replied'"
                             f" AND letter_id IN (SELECT letter_id FROM letters WHERE from_actor=? AND {key}=?"
                             f" UNION ALL SELECT letter_id FROM letters WHERE from_actor=? AND {key}>=? AND {key}<?)",
                             (box, self.SYSTEM_MAIL_SENDER, fact, self.SYSTEM_MAIL_SENDER, fact + ":", fact + ";"))
            version = previous + 1
            conn.execute("UPDATE handover_requests SET result_json=?,updated_at=?,version=? WHERE request_ref=?",
                         (self.canonical_json({**result, "approved": approved}), self._now(now_ts), version, ref))
            self._request_notify(conn, ref, row["applicant"], row["kind"], row["to_ref"], row["reason"],
                                 {box: new[box] for box in changed & new.keys()}, now_ts, version=version)

    def _holder_execute(self, conn, actor, position, target, rparams, now, now_ts):
        """holder 申请的执行（`request.create` 当场执行与 `request.decide` 批准共用，同一事务）：
        先核接任目标；带 `create` ⇒ 先建岗位（和项目）；再绑定，上岗信随绑定发出。"""
        tgt = self._holder_bind_target(conn, target, rparams, now_ts=now_ts)
        before = self._pending_position_approval_routes(conn, now_ts, (position,))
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
        岗位绑定失效、现任清空；信、Work、待办和岗位上的授权都留在岗位上，新任到岗后接着办。交还不做换任
        （不绑回任何旧会话）：任命接任人是另一件事，走申请。"""
        holder = conn.execute("SELECT holder FROM position_holders WHERE position=?", (position,)).fetchone()
        if actor != position and (holder is None or holder["holder"] != actor):
            raise self.CoreError("unauthorized_attempt", f"{actor!r} 不是 @{position} 的现任：只有现任本人能交还；任命接任人走申请",
                                 en=f"{actor!r} is not the current holder of @{position}; only the holder can step down, appointing a successor goes through a request",
                                 reason_code="not_holder", tier=2, ask="现任")
        now = self._now(now_ts)
        self._binding_revoke_apply(conn, position, now_ms=self._now_ms(now_ts), now=now, vacate=True)
        out = {"ok": True, "position": position, "vacated": True,
               "note": "岗位空缺：信、Work、待办和岗位授权仍在岗位上，新任到岗后接着办"}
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
