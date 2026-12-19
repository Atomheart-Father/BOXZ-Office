import hashlib
import json
import re
import time
from functools import cache

from work_flow import WORK_SUBMITTED
from work_result import _chunks, current_submissions, principals, responsible_people
from work_runnable import (ASSIGNEE_NOTICE_EVENTS, _open_dependencies, assignee_ready,
                           can_review_submission, submitter_facts, submitter_state)
from delivery.round import MESSAGES, delivery_messages
from delivery.selection import letter_meta
from lib import host_discovery

SYSTEM_MAIL_SENDER = "postoffice"
_WORK_NOTICE_SYSTEMS = {
    "work.blocked", "work.delegated", "work.assigned", "work.returned", "work.unblocked", "work.stage_accepted",
    "work.review_requested", "work.unassigned", "work.review_unassigned", "work.cancelled", "work.accepted",
}
#: Work notices that only have to be read: the Work is over for this reader, or was taken away.
_READ_ONLY_NOTICES = ("accepted", "cancelled", "unassigned", "review_unassigned")
#: The same for what Office's letters are called, with the answer to a request. Left unread, they are nobody else's concern.
_READ_ONLY_SYSTEMS = {"request.done", "request.refused", *("work." + notice for notice in _READ_ONLY_NOTICES)}
#: Office's letters that wake their reader and leave nothing owed.
_NOTIFY_SYSTEMS = _READ_ONLY_SYSTEMS | {"position.welcome", "position.duties_updated", "work.once", "work.cycle", "work.digest",
                                        "session.continue"}
#: Trouble reported to whoever is next in command.
_INCIDENT_NOTICES = ("tool.due", "model.silent", "quota.exhausted", "turn.failed",
                     "turn.interrupted", "idle.work", "delivery.unconfirmed")
#: Letters that ask their reader to step in for somebody else. Unreceived, the matter itself moves on.
_SUPERVISION_NOTICES = (*_INCIDENT_NOTICES, "work.blocked", "work.cycle_issue")
#: Office's alerts about a session. What they say is the same for every reader, so the next one is given it whole.
_SESSION_ALERTS = ("tool.due", "quota.exhausted", "turn.failed", "turn.interrupted", "idle.work")
_APPROVAL_NOTICES = {"request.pending": "request-pending", "request.to_user": "request-to_user"}

NEED_PURE_NEG = frozenset({"仅告知", "无需回复", "无需单独回复", "不用回复", "无需操作", "无需处理",
                           "回执默认不答复", "默认不答复", "无", "没有", "none", "fyi", "fyionly",
                           "noreply", "noaction", "forinformation", "noactionrequired",
                           "noreplybydefault", "receiptnoreplybydefault", "noreplyneeded",
                           "noactionneeded"})

_NEED_STRIP = re.compile(r"[\s，,。.;；:：!！?？（）()\[\]【】\"'“”‘’、/]+")


def letter_read_accepts(letter_id, direction, accept_on_read, surface):
    return bool(letter_id and direction == "inbox" and accept_on_read is True
                and surface in host_discovery.HOSTS)


def normalize_need(text):
    """`需要：` 的值 → 用于整句相等的规范形（去空白/标点/大小写、去掉重复的 `需要：` 前缀）。"""
    v = re.sub(r"^(?:需要：)+", "", (text or "").strip()).strip()
    return _NEED_STRIP.sub("", v).lower()
def informational_need(need):
    """告知类只由整句明确的纯否定/信息标记表达，混合内容保守地视为请求。"""
    return normalize_need(need) in NEED_PURE_NEG


def unstated_intent(need, meta=None, *, system=False):
    """The intent of a letter that names none: from Office itself, from the App, or from before it was stored."""
    if informational_need(need) or system and not (need or "").strip():
        return "fyi"
    meta = meta or {}
    if meta.get("no_reply") or system and meta.get("system") in _NOTIFY_SYSTEMS:
        return "notify"
    return "request"


def letter_intent(row, state):
    """What this copy asks of its reader: the one answer to whether it wakes them and when it is settled.

    fyi wakes nobody. notify wakes the reader and is settled once received. request stays open until it is
    answered, archived or overtaken by events.
    """
    meta = letter_meta(row["meta_json"])
    return (_override(state).get("intent") or meta.get("intent")
            or unstated_intent(letter_fields(row, state, ("need",))["need"], meta,
                               system=row["from_actor"] == SYSTEM_MAIL_SENDER))


def letter_wakes(row, state):
    return (state["category"] or "to") != "cc" and letter_intent(row, state) != "fyi"


def _override(state):
    """What the sender changed in this copy after sending it."""
    return letter_meta(state["content_override_json"] if "content_override_json" in state.keys() else None)


def letter_fields(row, state, fields=("subject", "need", "body")):
    override = _override(state)
    return {key: override[key] if isinstance(override.get(key), str) else row[key] or "" for key in fields}


class MailOperations:
    def _letter_send_need(self, intent, need, replying=False):
        """The sender's one choice → (stored need, intent). `intent` decides; no pairing is refused.

        A request that asks for nothing is a notify: its need only says "no reply needed", or it is a
        reply that states no need.
        """
        if need is not None and not isinstance(need, str):
            return need, "request"
        if intent is None:
            return need, unstated_intent(need)
        if intent not in ("fyi", "notify", "request"):
            raise self.CoreError("invalid_request", "intent 只有 fyi、notify、request",
                                 en="intent is one of fyi, notify, request", field="intent")
        if intent == "fyi":
            return "FYI", "fyi"
        text = (need or "").strip()
        asks = bool(text) and not informational_need(text)
        if intent == "notify" or (text and not asks) or (replying and not text):
            return (text if asks else ""), "notify"
        return text, "request"

    def _reply_intent(self, conn, need, recipients, reply_to, keep_open):
        """intent "reply", what the tools send when a reply names none: notify the one who asked for this
        answer, else leave them be. The App names its own: the boss's replies always wake."""
        if (need or "").strip() and not informational_need(need):
            return "request"
        letter = conn.execute("SELECT from_actor, need, meta_json FROM letters WHERE letter_id=?", (reply_to,)).fetchone()
        if keep_open or not letter or letter_intent(letter, letter) != "request":
            return "fyi"
        asker = principals(conn, letter["from_actor"])
        return "notify" if any(r["box"] in asker for r in recipients if r.get("category") != "cc") else "fyi"

    def _arm_batch_due(self, conn, recipients, *, touched, now_ts):
        """Register or keep **one** `due(batch)` per logical unit, in this transaction."""
        from delivery import due as due_mod
        # A wrong type used to surface as `float("2026-11-19 07:57:48")` deep inside `due`, naming
        # neither the caller nor the argument. This seam is the one place that knows the answer, so it
        # speaks instead of forwarding a failure it can name.
        if isinstance(now_ts, bool) or not isinstance(now_ts, (int, float)):
            raise self.CoreError(
                "invalid_request", "now_ts 必须是 epoch 秒（数值），收到 %s" % type(now_ts).__name__,
                en="now_ts must be epoch seconds (a number), got %s" % type(now_ts).__name__,
                reason_code="now_ts_not_epoch")
        return [row["due_key"] for row in due_mod.arm_batch_for_recipients(
            conn, recipients, touched=touched, now_ts=now_ts)]

    def _system_letter_with_fact(self, conn, fact_key, boxes):
        """The system letter that already carried this fact to this set of units, or None.

        Matching is on `meta_json.fact_key` **and** the recipient set: the same fact can legitimately
        be told to a different set of people (a responsibility moved), and that is a different
        sentence for a different reader, not a duplicate. `fact_key` alone would suppress the second
        one and leave the new responsible person uninformed.
        """
        wanted = set(boxes)
        rows = conn.execute(
            "SELECT letter_id FROM letters WHERE from_actor=? AND "
            "(CASE WHEN json_valid(meta_json) THEN json_extract(meta_json,'$.fact_key') END)=?",
            (self.SYSTEM_MAIL_SENDER, fact_key)).fetchall()
        for row in rows:
            if set(self._letter_boxes(conn, row["letter_id"])) == wanted:
                return row["letter_id"]
        return None

    @staticmethod
    def _letter_content(row, st):
        """收件内容的唯一选择器：这一箱看到的 subject/need/body 与 content_version。

        原文永远在 letters；只有该箱的 content_override_json 里实际改过的字段替换原文（抄送项从不带
        override，读原文）。读信、短索引、投递条目、导出投影都走这里，不各自拼正文。"""
        out = letter_fields(row, st)
        keys = st.keys() if hasattr(st, "keys") else ()
        raw = st["content_override_json"] if "content_override_json" in keys else None
        out["content_version"] = (st["content_version"] if "content_version" in keys else None) or 1
        out["body_sha256"] = (hashlib.sha256(out["body"].encode("utf-8")).hexdigest()
                              if raw else row["body_sha256"])
        return out
    def notice_text(self, box, key):
        """Office's own wording for `key` (delivery/messages.json), in the language of the mailbox."""
        return delivery_messages(self._locale_of(self._config(), box))[key]

    def notice_letter(self, key, boxes, fields, *, conn, **letter):
        """Send the catalogue letter `key`. People are named by their position, so a reader can tell who it is."""
        fields = {**fields, **{part: self._shown_as(conn, fields[part]) for part in
                               ("actor", "applicant", "assignee", "by", "unit") if part in fields}}
        text = {part: value.format(**fields) for part, value in self.notice_text(boxes[0], key).items()}
        return self.system_letter(boxes=boxes, conn=conn, **text, **letter)

    def system_letter(self, *, letter_id, boxes, subject, body, need="", kind, now_ts=None,
                      fact_key=None, work_ref=None, sub_ref=None, conn=None, _observed_ctx=None, monitor_route=None,
                      delivery_alert=None, about=None):
        """邮局自己的系统信（闹钟、广播汇总、交接、对外发送被拒）：由持有 Core 的进程内宿主（邮差）记入同一信件账，
        发信人固定为 postoffice。不是线路操作（不在 handle 里），会话无法以它的名义发信。
        幂等 = letter_id + 正文；不是普通信（meta 标 system），不能被改撤。
        """
        if not isinstance(letter_id, str) or not letter_id.strip():
            raise self.CoreError("invalid_request", "letter_id 必须是非空字符串", en="letter_id must be a non-empty string")
        if not isinstance(body, str) or not body or not isinstance(subject, str):
            raise self.CoreError("invalid_request", "subject/body 必须是字符串，body 非空", en="subject/body must be strings and body non-empty")
        boxes = list(dict.fromkeys(b for b in boxes if isinstance(b, str) and b))
        if not boxes:
            raise self.CoreError("invalid_request", "boxes 必须是非空信箱列表", en="boxes must be a non-empty list of boxes")
        meta = {"system": kind}
        meta["intent"] = unstated_intent(need, meta, system=True)
        if work_ref is not None:
            meta["work_ref"] = work_ref
        if sub_ref is not None:
            meta["sub_ref"] = sub_ref
        if monitor_route is not None:
            meta['monitor_route'] = monitor_route
        if delivery_alert is not None:
            meta["delivery_alert"] = delivery_alert
        if about is not None:
            # Whose trouble this is. Passed on unreceived, it still never goes to them.
            meta["about"] = about
        if fact_key is not None:
            if not isinstance(fact_key, str) or not fact_key.strip():
                raise self.CoreError("invalid_request", "fact_key 必须是非空字符串",
                                     en="fact_key must be a non-empty string")
            meta["fact_key"] = fact_key
        calc = hashlib.sha256(body.encode("utf-8")).hexdigest()
        # `nullcontext(conn)` is not a shortcut: with a caller-provided connection this method must
        # neither begin nor commit, because the transaction is the caller's (the due worker's), and
        # the only useful atomicity is the one that includes the decision to send.
        from contextlib import nullcontext
        txn = nullcontext(conn) if conn is not None else self._txn()
        with txn as conn:
            if _observed_ctx is not None:
                # Trusted postman only: validate the observed owner's binding atomically
                # with this system letter; no model-facing system-letter operation.
                self._verify_trusted_ctx(conn, self._parse_trusted_ctx(_observed_ctx))
            now_num = time.time() if now_ts is None else float(now_ts)
            now = self._now(now_num)
            if fact_key is not None:
                # Deduplicated inside the write transaction: two senders reporting the same fact
                # cannot both pass this check, and the loser returns the winner's id instead of
                # writing a second letter with a second deadline.
                existing = self._system_letter_with_fact(conn, fact_key, boxes)
                if existing is not None:
                    return {"letter_id": existing, "body_sha256": calc, "boxes": boxes,
                            "deduplicated": True}
            row = conn.execute("SELECT body_sha256 FROM letters WHERE letter_id=?", (letter_id,)).fetchone()
            if row is not None and row["body_sha256"] != calc:
                raise self.CoreError("conflict", "同名信件已存在且正文不同", en="A letter with this name already exists with a different body", reason_code="letter_id_taken",
                                     letter_id=letter_id)
            if row is None:
                conn.execute("INSERT INTO letters(letter_id, from_actor, created_at, subject, body, body_sha256,"
                             " need, meta_json) VALUES(?,?,?,?,?,?,?,?)",
                             (letter_id, self.SYSTEM_MAIL_SENDER, now, subject, body, calc, need or "",
                              self.canonical_json(meta)))
            have = set(self._letter_boxes(conn, letter_id))
            added = [b for b in boxes if b not in have]
            conn.executemany("INSERT INTO letter_states(letter_id, box, state, updated_at, category)"
                             " VALUES(?,?,?,?,?)", [(letter_id, b, "delivered", now, "to") for b in added])
            if meta["intent"] != "fyi":
                self._arm_batch_due(conn, [{"box": b} for b in added], touched=added, now_ts=now_num)
        return {"letter_id": letter_id, "body_sha256": calc, "boxes": boxes}
    def _letter_boxes(self, conn, letter_id):
        return [r["box"] for r in conn.execute(
            "SELECT box FROM letter_states WHERE letter_id=? ORDER BY box", (letter_id,)).fetchall()]

    @staticmethod
    def _reply_header(raw, box):
        """The line a reply carries in this box, naming the letter it answers."""
        lines = (letter_meta(raw).get("export_headers") or {}).get(box)
        return {"headers": lines} if lines else {}

    def _letter_not_found(self, letter_id):
        """"There is no such letter" — the one frame for it."""
        return self.CoreError("not_found", f"信件 {letter_id!r} 不存在",
                              en=f"Letter {letter_id!r} does not exist", letter_id=letter_id)

    #: 但**不是待办**：告知/抄送不再算成谁的未办事项（取消「归档作为义务」的落点）。
    NO_ACTION_CLASSES = ("fyi", "notify", "cc")

    @classmethod
    def _letter_lifecycle(cls, row, st, facts=None, box=None):
        """Derive this recipient's class and reply status from current content and receipts."""
        # The recipient this judgment is FOR. A single-letter read passes the `letter_states` row
        # (which carries `box`); a list read passes a joined row that does not, so the caller names
        # it. Without it the direction-sensitive notices below cannot tell whose box this is.
        if not isinstance(box, str) or not box:
            box = st["box"] if "box" in st.keys() else None
        reason = (st["state_reason"] if "state_reason" in st.keys() else None) or None
        archived = (st["state"] == "archived")
        # 通道受理事实（`letter_accept` 写的两列）。旧库/旧行没有它 ⇒ None = **未知**，
        # 不是"没受理"也不是"已受理"；`cc` 不需要它（见下）。
        accepted = (st["accepted_at"] is not None) if "accepted_at" in st.keys() else None
        category = ((st["category"] if "category" in st.keys() else None) or "to")
        meta = letter_meta(row["meta_json"])
        klass = ("cc" if category == "cc" else "work_notice" if cls._system_kind(row) in _WORK_NOTICE_SYSTEMS
                 else letter_intent(row, st))
        def verdict(terminal, terminal_reason=None, *, needs_reply=False):
            return {"letter_class": klass, "terminal": terminal,
                    "terminal_reason": terminal_reason,
                    "needs_reply": needs_reply, "accepted": accepted}

        alerts = (facts or {}).get("_derived_alerts", {})
        if row["letter_id"] in alerts and not alerts[row["letter_id"]]:
            return verdict(True, "alert_obsolete")
        if row["letter_id"] in (facts or {}).get("_settled_request_notices", {}):
            return verdict(True, "request_handled")
        if klass == "cc":
            # 抄送副本：写入即终结。它不是待投递项（`round_begin` 跳过 cc），不存在"投递前被抽走"；
            # 收件人在 Core/页面上照旧看得到这份副本。
            return verdict(True, "accepted_notice")
        if klass in cls.NO_ACTION_CLASSES:
            # 告知和通知：**通道受理之后**才算不需要动作（没送到人眼前就收走 = 丢信）。
            return verdict(bool(accepted), "accepted_notice" if accepted else None)
        if klass == "work_notice":
            return cls._work_notice_lifecycle(row, classified_notice=meta, box=box,
                                               archived=archived, reason=reason,
                                               accepted=accepted, facts=facts)
        # request：回复过 / 被归档过就终结；否则仍是待办（"没有回应就算未处理"）。
        if reason == "replied":
            return verdict(True, "replied")
        if archived:
            return verdict(True, "retracted" if reason == "retracted" else "archived")
        return verdict(False, None, needs_reply=True)

    def _refuse_unit_not_carried(self, unit):
        """The refusal that goes with `_may_accept_for`: this session does not carry `unit`."""
        return self.CoreError("unauthorized_attempt", "当前受控会话未承载请求的岗位单元",
                              en="The current trusted session does not carry the requested position unit",
                              reason_code="unit_not_carried", unit=unit)

    def _holder_boxes_for_letter(self, conn, letter_id, actor):
        """这封信投进的所有箱里，**本会话此刻能替它们记受理**的那些（只认 Core 绑定事实）。"""
        rows = conn.execute(
            "SELECT ls.box AS box FROM letter_states ls WHERE ls.letter_id=? ORDER BY ls.box",
            (letter_id,)).fetchall()
        out = []
        for r in rows:
            b = r["box"]
            if self._may_accept_for(conn, b, actor):
                out.append(b)
        return out

    def _letter_recipient_state(self, conn, actor, letter_id, unit, now_ts):
        """Select the recipient row this session may update."""
        row = conn.execute("SELECT from_actor,meta_json FROM letters WHERE letter_id=?", (letter_id,)).fetchone()
        if row is None or not self._assist_receipt_reader(conn, actor, now_ts)(row):
            raise self._letter_not_found(letter_id)
        box = actor if unit is None else unit
        sql = "SELECT * FROM letter_states WHERE letter_id=? AND box=?"
        st = conn.execute(sql, (letter_id, box)).fetchone()
        if unit is None and st is None:
            boxes = self._holder_boxes_for_letter(conn, letter_id, actor)
            if len(boxes) > 1:
                raise self.CoreError("invalid_request",
                                     "这封信同时投进多个由本会话承载的箱（%s）；请用 unit 指明本次实际投递单元"
                                     % "、".join(boxes),
                                     en="This letter landed in several boxes carried by this session (%s); "
                                        "pass unit to name the delivery unit" % ", ".join(boxes),
                                     letter_id=letter_id, field="unit")
            if boxes:
                box = boxes[0]
                st = conn.execute(sql, (letter_id, box)).fetchone()
        if unit is not None and st is None:
            raise self.CoreError("forbidden", "这封信没有投进 %r 这一箱" % (unit,),
                                 en=f"The letter was not delivered to {unit!r}", letter_id=letter_id, box=actor)
        if st is None or (unit is not None and not self._may_accept_for(conn, box, actor)):
            raise self.CoreError("forbidden", "不是该信件的收件人",
                                 en="Not a recipient of this letter", letter_id=letter_id, box=actor)
        return box, st

    @classmethod
    def _terminal_report(cls, conn, rows, *, box):
        """`letters_terminal` 的**判定本体**抽成类方法 —— 建轮/留箱检查这些
        "只有只读连接、没有 Core 实例"的调用方（`_round_core_facts`）读同一份判据，
        不再各自实现一遍"哪些算结清"。
        """
        _facts = cls._mail_facts(conn, rows, box=box)
        done, why, kind = [], {}, {}
        state, needs_reply = {}, {}
        for r in rows:
            life = cls._letter_lifecycle(r, r, facts=_facts, box=box)
            kind[r["letter_id"]] = life["letter_class"]
            state[r["letter_id"]] = r["state"]
            needs_reply[r["letter_id"]] = bool(life["needs_reply"])
            if life["terminal"]:
                done.append(r["letter_id"])
                why[r["letter_id"]] = life["terminal_reason"]
        return done, why, kind, state, needs_reply

    BODY_PAGE_CHARS, BODY_PAGE_MAX = 8000, 20000

    @classmethod
    def _body_page(cls, body, cursor, limit):
        """单封读口的正文页：短信（一页放得下、从头读）原样不动、不带分页字段；长信默认只给一页，
        `body_page.cursor` 是续读位置（正文第几个字符，从 1 起）。同一个 `cursor`/`limit` 形状
        （≥1 的整数）与 `has_more`/`cursor` 语义沿用 `r/artifact_read` 的正文视图；单位是字符而不是行，
        因为一行就能超限的长信按行翻不动，而各页首尾相接必须逐字等于已存正文。事实仍是同一份正文：
        `body_sha256`/`content_version` 不变，页只是读法，不存副本。"""
        for name, v in (("cursor", cursor), ("limit", limit)):
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 1):
                raise cls.CoreError("invalid_request", "%s 必须是 ≥1 的整数" % name,
                                    en="%s must be an integer >= 1" % name, field=name)
        start, want, n = cursor or 1, min(limit or cls.BODY_PAGE_CHARS, cls.BODY_PAGE_MAX), len(body)
        if start == 1 and n <= want:
            return {"body": body}
        if start > n:
            raise cls.CoreError("invalid_request", "起始位置 %d 超出正文末尾（共 %d 字符）" % (start, n),
                                en="Start position %d is past the end of the body (%d characters)" % (start, n), field="cursor")
        end = min(n, start - 1 + want)
        return {"body": body[start - 1:end], "body_page": {
            "start": start, "end": end, "total_chars": n, "has_more": end < n, "cursor": end + 1 if end < n else None}}

    def _letter_recipient_unit(self, conn, actor, letter_id, default_box, allowed=None):
        """Select the carried primary copy first, then cc; prefer the actor within each category."""
        rows = conn.execute("SELECT box FROM letter_states WHERE letter_id=?"
                            " AND COALESCE(category,'') IN ('','to','cc')"
                            " ORDER BY COALESCE(category='cc',0), box!=?, box",
                            (letter_id, default_box))
        return next((box for (box,) in rows if (allowed is None or box in allowed)
                     and self._may_accept_for(conn, box, actor)), default_box)

    def _inbox_waiting_count(self, conn, box):
        return sum(1 for _ in self._pending_reply_letters(conn, box))

    def _pending_reply_letters(self, conn, box, *, include_approvals=False):
        """Yield outstanding replies without reading bodies or requiring unaccepted delivery."""
        candidates = conn.execute(
            "SELECT l.letter_id,l.from_actor,l.meta_json,l.need,s.state,s.category,s.state_reason,"
            " s.accepted_at,s.content_override_json FROM letter_states s JOIN letters l USING(letter_id)"
            " WHERE s.box=? AND s.state IN ('delivered','read') AND s.category IS NOT 'cc'"
            " AND s.state_reason IS NOT 'replied'"
            " AND (s.content_override_json IS NOT NULL OR l.need<>'FYI')", (box,))
        def eligible(row):
            kind = self._system_kind(row)
            return (letter_intent(row, row) == "request" and kind not in _WORK_NOTICE_SYSTEMS
                    and (include_approvals or kind not in _APPROVAL_NOTICES))

        while rows := candidates.fetchmany(200):
            replies = [row for row in rows if eligible(row)]
            facts = self._mail_facts(conn, replies, box=box) if replies else {}
            for row in replies:
                if self._letter_lifecycle(row, row, facts=facts, box=box)["needs_reply"]:
                    yield row["letter_id"]

    def _assist_receipt_reader(self, conn, actor, now_ts):
        from lib import work_periodic
        from lib.work_once import receipt_work_refs
        from work_business import _may_read

        readable = {}

        def can_read(ref):
            if not isinstance(ref, str):
                return False
            if ref not in readable:
                readable[ref] = _may_read(
                    conn, actor, ref, lambda project: self._can_manage_project(conn, actor, project))
            return readable[ref]

        def permitted(row):
            if row["from_actor"] != self.SYSTEM_MAIL_SENDER:
                return True
            meta = letter_meta(row["meta_json"])
            if meta.get("system") in (work_periodic.TICK, work_periodic.REPORT, work_periodic.ISSUE):
                if work_periodic.supervision_notice(meta.get("fact_key")):
                    return True  # The notice carries only project-level governance information.
                return can_read(meta.get("work_ref"))
            return all(map(can_read, receipt_work_refs(conn, meta)))
        return permitted

    def letter_read(self, actor, *, letter_id=None, target=None, direction="inbox", include_archived=False, archived_only=False,
                    cursor=None, limit=None, accept_on_read=False, with_waiting_count=False, without_requests=False,
                    now_ts=None):
        """A native tool opening an inbound letter can record delivery in the same transaction."""
        self._check_actor(actor)
        if direction not in ("inbox", "sent"):
            raise self.CoreError("invalid_request", "direction 必须是 inbox 或 sent",
                                 en="direction must be inbox or sent")
        if type(archived_only) is not bool or (archived_only and (letter_id or direction != "inbox")):
            raise self.CoreError("invalid_request", "archived_only 仅适用于列出收件箱",
                                 en="archived_only is a boolean for inbox listings only", field="archived_only")
        box = actor if target is None else target
        if not isinstance(box, str) or not box.strip():
            raise self.CoreError("invalid_request", "target 必须是非空信箱名", en="target must be a non-empty mailbox name")
        box = box.strip().removeprefix("@")
        receipt = letter_read_accepts(letter_id, direction, accept_on_read, (self._pending_ctx_ctx() or {}).get("surface"))
        operator = self._request_user()
        with self._txn(read_only=not receipt) as conn:
            if letter_id and target is None and direction != "sent":
                box = self._letter_recipient_unit(conn, actor, letter_id, box)
            is_position_box = self._is_position_address(conn, box)
            if (direction != "sent" or not letter_id) and box != actor:
                can_read_position = is_position_box and (
                    self._on_duty(conn, actor, box) or self._may_accept_for(conn, box, actor))
                if (not can_read_position and actor != self._request_user()
                        and not (letter_id and self._mail_read_approved(conn, actor, box, letter_id))):
                    raise self.CoreError("forbidden", "读取他人信箱需要组织审批",
                                         en="Reading another person's mailbox requires organization approval",
                                         reason_code="organization_request_required", target=box)
            if direction == "sent":
                if letter_id:
                    recipient = box
                    row = conn.execute(
                        "SELECT l.*, s.box AS recipient_box, s.state, s.logical_address, s.category, "
                        "s.content_override_json, s.content_version, s.retracted_at "
                        "FROM letters l JOIN letter_states s ON s.letter_id=l.letter_id "
                        "WHERE l.from_actor=? AND l.letter_id=? AND s.box=? "
                        "AND (s.category IS NULL OR s.category='to') "
                        "AND s.state<>'archived' AND s.retracted_at IS NULL",
                        (actor, letter_id, recipient)).fetchone()
                    if row is None:
                        raise self.CoreError("not_found", "没有这封本人发出的普通主送信",
                                             en="No such ordinary main-recipient letter sent by this actor",
                                             letter_id=letter_id)
                    c = self._letter_content(row, row)
                    return {"ok": True, "box": recipient, "state": row["state"], "letter": {
                        "letter_id": row["letter_id"], "from": row["from_actor"],
                        "created_at": row["created_at"], "subject": c["subject"], "need": c["need"],
                        **self._body_page(c["body"], cursor, limit), "body_sha256": c["body_sha256"],
                        "content_version": c["content_version"], "category": row["category"] or "to",
                        "logical_address": row["logical_address"],
                        **self._reply_header(row["meta_json"], recipient),
                        "system": False}}
                rows = conn.execute(
                    "SELECT l.*, s.box AS recipient_box, s.state, s.logical_address, s.category, "
                    "s.content_override_json, s.content_version, s.retracted_at "
                    "FROM letters l JOIN letter_states s ON s.letter_id=l.letter_id "
                    "WHERE l.from_actor=? AND (s.category IS NULL OR s.category='to') "
                    "AND s.state<>'archived' AND s.retracted_at IS NULL "
                    "ORDER BY l.created_at DESC, l.rowid DESC, s.box", (box,)).fetchall()
                out = []
                for r in rows:
                    c = self._letter_content(r, r)
                    out.append({"letter_id": r["letter_id"], "to": r["recipient_box"],
                                "from": r["from_actor"], "created_at": r["created_at"],
                                "subject": c["subject"], "need": c["need"], "body": c["body"],
                                "body_sha256": c["body_sha256"], "content_version": c["content_version"],
                                "state": r["state"], "category": r["category"] or "to",
                                "logical_address": r["logical_address"],
                                **self._reply_header(r["meta_json"], r["recipient_box"])})
                return {"ok": True, "box": box, "direction": "sent", "count": len(out), "letters": out}
            may_read_receipt = self._assist_receipt_reader(conn, actor, now_ts)
            if letter_id:
                row = conn.execute("SELECT * FROM letters WHERE letter_id=?", (letter_id,)).fetchone()
                if row is None or not may_read_receipt(row):
                    raise self._letter_not_found(letter_id)
                st = conn.execute("SELECT * FROM letter_states WHERE letter_id=? AND box=?",
                                  (letter_id, box)).fetchone()
                if st is None:
                    raise self.CoreError("forbidden", "不是该信件的收件人", en="Not a recipient of this letter", letter_id=letter_id, box=box)
                if st["state"] == "archived" and not include_archived:
                    raise self.CoreError("not_found", "该信件在本箱已归档（默认读路径不返回）", en="This letter is archived in this box (the default read path does not return it)", letter_id=letter_id)
                facts = self._mail_facts(conn, [{**row, "state_reason": st["state_reason"]}], box=box,
                                         operator=operator)
                c = self._letter_content(row, st)
                c.update(self._request_notice_content(facts, letter_id, box, body=True))
                page = self._body_page(c["body"], cursor, limit)
                if (receipt and st["state"] == "delivered" and st["accepted_at"] is None
                        and st["category"] != "cc" and self._may_accept_for(conn, box, actor)):
                    accepted = self._record_round_letter_accept(conn, actor, box, letter_id, "direct_read", now_ts)
                    st = {**st, "accepted_at": accepted["accepted_at"], "accepted_channel": accepted["channel"]}
                _life = self._letter_lifecycle(row, st, facts=facts)
                from delivery.selection import unresolved_refs
                unresolved = letter_id in unresolved_refs(conn, box, only=(letter_id,))
                prerequisite = {}
                kind = self._system_kind(row) if not cursor else None
                if kind in ("work.assigned", "work.unblocked"):
                    meta = letter_meta(row["meta_json"])
                    if kind == "work.unblocked" and meta.get("sub_ref"):
                        from lib.work_once import prerequisite_result
                        prerequisite = prerequisite_result(self, conn, actor, box, meta, now_ts)
                    # One read is enough to start: no second call to open the Work.
                    prerequisite.update(self._work_notice_brief(conn, actor, meta.get("work_ref")))
                elif kind == "work.cycle_issue":
                    # The manager's usual next step is to pause or change the schedule: give the version it needs.
                    meta = letter_meta(row["meta_json"])
                    prerequisite = self._work_notice_brief(conn, actor, meta.get("work_ref"), version_only=True)
                return {"ok": True, "box": box, "state": st["state"], "letter": {
                    "letter_id": row["letter_id"], "from": row["from_actor"],
                    "created_at": row["created_at"], "subject": c["subject"], "need": c["need"],
                    **page, **prerequisite, "body_sha256": c["body_sha256"],
                    "content_version": c["content_version"], "category": st["category"] or "to",
                    "logical_address": st["logical_address"],
                    **self._reply_header(row["meta_json"], box),
                    **_life,
                    "delivery_unresolved": unresolved,
                    "delivery_takeover": self._delivery_takeover_fact(row, facts, box, operator, st),
                    "stopped": self._stop_alert(conn, row, facts, box, operator, actor),
                    "accepted_at": st["accepted_at"],
                    "accepted_channel": (st["accepted_channel"]
                                         if "accepted_channel" in st.keys() else None),
                    "system": row["from_actor"] == self.SYSTEM_MAIL_SENDER,
                    "system_kind": self._system_kind(row)}}
            paged = limit is not None or cursor is not None
            where = " FROM letter_states s JOIN letters l USING(letter_id) WHERE s.box=?"
            if archived_only:
                where += " AND s.state='archived'"
            elif not include_archived:
                where += " AND s.state IN ('delivered','read')"
            params = [box]
            from lib import work_periodic
            hidden = [r["letter_id"] for r in conn.execute(
                "SELECT l.letter_id,l.from_actor,l.meta_json" + where +
                " AND l.from_actor=? AND CASE WHEN json_valid(l.meta_json)"
                " THEN json_extract(l.meta_json,'$.system') END IN (?,?,?,?)",
                (box, self.SYSTEM_MAIL_SENDER, "work.once", work_periodic.TICK,
                 work_periodic.REPORT, work_periodic.ISSUE)) if not may_read_receipt(r)]
            if hidden:
                where += " AND s.letter_id NOT IN (SELECT value FROM json_each(?))"
                params.append(json.dumps(hidden))
            if without_requests:                # the App lists pending requests on a page of their own
                where += (" AND CASE WHEN json_valid(l.meta_json) THEN"
                          " coalesce(json_extract(l.meta_json,'$.system'),'') ELSE '' END NOT IN (?,?)")
                params += _APPROVAL_NOTICES
            if paged:
                if limit is not None and (type(limit) is not int or not 1 <= limit <= 200):
                    raise self.CoreError("invalid_request", "limit 须为 1..200 的整数",
                                         en="limit must be an integer 1..200", field="limit")
                limit = limit or 50
                count = conn.execute("SELECT count(*)" + where, params).fetchone()[0]
                if cursor is not None:
                    anchor = (conn.execute("SELECT l.created_at, l.rowid AS seq, l.from_actor, l.meta_json"
                                           " FROM letter_states s JOIN letters l USING(letter_id)"
                                           " WHERE s.box=? AND l.letter_id=?",
                                           (box, cursor)).fetchone() if isinstance(cursor, str) else None)
                    if anchor is None or not may_read_receipt(anchor):
                        raise self.CoreError("invalid_request", "请使用本箱列表返回的 next_cursor",
                                             en="Use this inbox's next_cursor", field="cursor")
                    where += " AND (l.created_at,l.rowid)<(?,?)"
                    params.extend((anchor["created_at"], anchor["seq"]))
            order = " ORDER BY l.created_at, l.rowid"
            if paged:
                order = " ORDER BY l.created_at DESC, l.rowid DESC LIMIT ?"
                params.append(limit + 1)
            rows = conn.execute(
                "SELECT l.letter_id, l.from_actor, l.created_at, l.subject, l.need, l.meta_json, l.body_sha256,"
                " CASE WHEN s.content_override_json IS NOT NULL THEN l.body END AS body,"
                " s.state, s.logical_address, s.category, s.content_override_json, s.content_version,"
                " s.state_reason, s.accepted_at, s.accepted_channel" + where + order, params).fetchall()
            more = paged and len(rows) > limit
            if more:
                rows.pop()
            _facts = self._mail_facts(conn, rows, box=box, operator=operator)
            from delivery.selection import unresolved_refs
            unresolved = unresolved_refs(conn, box, only=(row["letter_id"] for row in rows))
            out = []
            for r in rows:
                if r["content_override_json"]:
                    c = self._letter_content(r, r)
                else:
                    c = {**letter_fields(r, r, ("subject", "need")), "body_sha256": r["body_sha256"],
                         "content_version": r["content_version"] or 1}
                c.update(self._request_notice_content(_facts, r["letter_id"], box))
                out.append({"letter_id": r["letter_id"], "from": r["from_actor"], "created_at": r["created_at"],
                            "subject": c["subject"], "body_sha256": c["body_sha256"],
                            "content_version": c["content_version"], "state": r["state"],
                            "category": r["category"] or "to", "need": c["need"],
                            **self._reply_header(r["meta_json"], box),
                            **self._letter_lifecycle(r, r, facts=_facts, box=box),
                            "delivery_unresolved": r["letter_id"] in unresolved,
                            "delivery_takeover": self._delivery_takeover_fact(r, _facts, box, operator),
                            "stopped": self._stop_alert(conn, r, _facts, box, operator, actor),
                            # 受理事实的原始字段（通道 + 时间）：`terminal` 的判据就在它上面，
                            # 读侧要核"凭什么说送到了"时不必再问一次。
                            "accepted_at": r["accepted_at"],
                            "accepted_channel": (r["accepted_channel"]
                                                 if "accepted_channel" in r.keys() else None),
                            "system": r["from_actor"] == self.SYSTEM_MAIL_SENDER,
                            "system_kind": self._system_kind(r)})
            result = {"ok": True, "box": box, "count": count if paged else len(rows), "letters": out}
            if with_waiting_count and not archived_only:
                result["waiting_count"] = self._inbox_waiting_count(conn, box)
            if paged:
                result.update(has_more=more, next_cursor=rows[-1]["letter_id"] if more else None)
            return result

    @staticmethod
    def _system_kind(row):
        """Which of Office's own letters this is; None for anybody else's."""
        return letter_meta(row["meta_json"]).get("system") if row["from_actor"] == SYSTEM_MAIL_SENDER else None

    def _record_letter_reply(self, conn, actor, letter_id, reply_to, recipients, keep_open, now):
        """Link the sent reply; only a closing reply files and settles the answered copy."""
        if not isinstance(reply_to, str) or reply_to == letter_id:
            return {"original": "not_filed"}
        originals = conn.execute(
            "SELECT s.box, l.from_actor FROM letter_states s JOIN letters l ON l.letter_id=s.letter_id"
            " WHERE s.letter_id=? AND COALESCE(s.category,'to')='to' AND s.retracted_at IS NULL"
            " AND l.from_actor<>?", (reply_to, self.SYSTEM_MAIL_SENDER)).fetchall()
        boxes = [r["box"] for r in originals if self._may_accept_for(conn, r["box"], actor)]
        if not boxes:
            return {"original": "not_filed"}
        if actor not in boxes and len(boxes) > 1:
            raise self.CoreError("invalid_request", "请从要回复的主送岗位发信",
                                 en="Reply using the intended primary recipient position", letter_id=reply_to)
        box = self._letter_recipient_unit(conn, actor, reply_to, actor, boxes)
        if not conn.execute("SELECT 1 FROM letter_states WHERE letter_id=? AND box=?"
                            " AND COALESCE(category,'to')='to' AND retracted_at IS NULL",
                            (letter_id, originals[0]['from_actor'])).fetchone():
            return {"original": "not_filed"}
        conn.execute("UPDATE letters SET meta_json=json_set(meta_json,'$.export_headers',json(?)) WHERE letter_id=?",
                     (self.canonical_json({r["box"]: ["回复原信：" + reply_to]
                                           for r in recipients if r.get("category") != "cc"}), letter_id))
        conn.execute("UPDATE letter_states SET state=CASE WHEN ? THEN state ELSE 'archived' END,"
                     " state_reason=CASE WHEN ? THEN state_reason ELSE 'replied' END,"
                     " updated_at=? WHERE letter_id=? AND box=?",
                     (bool(keep_open), bool(keep_open), now, reply_to, box))
        return {"reply_to": reply_to, "original": "kept_open" if keep_open else "filed"}

    @staticmethod
    def _notice_work_ref(raw):
        """`meta_json` 里的 `work_ref`（读不懂/没有 ⇒ None）。只用于批量取事实，不参与判定。"""
        meta = letter_meta(raw)
        ref = meta.get("work_ref")
        if ref is None and meta.get("system") == "work.delegated":
            parts = str(meta.get("fact_key") or "").split(":")
            if len(parts) == 4 and parts[0] == "work-wait" and parts[-1] == "delegated":
                ref = parts[1]
        return ref if isinstance(ref, str) and ref else None

    @classmethod
    def _delivery_alert_work_project(cls, conn, letter_id):
        """Authoritative project_ref for a trusted Work notice, or None."""
        if not isinstance(letter_id, str) or not letter_id:
            return None
        row = conn.execute(
            "SELECT from_actor, meta_json FROM letters WHERE letter_id=?", (letter_id,)).fetchone()
        if not row:
            return None
        if cls._system_kind(row) not in (*_WORK_NOTICE_SYSTEMS, "session.continue"):
            return None
        work_ref = cls._notice_work_ref(row["meta_json"])
        if not work_ref:
            return None
        work = conn.execute("SELECT project_ref FROM work WHERE work_ref=?", (work_ref,)).fetchone()
        return work["project_ref"] if work and work["project_ref"] else None

    @classmethod
    def _is_supervision(cls, row):
        """Whether Office wrote this letter to have its reader step in for somebody else."""
        return bool(row) and cls._system_kind(row) in _SUPERVISION_NOTICES

    @classmethod
    def _is_session_alert(cls, row):
        """Whether this is one of Office's alerts about a session, which reads the same to whoever gets it."""
        return bool(row) and cls._system_kind(row) in _SESSION_ALERTS

    @classmethod
    def _supervision_subject(cls, conn, letter_id):
        """Whom one of Office's supervision letters is about. Unreceived, it is never passed on to them."""
        row = conn.execute("SELECT from_actor, meta_json FROM letters WHERE letter_id=?",
                           (letter_id,)).fetchone() if isinstance(letter_id, str) and letter_id else None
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

    _DELIVERY_ALERT_TIMEOUT = 20 * 60

    @staticmethod
    def _delivery_alert_letter_id(unit, ref, recipient):
        return "delivery-unconfirmed-" + hashlib.sha256(f"{unit}\0{ref}\0{recipient}".encode()).hexdigest()[:24]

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
    def _delivery_alert_origin(cls, row):
        """Return trusted delivery.unconfirmed metadata dict for a system supervision letter, else None."""
        if not row or row["from_actor"] != cls.SYSTEM_MAIL_SENDER:
            return None
        try:
            meta = letter_meta(row["meta_json"])
        except (TypeError, ValueError):
            return None
        if not isinstance(meta, dict) or meta.get("system") != "delivery.unconfirmed":
            return None
        alert = meta.get("delivery_alert")
        return alert if isinstance(alert, dict) else {}

    @classmethod
    def _nothing_to_chase(cls, row, *, paused=False):
        """Left unread, this letter is nobody else's concern: a notice that only has to be read.

        A paused session keeps its own mail too. Only trouble it was told about as a supervisor, or blocked Work, moves on."""
        system = cls._system_kind(row) if row else None
        if paused:
            return not cls._is_supervision(row)
        return system in _READ_ONLY_SYSTEMS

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

    @classmethod
    def _session_alert_ref(cls, conn, row):
        """The alert about a session this letter is, or passes on; None for any other letter."""
        ref = row["letter_id"]
        if alert := cls._delivery_alert_origin(row):
            ref = alert.get("ref")
            row = conn.execute("SELECT from_actor, meta_json FROM letters WHERE letter_id=?", (ref,)).fetchone()
        return ref if cls._is_session_alert(row) else None

    @classmethod
    def _session_alert_about(cls, conn, row):
        """The session an alert, or a copy passed on, is about; None for any other letter."""
        ref = cls._session_alert_ref(conn, row)
        return next(iter(cls._supervision_subject(conn, ref)), None) if ref else None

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
        from delivery.coord import supervisors
        from work_runnable import runnable_work
        undone = sorted(
            (item["action"] == "review", item["work_ref"])
            for item in runnable_work(conn, session, person=cls._request_person(conn, session))["items"]
            if reader in supervisors(cls, conn, item["project_ref"], about=(session,), operator=operator))
        return {"session": session, "works": [ref for reviewing, ref in undone if not reviewing],
                "reviews": [ref for reviewing, ref in undone if reviewing]}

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
    def _delivery_alert_operator(cls, operator=None):
        if operator is not None:
            return operator
        active = cls._active_txn_core() if hasattr(cls, "_active_txn_core") else None
        return active._request_user() if active is not None else None

    @classmethod
    def _unit_hold(cls, conn, unit):
        """Why mail wakes nobody at this address now: the position is "vacant", or every session that carries it
        is "paused" or "quota_blocked".

        None when one of them can be woken, or when a person has no session. The only place that decides it."""
        from delivery.worker import quota_state

        active = "SELECT binding_id, generation, host_session_ref FROM bindings WHERE state='active' AND revoked_at IS NULL"
        rows, position = [], cls._is_position_address(conn, unit)
        if position:
            rows = [row for row in conn.execute(active + " AND binding_id=?", (unit,)) if row["host_session_ref"]]
        if not rows:
            people = cls._live_holders(conn, unit) if position else [unit]
            if not people:
                return "vacant"
            rows = conn.execute(active + " AND actor IN (SELECT value FROM json_each(?))", (json.dumps(people),)).fetchall()
        states = [quota_state(conn, row["binding_id"], row["generation"]) for row in rows if row["host_session_ref"]]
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

    @staticmethod
    def _has_host(conn, actor):
        return conn.execute("SELECT 1 FROM bindings WHERE actor=? AND host_session_ref<>'' AND state='active'"
                            " AND revoked_at IS NULL", (actor,)).fetchone() is not None

    @classmethod
    def _delivery_manager_timed_out(cls, conn, manager, orig_unit, orig_ref, now_ts, window, *, _seen_alerts=()):
        """True when `manager`'s unaccepted supervision letter for this blocked unit reached the existing timeout."""
        from delivery.selection import _epoch, formal_refs

        rows = conn.execute(
            "SELECT l.letter_id, l.created_at,"
            " json_extract(l.meta_json,'$.delivery_alert.ref') AS alert_ref"
            " FROM letters l JOIN letter_states s ON s.letter_id=l.letter_id"
            " WHERE l.from_actor=? AND s.box=? AND s.state='delivered' AND s.accepted_at IS NULL"
            " AND json_valid(l.meta_json)"
            " AND json_extract(l.meta_json,'$.system')='delivery.unconfirmed'"
            " AND json_extract(l.meta_json,'$.delivery_alert.unit')=?"
            " AND COALESCE(json_extract(l.meta_json,'$.delivery_alert.fallback'), 0)=0",
            (cls.SYSTEM_MAIL_SENDER, manager, orig_unit)).fetchall()
        if not rows:
            return False
        seen = frozenset(_seen_alerts)
        orig_project = cls._delivery_alert_work_project(conn, orig_ref)
        threshold = float(window) + cls._DELIVERY_ALERT_TIMEOUT
        for row in rows:
            sent = _epoch(row["created_at"])
            if sent is None or float(now_ts) - sent < threshold:
                continue
            d_ref = row["alert_ref"]
            if not isinstance(d_ref, str) or not d_ref:
                continue
            if d_ref != orig_ref and cls._delivery_alert_work_project(conn, d_ref) != orig_project:
                continue
            if d_ref in formal_refs(conn, orig_unit, (d_ref,), now=now_ts, _seen_alerts=seen | {row["letter_id"]}):
                return True
        return False

    @classmethod
    def _delivery_alert_route(cls, conn, unit, now_ts=None, *, orig_ref=None, window=None, operator=None,
                              _seen_alerts=()):
        """Shared routing and deliverability rule for delivery.unconfirmed generation and re-validation."""
        now = time.time() if now_ts is None else float(now_ts)
        win = cls._delivery_alert_window(conn, window)
        op = cls._delivery_alert_operator(operator)
        project, superiors = cls._command_scope(conn, unit)
        subject = cls._supervision_subject(conn, orig_ref)
        alert = subject and cls._is_session_alert(conn.execute(
            "SELECT from_actor, meta_json FROM letters WHERE letter_id=?", (orig_ref,)).fetchone())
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
    def _mail_facts(cls, conn, rows, *, box=None, now_ts=None, operator=None, _seen_alerts=()):
        """Batch current facts for Work notices and generated alerts in this read."""
        from delivery.coord import supervisors
        from delivery.due import tool_alert_version
        from delivery.worker import quota_blocked

        now = time.time() if now_ts is None else float(now_ts)
        alert_refs, origins = set(), {}
        tools, quotas, failures, interruptions, idle, delivery_alerts = {}, {}, {}, {}, {}, {}
        monitor_routes, request_notices, dependency_routes, assist_routes = {}, {}, {}, {}
        schedule_states = {}
        review_refs, block_refs = set(), set()

        @cache
        def chain(project, about=None):
            return supervisors(cls, conn, project, about=(about,), operator=operator)

        for row in rows:
            if row["from_actor"] != cls.SYSTEM_MAIL_SENDER:
                continue
            meta = letter_meta(row["meta_json"])
            kind, fact = meta.get("system"), meta.get("fact_key")
            if kind == "work.blocked" and isinstance(meta.get("work_ref"), str):
                block_refs.add(meta["work_ref"])
            if kind == "work.review_requested" and isinstance(meta.get("work_ref"), str):
                review_refs.add(meta["work_ref"])
            if kind in ("work.digest", "work.cycle_issue") and isinstance(fact, str):
                from lib import work_periodic
                alert_refs.add(row["letter_id"])
                ref = meta.get("work_ref")
                project = ref.partition("/")[0] if isinstance(ref, str) else None
                managers = {name for name, managed in chain(project).items() if managed} if project else ()
                if kind == work_periodic.ISSUE and project:
                    if ref not in schedule_states:
                        schedule_states[ref] = work_periodic.read(conn, ref) or {}
                    state = schedule_states[ref]
                    current = ((state.get("active") or {}).get("overdue"), work_periodic._current_issue(conn, ref, state))
                    if row["letter_id"] not in current:
                        continue
                    if work_periodic.supervision_notice(fact):
                        if box is None or chain(project).get(box) is False:
                            origins[row["letter_id"]] = ""
                        continue
                if managers and (box is None or box in managers):
                    origins[row["letter_id"]] = ""
                continue
            if kind == "work.cycle" and isinstance(fact, str):
                from lib.work_periodic import read
                state = read(conn, meta["work_ref"]) if isinstance(meta.get("work_ref"), str) else None
                active = (state or {}).get("active") or {}
                alert_refs.add(row["letter_id"])
                if (fact.rsplit(":", 1)[-1] == str(active.get("cycle"))
                        and box in (None, active.get("assignee"))):
                    origins[row["letter_id"]] = ""
                continue
            if kind == "work.once" and isinstance(fact, str) and fact.startswith("work-assist-delivery:"):
                from lib.work_once import delivery_notice_current
                alert_refs.add(row["letter_id"])
                if delivery_notice_current(cls, conn, fact, box, assist_routes, now):
                    origins[row["letter_id"]] = ""
                continue
            if kind == "work.once" and isinstance(fact, str) and fact.startswith("work-dependency:"):
                from lib.work_once import failure_notice_current
                alert_refs.add(row["letter_id"])
                if failure_notice_current(cls, conn, fact, box, dependency_routes):
                    origins[row["letter_id"]] = ""
                continue
            if isinstance(kind, str) and kind in _APPROVAL_NOTICES and isinstance(fact, str):
                parts = fact.split(":", 2)
                if len(parts) == 3 and parts[0] == _APPROVAL_NOTICES[kind]:
                    rerouted = "state_reason" in row.keys() and row["state_reason"] == "request_rerouted"
                    request_notices[row["letter_id"]] = (parts[1], rerouted)
            if kind not in _INCIDENT_NOTICES:
                continue
            # Retired model-silence letters remain readable history only.
            ref = row["letter_id"]
            alert_refs.add(ref)
            if kind == "delivery.unconfirmed":
                delivery_alerts[ref] = meta.get("delivery_alert")
                continue
            route = meta.get('monitor_route')
            if isinstance(route, dict) and kind in ('tool.due', 'quota.exhausted', 'turn.failed'):
                monitor_routes[ref] = route
            if not isinstance(fact, str):
                continue
            if kind == "tool.due" and (identity := tool_alert_version(fact)):
                tools[ref] = identity
            elif kind == "quota.exhausted":
                quotas[ref] = fact
            elif kind == "turn.failed":
                failures[ref] = fact
            elif kind == "turn.interrupted":
                interruptions[ref] = fact
            elif kind == "idle.work":
                idle[ref] = fact
        facts = cls._work_notice_facts(conn, [cls._notice_work_ref(r["meta_json"]) for r in rows], review_refs)
        for ref in block_refs.intersection(facts):
            facts[ref]["block_route"] = chain(facts[ref]["project_ref"], facts[ref]["assignee"])
        runnable_by_actor = {}

        def runnable_items(actor):
            from work_runnable import runnable_work
            if actor not in runnable_by_actor:
                runnable_by_actor[actor] = runnable_work(conn, actor, person=cls._request_person(conn, actor))['items']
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
                    blocked[binding] = quota_blocked(conn, *binding)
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
            quota_fact = "('quota-'||replace(b.binding_id,'/','_')||'-'||b.generation||'-'||json_extract(s.value_json,'$.episode'))"
            rows = conn.execute(
                "SELECT " + quota_fact + ",b.host_session_ref FROM bindings b JOIN binding_state s"
                " ON s.binding_id=b.binding_id AND s.generation=b.generation AND s.key='quota'"
                " WHERE b.state='active' AND b.revoked_at IS NULL AND json_valid(s.value_json)"
                " AND json_type(s.value_json,'$.blocked')='true'"
                " AND " + quota_fact + " IN (SELECT value FROM json_each(?))", ids(quotas))
            record_origins(quotas, dict(rows))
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
            from delivery.selection import formal_refs
            seen = frozenset(_seen_alerts)
            routes = {}
            for ref, alert in delivery_alerts.items():
                if ref in seen or not isinstance(alert, dict):
                    continue
                unit, orig_ref = alert.get("unit"), alert.get("ref")
                if not isinstance(unit, str) or not unit or not isinstance(orig_ref, str) or not orig_ref:
                    continue
                if orig_ref not in formal_refs(conn, unit, (orig_ref,), now=now, _seen_alerts=seen | {ref}):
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
        facts["_derived_alerts"] = {ref: ref in origins for ref in alert_refs}
        facts["_alert_origins"] = origins
        if request_notices:
            refs = json.dumps(sorted({ref for ref, _ in request_notices.values()}))
            states = dict(conn.execute("SELECT request_ref,state FROM handover_requests"
                                       " WHERE request_ref IN (SELECT value FROM json_each(?))", (refs,)).fetchall())
            settled = {}
            for letter, (ref, rerouted) in request_notices.items():
                state = states.get(ref)
                if state == "pending" and rerouted:
                    state = "referred"
                if state in MESSAGES["en"]["request_outcomes"]:
                    settled[letter] = (ref, state)
            facts["_settled_request_notices"] = settled
        return facts

    def _request_notice_content(self, facts, letter_id, box, *, body=False):
        outcome = facts.get("_settled_request_notices", {}).get(letter_id)
        if outcome is None:
            return {}
        ref, state = outcome
        fields = {"ref": ref, "outcome": self.notice_text(box, "request_outcomes")[state]}
        content = {part: value.format(**fields) for part, value in self.notice_text(box, "request_settled").items()}
        content["body_sha256"] = hashlib.sha256(content["body"].encode("utf-8")).hexdigest()
        if not body:
            del content["body"]
        return content

    def _archive_work_notices(self, conn, work_ref, *systems, box=None,
                              include_read=True, unaccepted_only=False):
        states = "state IN ('delivered','read')" if include_read else "state='delivered'"
        unaccepted = " AND accepted_at IS NULL" if unaccepted_only else ""
        recipient = " AND box=?" if box is not None else ""
        marks = ",".join("?" for _ in systems)
        args = (self.SYSTEM_MAIL_SENDER, work_ref, *systems)
        if box is not None:
            args = (box, *args)
        conn.execute(
            "UPDATE letter_states SET state='archived',state_reason='obsolete'"
            f" WHERE {states}{unaccepted}{recipient} AND letter_id IN"
            " (SELECT letter_id FROM letters WHERE from_actor=? AND json_valid(meta_json)"
            f" AND json_extract(meta_json,'$.work_ref')=? AND json_extract(meta_json,'$.system') IN ({marks}))",
            args)

    @classmethod
    def _work_notice_facts(cls, conn, work_refs, review_refs):
        """Batch the current Work, waiting segment and effective submission facts used in mail."""
        refs = [r for r in {str(x) for x in (work_refs or ()) if x}]
        out = {}
        if not refs:
            return out
        from lib.work_periodic import PREFIX
        for chunk in _chunks(refs, size=500):                # SQLite 变量上限内分批
            q = ("SELECT work_ref, project_ref, state, assignee_ref, reviewer_ref, waiting_json,"
                 " EXISTS (SELECT 1 FROM meta WHERE k=?||work_ref) AS periodic,"
                 " CASE WHEN json_valid(waiting_json) THEN json_extract(waiting_json,'$.key') END AS wait_key"
                 " FROM work WHERE work_ref IN (%s)" % ",".join("?" * len(chunk)))
            open_deps = _open_dependencies(conn, chunk)
            for r in conn.execute(q, (PREFIX, *chunk)).fetchall():
                out[r["work_ref"]] = {"state": r["state"], "project_ref": r["project_ref"], "assignee": r["assignee_ref"],
                                      "reviewer": r["reviewer_ref"], "sub": None, "periodic": r["periodic"],
                                      "waiting": bool(r["waiting_json"]), "wait_key": r["wait_key"],
                                      "dependency_open": bool(open_deps.get(r["work_ref"]))}
        if review_refs:
            pending = [ref for ref in review_refs if ref in out and out[ref]["state"] == WORK_SUBMITTED]
            current = current_submissions(conn, pending)
            reviewers = {out[ref]["reviewer"] for ref in current if out[ref]["reviewer"]}
            people = responsible_people(conn, sorted(reviewers))
            facts = submitter_facts(
                conn, [(ref, sub["sub_ref"], sub["submitted_by"]) for ref, sub in current.items()])
            for ref, sub in current.items():
                reviewer = out[ref]["reviewer"]
                out[ref]["sub"] = sub["sub_ref"]
                own = submitter_state(facts.get((ref, sub["sub_ref"])),
                                      sub["submitted_by"], people.get(reviewer))
                out[ref]["review_unavailable"] = not can_review_submission(out[ref]["state"], sub, own)
        return out

    @classmethod
    def _work_notice_lifecycle(cls, row, *, classified_notice, box=None, archived, reason,
                               accepted, facts=None):
        """Decide whether a Work notice still needs delivery or action."""
        def verdict(terminal, terminal_reason=None):
            return {"letter_class": "work_notice", "terminal": terminal,
                    "terminal_reason": terminal_reason, "needs_reply": False,
                    "accepted": accepted}

        click = classified_notice if isinstance(classified_notice, dict) else {}
        system = click.get("system") or ""
        notice = system.removeprefix("work.")
        if archived and reason == "obsolete":
            return verdict(True, "work_obsolete")
        work_ref = cls._notice_work_ref(row["meta_json"])
        f = (facts or {}).get(work_ref) or {}
        if system == "work.delegated":
            wait_key = str(click.get("fact_key") or "").partition(":delegated")[0]
            if not f or f.get("state") != cls.WORK_ACTIVE or f.get("assignee") != box or f.get("wait_key") != wait_key:
                return verdict(True, "work_obsolete")
        if notice in _READ_ONLY_NOTICES:
            if (notice == "unassigned" and f.get("assignee") == box
                    or notice == "review_unassigned" and f.get("state") == "Submitted" and f.get("reviewer") == box):
                return verdict(True, "work_obsolete")
            if archived:
                return verdict(True, "archived")
            return verdict(bool(accepted), "accepted_notice" if accepted else None)
        if f:
            state, assignee = f.get("state"), f.get("assignee")
            if state in (cls.WORK_DONE, cls.WORK_CANCELLED) or notice in ("assigned", "unblocked") and f.get("periodic"):
                return verdict(True, "work_obsolete")
            if system == "work.blocked":
                from delivery.coord import answers_for, block_key
                route = f.get("block_route")
                if state != cls.WORK_ACTIVE or f["wait_key"] != block_key(click.get("fact_key")):
                    return verdict(True, "work_obsolete")
                if route is not None and box and not answers_for(route, box, click.get("fact_key")):
                    return verdict(True, "work_obsolete")
            if notice in ASSIGNEE_NOTICE_EVENTS:
                if (not assignee_ready(state, f.get("waiting"), f.get("dependency_open"))
                        or isinstance(assignee, str) and box and assignee != box):
                    return verdict(True, "work_obsolete")
            if notice == "review_requested":
                want = click.get("sub_ref")
                current = f.get("sub")
                if (state != WORK_SUBMITTED or f.get("reviewer") != box or f.get("review_unavailable")
                        or not current or want and want != current):
                    return verdict(True, "work_obsolete")
        return verdict(False)

    def _delivery_takeover_guard(self, conn, actor, letter_id, now_ts=None):
        """Only the operator's own, current, unaccepted fallback alert may be taken over.

        This is intentionally narrower than `letter.accept`: the App button is not a second
        acceptance channel for ordinary mail, another person's box, or a supervisor alert whose
        original letter has already been accepted/retracted or whose managers are deliverable again.
        """
        operator = self._request_user()
        if actor != operator:
            raise self.CoreError("forbidden", "只有当前操作者可以接手投递监督告警",
                                 en="Only the current operator can take over a delivery supervision alert",
                                 reason_code="operator_required")
        row = conn.execute(
            "SELECT l.*, s.box, s.state, s.accepted_at, s.accepted_channel, s.retracted_at"
            " FROM letters l JOIN letter_states s USING(letter_id)"
            " WHERE l.letter_id=? AND s.box=?", (letter_id, actor)).fetchone()
        if row is None:
            raise self.CoreError("not_found", "没有这封本人信箱里的信",
                                 en="No such letter in your own mailbox", letter_id=letter_id)
        # 不在这里重写原信/路由判据：读端与写端共用同一份 _mail_facts + _delivery_takeover_fact。
        # 这样 Work 取消后旧卡片（读端已 terminal=alert_obsolete）不会在写端漏过。
        facts = self._mail_facts(conn, [row], box=actor, now_ts=now_ts, operator=operator)
        if not self._delivery_takeover_fact(row, facts, actor, operator, row):
            alert = self._delivery_alert_origin(row)
            if not alert or alert.get("fallback") is not True:
                raise self.CoreError("conflict", "这封信不是投递监督兜底告警，不能接手",
                                     en="This letter is not a delivery supervision fallback alert",
                                     reason_code="not_delivery_takeover", letter_id=letter_id)
            raise self.CoreError("conflict", "这封告警已经不再等待接手",
                                 en="This alert is no longer waiting for takeover",
                                 reason_code="stale_delivery_alert", letter_id=letter_id)
        return row

    def delivery_takeover(self, actor, *, letter_id, act_key, now_ts=None):
        """Boss takes over a current unaccepted fallback supervision alert.

        The App cannot name a channel or a unit: this entry fixes the acceptance channel and uses
        the existing `letter.accept` ledger/`accepted_at` fact. A replay with the same act_key
        returns the first receipt even after the alert no longer qualifies.
        """
        self._check_actor(actor)
        params = {"letter_id": letter_id, "channel": "app_boss_takeover", "unit": None}
        with self._txn() as conn:
            replay, digest = self.storage.action_replay(conn, actor, "letter.accept", act_key, params)
            if replay is not None:
                return replay
            row = self._delivery_takeover_guard(conn, actor, letter_id, now_ts)
            result = self._write_letter_accept(conn, actor, row["box"], letter_id, row,
                                               "app_boss_takeover", now_ts)
            self.storage.record_action(conn, actor, "letter.accept", act_key, digest, result, now_ts)
            return result

    def letter_accept(self, actor, *, letter_id, channel, act_key, unit=None, now_ts=None):
        """Record the first delivery receipt for an exact current recipient, with replay."""
        self._check_actor(actor)
        if not isinstance(channel, str) or not channel.strip() or "\n" in channel:
            raise self.CoreError("invalid_request", "channel 必须是非空单行字符串",
                                 en="channel must be a non-empty single-line string")
        channel = channel.strip()[:64]
        if unit is not None and (not isinstance(unit, str) or not unit):
            raise self.CoreError("invalid_request",
                                 "unit 显式给了就必须是非空字符串",
                                 en="unit, when given, must be a non-empty string", field="unit")
        # 幂等参数包含 unit：同一 act_key 不能给不同单元表态。
        params = {"letter_id": letter_id, "channel": channel, "unit": unit}
        with self._txn() as conn:
            replay, digest = self.storage.action_replay(conn, actor, "letter.accept", act_key, params)
            if replay is not None:
                return replay
            box, st = self._letter_recipient_state(conn, actor, letter_id, unit, now_ts)
            result = self._write_letter_accept(conn, actor, box, letter_id, st, channel, now_ts)
            self.storage.record_action(conn, actor, "letter.accept", act_key, digest, result, now_ts)
            return result

    def _write_letter_accept(self, conn, actor, box, letter_id, state, channel, now_ts):
        now = self._now(now_ts)
        already = state["accepted_at"] is not None
        if not already:
            conn.execute("UPDATE letter_states SET accepted_at=?, accepted_channel=? "
                         "WHERE letter_id=? AND box=?", (now, channel, letter_id, box))
        result = {"ok": True, "letter_id": letter_id, "box": box,
                  "accepted_at": state["accepted_at"] if already else now,
                  "channel": state["accepted_channel"] if already else channel,
                  "already_accepted": already, "acted_at": now}
        if box != actor:
            result["accepted_for_holder"] = box
        return result

    def _carried_position_units(self, conn, binding_id):
        rows = conn.execute(
            "SELECT target.binding_id FROM bindings target"
            " JOIN bindings me ON me.binding_id = ?"
            " WHERE target.actor = target.binding_id"
            " AND target.state = 'active' AND target.revoked_at IS NULL"
            " AND me.state = 'active' AND me.revoked_at IS NULL"
            " AND me.host_session_ref <> ''"
            " AND target.host_session_ref = me.host_session_ref"
            " ORDER BY target.binding_id", (binding_id,)).fetchall()
        return [row[0] for row in rows if self._position_exists(conn, row[0])]

    def _may_accept_for(self, conn, box, actor):
        binding_id = (self._pending_ctx_ctx() or {}).get("binding_id")
        return box == actor or box in self._carried_position_units(conn, binding_id)

    def _letter_mutation_target(self, conn, actor, letter_id, box, content_version):
        """改撤的同一组业务判据（发信人本人 · 普通直发 · 主送项 · 未被读/归档/撤回 · 版本相符）。"""
        row = conn.execute("SELECT * FROM letters WHERE letter_id=?", (letter_id,)).fetchone()
        st = conn.execute("SELECT * FROM letter_states WHERE letter_id=? AND box=?",
                          (letter_id, box)).fetchone() if row is not None else None
        if row is None or st is None:
            raise self.CoreError("not_found", "没有这封信（或它不在该收件箱）", en="No such letter (or it is not in that inbox)", letter_id=letter_id, box=box)
        if row["from_actor"] != actor:
            raise self.CoreError("forbidden", "只能改撤自己发出的信", en="You can only revise or retract letters you sent", reason_code="not_sender",
                                 letter_id=letter_id)
        if (st["category"] or "to") != "to":
            raise self.CoreError("conflict", "抄送副本保留发出时的内容，不能单独改撤", en="A cc copy keeps the content it was sent with and cannot be revised or retracted on its own", reason_code="cc_copy",
                                 letter_id=letter_id, box=box)
        if st["retracted_at"] is not None:
            raise self.CoreError("conflict", "这封信已撤回", en="This letter has already been retracted", reason_code="retracted", letter_id=letter_id)
        if st["state"] != "delivered":
            raise self.CoreError("conflict", "收件方已归档（或这封信已不在待投状态：%s），不能再改撤；要更正请另发一封更正信" % st["state"],
                                 en="The recipient has archived it (or it is no longer in a deliverable state: %s), so it can no longer be revised or retracted. Send a correction letter instead" % st["state"],
                                 reason_code="already_received", letter_id=letter_id, state=st["state"])
        if st["accepted_at"] is not None or conn.execute(
                "SELECT 1 FROM round_ref WHERE box=? AND ref=? AND ref_state='active'", (box, letter_id)).fetchone():
            raise self.CoreError("conflict", "此信正在投递或已受理，更正请另发一封信",
                                 en="Delivery is in progress or accepted. Send a correction as a separate letter.",
                                 reason_code="delivery_started", letter_id=letter_id, box=box)
        cur = st["content_version"] or 1
        if content_version is not None and content_version != cur:
            raise self.CoreError("conflict", "内容版本已变，请重新查看", en="The content version changed; look again", reason_code="stale_version",
                                 letter_id=letter_id, current_version=cur)
        return row, st
    def letter_revise(self, actor, *, letter_id, box, act_key, subject=None, need=None, body=None,
                      content_version=None, now_ts=None):
        """C07 改信：只换这一箱主送项的 subject/need/body（原文与抄送不变），content_version+1。"""
        self._check_actor(actor)
        fields = {"subject": subject, "need": need, "body": body}
        given = {k: v for k, v in fields.items() if v is not None}
        if not given:
            raise self.CoreError("invalid_request", "至少要改 subject / need / body 之一", en="Change at least one of subject / need / body")
        for k, v in given.items():
            if not isinstance(v, str) or (k != "body" and "\n" in v):
                raise self.CoreError("invalid_request", f"{k} 必须是{'' if k == 'body' else '单行'}字符串", en=f"{k} must be a {'' if k == 'body' else 'single-line '}string")
        if "body" in given and not given["body"]:
            raise self.CoreError("invalid_request", "body 不能为空", en="body cannot be empty")
        params = {"letter_id": letter_id, "box": box, "content_version": content_version,
                  "fields": {k: hashlib.sha256(v.encode("utf-8")).hexdigest() for k, v in given.items()}}
        with self._txn() as conn:
            replay, digest = self.storage.action_replay(conn, actor, "letter.revise", act_key, params)
            if replay is not None:
                return replay
            row, st = self._letter_mutation_target(conn, actor, letter_id, box, content_version)
            try:
                ov = json.loads(st["content_override_json"] or "{}")
            except ValueError:
                ov = {}
            ov.update(given)
            if "need" in given:
                sent = letter_intent(row, row)
                ov["intent"] = ("fyi" if informational_need(need) else "request" if sent == "fyi" else sent)
            now = self._now(now_ts)
            ver = (st["content_version"] or 1) + 1
            conn.execute("UPDATE letter_states SET content_override_json=?, content_version=?, updated_at=?"
                         " WHERE letter_id=? AND box=?", (self.canonical_json(ov), ver, now, letter_id, box))
            st2 = conn.execute("SELECT * FROM letter_states WHERE letter_id=? AND box=?",
                               (letter_id, box)).fetchone()
            c = self._letter_content(row, st2)
            from delivery import due
            at = due.now() if now_ts is None else now_ts
            unit = st["logical_address"] or box
            if letter_intent(row, st2) != "fyi":
                self._arm_batch_due(conn, [{"box": box, "logical_address": unit}], touched=[box], now_ts=at)
            else:
                due.push_back(conn, "batch", unit, at)
            result = {"ok": True, "letter_id": letter_id, "box": box, "changed": sorted(given),
                      "content_version": ver, "subject": c["subject"], "need": c["need"], "body": c["body"],
                      "cc_boxes": [r["box"] for r in conn.execute(
                          "SELECT box FROM letter_states WHERE letter_id=? AND category='cc' ORDER BY box",
                          (letter_id,))], "acted_at": now}
            self.storage.record_action(conn, actor, "letter.revise", act_key, digest, result, now_ts)
            return result
    def letter_retract(self, actor, *, letter_id, box, act_key, content_version=None, now_ts=None):
        """C07 撤回：只把这一箱的主送项标为撤回并退出待投（state=archived, reason=retracted）；不删原文。"""
        self._check_actor(actor)
        params = {"letter_id": letter_id, "box": box, "content_version": content_version}
        with self._txn() as conn:
            replay, digest = self.storage.action_replay(conn, actor, "letter.retract", act_key, params)
            if replay is not None:
                return replay
            self._letter_mutation_target(conn, actor, letter_id, box, content_version)
            now = self._now(now_ts)
            conn.execute("UPDATE letter_states SET state='archived', state_reason='retracted', retracted_at=?,"
                         " updated_at=? WHERE letter_id=? AND box=?", (now, now, letter_id, box))
            result = {"ok": True, "letter_id": letter_id, "box": box, "retracted_at": now,
                      "cc_boxes": [r["box"] for r in conn.execute(
                          "SELECT box FROM letter_states WHERE letter_id=? AND category='cc' ORDER BY box",
                          (letter_id,))], "acted_at": now}
            self.storage.record_action(conn, actor, "letter.retract", act_key, digest, result, now_ts)
            return result
    def letter_archive(self, actor, *, letter_id, act_key, unit=None, now_ts=None):
        """归档 = 该箱的状态迁移（不删行、不删正文）；重放幂等。"""
        self._check_actor(actor)
        params = {"letter_id": letter_id}
        if unit is not None:
            if not isinstance(unit, str) or not (unit := unit.strip().removeprefix("@")):
                raise self.CoreError("invalid_request", "unit 要填收件信箱", en="unit must name a recipient mailbox", field="unit")
            params["unit"] = unit
        with self._txn() as conn:
            replay, digest = self.storage.action_replay(conn, actor, "letter.archive", act_key, params)
            if replay is not None:
                return replay
            box, st = self._letter_recipient_state(conn, actor, letter_id, unit, now_ts)
            now = self._now(now_ts)
            already = (st["state"] == "archived")
            if not already:
                conn.execute("UPDATE letter_states SET state='archived', updated_at=?"
                             " WHERE letter_id=? AND box=?", (now, letter_id, box))
            result = {"ok": True, "letter_id": letter_id, "box": box, "state": "archived",
                      "already_archived": already, "acted_at": now}
            self.storage.record_action(conn, actor, "letter.archive", act_key, digest, result, now_ts)
            return result

    def letter_archive_completed(self, actor, *, target=None, act_key, now_ts=None):
        """Archive settled copies in one inbox, using the same lifecycle as the read side."""
        from delivery.selection import unresolved_refs

        self._check_actor(actor)
        box = actor if target is None else target
        if not isinstance(box, str) or not (box := box.strip().removeprefix("@")):
            raise self.CoreError("invalid_request", "请填写收件箱地址", en="Specify a mailbox address", field="target")
        params, op = {"target": box}, "letter.archive_completed"
        with self._txn() as conn:
            if actor != self._request_user() and not self._may_accept_for(conn, box, actor):
                raise self._refuse_unit_not_carried(box)
            replay, digest = self.storage.action_replay(conn, actor, op, act_key, params)
            if replay is not None:
                return replay
            rows = conn.execute(
                "SELECT l.letter_id, l.from_actor, l.meta_json, l.need, s.state, s.category, "
                "s.content_override_json, s.state_reason, s.accepted_at FROM letter_states s"
                " JOIN letters l USING(letter_id) WHERE s.box=? AND s.state='delivered'", (box,)).fetchall()
            may_read_receipt = self._assist_receipt_reader(conn, actor, now_ts)
            rows = [row for row in rows if may_read_receipt(row)]
            completed, _, kind_map, _, _ = self._terminal_report(conn, rows, box=box)
            pending = unresolved_refs(conn, box)
            # The Boss is a human operator with no AI carrier surface, so notice/receipt
            # copies never get accepted_at. Only in the human operator's own box, archive
            # those no-action copies too; AI boxes keep the accepted_at protection.
            selected = list(completed)
            if box == self._request_user():
                selected.extend(ref for ref, klass in kind_map.items()
                                if klass in self.NO_ACTION_CLASSES)
            archived = [ref for ref in dict.fromkeys(selected) if ref not in pending]
            now = self._now(now_ts)
            conn.executemany("UPDATE letter_states SET state='archived', updated_at=? WHERE box=? AND letter_id=?",
                             ((now, box, ref) for ref in archived))
            result = {"ok": True, "box": box, "archived_count": len(archived)}
            self.storage.record_action(conn, actor, op, act_key, digest, result, now_ts)
            return result
