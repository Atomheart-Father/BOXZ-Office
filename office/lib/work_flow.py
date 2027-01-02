"""Work 的两个写动作：交付（publish）与判定（review），以及完成后的自动续。"""
import hashlib
import json

from lib import work_schedule
from work_history import attribute_usage
from work_result import (ResultRefused, _work_row, record_result, now_text,
                         require_actor, require_version, is_position, principals, current_submission,
                         require_registered_scopes, _scopes, _outside_scope)
from work_runnable import (_open_dependencies, assignee_ready, can_review_submission,
                           is_draft_submission, same_submitter, WORK_PLANNED, WORK_OPEN)

WORK_ACTIVE, WORK_SUBMITTED, WORK_DONE, WORK_CANCELLED = (*WORK_OPEN, "Done", "Cancelled")
SUB_EFFECTIVE, SUB_ACCEPTED, SUB_RETURNED, SUB_REPLACED = "effective", "accepted", "returned", "replaced"
DECISIONS = ("accept", "return")


# --------------------------------------------------------------------------- facts

def _is_holder(conn, actor, row):
    """承办人是不是这个会话 —— 与可续判据同一个集合（本人 + 本人现任的岗位）。"""
    return row["assignee_ref"] in principals(conn, actor)


def _review_ref(work_ref, n):
    """审核引用：`R2-W1.1`（项目号 + Work 序号 + 轮次），与既有编号形状一致。"""
    prj, _, work = work_ref.rpartition("/")
    return "R%s-W%s.%d" % (prj.rsplit("-", 1)[-1], work[1:], n)


def _bump(conn, row, op, payload, actor, now, act_key, sets):
    """版本 +1、写事件、返回新版本号。`epoch` 是第几轮，只有 `next_round` 动它。

    `sets` 可以空：`references` 的变化在 `inputs`/`work_relations` 的行上，不在 `work` 的列上。
    """
    version = row["version"] + 1
    cols = dict(sets)
    cols["version"] = version
    conn.execute("UPDATE work SET %s WHERE work_ref=?" % ", ".join("%s=?" % k for k in cols),
                 (*cols.values(), row["work_ref"]))
    conn.execute(
        "INSERT INTO work_events(work_ref, op, payload_json, version_after, epoch_after, actor,"
        " acted_at, act_key) VALUES(?,?,?,?,?,?,?,?)",
        (row["work_ref"], op, json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")),
         version, cols.get("epoch", row["epoch"]), actor, now, act_key))
    attribute_usage(conn, actor, now)
    return version


def _require_open(row, work_ref, what):
    """终结态那道门（`publish` 与 `update` 共用）：Done/Cancelled 不再改，只有 `references` 豁免。"""
    if row["state"] not in (*WORK_OPEN, WORK_PLANNED):
        done = row["state"] == WORK_DONE
        raise ResultRefused("conflict", "%s 已%s，不能再%s；%s后续要做的另建一件小 Work，挂在它下面"
                            % (work_ref, row["state"], what, "同样的事再做一次用 office_work_update action=again，别的" if done else ""),
                            en="%s is already %s and cannot be changed any more; %srecord what comes next as "
                               "a small Work under it" % (work_ref, row["state"],
                                                          "to do the same job again use office_work_update action=again, otherwise " if done else ""),
                            work_ref=work_ref, state=row["state"], reason_code="work_closed")


def _require_current_sub(conn, row, sub_ref):
    """`sub_ref` 必须正是这件 Work 现在**待审**的那一份（两处同一句话、同一份事实）。"""
    current = current_submission(conn, row["work_ref"])
    if current is None or current["sub_ref"] != sub_ref:
        raise ResultRefused("conflict", "%s 不是 %s 当前待审的提交" % (sub_ref, row["work_ref"]),
                            en="%s is not the current submission of %s" % (sub_ref, row["work_ref"]),
                            work_ref=row["work_ref"], sub_ref=sub_ref, reason_code="sub_not_current")
    return current


def release_dependents(conn, work_ref):
    """Still-open dependents whose remaining prerequisites are all satisfied."""
    candidates = conn.execute(
        "SELECT DISTINCT w.work_ref, w.assignee_ref AS assignee, w.reviewer_ref AS reviewer,"
        " w.objective, w.state, w.waiting_json"
        " FROM work_relations r JOIN work w ON w.work_ref=r.work_ref"
        " WHERE r.target_work_ref=? AND r.relation='waits_for' AND r.removed_at IS NULL", (work_ref,)).fetchall()
    blocked = _open_dependencies(conn, (row["work_ref"] for row in candidates))
    return [{"work_ref": row["work_ref"], "assignee": row["assignee"],
             "reviewer": row["reviewer"], "objective": row["objective"]}
            for row in candidates if assignee_ready(row["state"], row["waiting_json"], row["work_ref"] in blocked)]


# --------------------------------------------------------------------------- rounds

def waiting_on(conn, work_ref):
    """Every open Work that waits for this one, directly or through others."""
    # The index is target_work_ref, so the reverse walk is one recursive query.
    return {row["ref"] for row in conn.execute(
        "WITH RECURSIVE pred(ref) AS ("
        " SELECT r.work_ref FROM work_relations r JOIN work w ON w.work_ref=r.work_ref"
        "  WHERE r.target_work_ref=? AND r.relation='waits_for' AND r.removed_at IS NULL"
        "  AND w.state NOT IN ('Done','Cancelled')"
        " UNION"
        " SELECT r.work_ref FROM work_relations r JOIN pred p ON r.target_work_ref=p.ref"
        "  JOIN work w ON w.work_ref=r.work_ref"
        "  WHERE r.relation='waits_for' AND r.removed_at IS NULL"
        "  AND w.state NOT IN ('Done','Cancelled'))"
        " SELECT ref FROM pred", (work_ref,))}


def end_waits(conn, ids, now):
    """These waits are over. Work that was finished before has given its result to who waited for it: that wait becomes
    a link to it, or goes where the two are linked already."""
    conn.execute(
        "UPDATE work_relations SET (relation, removed_at)=(SELECT CASE WHEN given THEN 'based_on' ELSE 'waits_for' END,"
        "  CASE WHEN given THEN (SELECT max(said.acted_at) FROM work_relations said WHERE said.work_ref=work_relations.work_ref"
        "   AND said.target_work_ref=work_relations.target_work_ref AND said.relation='based_on' AND said.removed_at IS NULL) ELSE ? END"
        "  FROM (SELECT state=? OR epoch>1 AS given FROM work WHERE work_ref=work_relations.target_work_ref))"
        " WHERE id IN (SELECT value FROM json_each(?))", (now, WORK_DONE, json.dumps(list(ids))))


def _waits(conn, work_ref, on):
    return [row[0] for row in conn.execute("SELECT id FROM work_relations WHERE work_ref=? AND relation='waits_for' AND removed_at IS NULL"
                                           " AND target_work_ref IN (SELECT value FROM json_each(?))", (work_ref, json.dumps(list(on))))]


def not_done_after_all(conn, ref, actor, now):
    """A finished Work is opened again, for another round or for a review. Whoever else waited for it has the result
    they waited for: that wait becomes a link to it. Whoever opens it is not through with it, so their own Work
    that waited keeps waiting, and one that is done waits for it again if it goes another round. Returns the open ones."""
    mine, held, over = principals(conn, actor) if actor else (), [], []
    for edge in conn.execute(
            "SELECT r.id, w.work_ref, w.assignee_ref, w.state FROM work_relations r JOIN work w ON w.work_ref=r.work_ref"
            " WHERE r.target_work_ref=? AND r.relation='waits_for' AND r.removed_at IS NULL ORDER BY r.id", (ref,)).fetchall():
        if edge["assignee_ref"] not in mine:
            over.append(edge["id"])
        elif edge["state"] in (WORK_PLANNED, WORK_ACTIVE):
            held.append(edge["work_ref"])
    end_waits(conn, over, now)
    return held


def next_round(conn, row, ask, actor, now, act_key, *, scheduled=False, **sets):
    """Do a finished Work once more. What its earlier rounds were asked for and delivered stays as it was.

    This one keeps its waits for Work that went again as well, unless the two would wait for each other.
    A scheduled round is only put down: the clock opens it, so nobody is at it and nobody waits for it.
    Returns what the receipt says of the new round."""
    ref, number = row["work_ref"], row["epoch"] + 1
    held = not_done_after_all(conn, ref, None if scheduled else actor, now)
    waits = _open_dependencies(conn, [ref]).get(ref) or []
    circle = waiting_on(conn, ref).intersection(waits)
    end_waits(conn, _waits(conn, ref, circle), now)
    state = WORK_PLANNED if scheduled else WORK_ACTIVE
    if not scheduled:
        conn.execute("DELETE FROM meta WHERE k=?", ("work.once:" + ref,))       # Of the worker that did an earlier round.
    version = _bump(conn, row, "work.again", {"round": number, "ask": ask, **({"scheduled": True} if scheduled else {}),
                                              **({"to": sets["assignee_ref"]} if "assignee_ref" in sets else {}),
                                              **({"reviewer": sets["reviewer_ref"]} if "reviewer_ref" in sets else {})},
                    actor, now, act_key, {"state": state, "waiting_json": None, "epoch": number, **sets})
    waits = [other for other in waits if other not in circle]
    return {"version": version, "state": state, "round": number, **({"scheduled": True} if scheduled else {}),
            **({"waiting": {"on": "、".join(waits)}} if waits else {}),
            **({"still_waiting_for_this": held} if held else {})}


def round_ask(conn, work_ref):
    """What the round under way, or the last one, is to do. None for a Work done only once: its goal says it."""
    row = conn.execute("SELECT json_extract(payload_json,'$.ask') FROM work_events WHERE work_ref=? AND op='work.again'"
                       " ORDER BY seq DESC LIMIT 1", (work_ref,)).fetchone()
    return row[0] if row else None


# --------------------------------------------------------------------------- publish

def stop_waiting(conn, work_ref, now):
    """Delivered or accepted while still waiting for other Work: those waits are over. Returns what it waited for."""
    open_waits = _open_dependencies(conn, [work_ref]).get(work_ref) or []
    end_waits(conn, _waits(conn, work_ref, open_waits), now)        # Only the unfinished ones: a finished one stays on record as waited for.
    return open_waits


def assist_parent_cancelled(conn, work_ref):
    """A cancelled parent ends a temporary run only if no open Work still uses it."""
    parents = conn.execute(
        "SELECT p.state, 1 FROM work_relations r"
        " JOIN work p ON p.work_ref=r.target_work_ref"
        " WHERE r.work_ref=? AND r.relation='belongs_to' AND r.removed_at IS NULL"
        " UNION ALL SELECT p.state, 0 FROM work_relations r"
        " JOIN work p ON p.work_ref=r.work_ref"
        " WHERE r.target_work_ref=? AND r.relation IN ('waits_for','based_on') AND r.removed_at IS NULL",
        (work_ref, work_ref)).fetchall()
    return (any(is_parent and state == WORK_CANCELLED for state, is_parent in parents)
            and all(state in (WORK_DONE, WORK_CANCELLED) for state, _ in parents))


def plan(conn, actor, *, work_ref, change_set, expected_version=None,
         now_ts=None, person=None, final=False, once=False):
    """交付前的**业务预检**（承办/状态/范围/版本/在途）：`publish` 与 Core 的"落字节之前"共用它
    —— 同一个函数调两次，不是两套规则。返回 `(row, pending, now)`，不成立就抛 `ResultRefused`。"""
    row = _work_row(conn, work_ref)
    if not _is_holder(conn, actor, row):
        raise ResultRefused("unauthorized_attempt",
                            "只有当前执行者（%s）可以交付 %s" % (row["assignee_ref"], work_ref),
                            en="Only the current assignee (%s) can publish %s"
                               % (row["assignee_ref"], work_ref),
                            work_ref=work_ref, reason_code="not_assignee", needs="assignee")
    _require_open(row, work_ref, "交付")
    if once and row["state"] != WORK_PLANNED and (final or row["state"] != WORK_ACTIVE):
        raise ResultRefused("conflict", "只能委托尚未开始的 Work",
                            en="Only Planned Work can be delegated to a temporary worker")
    if once and assist_parent_cancelled(conn, work_ref):
        raise ResultRefused("conflict", "主 Work 已取消，且没有其他未结事项需要这次助理执行",
                            en="The parent Work was cancelled and no open Work still needs this assistant run",
                            work_ref=work_ref, reason_code="parent_cancelled")
    if final and row["state"] == WORK_PLANNED and not once:
        raise ResultRefused("conflict", "请先开始 Work，再正式交付",
                            en="Start the Work before final delivery", work_ref=work_ref, reason_code="not_started")
    if not final and row["state"] == WORK_SUBMITTED:
        raise ResultRefused("conflict", "不能在待审期间存档；请先退回或撤回",
                            en="Cannot save a draft while review is pending; first return or withdraw the submission",
                            work_ref=work_ref, reason_code="submitted_contract_frozen")
    scope = _scopes(row)
    require_registered_scopes(conn, row["project_ref"], scope)
    out_of_scope = _outside_scope(scope, change_set)
    if out_of_scope:
        raise ResultRefused("out_of_scope",
                            "提交成果超出 Work 交付范围 %s：%s" % (scope, sorted(out_of_scope)),
                            en="These results are outside this Work's delivery scope %s: %s"
                               % (scope, sorted(out_of_scope)),
                            work_ref=work_ref, out_of_scope=sorted(out_of_scope))
    require_version(row, expected_version, work_ref)

    now = now_text(now_ts)
    pending = current_submission(conn, row["work_ref"])
    if (pending is not None and not is_draft_submission(row["state"], pending["final"])
            and same_submitter(conn, work_ref, pending["sub_ref"], pending["submitted_by"], person) is not True):
        raise ResultRefused("unauthorized_attempt", "待审的 %s 是别人交的，只有交它的人能换掉" % pending["sub_ref"],
                            en="%s is under review and somebody else's; only whoever delivered it can replace it" % pending["sub_ref"],
                            sub_ref=pending["sub_ref"], reason_code="not_submitter", needs="submitter")
    return row, pending, now


def publish(storage, conn, actor, *, work_ref, change_set, store_root, act_key, note="",
            expected_version=None, final=False, now_ts=None,
            operator=None, commit_snapshot=None, once=False, request_digest=None, issue=False, then=None):
    """交付一件 Work 的成果。返回这次提交的事实（含哪些下游因此被解开）。`then` 是接着做的下一轮：这一轮算数了就开。
    `issue`：定时做的这一轮发现了要经理处理的问题。

    在调用方的事务里执行。返回结果和本次是否写入，重放无需发信。
    """
    require_actor(actor)
    note = note or ""
    replay, digest = storage.action_replay(conn, actor, "work.publish", act_key,
                                          {"work_ref": work_ref, "change_set": change_set, "note": note,
                                           "final": final, **({"next_round": then} if then else {})})
    if replay is not None:
        return replay, False

    person = operator() if operator else actor
    row, pending, now = plan(conn, actor, work_ref=work_ref, change_set=change_set,
                             expected_version=expected_version, now_ts=now_ts, person=person, final=final, once=once)
    replaces = pending["sub_ref"] if pending is not None else None
    staged_bytes = commit_snapshot() if commit_snapshot is not None else None
    if replaces:                 # 预检只读，替换在这里落（一次）
        conn.execute("UPDATE subs SET state=? WHERE sub_ref=?", (SUB_REPLACED, replaces))

    recorded = record_result(conn, actor, work_ref=work_ref, change_set=change_set,
                             store_root=store_root, staged_bytes=staged_bytes, epoch=row["epoch"], act_key=act_key,
                             note=note, final=final, now_ts=now_ts)
    verified = [c["ref"] for c in recorded["change_set"] if c.get("content_verified")]
    unverified = [{"ref": c["ref"], "reason": (c.get("content_check") or {}).get("reason")}
                  for c in recorded["change_set"] if not c.get("content_verified")]

    # 免审的终交直接完成（规格 §1.2）；需审的停在 Submitted 等判定。阶段交付两样都不做。
    completed = bool(final) and (row["review_mode"] or "none") == "none"
    if completed:
        sets = {"state": WORK_DONE, "completion_basis": "final_unaudited",
                "waiting_json": None}
    elif final:
        sets = {"state": WORK_SUBMITTED, "waiting_json": None}
    else:
        sets = {"state": row["state"]}
    stopped = stop_waiting(conn, work_ref, now) if final and not (then and completed) else []
    payload = {"sub_ref": recorded["sub_ref"], "submitted_person": person, "change_set": recorded["change_set"],
               "note": note, "final": bool(final), "replaces": replaces, **({"next_round": then} if then else {}),
               **({"issue": True} if issue else {})}
    if stopped:
        payload["stopped_waiting"] = stopped
    version = _bump(conn, row, "work.publish", payload, actor, now, act_key, sets)
    result = {"ok": True, "work_ref": work_ref, "sub_ref": recorded["sub_ref"],
              "sub_digest": recorded["sub_digest"], "change_set": recorded["change_set"],
              "version": version, "state": sets["state"], "final": bool(final),
              "content_verified": verified, "content_unverified": unverified,
              "replaced": replaces, "completion_basis": sets.get("completion_basis"),
              "unblocked": release_dependents(conn, work_ref) if completed else []}
    if stopped:
        result["stopped_waiting"] = stopped
    if completed:
        _go_on(conn, row, result, then, actor, now, act_key)
    storage.record_action(conn, actor, "work.publish", act_key, request_digest or digest, result, now_ts)
    return result, True


def _go_on(conn, row, result, ask, submitter, now, act_key):
    """This round counts: open the one its delivery asked for, or put down the one that is on the clock.
    Work that goes on waiting for it is not ready after all."""
    scheduled = not ask and work_schedule.read(conn, row["work_ref"]) is not None
    if not (ask or scheduled):
        return
    opened = next_round(conn, {**dict(row), "version": result["version"]}, ask or None, submitter, now, act_key, scheduled=scheduled)
    held = set(opened.get("still_waiting_for_this", ()))
    result.update(opened, completion_basis=None,
                  unblocked=[item for item in result["unblocked"] if item["work_ref"] not in held])


# --------------------------------------------------------------------------- review

def knowledge_position(conn, recipient):
    if is_position(conn, recipient):
        return recipient
    positions = principals(conn, recipient) - {recipient}
    return positions.pop() if len(positions) == 1 else None


def review(storage, conn, actor, *, work_ref, sub_ref, decision, reason=None, evidence=None,
           act_key, now_ts=None, operator=None):
    """对当前那一份提交作出判断（accept / return）。返回判定后的事实。"""
    require_actor(actor)
    if decision not in DECISIONS:
        raise ResultRefused("invalid_request", "decision 必须是 accept 或 return",
                            en="decision must be accept or return", field="decision")
    if decision == "return" and not (reason or "").strip():
        raise ResultRefused("invalid_request", "退回必须写清楚问题（reason）",
                            en="A return must state the problem", field="reason")
    params = {"work_ref": work_ref, "sub_ref": sub_ref, "decision": decision,
              "reason": reason, "evidence": evidence}
    replay, digest = storage.action_replay(conn, actor, "work.review", act_key, params)
    if replay is not None:
        replay.pop("position_experience", None)   # Older receipts included the advisory text.
        return replay, False

    row = _work_row(conn, work_ref)
    if row["state"] != WORK_SUBMITTED:
        raise ResultRefused("conflict", "%s 当前不在待审状态（%s），没有可判定的提交"
                            % (work_ref, row["state"]),
                            en="%s is %s, not awaiting review" % (work_ref, row["state"]),
                            work_ref=work_ref, state=row["state"], reason_code="not_submitted")
    current = _require_current_sub(conn, row, sub_ref)
    person = operator() if operator else actor
    own = same_submitter(conn, work_ref, sub_ref, current["submitted_by"], person)
    if not can_review_submission(row["state"], current, own):
        if own is None:
            raise ResultRefused("unauthorized_attempt", "这份旧岗位提交无法核实经办人，请重新发布",
                                en="This older position submission has no verified submitter. Publish it again.",
                                sub_ref=sub_ref, reason_code="operator_unverifiable")
        raise ResultRefused("unauthorized_attempt", "不能审核自己提交的内容",
                            en="You cannot review your own submission",
                            sub_ref=sub_ref, reason_code="self_review", needs="reviewer")
    if row["reviewer_ref"] not in principals(conn, actor):
        raise ResultRefused("unauthorized_attempt",
                            "只有当前审核人（%s）可以判定 %s" % (row["reviewer_ref"], work_ref),
                            en="Only the current reviewer (%s) can judge %s"
                               % (row["reviewer_ref"], work_ref),
                            work_ref=work_ref, reason_code="not_reviewer", needs="reviewer")

    now = now_text(now_ts)
    accepted = decision == "accept"
    closes = accepted and bool(current["final"])      # 只有"最终版通过"才结束 Work
    # 审核**自己**那一行：`reviews` 是"这一份提交被怎么判的"的唯一出处。履历的轮次、退回意见、
    # 依据都从它读；只改 `subs.state` 会让"审过几轮"没有事实，读面只能靠事件去猜。
    n = conn.execute("SELECT COUNT(*) AS n FROM reviews WHERE work_ref=?", (work_ref,)).fetchone()[0] + 1
    review_ref = _review_ref(work_ref, n)
    conn.execute(
        "INSERT INTO reviews(review_ref, work_ref, sub_ref, decision, sub_digest, epoch,"
        " reviewer_ref, grant_ref, grant_version, evidence_json, evidence_hash,"
        " decided_by, decided_at, act_key, reason)"
        " VALUES(?,?,?,?,?,?,?,'',0,?,?,?,?,?,?)",
        (review_ref, work_ref, sub_ref, decision, current["sub_digest"],
         row["epoch"], actor,
         json.dumps(evidence or [], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
         hashlib.sha256(json.dumps(evidence or [], ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":")).encode("utf-8")).hexdigest(),
         actor, now, act_key, reason or ""))
    conn.execute("UPDATE subs SET state=? WHERE sub_ref=?",
                 (SUB_ACCEPTED if accepted else SUB_RETURNED, sub_ref))
    sets = {"state": WORK_DONE, "completion_basis": "review_accept",
            "waiting_json": None} if closes \
        else {"state": WORK_ACTIVE, "waiting_json": None}
    payload = {"sub_ref": sub_ref, "decision": decision, "reason": reason or "",
               "evidence": evidence or []}
    stopped = stop_waiting(conn, work_ref, now) if accepted else []
    if stopped:
        payload["stopped_waiting"] = stopped
    version = _bump(conn, row, "work.review", payload, actor, now, act_key, sets)
    result = {"ok": True, "work_ref": work_ref, "sub_ref": sub_ref, "review_ref": review_ref,
              "decision": decision, "version": version, "state": sets["state"],
              "completion_basis": sets.get("completion_basis"),
              "unblocked": release_dependents(conn, work_ref) if closes else []}
    if stopped:
        result["stopped_waiting"] = stopped
    if closes:
        asked = conn.execute(
            "SELECT json_extract(payload_json,'$.next_round') FROM work_events WHERE work_ref=? AND op='work.publish'"
            " AND json_extract(payload_json,'$.sub_ref')=? ORDER BY seq DESC LIMIT 1", (work_ref, sub_ref)).fetchone()
        _go_on(conn, row, result, asked and asked[0], current["submitted_by"], now, act_key)
    storage.record_action(conn, actor, "work.review", act_key, digest, result, now_ts)
    return result, True
