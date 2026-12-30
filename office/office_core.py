"""Office Core: the controlled entry, one transaction per business action, and the due facts."""
import contextlib
import contextvars
import hashlib
import inspect
import json
import math
import re
import sqlite3
import threading
import time
import traceback
from functools import partial
from pathlib import Path

import storage
import position_knowledge
import work_business
import work_flow
from lib import work_once, work_periodic
import work_release
import work_result
import work_runnable
from delivery import due as delivery_due
from lib import backups, managed_skills, shared_tools, watchdog
from lib.alerts import AlertOperations
from lib.binding import BindingOperations
from lib.fields import BOOL, fields
from lib.handover import HandoverOperations
from lib.mail import MailOperations
from lib.position import PositionOperations
from lib.project_documents import DocumentOperations
from lib.resource import ResourceOperations, record_skill_use
from lib.round import RoundOperations
from lib.work_usage import UsageOperations
from storage import canonical_json
from work_result import digest_change_set, scope_covers


CODES = (
    "invalid_request",     # 结构不合法（缺字段、引用形态错、自引/成环）
    "unauthorized_attempt",  # 身份/授权不成立
    "out_of_scope",        # 目标不在授权范围内
    "forbidden",           # 有权但被明确禁止（如授权已撤销）
    "stale",               # 目标/授权版本已变（并发基线不符）
    "conflict",            # 同键异参 / 重复动作异参 / 目标已被他人推进
    "work_version_required",  # 公开 Work 写口缺少有效 CAS 版本
    "insufficient_evidence",  # 有资格但材料不够（不得折算成 accept/return）
    "not_found",           # 引用不存在
    "capability_missing",  # 当前来源无法提供该一致性读取
    "workspace_map_invalid",  # 旧 workspace-map.json 读不懂：原样保留，不导入
    "workspace_map_unavailable",  # SQLite 工作区映射库不可读/未迁移
    "workspace_map_missing",  # 旧快照没有配套映射
    "internal",            # 程序错误：不是请求的问题，重试也没用
    "busy",                # 数据库锁竞争未完成事务，可沿幂等协议重发
    "outcome_unknown",     # 原生文件可能已写入，完成回执尚未确认
    "shared_tool_failed",  # 共享工具自己没跑成；报错里写着找谁
    # 存储打开阶段的三种拒绝：现役库不是当前 schema / 读不了 / 初始化后校验失败。
    # 它们是"这个家现在不能用"的诚实答案，不该被折成别的类别，也不该让进程崩掉。
    "schema_version_mismatch",
    "schema_unavailable",
    "schema_initialization_failed",
)


class CoreError(Exception):
    """受控拒绝：code 是机器可判的拒绝类别，message 给人看，detail 带可复核上下文。

    中英两句在抛出处一起写（en=）；交给员工时由宿主按该员工的会话语言选一句（`text(locale)`），
    线路上只出现一种语言。没写英文的旧调用退回中文。
    """

    def __init__(self, code, message, en=None, **detail):
        if code not in CODES:
            raise AssertionError(f"unknown core error code: {code}")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.message_en = en
        self.detail = detail

    def text(self, locale="zh"):
        return self.message_en if locale == "en" and self.message_en else self.message


#: 正文不得携带的身份/控制键 —— 它们只能由受控入口在 open 时固定。
_IDENTITY_KEYS = ("actor", "binding_id", "generation", "instance",
                  "trusted_ctx", "channel_lifetime_ref", "surface", "delivery_guard",
                  "host_session_ref", "session_ref")
#: 权威时点由服务端时钟给，不由正文给。
_CONTROL_KEYS = ("now_ts",)

PROJECT_MANAGE = "project.manage"

from lib.mail import SYSTEM_MAIL_SENDER, letter_meta, letter_read_accepts

WORK_ACTIVE = "Active"
WORK_DONE = "Done"
WORK_CANCELLED = "Cancelled"
#: 交付状态里"这一份算数"的那个值（有效交付）。
SUB_EFFECTIVE = "effective"

#: 读 op：act_key 被 pop（读不写动作账本）。
_HANDLE_READ_OPS = frozenset({"office.context", "office.lookup", "letter.read", "work.runnable", "work.read",
                              "work.list", "work.get", "knowledge.read", "letter.pending",
                              "resource.inventory", "usage.read", "release.status", "request.list",
                              "round.owner.show", "round.payload", "position.profile"})

#: One step ends here and the session may stop, so the answer names the Work it still holds. Recording or changing
#: Work and saving a draft happen in the middle of a job: naming it then would only talk over what is being done.
_OPEN_WORK_OPS = frozenset({"letter.send", "request.create", "coord.respond", "work.publish", "work.review"})
#: The same Work is named at most this often (seconds): one that can move on, and one left waiting for this long.
OPEN_WORK_EVERY, OPEN_WAIT_EVERY = 3600, 86400
#: The answers that let someone start on a job. What their position learned for it comes along.
_KNOWLEDGE_OPS = frozenset({"work.create", "work.update", "work.get", "work.list", "letter.read"})
#: And the project's documents. A list of Work opens no job.
_DOCUMENT_OPS = _KNOWLEDGE_OPS - {"work.list"}
#: Where a session that was already open hears of a shared tool registered since: the opening context, or its next job.
_SHARED_TOOL_OPS = _KNOWLEDGE_OPS | {"office.context"}

def read_only_request(request, ctx):
    """The read contract has one exception: opening an inbox letter may accept it."""
    op = request.get("op")
    return op in _HANDLE_READ_OPS and not (op == "letter.read" and letter_read_accepts(
        request.get("letter_id"), request.get("direction", "inbox"), request.get("accept_on_read"), ctx.get("surface")))
#: 由受控入口提供的字段，不算正文必填。

#: 唯一分派表。未列即 invalid_request —— 闭集，不暴露 `_` 前缀。
_HANDLE_OPS = {
    "office.context": "office_context",
    "office.locale.set": "office_locale_set",
    "office.lookup": "office_lookup",
    "binding.revoke": "binding_revoke_op",
    "handover.return": "handover_return",
    "request.create": "request_create",
    "request.list": "request_list",
    "request.admin_set": "request_admin_set",
    "request.decide": "request_decide",
    "request.withdraw": "request_withdraw",
    "request.revoke": "request_revoke",
    "release.record": "release_record",
    "usage.record": "usage_record",
    "usage.read": "usage_read",
    "release.status": "release_status",
    "project.create": "project_create",
    "identity.deactivate": "identity_deactivate",
    "position.retire": "position_retire",
    "position.profile": "position_profile",
    "position.duties.set": "position_duties_set",
    "delivery.batch_window.set": "delivery_batch_window_set",
    "knowledge.read": "knowledge_read",
    "knowledge.update": "knowledge_update",
    "document.update": "document_update",
    "resource.inventory": "resource_inventory",
    "resource.mcp_scan": "resource_mcp_scan",
    "resource.visibility": "resource_visibility",
    "letter.send": "letter_send",
    "letter.read": "letter_read",
    "letter.pending": "letter_pending",
    "letter.archive": "letter_archive",
    "letter.archive_completed": "letter_archive_completed",
    "letter.revise": "letter_revise",
    "letter.retract": "letter_retract",
    # Boss 接手投递监督兜底告警：只写既有 letter.accept 回执，不另立状态。
    "delivery.takeover": "delivery_takeover",
    "work.runnable": "work_runnable",
    "work.list": "work_list",
    "work.get": "work_get",
    "work.create": "work_create",
    "work.update": "work_update",
    "work.withdraw": "work_withdraw",
    "coord.respond": "coord_respond",
    "work.publish": "work_publish",
    "work.read": "work_read",
    "work.review": "work_review",
    "host.event": "host_event",
    # 轮：谁在投、投到哪一步。选信在 `delivery/selection.py`；这里只判权与落库。
    "round.begin": "round_begin",
    "round.owner.register": "round_owner_register",
    "round.owner.revoke": "round_owner_revoke",
    "round.owner.show": "round_owner_show",
    "round.run.begin": "round_run_begin",
    "round.consume": "round_consume",
    "round.settle": "round_settle",
    "round.run.end": "round_run_end",
    "round.recover": "round_recover",
    "round.record_admission": "round_record_admission",
    "round.record_payload": "round_record_payload",
    "round.authorize_send": "round_authorize_send",
    "round.payload": "round_payload",
}

#: 轮 op：靠轮令牌判权，`act_key` 不参与。
_ROUND_OPS = frozenset(op for op in _HANDLE_OPS if op.startswith("round."))

def check_ref(ref, what):
    # Workspaces and grants are logical names, including older names with empty segments.
    try:
        return work_result.check_ref_shape(ref, what=what, path=False)
    except work_result.ResultRefused as exc:
        raise CoreError(exc.code, exc.message, en=exc.en) from exc


def check_box_name(name, field="mailbox"):
    if (not isinstance(name, str) or not name or len(name) > 200 or name in (".", "..")
            or any(c in name for c in "/\\\x00\r\n")):
        raise CoreError("invalid_request", "信箱地址须为单个名称",
                        en="A mailbox address must be a single name", field=field)
    return name




LOCALES = ("zh", "en")


_TXN_CORE = contextvars.ContextVar("office_txn_core", default=None)


class Core(BindingOperations, PositionOperations, MailOperations, AlertOperations,
           HandoverOperations, RoundOperations, ResourceOperations, UsageOperations, DocumentOperations):
    """Office Core。home 显式传入（测试与真实运行都不依赖导入期常量）。"""

    #: 显式 mixin 契约：这些是 Core 拥有的规则/事实引用，不是复制的策略。
    CoreError = CoreError
    _check_box_name = staticmethod(check_box_name)
    CODES = CODES
    check_ref = staticmethod(check_ref)

    canonical_json = staticmethod(canonical_json)
    digest_change_set = staticmethod(digest_change_set)
    scope_covers = staticmethod(scope_covers)

    # ================================================================ 基础设施
    def __init__(self, home, governance_actors=None):
        self.home = Path(home)
        self.db_path = self.home / "office_core.db"
        self.storage = storage.Storage(self.db_path, txn_context=self._core_txn_context)
        # Fresh homes reserve office.admin. Authority still requires an appointed holder.
        if governance_actors is None:
            _cfg = self._config()
            _raw = _cfg.get("governance_actors", ["office.admin"])
            governance_actors = ([g for g in _raw if isinstance(g, str) and g.strip()]
                                 if isinstance(_raw, list) else ())
        self._gov_static = set(governance_actors or ())
        #: 受控入口在本线程挂上的 pending trusted_ctx；`_txn` 每个事务开头按当前事实重读它。
        self._pending_ctx = threading.local()
        #: actor -> {letter_id: when `letter.pending` first named it}. Lost on a restart, which only names a letter twice.
        self._told = {}

    @classmethod
    def _active_txn_core(cls):
        return _TXN_CORE.get()

    @contextlib.contextmanager
    def _core_txn_context(self):
        token = _TXN_CORE.set(self)
        try:
            yield
        finally:
            _TXN_CORE.reset(token)

    @contextlib.contextmanager
    def _txn(self, read_only=False):
        """Open the storage-owned transaction, then recheck trusted identity on that same connection.

        The storage layer owns the SQLite connection, lock, begin/commit/rollback and busy
        translation. Core keeps the access invariant here: every business read/write verifies the
        pending trusted context after BEGIN and before the caller can inspect or mutate facts.
        """
        try:
            with self.storage.transaction(read_only=read_only) as conn:
                self._verify_pending_actor(conn)
                yield conn
        except storage.StorageError as exc:
            raise CoreError(exc.code, exc.message, en=exc.message_en, **exc.detail) from exc

    def _verify_pending_actor(self, conn):
        """在事务开头重读 pending trusted_ctx（若有），返回已核 actor。无 pending → None。

        使「入口校验一次」不会把已撤权/已换绑的旧 ctx 带进提交。
        """
        ctx = getattr(self._pending_ctx, "ctx", None)
        if ctx is None:
            return None
        return self._verify_trusted_ctx(conn, ctx)

    def _with_pending(self, tc, fn):
        """把 trusted_ctx 挂为 pending 后运行 fn：fn 内每个事务都会重读 Binding。"""
        prev = getattr(self._pending_ctx, "ctx", None)
        self._pending_ctx.ctx = tc
        try:
            return fn()
        finally:
            self._pending_ctx.ctx = prev

    def _pending_ctx_ctx(self):
        """进入本线程的受控上下文（含入口固定的 source/surface），没有则 None。"""
        return getattr(self._pending_ctx, "ctx", None)

    # ---------------------------------------------------------------- 时钟与工具
    def _now(self, now_ts=None):
        return time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(time.time() if now_ts is None else now_ts))

    def _now_ms(self, now_ts=None):
        """本机毫秒。`now_ts` 给了就用它（同一转换只采样一次，文本时间与毫秒列同源）。"""
        if now_ts is None:
            return int(time.time() * 1000)
        if isinstance(now_ts, (int, float)) and now_ts > 1e12:
            return int(now_ts)
        return int(float(now_ts) * 1000)

    def _now_from_ms(self, ms):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000.0))

    def _next_ref(self, conn, table, prefix, col):
        """`<prefix>-<n>`：n 是那张表里该列的下一个序号（主键冲突由调用方重试）。"""
        row = conn.execute("SELECT COUNT(*) AS n FROM %s" % table).fetchone()
        return "%s-%d" % (prefix, int(row["n"]) + 1)

    def _check_actor(self, actor):
        if not isinstance(actor, str) or not actor.strip() or any(c.isspace() for c in actor):
            raise CoreError("unauthorized_attempt", "actor 必须是已登记的非空名字",
                            en="actor must be a registered, non-empty name", actor=actor)
        return actor

    def _is_registered_principal(self, ref, conn, *, position_only=False):
        """Registration comes from the current bindings, positions and configured governance names."""
        if self._is_position_address(conn, ref):
            return True
        if position_only or not isinstance(ref, str) or not ref or ref == "office.admin":
            return False
        return ref in self._gov_static or conn.execute(
            "SELECT 1 FROM bindings WHERE actor=? AND state='active' AND revoked_at IS NULL LIMIT 1",
            (ref,)).fetchone() is not None

    # ---------------------------------------------------------------- 治理与授权
    def _governance_positions(self):
        return self._gov_static

    def _governance_actors(self, conn):
        """在调用方事务内读取配置的治理岗位及其当前有效任职。"""
        out = set()
        for ref in self._governance_positions():
            if self._is_position_address(conn, ref):
                holders = self._live_holders(conn, ref)
                if holders:
                    out.update(holders)
                    out.add(ref)
        return out

    @staticmethod
    def _live_holders(conn, position):
        """这个岗位此刻的现任（以 `position_holders` 为准；没有活绑定就不产生治理）。"""
        rows = conn.execute(
            "SELECT b.actor FROM position_holders p"
            " JOIN bindings b ON b.actor = p.holder"
            "  AND b.state = 'active' AND b.revoked_at IS NULL"
            " WHERE p.position = ?", (position,)).fetchall()
        return [r["actor"] for r in rows if r["actor"]]

    def _is_governance(self, conn, actor):
        """这个 actor 此刻是不是治理身份（权威判据见 `_governance_actors`）。"""
        if not actor:
            return False
        return actor in self._governance_actors(conn)

    _is_position_address = staticmethod(work_result.is_position)

    def _runs_office(self, conn, actor):
        """老板或在任管理员。"""
        return actor == self._request_user() or self._is_governance(conn, actor)

    _authority_lock_timeout = 3.0

    @contextlib.contextmanager
    def _authority_lock(self):
        """Hold the shared explicit-home config/routes commit lock for authority changes."""
        with storage.config_commit_lock(self.home, timeout=self._authority_lock_timeout) as acquired:
            if not acquired:
                raise CoreError("busy", "配置提交锁暂不可用，可重试",
                                en="The shared config commit lock is unavailable; retry")
            yield

    # ---------------------------------------------------------------- 正文校验
    @staticmethod
    def _normalize_blank_optionals(fn, payload, skip_first=1):
        """可选参数（签名默认 None）被填空白串 ⇒ 等同缺省（丢掉该键），不静默当成空值过滤。"""
        params = list(inspect.signature(fn).parameters.values())[skip_first:]
        optional = {p.name for p in params
                    if p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)
                    and p.default is None}
        out = dict(payload)
        for k in list(out):
            if k in optional and isinstance(out[k], str) and not out[k].strip():
                del out[k]
        return out

    @staticmethod
    def _validate_payload(fn, payload, skip_first=1, satisfied=()):
        """按目标方法**签名**校请求正文字段：缺必填或带未知 ⇒ `invalid_request`（点名字段）。"""
        params = list(inspect.signature(fn).parameters.values())[skip_first:]
        allowed = {p.name for p in params
                   if p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)}
        required = {p.name for p in params
                    if p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)
                    and p.default is p.empty}
        required -= set(satisfied)
        unknown = sorted(k for k in payload if k not in allowed)
        if unknown:
            raise CoreError("invalid_request",
                            f"请求含未知字段 {unknown}（操作 {fn.__name__}）。工具说明里有这些字段的话，重启这个会话，换上新版邮局工具",
                            en=f"The request has unknown fields {unknown} (operation {fn.__name__}). If your tools list them,"
                               " restart this session to load the current Office tools",
                            unknown=unknown)
        missing = sorted(r for r in required if r not in payload)
        if missing:
            raise CoreError("invalid_request",
                            f"请求缺少必填字段 {missing}（操作 {fn.__name__}）",
                            en=f"The request is missing required fields {missing} (operation {fn.__name__})",
                            missing=missing)

    # ================================================================ 受控统一入口
    def handle(self, request, trusted_ctx, *, temporary_work=False):
        """受控统一入口。身份只来自 trusted_ctx；正文不得携带/覆盖任何身份字段。

        返回业务结果（`ok` 为真时由入口包成 `ok`+`result`）；拒绝抛 `CoreError`，由入口包成
        `ok:false`+`code`+`message`。传输层的“结果未知”不在这一层。
        """
        if not isinstance(request, dict):
            raise CoreError("invalid_request", "request 必须是对象", en="request must be an object")
        tc = self._parse_trusted_ctx(trusted_ctx)
        for key in _IDENTITY_KEYS + _CONTROL_KEYS:
            if key in request:
                raise CoreError("invalid_request",
                                f"请求正文不得携带身份/控制字段 {key!r}"
                                f"（身份由受控入口提供，权威时点由服务端时钟提供）",
                                en=f"The request body may not carry identity/control field {key!r} "
                                   f"(identity comes from the controlled entry, authoritative time "
                                   f"from the server clock)",
                                field=key)
        op = request.get("op")
        if not isinstance(op, str) or not op:
            raise CoreError("invalid_request", "请求缺少 op", en="the request has no op")
        internal = sorted(k for k in request if k.startswith("_"))
        if internal:
            raise CoreError("invalid_request",
                            f"请求不得携带内部/fixture 字段 {internal}",
                            en=f"The request may not carry internal/fixture fields {internal}",
                            internal=internal)
        method = _HANDLE_OPS.get(op)
        if not method:
            raise CoreError("invalid_request", f"未知或不允许的操作 {op!r}",
                            en=f"Unknown or disallowed operation {op!r}", op=op)
        payload = {k: v for k, v in request.items() if k != "op"}
        if op not in _HANDLE_READ_OPS and op not in _ROUND_OPS and "act_key" not in payload:
            raise CoreError("invalid_request", f"{op} 需要 act_key（幂等键）",
                            en=f"{op} needs an act_key (idempotency key)")
        # 读 op 与靠轮令牌判权的 op 不收 `act_key`；不剥它就会落到方法签名上 ⇒ 一条本来合法的
        # `round.*` 请求被这个纯记账字段挡成 invalid_request。
        if op in _HANDLE_READ_OPS or op in _ROUND_OPS:
            payload.pop("act_key", None)
        self._validate_payload(getattr(self, method), payload)
        payload = self._normalize_blank_optionals(getattr(self, method), payload)
        if temporary_work:
            payload["_temporary"] = True
        # 先核一次（未知/未登记 Binding 立刻拒），再把 ctx 挂为 pending：业务方法的每个事务
        # 都会在开头按当前事实重读它（闭合「校验一次、提交时已撤权」的窗）。
        with self._txn(read_only=True) as conn:
            actor = self._verify_trusted_ctx(conn, tc)
        result = self._with_pending(tc, lambda: getattr(self, method)(actor, **payload))
        delivers = op == "work.publish" and payload.get("final") or op == "work.create" and payload.get("result")
        ends_step = delivers or op in _OPEN_WORK_OPS and op != "work.publish"
        beside = [partial(self._with_knowledge, tc, actor, op, payload)] if op in _KNOWLEDGE_OPS else []
        if op in _DOCUMENT_OPS:
            beside.append(partial(self._with_documents, tc, actor, op, payload))
        if ends_step or op == "work.create":
            beside.append(partial(self._open_work, tc, actor, listing=not ends_step))
        if delivers:
            beside.append(partial(self._with_knowledge_note, actor))
        if op in _SHARED_TOOL_OPS and not payload.get("summary"):
            beside.append(partial(self._with_shared_tools, tc, actor, opening=op == "office.context"))
        if temporary_work or not beside or actor == self._request_user():
            return result
        for add in beside:
            try:
                result = add(result)
            except Exception:                   # noqa: BLE001  The operation itself has already committed.
                traceback.print_exc()
        return result

    def office_locale_set(self, actor, *, locale, act_key):
        """Boss-only backend locale truth: atomically persist `panel.locale`. Idempotent per act_key."""
        self._check_actor(actor)
        if actor != self._request_user():
            raise CoreError("unauthorized_attempt", "只有用户能设置后端语言",
                            en="Only the Boss can set the backend locale", reason_code="user_required")
        if locale not in LOCALES:
            raise CoreError("invalid_request", "locale 只能是 zh / en",
                            en="locale must be zh or en", field="locale")
        if not isinstance(act_key, str) or not act_key:
            raise CoreError("invalid_request", "act_key 必填", en="act_key is required")
        params = {"locale": locale}
        with self._authority_lock():
            with self._txn() as conn:
                replay, digest = self.storage.action_replay(conn, actor, "office.locale.set", act_key, params)
                if replay is not None:
                    return replay
                cfg = self._config()
                panel = cfg.get("panel") if isinstance(cfg.get("panel"), dict) else {}
                cfg["panel"] = {**panel, "locale": locale}
                storage._atomic_config_write(
                    self.home / "config.json",
                    (json.dumps(cfg, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
                result = {"ok": True, "locale": locale}
                self.storage.record_action(conn, actor, "office.locale.set", act_key, digest, result, None)
                return result

    # ================================================================ 合批读者（只读）
    def due_consumers(self, conn, unit):
        """一个合批单元此刻的**合法读者**（`delivery.worker.BatchHandler` 的 `consumers`）。

        普通箱：读者就是它自己。岗位箱：读者是**此刻承载它的活会话所属的人**；没有现任就返回空表，
        投递侧据此把到期项推后等待（岗位的信等合法现任），而不是发给谁都不知道的一群人。

        只读、使用与信箱登记相同的判据。
        """
        if not isinstance(unit, str) or not unit:
            return []
        if self._is_position_address(conn, unit):
            return self._live_holders(conn, unit)
        return [unit] if self._is_registered_principal(unit, conn) else []

    # ================================================================ Work 三入口
    def _artifact_root(self):
        """成果库根：`<home>/artifacts`。内容寻址的字节在这里，别处不另存一份。"""
        return Path(self.home) / "artifacts"

    def _can_manage_project(self, conn, actor, project_ref):
        """同一事务内按确切项目、本人及现任岗位判项目管理权。"""
        return bool(project_ref and self._managed_project_refs(conn, actor, project_ref))

    def _managed_project_refs(self, conn, actor, project_ref=None):
        if not actor:
            return set()
        managers = self._project_managers(conn, project_ref)
        return {managers[position] for position in managers.keys() & work_result.principals(conn, actor)}

    @classmethod
    def _project_managers(cls, conn, project_ref=None):
        """经理岗和它管的项目 `{岗位: 项目}`：管理权记在岗位上，谁在任谁管。**唯一**的取值处。"""
        active = cls._active_txn_core()
        governance = active._governance_positions() if active is not None else ()
        return {position: project for position, project in conn.execute(
            "SELECT position, project_ref FROM position_holders WHERE manager AND project_ref IS NOT NULL"
            " AND (? IS NULL OR project_ref=?) ORDER BY position", (project_ref, project_ref)) if position not in governance}

    def _position_management_project(self, conn, position, *, project_ref=None):
        """返回普通岗位所属项目。组织岗位和经理岗走组织审批。"""
        row = conn.execute("SELECT project_ref FROM position_holders WHERE position=?",
                           (position,)).fetchone()
        if row is not None:
            assigned = row["project_ref"]
            if project_ref is not None and assigned != project_ref:
                raise CoreError("invalid_request", "岗位不属于指定项目",
                                en="The position does not belong to the supplied project.",
                                reason_code="position_project_mismatch")
            if assigned and position not in self._project_managers(conn):
                return assigned
            return None
        if project_ref is not None and not conn.execute(
                "SELECT 1 FROM projects WHERE project_ref=?", (project_ref,)).fetchone():
            raise CoreError("not_found", "指定项目不存在", en="The supplied project does not exist.",
                            reason_code="project_not_found")
        return project_ref

    # ================================================================ 申请（request.*，A2）

    def project_create(self, actor, *, name, owner_ref, workspace_refs, description="",
                       visibility=None, act_key, now_ts=None):
        """建 Project 是组织层面的事（第 3 档），公开入口只提申请 `kind=project`：用户自己提的当场批，别人的由管理员批、拿不准转用户。
        真正建法只在申请批准的同一事务里（`_project_insert`）：projects 一行、project_refs 一批，负责人岗位就是经理岗。"""
        return self._request_as_op(actor, "project.create", "project", owner_ref,
                                   {"name": name, "workspace_refs": list(workspace_refs or ()), "description": description,
                                    "visibility": visibility or "shared"}, act_key, now_ts)

    def _check_project_owner(self, conn, owner_ref):
        owner_ref = owner_ref.strip().removeprefix("@") if isinstance(owner_ref, str) else None
        if not self._is_position_address(conn, owner_ref):
            raise CoreError("not_found", f"项目经理岗位 {owner_ref!r} 尚未建立。新岗位和新项目请用一份任职申请，填写 create.position 和 create.project。",
                            en=f"Project manager position {owner_ref!r} does not exist. Submit a holder request with create.position and create.project to create both together.",
                            reason_code="project_owner_not_registered")
        if owner_ref in self._governance_positions() or self._position_project(conn, owner_ref) is not None:
            self._refuse_manager()
        return owner_ref

    def _project_fields(self, *, name, workspace_refs, visibility=None):
        """Check the same project fields before filing a request and when it executes."""
        visibility = visibility or "shared"
        if visibility not in ("shared", "private"):
            raise CoreError("invalid_request", "visibility 只能是 shared 或 private",
                            en="visibility must be shared or private", field="visibility")
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise CoreError("invalid_request", "name 必须是非空字符串（≤200）",
                            en="name must be a non-empty string (≤200 chars)", field="name")
        mapped = storage.read_workspace_map(self.home)
        refs = workspace_refs if isinstance(workspace_refs, (list, tuple)) and workspace_refs else [None]
        for ref in refs:
            if not isinstance(ref, str) or ref not in mapped:
                name = "" if ref is None else repr(ref)
                raise CoreError("invalid_request", f"工作区{name}未登记。项目至少要有一个登记过的工作区，workspace_refs 填它的名字。"
                                "还没登记就先申请：kind=workspace，target 填名字，params 填 {path}。",
                                en=f"Workspace {name or 'missing'}: a project needs at least one registered workspace, by name, in "
                                   "workspace_refs. To register a folder first, request kind=workspace with target as its name "
                                   "and params {path}.",
                                kind="workspace", ref=ref, field="workspace_refs", reason_code="unverifiable_ref")
        return visibility, list(dict.fromkeys(workspace_refs))

    def _project_insert(self, conn, actor, *, name, owner_ref, workspace_refs, description="",
                        visibility=None, now_ts=None):
        owner_ref = self._check_project_owner(conn, owner_ref)
        visibility, refs = self._project_fields(name=name, workspace_refs=workspace_refs, visibility=visibility)
        row = conn.execute("SELECT COUNT(*) AS n FROM projects").fetchone()
        project_ref = "prj-%d" % (int(row["n"]) + 1)
        now = self._now(now_ts)
        conn.execute(
            "INSERT INTO projects(project_ref, name, owner_ref, description, office_ref,"
            " version, created_at, created_by, visibility) VALUES(?,?,?,?,?,?,?,?,?)",
            (project_ref, name, owner_ref, description, "office/local", 1, now, actor,
             visibility))
        conn.executemany("INSERT INTO project_refs(project_ref, kind, ref) VALUES(?,'workspace',?)",
                         [(project_ref, ref) for ref in refs])
        conn.execute("UPDATE position_holders SET project_ref=? WHERE position=?", (project_ref, owner_ref))
        self._set_manager(conn, owner_ref, True, now_ts)
        result = {"ok": True, "project_ref": project_ref, "project_version": 1,
                  "owner_ref": owner_ref, "workspace_refs": refs,
                  "visibility": visibility, "created_at": now}
        return result

    def _work_seat(self, conn, actor, project_ref):
        """建 Work 时没写的项目和承办：本人唯一在管的项目，和管它的岗位。"""
        principals = work_result.principals(conn, actor)
        seats = {p: ref for p, ref in self._project_managers(conn, project_ref).items() if p in principals}
        if project_ref is None:
            if not seats:
                raise work_business.not_a_manager()
            projects = {ref for ref in seats.values() if not conn.execute(
                "SELECT 1 FROM meta WHERE k=?", (storage.PROJECT_ARCHIVE_PREFIX + ref,)).fetchone()}
            if len(projects) != 1:
                raise CoreError("invalid_request", "请写明项目", en="Name the project", field="project_ref",
                                projects=sorted(projects))
            project_ref = projects.pop()
        positions = [p for p, ref in seats.items() if ref == project_ref]
        return project_ref, positions.pop() if len(positions) == 1 else None

    def _with_knowledge(self, tc, actor, op, payload, result):
        """Beside the answer, what the position learned for the job this answer lets its reader start on."""
        now, session = time.time(), "%s:%s" % (tc["binding_id"], tc["generation"])
        with self._txn(read_only=True) as conn:
            moment = self._knowledge_moment(conn, actor, op, payload, result)
            hint = moment and position_knowledge.pick(
                conn, *moment, session=session, now=now, compacted=self._compacted_at(conn, (tc["binding_id"], tc["generation"])))
        if not hint:
            return result
        with self._txn() as conn:
            position_knowledge.mark_given(conn, hint, session=session, now=now)
        work = result["letter"].get("work") if op == "letter.read" else None
        if work:                                                # The letter says it comes with the Work.
            return {**result, "letter": {**result["letter"], "work": {**work, "position_knowledge": hint}}}
        return {**result, "position_knowledge": hint}

    def _knowledge_moment(self, conn, actor, op, payload, result):
        """(position, uses, project) of the job this answer opens, or None when it opens none.

        Handing out, doing and reviewing Work each have entries of their own; the general ones go with all three."""
        mine = work_result.principals(conn, actor)

        def manages(project):
            seats = self._project_managers(conn, project).keys() & mine
            return next(iter(seats)) if len(seats) == 1 else None

        if any(payload.get(key) for key in ("cursor", "summary", "history", "material", "source", "reviewable")):
            return None                                         # Looking something up, not starting.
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

    def _with_knowledge_note(self, actor, result):
        """A word at a natural end that what was learned can be kept. Nothing waits for it, and it comes twice a day at most."""
        now, ref = time.time(), result["work_ref"]
        with self._txn() as conn:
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
            if not position_knowledge.worth_noting(conn, position, corrected=corrected, closes_big=closes_big, now=now):
                return result
            note = position_knowledge.note(conn, position, self._locale_of(self._config(), actor), now, corrected=corrected)
        return {**result, "knowledge_note": note}

    def _with_shared_tools(self, tc, actor, result, *, opening):
        """The opening context names every shared tool. Later answers name the ones not yet told, each once per session."""
        binding = (tc["binding_id"], tc["generation"])
        with self._txn(read_only=True) as conn:
            tools = shared_tools.visible(conn, actor)
            maintains = shared_tools.maintained_by(conn, actor) if opening else []
            told = self._binding_state(conn, binding, "shared_tools").get("told")
        names = [tool["name"] for tool in tools]
        fresh = [tool for tool in tools if tool["name"] not in (told or ())]
        # A host asks for the context again before every run, but keeps what it was first told in its prompt.
        if told is None or fresh and not opening:
            with self._txn() as conn:
                self._save_binding_state(conn, binding, "shared_tools", {"told": sorted({*(told or ()), *names})}, time.time())
        if opening:
            return {**result, **({"shared_tools": names} if names else {}), **({"maintains_shared_tools": maintains} if maintains else {})}
        if not fresh:
            return result
        locale = "zh" if self._locale_of(self._config(), actor) == "zh" else "en"
        listed = shared_tools.TEXT["skill"]["and"][locale].join(f"{tool['name']} ({shared_tools.short(tool['description'])})" for tool in fresh[:8])
        return {**result, "new_shared_tools": shared_tools.TEXT["session"]["new"][locale].format(tools=listed)}

    def _open_work(self, tc, actor, result, *, listing=False):
        """Beside the answer, the Work this person still holds: they say what it waits for while still in the turn,
        instead of Office asking about the silence afterwards.

        `work_runnable` decides what can move on, as it does for the alert about a session that stopped. A wait that
        has stood for a day is named too, in case it was forgotten. Nothing is named again before its time. A manager's
        new Work comes with the list instead, Planned included and nothing asked: what this session has not seen lately."""
        now, binding = time.time(), (tc["binding_id"], tc["generation"])
        with self._txn(read_only=True) as conn:
            mine = sorted(work_result.principals(conn, actor))
            rows = {row["work_ref"]: row for row in conn.execute(
                "SELECT work_ref, state, waiting_json, substr(objective, 1, 80) AS objective FROM work"
                f" WHERE state IN ('Planned','Active') AND assignee_ref IN ({','.join('?' * len(mine))})"
                " AND NOT EXISTS(SELECT 1 FROM meta WHERE k IN (?||work_ref, ?||work_ref)) ORDER BY rowid DESC",
                (*mine, work_once.RUN_PREFIX, work_periodic.PREFIX))}
            if listing:
                if "recurrence" in result or not self._can_manage_project(conn, actor, result["project_ref"]):
                    return result
            if not rows:
                return result
            ready = [item["work_ref"] for item in work_runnable.runnable_work(
                         conn, actor, person=self._request_person(conn, actor), now_ts=now)["items"]
                     if item["work_ref"] in rows]
            waits = {ref: work_business._waiting(row) for ref, row in rows.items()}
            day_ago = work_result.now_text(now - OPEN_WAIT_EVERY)
            stale = [ref for ref, wait in waits.items() if wait and wait.get("at", day_ago) < day_ago]
            told = {ref: at for ref, at in self._binding_state(conn, binding, "open_work").items() if ref in rows}
            forgotten = max(now - OPEN_WORK_EVERY, self._compacted_at(conn, binding))
            seen = {ref: at for ref, at in self._binding_state(conn, binding, "open_work_list").items()
                    if ref in rows and at > forgotten}
            named = [ref for refs, every in ((ready, OPEN_WORK_EVERY), (stale, OPEN_WAIT_EVERY))
                     if any(now - told.get(ref, 0) >= every for ref in refs) for ref in refs]
        # They have just written the new one down themselves.
        shown = [ref for ref in rows if (ref != result["work_ref"] and ref not in seen if listing else ref in named)][:8]
        with self._txn() as conn:
            fresh = dict.fromkeys([*shown, *([result["work_ref"]] if listing else ())], now)
            if fresh:
                self._save_binding_state(conn, binding, "open_work_list", {**seen, **fresh}, now)
            if shown and not listing:
                self._save_binding_state(conn, binding, "open_work", {**told, **dict.fromkeys(named, now)}, now)
        if not shown:
            return result
        result = {**result, "open_work": [
            {"work_ref": ref, "state": rows[ref]["state"], "objective": rows[ref]["objective"],
             **({"waiting": waits[ref].get("on") or waits[ref].get("reason"), "since": waits[ref].get("at")}
                if waits[ref] else {})} for ref in shown]}
        if not listing:
            result["open_work_note"] = self.notice_text(actor, "open_work")["note"]
        return result

    def work_create(self, actor, *, project_ref=None, objective, assignee=None, review=None,
                    acceptance=None, references=(), relations=(), scope=None, planned=False, act_key,
                    now_ts=None, recurrence=None, parent_work_ref=None, result=None, _temporary=False):
        """建 Work（建与派工同一事务）。判权、幂等、事件都在 `work_business.create` 里。

        `result`：自己已经做完的小活，写明做成了什么，建和交付在这一次里办完。"""
        self._check_actor(actor)
        if recurrence is not None:
            # Whoever sets the schedule answers for what a temporary worker does on it.
            temporary = work_periodic.temporary_worker(assignee) is not None
            recurrence = work_periodic.requested(recurrence, temporary, assignee)
            if planned or _temporary:
                raise CoreError("invalid_request", "周期 Work 直接交由定时调度", en="Recurring Work starts on its schedule")
            if temporary:
                assignee = actor
        with self._txn() as conn:
            if project_ref is None or assignee is None:
                project_ref, seat = self._work_seat(conn, actor, project_ref)
                assignee = assignee or seat
            manager = (partial(work_periodic.manage, self, conn, actor) if recurrence is not None
                       else partial(self._can_manage_project, conn, actor))
            made, created = work_business.create(
                self.storage, conn, actor, project_ref=project_ref, objective=objective,
                assignee=assignee, review=review, acceptance=acceptance, references=references,
                relations=relations, scope=scope, planned=planned, act_key=act_key, now_ts=now_ts,
                can_manage=manager, is_registered=self._is_registered_principal, temporary=_temporary,
                recurrence=recurrence, parent_work_ref=parent_work_ref, outcome=result)
            if result:
                if planned or recurrence is not None or made["assignee"] not in work_result.principals(conn, actor):
                    raise CoreError("invalid_request", "result 只给自己已经做完的活填；以后做的、周期的、派给别人的不要填",
                                    en="result is only for a job you have already done yourself, not one that is planned, recurring or someone else's",
                                    field="result")
                return self._deliver_with_create(conn, actor, made, act_key, result, now_ts)
            if recurrence is not None:
                if created:
                    work_periodic.configure(self, conn, actor, work_flow._work_row(conn, made["work_ref"]),
                                            recurrence, time.time() if now_ts is None else now_ts)
                # The recurrence says who runs it, which the assignee does not.
                return {**self._periodic_receipt(conn, made, temporary), "recurrence": recurrence}
            if created:
                sent = self._notify_initial_assignment(conn, made, objective, now_ts)
                if made["state"] == work_flow.WORK_ACTIVE:
                    work_once.notify_waiting_failures(self, conn, made["work_ref"], now_ts)
                self._record_work_notification(conn, actor, "work.create", act_key, made, sent, "work.assigned")
            return made

    def _deliver_with_create(self, conn, actor, made, act_key, note, now_ts):
        """The other half of a job recorded once: the same delivery `work.publish` makes, in the transaction that wrote it down."""
        done, changed = work_flow.publish(
            self.storage, conn, actor, work_ref=made["work_ref"], change_set=[], store_root=str(self._artifact_root()),
            act_key=act_key, note=note, final=True, now_ts=now_ts, operator=lambda: self._request_operator(conn, actor))
        if changed:
            notice = self._notify_submission_result(conn, actor, done, now_ts)
            if notice:
                self._record_work_notification(conn, actor, "work.publish", act_key, done, *notice)
        return {"ok": True, **{key: made[key] for key in ("work_ref", "project_ref", "parent_work_ref") if key in made},
                **{key: done[key] for key in ("sub_ref", "version", "state", "final")}}

    def work_update(self, actor, *, work_ref, action, expected_version=None, assignee=None,
                    scope=None, review=None, objective=None, acceptance=None, add=None,
                    remove=None, reason=None, on=None, note=None, recurrence=None, parent_work_ref=None,
                    act_key, now_ts=None):
        """改派/审核安排/修改约定与归属/补参考关系/等待/继续/取消。一处判权、一处版本。"""
        self._check_actor(actor)
        with self._txn() as conn:
            result = self._work_update_in_txn(
                conn, actor, work_ref=work_ref, action=action, expected_version=expected_version,
                assignee=assignee, scope=scope, review=review, objective=objective, acceptance=acceptance,
                add=add, remove=remove, reason=reason, on=on, note=note, recurrence=recurrence,
                parent_work_ref=parent_work_ref, act_key=act_key, now_ts=now_ts)
            return self._work_action_receipt(conn, actor, result, now_ts)

    def _work_update_in_txn(self, conn, actor, *, work_ref, action, reason=None, now_ts=None,
                            retiring_position=None, stands_in=False, **fields):
        manage = partial(self._can_manage_project, conn, actor)
        periodic = work_periodic.read(conn, work_ref)
        if periodic and action == "schedule":
            manage = partial(work_periodic.manage, self, conn, actor)
        # The retirement entry point already authorized its cancellation; the user may start or cancel any Work.
        if retiring_position or action in ("start", "cancel") and actor == self._request_user():
            manage = lambda _project: True
        result, before = work_business.update(self.storage, conn, actor, work_ref=work_ref, action=action,
                                    reason=reason, now_ts=now_ts, can_manage=manage,
                                    is_registered=self._is_registered_principal, stands_in=stands_in, **fields)
        # A Work put on hold from an alert was held by someone standing in. Its assignee saying what it waits for
        # is a new wait, and whoever settles blocked Work hears of it.
        own_wait = not ((work_business._waiting(before) or {}).get("stand_in") if before is not None else False)
        for_person = "was_waiting" in result
        if for_person and not stands_in and own_wait and (result["was_waiting"] or before is None):
            # A retry can outlive the original route. Return the current notices for this waiting segment.
            from delivery import coord
            key = ((result["waiting"] or {}).get("key") if result["was_waiting"]
                   else coord.wait_key(work_ref, result["version"]))
            result.pop("notification", None)
            work = before if before is not None else work_flow._work_row(conn, work_ref)
            if (key and work["state"] == work_flow.WORK_ACTIVE
                    and (work_business._waiting(work) or {}).get("key") == key
                    and work_flow._is_holder(conn, actor, work)):
                notices = coord.current_blocked_notices(self, conn, work, key)
                if len(notices) == 1:
                    result["notification"] = notices[0]
                elif notices:
                    result["notifications"] = notices
            return result
        if before is None:
            return result
        if action == "edit" and "parent_work_ref" in result:
            work_once.follow_move(self, conn, work_business.moved_with(conn, work_ref, actor, fields["act_key"]), now_ts, by=actor)
        if periodic:
            at = time.time() if now_ts is None else now_ts
            if action == "schedule":
                work = work_flow._work_row(conn, work_ref)
                spec = fields["recurrence"]
                if set(spec) not in ({"paused"}, {"close_cycle"}):
                    spec = work_periodic.requested(
                        spec, work_periodic.by_temporary(periodic, spec, fields.get("assignee")), fields.get("assignee"), periodic)
                state = work_periodic.configure(self, conn, actor, work, spec, at)
                if (state["settings"]["recipient"] != periodic["settings"]["recipient"] and
                        work_periodic._recipient(self, conn, work, state, at) !=
                        work_periodic._recipient(self, conn, work, periodic, at)):
                    work_periodic.retarget_pending(self, conn, at, work_ref=work_ref)
                return self._periodic_receipt(conn, result, state["settings"]["temporary"])
            if action == "cancel":
                work_periodic.end(self, conn, work_ref, periodic, at)
            if action == "assign":
                work_periodic.require_executor(self, conn, work_flow._work_row(conn, work_ref), periodic, at)
                if before["assignee_ref"] != result["assignee"]:
                    work_periodic.clear_active(self, conn, work_ref, periodic)
                    work_periodic.save(conn, work_ref, periodic)
                    return self._periodic_receipt(conn, result, periodic["settings"]["temporary"])
        if action == "assign" and before["assignee_ref"] != result["assignee"]:
            work_once.retarget_deliveries(self, conn, work_ref, before["assignee_ref"], now_ts)
        if result["state"] == work_runnable.WORK_PLANNED:
            if action in ("wait", "edit", "assign"):
                work_once.notify_waiting_failures(self, conn, work_ref, now_ts, by=actor)
            return result
        sent = notice_kind = None
        if action == "start":
            sent = self._notify_initial_assignment(conn, result, None, now_ts)
            notice_kind = "work.assigned"
        elif action == "assign":
            if before["state"] == "Active" and before["assignee_ref"] != result["assignee"]:
                self._notify_work(conn, result, "unassigned", reason, now_ts, recipient=before["assignee_ref"])
            if (before["state"] == "Active" and before["waiting_json"]
                    and before["assignee_ref"] != result["assignee"]):
                from delivery import coord
                self._archive_work_notices(conn, work_ref, "work.delegated", box=before["assignee_ref"])
                sent = coord.notify_delegated(self, conn, actor, coord.block_facts(conn, work_ref), now_ts=now_ts)
                notice_kind = "work.delegated"
            else:
                sent = self._notify_work(conn, result, "assigned", None, now_ts)
                notice_kind = "work.assigned"
        elif action == "cancel" and before["state"] in work_runnable.WORK_OPEN:
            recipient = before["reviewer_ref"] if before["state"] == "Submitted" else before["assignee_ref"]
            if retiring_position and recipient == retiring_position:
                holder = conn.execute("SELECT holder FROM position_holders WHERE position=?", (retiring_position,)).fetchone()
                recipient = holder[0] if holder else None
                if recipient == retiring_position or self._archived_recipients(conn, (recipient,)):
                    recipient = None
            if recipient:
                self._notify_work(conn, result, "cancelled", reason, now_ts, recipient=recipient)
        elif action == "wait" and not for_person:
            if work_runnable._open_dependencies(conn, [work_ref]).get(work_ref):
                self._archive_work_notices(conn, work_ref, "work.assigned",
                                           include_read=False, unaccepted_only=True)
        elif action == "reviewer" and result["state"] == "Submitted":
            old_reviewer = before["reviewer_ref"]
            if old_reviewer and old_reviewer != result["reviewer"]:
                self._notify_work(conn, result, "review_unassigned", reason, now_ts, recipient=old_reviewer)
            self._archive_work_notices(conn, work_ref, "work.review_requested")
            sub = work_result.current_submission(conn, work_ref)
            if sub and result["reviewer"]:
                sent = self._notify_work(conn, {**result, "sub_ref": sub["sub_ref"]}, "review_requested", None, now_ts)
                notice_kind = "work.review_requested"
        elif action == "reviewer" and before["waiting_json"]:
            from delivery import coord
            coord.reroute_blocked(self, conn, before["project_ref"], now_ts)
        elif action == "wait":
            # Put on hold by whoever answers for it, the Work waits for nobody else to step in: the wait is marked
            # like any other, so a new assignee is told of it, and no blocked notice goes out.
            from delivery import coord
            sent = coord.notify_blocked(self, conn, work_ref, was_waiting=False, tell=not stands_in, now_ts=now_ts)["sent"]
            notice_kind = "work.blocked"
        self._record_work_notification(conn, actor, "work.update", fields["act_key"], result, sent, notice_kind)
        if action in ("assign", "wait", "edit", "start", "cancel"):
            work_once.notify_waiting_failures(self, conn, work_ref, now_ts,
                                              by=actor if action in ("edit", "cancel") else None)
        self._notify_unblocked(conn, result.get("unblocked"), upstream_ref=work_ref, now_ts=now_ts)
        self._clear_wait_due_if_ended(conn, work_ref, now_ts=now_ts)
        return result

    def _clear_wait_due_if_ended(self, conn, work_ref, now_ts=None):
        """End the manager deadline in the same transaction when no Active wait remains."""
        row = conn.execute("SELECT waiting_json FROM work WHERE work_ref=?", (work_ref,)).fetchone()
        if row is not None and not row["waiting_json"]:
            delivery_due.clear(conn, "wait_deadline", work_ref, now_ts=now_ts)

    def work_withdraw(self, actor, *, work_ref, sub_ref, expected_version=None, act_key,
                      now_ts=None):
        """撤回本人仍在待审的提交（判据在 `work_business.withdraw`：是不是本人的）。"""
        self._check_actor(actor)
        with self._txn() as conn:
            person = self._request_person(conn, actor)
            result, before = work_business.withdraw(
                self.storage, conn, actor, work_ref=work_ref, sub_ref=sub_ref,
                expected_version=expected_version, act_key=act_key, now_ts=now_ts,
                person=person)
            if before is not None:
                work_periodic.withdrawn(self, conn, before, sub_ref, time.time() if now_ts is None else now_ts,
                                        resumed=before["state"] == "Submitted")
            if before is not None and before["state"] == "Submitted":
                assignee = before["assignee_ref"]
                same_owner = assignee == actor or bool(
                    person and work_result.responsible_people(conn, (assignee,))[assignee] == person)
                if assignee and not same_owner:
                    self._archive_work_notices(
                        conn, work_ref, *work_runnable.ASSIGNEE_NOTICE_KINDS,
                        box=assignee, unaccepted_only=True)
                    self._notify_work(conn, result, "assigned", None, now_ts)
            self._clear_wait_due_if_ended(conn, work_ref, now_ts=now_ts)
            return result

    def release_record(self, actor, *, version, source_commit=None, work_refs, act_key,
                       now_ts=None):
        """同一事务逐件核 Work 可见性，并要求涵盖全部项目的管理授权。"""
        self._check_actor(actor)
        with self._txn() as conn:
            projects = work_release.release_projects(conn, work_refs)
            manages = self._managed_project_refs(conn, actor)
            return work_release.record(self.storage, conn, actor, version=version,
                              source_commit=source_commit, work_refs=work_refs,
                              act_key=act_key, now_ts=now_ts,
                              may_release=lambda _conn, _actor: bool(projects) and projects <= manages)

    # ---------------------------------------------------------------- 阻塞通知的回应

    _COORD_REFUSALS = {
        # 行为本体（delivery/coord.respond）返回的拒绝词 → 受控拒绝码：不新增码。
        "no_letter": ("not_found", "没有这封信", "No such letter"),
        "not_a_blocking_letter": ("invalid_request", "这封信不是 Work 阻塞通知，也不是说某个会话出事的提醒", "This letter is neither a blocked-Work notice nor an alert about a session"),
        "stale_stop": ("stale", "这封提醒说的事已经过去，不用再处理", "What this alert is about is over; nothing is left to decide"),
        "bad_stop_choice": ("invalid_request", "这类提醒的 choice 只能是 continue / pause", "choice for an alert about a session must be continue or pause"),
        "nothing_to_pause": ("invalid_request", "它手上没有能暂停的 Work（等它审核的不能暂停）；可以让它继续，或把活改派",
                             "It has no Work that can be put on hold (a review cannot be); have it carry on, or reassign the Work"),
        "stale_block": ("stale", "这条通知说的是之前的等待，已经结束", "This notice is about an earlier wait that has ended"),
        "not_project_manager": ("unauthorized_attempt", "只有本项目的经理可以处理阻塞通知", "Only a manager of this project can answer a blocked-Work notice"),
        "no_delegate_target": ("invalid_request", "这件 Work 没有可委派的承办人", "This Work has no assignee to delegate to"),
        "bad_choice": ("invalid_request", "choice 只能是 continue / pause", "choice must be continue or pause"),
        "deadline_past": ("invalid_request", "提醒时间要在将来", "The reminder time must be in the future"),
        "stop_no_deadline": ("invalid_request", "暂停这类提醒时不能带提醒时间", "This kind of alert cannot be paused with a reminder time"),
    }

    def coord_respond(self, actor, *, item, choice, reason=None, deadline=None, act_key,
                      now_ts=None):
        """经理回应对统筹信的决定：item 是那封 `work.blocked` 信的 letter_id。"""
        self._check_actor(actor)
        from delivery import coord
        params = {"item": item, "choice": choice, "reason": reason or "",
                  "deadline": deadline}
        with self._txn() as conn:
            def act():
                out = coord.respond(self, conn, actor, letter_id=item, choice=choice,
                                    reason=reason, deadline=deadline, act_key=act_key, now_ts=now_ts)
                if isinstance(out, dict) and out.get("refused"):
                    refusal = out["refused"]
                    code, zh, en = self._COORD_REFUSALS[refusal]
                    detail = {"needs": PROJECT_MANAGE} if refusal == "not_project_manager" else {}
                    raise CoreError(code, zh, en=en, reason_code=refusal, item=item, **detail)
                return out

            return self.storage.once(conn, actor, "coord.respond", act_key, params, now_ts, act)

    def _notify_initial_assignment(self, conn, result, objective, now_ts):
        if result["state"] != work_flow.WORK_ACTIVE:
            return
        binding, _ = self._current_binding()
        sessions = conn.execute(
            "SELECT DISTINCT target.host_session_ref, target.host_session_ref = own.host_session_ref"
            " FROM bindings target LEFT JOIN bindings own ON own.binding_id=?"
            " AND own.state='active' AND own.revoked_at IS NULL"
            " WHERE target.actor=? AND target.state='active' AND target.revoked_at IS NULL",
            (binding, result["assignee"])).fetchall()
        if len(sessions) != 1 or not (sessions[0][0] and sessions[0][1]):
            return self._notify_work(conn, result, "assigned", objective, now_ts)

    def _notify_work(self, conn, result, event, detail, now_ts, *, recipient=None, handover=None):
        work_ref = result["work_ref"]
        if event == "assigned" and work_periodic.read(conn, work_ref):
            return
        row = conn.execute("SELECT assignee_ref, reviewer_ref, objective, state, waiting_json"
                           " FROM work WHERE work_ref=?", (work_ref,)).fetchone()
        if event in work_runnable.ASSIGNEE_NOTICE_EVENTS and handover is None:
            if not work_runnable.assignee_ready(row["state"], row["waiting_json"], False):
                return
            if work_runnable._open_dependencies(conn, [work_ref]):
                return
        who = recipient or (row["reviewer_ref"] if event == "review_requested" else row["assignee_ref"])
        fact = "work-review:%s:%d" % (result["sub_ref"], result["version"]) if event == "review_requested" else "work-%s:%s:%d" % (event, work_ref, result["version"])
        if handover is not None:
            fact += ":handover:%s" % handover
        return self.notice_letter(
            "work_" + event, [who],
            {"work_ref": work_ref, "version": result["version"], "detail": detail or row["objective"]},
            letter_id="work-" + hashlib.sha256((fact + ":" + who).encode("utf-8")).hexdigest()[:16],
            kind="work." + event, fact_key=fact, work_ref=work_ref, sub_ref=result.get("sub_ref") if event == "review_requested" else None, conn=conn, now_ts=now_ts)

    def work_list(self, actor, *, project_ref=None, role=None, state=None, limit=None,
                  cursor=None, top_level=False, reviewable=False, summary=False, main_only=False, periodic=None, query=None, assignee=None, with_waits=False, now_ts=None):
        """我相关的 Work（UI 的公共业务入口）：过滤、分页、逐项判权都在 `work_business.list_work`。

        `role=all` 仍是"这个项目里我能打开的每一件"（私密项目逐件判权），与 `work.get` 同一句话 ——
        列表与单件读共用 `_may_read`，不各写一份。
        """
        self._check_actor(actor)
        with self._txn(read_only=True) as conn:
            result = work_business.list_work(conn, actor, project_ref=project_ref, role=role, state=state,
                                 limit=20 if limit is None else limit, cursor=cursor, top_level=top_level, query=query, assignee=assignee,
                                 reviewable=reviewable, summary=summary is True, main_only=main_only, periodic=periodic, with_waits=with_waits,
                                 person=self._request_person(conn, actor) if reviewable is True else actor,
                                 now_ts=now_ts, can_manage=partial(self._can_manage_project, conn, actor))
            self._mark_temporary_work(conn, result["items"])
            if periodic:
                result["can_schedule"] = bool(project_ref and work_periodic.manage(self, conn, actor, project_ref))
                work_periodic.list_view(conn, result["items"])
            return result

    @staticmethod
    def _mark_temporary_work(conn, items):
        if not items:
            return
        refs = [work_once.RUN_PREFIX + item["work_ref"] for item in items]
        temporary = {row["k"] for row in conn.execute(
            "SELECT k FROM meta WHERE k IN (SELECT value FROM json_each(?))", (json.dumps(refs),))}
        for item, ref in zip(items, refs):
            if ref in temporary:
                item["temporary_worker"] = True

    def work_get(self, actor, *, work_ref, now_ts=None, history=False, summary=False, todo=False, loc=None, compact=True, material=None, source=None, cursor=None):
        """单件 Work 的读面。`history`、`summary`、`todo` 都是可选段。

        判权不在这里：`work_business.get` 内部的 `_require_read` 与 `work.list` 是同一句话，
        所以"能列出来就能打开"。`history` 随历史线性增长，`summary` 给图和抽屉所需的审核数和用量。
        `todo` 只对本人有意义，`loc` 只决定履历里那几句措辞的语言。
        """
        self._check_actor(actor)
        with self._txn(read_only=True) as conn:
            periodic = work_periodic.read(conn, work_ref)
            manage = partial(self._can_manage_project, conn, actor)
            result = work_business.get(conn, actor, work_ref=work_ref, now_ts=now_ts, person=self._request_person(conn, actor),
                           history=bool(history), summary=summary is True, todo=bool(todo), can_manage=manage,
                           loc=(loc or self._locale_of(self._config(), actor)) if history else None,
                           material=material, source=source, cursor=cursor)
            if material is not None or source is not None or cursor is not None:
                return result
            if actor == self._request_user():
                planned = result["state"] == work_runnable.WORK_PLANNED
                result["available_actions"] += [action for action, offered in (
                    ("update:start", planned), ("update:cancel", planned or result["state"] in work_runnable.WORK_OPEN))
                    if offered and action not in result["available_actions"]]
            if periodic:
                result["recurrence"] = work_periodic.view(conn, work_ref, periodic)
                if result["state"] == "Active" and work_periodic.manage(self, conn, actor, result["project_ref"]):
                    result["available_actions"].append("update:schedule")
            result.update(self._work_folder(conn, result))
            detailed = summary is True or history
            if detailed or {"manager", "assignee"}.intersection(result["your_roles"]):
                children, omitted = work_business.collaboration(
                    conn, actor, result, manage, run_prefix=work_once.RUN_PREFIX,
                    preview_limit=None if detailed else 5)
                if children:
                    result["collaboration"] = children
                if omitted:
                    result["collaboration_omitted"] = omitted
            run = work_once.read(conn, work_once.RUN_PREFIX + work_ref)
            if run:
                if run.get("status") == "running" and "update:start" in result["available_actions"]:
                    result["available_actions"].remove("update:start")
                receipt = result["one_shot"] = work_once.public_receipt(run)
                feedback = result["latest_feedback"]
                if work_business.assistant_returned(result["state"], run, feedback):
                    receipt.update(status="returned", reason="manager_takeover")
                    if detailed:
                        receipt["report"] = feedback["reason"]
                elif not periodic and run["status"] == "blocked" and result["state"] == work_flow.WORK_ACTIVE:
                    receipt.pop("status", None)
                    receipt.pop("reason", None)
                elif run.get("report"):
                    receipt["report"] = run["report"] if detailed else run["report"][:1500]
            if ((result["state"] == work_runnable.WORK_PLANNED or result["state"] == work_flow.WORK_ACTIVE and not run)
                    and "manager" in result["your_roles"] and not periodic
                    and len(result["scope"]) == 1
                    and (not run or run["status"] != "running")
                    and work_once.ready(conn)
                    and not work_flow.assist_parent_cancelled(conn, work_ref)):
                result["available_actions"].append("update:assign=temporary")
            if compact and not detailed:
                work_business.compact_materials(result)
            return result

    def _work_notice_brief(self, conn, actor, work_ref, *, version_only=False):
        """读派工信时带上开工要用的验收和文件夹：与开 Work 同一份事实，按读信人此刻的权限取。
        周期异常信只带当前版本：经理下一步多半是暂停或改排期。"""
        try:
            work = work_business.get(conn, actor, work_ref=work_ref, person=self._request_person(conn, actor),
                                     can_manage=partial(self._can_manage_project, conn, actor))
        except (CoreError, work_flow.ResultRefused):
            return {}
        brief = {"acceptance": work["acceptance"]} if work["acceptance"] and not version_only else {}
        if not version_only:
            brief.update(self._work_folder(conn, work))
        return {"work": {"work_ref": work_ref, "work_version": work["version"], **brief}}

    def _work_folder(self, conn, work):
        """Where the assignee delivers: its session may be open on another folder."""
        if "assignee" not in work["your_roles"] or work["state"] not in work_runnable.WORK_OPEN:
            return {}
        mapping = storage.read_workspace_map(self.home, conn)
        folders = [folder for scope in work["scope"] if (folder := storage.workspace_folder(mapping, scope))]
        return {"folder": folders[0] if len(folders) == 1 else folders} if folders else {}

    def work_runnable(self, actor, *, unit=None, now_ts=None):
        """这个人此刻还能动手的 Work（与 `work.todo`/看门狗**同一谓词**）。

        只读，吃 Core 的读事务；`unit` 是投递单元不是身份 —— 传一个自己不在任的岗位地址会得到
        `count:0` + `skipped.unit_not_mine`，不写任何行。
        """
        self._check_actor(actor)
        with self._txn(read_only=True) as conn:
            return work_runnable.runnable_work(
                conn, actor, unit, now_ts=now_ts,
                person=self._request_person(conn, actor), preview_limit=work_runnable.TODO_PREVIEW_LIMIT)

    def work_scope_roots(self, work_ref, *, conn=None):
        """Return authorized scope mappings and this project’s explicit workspace prefixes."""
        with (contextlib.nullcontext(conn) if conn is not None else self._txn(read_only=True)) as conn:
            row = conn.execute("SELECT * FROM work WHERE work_ref=?", (work_ref,)).fetchone()
            if row is None:
                return {}, ()
            scopes = work_flow._scopes(row)
            roots = [r["ref"] for r in conn.execute(
                "SELECT ref FROM project_refs WHERE project_ref=? AND kind='workspace' ORDER BY ref",
                (row["project_ref"],)).fetchall()]
            if not roots and row["project_ref"]:
                roots = [row["project_ref"]]
        return {scope: max((root for root in roots if self.scope_covers((root,), scope)),
                           key=len, default=None) for scope in scopes}, roots

    def _periodic_receipt(self, conn, result, temporary):
        """Setting a schedule sends no letter, so say here when its runs will wake nobody."""
        return result if temporary else {**result, **self._held_units(conn, [result["assignee"]])}

    def _record_work_notification(self, conn, actor, op, act_key, result, sent, kind):
        # Keep the receipt with the operation so a lost reply can be fetched without sending again.
        if sent:
            result["notification"] = {"letter_id": sent["letter_id"], "recipients": sent["boxes"], "kind": kind}
            result["notification"].update(self._held_units(conn, sent["boxes"]))
            conn.execute("UPDATE actions SET result_json=? WHERE actor=? AND op=? AND act_key=?",
                         (self.canonical_json(result), actor, op, act_key))

    def _work_action_receipt(self, conn, actor, result, now_ts):
        """Keep complete routing facts inside the transaction and recheck access even on replay."""
        if "unblocked" not in result:
            return result
        readable = work_business._other_readable(
            conn, actor, partial(self._can_manage_project, conn, actor))
        if result.get("final") and "decision" not in result and (
                steps := work_business.open_steps(conn, result["work_ref"], readable)):
            result = {**result, "open_steps": steps[:10], "open_steps_count": len(steps)}
        visible = [item["work_ref"] for item in result["unblocked"] if readable(item["work_ref"])]
        receipt = {**result, "unblocked_count": len(visible),
                   "unblocked": [{"work_ref": ref} for ref in visible[:10]]}
        if "stopped_waiting" in receipt:
            # Delivered or accepted before these were done: it no longer waits for them.
            receipt["stopped_waiting"] = [ref for ref in receipt["stopped_waiting"] if readable(ref)]
            if not receipt["stopped_waiting"]:
                receipt.pop("stopped_waiting")
        if len(receipt.get("change_set", ())) > 10:
            files = receipt.pop("change_set")
            verified = receipt.pop("content_verified")
            unverified = receipt["content_unverified"]
            receipt.update(file_count=len(files), verified_count=len(verified),
                           unverified_count=len(unverified), content_unverified=unverified[:10])
        return receipt

    def _notify_unblocked(self, conn, unblocked, *, upstream_ref, sub_ref=None, now_ts=None):
        """解锁时：**同一事务**里给刚解锁的下游写**唯一一封**系统信。两种来路一封信 ——
        上游交付完成（`publish`/`review` 的 `unblocked`）、别人替承办人结束了等待（`continue`，
        那项带 `because="dependency_withdrawn"`）——只差一句人话。
        """
        items = [item for item in (unblocked or ())
                 if isinstance(item, dict) and item.get("work_ref")]
        if not items:
            return
        now = float(now_ts) if now_ts is not None else time.time()
        upstream_epoch = None
        for item in sorted(items, key=lambda it: it["work_ref"]):
            unit, work_ref = item.get("assignee"), item["work_ref"]
            if not (isinstance(unit, str) and unit.strip()) or work_periodic.read(conn, work_ref):
                continue
            why = item.get("because") == "dependency_withdrawn"
            up_ref = upstream_ref
            if why:
                # 身份取**这次撤回事件**本身（被撤的那一行 id + 本次版本），不取"因为撤回"——
                # 同一条依赖 撤→加回→再撤 是两个合法解除，拿 because 当键会把第二封吞掉。
                if not item.get("restricted"):
                    got = conn.execute("SELECT target_work_ref FROM work_relations WHERE id=?",
                                       (item.get("relation_id"),)).fetchone()
                    up_ref = (got or {"target_work_ref": up_ref})["target_work_ref"]
                fact = "work-unblocked:%s:%s:w:%d:%d" % (work_ref, up_ref,
                                                         item["relation_id"], item["version"])
            else:                                            # 上游完成
                if upstream_epoch is None:
                    upstream = conn.execute("SELECT epoch FROM work WHERE work_ref=?", (up_ref,)).fetchone()
                    upstream_epoch = int(upstream["epoch"] or 0) if upstream else 0
                fact = "work-unblocked:%s:%s:%d" % (work_ref, up_ref, upstream_epoch)
            self.notice_letter(
                "work_unblocked", [unit], {"work_ref": work_ref},
                letter_id="unlock-" + hashlib.sha256(fact.encode("utf-8")).hexdigest()[:16],
                kind="work.unblocked", fact_key=fact, work_ref=work_ref,
                sub_ref=None if why else sub_ref, conn=conn, now_ts=now)

    @fields(final=BOOL)
    def work_publish(self, actor, *, work_ref, change_set=None, act_key, note="", replaces=None,
                     expected_version=None, final=False, now_ts=None, prepare=None, files=None,
                     cycle=None, issue=False, _once=False, _once_source=None):
        """Replay a recorded request or authorize and snapshot a new publication."""
        self._check_actor(actor)
        final = final and cycle is None  # A run's result never ends the recurring Work.
        request_digest = None
        if prepare is not None and not _once:
            inputs = {"work_ref": work_ref, "files": files, "note": note or "", "replaces": replaces,
                      "expected_version": expected_version, "final": final}
            if cycle is not None or issue is not False:
                inputs.update(cycle=cycle, issue=issue)
            request_digest = "files:" + hashlib.sha256(storage.canonical_json(inputs).encode("utf-8")).hexdigest()

        def prior_publication(conn):
            record = conn.execute("SELECT param_digest, result_json FROM actions"
                                  " WHERE actor=? AND op='work.publish' AND act_key=?",
                                  (actor, act_key)).fetchone()
            if record is None:
                return None, False
            prior = json.loads(record["result_json"])
            from work_runnable import same_submitter
            if prior["work_ref"] != work_ref:
                raise CoreError("conflict", "同一 act_key 已用于其他交付",
                                en="The act_key was already used for a different publication")
            if same_submitter(conn, work_ref, prior["sub_ref"], actor,
                              self._request_person(conn, actor)) is not True:
                raise CoreError("unauthorized_attempt", "只有原提交人可以重试该交付",
                                en="Only the original submitter may retry this publication", reason_code="not_submitter")
            by_request = record["param_digest"].startswith("files:")
            if by_request and request_digest != record["param_digest"]:
                raise CoreError("conflict", "同一 act_key 已用于不同交付参数",
                                en="The act_key was already used with different publication parameters")
            return prior, by_request

        def checked_version(conn):
            row = work_flow._work_row(conn, work_ref)
            work_periodic.check_result(conn, row, cycle, temporary=_once, final=final, issue=issue)
            if _once and work_periodic.compatible_version(conn, row, expected_version):
                return row["version"]
            return expected_version

        def check_access(conn, refs):
            prior, by_request = prior_publication(conn)
            if prior is None:
                work_flow.plan(conn, actor, work_ref=work_ref, change_set=refs, expected_version=checked_version(conn),
                               replaces=replaces, now_ts=now_ts, final=final,
                               person=self._request_operator(conn, actor), once=_once)
            elif not by_request:
                known = {(item["ref"], item["op"]) for item in prior["change_set"]}
                extra = [item for item in refs if (item["ref"], item["op"]) not in known]
                if extra:
                    # Older action rows didn't record the paths skipped by snapshotting.
                    row = work_flow._work_row(conn, work_ref)
                    if (not work_flow._is_holder(conn, actor, row)
                            or work_flow._outside_scope(work_flow._scopes(row), extra)):
                        raise CoreError("conflict", "同一 act_key 已用于其他交付",
                                        en="The act_key was already used for a different publication")
            return prior, by_request

        with contextlib.ExitStack() as resources:
            commit = None
            if prepare is not None:
                if not act_key:
                    raise CoreError("invalid_request", "交付需要 act_key", en="Publication requires an act_key")
                with self._txn(read_only=True) as conn:
                    prior, by_request = check_access(conn, [])
                    if by_request:
                        return self._work_action_receipt(conn, actor, prior, now_ts)

                def check_paths(refs):
                    with self._txn(read_only=True) as conn:
                        check_access(conn, refs)

                if prior is None:
                    resources.enter_context(storage.directory_lock(self.home, exclusive=False))
                change_set, _, commit, close = prepare(check_paths, verify_only=prior is not None)
                resources.callback(close)

            with self._txn() as conn:
                if request_digest is not None:
                    prior, by_request = prior_publication(conn)
                    if by_request:
                        return self._work_action_receipt(conn, actor, prior, now_ts)
                if _once and not work_once.can_run(self, conn, actor, work_flow._work_row(conn, work_ref), cycle=cycle):
                    raise CoreError("unauthorized_attempt", "临时工的承办或管理权限已变化",
                                    en="The temporary worker's assignment or management authority has changed")
                result, changed = work_flow.publish(
                    self.storage, conn, actor, work_ref=work_ref, change_set=change_set,
                    store_root=str(self._artifact_root()), act_key=act_key, note=note, replaces=replaces,
                    expected_version=checked_version(conn), final=final, commit_snapshot=commit,
                    now_ts=now_ts, operator=lambda: self._request_operator(conn, actor), once=_once,
                    request_digest=request_digest, cycle=cycle, issue=issue)
                if changed and _once and _once_source:
                    conn.execute("INSERT INTO meta(k,v) VALUES(?,?)",
                                 (work_business.ASSIST_SOURCE_PREFIX + result["sub_ref"], _once_source))
                if changed and cycle is not None:
                    sent = work_periodic.completed(self, conn, work_flow._work_row(conn, work_ref), cycle, result["sub_ref"],
                                                   note, issue, time.time() if now_ts is None else now_ts, blocked=bool(_once and issue))
                    if sent:
                        self._record_work_notification(conn, actor, "work.publish", act_key, result, *sent)
                if changed and final:
                    if result["state"] == self.WORK_DONE and (periodic := work_periodic.read(conn, work_ref)):
                        work_periodic.end(self, conn, work_ref, periodic, time.time() if now_ts is None else now_ts)
                    notice = self._notify_submission_result(conn, actor, result, now_ts)
                    if notice:
                        self._record_work_notification(conn, actor, "work.publish", act_key, result, *notice)
                    self._clear_wait_due_if_ended(conn, work_ref, now_ts=now_ts)
                return self._work_action_receipt(conn, actor, result, now_ts)

    def work_review(self, actor, *, work_ref, sub_ref, decision, act_key, reason=None,
                    evidence=None, now_ts=None):
        """判定一份提交：`accept` 完成，`return` 退回（必须写理由）。"""
        self._check_actor(actor)
        with self._txn() as conn:
            result, changed = work_flow.review(self.storage, conn, actor, work_ref=work_ref, sub_ref=sub_ref,
                                decision=decision, reason=reason, evidence=evidence,
                                act_key=act_key, now_ts=now_ts, operator=lambda: self._request_operator(conn, actor))
            if changed:
                notice = self._notify_submission_result(conn, actor, result, now_ts, reason=reason)
                if notice:
                    self._record_work_notification(conn, actor, "work.review", act_key, result, *notice)
                self._clear_wait_due_if_ended(conn, work_ref, now_ts=now_ts)
            return self._work_action_receipt(conn, actor, result, now_ts)

    def _notify_submission_result(self, conn, actor, result, now_ts, *, reason=None):
        self._notify_unblocked(conn, result.get("unblocked"), upstream_ref=result["work_ref"],
                               sub_ref=result["sub_ref"], now_ts=now_ts)
        if result["state"] == work_flow.WORK_SUBMITTED:
            return self._notify_work(conn, result, "review_requested", None, now_ts), "work.review_requested"
        elif result.get("decision") == "return":
            sent = self._notify_work(conn, result, "returned", reason, now_ts)
            ref = result["work_ref"]
            if periodic := work_periodic.read(conn, ref):
                work_periodic.schedule(conn, ref, periodic, time.time() if now_ts is None else now_ts)
            return sent, "work.returned"
        elif result["state"] == self.WORK_DONE:
            ref = result["work_ref"]
            if periodic := work_periodic.read(conn, ref):
                work_periodic.end(self, conn, ref, periodic, time.time() if now_ts is None else now_ts)
            delivery = work_once.notify_delivery(self, conn, result["sub_ref"], now_ts)
            # A temporary worker's delivery letter already tells its manager.
            accepted = (result.get("decision") == "accept"
                        and not (delivery and work_once.read(conn, work_once.RUN_PREFIX + ref))
                        and self._notify_work(conn, result, "accepted", result["sub_ref"], now_ts))
            if delivery:
                parent, sent = delivery
                readable = work_business._other_readable(
                    conn, actor, partial(self._can_manage_project, conn, actor))
                if readable(parent):
                    return sent, "work.once"
            return accepted and (accepted, "work.accepted")
        elif result.get("decision") == "accept" and result["state"] == self.WORK_ACTIVE:
            return self._notify_work(conn, result, "stage_accepted", result["sub_ref"], now_ts), "work.stage_accepted"

    def work_read(self, actor, *, work_ref=None, sub_ref=None, compare_to=None, path=None, render=None):
        """按（Work，路径，版本）读回那一份成果，由受控端点决定展示形状。"""
        self._check_actor(actor)
        if not callable(render):
            raise CoreError("invalid_request", "成果读取需要受控展示入口", en="A controlled artifact view is required")
        with self._txn(read_only=True) as conn:
            source = dict(work_ref=work_ref, sub_ref=sub_ref, path=path,
                          management=partial(self._can_manage_project, conn, actor))
            if compare_to is None:
                facts = work_result.read_by_path(conn, actor, **source)
            else:
                facts, changes = work_result.compare_submissions(conn, actor, compare_to=compare_to, **source)
        read = partial(self._read_artifact, facts)
        if compare_to is not None:
            return {**facts, **render(changes, read=read, path=path)}
        return {**facts, **read(facts["exact_version"], render)}

    def _read_artifact(self, facts, exact_version, render, *, max_bytes=None):
        digest = work_result.store_name(exact_version)
        view, why = work_result.read_version(self._artifact_root(), digest, render, max_bytes=max_bytes)
        if why["reason"] is not None:
            if max_bytes is not None:
                return {"reason": why["reason"], "content_verified": False}
            raise work_result.ResultRefused("mismatch", "库里这一份字节与声明的版本不一致",
                                    en="the stored bytes for this version do not match",
                                    work_ref=facts["work_ref"], sub_ref=facts["sub_ref"], **why)
        return {**view, "size": why["bytes"], "content_verified": True}

    def _artifact_refs(self, conn):
        """`subs.change_set_json` 里要求库里**必须还在**的对象地址（库外对象唯一的引用来源）。"""
        refs = set()
        for row in conn.execute("SELECT change_set_json FROM subs"):
            for item in work_result.change_set_of(row["change_set_json"]):
                version = str(item.get("exact_version") or "")
                if version.startswith("sha256:") and (item.get("op") or work_result.WRITE) != work_result.DELETE:
                    refs.add(version[7:])
        return refs

    @staticmethod
    def _store_present(store):
        store = Path(store)
        return {p.name for p in store.glob("*") if p.is_file()} if store.is_dir() else set()

    def _store_audit(self, conn, store):
        """(被引用, 在场)：只有这一处算法。"""
        present = self._store_present(store)
        return self._artifact_refs(conn), present

    def store_gc(self):
        """删掉**没有任何 `subs` 引用**的对象（字节先落、引用后写，中途被拒就留下孤儿）。"""
        with storage.directory_lock(self.home, exclusive=True), self._txn() as conn:
            refs, present = self._store_audit(conn, self._artifact_root())
            doomed = sorted(present - refs)
            for name in doomed:
                (self._artifact_root() / name).unlink()
            return {"removed": len(doomed), "kept": len(refs & present),
                    "missing": sorted(refs - present)}

    def store_snapshot(self, dest):
        try:
            return self.storage.snapshot(dest, transaction=self._txn, referenced=self._artifact_refs)
        except storage.StorageError as exc:
            raise CoreError(exc.code, exc.message, en=exc.message_en, **exc.detail) from exc

    def store_restore(self, snap):
        """还原：引用按快照自己的 `subs` 算，先验齐全再落盘（拒绝不写目标）。"""
        snap = Path(snap)
        with contextlib.closing(sqlite3.connect(str(snap / self.storage.db_path.name),
                                                timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            refs, _present = self._store_audit(conn, snap / "artifacts")
        return self.storage.restore(snap, refs=refs)

    # ================================================================ 上下文（只读）
    def office_context(self, actor, *, summary=False, include_todo=True, now_ts=None):
        """`office.context` —— whoami 就是它，没有第二种形状。

        只读一次事务，字段全部来自受控身份 + 同源配置 + Core 事实：`actor`、`locale`、
        `company`、`mailbox`、`positions`、`managers`、`capabilities`、`loaded`，按需附 `todo`。
        """
        self._check_actor(actor)
        with self._txn(read_only=True) as conn:
            cfg = self._config()
            ctx = {"actor": actor}
            if actor == self._request_user():
                ctx["admin_approval"] = self._admin_approval(conn)
                try:
                    ctx["batch_window_seconds"] = self._selection_timing(conn, cfg)[0]
                except CoreError:
                    ctx["batch_window_seconds"] = None
            if summary:
                if actor == self._request_user():
                    ctx["locale"] = self._locale_of(cfg, actor)
                    ctx["workspaces"] = storage.read_workspace_map(self.home, conn)
                    ctx["backup"] = backups.state(self, conn, ctx["locale"])
                    ctx["assistant_profile"] = work_once.read(conn, work_once.PROFILE) or {"host": "", "model": ""}
                    from lib.host_discovery import installed
                    ctx["assistant_hosts"] = [host for host, binary in installed().items() if binary]
                return ctx
            positions = self.position_summaries(conn, actor)
            managers = [{"role": up} for up in dict.fromkeys(self._command_scope(conn, actor)[1])]
            locale = self._locale_of(cfg, actor)
            company = self._company_name(cfg)
            caps = self.capabilities(actor, conn=conn)
            if caps.get("management") and (worker := work_once.ready(conn)):
                ctx["temporary_worker"] = worker
            # W3：本窗口此刻加载的发布版本（暗 = 没上报过，不是旧版本）。读口只有 `loaded_version`：
            # 拿不到就 `known=false`（明确未知），不退化成"和发布记录不一致"。
            loaded = self.loaded_version(conn, (self._pending_ctx_ctx() or {}).get("binding_id"))
            if include_todo is True:
                runnable = work_runnable.runnable_work(conn, actor, person=self._request_person(conn, actor),
                                                       preview_limit=5)
                ctx["todo"] = {"count": runnable["count"], "items": runnable["items"]}
            from delivery.worker import quota_state
            trusted = self._pending_ctx_ctx() or {}
            quota = (quota_state(conn, trusted["binding_id"], trusted["generation"])
                     if trusted.get("binding_id") and trusted.get("generation") is not None else None)
            from delivery.selection import delivery_projection
            units = [actor, *self._carried_position_units(conn, trusted.get("binding_id"))] if trusted.get("binding_id") else [actor]
            delivery = [{"unit": unit, **delivery_projection(conn, unit)} for unit in dict.fromkeys(units)]
            if self._checks_own_mail(conn):
                ctx["checks_own_mail"] = True
        ctx.update({
            "locale": locale,
            "company": company,
            "mailbox": {"root": str(self.home), "box": actor,
                        "inbox": str(self.home / actor / "inbox"),
                        "done": str(self.home / actor / "done")},
            "positions": positions,
            "managers": managers,
            "capabilities": {"governance": bool(caps.get("governance")),
                             "management": bool(caps.get("management")),
                             "actions": dict(caps.get("actions") or {})},
            "loaded": loaded,
            "quota": quota,
            "delivery": delivery,
        })
        return ctx

    def _config(self):
        """这个家的 `config.json`，读不了/不是对象就是空映射（不是“没有限制”）。"""
        path = self.home / "config.json"
        try:
            with open(path, "r", encoding="utf-8") as f:
                value = json.load(f)
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _company_name(self, cfg):
        panel = cfg.get("panel") if isinstance(cfg, dict) else None
        name = panel.get("company") if isinstance(panel, dict) else None
        return name.strip() if isinstance(name, str) and name.strip() else None

    def _locale_of(self, cfg, actor):
        """语言只有一个真源：箱设置 > 公司设置 > 默认（en）。"""
        aliases = cfg.get("aliases") if isinstance(cfg, dict) else None
        spec = aliases.get(actor) if isinstance(aliases, dict) else None
        if isinstance(spec, dict) and isinstance(spec.get("locale"), str) and spec["locale"].strip():
            return spec["locale"].strip()
        panel = cfg.get("panel") if isinstance(cfg, dict) else None
        if isinstance(panel, dict) and isinstance(panel.get("locale"), str) and panel["locale"].strip():
            return panel["locale"].strip()
        return "en"

    # ---------------------------------------------------------------- 信件与 due
    # `lib/*.py` 混入本类后经 `self.X` / `cls.X` 读这些常量。
    SYSTEM_MAIL_SENDER = SYSTEM_MAIL_SENDER
    WORK_ACTIVE = WORK_ACTIVE
    WORK_DONE = WORK_DONE
    WORK_CANCELLED = WORK_CANCELLED
    SUB_EFFECTIVE = SUB_EFFECTIVE

    def letter_send(self, actor, *, letter_id, subject, body, recipients, act_key, need=None,
                    intent=None, reply_to=None, keep_open=False, now_ts=None):
        """Write one letter and arm its recipients' batch, in one transaction.

        The endpoint has already turned `to` + `cc` into `recipients` and derived `letter_id` from `act_key`.
        """
        if intent == "reply" and isinstance(reply_to, str) and isinstance(need or "", str):
            with self._txn(read_only=True) as conn:
                intent = self._reply_intent(conn, need, recipients, reply_to, keep_open)
        need, intent = self._letter_send_need(intent, need, replying=bool(reply_to))
        boxes = self._check_letter(actor, letter_id, subject, body, recipients, need)
        digest_of_body = hashlib.sha256(body.encode("utf-8")).hexdigest()
        with self._txn() as conn:
            # 主送改抄送、人改岗位都是另一件事：收件项的三个字段都算动作参数。
            replay, digest = self.storage.action_replay(conn, actor, "letter.send", act_key, {
                "letter_id": letter_id, "subject": subject, "need": need or "", "body_sha256": digest_of_body,
                "recipients": sorted([r["box"], r.get("logical_address") or "", r.get("category") or "to"]
                                     for r in recipients),
                "reply_to": reply_to, "keep_open": bool(keep_open), "intent": intent})
            if replay is not None:
                return replay
            self._check_deliverable(conn, recipients)
            if conn.execute("SELECT 1 FROM letters WHERE letter_id=?", (letter_id,)).fetchone():
                raise CoreError("conflict", "该信件编号已被使用", en="That letter ID is already in use",
                                reason_code="letter_id_taken", letter_id=letter_id)
            now, at = self._now(now_ts), time.time() if now_ts is None else float(now_ts)
            conn.execute(
                "INSERT INTO letters(letter_id, from_actor, created_at, subject, body,"
                " body_sha256, need, meta_json) VALUES(?,?,?,?,?,?,?,?)",
                (letter_id, actor, now, subject, body, digest_of_body, need or "",
                 self.canonical_json({"intent": intent})))
            conn.executemany(
                "INSERT INTO letter_states(letter_id, box, state, logical_address,"
                " updated_at, category) VALUES(?,?,'delivered',?,?,?)",
                [(letter_id, r["box"], r.get("logical_address"), now, r.get("category") or "to")
                 for r in recipients])
            result = {"ok": True, "letter_id": letter_id, "boxes": boxes, "acted_at": now}
            if reply_to:
                result.update(self._record_letter_reply(conn, actor, letter_id, reply_to,
                                                        recipients, keep_open, now))
            woken = self._arm_batch_due(conn, recipients, touched=boxes, now_ts=at) if intent != "fyi" else []
            woken = [key.removeprefix("batch:") for key in woken]
            held = self._held_units(conn, woken)
            result.update(held, wakes=[unit for unit in woken if unit not in sum(held.values(), [])] or "nobody")
            self.storage.record_action(conn, actor, "letter.send", act_key, digest, result, now_ts)
            return result

    def _check_letter(self, actor, letter_id, subject, body, recipients, need):
        """The shape of one letter; returns its sorted mailboxes."""
        self._check_actor(actor)
        for name, ok, zh, en in (
                ("letter_id", isinstance(letter_id, str) and letter_id.strip(), "非空字符串", "a non-empty string"),
                ("subject", isinstance(subject, str), "字符串", "a string"),
                ("body", isinstance(body, str) and body, "非空字符串", "a non-empty string"),
                ("need", need is None or (isinstance(need, str) and "\n" not in need), "单行字符串", "a single-line string"),
                ("recipients", isinstance(recipients, list) and recipients, "非空数组", "a non-empty array")):
            if not ok:
                raise CoreError("invalid_request", f"{name} 必须是{zh}", en=f"{name} must be {en}", field=name)
        boxes = set()
        for r in recipients:
            if (not isinstance(r, dict) or set(r) - {"box", "logical_address", "category"}
                    or not isinstance(r.get("box"), str) or not r["box"].strip()
                    or r.get("category") not in (None, "to", "cc")):
                raise CoreError("invalid_request", "recipients 每项是 {box, logical_address?, category?: to/cc}",
                                en="Each recipient is {box, logical_address?, category?: to/cc}", field="recipients")
            if r["box"] in boxes:
                raise CoreError("invalid_request", f"收件人 {r['box']!r} 重复",
                                en=f"Recipient {r['box']!r} appears twice", field="recipients")
            boxes.add(r["box"])
        return sorted(boxes)

    def _check_deliverable(self, conn, recipients):
        """Every address is registered and open, as seen inside the writing transaction."""
        blocked = self._archived_recipients(conn, sorted(r["box"] for r in recipients))
        if blocked:
            hints = self._archived_position_hints(conn, blocked)
            named = [(box, hints[box]) for box in blocked if hints.get(box)]
            zh = "、".join("%s→%s" % (box, "、".join(to)) for box, to in named)
            en = "; ".join("%s → %s" % (box, ", ".join(to)) for box, to in named)
            raise CoreError("conflict",
                            "收件箱已归档，不再接收新信：%s。%s" % (
                                "、".join(blocked), "改发给岗位：" + zh if zh else "请改发给对应岗位"),
                            en="The mailbox is archived and accepts no new mail: %s. %s" % (
                                ", ".join(blocked), "Send to the position instead: " + en if en
                                else "Send to its position instead."),
                            reason_code="mailbox_archived", archived=blocked, positions=hints)
        for r in recipients:
            position = r.get("logical_address") is not None
            if not self._is_registered_principal(r["box"], conn, position_only=position):
                kind, zh, en = ("position", "岗位", "position") if position else ("box", "信箱", "mailbox")
                raise CoreError("not_found", f"没有登记这个{zh}：{r['box']}", en=f"No such {en}: {r['box']}",
                                reason_code=kind + "_unregistered", **{kind: r["box"]})

    def _current_binding(self):
        """本线程受控上下文里的 (binding_id, generation)；没有就空一对。

        只报入口固定过的事实，不从正文或配置推。
        """
        ctx = self._pending_ctx_ctx() or {}
        return (ctx.get("binding_id") or "", int(ctx.get("generation") or 0))

    def _archived_position_hints(self, conn, boxes):
        """这些已归档的人名信箱曾经/对应哪些岗位 —— 退回时唯一要指的地方。

        归档记录、最近离任人和已完成的任职申请均为事实；后续换任会覆盖最近离任人，
        所以还要从实际执行绑定的申请找更早的任职。查不到就返回空表，不猜。
        """
        hints = {}
        if not boxes:
            return hints
        for row in conn.execute(
                "SELECT box, position_ref FROM box_archive"
                " WHERE position_ref IS NOT NULL AND position_ref<>''"
                "   AND box IN (%s)" % ",".join("?" * len(boxes)), tuple(boxes)).fetchall():
            hints.setdefault(row["box"], []).append(row["position_ref"])
        rows = conn.execute(
            "SELECT position, prev_holder FROM position_holders"
            " WHERE prev_holder IN (%s) ORDER BY position" % ",".join("?" * len(boxes)),
            tuple(boxes)).fetchall()
        for row in rows:
            hints.setdefault(row["prev_holder"], []).append(row["position"])
        rows = conn.execute(
            "SELECT to_ref, position FROM handover_requests WHERE kind='holder' AND state='done'"
            " AND to_ref IN (%s) AND json_valid(result_json)"
            " AND json_extract(result_json, '$.execution.op')='position.bind'"
            " AND json_extract(result_json, '$.execution.position')=position" % ",".join("?" * len(boxes)),
            tuple(boxes)).fetchall()
        for row in rows:
            hints.setdefault(row["to_ref"], []).append(row["position"])
        return {box: sorted(set(names)) for box, names in hints.items()}

    def host_event(self, actor, *, kind, ts, act_key, native_id=None, turn_id=None, outcome=None,
                   reason=None, attempt_id=None, status=None, limit_window=None,
                   version=None, resource_ref=None, loaded=None, usable=None, process_pid=None, tool_name=None, skill=None, monitor_binding=None, error=None, now_ts=None):
        """适配层上报的一条原生观测。**只有受信适配器**能到这里：身份仍只来自 trusted_ctx。

        一轮失败时，适配层只照抄宿主的错误码和原话（error），算不算额度用完由 `watchdog.host_error` 一处判断。"""
        if not isinstance(kind, str) or not kind:
            raise CoreError("invalid_request", "host.event 需要 kind",
                            en="host.event needs kind", field="kind")
        untimed_failure = (ts is None and isinstance(turn_id, str) and bool(turn_id)
                           and attempt_id is None
                           and (kind == "quota" or (kind == "turn_end" and outcome == "failed")))
        if not untimed_failure and (type(ts) not in (int, float) or not math.isfinite(ts)):
            raise CoreError("invalid_request", "host.event 需要有限的数值时刻",
                            en="host.event requires a finite numeric time", field="ts")
        if kind not in self.HOST_EVENT_KINDS:
            raise CoreError("invalid_request",
                            f"host.event 不认识 kind：{kind!r}",
                            en=f"host.event kind {kind!r} is not recognized",
                            field="kind", allowed=list(self.HOST_EVENT_KINDS))
        # A host can identify output from a manual turn with its own message and event IDs.
        native_progress = kind == "model_progress" and attempt_id is None and all(
            isinstance(value, str) and value.strip() for value in (turn_id, native_id))
        if kind in ("round.accepted", "round.started", "model_progress") and not native_progress and not (
                isinstance(attempt_id, str) and attempt_id):
            raise CoreError("invalid_request", f"{kind} 必须带原生尝试标识 attempt_id",
                            en=f"{kind} must carry the native attempt id as attempt_id",
                            field="attempt_id")
        with self._txn() as conn:
            self._verify_trusted_ctx(conn, self._parse_trusted_ctx(self._pending_ctx_ctx()))
            binding = self._current_binding()
            ctx = self._pending_ctx_ctx() or {}
            if monitor_binding is not None and monitor_binding != [*binding, ctx.get("instance")]:
                return {"ok": True, "stale": True, "reason": "monitor_binding_changed"}
            params = {"kind": kind, "ts": ts, "native_id": native_id, "turn_id": turn_id,
                      "outcome": outcome,
                      "reason": reason, "attempt_id": attempt_id, "status": status,
                      "limit_window": limit_window,
                      "version": version, "binding": binding,
                      # Null keys kept so that older act_keys still replay to the same digest.
                      "resource_ref": resource_ref, "loaded": loaded, "usable": usable}
            if process_pid is not None:
                params['process_pid'] = process_pid
            if tool_name is not None:
                params['tool_name'] = tool_name
            if error is not None:
                params['error'] = error
            if kind == "skill_opened":
                if not isinstance(skill, str) or not managed_skills.NAME.fullmatch(skill):
                    return {"ok": True, "stale": True, "reason": "unknown_skill"}
                params['skill'] = skill
            replay, digest = self.storage.action_replay(conn, actor, "host.event", act_key, params)
            result = {"ok": True, "kind": kind, "binding_id": binding[0], "generation": binding[1]}
            if ts is not None and self.storage.host_event_is_expired(conn, ts):
                return {**result, "stale": True, "reason": "event_expired"}
            if replay is not None:
                return {**replay, "idempotent": True}
            current = self._monitor_state(conn, binding) if untimed_failure else None
            if current and current.get("active") and current.get("turn") == turn_id:
                # Receipt time can close a known turn, but cannot establish a new one.
                ts = max(float(current["at"]), time.time() if now_ts is None else float(now_ts))
            if ts is None:
                result.update(monitor_recorded=False, reason="native_time_unknown")
            elif kind == "quota":
                result.update(self._quota_in_txn(conn, actor, binding, status=status,
                                                 limit_window=limit_window,
                                                 reason=reason, ts=ts,
                                                 now_ts=now_ts))
            elif kind == "loaded":
                if version is not None and (not isinstance(version, str) or not version):
                    raise CoreError("invalid_request", "loaded 的 version 必须是非空字符串或 null",
                                    en="loaded version must be a nonempty string or null", field="version")
                # W3：这不是"回显"——它就是该绑定**当前代次**的加载事实（`bindings.loaded_version`
                # 的落点）。键含代次，代次由上面已核的可信 ctx 给，所以旧代次写不进当前。
                result.update(self._loaded_in_txn(conn, binding, version=version, process_pid=process_pid, native_id=native_id, now_ts=now_ts))
            elif kind == "skill_opened":
                host = re.match(r"ch-([a-z]+)-", str(ctx.get("channel_lifetime_ref") or ""))
                record_skill_use(conn, skill, ts=float(ts), host=host and host[1])
            elif kind == "tool_start":
                call = self._tool_call(binding, turn_id=turn_id, native_id=native_id)
                if self._monitor_turn_closed(conn, binding, turn_id):
                    result.update({'stale': True, 'reason': 'turn_closed'})
                else:
                    # The model asked for this call, so it is answering again.
                    started = self._monitor_progress(conn, binding, ts, turn_id, only_if_inactive=True)
                    self._model_answered(conn, binding, turn_id, ts=ts, started_ts=started)
                    result.update(self._tool_arm(conn, call, ts=ts, version=version, now_ts=now_ts,
                                                 process_pid=process_pid, tool_name=tool_name))
            elif kind == "tool_progress":
                result.update(self._tool_progress(conn, binding, ts=ts, turn_id=turn_id,
                                                  native_id=native_id, version=version,
                                                  now_ts=now_ts))
            elif kind == "tool_end":
                result.update(self._tool_end(conn, binding, ts=ts, turn_id=turn_id,
                                             native_id=native_id))
                result["outcome"] = outcome or "unknown"
            elif kind in ("round.started", "round.accepted"):
                result.update(self._native_attempt(conn, binding, kind=kind, attempt_id=attempt_id,
                                                   ts=ts, turn_id=turn_id))
                if kind == 'round.started' and result.get('native_attempt_recorded') and turn_id:
                    self._monitor_progress(conn, binding, ts, turn_id, only_if_inactive=True)
            elif native_progress:
                started = self._monitor_progress(conn, binding, ts, turn_id)
                result["quota_recovered"] = self._model_answered(conn, binding, turn_id, ts=ts, started_ts=started)
            elif kind == "model_progress":
                entry = self._attempt_entry(conn, binding, attempt_id)
                if not entry or entry.get("kind") != "round.started":
                    result.update({"attempt_known": False, "reason": "attempt_not_recorded"})
                elif entry.get("turn_closed_at") is not None:
                    # A late delta from a closed attempt cannot prove fresh quota recovery.
                    result.update({"attempt_known": True, "stale": True,
                                   "reason": "before_turn_closed",
                                   "turn_closed_at": float(entry["turn_closed_at"])})
                elif float(ts) <= float(entry.get("last_activity_ts") or entry.get("ts") or 0):
                    result.update({"attempt_known": True, "stale": True, "reason": "before_last_activity"})
                else:
                    self._monitor_progress(conn, binding, ts, entry.get('turn_id'))
                    result["quota_recovered"] = self._model_answered(conn, binding, entry.get('turn_id'), ts=ts,
                                                                     started_ts=entry.get("ts"))
                    self._attempt_patch(conn, binding, attempt_id, last_activity_ts=float(ts))
                    result.update({"attempt_known": True, "last_activity_ts": float(ts)})
            elif kind == "session_idle":
                result.update(self._monitor_idle(conn, binding, ts, native_id, now_ts, process_pid))
            elif kind == "compacted":
                self._save_binding_state(conn, binding, "compacted", {"at": max(float(ts), self._compacted_at(conn, binding))}, ts)
            elif kind == "session_end":
                result['monitor_recorded'] = self._monitor_session_end(conn, binding, ts)
                if type(ts) in (int, float) and math.isfinite(ts):
                    result['tools_retired'] = delivery_due.retire_tools(conn, binding, float(ts))
            elif kind == "turn_start":
                result.update(self._monitor_turn(conn, actor, binding, kind, ts, turn_id or attempt_id, outcome, reason, now_ts, process_pid))
            elif kind == "turn_end":
                # A host may call the turn completed and still say, in `error`, why the model never answered.
                if outcome == "failed" or (outcome == "completed" and error):
                    status, spent, window = watchdog.host_error(status, error)
                    if spent:
                        outcome = "failed"
                        result["quota"] = self._quota_in_txn(
                            conn, actor, binding, status=status, limit_window=window, reason="quota_exhausted",
                            ts=ts, now_ts=now_ts)
                result["outcome"] = outcome or "unknown"
                if outcome in ("completed", "failed", "cancelled", "interrupted"):
                    result.update(self._monitor_turn(conn, actor, binding, kind, ts, turn_id or attempt_id, outcome, reason, now_ts, status=status,
                                                     answered=not error))
                    if isinstance(turn_id, str) and turn_id and type(ts) in (int, float) and math.isfinite(ts):
                        result['tools_retired'] = delivery_due.retire_tools(conn, binding, float(ts), turn=turn_id)
                if result.get('monitor_recorded') is not False:
                    monitor = self._monitor_state(conn, binding)
                    same_turn = not monitor or not turn_id or (monitor.get('turn') == turn_id and
                                (result.get('monitor_recorded') is True or monitor.get('active')))
                    if same_turn:
                        self._quota_activity(conn, binding, ts=ts, closed=True)
                if isinstance(attempt_id, str) and attempt_id:
                    self._attempt_patch(conn, binding, attempt_id, turn_closed_at=float(ts))
            if kind in ("tool_start", "tool_end", "model_progress") and not result.get("stale"):
                delivery_due.turn_moved(conn, binding, float(ts), own=result.get("due_key"), now_ts=now_ts)
            self.storage.record_action(conn, actor, "host.event", act_key, digest, result, now_ts)
            return result

    #: 原生尝试的记录键：`binding_state(binding_id, generation, key)` 里存最近若干次尝试。
    NATIVE_ATTEMPT_KEY = "native_attempts"
    NATIVE_ATTEMPT_KEEP = 8

    @staticmethod
    def _binding_state(conn, binding, key):
        """One named piece of what Office keeps about a session; missing or unreadable reads as empty."""
        row = conn.execute("SELECT value_json FROM binding_state WHERE binding_id=? AND generation=? AND key=?",
                           (binding[0], int(binding[1]), key)).fetchone()
        try:
            value = json.loads(row[0]) if row and row[0] else {}
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _save_binding_state(conn, binding, key, value, at):
        conn.execute("INSERT INTO binding_state(binding_id,generation,key,value_json,updated_at) VALUES(?,?,?,?,?)"
                     " ON CONFLICT(binding_id,generation,key) DO UPDATE SET value_json=excluded.value_json,"
                     "updated_at=excluded.updated_at", (binding[0], int(binding[1]), key, canonical_json(value), at))

    def _attempt_book(self, conn, binding):
        """这条绑定**代次**下的尝试小表（没有就是空表）。"""
        return self._binding_state(conn, binding, self.NATIVE_ATTEMPT_KEY)

    def _attempt_save(self, conn, binding, seen):
        self._save_binding_state(conn, binding, self.NATIVE_ATTEMPT_KEY, seen, time.time())

    def _native_attempt(self, conn, binding, *, kind, attempt_id, ts, turn_id=None):
        """Record the start of one native attempt."""
        key = str(attempt_id)
        subject = re.match(r"^([^:#]+):([0-9]+)#", key)
        if subject and (str(binding[0]), int(binding[1])) != (subject[1], int(subject[2])):
            return {"native_attempt_recorded": False, "attempt_id": key,
                    "reason": "attempt_belongs_to_another_segment"}
        seen = self._attempt_book(conn, binding)
        if (seen.get(key) or {}).get("kind") == "round.started":
            return {"native_attempt_recorded": False, "attempt_id": key, "reason": "attempt_already_started"}
        seen[key] = {"ts": float(ts), "turn_id": turn_id, "kind": kind,
                     "last_activity_ts": float(ts), "turn_closed_at": None}
        for old in sorted(seen, key=lambda k: seen[k].get("ts") or 0)[:-self.NATIVE_ATTEMPT_KEEP]:
            seen.pop(old)
        self._attempt_save(conn, binding, seen)
        return {"native_attempt_recorded": True, "attempt_id": key}

    def _attempt_patch(self, conn, binding, attempt_id, **fields):
        """改一条原生尝试记录上的字段（心跳事实的唯一写口）。尝试不存在 ⇒ None（不新造）。

        缺事实路径不判：没记过这次尝试，就不给它编时间轴 —— 调用方拿到 None 自己决定"不判"。
        """
        seen = self._attempt_book(conn, binding)
        if str(attempt_id) not in seen:
            return None
        entry = dict(seen[str(attempt_id)] or {})
        entry.update(fields)
        seen[str(attempt_id)] = entry
        self._attempt_save(conn, binding, seen)
        return entry

    def _attempt_entry(self, conn, binding, attempt_id):
        """读一条原生尝试记录（**不写**）：心跳事实的只读面，与 `_attempt_patch` 同一张表。"""
        entry = self._attempt_book(conn, binding).get(str(attempt_id))
        return dict(entry) if isinstance(entry, dict) else None

    #: Valid native host events.
    HOST_EVENT_KINDS = ("tool_start", "tool_progress", "tool_end", "turn_start", "turn_end", "session_idle", "session_end", "compacted", "quota", "loaded", "skill_opened",
                        "model_progress", "round.started", "round.accepted")

    def _compacted_at(self, conn, binding):
        """When this session's context was last compacted: whatever it had been given before is gone from it."""
        return self._binding_state(conn, binding, "compacted").get("at", 0)

    def _monitor_state(self, conn, binding):
        return self._binding_state(conn, binding, "turn_monitor")

    def _save_monitor(self, conn, binding, state, at):
        self._save_binding_state(conn, binding, "turn_monitor", state, at)

    def _monitor_turn_closed(self, conn, binding, turn):
        state = self._monitor_state(conn, binding)
        closed = state.get('closed_turns') if isinstance(state.get('closed_turns'), list) else []
        return (turn in closed or
                (state.get('turn') == turn and not state.get('active') and
                 state.get('outcome') in ('completed', 'failed', 'cancelled', 'interrupted')) or
                any(entry.get('turn_id') == turn and entry.get('turn_closed_at') is not None
                    for entry in self._attempt_book(conn, binding).values() if isinstance(entry, dict)))

    def _monitor_progress(self, conn, binding, ts, turn, *, only_if_inactive=False):
        if not isinstance(turn, str) or not turn or type(ts) not in (int, float) or not math.isfinite(ts):
            return
        state = self._monitor_state(conn, binding)
        if turn in state.get('closed_turns', []):
            return
        if turn == state.get('turn'):
            if state.get('active'):
                return state.get('started_ts', state.get('at') if not state.get('inferred') else None)
            return
        if only_if_inactive and state.get('active'):
            return
        if turn in state.get('previous_turns', []):
            return
        if float(ts) <= float(state.get('at', 0)):
            return
        previous = state.get('previous_turns', [])
        if state.get('turn'):
            previous = (previous + [state['turn']])[-16:]
        self._clear_idle_monitor(conn, binding, state, ts)
        state.update(turn=turn, at=float(ts), active=True, idle_turn=None, idle_facts={}, inferred=True, started_ts=None,
                     previous_turns=previous, active_pid=None, active_birth=None)
        self._save_monitor(conn, binding, state, float(ts))

    def _monitor_turn(self, conn, actor, binding, kind, ts, turn, outcome, reason, now_ts, process_pid=None, *, status=None, answered=True):
        if not isinstance(turn, str) or not turn or type(ts) not in (int, float) or not math.isfinite(ts):
            return {"monitor_recorded": False}
        state = self._monitor_state(conn, binding)
        # A failure notice uses the failure namespace. Retired interruption facts remain history.
        failure = state.get('failure_fact')
        if failure is not None and (not isinstance(failure, str) or not failure.startswith('turn-failure-')):
            state.pop('failure_fact')
        updated_at = time.time() if now_ts is None else float(now_ts)
        at = float(ts)
        recovered = False
        requeue = []
        if kind == 'turn_start':
            if turn in state.get('closed_turns', []):
                return {"monitor_recorded": False, "stale": True}
            if state.get('turn') == turn and state.get('active') and state.get('inferred') and at <= float(state.get('at', 0)):
                state.update(started_ts=at, inferred=False, active_pid=process_pid,
                             active_birth=(self._pending_ctx_ctx() or {}).get('observed_process_birth'))
                self._save_monitor(conn, binding, state, updated_at)
                return {"monitor_recorded": True, "late_start": True, "quota_recovered": False}
            if at <= float(state.get('at', 0)) or state.get('turn') == turn or turn in state.get('previous_turns', []):
                return {"monitor_recorded": False, "stale": True}
            self._clear_idle_monitor(conn, binding, state, ts)
            if state.get('turn'):
                state['previous_turns'] = (state.get('previous_turns', []) + [state['turn']])[-16:]
            state.update(turn=turn, at=at, active=True, idle_turn=None, idle_facts={}, inferred=False, started_ts=at,
                         active_pid=process_pid, active_birth=(self._pending_ctx_ctx() or {}).get('observed_process_birth'))
        else:
            previous = float(state.get('at', 0))
            if outcome == 'cancelled':
                facts = state.get('interruption_facts')
                if isinstance(facts, dict):
                    clarified = False
                    for fact, record in list(facts.items()):
                        turns = record.get('turns') if isinstance(record, dict) else None
                        if isinstance(turns, dict) and turn in turns:
                            del turns[turn]
                            clarified = True
                            if not turns:
                                del facts[fact]
                    if clarified:
                        if not facts:
                            state['interruption_visible'] = False
                        if state.get('turn') == turn and not state.get('active'):
                            state['outcome'] = 'cancelled'
                        self._save_monitor(conn, binding, state, updated_at)
                        return {'monitor_recorded': True, 'clarified': True, 'quota_recovered': False}
                if not state.get('active'):
                    if state.get('turn') == turn and state.get('outcome') in ('completed', 'failed', 'cancelled'):
                        return {'monitor_recorded': False, 'stale': True}
                    closed = state.get('closed_turns') if isinstance(state.get('closed_turns'), list) else []
                    state['closed_turns'] = list(dict.fromkeys([*closed, turn]))[-16:]
                    if not state.get('turn'):
                        state.update(turn=turn, at=at, active=False, outcome='cancelled', inferred=True, started_ts=None)
                    elif state.get('turn') == turn:
                        state['outcome'] = 'cancelled'
                    self._save_monitor(conn, binding, state, updated_at)
                    return {'monitor_recorded': True, 'quota_recovered': False}
            matched = state.get('turn') == turn and state.get('active') and math.floor(at) >= math.floor(previous)
            if not matched:
                new_terminal = outcome == 'failed' or (not state.get('active') and
                    (outcome == 'interrupted' or (outcome == 'completed' and state.get('interruption_visible'))))
                if (not new_terminal or turn == state.get('turn') or turn in state.get('previous_turns', [])
                        or turn in state.get('closed_turns', []) or at <= previous or state.get('last_failed_turn') == turn):
                    return {"monitor_recorded": False, "stale": True}
                if not state.get('active'):
                    self._clear_idle_monitor(conn, binding, state, ts)
                    if state.get('turn'):
                        state['previous_turns'] = (state.get('previous_turns', []) + [state['turn']])[-16:]
                    state.update(turn=turn, at=at, active=False, idle_turn=None, idle_facts={}, outcome=outcome,
                                 inferred=True, started_ts=None)
                if outcome == 'failed':
                    state['last_failed_turn'] = turn
            else:
                state.update(at=max(at, previous), active=False, outcome=outcome)
            closed = state.get('closed_turns') if isinstance(state.get('closed_turns'), list) else []
            state['closed_turns'] = (list(dict.fromkeys([*closed, turn])))[-16:]
            if outcome == 'completed' and answered:
                state['failure_fact'] = None
                state['interruption_visible'] = False
                state['interruption_facts'] = {}
                started = state.get('started_ts', previous if not state.get('inferred') else None)
                recovered = bool(started is not None and self._quota_activity(conn, binding, ts=max(at, previous), started_ts=started))
            elif outcome in ('failed', 'interrupted'):
                from delivery.worker import quota_blocked
                actionable = not quota_blocked(conn, *binding)
                if outcome == 'interrupted':
                    if actionable and reason != 'superseded':
                        runnable = work_runnable.runnable_work(
                            conn, actor, person=self._request_person(conn, actor))
                        requeue = self._record_interruption(conn, actor, binding, state, turn, at, runnable['items'], now_ts)
                    else:
                        state['interruption_visible'] = False
                elif actionable:
                    self._notify_turn_failure(conn, actor, binding, state, reason, status, now_ts)
        self._save_monitor(conn, binding, state, updated_at)
        if requeue:
            from delivery.selection import candidates
            boxes = [box for fact, box in requeue if candidates(conn, box, only={fact})]
            if boxes:
                self._arm_batch_due(conn, [{'box': box} for box in boxes], touched=boxes,
                                    now_ts=time.time() if now_ts is None else now_ts)
        return {"monitor_recorded": True, "quota_recovered": recovered}

    def _monitor_idle(self, conn, binding, ts, turn, now_ts, process_pid):
        state = self._monitor_state(conn, binding)
        if (not isinstance(turn, str) or not turn
                or type(ts) not in (int, float) or not math.isfinite(ts)
                or state.get('turn') != turn or state.get('active') or state.get('outcome') != 'completed'
                or state.get('idle_turn') == turn
                or float(ts) < float(state.get('at', 0))):
            return {"monitor_recorded": False}
        birth = (self._pending_ctx_ctx() or {}).get('observed_process_birth')
        state.update(idle_turn=turn, at=float(ts), process_pid=process_pid, process_birth=birth)
        self._save_monitor(conn, binding, state, time.time() if now_ts is None else float(now_ts))
        due = delivery_due.arm(conn, 'idle_work', binding[0], float(ts) + 900,
                                         binding_id=binding[0], binding_gen=binding[1],
                                         payload={'turn': turn, 'idle_at': float(ts)}, now_ts=now_ts)
        return {"monitor_recorded": True, "due_at": due['due_at']}

    def _clear_idle_monitor(self, conn, binding, state, ts):
        if state.get('idle_turn') and ts >= float(state.get('at', 0)):
            delivery_due.clear(conn, 'idle_work', binding[0], now_ts=ts)

    def _monitor_session_end(self, conn, binding, ts):
        state = self._monitor_state(conn, binding)
        if not state or type(ts) not in (int, float) or not math.isfinite(ts) or ts <= float(state.get('at', 0)):
            return False
        self._clear_idle_monitor(conn, binding, state, ts)
        state.update(active=False, idle_turn=None, idle_facts={}, at=float(ts))
        self._save_monitor(conn, binding, state, float(ts))
        return True

    def _tool_call(self, binding, *, turn_id, native_id):
        """原生调用标识。缺 `turn_id` 或 `native_id` 就不是"双关联"，不受理。"""
        if not (isinstance(turn_id, str) and turn_id) or not (isinstance(native_id, str) and native_id):
            raise CoreError("invalid_request",
                            "工具事件必须带 turn_id 与 native_id（双关联）",
                            en="tool events must carry turn_id and native_id (double association)",
                            field="turn_id" if not turn_id else "native_id")
        return watchdog.ToolCall(binding_id=binding[0], generation=int(binding[1]),
                                 turn_id=turn_id, native_id=native_id)

    @staticmethod
    def _revision_of(version):
        """宿主自报的进展版本：接受非负整数或其十进制字符串；别的形状就是"没报"（None）。"""
        if isinstance(version, bool):
            return None
        if isinstance(version, int):
            return version if version >= 0 else None
        if isinstance(version, str) and version.isdigit():
            return int(version)
        return None

    def _tool_arm(self, conn, call, *, ts, version, now_ts, process_pid=None, tool_name=None):
        """`tool_start`：登记这次原生调用的到期时刻（带它当时看到的进展版本）。

        为什么现在要真的登记：不登记就没有任何到期项会在工具卡住时醒来，"工具卡死"这条队列
        永远没有输入。截止时刻 = 原生开始时刻 + `TOOL_LOOK_SECONDS`（不是"收到事件的时刻"）。
        """
        due_mod = delivery_due
        revision = self._revision_of(version) or 0
        birth = (self._pending_ctx_ctx() or {}).get('observed_process_birth')
        observation = {'tool_started': float(ts)}
        if type(process_pid) is int and birth and watchdog.shell_tool(tool_name):
            observation.update(process_pid=process_pid, process_birth=birth)
        row = due_mod.arm_tool(conn, call, ts + due_mod.TOOL_LOOK_SECONDS, progress_revision=revision,
                               owner_ref=call.binding_id, observation=observation, now_ts=now_ts)
        return {"due_key": row["due_key"], "due_at": row["due_at"], "state": row["state"],
                "progress_revision": revision}

    def _tool_progress(self, conn, binding, *, ts, turn_id, native_id, version, now_ts):
        """`tool_progress`：真的有增量才推后并**同一条语句写回**新版本。

        重复输出不推进（宿主自报的版本没变就不动）；版本读不到也不动 —— 用旧值重推会让下一次
        比较得出"有进展"，把一次真卡住说成正常。
        """
        due_mod = delivery_due
        call = self._tool_call(binding, turn_id=turn_id, native_id=native_id)
        revision = self._revision_of(version)
        key = due_mod.tool_key(call)
        if revision is None:
            return {"due_key": key, "progress_revision": None, "advanced": False}
        # 只有**真的比行里记的新**才算进展：重复输出（版本没动）不推后，否则一次真卡住会被
        # 每一行重复输出说成"还在动"，告警永远不会来。
        current = due_mod.get(conn, key)
        seen = ((current or {}).get("payload") or {}).get("progress_revision")
        if current is None or not isinstance(seen, int) or revision <= seen:
            return {"due_key": key, "progress_revision": seen, "advanced": False}
        row = due_mod.advance_tool(conn, current, ts + due_mod.TOOL_LOOK_SECONDS,
                                   progress_revision=revision, now_ts=now_ts)
        return {"due_key": key, "progress_revision": revision, "advanced": row is not None}

    def _tool_end(self, conn, binding, *, ts, turn_id, native_id):
        """`tool_end`：这次调用结束了，到期项退休（已 clear 的再 clear 是无操作）。"""
        due_mod = delivery_due
        call = self._tool_call(binding, turn_id=turn_id, native_id=native_id)
        row = due_mod.clear(conn, "tool_hang", due_mod.tool_key(call).split(':', 1)[1], now_ts=ts)
        return {"due_key": due_mod.tool_key(call), "cleared": row is not None}

    #: 该绑定当前加载版本的持久键（与 `quota` / `native_attempts` 同一个 `binding_state`）。
    LOADED_KEY = "loaded"

    def _loaded_in_txn(self, conn, binding, *, version, process_pid=None, native_id=None, now_ts=None):
        """记下本绑定**本代次**此刻加载的版本（`host.event(kind="loaded")` 的落点）。

        为什么写 `binding_state` 而不是 `due` 或 `bindings` 的新列：前者会被消费掉（一消费事实
        就丢了），后者要迁移；`binding_state` 已按 `(binding, generation, key)` 存同类"此刻状态"
        （quota 就在那里），加一个键就是最小净段。返回 `changed` 与 `previous`，让调用方能答
        "是不是刚换的版本"，不必自己再查一遍。
        """
        at = time.time() if now_ts is None else float(now_ts)
        prev = self.loaded_version(conn, binding[0])
        self._save_binding_state(conn, binding, self.LOADED_KEY, {
            "version": version, "at": at, "process_pid": process_pid, "native_id": native_id,
            "process_birth": (self._pending_ctx_ctx() or {}).get("observed_process_birth")}, at)
        return {"version": version, "previous": prev["version"],
                "changed": prev["version"] != version}

    def loaded_version(self, conn, binding_id=None):
        """读口（UI 与宿主同一形状）：`{version, at, generation, known}`。

        一条 SQL 同时说清两件事：读哪一行（`key='loaded'`）与**哪一代**（`bindings.generation`
        就是现在活着的代次）—— 旧代次留下的行因此不可能被当成当前加载，不需要第二份查询、
        也不需要"清理旧版本"的扫描。`known=False` 表示未上报，或上报了未知版本；
        `release.status` 将该事实与最新发版对照。当前加载版本由宿主上报。
        """
        if not binding_id:
            return {"version": None, "at": None, "generation": None, "known": False}
        row = conn.execute(
            "SELECT bs.value_json, bs.generation FROM binding_state bs"
            " JOIN bindings b ON b.binding_id=bs.binding_id AND b.generation=bs.generation"
            " WHERE bs.binding_id=? AND bs.key=?", (binding_id, self.LOADED_KEY)).fetchone()
        try:
            state = json.loads(row["value_json"] or "{}") if row is not None else {}
        except (TypeError, ValueError):
            state = {}
        if not isinstance(state, dict) or not state.get("version"):
            return {"version": None, "at": None, "generation": None, "known": False}
        return {"version": state["version"], "at": state.get("at"),
                "generation": int(row["generation"]), "known": True}

    def _quota_in_txn(self, conn, actor, binding, *, status, limit_window, reason, ts, now_ts):
        """额度状态是**绑定/代次的持久状态**，不是到期项。"""
        from delivery.worker import quota_bindings, quota_blocked
        peers = quota_bindings(conn, *binding)
        recovered = [v.get("recovered_at") for peer in peers for r in conn.execute(
            "SELECT value_json FROM binding_state WHERE binding_id=? AND generation=? AND key='quota'"
            " AND json_valid(value_json)", peer) for v in [json.loads(r[0])] if isinstance(v, dict)]
        if float(ts) <= max((float(t) for t in recovered if type(t) in (int, float)), default=0):
            return {"blocked": any(quota_blocked(conn, *peer) for peer in peers), "notified": False, "stale": True}
        blocked = [peer for peer in peers if conn.execute(
            "SELECT 1 FROM binding_state WHERE binding_id=? AND generation=? AND key='quota'"
            " AND json_valid(value_json) AND json_extract(value_json,'$.blocked')=1", peer).fetchone()]
        personal = [peer for peer in peers if conn.execute(
            "SELECT 1 FROM bindings b WHERE b.binding_id=? AND b.generation=? AND NOT EXISTS"
            " (SELECT 1 FROM position_holders p WHERE p.position=b.actor)", peer).fetchone()]
        binding = blocked[0] if blocked else personal[0] if len(personal) == 1 else binding
        owner = conn.execute("SELECT actor FROM bindings WHERE binding_id=? AND generation=?", binding).fetchone()
        if owner:
            actor = owner["actor"]
        at = time.time() if now_ts is None else float(now_ts)
        state = self._binding_state(conn, binding, "quota")
        was_blocked = bool(state.get("blocked"))
        episode = int(state.get("episode") or 0)
        if type(state.get("recovered_at")) in (int, float) and float(ts) <= state["recovered_at"]:
            return {"blocked": was_blocked, "notified": False, "episode": episode, "stale": True}
        decision = watchdog.quota_decision(
            was_blocked, status=status, limit_window=limit_window, reason=reason)
        out = {"blocked": decision.blocked, "notified": decision.notify,
               "episode": episode}
        if decision.notify:
            out["episode"] = episode = episode + 1
            if notice := self._notify_quota(conn, actor, binding, episode, status, limit_window, now_ts):
                out["notice_letter"] = notice
            else:
                out["notified"] = False
        if not decision.notify:
            if was_blocked and watchdog.quota_decision(False, status=status, limit_window=limit_window, reason=reason).blocked:
                state["observed_at"] = max(float(ts), float(state.get("observed_at", 0)))
                self._save_binding_state(conn, binding, "quota", state, at)
            return out
        before = (self._pending_approval_routes(conn)
                  if decision.blocked and not was_blocked else ())
        state = {"blocked": decision.blocked, "episode": episode,
                 "status": status, "limit_window": limit_window, "observed_at": float(ts),
                 "recovered_at": state.get("recovered_at")}
        self._save_binding_state(conn, binding, "quota", state, at)
        self._reroute_pending_approvals(conn, before, now_ts)
        return out

    def _model_answered(self, conn, binding, turn, *, ts, started_ts):
        """The one place that decides a stopped session works again: its model answered in a newer turn.

        That ends the reported failure, so its unread notice is withdrawn and the next failure is news.
        It also ends a quota block. Returns whether a quota block ended."""
        state = self._monitor_state(conn, binding)
        if state.get('failure_fact') and state.get('active') and turn in (None, state.get('turn')):
            state['failure_fact'] = None
            self._save_monitor(conn, binding, state, float(ts))
        return started_ts is not None and self._quota_activity(conn, binding, ts=ts, started_ts=started_ts)

    def _quota_activity(self, conn, binding, *, ts, started_ts=None, closed=False):
        from delivery.worker import quota_bindings
        peers = quota_bindings(conn, *binding)
        # Only a real recovery transition needs the pending-approval refresh. Closed turns,
        # stale/repeated events and still-blocked peers must not pre-scan every pending request.
        recovering = []
        for peer in peers:
            state = self._binding_state(conn, peer, "quota")
            if not state.get("blocked") or state.get("observed_at") is None:
                continue
            if closed:
                state["closed_at"] = max(float(ts), float(state.get("closed_at") or 0))
                self._save_binding_state(conn, peer, "quota", state, float(ts))
                continue
            last = max(float(state["observed_at"]), float(state.get("closed_at") or 0))
            if float(ts) <= last or (started_ts is not None and float(started_ts) <= last):
                continue
            recovering.append((peer, state))
        if not recovering:
            return False
        at = time.time()
        before = self._pending_approval_routes(conn)
        for peer, state in recovering:
            state["blocked"] = False
            state["recovered_at"] = float(ts)
            self._save_binding_state(conn, peer, "quota", state, float(ts))
        self._reroute_pending_approvals(conn, before, at)
        self._release_pending_mail(conn, peers, at)
        return True

    def _release_pending_mail(self, conn, bindings, at):
        """Deliver what waited while the session could not be woken, in the same transaction."""
        units = set()
        for binding in bindings:
            actor = conn.execute("SELECT actor FROM bindings WHERE binding_id=? AND generation=?", binding).fetchone()[0]
            units.update((actor, *self._positions_of(conn, actor)))
        for unit in units:
            # Armed, not moved: with no reader at all the deadline was cleared. Nothing waiting clears it again.
            if delivery_due.get(conn, delivery_due.due_key("batch", unit)):
                delivery_due.arm_batch(conn, unit, at, now_ts=at)
