"""Office Core: the controlled entry, one transaction per business action, and the due facts.

Three things live here and nowhere else:

* the **controlled entry** (`handle`): identity comes only from the trusted context the entry
  fixed for this connection; the body may not carry or override it. Every transaction re-reads
  that context on the same connection before the caller can inspect or mutate a fact, so a
  revoked or rebound session cannot carry an old right into a write.
* the **business transaction**: one SQLite transaction covers the idempotency record, the business
  rows, and the due rows that say when to look again. Nothing outside SQLite happens inside it.
* the **due facts**: one table (`due`), epoch seconds, a version for compare-and-set, and one
  live row per fact. The earliest row is what the daemon waits for; there is no periodic scan.

Modules under `lib/` own their business rules and use Core's explicit transaction, clock
and authority contracts.
"""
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
from lib import watchdog
from lib.binding import BindingOperations
from lib.grant import GRANT_EXPIRY_JOIN, GrantOperations, _expiry_expired, _parse_expires_at
from lib.handover import HandoverOperations
from lib.mail import MailOperations, informational_need
from lib.position import PositionOperations
from lib.resource import ResourceOperations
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
    "capability_missing",  # 读取合同 §2.5：当前来源无法提供该一致性读取
    "workspace_map_invalid",  # 旧 workspace-map.json 读不懂：原样保留，不导入
    "workspace_map_unavailable",  # SQLite 工作区映射库不可读/未迁移
    "workspace_map_missing",  # 旧快照没有配套映射
    "busy",                # 数据库锁竞争未完成事务，可沿幂等协议重发
    "outcome_unknown",     # 原生文件可能已写入，完成回执尚未确认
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

#: 通知类信件的发信人（业务事实，不是身份）。
NOTICE_SENDER = "office"
from lib.mail import SYSTEM_MAIL_SENDER, letter_read_accepts

WORK_ACTIVE = "Active"
WORK_DONE = "Done"
WORK_CANCELLED = "Cancelled"
#: 交付状态里"这一份算数"的那个值（有效交付）。
SUB_EFFECTIVE = "effective"

#: 读 op：act_key 被 pop（读不写动作账本）。
_HANDLE_READ_OPS = frozenset({"office.context", "office.lookup", "letter.read", "work.runnable", "work.read",
                              "work.list", "work.get", "grant.show", "grant.list", "knowledge.read",
                              "resource.inventory", "usage.read", "release.status", "request.list",
                              "round.owner.show", "round.payload", "position.profile"})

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
    "organization.config.set": "organization_config_set",
    "identity.deactivate": "identity_deactivate",
    "position.retire": "position_retire",
    "position.profile": "position_profile",
    "position.duties.set": "position_duties_set",
    "delivery.batch_window.set": "delivery_batch_window_set",
    "grant.create": "grant_create",
    "grant.revoke": "grant_revoke",
    "grant.show": "grant_show",
    "grant.list": "grant_list",
    "knowledge.read": "knowledge_read",
    "knowledge.update": "knowledge_update",
    "resource.inventory": "resource_inventory",
    "resource.mcp_scan": "resource_mcp_scan",
    "resource.visibility": "resource_visibility",
    "letter.send": "letter_send",
    "letter.read": "letter_read",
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

#: 轮 op：靠轮令牌/所有权判权，`act_key` 不参与（带了也不剥）。**判据是前缀**，不是又抄一份名单
#: —— 端点侧 `r/endpoint._ROUND_OPS` 就取自这里（它原来抄了同样的 12 项）。
_ROUND_OPS = frozenset(op for op in _HANDLE_OPS if op.startswith("round."))

def org_config_box_key(key):
    """`boxes.<box>.locale` → <box>；不是信箱级键 ⇒ None。信箱名不含点。"""
    if not isinstance(key, str) or not key.startswith(ORG_CONFIG_BOX_PREFIX):
        return None
    name, _, field = key[len(ORG_CONFIG_BOX_PREFIX):].rpartition(".")
    if not name or "." in name or field not in ORG_CONFIG_BOX_FIELDS:
        return None
    return name


def check_ref(ref, what):
    # Workspaces and grants are logical names, including older names with empty segments.
    try:
        return work_result.check_ref_shape(ref, what=what, path=False)
    except work_result.ResultRefused as exc:
        raise CoreError(exc.code, exc.message, en=exc.en) from exc


def check_box_name(name, field="mailbox"):
    if (not isinstance(name, str) or not name or len(name) > 200 or name in (".", "..")
            or any(c in name for c in ("/", "\\", "\x00"))):
        raise CoreError("invalid_request", "信箱地址须为单个名称",
                        en="A mailbox address must be a single name", field=field)
    return name


ORG_CONFIG_BOX_PREFIX = "boxes."
ORG_CONFIG_BOX_FIELDS = ("locale",)
LOCALES = ("zh", "en")
DEFAULT_LOCALE = "en"

ORG_CONFIG_ALLOWED_KEYS = ("panel.company", "locale")
ORG_CONFIG_COMPANY_MAX = 60


def check_op(op):
    """交付清单的 op 只有两种：写一份新字节，或删掉一份（墓碑）。"""
    if op not in ("write", "delete"):
        raise CoreError("invalid_request", f"change_set op 必须是 write/delete，得到 {op!r}",
                        en=f"change_set op must be write/delete, got {op!r}")
    return op


_TXN_CORE = contextvars.ContextVar("office_txn_core", default=None)


class Core(BindingOperations, GrantOperations, PositionOperations, MailOperations,
           HandoverOperations, RoundOperations, ResourceOperations, UsageOperations):
    """Office Core。home 显式传入（测试与真实运行都不依赖导入期常量）。"""

    #: 显式 mixin 契约：这些是 Core 拥有的规则/事实引用，不是复制的策略。
    CoreError = CoreError
    _check_box_name = staticmethod(check_box_name)
    CODES = CODES
    check_ref = staticmethod(check_ref)
    check_op = staticmethod(check_op)
    canonical_json = staticmethod(canonical_json)
    digest_change_set = staticmethod(digest_change_set)
    scope_covers = staticmethod(scope_covers)
    _parse_expires_at = staticmethod(_parse_expires_at)
    _expiry_expired = staticmethod(_expiry_expired)

    # ================================================================ 基础设施
    def __init__(self, home, governance_actors=None, registered_refs=None,
                 artifact_root=None):
        self.home = Path(home)
        self.artifact_root = Path(artifact_root) if artifact_root else (self.home / "artifacts")
        self.db_path = self.home / "office_core.db"
        self.storage = storage.Storage(self.db_path, txn_context=self._core_txn_context)
        _rr = registered_refs or {}
        self.registered_refs = {k: set(_rr.get(k) or _rr.get(k + "_refs") or ())
                               for k in ("workspace", "group", "skill")}
        # Fresh homes reserve office.admin. Authority still requires an appointed holder.
        if governance_actors is None:
            _cfg = self._config()
            _raw = _cfg.get("governance_actors", ["office.admin"])
            governance_actors = ([g for g in _raw if isinstance(g, str) and g.strip()]
                                 if isinstance(_raw, list) else ())
        self._gov_static = set(governance_actors or ())
        #: 受控入口在本线程挂上的 pending trusted_ctx；`_txn` 每个事务开头按当前事实重读它。
        self._pending_ctx = threading.local()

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
        """`<prefix>-<n>`：n 是那张表里该列的下一个序号（主键冲突由调用方重试）。

        ★ 签名与两个既有调用方（`lib/grant.py` 的授权号、`lib/handover.py` 的申请号）一致。
          曾经有一版只按 `actions` 的 op 前缀计数 —— 那是**另一张表的事实**：授权号取决于
          grants 表有几行，不是"发过几次 grant 动作"；按动作计数会把撤销/重放也算进序号。
        """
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

    @staticmethod
    def _is_position_address(conn, name):
        """A registered position may be vacant."""
        return isinstance(name, str) and bool(name.strip()) and conn.execute(
            "SELECT 1 FROM position_holders WHERE position=?", (name,)).fetchone() is not None

    def _principals(self, actor, conn):
        return {actor} | {row[0] for row in conn.execute(
            "SELECT position FROM position_holders WHERE holder=?", (actor,))}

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
                            f"请求含未知字段 {unknown}（操作 {fn.__name__}）",
                            en=f"The request has unknown fields {unknown} (operation {fn.__name__})",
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
        return self._with_pending(tc, lambda: getattr(self, method)(actor, **payload))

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

    def organization_config_set(self, actor, *, patch, expected_version, act_key,
                                phase="applied", new_version=None, scope=None, now_ts=None,
                                reason=""):
        """用户的展示配置，宿主持锁写入；Core 先授权，再记录成功的写入。"""
        if not isinstance(patch, dict) or not patch:
            raise CoreError("invalid_request", "patch 必填（非空对象）", en="patch is required (a non-empty object)", field="patch")
        if not isinstance(expected_version, str) or len(expected_version) != 64 or \
                any(c not in "0123456789abcdef" for c in expected_version.lower()):
            raise CoreError("invalid_request", "expected_version 必须是 config 字节 sha256 全串（64 位十六进制）", en="expected_version must be the full sha256 of the config bytes (64 hex characters)",
                            field="expected_version")
        if phase not in ("authorize", "applied"):
            raise CoreError("invalid_request", "phase 只能是 authorize / applied", en="phase must be authorize / applied", field="phase")
        bad = sorted(k for k in patch if k not in ORG_CONFIG_ALLOWED_KEYS and org_config_box_key(k) is None)
        if bad:
            raise CoreError("invalid_request", "只可修改公司名与语言设置",
                            en="Only company name and language settings can be changed here", fields=bad)
        # 修复批 4 B：公司名只能是字符串（或 null = 清掉）；空/空白串与 null 同义（"没设置"）。
        #   长度按**面板标题**卡上限：太长会把标题挤爆，也挡住"把整段话塞进公司名"。
        if "panel.company" in patch:
            _co = patch["panel.company"]
            if _co is not None and not isinstance(_co, str):
                raise CoreError("invalid_request",
                                "panel.company 必须是字符串或 null（null/空串 = 清掉公司名）",
                                en="panel.company must be a string or null (null/empty clears the company name)",
                                field="panel.company")
            if isinstance(_co, str) and len(_co.strip()) > ORG_CONFIG_COMPANY_MAX:
                raise CoreError("invalid_request",
                                "panel.company 太长（最多 %d 个字符，现在是 %d）"
                                % (ORG_CONFIG_COMPANY_MAX, len(_co.strip())),
                                en="panel.company is too long (at most %d characters, got %d)"
                                   % (ORG_CONFIG_COMPANY_MAX, len(_co.strip())),
                                field="panel.company")
        if "locale" in patch and patch["locale"] is not None and patch["locale"] not in LOCALES:
            raise CoreError("invalid_request", "locale 只能是 zh / en 或 null（清掉公司设置）", en="locale must be zh / en or null (clears the company setting)", field="locale")
        for k, v in sorted(patch.items()):                  # 信箱级语言：形状同公司级（信箱是否登记由宿主判）
            if org_config_box_key(k) is not None and v is not None and v not in LOCALES:
                raise CoreError("invalid_request", "%s 只能是 zh / en 或 null（清掉信箱设置）" % k,
                                en="%s must be zh / en or null (clears the mailbox setting)" % k, field=k)
        if not act_key:
            raise CoreError("invalid_request", "act_key 必填", en="act_key is required")
        self._check_actor(actor)
        scope = sorted(patch)
        params = {"patch": patch, "expected_version": expected_version, "scope": scope}
        with self._txn() as conn:
            if actor != self._request_user():
                raise CoreError("unauthorized_attempt", "只有用户能保存组织展示设置",
                                en="Only the user can save organization display settings", reason_code="user_required")
            if phase == "authorize":
                return {"ok": True, "authorized": True, "phase": "authorize",
                        "action": "organization.config.set", "expected_version": expected_version,
                        "authorized_by": "management",
                        "keys": sorted(patch)}
            # ② 写成功后的事实（幂等：同键同参回首次；异参 conflict）
            replay, digest = self.storage.action_replay(conn, actor, "organization.config.set", act_key, params)
            if replay is not None:
                return replay
            if new_version is not None:
                if not isinstance(new_version, str) or len(new_version) != 64:
                    raise CoreError("invalid_request", "new_version 必须是写后 config 的 sha256 全串", en="new_version must be the full sha256 of the config after the write",
                                    field="new_version")
            result = {"ok": True, "saved": True, "phase": "applied",
                      "action": "organization.config.set", "keys": sorted(patch),
                      "expected_version": expected_version, "new_version": new_version,
                      "actor": actor, "scope": scope,
                      "authorized_by": "management",
                      "acted_at": self._now(now_ts)}
            # ★ H2（设计稿 §4.2）：`reason` 可选。**只为把"为什么改"记进这条事实**，
            #   不参与授权、不参与幂等摘要（摘要仍只看 `params`）。不传就是空串（旧形状不变）。
            if reason:
                result["reason"] = str(reason)
            self.storage.record_action(conn, actor, "organization.config.set", act_key, digest, result, now_ts)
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

    def _can_manage_project(self, conn, actor, project_ref, now_ts=None):
        """同一事务内按确切项目、本人及现任岗位判项目管理权。"""
        return bool(project_ref and self._managed_project_refs(conn, actor, project_ref, now_ts))

    def _managed_project_refs(self, conn, actor, project_ref=None, now_ts=None):
        if not actor:
            return set()
        subjects = work_result._positions_held(conn, actor) | {actor}
        return {row["project_ref"] for row in self._project_grants(conn, project_ref, now_ts)
                if row["subject_ref"] in subjects}

    @classmethod
    def _project_grants_rows(cls, conn, project_ref=None, now_ts=None, *, exclude=None):
        if exclude is None:
            active = _TXN_CORE.get()
            exclude = active._governance_positions() if active is not None else ()
        rows = conn.execute(
            "SELECT DISTINCT g.project_ref,g.subject_ref,g.expires_at,d.due_at FROM grants g"
            f" JOIN position_holders p ON (p.position,p.project_ref)=(g.subject_ref,g.project_ref) {GRANT_EXPIRY_JOIN}"
            " WHERE g.revoked_at IS NULL AND (? IS NULL OR g.project_ref=?) AND json(g.actions_json)=json_array(?)",
            (project_ref, project_ref, PROJECT_MANAGE))
        now, excluded = (time.time() if now_ts is None else now_ts), set(exclude or ())
        return [row for row in rows if row["subject_ref"] not in excluded
                and not cls._expiry_expired(row["expires_at"], now, row["due_at"])]

    def _project_grants(self, conn, project_ref=None, now_ts=None):
        return self._project_grants_rows(conn, project_ref, now_ts, exclude=self._governance_positions())

    def _position_management_project(self, conn, position, *, project_ref=None, now_ts=None):
        """返回普通岗位所属项目。组织岗位和持有在效项目管理权的岗位走组织审批。"""
        row = conn.execute("SELECT project_ref FROM position_holders WHERE position=?",
                           (position,)).fetchone()
        if row is not None:
            assigned = row["project_ref"]
            if project_ref is not None and assigned != project_ref:
                raise CoreError("invalid_request", "岗位不属于指定项目",
                                en="The position does not belong to the supplied project.",
                                reason_code="position_project_mismatch")
            if assigned and not any(r["subject_ref"] == position for r in self._project_grants(conn, now_ts=now_ts)):
                return assigned
            return None
        if project_ref is not None and not conn.execute(
                "SELECT 1 FROM projects WHERE project_ref=?", (project_ref,)).fetchone():
            raise CoreError("not_found", "指定项目不存在", en="The supplied project does not exist.",
                            reason_code="project_not_found")
        return project_ref

    # ================================================================ 申请（request.*，A2）
    _REQUEST_KINDS = ("holder", "grant", "revoke", "project", "project_archive", "deactivate", "retire", "unbind", "broadcast", "read_mail", "join", "workspace")

    def request_create(self, actor, *, kind, reason, target=None, position=None, params=None,
                       quotes=None, create=None, act_key, now_ts=None):
        """有权当场执行，否则待批；每项审批、版本和重试都保存在同一申请。"""
        self._check_actor(actor)
        if kind not in self._REQUEST_KINDS:
            raise CoreError("invalid_request", "kind 只能是 %s" % " / ".join(self._REQUEST_KINDS),
                            en="kind must be one of %s" % list(self._REQUEST_KINDS), field="kind")
        appoint_self = kind == "holder" and target is None
        target = (actor if appoint_self else
                  ((target if isinstance(target, str) else "") or (position if kind == "retire" else "") or "").strip())
        target = target.removeprefix("@") if kind in ("retire", "read_mail", "project", "grant") else target
        if not target:
            raise CoreError("invalid_request", "target 必填", en="target is required", field="target")
        reason = reason.strip() if isinstance(reason, str) else ""
        if not reason:
            raise CoreError("invalid_request", "reason 必填：批准的人要知道为什么",
                            en="reason is required", field="reason")
        for field, value in (("params", params), ("create", create)):
            if value is not None and not isinstance(value, dict):
                raise CoreError("invalid_request", f"{field} 必须是对象",
                                en=f"{field} must be an object", field=field)
        if create and kind != "holder":
            raise CoreError("invalid_request", "create 仅用于岗位申请",
                            en="create is only for an appointment request", field="create")
        if create:
            spec, project = create.get("position", {}), create.get("project")
            if not isinstance(spec, dict) or (project is not None and not isinstance(project, dict)):
                raise CoreError("invalid_request", "create.position 和 create.project 须为对象",
                                en="create.position and create.project must be objects", field="create")
            project_ref = spec.get("project_ref")
            if (not project and "project_ref" not in spec) or (
                    project_ref is not None and (not isinstance(project_ref, str) or not project_ref.strip())):
                raise CoreError("invalid_request", "请用 office_lookup 查项目编号并填 project_ref；组织岗位明确填 null",
                                en="Use office_lookup for the project reference, or set project_ref to null for an organization position",
                                field="create.position.project_ref")
        rparams = dict(params or {})
        if kind == "project":
            self._validate_payload(self._project_insert, rparams, skip_first=2, satisfied=("owner_ref",))
            if "owner_ref" in rparams or "now_ts" in rparams:
                raise CoreError("invalid_request", "负责人由 target 指定", en="Specify the owner as target")
        else:
            fields = {"grant": {"scope", "actions", "project_ref", "expires_at", "grant_ref"},
                      "holder": {"target_session_ref"}, "unbind": {"target_generation"}, "join": {"session_ref"}, "retire": {"cancel_work"}, "broadcast": {"body"}, "read_mail": {"letter_ids"}, "workspace": {"path", "project_ref", "expected_path"},
                      "project_archive": {"archived"}}
            unknown = sorted(rparams.keys() - fields.get(kind, set()))
            if unknown:
                raise CoreError("invalid_request", "申请参数含未知字段", en="Unknown request parameters",
                                unknown=unknown)
        if "cancel_work" in rparams and type(rparams["cancel_work"]) is not bool:
            raise CoreError("invalid_request", "cancel_work 必须是布尔值", en="cancel_work must be a boolean",
                            field="cancel_work")
        rparams["quotes"] = [q for q in (quotes or ()) if isinstance(q, dict)]
        if create:
            rparams["create"] = create
        payload = {"kind": kind, "position": position, "target": target,
                   "params": rparams, "reason": reason}
        with self._authority_lock():
            with self._txn() as conn:
                if appoint_self:
                    ctx = self._pending_ctx_ctx()
                    binding = ctx and conn.execute(
                        "SELECT host_session_ref FROM bindings WHERE binding_id=?", (ctx["binding_id"],)).fetchone()
                    session = binding and binding["host_session_ref"]
                    if not session or rparams.get("target_session_ref", session) != session:
                        raise CoreError("invalid_request", "申请本人上岗须从当前会话提交；指定接任人请填 target",
                                        en="Apply from your current session or use target to name a successor",
                                        reason_code="self_appointment_session_required")
                    rparams["target_session_ref"] = session
                replay, digest = self.storage.action_replay(
                    conn, actor, "request.create", act_key, payload)
                if replay is not None:
                    return replay
                applicant_person = self._request_operator(conn, actor)
                now = self._now(now_ts)
                pos = ""
                if kind in ("holder", "retire"):
                    pos = check_box_name(position.strip().removeprefix("@").strip()
                                         if isinstance(position, str) else position, "position")
                if kind == "retire" and not self._position_exists(conn, pos):
                    raise CoreError("not_found", "没有岗位 %r" % pos, en="There is no position %r" % pos, field="position")
                if kind == "revoke" and not conn.execute("SELECT 1 FROM grants WHERE grant_ref=? AND revoked_at IS NULL",
                                                         (target,)).fetchone():
                    raise CoreError("not_found", "没有未收回的授权 %r" % target,
                                    en="There is no live grant %r" % target, field="target")
                if kind == "deactivate" and (self._is_position_address(conn, target) or not self._is_registered_principal(target, conn)):
                    raise CoreError("not_found", "%r 不是已登记的个人" % target, en="%r is not a registered person" % target, field="target")
                self._request_hard_refusal(conn, actor, kind, target)
                if kind == "grant":
                    self._validate_project_grant(conn, {"subject_ref": target, **{
                        k: v for k, v in rparams.items() if k != "quotes"}})
                if kind == "holder":
                    if create:
                        self._position_create_fields(conn, spec)
                    tgt = self._holder_bind_target(conn, target, rparams, now_ts=now_ts)
                    rparams.update(target_session_ref=tgt["session_ref"], target_binding_id=tgt["binding_id"], target_generation=tgt["generation"],
                                   target_instance=tgt["instance"])
                if kind in ("unbind", "broadcast", "read_mail", "join", "workspace", "project_archive"):
                    self._request_prepare(conn, actor, kind, target, rparams)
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
                    if not create:
                        self._require_appointment_position(conn, pos)
                    elif project:
                        self._validate_payload(self._project_insert, project, skip_first=2)
                        owner = project["owner_ref"]
                        if isinstance(owner, str) and owner.strip().removeprefix("@") == pos:
                            if project_ref is not None or pos in self._governance_positions():
                                raise CoreError("invalid_request", "新项目的经理岗不能已属于其他项目或担任组织管理员",
                                                en="The new project manager cannot belong to another project or be an organization administrator",
                                                reason_code="position_project_mismatch")
                        else:
                            self._check_project_owner(conn, owner)
                        self._project_fields(**{k: v for k, v in project.items() if k not in ("description", "owner_ref", "now_ts")})
                ref = dup["request_ref"] if completing else self._next_ref(conn, "handover_requests", "HR", "request_ref")
                version = dup["version"] + 1 if completing else 1
                authority = self._approval_authority(conn)
                user, admin_enabled, _ = authority
                items, power = ([], {}) if personal_join else self._request_power(
                    conn, actor, kind, pos or target, rparams, now_ts, authority)
                execution = None
                if all(p in ("grant", "user") for p in power.values()):     # 管理员批管理员自己的申请不算：转用户
                    execution = self._request_execute(conn, actor, kind, pos, target, rparams, now, now_ts,
                                                      "request-execute:%s" % ref)
                elif kind == "project":
                    self._check_project_owner(conn, target)
                    self._project_fields(**{k: v for k, v in rparams.items() if k not in ("quotes", "description")})
                state = "done" if execution is not None else "pending"
                routes_to_project = any(item[1] is not None for item in items)
                decider = (None if execution is not None or routes_to_project
                           or (admin_enabled and not any(i[2] for i in items)) else user)
                outcome = self.canonical_json({"applicant_person": applicant_person, **({"execution": execution, "by_user": actor == user} if execution else {})})
                if completing:
                    conn.execute(
                        "UPDATE handover_requests SET state=?,updated_at=?,result_json=?,decider_ref=NULL,"
                        " decided_by=?,decided_at=?,version=? WHERE request_ref=?",
                        (state, now, outcome, actor, now, version, ref))
                else:
                    conn.execute(
                        "INSERT INTO handover_requests(request_ref, kind, position, to_ref, params_json,"
                        " reason, applicant, state, created_at, updated_at, result_json, decider_ref, decided_by, decided_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (ref, kind, pos or target, target, params_json, reason,
                         actor, state, now, now, outcome, decider,
                         actor if execution else None, now if execution else None))
                if execution is None:
                    routes = self._request_routes(conn, actor, kind, target, items, now_ts, authority=authority)
                    self._request_notify(conn, ref, actor, kind, target, reason, self._request_notice_groups(routes), now_ts)
                result = {"ok": True, "request_ref": ref, "state": state,
                          "kind": kind, "target": target, "version": version}
                if execution is not None:
                    result["executed"] = execution
                self.storage.record_action(conn, actor, "request.create", act_key, digest, result, now_ts)
                return result

    def request_decide(self, actor, *, request_ref, decision, reason="", basis=None, quotes=None,
                       expected_version=None, act_key, now_ts=None):
        """按现有权限、版本和事务决定申请；不能决定自己提交的申请。"""
        with self._authority_lock():
            self._check_actor(actor)
            if decision not in ("approve", "refuse", "escalate", "to_user"):
                raise CoreError("invalid_request",
                                "decision 只能是 approve / refuse / escalate / to_user",
                                en="decision must be approve / refuse / escalate / to_user", field="decision")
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
                    raise CoreError("unauthorized_attempt",
                                     "不能决定自己的申请", en="you cannot decide your own request",
                                     request_ref=request_ref, reason_code="own_request")
                rparams = json.loads(row["params_json"] or "{}")
                result = json.loads(row["result_json"] or "{}")
                now = self._now(now_ts)
                authority = self._approval_authority(conn)
                user = authority[0]
                self._request_hard_refusal(conn, actor, row["kind"], row["to_ref"], request_ref=request_ref)
                items, power = self._request_power(conn, actor, row["kind"], row["position"], rparams, now_ts, authority)
                if row["state"] != "pending":
                    if not any(power.values()):
                        self._request_pending(row, request_ref)
                    out = {"ok": True, "request_ref": request_ref, "state": row["state"], "version": row["version"],
                           "already_decided": True, "decided_by": row["decided_by"]}
                    self.storage.record_action(conn, actor, "request.decide", act_key, digest, out, now_ts)
                    return out
                if row["decider_ref"] and actor != row["decider_ref"]:
                    raise CoreError("unauthorized_attempt", f"申请 {request_ref} 已转给用户，只有用户能决定",
                                    en=f"request {request_ref} was handed to the user; only the user can decide it",
                                    reason_code="with_user")
                approved = self._valid_approvals(conn, result.get("approved") or {}, items, now_ts, authority)
                mine = [i for i in items if i[0] not in approved and power[i[0]]]
                if not mine:
                    raise CoreError("unauthorized_attempt",
                                    f"{actor!r} 批不了申请 {request_ref}：这是组织层面的事（第 3 档），找管理员；拿不准转用户",
                                    en=f"{actor!r} cannot decide {request_ref}: an organization-level matter (tier 3), ask the admin, who may pass it to the user",
                                    reason_code="not_approver", tier=3, ask="管理员 / 用户", request_ref=request_ref)
                escalated = result.get("escalated") or {}
                routes = self._request_routes(conn, row["applicant"], row["kind"], row["to_ref"], mine,
                                              now_ts, escalated, authority=authority, person=person) if not row["decider_ref"] else {}
                principals = self._principals(actor, conn)
                routed_mine = [item for item in mine if item[0] in routes and principals.intersection(routes[item[0]][1])]
                mine = routed_mine or [item for item in mine if self._REQUEST_TIERS[power[item[0]]] >= escalated.get(item[0], 0)]
                if not mine:
                    raise CoreError("conflict", "你的审批项已经转给上一级",
                                    en="Your items have been escalated to a higher approver",
                                    reason_code="with_higher_approver", request_ref=request_ref)
                by_user = actor == user
                version = row["version"]
                if expected_version is not None and (type(expected_version) is not int or expected_version != version):
                    raise CoreError("conflict", f"申请 {request_ref} 已更新（当前版本 {version}）",
                                    en=f"request {request_ref} has changed (current version {version})",
                                    reason_code="version_conflict", current_version=version)
                version += 1
                if decision == "escalate":
                    escalated = dict(escalated)
                    moved = [item for item in routed_mine if routes[item[0]][0] < 2]
                    for item in moved:
                        escalated[item[0]] = routes[item[0]][0] + 1
                    next_routes = self._request_routes(conn, row["applicant"], row["kind"], row["to_ref"],
                                                       moved, now_ts, escalated, authority=authority, person=person)
                    if row["decider_ref"] or not next_routes or any(not route[1] for route in next_routes.values()):
                        raise CoreError("conflict", "当前没有可转办的上一级审批人",
                                        en="No higher approver is available for the items assigned to you",
                                        reason_code="no_next_approver", request_ref=request_ref)
                    conn.execute("UPDATE handover_requests SET updated_at=?, version=?, result_json=? WHERE request_ref=?",
                                 (now, version, self.canonical_json({**result, "escalated": escalated}), request_ref))
                    note = row["reason"] + ("\n转办说明：" + reason if reason else "")
                    self._request_notify(conn, request_ref, row["applicant"], row["kind"], row["to_ref"],
                                         note, self._request_notice_groups(next_routes), now_ts, version=version)
                    out = {"ok": True, "request_ref": request_ref, "state": "pending", "version": version,
                           "escalated_to": sorted({who for _, names in next_routes.values() for who in names})}
                    self.storage.record_action(conn, actor, "request.decide", act_key, digest, out, now_ts)
                    return out
                if decision == "to_user" and not user:
                    raise CoreError("invalid_request", self._TEXT_NO_OPERATOR,
                                    en="no user is configured (panel.operator in config.json) for the hand-off",
                                    reason_code="user_not_configured", request_ref=request_ref)
                if decision == "to_user":
                    referral = {"by": actor, "reason": reason or "", "at": now}
                    conn.execute("UPDATE handover_requests SET decider_ref=?, updated_at=?, version=?, result_json=? WHERE request_ref=?",
                                 (user, now, version, self.canonical_json({**result, "referral": referral}), request_ref))
                    self._request_letter(conn, user, request_ref, "to_user", now_ts, applicant=row["applicant"],
                                         kind=row["kind"], target=row["to_ref"], reason=row["reason"],
                                         referral_reason=reason or "", version=version)
                    out = {"ok": True, "request_ref": request_ref, "state": "pending", "to_user": user, "version": version,
                           "reason": reason or ""}
                    self.storage.record_action(conn, actor, "request.decide", act_key, digest, out, now_ts)
                    return out
                basis_out = {"decision": decision, "reason": reason or "", "by_user": by_user}
                waiting = []
                if decision == "approve":
                    approval = {"by": actor, "at": now, "basis": basis_out}
                    approved = {**approved, **{i[0]: approval for i in mine}}
                    waiting = [i[0] for i in items if i[0] not in approved]
                    if waiting:                          # 还有别的审批人没批：记下这一项，申请留在原地
                        conn.execute("UPDATE handover_requests SET result_json=?, updated_at=?, version=? WHERE request_ref=?",
                                     (self.canonical_json({**result, "approved": approved}), now, version, request_ref))
                        out = {"ok": True, "request_ref": request_ref, "state": "pending", "version": version,
                               "approved": {k: v["by"] for k, v in approved.items()}, "waiting": waiting}
                        self.storage.record_action(conn, actor, "request.decide", act_key, digest, out, now_ts)
                        return out
                    execution = self._request_execute(conn, actor, row["kind"], row["position"], row["to_ref"], rparams,
                                                      now, now_ts, "request-decide:%s" % request_ref)
                    state, result_out = "done", {**result, "execution": execution, "approved": approved, **basis_out}
                else:
                    state, result_out = "refused", {**result, **basis_out}
                cur = conn.execute(
                    "UPDATE handover_requests SET state=?, decided_by=?, decided_at=?,"
                    " updated_at=?, result_json=?, version=? WHERE request_ref=? AND state='pending'",
                    (state, actor, now, now, self.canonical_json(result_out), version, request_ref))
                if cur.rowcount != 1:
                    raise CoreError("conflict", f"申请 {request_ref} 刚被别人处理",
                                    en="decided concurrently")
                self._request_letter(conn, row["applicant"], request_ref, "done" if state == "done" else "refused",
                                     now_ts, by=actor, reason=reason or "未写原因")
                out = {"ok": True, "request_ref": request_ref, "state": state, "version": version}
                if state == "done":
                    out.update(executed=execution)
                self.storage.record_action(conn, actor, "request.decide", act_key, digest, out, now_ts)
                return out

    def project_create(self, actor, *, name, owner_ref, workspace_refs, description="",
                       group_refs=(), skill_refs=(), visibility=None, act_key, now_ts=None):
        """建 Project 是组织层面的事（第 3 档），公开入口只提申请 `kind=project`：用户自己提的当场批，别人的由管理员批、拿不准转用户。
        真正建法只在申请批准的同一事务里（`_project_insert`）：projects 一行、project_refs 一批，负责人同时拿到 `project.manage`。"""
        return self._request_as_op(actor, "project.create", "project", owner_ref,
                                   {"name": name, "workspace_refs": list(workspace_refs or ()), "description": description,
                                    "group_refs": list(group_refs or ()), "skill_refs": list(skill_refs or ()),
                                    "visibility": visibility or "shared"}, act_key, now_ts)

    def _check_project_owner(self, conn, owner_ref):
        owner_ref = owner_ref.strip().removeprefix("@") if isinstance(owner_ref, str) else None
        if not self._is_position_address(conn, owner_ref):
            raise CoreError("not_found", f"项目经理岗位 {owner_ref!r} 尚未建立。新岗位和新项目请用一份任职申请，填写 create.position 和 create.project。",
                            en=f"Project manager position {owner_ref!r} does not exist. Submit a holder request with create.position and create.project to create both together.",
                            reason_code="project_owner_not_registered")
        self._check_manager_position(conn, owner_ref, None)
        return owner_ref

    def _project_fields(self, *, name, workspace_refs, group_refs=(), skill_refs=(), visibility=None):
        """Check the same project fields before filing a request and when it executes."""
        visibility = visibility or "shared"
        if visibility not in ("shared", "private"):
            raise CoreError("invalid_request", "visibility 只能是 shared 或 private",
                            en="visibility must be shared or private", field="visibility")
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise CoreError("invalid_request", "name 必须是非空字符串（≤200）",
                            en="name must be a non-empty string (≤200 chars)", field="name")
        if not isinstance(workspace_refs, (list, tuple)) or not workspace_refs:
            raise CoreError("invalid_request", "workspace_refs 至少一个真实工作空间引用",
                            en="workspace_refs needs at least one real workspace reference",
                            field="workspace_refs")
        # 受信登记来自启动供给；workspace 还可取 SQLite 映射的键。库内 project_refs 不参与。
        ref_rows, seen = [], set()
        workspace_keys = None
        for kind, refs in (("workspace", workspace_refs), ("group", group_refs),
                          ("skill", skill_refs)):
            for ref in refs:
                if kind == "workspace" and isinstance(ref, str) and ref.startswith("/"):
                    raise CoreError("invalid_request", "请先在 Office 工作区映射中登记该目录，再填写映射名称",
                                    en="Register this directory in the Office workspace mapping and use the mapped name",
                                    kind=kind, ref=ref, reason_code="unverifiable_ref")
                self.check_ref(ref, "%s_ref" % kind)
                registered = ref in self.registered_refs.get(kind, ())
                if not registered and kind == "workspace":
                    if workspace_keys is None:
                        workspace_keys = storage.read_workspace_map(self.home).keys()
                    registered = ref in workspace_keys
                if not registered:
                    raise CoreError("invalid_request",
                                    "%s 引用未受信登记：%r" % (kind, ref),
                                    en="%s reference is not trusted-registered: %r"
                                       % (kind, ref),
                                    kind=kind, ref=ref, reason_code="unverifiable_ref")
                key = (kind, ref)
                if key in seen:
                    raise CoreError("conflict",
                                    "同一请求内 %s 引用重复：%r" % (kind, ref),
                                    en="Duplicate %s reference in one request: %r"
                                       % (kind, ref), ref=ref)
                seen.add(key)
                ref_rows.append((kind, ref))
        return visibility, ref_rows

    def _project_insert(self, conn, actor, *, name, owner_ref, workspace_refs, description="",
                        group_refs=(), skill_refs=(), visibility=None, now_ts=None):
        owner_ref = self._check_project_owner(conn, owner_ref)
        visibility, ref_rows = self._project_fields(name=name, workspace_refs=workspace_refs,
                                                   group_refs=group_refs, skill_refs=skill_refs, visibility=visibility)
        row = conn.execute("SELECT COUNT(*) AS n FROM projects").fetchone()
        project_ref = "prj-%d" % (int(row["n"]) + 1)
        now = self._now(now_ts)
        conn.execute(
            "INSERT INTO projects(project_ref, name, owner_ref, description, office_ref,"
            " version, created_at, created_by, visibility) VALUES(?,?,?,?,?,?,?,?,?)",
            (project_ref, name, owner_ref, description, "office/local", 1, now, actor,
             visibility))
        for kind, ref in ref_rows:
            conn.execute("INSERT INTO project_refs(project_ref, kind, ref) VALUES(?,?,?)",
                         (project_ref, kind, ref))
        conn.execute("UPDATE position_holders SET project_ref=? WHERE position=?", (project_ref, owner_ref))
        self._grant_insert(conn, actor, {"subject_ref": owner_ref, "scope": [project_ref], "actions": [PROJECT_MANAGE],
                                         "project_ref": project_ref, "expires_at": None}, now_ts)
        result = {"ok": True, "project_ref": project_ref, "project_version": 1,
                  "owner_ref": owner_ref, "workspace_refs": list(workspace_refs),
                  "visibility": visibility, "created_at": now}
        return result

    def work_create(self, actor, *, project_ref, objective, assignee=None, review=None,
                    acceptance=None, references=(), relations=(), scope=None, planned=False, act_key,
                    now_ts=None, recurrence=None, _temporary=False):
        """建 Work（建与派工同一事务）。判权、幂等、事件都在 `work_business.create` 里。"""
        self._check_actor(actor)
        if recurrence is not None:
            recurrence = work_periodic.settings(recurrence)
            if planned or _temporary:
                raise CoreError("invalid_request", "周期 Work 直接交由定时调度", en="Recurring Work starts on its schedule")
            if recurrence["temporary"] and assignee is None:
                assignee = actor
        with self._txn() as conn:
            manager = (partial(work_periodic.manage, self, conn, actor, now=now_ts) if recurrence is not None
                       else partial(self._can_manage_project, conn, actor, now_ts=now_ts))
            result, created = work_business.create(
                self.storage, conn, actor, project_ref=project_ref, objective=objective,
                assignee=assignee, review=review, acceptance=acceptance, references=references,
                relations=relations, scope=scope, planned=planned, act_key=act_key, now_ts=now_ts,
                can_manage=manager, is_registered=self._is_registered_principal, temporary=_temporary,
                recurrence=recurrence)
            if recurrence is not None:
                if created:
                    work_periodic.configure(self, conn, actor, work_flow._work_row(conn, result["work_ref"]),
                                            recurrence, time.time() if now_ts is None else now_ts)
                return result
            if created:
                sent = self._notify_initial_assignment(conn, result, objective, now_ts)
                if result["state"] == work_flow.WORK_ACTIVE:
                    work_once.notify_waiting_failures(self, conn, result["work_ref"], now_ts)
                self._record_work_notification(conn, actor, "work.create", act_key, result, sent, "work.assigned")
            return result

    def work_update(self, actor, *, work_ref, action, expected_version=None, assignee=None,
                    scope=None, review=None, objective=None, acceptance=None, add=None,
                    remove=None, reason=None, on=None, note=None, recurrence=None, act_key, now_ts=None):
        """改派/审核安排/修改约定/补参考关系/等待/继续/取消。一处判权、一处版本。"""
        self._check_actor(actor)
        with self._txn() as conn:
            result = self._work_update_in_txn(
                conn, actor, work_ref=work_ref, action=action, expected_version=expected_version,
                assignee=assignee, scope=scope, review=review, objective=objective, acceptance=acceptance,
                add=add, remove=remove, reason=reason, on=on, note=note, recurrence=recurrence, act_key=act_key, now_ts=now_ts)
            return self._work_action_receipt(conn, actor, result, now_ts)

    def _work_update_in_txn(self, conn, actor, *, work_ref, action, reason=None, now_ts=None,
                            retiring_position=None, **fields):
        manage = partial(self._can_manage_project, conn, actor, now_ts=now_ts)
        periodic = work_periodic.read(conn, work_ref)
        if periodic and action == "schedule":
            manage = partial(work_periodic.manage, self, conn, actor, now=now_ts)
            if isinstance(fields.get("recurrence"), dict) and fields["recurrence"].get("temporary") is True:
                fields["assignee"] = actor
        if retiring_position:  # The retirement entry point already authorized this cancellation.
            manage = lambda _project: True
        result, before = work_business.update(self.storage, conn, actor, work_ref=work_ref, action=action,
                                    reason=reason, now_ts=now_ts, can_manage=manage,
                                    is_registered=self._is_registered_principal, **fields)
        if action == "wait" and (result["was_waiting"] or before is None):
            # A retry can outlive the original route. Return the current notices for this waiting segment.
            from delivery import coord
            key = ((result["waiting"] or {}).get("key") if result["was_waiting"]
                   else coord.wait_key(work_ref, result["version"]))
            result.pop("notification", None)
            work = before if before is not None else work_flow._work_row(conn, work_ref)
            if (key and work["state"] == work_flow.WORK_ACTIVE
                    and (work_business._waiting(work) or {}).get("key") == key
                    and work_flow._is_holder(conn, actor, work)):
                notices = coord.current_blocked_notices(self, conn, work, key, now_ts)
                if len(notices) == 1:
                    result["notification"] = notices[0]
                elif notices:
                    result["notifications"] = notices
            return result
        if before is None:
            return result
        if periodic:
            at = time.time() if now_ts is None else now_ts
            if action == "schedule":
                work = work_flow._work_row(conn, work_ref)
                state = work_periodic.configure(self, conn, actor, work, fields["recurrence"], at)
                if (state["settings"]["recipient"] != periodic["settings"]["recipient"] and
                        work_periodic._recipient(self, conn, work, state, at) !=
                        work_periodic._recipient(self, conn, work, periodic, at)):
                    work_periodic.retarget_pending(self, conn, at, work_ref=work_ref)
                return result
            if action == "cancel":
                work_periodic.end(self, conn, work_ref, periodic, at)
            if action == "assign":
                work_periodic.require_executor(self, conn, work_flow._work_row(conn, work_ref), periodic, at)
                if before["assignee_ref"] != result["assignee"]:
                    work_periodic.clear_active(self, conn, work_ref, periodic)
                    work_periodic.save(conn, work_ref, periodic)
                    return result
        if result["state"] == work_runnable.WORK_PLANNED:
            if action == "references":
                work_once.notify_waiting_failures(self, conn, work_ref, now_ts)
            return result
        sent = notice_kind = None
        if action == "start":
            sent = self._notify_initial_assignment(conn, result, None, now_ts)
            notice_kind = "work.assigned"
        elif action == "assign":
            if before["state"] == "Active" and before["assignee_ref"] != result["assignee"]:
                self._notify_work(conn, result, "unassigned", reason, now_ts, recipient=before["assignee_ref"])
                work_once.retarget_deliveries(self, conn, work_ref, before["assignee_ref"], now_ts)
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
        elif action == "references":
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
        elif action == "wait":
            from delivery import coord
            sent = coord.notify_blocked(self, conn, work_ref, was_waiting=False, now_ts=now_ts)["sent"]
            notice_kind = "work.blocked"
        self._record_work_notification(conn, actor, "work.update", fields["act_key"], result, sent, notice_kind)
        if action in ("assign", "references", "start", "cancel"):
            work_once.notify_waiting_failures(self, conn, work_ref, now_ts)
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
            manages = self._managed_project_refs(conn, actor, now_ts=now_ts)
            return work_release.record(self.storage, conn, actor, version=version,
                              source_commit=source_commit, work_refs=work_refs,
                              act_key=act_key, now_ts=now_ts,
                              may_release=lambda _conn, _actor: bool(projects) and projects <= manages)

    def request_withdraw(self, actor, *, request_ref, act_key, now_ts=None):
        """申请人收回自己的待批申请（规格 §3.2 `request.withdraw`）。只有 pending 可收。

        非申请人 ⇒ `unauthorized_attempt`；已决定 ⇒ `conflict`（决定过的记录是历史，不改写）。
        """
        self._check_actor(actor)
        params = {"request_ref": request_ref}
        with self._txn() as conn:
            replay, digest = self.storage.action_replay(
                conn, actor, "request.withdraw", act_key, params)
            if replay is not None:
                return replay
            row = self._request_row(conn, request_ref)
            if row["applicant"] != actor:
                raise CoreError("unauthorized_attempt",
                                "只有申请人可以收回自己的申请",
                                en="only the applicant may withdraw their own request",
                                request_ref=request_ref, reason_code="not_applicant")
            self._request_pending(row, request_ref)
            now = self._now(now_ts)
            conn.execute(
                "UPDATE handover_requests SET state='withdrawn', decided_by=?, decided_at=?,"
                " updated_at=? WHERE request_ref=? AND state='pending'",
                (actor, now, now, request_ref))
            out = {"ok": True, "request_ref": request_ref, "state": "withdrawn"}
            self.storage.record_action(conn, actor, "request.withdraw", act_key, digest, out, now_ts)
            return out

    def request_revoke(self, actor, *, request_ref, act_key, now_ts=None):
        """撤销已批的读信权限，保留原审批人、审批时间和获批范围。"""
        self._check_actor(actor)
        with self._txn() as conn:
            replay, digest = self.storage.action_replay(
                conn, actor, "request.revoke", act_key, {"request_ref": request_ref})
            if replay is not None:
                return replay
            row = self._request_row(conn, request_ref)
            if actor not in (row["decided_by"], self._request_user()):
                raise CoreError("unauthorized_attempt", "只有原审批人或老板可以撤销读信批准",
                                en="Only the original approver or the user may revoke mail approval",
                                reason_code="not_approver", request_ref=request_ref)
            if row["kind"] != "read_mail" or row["state"] != "done":
                raise CoreError("conflict", "这条申请没有可撤销的读信批准",
                                en="This request has no mail approval to revoke", request_ref=request_ref)
            conn.execute("UPDATE handover_requests SET state='revoked', version=version+1, updated_at=?"
                         " WHERE request_ref=?", (self._now(now_ts), request_ref))
            out = {"ok": True, "request_ref": request_ref, "state": "revoked", "version": row["version"] + 1}
            self.storage.record_action(conn, actor, "request.revoke", act_key, digest, out, now_ts)
            return out

    # ---------------------------------------------------------------- 协调响应（D3 第二段）

    _COORD_REFUSALS = {
        # 行为本体（delivery/coord.respond）返回的拒绝词 → 受控拒绝码：不新增码。
        "no_letter": ("not_found", "不是一封已登记的信"),
        "not_a_blocking_letter": ("invalid_request", "这封信不是 work.blocked 统筹信"),
        "stale_block": ("stale", "它说的是旧等待段：新段有自己的通知、自己的决定"),
        "not_project_manager": ("unauthorized_attempt", "只有持有本项目 project.manage 的人可以响应统筹信"),
        "bad_choice": ("invalid_request", "choice 只能是 handle / delegate / wait"),
        "deadline_past": ("invalid_request", "选 wait 必须带**未来**的截止时间"),
    }

    def coord_respond(self, actor, *, item, choice, reason=None, deadline=None, act_key,
                      now_ts=None):
        """经理回应对统筹信的决定（D3 第二段）：item 是那封 `work.blocked` 信的 letter_id。

        行为本体在 `delivery/coord.respond`（fe_work 写区）；这里只做 op 接线与拒绝翻译：
        `item` 凭信上的 `meta.fact_key` 认段（不解析主题、不猜目标），`wait` 必须带未来
        deadline（秒），记 `due(kind=wait_deadline)`；`handle`/`delegate` 清掉挂着的
        wait_deadline。拒绝词到受控码的对照在 `_COORD_REFUSALS`，一处可查。
        """
        self._check_actor(actor)
        from delivery import coord
        params = {"item": item, "choice": choice, "reason": reason or "",
                  "deadline": deadline}
        with self._txn() as conn:
            replay, digest = self.storage.action_replay(
                conn, actor, "coord.respond", act_key, params)
            if replay is not None:
                return replay
            out = coord.respond(self, conn, actor, letter_id=item, choice=choice,
                                reason=reason, deadline=deadline, now_ts=now_ts)
            if isinstance(out, dict) and out.get("refused"):
                refusal = out["refused"]
                code, msg = self._COORD_REFUSALS.get(refusal, ("invalid_request", "响应被拒绝：%r" % refusal))
                detail = {"needs": PROJECT_MANAGE} if refusal == "not_project_manager" else {}
                raise CoreError(code, msg, reason_code=refusal, item=item, **detail)
            self.storage.record_action(conn, actor, "coord.respond", act_key, digest, out, now_ts)
            return out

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
        from delivery.round import delivery_messages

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
        locale = self._locale_of(self._config(), who)
        copy = delivery_messages(locale)["work_" + event]
        args = (work_ref, detail or row["objective"])
        if event == "returned":
            args = (work_ref, result["version"], detail)
        body = copy["body"] % args
        fact = "work-review:%s:%d" % (result["sub_ref"], result["version"]) if event == "review_requested" else "work-%s:%s:%d" % (event, work_ref, result["version"])
        if handover is not None:
            fact += ":handover:%s" % handover
        return self.system_letter(
            letter_id="work-" + hashlib.sha256((fact + ":" + who).encode("utf-8")).hexdigest()[:16],
            boxes=[who], subject=copy["subject"] % work_ref, body=body,
            need=copy["need"], kind="work." + event, fact_key=fact, work_ref=work_ref, sub_ref=result.get("sub_ref") if event == "review_requested" else None, conn=conn, now_ts=now_ts)

    def work_list(self, actor, *, project_ref=None, role=None, state=None, limit=None,
                  cursor=None, top_level=False, reviewable=False, summary=False, main_only=False, periodic=None, query=None, now_ts=None):
        """我相关的 Work（UI 的公共业务入口）：过滤、分页、逐项判权都在 `work_business.list_work`。

        `role=all` 仍是"这个项目里我能打开的每一件"（私密项目逐件判权），与 `work.get` 同一句话 ——
        列表与单件读共用 `_may_read`，不各写一份。
        """
        self._check_actor(actor)
        with self._txn(read_only=True) as conn:
            result = work_business.list_work(conn, actor, project_ref=project_ref, role=role, state=state,
                                 limit=20 if limit is None else limit, cursor=cursor, top_level=top_level, query=query,
                                 reviewable=reviewable, summary=summary is True, main_only=main_only, periodic=periodic,
                                 person=self._request_person(conn, actor) if reviewable is True else actor,
                                 now_ts=now_ts, can_manage=partial(self._can_manage_project, conn, actor, now_ts=now_ts))
            self._mark_temporary_work(conn, result["items"])
            if periodic:
                result["can_schedule"] = bool(project_ref and work_periodic.manage(self, conn, actor, project_ref, now_ts))
                work_periodic.list_view(conn, result["items"])
            if project_ref and role == "managed" and cursor is None and not summary and not reviewable:
                hint = self._work_planning_knowledge(conn, actor, project_ref, now_ts)
                if hint:
                    result["position_knowledge"] = hint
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

    def _work_planning_knowledge(self, conn, actor, project_ref, now_ts):
        principals = self._principals(actor, conn)
        managers = {g["subject_ref"] for g in self._project_grants(conn, project_ref, now_ts)
                    if g["subject_ref"] in principals}
        if len(managers) == 1:
            return position_knowledge.context(conn, next(iter(managers)), "plan", project_ref)

    def work_get(self, actor, *, work_ref, now_ts=None, history=False, summary=False, todo=False, loc=None, compact=True, material=None, source=None, cursor=None):
        """单件 Work 的读面。`history`、`summary`、`todo` 都是可选段。

        判权不在这里：`work_business.get` 内部的 `_require_read` 与 `work.list` 是同一句话，
        所以"能列出来就能打开"。`history` 随历史线性增长，`summary` 给图和抽屉所需的审核数和用量。
        `todo` 只对本人有意义，`loc` 只决定履历里那几句措辞的语言。
        """
        self._check_actor(actor)
        with self._txn(read_only=True) as conn:
            periodic = work_periodic.read(conn, work_ref)
            manage = partial(self._can_manage_project, conn, actor, now_ts=now_ts)
            result = work_business.get(conn, actor, work_ref=work_ref, now_ts=now_ts, person=self._request_person(conn, actor),
                           history=bool(history), summary=summary is True, todo=bool(todo), can_manage=manage,
                           loc=(loc or self._locale_of(self._config(), actor)) if history else None,
                           material=material, source=source, cursor=cursor)
            if material is not None or source is not None or cursor is not None:
                return result
            if periodic:
                result["recurrence"] = work_periodic.view(conn, work_ref, periodic)
                if result["state"] == "Active" and work_periodic.manage(self, conn, actor, result["project_ref"], now_ts):
                    result["available_actions"].append("update:schedule")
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
            if (result["state"] == work_runnable.WORK_PLANNED
                    and {"manager", "assignee"} <= set(result["your_roles"])
                    and len(result["scope"]) == 1
                    and (not run or run["status"] != "running")
                    and (work_once.read(conn, work_once.PROFILE) or {}).get("host")
                    and not work_flow._open_dependencies(conn, [work_ref]).get(work_ref)
                    and not work_flow.assist_parent_cancelled(conn, work_ref)):
                result["available_actions"].append("update:run_once")
            if not (summary or history or result["waiting"]):
                if result["state"] == work_runnable.WORK_PLANNED and "manager" in result["your_roles"]:
                    hint = self._work_planning_knowledge(conn, actor, result["project_ref"], now_ts)
                    if hint:
                        result["position_knowledge"] = hint
                else:
                    self._work_knowledge(conn, result)
            if compact and not detailed:
                work_business.compact_materials(result)
            return result

    def _work_knowledge(self, conn, result):
        actions = result["available_actions"]
        if "review" in actions:
            position, use_for = result["reviewer"], "review"
        elif result["state"] == "Active" and "publish" in actions:
            position, use_for = result["assignee"], "execute"
        else:
            return
        # available_actions checks who may act. Personal assignments only imply an unambiguous position.
        position = work_flow.knowledge_position(conn, position)
        if not position:
            return
        materials = [ref["resource"] for ref in result["references"]]
        materials.extend(file["ref"] for file in (result["current_submission"] or {}).get("files", ()))
        def paths():
            upstream = (work_business.input_file_refs(conn, result["relations"]["relations"])
                        if use_for == "execute" else ())
            return [*materials, *upstream]
        hint = position_knowledge.context(conn, position, use_for, result["project_ref"], paths)
        if hint and (use_for == "execute" or not work_runnable._open_dependencies(conn, [result["work_ref"]])):
            result["position_knowledge"] = hint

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

    def _record_work_notification(self, conn, actor, op, act_key, result, sent, kind):
        # Keep the receipt with the operation so a lost reply can be fetched without sending again.
        if sent:
            result["notification"] = {"letter_id": sent["letter_id"], "recipients": sent["boxes"], "kind": kind}
            conn.execute("UPDATE actions SET result_json=? WHERE actor=? AND op=? AND act_key=?",
                         (self.canonical_json(result), actor, op, act_key))

    def _work_action_receipt(self, conn, actor, result, now_ts):
        """Keep complete routing facts inside the transaction and recheck access even on replay."""
        if "unblocked" not in result:
            return result
        readable = work_business._other_readable(
            conn, actor, partial(self._can_manage_project, conn, actor, now_ts=now_ts))
        visible = [item["work_ref"] for item in result["unblocked"] if readable(item["work_ref"])]
        receipt = {**result, "unblocked_count": len(visible),
                   "unblocked": [{"work_ref": ref} for ref in visible[:10]]}
        if len(receipt.get("change_set", ())) > 10:
            files = receipt.pop("change_set")
            verified = receipt.pop("content_verified")
            unverified = receipt["content_unverified"]
            receipt.update(file_count=len(files), verified_count=len(verified),
                           unverified_count=len(unverified), content_unverified=unverified[:10])
        return receipt

    def _notify_unblocked(self, conn, unblocked, *, upstream_ref, sub_ref=None, now_ts=None):
        """解锁时：**同一事务**里给刚解锁的下游写**唯一一封**系统信（§1.4）。两种来路一封信 ——
        上游交付完成（`publish`/`review` 的 `unblocked`）、最后一项阻塞被撤（`work.update` 撤
        `waits_for` 时那项带 `because="dependency_withdrawn"`）——只差一句人话。

        解锁走既有 `batch` 到期项；岗位承办时收件人是岗位单元，空缺也留得住。
        """
        items = [item for item in (unblocked or ())
                 if isinstance(item, dict) and item.get("work_ref")]
        if not items:
            return
        from delivery.round import delivery_messages

        config = self._config()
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
            else:                                            # 上游完成：旧键形不变（旧账还对得上）
                if upstream_epoch is None:
                    upstream = conn.execute("SELECT epoch FROM work WHERE work_ref=?", (up_ref,)).fetchone()
                    upstream_epoch = int(upstream["epoch"] or 0) if upstream else 0
                fact = "work-unblocked:%s:%s:%d" % (work_ref, up_ref, upstream_epoch)
            copy = delivery_messages(self._locale_of(config, unit))["work_unblocked"]
            self.system_letter(
                letter_id="unlock-" + hashlib.sha256(fact.encode("utf-8")).hexdigest()[:16],
                boxes=[unit], subject=copy["subject"] % work_ref,
                body=copy["body"] % work_ref, need=copy["need"],
                kind="work.unblocked", fact_key=fact, work_ref=work_ref,
                sub_ref=None if why else sub_ref, conn=conn, now_ts=now)

    def work_publish(self, actor, *, work_ref, change_set=None, act_key, note="", replaces=None,
                     expected_version=None, final=False, now_ts=None, prepare=None, files=None,
                     cycle=None, issue=False, _once=False, _once_source=None):
        """Replay a recorded request or authorize and snapshot a new publication."""
        self._check_actor(actor)
        if type(final) is not bool:
            raise CoreError("invalid_request", "final 必须是布尔值", en="final must be a boolean", field="final")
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
            if _once and cycle is not None and work_periodic.compatible_version(conn, row, expected_version):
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
            if delivery:
                parent, sent = delivery
                readable = work_business._other_readable(
                    conn, actor, partial(self._can_manage_project, conn, actor, now_ts=now_ts))
                if readable(parent):
                    return sent, "work.once"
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
        """`subs.change_set_json` 里要求库里**必须还在**的对象地址（库外对象唯一的引用来源）。

        ★ 只认内容就是地址的项：`op=delete` 的 `exact_version` 是墓碑（被删的那一版，也可能是
        `"tombstone"` 标记），不是"必须还在" ⇒ 跳过。
        """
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
        """删掉**没有任何 `subs` 引用**的对象（字节先落、引用后写，中途被拒就留下孤儿）。

        ★ 核对与删除同在一个写事务里（与 publish 互斥）；缺对象只报告。
        """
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
                    ctx["assistant_profile"] = work_once.read(conn, work_once.PROFILE) or {"host": "", "model": ""}
                    from lib.host_discovery import installed
                    ctx["assistant_hosts"] = [host for host, binary in installed().items() if binary]
                return ctx
            positions = self.position_summaries(conn, self._positions_of(conn, actor))
            managers = self._managers_of(conn, actor, positions)
            locale = self._locale_of(cfg, actor)
            company = self._company_name(cfg)
            caps = self.capabilities(actor, now_ts=now_ts, conn=conn)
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

    def _managers_of(self, conn, actor, positions):
        """直属上级：岗位登记里的 `reports_to`。"""
        out = []
        for p in positions:
            up = self._position_spec(conn, p["role"]).get("reports_to")
            if isinstance(up, str) and up.strip():
                up = up.strip()
                if up not in [x["role"] for x in out]:
                    out.append({"role": up})
        return out

    def _incident_supervisors(self, conn, actor, managers):
        """Send an incident to the first tier that can take over."""
        interrupted = self._request_person(conn, actor) or actor
        admins = (name for name in self._governance_positions() if self._is_position_address(conn, name))
        for tier in (managers, admins):
            holders = {interrupted}
            recipients = []
            for name in sorted(tier):
                holder = self._request_person(conn, name)
                if holder and holder not in holders and self._responder_available(conn, name):
                    recipients.append(name)
                    holders.add(holder)
            if recipients:
                return recipients
        operator = self._request_user()
        return [operator] if operator else []

    def _monitor_work_managers(self, conn, items, now_ts, *, interrupted_actor=None):
        managers = {}
        for project in sorted({item['project_ref'] for item in items}):
            recipients = [grant['subject_ref'] for grant in self._project_grants(conn, project, now_ts)]
            if interrupted_actor is not None:
                recipients = self._incident_supervisors(conn, interrupted_actor, recipients)
            for recipient in recipients:
                managers.setdefault(recipient, []).append(project)
        return managers

    def _monitor_recipients(self, conn, actor, now_ts=None):
        """Work incidents use the same chain, with the reporting line for non-Work activity."""
        items = work_runnable.runnable_work(conn, actor, person=self._request_person(conn, actor))['items']
        if not items:
            return [p['role'] for p in self._managers_of(conn, actor, self._positions_of(conn, actor))], None
        affected = sorted({item['project_ref'] for item in items})
        if len(affected) > 1:
            # A session-level fault does not identify which Work triggered it.
            projects = dict.fromkeys(self._incident_supervisors(conn, actor, ())[:1], affected)
        else:
            projects = self._monitor_work_managers(conn, items, now_ts, interrupted_actor=actor)
        return list(projects), {'actor': actor, 'projects': projects} if projects else None

    # ================================================================ 信件与 due
    #: 受信来源只有这三种。声称（线路正文）与受信（入口固定）走两个键，永不互相冒充。
    _LETTER_SOURCES = ("official", "management_provisioned", "migration")
    # 这些别名是 `lib/*.py` 混入本类后 `self.X` / `cls.X` 的落点（如 `mail.SYSTEM_MAIL_SENDER`），
    # 不是给外部的第二份定义 —— 删掉它们等于把这些模块的常量打空（实测 AttributeError）。
    NOTICE_SENDER = NOTICE_SENDER
    SYSTEM_MAIL_SENDER = SYSTEM_MAIL_SENDER
    WORK_ACTIVE = WORK_ACTIVE
    WORK_DONE = WORK_DONE
    WORK_CANCELLED = WORK_CANCELLED
    SUB_EFFECTIVE = SUB_EFFECTIVE

    def letter_send(self, actor, *, letter_id, subject, body, recipients, act_key, need=None,
                    intent=None, reply_to=None, keep_open=False, now_ts=None):
        """**对外入口**：一封普通信，走**已翻译好**的收件列表。

        端点将 `to` + `cc` 统一翻成收件列表，并从 `act_key` 生成编号。
        Core 先查原动作的回执，再为新的写入核对每个地址的登记。

        信件与这一批收件箱的合批到期项在**同一事务**里提交；外部动作在提交之后。
        """
        need = self._letter_send_need(intent, need)
        with self._txn() as conn:
            act_params = self._letter_act_params(
                letter_id=letter_id, subject=subject, body=body, recipients=recipients,
                need=need, body_sha256=None)
            act_params.update({"reply_to": reply_to, "keep_open": bool(keep_open)})
            replay, digest = self.storage.action_replay(conn, actor, "letter.send", act_key,
                                                        act_params)
            if replay is not None:
                return replay
            result = self._letter_write_body(conn, actor, letter_id=letter_id, subject=subject,
                                            body=body, recipients=recipients,
                                            body_sha256=None, need=need, now_ts=now_ts,
                                            registered_recipients=True)
            if reply_to:
                result.update(self._record_letter_reply(conn, actor, letter_id, reply_to,
                                                        recipients, keep_open, result["acted_at"]))
            armed = self._arm_batch(conn, recipients, touched=result.get("added_boxes"),
                                    need=need, now_ts=result.get("acted_at_ts"))
            result = dict(result, due=[r["due_key"] for r in armed])
            self.storage.record_action(conn, actor, "letter.send", act_key, digest, result, now_ts)
            return result

    def letter_write(self, actor, *, letter_id, subject, body, recipients, body_sha256=None,
                     need=None, act_key, now_ts=None):
        """**内部业务复用**：同一段信件规则，自己开事务。

        `letter_send` 与它只差一层：谁拥有事务边界。信件事实与合批到期项的写法只有
        `_letter_write_body` + `_arm_batch` 这一份。
        """
        with self._txn() as conn:
            params = self._letter_act_params(
                letter_id=letter_id, subject=subject, body=body, recipients=recipients,
                need=need, body_sha256=body_sha256)
            replay, digest = self.storage.action_replay(conn, actor, "letter.write", act_key, params)
            if replay is not None:
                return replay
            result = self._letter_write_body(conn, actor, letter_id=letter_id, subject=subject,
                                            body=body, recipients=recipients,
                                            body_sha256=body_sha256, need=need, now_ts=now_ts)
            armed = self._arm_batch(conn, recipients, touched=result.get("added_boxes"),
                                    need=need, now_ts=result.get("acted_at_ts"))
            result = dict(result, due=[r["due_key"] for r in armed])
            self.storage.record_action(conn, actor, "letter.write", act_key, digest, result, now_ts)
            return result

    @staticmethod
    def _letter_act_params(*, letter_id, subject, body, recipients, need=None, body_sha256=None):
        """这一笔动作的**全部语义参数**，逐字段确定，用来判“同键同参”。

        只收信箱名是不够的：把同一个人从 `to` 改成 `cc` 是**另一件事**（他不再是这封的主送），
        把 `bob` 换成 `bob` 的岗位地址也是另一件事（决定谁来接）。所以每一项的
        `box` / `logical_address` / `category` 都是参数的一部分，而不是“同一个收件人集合”。
        排序只是为了稳定：集合相同、语义相同才是同参。
        """
        calc = (hashlib.sha256(body.encode("utf-8")).hexdigest()
                if isinstance(body, str) else "")
        items = []
        for r in recipients if isinstance(recipients, list) else []:
            if not isinstance(r, dict):
                continue
            items.append([r.get("box") if isinstance(r.get("box"), str) else None,
                          r.get("logical_address") if isinstance(r.get("logical_address"), str) else None,
                          r.get("category") or "to"])
        return {
            "letter_id": letter_id,
            "subject": subject,
            "need": need or "",
            "body_sha256": calc,
            "body_sha256_given": body_sha256 if isinstance(body_sha256, str) else None,
            "recipients": sorted(items, key=lambda x: tuple("" if v is None else str(v) for v in x)),
        }

    def _letter_write_body(self, conn, actor, *, letter_id, subject, body, recipients,
                           body_sha256=None, need=None, now_ts=None, registered_recipients=False):
        """**单一业务写体**：只认调用方给的 `conn`，不碰 `self.storage`，不自己开事务。

        这样它为谁开事务由调用方决定（对外 `letter.send`、内部 `letter_write`），而"一封信长
        什么样"只有这一份。业务体里每个事实仍只写一次。
        """
        self._check_actor(actor)
        if not isinstance(letter_id, str) or not letter_id.strip():
            raise CoreError("invalid_request", "letter_id 必须是非空字符串",
                            en="letter_id must be a non-empty string")
        if not isinstance(subject, str):
            raise CoreError("invalid_request", "subject 必须是字符串",
                            en="subject must be a string")
        if not isinstance(body, str) or not body:
            raise CoreError("invalid_request", "body 必须是非空字符串",
                            en="body must be a non-empty string")
        if not isinstance(recipients, list) or not recipients:
            raise CoreError("invalid_request", "recipients 必须是非空数组",
                            en="recipients must be a non-empty array")
        if need is not None and (not isinstance(need, str) or "\n" in need):
            raise CoreError("invalid_request", "need 必须是单行字符串",
                            en="need must be a single-line string")
        boxes, rows = [], []
        for r in recipients:
            if not isinstance(r, dict):
                raise CoreError("invalid_request", "recipients 每项必须是对象 {box}",
                                en="Each recipients item must be an object {box}")
            extra = set(r) - {"box", "logical_address", "category"}
            if extra:
                raise CoreError("invalid_request", f"recipients 不接受字段 {sorted(extra)}",
                                en=f"recipients does not accept fields {sorted(extra)}")
            if r.get("category") not in (None, "to", "cc"):
                raise CoreError("invalid_request", "recipients[].category 只能是 to / cc",
                                en="recipients[].category must be to / cc")
            b = r.get("box")
            if not isinstance(b, str) or not b.strip():
                raise CoreError("invalid_request", "recipients[].box 必须是非空字符串",
                                en="recipients[].box must be a non-empty string")
            if b in boxes:
                raise CoreError("invalid_request", f"recipients 里 box {b!r} 重复",
                                en=f"box {b!r} appears twice in recipients")
            boxes.append(b)
            rows.append({"box": b, "logical_address": r.get("logical_address"),
                         "category": r.get("category") or "to"})
        calc = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if body_sha256 is not None and (not isinstance(body_sha256, str)
                                        or body_sha256.lower() != calc):
            raise CoreError("conflict", "body_sha256 与正文不符",
                            en="body_sha256 does not match the body",
                            given=body_sha256, calculated=calc)
        boxes = sorted(boxes)
        # 归档判据必须在**写事务里**读：另读一次失败不能当成“没归档”（那就等于放行），
        # 读到写入之间提交的归档也一定被看见。
        blocked = self._archived_recipients(conn, boxes)
        if blocked:
            # A3：退回收件人时**指出该找的岗位** —— 只写"发给岗位"等于让人自己猜是哪一个。
            hints = self._archived_position_hints(conn, blocked)
            named = "、".join("%s→%s" % (box, "、".join(hints[box]))
                             for box in blocked if hints.get(box))
            raise CoreError("conflict",
                            "收件箱已归档，不再接收新信：%s（历史信照旧可读；%s）"
                            % ("、".join(blocked),
                               ("改发给岗位：%s" % named) if named else "要发给它对应的岗位"),
                            en="the mailbox is archived and accepts no new mail: %s%s"
                               % (", ".join(blocked),
                                  ("; send to the position instead: %s" % named) if named else ""),
                            reason_code="mailbox_archived", archived=blocked, positions=hints)
        if registered_recipients:
            for row in rows:
                box = row["box"]
                position = row["logical_address"] is not None
                if self._is_registered_principal(box, conn, position_only=position):
                    continue
                kind, label = ("position", "岗位") if position else ("box", "信箱")
                raise CoreError("not_found", f"没有登记这个{label}：{box}",
                                en=f"no such registered {'position' if position else 'mailbox'}: {box}",
                                reason_code=kind + "_unregistered", **{kind: box})
        now = self._now(now_ts)
        row = conn.execute("SELECT * FROM letters WHERE letter_id=?", (letter_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO letters(letter_id, from_actor, created_at, subject, body,"
                " body_sha256, need, meta_json) VALUES(?,?,?,?,?,?,?,?)",
                (letter_id, actor, now, subject, body, calc, need or "", None))
            for r in rows:
                conn.execute(
                    "INSERT INTO letter_states(letter_id, box, state, logical_address,"
                    " updated_at, category) VALUES(?,?,?,?,?,?)",
                    (letter_id, r["box"], "delivered", r["logical_address"], now, r["category"]))
            result = {"ok": True, "letter_id": letter_id, "body_sha256": calc,
                      "created": True, "added_boxes": boxes, "existing_boxes": [],
                      "acted_at": now, "acted_at_ts": time.time() if now_ts is None else float(now_ts)}
        else:
            if row["from_actor"] != actor:
                raise CoreError("conflict", "该信件编号已被使用",
                                en="That letter ID is already in use", reason_code="letter_id_taken")
            if row["body_sha256"] != calc:
                raise CoreError("conflict", "同名信件已存在且正文不同",
                                en="A letter with this name already exists with a different body",
                                reason_code="letter_id_taken", letter_id=letter_id,
                                existing=row["body_sha256"][:12], given=calc[:12])
            have = {r["box"] for r in conn.execute(
                "SELECT box FROM letter_states WHERE letter_id=?", (letter_id,)).fetchall()}
            req = set(boxes)
            if req == have:
                result = {"ok": True, "letter_id": letter_id, "body_sha256": calc,
                          "created": False, "added_boxes": [], "existing_boxes": sorted(have),
                          "acted_at": now,
                          "acted_at_ts": time.time() if now_ts is None else float(now_ts)}
            elif have < req:
                added = sorted(req - have)
                for r in rows:
                    if r["box"] in added:
                        conn.execute(
                            "INSERT INTO letter_states(letter_id, box, state, logical_address,"
                            " updated_at, category) VALUES(?,?,?,?,?,?)",
                            (letter_id, r["box"], "delivered", r["logical_address"], now,
                             r["category"]))
                result = {"ok": True, "letter_id": letter_id, "body_sha256": calc,
                          "created": False, "added_boxes": added, "existing_boxes": sorted(have),
                          "acted_at": now,
                          "acted_at_ts": time.time() if now_ts is None else float(now_ts)}
            else:
                raise CoreError("conflict",
                                "补投不能当撤销用：请求的收件人集合比既有更少或不同（归档≠撤回）",
                                en="A resend cannot act as a retraction: the requested recipients "
                                   "are fewer than or different from the existing ones "
                                   "(archiving is not retracting)",
                                reason_code="letter_id_taken", letter_id=letter_id,
                                existing=sorted(have), requested=boxes)
        trusted = (self._pending_ctx_ctx() or {}).get("source")
        if trusted is not None:
            if trusted not in self._LETTER_SOURCES:
                raise CoreError("invalid_request", "trusted source 越界：%r" % (trusted,),
                                en="trusted source out of range: %r" % (trusted,))
            result = dict(result, source=trusted)
        return result

    def _arm_batch(self, conn, recipients, *, touched, need, now_ts=None):
        """这一批收件箱的合批到期项，**同一事务**（§1.3）。

        选哪些单位是 `delivery.due.batch_units_for` 的事：抄送、纯告知、以及没有新增信箱的
        重放都不登记。Core 只说“这封信的哪些收件箱算数”，不另写一份判据。
        """
        due_mod = delivery_due
        # "这句 need 要不要人做事"归 `lib/mail.py::informational_need`，这里只问它：纯告知不登记
        # 合批——§1.3 对这种信只有落箱，没有起一轮。
        informational = informational_need(need or "")
        return due_mod.arm_batch_for_recipients(
            conn, recipients, touched=touched, informational=informational, now_ts=now_ts)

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
                   version=None, resource_ref=None, loaded=None, usable=None, attempt_only=False,
                   terminal_ts=None, process_pid=None, tool_name=None, monitor_binding=None, now_ts=None):
        """适配层上报的一条原生观测。**只有受信适配器**能到这里：身份仍只来自 trusted_ctx。

        旧代次直接丢弃（不报错、不记账）——一条来自已换任窗口的观测不是“错”，是“不作数”。
        `quota` 的判定只问 `lib/watchdog.quota_decision`：可信耗尽阻止本窗口续投，
        经校验的后续真实执行才解除。状态按**这条
        binding 的当前代次**记在 `binding_state(binding_id, generation, 'quota')` —— **不是** due
        表：due 的行会被队列当成欠账消费掉（`due_at=now` 的 armed 行一到就被取走），把"上次看到
        的事实"写进去等于让它过期。
        """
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
                            f"host.event 的 kind 不在规格 §3.2 的闭集里：{kind!r}",
                            en=f"host.event kind {kind!r} is not in the spec §3.2 closed set",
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
            surface = ctx.get("surface")
            if type(attempt_only) is not bool or (attempt_only and
                    (surface != "codex" or kind != "turn_end" or not isinstance(attempt_id, str) or not attempt_id)):
                raise CoreError("invalid_request", "attempt_only requires a Codex attempt end")
            if terminal_ts is not None and (surface != "codex" or kind != "round.started"
                    or not isinstance(turn_id, str) or not turn_id
                    or type(terminal_ts) not in (int, float) or type(ts) not in (int, float)
                    or not math.isfinite(terminal_ts) or not math.isfinite(ts) or terminal_ts < ts):
                raise CoreError("invalid_request", "terminal_ts requires a completed Codex attempt")
            params = {"kind": kind, "ts": ts, "native_id": native_id, "turn_id": turn_id,
                      "outcome": outcome,
                      "reason": reason, "attempt_id": attempt_id, "status": status,
                      "limit_window": limit_window,
                      "version": version, "binding": binding,
                      # W26: the resource observer is retired, but old actions rows
                      # were recorded with these keys. Keep the keys and their null
                      # shape so an existing act_key still replays its original digest.
                      "resource_ref": resource_ref, "loaded": loaded, "usable": usable}
            if process_pid is not None:
                params['process_pid'] = process_pid
            if tool_name is not None:
                params['tool_name'] = tool_name
            if attempt_only:
                params["attempt_only"] = True
            if terminal_ts is not None:
                params["terminal_ts"] = terminal_ts
            replay, digest = self.storage.action_replay(conn, actor, "host.event", act_key, params)
            result = {"ok": True, "kind": kind, "binding_id": binding[0], "generation": binding[1]}
            progress = kind in storage.HOST_PROGRESS_KINDS
            if progress and self.storage.progress_is_expired(conn, ts):
                if kind == "tool_progress":
                    self._tool_call(binding, turn_id=turn_id, native_id=native_id)
                return {**result, "stale": True, "reason": "progress_expired"}
            if replay is not None:
                if progress:
                    replay.pop("_progress_at", None)
                return {**replay, "idempotent": True}
            if attempt_only and (self._attempt_entry(conn, binding, attempt_id) or {}).get("kind") != "round.started":
                raise CoreError("conflict", "the original attempt was not recorded", reason_code="attempt_not_recorded")
            if progress:
                # Keep recent retries even if native timestamps lag. Preserve a receipt
                # for a future-dated event until its native timestamp has expired too.
                progress_at = max(ts, time.time() if now_ts is None else now_ts)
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
                result.update(self._loaded_in_txn(conn, binding, version=version, now_ts=now_ts))
            elif kind == "tool_start":
                call = self._tool_call(binding, turn_id=turn_id, native_id=native_id)
                if self._monitor_turn_closed(conn, binding, turn_id):
                    result.update({'stale': True, 'reason': 'turn_closed'})
                else:
                    self._monitor_progress(conn, binding, ts, turn_id, only_if_inactive=True)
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
                                                   ts=ts, turn_id=turn_id, terminal_ts=terminal_ts))
                if kind == 'round.started' and result.get('native_attempt_recorded') and turn_id:
                    self._monitor_progress(conn, binding, ts, turn_id, only_if_inactive=True, ended_at=terminal_ts)
            elif native_progress:
                started = self._monitor_progress(conn, binding, ts, turn_id)
                result["quota_recovered"] = bool(started is not None and self._quota_activity(conn, binding, ts=ts, started_ts=started))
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
                    result["quota_recovered"] = self._quota_activity(conn, binding, ts=ts, started_ts=entry.get("ts"))
                    self._attempt_patch(conn, binding, attempt_id, last_activity_ts=float(ts))
                    result.update({"attempt_known": True, "last_activity_ts": float(ts)})
            elif kind == "session_idle":
                result.update(self._monitor_idle(conn, binding, ts, native_id, now_ts, process_pid))
            elif kind == "session_end":
                result['monitor_recorded'] = self._monitor_session_end(conn, binding, ts)
                if type(ts) in (int, float) and math.isfinite(ts):
                    result['tools_retired'] = delivery_due.retire_tools(conn, binding, float(ts))
            elif kind == "turn_start":
                result.update(self._monitor_turn(conn, actor, binding, kind, ts, turn_id or attempt_id, outcome, reason, now_ts, process_pid))
            elif kind == "turn_end":
                result["outcome"] = outcome or "unknown"
                if not attempt_only and outcome in ("completed", "failed", "cancelled", "interrupted"):
                    result.update(self._monitor_turn(conn, actor, binding, kind, ts, turn_id or attempt_id, outcome, reason, now_ts, status=status))
                    if isinstance(turn_id, str) and turn_id and type(ts) in (int, float) and math.isfinite(ts):
                        result['tools_retired'] = delivery_due.retire_tools(conn, binding, float(ts), turn=turn_id)
                if not attempt_only and result.get('monitor_recorded') is not False:
                    monitor = self._monitor_state(conn, binding)
                    same_turn = not monitor or not turn_id or (monitor.get('turn') == turn_id and
                                (result.get('monitor_recorded') is True or monitor.get('active')))
                    if same_turn:
                        self._quota_activity(conn, binding, ts=ts, closed=True)
                if isinstance(attempt_id, str) and attempt_id:
                    ended_at = float(ts)
                    entry = self._attempt_patch(conn, binding, attempt_id, turn_closed_at=ended_at)
                    original_turn = entry.get('turn_id') if entry else None
                    if attempt_only and isinstance(original_turn, str) and original_turn and math.isfinite(ended_at):
                        result['tools_retired'] = delivery_due.retire_tools(
                            conn, binding, ended_at, turn=original_turn)
                elif surface == "codex" and turn_id:
                    matches = [key for key, entry in self._attempt_book(conn, binding).items()
                               if entry.get("turn_id") == turn_id and entry.get("turn_closed_at") is None]
                    if len(matches) == 1:
                        self._attempt_patch(conn, binding, matches[0], turn_closed_at=float(ts))
            stored = {**result, "_progress_at": progress_at} if progress else result
            self.storage.record_action(conn, actor, "host.event", act_key, digest, stored, now_ts)
            return result

    def _request_pending(self, row, request_ref):
        """已决定的记录是历史、不改写：两处（decide / withdraw）共用一个措辞。"""
        if row["state"] != "pending":
            raise CoreError("conflict", f"申请 {request_ref} 已经是 {row['state']}",
                            en=f"request {request_ref} is already {row['state']}",
                            state=row["state"])

    def _request_row(self, conn, request_ref):
        """取一纸申请；不存在就是 `not_found`（决定/收回共用，不各写一份措辞）。"""
        row = conn.execute("SELECT * FROM handover_requests WHERE request_ref=?",
                           (request_ref,)).fetchone()
        if row is None:
            raise CoreError("not_found", f"申请 {request_ref!r} 不存在",
                            en=f"request {request_ref!r} does not exist",
                            request_ref=request_ref)
        return row

    #: 原生尝试的记录键：`binding_state(binding_id, generation, key)` 里存最近若干次尝试。
    NATIVE_ATTEMPT_KEY = "native_attempts"
    NATIVE_ATTEMPT_KEEP = 8

    def _attempt_book(self, conn, binding):
        """读这条绑定**代次**下的尝试小表（不写；没有就是空表）。小表只有这一处读写口。"""
        row = conn.execute(
            "SELECT value_json FROM binding_state WHERE binding_id=? AND generation=? AND key=?",
            (binding[0], int(binding[1]), self.NATIVE_ATTEMPT_KEY)).fetchone()
        try:
            seen = json.loads(row["value_json"]) if row is not None else {}
        except (TypeError, ValueError):
            return {}
        return seen if isinstance(seen, dict) else {}

    def _attempt_save(self, conn, binding, seen):
        conn.execute(
            "INSERT INTO binding_state(binding_id, generation, key, value_json, updated_at)"
            " VALUES(?,?,?,?,?) ON CONFLICT(binding_id, generation, key) DO UPDATE SET"
            "   value_json=excluded.value_json, updated_at=excluded.updated_at",
            (binding[0], int(binding[1]), self.NATIVE_ATTEMPT_KEY,
             json.dumps(seen, ensure_ascii=False, sort_keys=True), time.time()))

    def _native_attempt(self, conn, binding, *, kind, attempt_id, ts, turn_id=None,
                        terminal_ts=None):
        """Record a native start or merge its already-observed end in this transaction."""
        key = str(attempt_id)
        subject = re.match(r"^([^:#]+):([0-9]+)#", key)
        if subject and (str(binding[0]), int(binding[1])) != (subject[1], int(subject[2])):
            return {"native_attempt_recorded": False, "attempt_id": key,
                    "reason": "attempt_belongs_to_another_segment"}
        seen = self._attempt_book(conn, binding)
        prior = seen.get(key) or {}
        if prior.get("kind") == "round.started":
            result = {"native_attempt_recorded": False, "attempt_id": key,
                      "reason": "attempt_already_started"}
            if terminal_ts is not None:
                if prior.get("turn_id") not in (None, turn_id):
                    raise CoreError("conflict", "the terminal observation does not match the original attempt",
                                    reason_code="attempt_turn_mismatch")
                if prior.get("turn_closed_at") is None or prior.get("turn_id") is None:
                    # A live observation can fall back to receipt time when native startedAt is absent.
                    prior.update(ts=float(ts), turn_id=turn_id, turn_closed_at=float(terminal_ts))
                    self._attempt_save(conn, binding, seen)
                terminal_ts = prior['turn_closed_at']
        else:
            seen[key] = {"ts": float(ts), "turn_id": turn_id, "kind": kind,
                         "last_activity_ts": float(ts),
                         "turn_closed_at": float(terminal_ts) if terminal_ts is not None else None}
            if len(seen) > self.NATIVE_ATTEMPT_KEEP:
                for old_key in sorted(seen, key=lambda k: seen[k].get("ts") or 0)[:-self.NATIVE_ATTEMPT_KEEP]:
                    seen.pop(old_key, None)
            self._attempt_save(conn, binding, seen)
            result = {"native_attempt_recorded": True, "attempt_id": key}
        if terminal_ts is not None:
            result['tools_retired'] = delivery_due.retire_tools(conn, binding, terminal_ts, turn=turn_id)
        return result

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

    #: Shell must have no progress for 30 minutes before a live process observation.
    TOOL_HANG_SECONDS = 1800.0

    #: Valid native host events.
    HOST_EVENT_KINDS = ("tool_start", "tool_progress", "tool_end", "turn_start", "turn_end", "session_idle", "session_end", "quota", "loaded",
                        "model_progress", "round.started", "round.accepted")

    @staticmethod
    def _monitor_state(conn, binding):
        row = conn.execute("SELECT value_json FROM binding_state WHERE binding_id=? AND generation=? AND key='turn_monitor'", binding).fetchone()
        try:
            state = json.loads(row[0]) if row else {}
        except (TypeError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    @staticmethod
    def _save_monitor(conn, binding, state, at):
        conn.execute("INSERT INTO binding_state(binding_id,generation,key,value_json,updated_at) VALUES(?,?,'turn_monitor',?,?)"
                     " ON CONFLICT(binding_id,generation,key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                     (*binding, canonical_json(state), at))

    def _monitor_turn_closed(self, conn, binding, turn):
        state = self._monitor_state(conn, binding)
        closed = state.get('closed_turns') if isinstance(state.get('closed_turns'), list) else []
        return (turn in closed or
                (state.get('turn') == turn and not state.get('active') and
                 state.get('outcome') in ('completed', 'failed', 'cancelled', 'interrupted')) or
                any(entry.get('turn_id') == turn and entry.get('turn_closed_at') is not None
                    for entry in self._attempt_book(conn, binding).values() if isinstance(entry, dict)))

    def _monitor_progress(self, conn, binding, ts, turn, *, only_if_inactive=False, ended_at=None):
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
        if ended_at is not None:
            state.update(active=False, at=float(ended_at), outcome='unknown')
            closed = state.get('closed_turns') if isinstance(state.get('closed_turns'), list) else []
            state['closed_turns'] = list(dict.fromkeys([*closed, turn]))[-16:]
        self._save_monitor(conn, binding, state, float(ts))

    def _monitor_turn(self, conn, actor, binding, kind, ts, turn, outcome, reason, now_ts, process_pid=None, *, status=None):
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
            if outcome == 'completed':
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
                elif actionable and not state.get('failure_fact'):
                    self._notify_turn_failure(conn, actor, binding, state, reason, status, now_ts)
        self._save_monitor(conn, binding, state, updated_at)
        if requeue:
            from delivery.selection import candidates
            boxes = [box for fact, box in requeue if candidates(conn, box, only={fact})]
            if boxes:
                self._arm_batch_due(conn, [{'box': box} for box in boxes], touched=boxes,
                                    need='统筹', now_ts=time.time() if now_ts is None else now_ts)
        return {"monitor_recorded": True, "quota_recovered": recovered}

    def _record_interruption(self, conn, actor, binding, state, turn, at, items, now_ts):
        managers = self._monitor_work_managers(conn, items, now_ts, interrupted_actor=actor)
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
            if not matching:
                continue
            record['works'] = matching
            record['turns'][turn] = at
            record['turns'] = dict(sorted(record['turns'].items(), key=lambda item: (item[1], item[0]))[-32:])
            facts[fact] = record
            requeue.append((fact, manager))
            for ref in matching:
                current.pop(ref, None)
        from delivery.round import MESSAGES
        for manager, works in responsibilities.items():
            if not works:
                continue
            episode = int(state.get('episode', 0)) + 1
            fact = 'turn-interruption-' + hashlib.sha256(('%s:%s:%s:%s' % (*binding, episode, manager)).encode()).hexdigest()[:24]
            state['episode'] = episode
            facts[fact] = {'manager': manager, 'works': works, 'turns': {turn: at}}
            self.system_letter(conn=conn, letter_id=fact, boxes=[manager],
                               subject=MESSAGES['turn_interrupted_subject'] % actor,
                               body=MESSAGES['turn_interrupted_body'] % actor,
                               need='统筹', kind='turn.interrupted', fact_key=fact, now_ts=now_ts)
        state['interruption_facts'] = facts
        state['interruption_visible'] = bool(facts)
        return requeue

    def _notify_turn_failure(self, conn, actor, binding, state, reason, status, now_ts):
        boxes, route = self._monitor_recipients(conn, actor, now_ts)
        if not boxes:
            return
        if route is None:
            units = dict.fromkeys([actor, *self._carried_position_units(conn, binding[0])])
            if not any(letter for unit in units for letter in self._pending_reply_letters(
                    conn, unit, include_approvals=True)):
                return
        from delivery.round import MESSAGES
        episode = int(state.get('episode', 0)) + 1
        fact = 'turn-failure-' + hashlib.sha256(('%s:%s:%s' % (*binding, episode)).encode()).hexdigest()[:24]
        state.update(episode=episode, failure_fact=fact)
        label = reason if isinstance(reason, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,63}', reason) else 'unknown'
        if type(status) is int and 100 <= status <= 599:
            label += f' (HTTP {status})'
        self.system_letter(conn=conn, letter_id=fact, boxes=boxes,
                           subject=MESSAGES['turn_failed_subject'] % actor, body=MESSAGES['turn_failed_body'] % (actor, label),
                           need='统筹', kind='turn.failed', fact_key=fact, now_ts=now_ts, monitor_route=route)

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

    def _monitor_idle_due(self, conn, row, actor, at):
        due = delivery_due
        binding = (row['binding_id'], row['binding_gen'])
        state = self._monitor_state(conn, binding)
        payload = row['payload']
        if (not state.get('idle_turn') or state.get('active') or state['idle_turn'] != payload.get('turn')
                or state.get('at') != payload.get('idle_at')):
            due.clear(conn, 'idle_work', row['subject_ref'], now_ts=at)
            return {'decision': 'stale'}
        from delivery.worker import quota_blocked
        if quota_blocked(conn, *binding):
            due.fire(conn, 'idle_work', row['subject_ref'], expected_version=row['version'], now_ts=at)
            return {'decision': 'quota_blocked'}
        runnable = work_runnable.runnable_work(
            conn, actor, person=self._request_person(conn, actor), now_ts=at)
        managers = self._monitor_work_managers(conn, runnable['items'], at)
        due.fire(conn, 'idle_work', row['subject_ref'], expected_version=row['version'], now_ts=at)
        if runnable['count'] and managers:
            state['idle_facts'] = {}
            old = state.get('idle_reported') if isinstance(state.get('idle_reported'), dict) else {}
            reported, reactivated, sent = {}, {}, False
            turn = state['idle_turn']
            from delivery import selection
            from delivery.round import MESSAGES
            for manager, owned_projects in managers.items():
                prior = old.get(manager) if isinstance(old.get(manager), dict) else {}
                previous = {entry['fact'] for entry in prior.values()
                            if isinstance(entry, dict) and entry.get('fact')}
                reusable = []
                if previous:
                    rows = conn.execute(
                        "SELECT s.letter_id"
                        " FROM letter_states s JOIN letters l USING (letter_id)"
                        " WHERE s.box=? AND s.letter_id IN (SELECT value FROM json_each(?))"
                        " AND s.state<>'archived'"
                        " ORDER BY s.accepted_at IS NOT NULL, l.created_at, s.letter_id",
                        (manager, json.dumps(sorted(previous))))
                    reusable = [letter['letter_id'] for letter in rows]
                    if len(reusable) > 1:
                        # Older versions could leave several refs for one manager. Keep an
                        # uncertain native handoff ahead of any duplicate that can still send.
                        unresolved = selection.unresolved_refs(conn, manager, only=reusable)
                        if unresolved:
                            reusable = [ref for ref in reusable if ref in unresolved]
                if reusable:
                    fact = reusable[0]
                    reactivated[manager] = fact
                else:
                    source = canonical_json([*binding, manager, turn])
                    fact = 'idle-work-' + hashlib.sha256(source.encode()).hexdigest()[:24]
                    notice = self.system_letter(conn=conn, letter_id=fact, boxes=[manager],
                                                subject=MESSAGES['idle_work_subject'] % actor,
                                                body=MESSAGES['idle_work_body'] % actor,
                                                need='统筹', kind='idle.work', fact_key=fact, now_ts=at)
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
                    self._arm_batch_due(conn, [{'box': manager}], touched=[manager], now_ts=at, need='统筹')
            return {'decision': 'notify' if sent else 'unchanged'}
        return {'decision': 'no_work'}

    @staticmethod
    def _idle_fingerprint(item):
        return canonical_json([item.get('work_ref'), item.get('version'), item.get('action'), item.get('sub_ref')])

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
        永远没有输入。截止时刻 = 原生开始时刻 + `TOOL_HANG_SECONDS`（不是"收到事件的时刻"）。
        """
        due_mod = delivery_due
        revision = self._revision_of(version) or 0
        birth = (self._pending_ctx_ctx() or {}).get('observed_process_birth')
        observation = {'tool_started': float(ts)}
        if type(process_pid) is int and birth and watchdog.shell_tool(tool_name):
            observation.update(process_pid=process_pid, process_birth=birth)
        row = due_mod.arm_tool(conn, call, ts + self.TOOL_HANG_SECONDS, progress_revision=revision,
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
        row = due_mod.advance_tool(conn, current, ts + self.TOOL_HANG_SECONDS,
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

    def _loaded_in_txn(self, conn, binding, *, version, now_ts=None):
        """记下本绑定**本代次**此刻加载的版本（`host.event(kind="loaded")` 的落点）。

        为什么写 `binding_state` 而不是 `due` 或 `bindings` 的新列：前者会被消费掉（一消费事实
        就丢了），后者要迁移；`binding_state` 已按 `(binding, generation, key)` 存同类"此刻状态"
        （quota 就在那里），加一个键就是最小净段。返回 `changed` 与 `previous`，让调用方能答
        "是不是刚换的版本"，不必自己再查一遍。
        """
        at = time.time() if now_ts is None else float(now_ts)
        prev = self.loaded_version(conn, binding[0])
        conn.execute(
            "INSERT INTO binding_state(binding_id, generation, key, value_json, updated_at)"
            " VALUES(?,?,?,?,?) ON CONFLICT(binding_id, generation, key)"
            " DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
            (binding[0], int(binding[1]), self.LOADED_KEY,
             canonical_json({"version": version, "at": at}), at))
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
        """额度状态是**绑定/代次的持久状态**，不是到期项。

        为什么不是 `due`：到期项是“什么时候该看”，队列会把它消费掉并清掉 —— 把“本窗口已阻塞”
        写在那里，一次消费就把事实弄丢了。这里写 `binding_state(binding_id, generation, 'quota')`，
        可信额度耗尽进入阻塞，后续经校验的真实执行活动才解除。

        每个阻塞段有自己的 `episode`：第二段必须能有第二封信，同一段不重报。信件的
        `letter_id` 带段号，所以两段不会被“同名信件”判成重投。
        """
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
        row = conn.execute(
            "SELECT value_json FROM binding_state WHERE binding_id=? AND generation=? AND key='quota'",
            (binding[0], binding[1])).fetchone()
        state = {}
        if row is not None and row["value_json"]:
            try:
                parsed = json.loads(row["value_json"])
                state = parsed if isinstance(parsed, dict) else {}
            except (ValueError, TypeError):
                state = {}
        was_blocked = bool(state.get("blocked"))
        episode = int(state.get("episode") or 0)
        if type(state.get("recovered_at")) in (int, float) and float(ts) <= state["recovered_at"]:
            return {"blocked": was_blocked, "notified": False, "episode": episode, "stale": True}
        decision = watchdog.quota_decision(
            was_blocked, status=status, limit_window=limit_window, reason=reason)
        out = {"blocked": decision.blocked, "notified": decision.notify,
               "episode": episode}
        if decision.notify:
            episode += 1
            out["episode"] = episode
            # 段号按故障绑定计算，收件人是此刻能接管的一层。
            letter_id = "quota-%s-%s-%d" % (binding[0].replace("/", "_"), binding[1], episode)
            out["notice_letter"] = letter_id
            from delivery.round import MESSAGES
            boxes, route = self._monitor_recipients(conn, actor, now_ts)
            if boxes:
                self.system_letter(
                    conn=conn, letter_id=letter_id,
                    subject=MESSAGES["quota_subject"] % actor,
                    body=MESSAGES["quota_body"] % (actor, status if status is not None else "unknown", limit_window or "unknown"),
                    boxes=boxes, need="统筹", kind="quota.exhausted",
                    fact_key=letter_id, now_ts=now_ts, monitor_route=route)
            else:
                out.pop("notice_letter")
                out["notified"] = False
        if not decision.notify:
            if was_blocked and watchdog.quota_decision(False, status=status, limit_window=limit_window, reason=reason).blocked:
                state["observed_at"] = max(float(ts), float(state.get("observed_at", 0)))
                conn.execute("UPDATE binding_state SET value_json=?, updated_at=? WHERE binding_id=? AND generation=? AND key='quota'",
                             (canonical_json(state), at, *binding))
            return out
        before = (self._pending_approval_routes(conn, now_ts)
                  if decision.blocked and not was_blocked else ())
        state = {"blocked": decision.blocked, "episode": episode,
                 "status": status, "limit_window": limit_window, "observed_at": float(ts),
                 "recovered_at": state.get("recovered_at")}
        conn.execute(
            "INSERT INTO binding_state(binding_id, generation, key, value_json, updated_at)"
            " VALUES(?,?,'quota',?,?) ON CONFLICT(binding_id, generation, key)"
            " DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
            (binding[0], binding[1], canonical_json(state), at))
        self._reroute_pending_approvals(conn, before, now_ts)
        return out

    def _quota_activity(self, conn, binding, *, ts, started_ts=None, closed=False):
        from delivery.worker import quota_bindings
        peers = quota_bindings(conn, *binding)
        # Only a real recovery transition needs the pending-approval refresh. Closed turns,
        # stale/repeated events and still-blocked peers must not pre-scan every pending request.
        recovering = []
        for peer in peers:
            row = conn.execute("SELECT value_json FROM binding_state WHERE binding_id=? AND generation=? AND key='quota'",
                               peer).fetchone()
            if not row:
                continue
            try:
                state = json.loads(row["value_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(state, dict) or not state.get("blocked") or state.get("observed_at") is None:
                continue
            if closed:
                state["closed_at"] = max(float(ts), float(state.get("closed_at") or 0))
                conn.execute("UPDATE binding_state SET value_json=?, updated_at=? WHERE binding_id=? AND generation=? AND key='quota'",
                             (canonical_json(state), float(ts), *peer))
                continue
            last = max(float(state["observed_at"]), float(state.get("closed_at") or 0))
            if float(ts) <= last or (started_ts is not None and float(started_ts) <= last):
                continue
            recovering.append((peer, state))
        if not recovering:
            return False
        at = time.time()
        before = self._pending_approval_routes(conn, at)
        for peer, state in recovering:
            state["blocked"] = False
            state["recovered_at"] = float(ts)
            conn.execute("UPDATE binding_state SET value_json=?, updated_at=? WHERE binding_id=? AND generation=? AND key='quota'",
                         (canonical_json(state), float(ts), *peer))
        self._reroute_pending_approvals(conn, before, at)
        # Release the session's pending mail atomically with quota recovery.
        units = set()
        for peer in peers:
            actor = conn.execute("SELECT actor FROM bindings WHERE binding_id=? AND generation=?", peer).fetchone()[0]
            units.add(actor)
            units.update(self._carried_position_units(conn, peer[0]))
        for unit in units:
            delivery_due.push_back(conn, "batch", unit, at, now_ts=at)
        return True
