"""Work 的两个写动作：交付（publish）与判定（review），以及完成后的自动续。

这一层只决定**业务事实**：谁能动、动完 Work 变成什么、哪些下游因此被解开。字节怎么落库
（内容寻址、摘要、临时文件）归 `r/publish.py`；提交行怎么记、内容怎么核归 `work_result.py`；
"现在谁还能动手"归 `work_runnable.py`。这里不复制它们任何一条判据。

一次调用 = 一个业务动作，在**调用方的事务里**完成，返回可直接当结果用的事实。幂等键由调用方
给出（`act_key`），同一个键同参数重放返回首次的结果，异参数拒 `conflict` —— 用的是 storage 的
`action_replay` / `record_action`，不另写一份幂等账。

`release_dependents` 是"续"的那一段：一件 Work 完成时，把**所有前置都已满足**的下游挑出来。
它只给事实（哪些 Work 现在可以动了），发不发信是投递的事 —— Work 不写信。
"""
import hashlib
import json

from work_result import (ResultRefused, _work_row, record_result, now_text,
                         require_actor, require_version, _positions_held, current_submission,
                         require_registered_scopes, scope_covers)
from work_runnable import (_holders, _open_dependencies, assignee_ready, can_review_submission,
                           is_draft_submission, same_submitter, WORK_PLANNED, WORK_OPEN)

WORK_ACTIVE, WORK_SUBMITTED, WORK_DONE, WORK_CANCELLED = (*WORK_OPEN, "Done", "Cancelled")
SUB_EFFECTIVE, SUB_ACCEPTED, SUB_RETURNED, SUB_REPLACED = "effective", "accepted", "returned", "replaced"
DECISIONS = ("accept", "return")


# --------------------------------------------------------------------------- facts

def _is_holder(conn, actor, row):
    """承办人是不是这个会话 —— 与可续判据同一个集合（本人 + 本人现任的岗位）。"""
    return row["assignee_ref"] in _holders(conn, actor)


def _scopes(row):
    """这件 Work 的交付范围：多范围列有值就用它，否则退回单个 `scope_ref`。

    NULL 表示"当时只有一个范围"，与"范围为空"不是同一件事，所以绝不返回空列表。
    """
    return json.loads(row["resource_scope_json"] or "null") or [row["scope_ref"]]


def _outside_scope(scope, change_set):
    # Old Work scopes may carry surrounding slashes. Artifact refs are relative.
    scopes = {s.strip("/") for s in scope if s and s.strip("/")}
    outside = []
    for item in change_set:
        if isinstance(item, dict):
            ref = item.get("ref") or ""
            if not scope_covers(scopes, ref.lstrip("/")):
                outside.append(ref)
    return outside


def _review_ref(work_ref, n):
    """审核引用：`R2-W1.1`（项目号 + Work 序号 + 轮次），与既有编号形状一致。"""
    prj, _, work = work_ref.rpartition("/")
    return "R%s-W%s.%d" % (prj.rsplit("-", 1)[-1], work[1:], n)


def _bump(conn, row, op, payload, actor, now, act_key, sets):
    """版本 +1、写事件、返回新版本号。`epoch` 只在"换了评审期"时动，这里不动。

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
         version, row["epoch"], actor, now, act_key))
    return version


def _require_open(row, work_ref, what):
    """终结态那道门（`publish` 与 `update` 共用）：Done/Cancelled 不再改，只有 `references` 豁免。"""
    if row["state"] not in (*WORK_OPEN, WORK_PLANNED):
        raise ResultRefused("conflict", "%s 已%s，不能再%s；后续修改请新建关联 Work"
                            % (work_ref, row["state"], what),
                            en="%s is already %s and cannot be changed any more; continue in a related "
                               "Work" % (work_ref, row["state"]),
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


# --------------------------------------------------------------------------- publish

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


def plan(conn, actor, *, work_ref, change_set, expected_version=None, replaces=None,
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
                            en="Only Planned Work can be delegated to a one-shot assistant")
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
    if final and _open_dependencies(conn, [work_ref]).get(work_ref):
        raise ResultRefused("conflict",
                            "%s 还有未完成的前置，不能正式提交" % work_ref,
                            en="%s still waits for unfinished prerequisites and cannot be submitted"
                               % work_ref, work_ref=work_ref, reason_code="dependency_open")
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
    if pending is not None:
        draft = is_draft_submission(row["state"], pending["final"])
        auto_replace = draft and replaces is None and type(expected_version) is int
        if not auto_replace and replaces != pending["sub_ref"]:
            raise ResultRefused("conflict", "已有提交 %s；请用该提交号替换，或先撤回" % pending["sub_ref"],
                                en="Submission %s is already current; pass its ref to replace it or withdraw it first"
                                   % pending["sub_ref"],
                                work_ref=work_ref, current_sub=pending["sub_ref"],
                                reason_code="pending_submission")
        if not draft and same_submitter(conn, work_ref, pending["sub_ref"], pending["submitted_by"], person) is not True:
            raise ResultRefused("unauthorized_attempt", "只能替换本人的在途提交",
                                en="You can only replace your own submission in flight",
                                sub_ref=pending["sub_ref"], reason_code="not_submitter", needs="submitter")
    elif replaces:
        raise ResultRefused("conflict", "%s 不是当前待审提交（已被判定、撤回或替换）" % replaces,
                            en="%s is not the current submission (already judged, withdrawn or replaced)"
                               % replaces,
                            work_ref=work_ref, replaces=replaces, reason_code="not_current")

    return row, pending, now


def publish(storage, conn, actor, *, work_ref, change_set, store_root, act_key, note="",
            replaces=None, expected_version=None, final=False, now_ts=None,
            operator=None, commit_snapshot=None, once=False, request_digest=None, cycle=None, issue=False):
    """交付一件 Work 的成果。返回这次提交的事实（含哪些下游因此被解开）。

    在调用方的事务里执行。返回结果和本次是否写入，重放无需发信。
    """
    require_actor(actor)
    note = note or ""
    replay, digest = storage.action_replay(conn, actor, "work.publish", act_key,
                                          {"work_ref": work_ref, "change_set": change_set, "note": note,
                                           "replaces": replaces, "final": final})
    if replay is not None:
        return replay, False

    person = operator() if operator else actor
    row, pending, now = plan(conn, actor, work_ref=work_ref, change_set=change_set,
                             expected_version=expected_version, replaces=replaces,
                             now_ts=now_ts, person=person, final=final, once=once)
    replaces = pending["sub_ref"] if pending is not None else None
    staged_bytes = commit_snapshot() if commit_snapshot is not None else None
    if replaces:                 # 预检只读，替换在这里落（一次）
        conn.execute("UPDATE subs SET state=? WHERE sub_ref=?", (SUB_REPLACED, replaces))

    recorded = record_result(conn, actor, work_ref=work_ref, change_set=change_set,
                             store_root=store_root, staged_bytes=staged_bytes, epoch=row["epoch"], act_key=act_key,
                             note=note, final=final, now_ts=now_ts, note_only=cycle is not None)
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
    payload = {"sub_ref": recorded["sub_ref"], "submitted_person": person, "change_set": recorded["change_set"],
               "note": note, "final": bool(final), "replaces": replaces}
    if cycle is not None:
        payload.update(cycle=cycle, issue=issue, cycle_blocked=bool(once and issue))
    version = _bump(conn, row, "work.publish", payload, actor, now, act_key, sets)
    result = {"ok": True, "work_ref": work_ref, "sub_ref": recorded["sub_ref"],
              "sub_digest": recorded["sub_digest"], "change_set": recorded["change_set"],
              "version": version, "state": sets["state"], "final": bool(final),
              "content_verified": verified, "content_unverified": unverified,
              "replaced": replaces, "completion_basis": sets.get("completion_basis"),
              "unblocked": release_dependents(conn, work_ref) if completed else []}
    if cycle is not None and once and issue:
        result["cycle_blocked"] = True
    storage.record_action(conn, actor, "work.publish", act_key, request_digest or digest, result, now_ts)
    return result, True


# --------------------------------------------------------------------------- review

def knowledge_position(conn, recipient):
    if conn.execute("SELECT 1 FROM position_holders WHERE position=?", (recipient,)).fetchone():
        return recipient
    positions = _positions_held(conn, recipient)
    return positions.pop() if len(positions) == 1 else None


def review(storage, conn, actor, *, work_ref, sub_ref, decision, reason=None, evidence=None,
           act_key, now_ts=None, operator=None):
    """对当前那一份提交作出判断（accept / return）。返回判定后的事实。

    accept **最终版**让 Work 完成并把下游解开；accept 中间版（`subs.final=0`）只把那一份记为通过，
    Work 回到 Active 等下一份（规格 §6 W1：中途提交和审核不关闭 Work）；return 同样回 Active。
    在调用方的事务里执行。返回结果和本次是否写入，重放无需发信。
    """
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
    if row["reviewer_ref"] not in _holders(conn, actor):
        raise ResultRefused("unauthorized_attempt",
                            "只有当前审核人（%s）可以判定 %s" % (row["reviewer_ref"], work_ref),
                            en="Only the current reviewer (%s) can judge %s"
                               % (row["reviewer_ref"], work_ref),
                            work_ref=work_ref, reason_code="not_reviewer", needs="reviewer")

    now = now_text(now_ts)
    accepted = decision == "accept"
    if accepted and _open_dependencies(conn, [work_ref]).get(work_ref):
        raise ResultRefused("conflict",
                            "%s 还有未完成的前置，不能通过审核" % work_ref,
                            en="%s still waits for unfinished prerequisites and cannot be accepted"
                               % work_ref, work_ref=work_ref, reason_code="dependency_open")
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
    version = _bump(conn, row, "work.review", payload, actor, now, act_key, sets)
    result = {"ok": True, "work_ref": work_ref, "sub_ref": sub_ref, "review_ref": review_ref,
              "decision": decision, "version": version, "state": sets["state"],
              "completion_basis": sets.get("completion_basis"),
              "unblocked": release_dependents(conn, work_ref) if closes else []}
    storage.record_action(conn, actor, "work.review", act_key, digest, result, now_ts)
    return result, True
