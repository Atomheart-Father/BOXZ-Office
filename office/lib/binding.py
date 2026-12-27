"""The controlled entry's identity facts: trusted context, bindings, capabilities, mailbox scope."""

from contextlib import nullcontext

from lib import host_discovery


class BindingOperations:
    """Identity facts of the controlled entry, on Core's transaction primitives."""

    # ---------------------------------------------------------------- 受控入口
    # trusted_ctx 只由受控入口填，提交时在事务里按当前事实重读。
    def _parse_trusted_ctx(self, ctx):
        if not isinstance(ctx, dict):
            raise self.CoreError("unauthorized_attempt", "缺少受控入口提供的 trusted_ctx", en="The trusted_ctx from the controlled entry is missing")
        actor = ctx.get("actor")
        binding_id = ctx.get("binding_id")
        generation = ctx.get("generation")
        instance = ctx.get("instance")
        if not isinstance(actor, str) or not actor:
            raise self.CoreError("unauthorized_attempt", "trusted_ctx.actor 必填", en="trusted_ctx.actor is required")
        if not isinstance(binding_id, str) or not binding_id:
            raise self.CoreError("unauthorized_attempt", "trusted_ctx.binding_id 必填", en="trusted_ctx.binding_id is required")
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
            raise self.CoreError("unauthorized_attempt", "trusted_ctx.generation 必须是正整数", en="trusted_ctx.generation must be a positive integer")
        if not isinstance(instance, str) or not instance:
            raise self.CoreError("unauthorized_attempt", "trusted_ctx.instance 必填", en="trusted_ctx.instance is required")
        out = {"actor": actor, "binding_id": binding_id, "generation": generation,
               "instance": instance,
               "channel_lifetime_ref": ctx.get("channel_lifetime_ref")}
        # 本会话引用只由入口给，只用于查自己这个会话绑了哪些岗位。
        if isinstance(ctx.get("host_session_ref"), str) and ctx.get("host_session_ref").strip():
            out["host_session_ref"] = ctx["host_session_ref"].strip()
        if ctx.get("source") is not None:
            out["source"] = ctx.get("source")
        if ctx.get("surface") is not None:
            out["surface"] = ctx.get("surface")
        if ctx.get("delivery_guard") is not None:
            out["delivery_guard"] = ctx.get("delivery_guard")
        if ctx.get("observed_process_birth") is not None:
            out["observed_process_birth"] = ctx["observed_process_birth"]
        return out

    def _verify_trusted_ctx(self, conn, ctx):
        """提交时**重读当前 Binding/代次/实例/撤权**（不是 accept 那一刻的缓存）。
        任一不符 → 拒绝且零副作用。返回已核 actor，供全部后续授权判定使用。"""
        row = conn.execute("SELECT * FROM bindings WHERE binding_id=?",
                           (ctx["binding_id"],)).fetchone()
        if row is None:
            raise self.CoreError("unauthorized_attempt",
                                 f"binding {ctx['binding_id']!r} 未登记（受控入口才能登记 Binding）", en=f"binding {ctx['binding_id']!r} is not registered (only a controlled entry registers a Binding)",
                                 binding_id=ctx["binding_id"])
        if row["state"] != "active" or row["revoked_at"] is not None:
            back = (f"office-cli join {ctx['binding_id']}" if host_discovery.checks_own_mail(row["host_session_ref"])
                    else "office_request_create(kind=join, reason=…)")
            raise self.CoreError("forbidden", f"这个会话已经下线。用 {back} 申请回来，批准后再试", en=f"This session is offline. Ask to come back with {back}, then retry once approved",
                                 reason_code="offline", binding_id=ctx["binding_id"])
        if row["actor"] != ctx["actor"]:
            raise self.CoreError("unauthorized_attempt",
                                 "这台 binding 当前属于别的 Actor（换绑/ABA 后旧 ctx 失效）", en="This binding now belongs to another Actor (the old ctx is void after a rebind)",
                                 binding_id=ctx["binding_id"])
        if row["generation"] != ctx["generation"]:
            raise self.CoreError("stale",
                                 f"binding 代次已变：请求 {ctx['generation']}，当前 {row['generation']}", en=f"The binding generation changed: request {ctx['generation']}, current {row['generation']}",
                                 binding_id=ctx["binding_id"], expected=ctx["generation"],
                                 current=row["generation"])
        if row["instance"] != ctx["instance"]:
            raise self.CoreError("unauthorized_attempt",
                                 "实例柄不符（旧实例/换进程的旧连接不得继续以本 Binding 提交）", en="Instance handle mismatch (an old instance or a replaced process may not keep submitting as this Binding)",
                                 binding_id=ctx["binding_id"])
        # 通道生命期（Codex 口径 1/2）：连接绑定**创建时的通道**，不是「收到时取最新」。
        # Binding 行有非空 channel_lifetime_ref 时，ctx 必须原样相符；
        # 同实例重连（新通道）会推进该字段，旧连接在此被拒（同实例换 channel 负例有测）。
        row_chan = row["channel_lifetime_ref"]
        if row_chan and row_chan != ctx.get("channel_lifetime_ref"):
            raise self.CoreError("unauthorized_attempt",
                                 "通道生命期不符（同一实例换了通道，旧连接不得继续以本 Binding 提交）", en="Channel lifetime mismatch (the instance changed channel; the old connection may not keep submitting as this Binding)",
                                 binding_id=ctx["binding_id"])
        self._check_actor(ctx["actor"])
        return ctx["actor"]

    # ---- Binding 事实（只有受控管理入口可写；员工进程不得自建被信任的 endpoint）
    def binding_revoke_op(self, actor, *, target=None, expect_generation=None, act_key, now_ts=None):
        """撤本人的绑定。别人绑定的撤销由已批准的申请调用同一写入。"""
        ctx = self._pending_ctx_ctx() or {}
        if target is None:
            target = ctx.get("binding_id")
        if expect_generation is None and target == ctx.get("binding_id"):
            expect_generation = ctx.get("generation")
        if not isinstance(target, str) or not target or type(expect_generation) is not int or expect_generation < 1:
            raise self.CoreError("invalid_request", "指定自己的绑定和代次",
                                 en="Specify one of your bindings and its generation.")
        params = {"target": target, "expect_generation": expect_generation}
        with self._authority_lock(), self._txn() as conn:
            row = conn.execute("SELECT generation FROM bindings WHERE binding_id=? AND actor=?",
                               (target, actor)).fetchone()
            if row is None:
                raise self.CoreError("unauthorized_attempt", "撤销别人的绑定需要组织审批",
                                     en="Revoking another person's binding requires an organization request.",
                                     reason_code="organization_request_required", permission_tier=3)

            def act():
                if row["generation"] != expect_generation:
                    raise self.CoreError("stale", "绑定代次已变",
                                         en="The binding generation changed.",
                                         reason_code="generation_changed", current=row["generation"])
                now_ms = self._now_ms(now_ts)
                return self._binding_revoke_apply(conn, target, now_ms=now_ms, now=self._now_from_ms(now_ms))

            return self.storage.once(conn, actor, "binding.revoke", act_key, params, now_ts, act)

    def binding_register(self, binding_id, actor, generation, instance, *,
                         channel_lifetime_ref=None, host_session_ref=None,
                         installed_at=None, now_ts=None):
        """登记/更新一条 Binding 事实（受控调用方专用）。同键同参幂等；代次推进是真实变更。

        host_session_ref（admin 135101，可空）：宿主会话引用（来自 routes 的 pi_session，
        如 `pi:<uuid>@<cwd>`），随 registered/rebound/revoked 写入 binding_events 同名列，
        使 `binding(host_session, at)` 完全由 Core 事实回答（不另建表、不用现役顶替）。
        """
        with self._authority_lock():
            if not isinstance(binding_id, str) or not binding_id:
                raise self.CoreError("invalid_request", "binding_id 必填", en="binding_id is required")
            self._check_actor(actor)
            if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
                raise self.CoreError("invalid_request", "generation 必须是正整数", en="generation must be a positive integer")
            if not isinstance(instance, str) or not instance:
                raise self.CoreError("invalid_request", "instance 必填", en="instance is required")
            # Codex 182055：同一转换只用**一次**时间采样；文本时间和毫秒列都由它派生。
            now_ms = self._now_ms(now_ts)
            now = self._now_from_ms(now_ms)
            with self._txn() as conn:
                return self._binding_register_apply(
                    conn, binding_id, actor, generation, instance,
                    channel_lifetime_ref=channel_lifetime_ref, host_session_ref=host_session_ref,
                    installed_at=installed_at, now_ms=now_ms, now=now)

    @staticmethod
    def _binding_high_water(conn, binding_id):
        return conn.execute(
            "SELECT COALESCE(MAX(generation), 0) FROM ("
            " SELECT generation FROM bindings WHERE binding_id=? UNION ALL"
            " SELECT generation FROM binding_events WHERE binding_id=?)",
            (binding_id, binding_id)).fetchone()[0]

    def _binding_register_apply(self, conn, binding_id, actor, generation, instance, *,
                                channel_lifetime_ref=None, host_session_ref=None,
                                installed_at=None, now_ms, now):
        """在**调用方事务**里写一条 Binding 事实。"""
        row = conn.execute("SELECT * FROM bindings WHERE binding_id=?", (binding_id,)).fetchone()
        same_binding = (row is not None and row["state"] == "active" and row["revoked_at"] is None
                        and row["actor"] == actor and row["generation"] == generation
                        and row["instance"] == instance and row["host_session_ref"] == host_session_ref)
        if same_binding and row["channel_lifetime_ref"] == channel_lifetime_ref:
            return {"ok": True, "binding_id": binding_id, "actor": actor,
                    "generation": generation, "instance": instance, "state": "active",
                    "channel_lifetime_ref": channel_lifetime_ref,
                    "host_session_ref": host_session_ref, "changed": False}
        high_water = self._binding_high_water(conn, binding_id)
        # A previously unset channel can be fixed when the same holder first attaches.
        # This only narrows the set of connections accepted at this generation.
        initial_channel = same_binding and not row["channel_lifetime_ref"] and bool(channel_lifetime_ref)
        if generation < high_water or (generation == high_water and not initial_channel):
            raise self.CoreError("stale", "绑定变更需要更高代次",
                                 en="Changes to a binding require a higher generation",
                                 binding_id=binding_id)
        if row is not None and host_session_ref and row["host_session_ref"] == host_session_ref and row["actor"] != actor:
            raise self.CoreError("conflict", "原生会话已绑定另一身份",
                                 en="The native session is registered to another identity",
                                 binding_id=binding_id)
        conn.execute(
            "INSERT INTO bindings(binding_id, actor, generation, instance,"
            " channel_lifetime_ref, host_session_ref, state, installed_at, updated_at, revoked_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,NULL)"
            " ON CONFLICT(binding_id) DO UPDATE SET actor=excluded.actor,"
            " generation=excluded.generation, instance=excluded.instance,"
            " channel_lifetime_ref=excluded.channel_lifetime_ref,"
            " host_session_ref=excluded.host_session_ref, state='active',"
            " updated_at=excluded.updated_at, revoked_at=NULL",
            (binding_id, actor, generation, instance, channel_lifetime_ref, host_session_ref,
             "active", installed_at or now, now))
        # R2 C（admin 124418）：每次真实变更追一条 binding_events 事实。
        # 首次登记 = registered；同键换代次/实例/通道 = rebound；从 revoked 重启用亦记。
        event_op = "registered" if row is None else "rebound"
        conn.execute(
            "INSERT INTO binding_events(binding_id, actor, op, generation, instance,"
            " channel_lifetime_ref, acted_at, acted_at_ms, prev_generation, prev_instance,"
            " prev_channel_lifetime_ref, host_session_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (binding_id, actor, event_op, generation, instance, channel_lifetime_ref or "",
             now, now_ms,
             row["generation"] if row is not None else None,
             row["instance"] if row is not None else None,
             (row["channel_lifetime_ref"] or "") if row is not None else None,
             host_session_ref or ""))
        self._release_pending_mail(conn, [(binding_id, generation)], now_ms / 1000)
        return {"ok": True, "binding_id": binding_id, "actor": actor,
                "generation": generation, "instance": instance, "state": "active",
                "host_session_ref": host_session_ref, "changed": True}

    def binding_revoke(self, binding_id, now_ts=None):
        with self._authority_lock():
            # Codex 182055：同一转换只用**一次**时间采样；文本时间和毫秒列都由它派生。
            now_ms = self._now_ms(now_ts)
            now = self._now_from_ms(now_ms)
            with self._txn() as conn:
                return self._binding_revoke_apply(conn, binding_id, now_ms=now_ms, now=now)

    def _binding_revoke_apply(self, conn, binding_id, *, now_ms, now, vacate=False, reroute=True):
        """在**调用方事务**里撤销一条 Binding（W432 P2 抽出，行为与 binding_revoke 逐字一致）。"""
        row = conn.execute("SELECT * FROM bindings WHERE binding_id=?", (binding_id,)).fetchone()
        if row is None:
            raise self.CoreError("not_found", f"binding {binding_id!r} 未登记", en=f"binding {binding_id!r} is not registered")
        if row["state"] == "revoked":
            return {"ok": True, "binding_id": binding_id, "state": "revoked", "changed": False}
        now_ts = now_ms / 1000
        before = self._pending_position_approval_routes(conn, self._positions_of(conn, row["actor"]))
        conn.execute("UPDATE bindings SET state='revoked', revoked_at=?, updated_at=?"
                     " WHERE binding_id=?", (now, now, binding_id))
        if vacate:
            conn.execute("UPDATE position_holders SET holder=NULL, updated_at=? WHERE position=?", (now, binding_id))
        conn.execute(
            "INSERT INTO binding_events(binding_id, actor, op, generation, instance,"
            " channel_lifetime_ref, acted_at, acted_at_ms, prev_generation, prev_instance,"
            " prev_channel_lifetime_ref, host_session_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (binding_id, row["actor"], "revoked", row["generation"], row["instance"],
             row["channel_lifetime_ref"] or "", now, now_ms,
             row["generation"], row["instance"], row["channel_lifetime_ref"] or "",
             (row["host_session_ref"] or "") if "host_session_ref" in row.keys() else ""))
        if reroute:
            self._reroute_pending_approvals(conn, before, now_ts)
        return {"ok": True, "binding_id": binding_id, "state": "revoked", "changed": True}

    def capabilities(self, actor, *, conn=None):
        """报告当前审批身份和项目管理能力。业务动作仍在提交事务里按项目验证。"""
        with nullcontext(conn) if conn is not None else self._txn(read_only=True) as conn:
            administrator = self._is_governance(conn, actor)
            management = bool(self._managed_project_refs(conn, actor))
        return {"ok": True, "actor": actor, "governance": administrator,
                "management": management, "actions": {"project.manage": management}}
