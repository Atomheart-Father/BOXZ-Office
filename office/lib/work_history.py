"""Work 的完整履历：事件流水、已决定的审核轮次、材料与关系的每一次变化。"""
import json

from bisect import bisect_left

from work_result import _chunks, change_set_of, round_result

#: 事件 op → 履历里的一句话（不解析 payload 的措辞，只按 op 选词）。
#: 词表以外的一律 `work.event`：宁可少描述一句，也不为未知 op 编一个说法。
EVENT_ZH = {
    "work.create": "创建并指派 Work",
    "work.start": "开始 Work",
    "work.again": "再来一轮",
    "work.assign": "改派",
    "work.reviewer": "改审核安排",
    "work.edit": "改约定",
    "work.place": "改挂到别处",
    "work.references": "补材料",
    "work.wait": "写等待说明",
    "work.continue": "解除等待",
    "work.cancel": "取消",
    "work.publish": "交付",
    "work.schedule": "改定时设置",
    "work.cycle_failed": "这一轮没做成",
    "work.submit": "交付",
    "work.withdraw": "撤回提交",
    "work.review": "审核决定",
}
EVENT_EN = {
    "work.create": "created and assigned this Work",
    "work.start": "started this Work",
    "work.again": "started another round",
    "work.assign": "reassigned",
    "work.reviewer": "changed the review arrangement",
    "work.edit": "edited the goal",
    "work.place": "changed which big Work this is for",
    "work.references": "added material",
    "work.wait": "declared a wait",
    "work.continue": "cleared the wait",
    "work.cancel": "cancelled",
    "work.publish": "delivered",
    "work.schedule": "changed when it repeats",
    "work.cycle_failed": "this round could not be done",
    "work.submit": "delivered",
    "work.withdraw": "withdrew a submission",
    "work.review": "decided a submission",
}


def _payload(raw):
    """事件 payload → dict。读不懂就是空 dict（一条坏行不该让整段履历失败）。"""
    try:
        got = json.loads(raw or "{}")
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


#: What a change to the schedule was, where it is not new settings.
SCHEDULE = {"paused": ("暂停定时", "paused its schedule"), "until": ("定时停到 {until}", "paused its schedule until {until}"), "resumed": ("恢复定时", "resumed its schedule"),
            "skip_round": ("不要第 {round} 轮了，等下一次", "dropped round {round} until the next time"),
            "close_cycle": ("结束没交的第 {round} 轮", "closed round {round} without a submission"),
            "stopped": ("不再重复", "no longer repeats"),
            "opened": ("到点，开始第 {round} 轮", "round {round} started on time"),
            "planned": ("排好第 {round} 轮", "round {round} is next")}


def events(conn, work_ref, *, loc="zh", may_read=None):
    """这件 Work 的每一次受控动作，按发生顺序。

    每一步给：序号、时刻、谁、op、一句话、以及那一步真正指向的东西（`ref` / `review_ref`）。
    **原文不动**：`payload` 只给这一次的字段名，不给整段 JSON（要原文去 `work.events`，
    那是它自己的受控读口）。少给一份副本，就少一处会漂的说法。
    """
    words = EVENT_ZH if loc == "zh" else EVENT_EN
    clock = {key: pair[loc != "zh"] for key, pair in SCHEDULE.items()}
    out = []
    for e in conn.execute("SELECT seq, op, payload_json, version_after, epoch_after, actor, acted_at"
                          " FROM work_events WHERE work_ref=? ORDER BY seq", (work_ref,)).fetchall():
        p = _payload(e["payload_json"])
        op = e["op"]
        step = {"seq": e["seq"], "at": e["acted_at"], "who": e["actor"], "op": op,
                "what": words.get(op, words.get("work.event", op)),
                "version_after": e["version_after"]}
        if op == "work.create":
            if p.get("state") == "Planned":
                step["what"] = "登记计划" if loc == "zh" else "recorded a plan"
            step["assignee"] = p.get("assignee")
            step["reviewer"] = p.get("reviewer")
        elif op == "work.again":
            step["round"], step["ask"] = p.get("round"), p.get("ask")
            if p.get("scheduled"):
                step["what"] = clock["planned"].format(round=p["round"])
            if p.get("to"):
                step["to"] = p["to"]
            if "reviewer" in p:
                step["reviewer"] = p["reviewer"] or "none"
        elif op == "work.assign":
            step["from"], step["to"] = p.get("from"), p.get("to")
            if p.get("scope"):
                step["scope"] = p["scope"]
        elif op == "work.reviewer":
            # `to` 为空且 `mode == "none"` 是**取消审核**，不是"换成空"——同一个 op 两种语义，
            # 判据只用 Core 自己记的字段。
            step["mode"] = p.get("mode")
            if p.get("mode") == "none":
                step["what"] = "取消审核" if loc == "zh" else "removed the reviewer"
            else:
                step["to"] = p.get("to")
        elif op in ("work.publish", "work.submit", "work.withdraw"):
            step["sub_ref"] = p.get("sub_ref")
            if p.get("final"):
                step["final"] = True
            if p.get("replaces"):
                step["replaces"] = p["replaces"]
            if p.get("completion_basis"):
                step["completion_basis"] = p["completion_basis"]
        elif op == "work.review":
            step["sub_ref"] = p.get("sub_ref")
            step["decision"] = p.get("decision")
            step["reason"] = p.get("reason") or ""
            if p.get("evidence"):
                step["evidence"] = p["evidence"]
        elif op in ("work.wait", "work.continue"):
            step["waiting"] = p.get("waiting")
            if awaited := [ref for ref in p.get("waits_for") or () if may_read is None or may_read(ref)]:
                step["waiting"] = {"on": "、".join(awaited)}
        elif op == "work.place" and p.get("parent_work_ref") and (may_read is None or may_read(p["parent_work_ref"])):
            step["to"] = p["parent_work_ref"]
        elif op == "work.references":
            step["added"] = p.get("added") or []
            step["removed"] = p.get("removed") or []
        elif op == "work.cancel":
            step["reason"] = p.get("reason") or ""
            if p.get("round"):
                step["round"] = p["round"]
                step["what"] = clock["stopped"] if p.get("stopped") else (
                    f"取消第 {p['round']} 轮" if loc == "zh" else f"called off round {p['round']}")
        elif op == "work.start" and p.get("scheduled"):
            step["round"], step["what"] = p["round"], clock["opened"].format(round=p["round"])
        elif op == "work.schedule":
            change = p.get("recurrence") or {}
            number = change.get("close_cycle") or e["epoch_after"]
            for key, said in (("paused", "until" if "until" in change else "paused" if change.get("paused") else "resumed"),
                              ("skip_round", "skip_round"), ("stop", "stopped"), ("close_cycle", "close_cycle")):
                if key in change:
                    step.update(round=number, what=clock[said].format(round=number, until=change.get("until")))
        elif op == "work.cycle_failed":
            step["round"], step["reason"] = p.get("round") or p.get("cycle"), p.get("reason")
        out.append(step)
    return out


def review_view(r):
    """一次审核轮次的形状 —— **只有这一处**（履历里的轮次与 `work.get` 的退回意见共用）。"""
    return {"review_ref": r["review_ref"], "sub_ref": r["sub_ref"], "decision": r["decision"],
            "reviewer": r["reviewer_ref"], "decided_at": r["decided_at"],
            "reason": r["reason"] or ""}


def review_rounds(conn, work_ref):
    """已作出的审核轮次：每一份提交被怎么判的（可以为空 = 还没审过）。

    `state` 三态分开说：`accepted` / `returned` / `pending`（交上去了还没判）。免审的 Work
    没有轮次，这是"免审"而不是"尚未审核"—— 由调用方按 `review_mode` 区分，不在这里猜。
    """
    rounds = []
    for r in conn.execute("SELECT * FROM reviews WHERE work_ref=? ORDER BY rowid",
                          (work_ref,)).fetchall():
        rounds.append(dict(review_view(r), evidence=_evidence(r)))
    decided = {round_["sub_ref"] for round_ in rounds}
    pending = [s["sub_ref"] for s in conn.execute(
        "SELECT sub_ref FROM subs WHERE work_ref=? AND state='effective' ORDER BY seq",
        (work_ref,)).fetchall() if s["sub_ref"] not in decided]
    return {"rounds": rounds, "pending": pending,
            "count": len(rounds), "has_pending": bool(pending)}


def _evidence(r):
    """审核依据：是不是存在这一列、有没有内容，都照实给。"""
    try:
        raw = r["evidence_json"]
    except (IndexError, KeyError):
        return []
    if not raw:
        return []
    try:
        got = json.loads(raw)
    except ValueError:
        return []
    return got if isinstance(got, list) else []


def material_changes(conn, work_ref, *, live_only=False):
    """材料引用的现役与被撤下的两列；`live_only=True` 由 SQL 只取未撤的（默认读走这条）。"""
    sql = ("SELECT * FROM inputs WHERE work_ref=?" + (" AND removed_at IS NULL" if live_only else "")
           + " ORDER BY seq")
    live, removed = [], []
    for i in conn.execute(sql, (work_ref,)).fetchall():
        item = {"seq": i["seq"], "resource": i["ref"], "kind": i["kind"],
                "version": i["exact_version"] or None, "sub": i["sub_ref"],
                "note": i["note"] or "", "recorded_by": i["recorded_by"],
                "recorded_at": i["acted_at"]}
        if i["removed_at"]:
            item["removed_at"] = i["removed_at"]
        (removed if i["removed_at"] else live).append(item)
    return {"live": live, "removed": removed}


def _relation_item(r, *, toward=False):
    """一条关系的形状 —— **只有这一处**；`toward` 是"谁指向我"那一向。"""
    item = {"relation_id": r["id"], "work": r["work_ref"] if toward else r["target_work_ref"],
            "relation": r["relation"]}
    if not toward:
        item["note"] = r["note"] or ""
    if r["removed_at"]:
        item["removed_at"] = r["removed_at"]
    return item


def relation_changes(conn, work_ref, *, live_only=False, reverse=True, may_read=None):
    """关系的两向（撤掉的靠 `removed_at` 辨认）；单件入口复用批量实现。"""
    return relation_changes_many(conn, [work_ref], live_only=live_only,
                                 reverse=reverse, may_read=may_read)[work_ref]


def relation_changes_many(conn, work_refs, *, live_only=False, reverse=True, may_read=None):
    """按当前页批量取关系；两个方向仍共用调用方给出的同一读权判据。"""
    refs = list(dict.fromkeys(work_refs))
    result = {ref: {"mine": [], "toward_me": [], "mine_complete": True,
                     "toward_me_complete": True} for ref in refs}
    if not refs:
        return result
    readable = {}

    def allowed(ref):
        if may_read is None:
            return True
        if ref not in readable:
            readable[ref] = bool(may_read(ref))
        return readable[ref]

    cond = " AND removed_at IS NULL" if live_only else ""
    for chunk in _chunks(refs):
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
                "SELECT * FROM work_relations WHERE work_ref IN (" + marks + ")" + cond + " ORDER BY id",
                chunk).fetchall():
            if allowed(row["target_work_ref"]):
                result[row["work_ref"]]["mine"].append(_relation_item(row))
            else:
                result[row["work_ref"]]["mine_complete"] = False
        if reverse:
            for row in conn.execute(
                    "SELECT * FROM work_relations WHERE target_work_ref IN (" + marks + ")" + cond
                    + " ORDER BY id", chunk).fetchall():
                if allowed(row["work_ref"]):
                    result[row["target_work_ref"]]["toward_me"].append(_relation_item(row, toward=True))
                else:
                    result[row["target_work_ref"]]["toward_me_complete"] = False
    return result


SPLIT_CACHE_INPUT = frozenset({"claude", "dsh", "opencode", "pi", "agy"})
USAGE_KEYS = ("in", "out", "cache")


class UsageSum:
    """SQLite 分组与 Work 履历共用同一计数规则，缺失格不当作 0。"""

    def __init__(self):
        self.events = self.estimated_events = 0
        self.tokens = dict.fromkeys(USAGE_KEYS, 0)
        self.missing = dict.fromkeys(USAGE_KEYS, 0)

    def step(self, harness, attribution, token_in, token_out, cache):
        self.events += 1
        self.estimated_events += attribution == "estimated"
        if token_in is not None and harness in SPLIT_CACHE_INPUT:
            token_in += cache or 0
        for key, value in zip(USAGE_KEYS, (token_in, token_out, cache)):
            if value is None:
                self.missing[key] += 1
            else:
                self.tokens[key] += value

    def result(self):
        return {"events": self.events, "estimated_events": self.estimated_events,
                "tokens": {k: self.tokens[k] if self.events and not self.missing[k] else None for k in USAGE_KEYS}}

    def finalize(self):
        return json.dumps({**self.result(), "missing": self.missing})


def combine_usage(groups):
    return {"events": sum(g["events"] for g in groups),
            "estimated_events": sum(g["estimated_events"] for g in groups),
            "tokens": {k: sum(g["tokens"][k] for g in groups)
                       if groups and all(g["tokens"][k] is not None for g in groups) else None for k in USAGE_KEYS}}


# How a temporary worker's own delivery is keyed, though it is written in its manager's name.
WORKER_DELIVERY = "assistant-publish-"


def attribute_usage(conn, actor=None, since=""):
    """Estimate the Work behind calls that carry no receipt.

    A delivery, wait or review claims its author's calls back to the previous step of that Work. When spells
    overlap, the one that ended first claims the call. A temporary worker reports its own usage, so a delivery
    in its manager's name claims nothing. A job recorded once, when done, has no step before its delivery: it claims
    back to its author's last step on any Work.
    """
    for spell in conn.execute(
            "SELECT work_ref, actor, iif(op='work.review','reviewer','assignee') AS role,"
            " CAST(strftime('%s',acted_at,'utc') AS INTEGER) AS ended,"
            " (SELECT CAST(strftime('%s',p.acted_at,'utc') AS INTEGER) FROM work_events p WHERE p.work_ref=e.work_ref"
            " AND p.seq<e.seq AND p.op NOT IN ('work.edit','work.place','work.references','work.reviewer','work.schedule')"
            " AND json_extract(p.payload_json,'$.for_assignee') IS NULL ORDER BY p.seq DESC LIMIT 1) AS began,"
            " (SELECT c.seq FROM work_events c WHERE c.work_ref=e.work_ref AND c.op='work.create' AND c.act_key=e.act_key)"
            " AS made FROM work_events e"
            " WHERE op IN ('work.publish','work.wait','work.review') AND (? IS NULL OR actor=?) AND acted_at>=?"
            " AND json_extract(payload_json,'$.for_assignee') IS NULL"
            " AND (op!='work.publish' OR act_key NOT LIKE ?||'%') ORDER BY ended, seq",
            (actor, actor, since, WORKER_DELIVERY)).fetchall():
        began = spell["began"]
        if spell["made"] is not None:
            last = conn.execute("SELECT CAST(strftime('%s',acted_at,'utc') AS INTEGER) FROM work_events"
                                " WHERE actor=? AND seq<? ORDER BY seq DESC LIMIT 1", (spell["actor"], spell["made"])).fetchone()
            began = last[0] if last else began
        conn.execute("UPDATE usage SET work_ref=?, role_in_work=?, attribution='estimated'"
                     " WHERE actor=? AND work_ref IS NULL AND at>? AND at<=?",
                     (spell["work_ref"], spell["role"], spell["actor"], began, spell["ended"]))


def usage(conn, work_ref):
    """本件的用量卡；单件入口复用批量实现，避免第二套聚合规则。"""
    return usage_many(conn, [work_ref])[work_ref]


def usage_many(conn, work_refs):
    """按当前页批量归拢承办/审核/未归因用量，保持缺失格与单件语义一致。"""
    refs = list(dict.fromkeys(work_refs))
    rows = (row for chunk in _chunks(refs) for row in conn.execute(
        "SELECT work_ref, role_in_work, model, actor, harness, attribution, tokens_in, tokens_out, tokens_cache"
        " FROM usage WHERE work_ref IN (" + ",".join("?" for _ in chunk) + ") ORDER BY work_ref, at, entry_id", chunk))
    return {ref: {"work_ref": ref, **card} for ref, card in _usage_cards(refs, ((row["work_ref"], row) for row in rows)).items()}


def rounds(conn, work_ref):
    """A Work done more than once, round by round: what each was to do, what it delivered and what it took."""
    opened = conn.execute("SELECT payload_json, acted_at, CAST(strftime('%s',acted_at,'utc') AS INTEGER) AS at FROM work_events"
                          " WHERE work_ref=? AND op='work.again' ORDER BY seq", (work_ref,)).fetchall()
    if not opened:
        return []
    starts = [row["at"] for row in opened]
    numbers = range(1, len(opened) + 2)
    used = _usage_cards(numbers, ((1 + bisect_left(starts, row["at"]), row) for row in conn.execute(
        "SELECT at, role_in_work, model, actor, harness, attribution, tokens_in, tokens_out, tokens_cache"
        " FROM usage WHERE work_ref=? ORDER BY at, entry_id", (work_ref,))))
    called_off = {row[0] for row in conn.execute(
        "SELECT json_extract(payload_json,'$.round') FROM work_events WHERE work_ref=? AND op='work.cancel'", (work_ref,))}
    out = []
    for number in numbers:
        item = {"round": number, "usage": used[number]}
        if number > 1:
            start, asked = opened[number - 2], _payload(opened[number - 2]["payload_json"])
            at = start["acted_at"]
            if asked.get("scheduled"):      # Put down when the one before was done, and begun when its time came.
                begun = conn.execute("SELECT min(acted_at) FROM work_events WHERE work_ref=? AND op='work.start' AND epoch_after=?",
                                     (work_ref, number)).fetchone()[0]
                if not begun and not used[number]["covered"] and not round_result(conn, work_ref, number, exactly=True):
                    continue
                at = begun or at
            item.update(ask=asked.get("ask"), at=at)
        if number in called_off:
            item["cancelled"] = True
        elif sub := round_result(conn, work_ref, number, exactly=True):
            files = [{"ref": change["ref"], "op": change.get("op") or "write", "exact_version": change.get("exact_version")}
                     for change in change_set_of(sub["change_set_json"] or "[]")]
            note = sub["note"] or ""
            item.update(sub_ref=sub["sub_ref"], note=note if len(note) <= 600 else note[:600] + "…", files=files[:4],
                        **({"omitted_files": len(files) - 4} if len(files) > 4 else {}))
        out.append(item)
    return out


def _usage_cards(refs, rows):
    """{ref: card} of these usage rows, each given with what it counts for."""
    by = {ref: {"assignee": {}, "reviewer": {}} for ref in refs}
    unattributable = {ref: [] for ref in refs}
    for ref, row in rows:
        role, model = row["role_in_work"], row["model"] or None
        models = by[ref].get(role)
        if models is None:
            totals = UsageSum()
        else:
            if model not in models:
                models[model] = UsageSum()
            totals = models[model]
        totals.step(row["harness"], row["attribution"], row["tokens_in"], row["tokens_out"], row["tokens_cache"])
        if models is None:
            unattributable[ref].append({**totals.result(), "actor": row["actor"], "role_in_work": role})

    result = {}
    for ref in refs:
        roles = {}
        for role, models in by[ref].items():
            model_usage = [{"model": model, **totals.result()} for model, totals in models.items()]
            roles[role] = {**combine_usage(model_usage), "by_model": model_usage} if model_usage else None
        groups = [item for item in roles.values() if item is not None] + unattributable[ref]
        result[ref] = {"covered": bool(groups), **roles,
                       "unattributable": unattributable[ref],
                       "total": combine_usage(groups) if groups else None}
    return result


def history(conn, work_ref, *, loc="zh", may_read=None):
    """完整履历：事件流 + 已决定的审核轮次 + 材料/关系的全部变化 + 用量。

    每一块各自按自己的表取一次，不做交叉推导（"事件里有几条 review"不等于"审了几轮"——
    撤回、替换、改派也会写事件；判"审了几轮"只有 `reviews` 算数）。
    """
    each = rounds(conn, work_ref)
    return {"events": events(conn, work_ref, loc=loc, may_read=may_read), **({"rounds": each} if each else {}),
            "reviews": review_rounds(conn, work_ref),
            "materials": material_changes(conn, work_ref),
            "relations": relation_changes(conn, work_ref, may_read=may_read),
            "usage": usage(conn, work_ref),
            "released": [dict(r) for r in conn.execute(
                "SELECT release_ref, version, source_commit, at FROM releases WHERE EXISTS"
                " (SELECT 1 FROM json_each(work_refs_json) WHERE value=?) ORDER BY rowid", (work_ref,))]}
