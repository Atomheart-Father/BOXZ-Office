"""W1：Work 的业务链 —— 派工（create）、读现状（get）、改约定与关系（update）、列表（list）。

这一层只决定**业务事实**，三条边界都守着：

  · 判权用 Core 给的**一个**谓词：有没有本项目的 `project.manage`。管理与读私密 Work 问的是同一句，
    不另写一份"谁能动"。
  · 事务、幂等账、事件流水归 Core 与 storage —— 这里只收一个 `conn`，不自己开事务、不另记账。
  · 成果、交付、审核走已合入的 `work_flow` / `work_result`，本模块不碰字节。

`project_ref` 只在这一层解释一次（`_project_row`），派工对象只解析一次（`_resolve_person`），
审核安排只判一次（`_review_mode`）—— 每个问题一个答案，调用方不重复问。

读侧的形状（提交摘要、退回意见、材料与关系的投影）就在**本模块**，一处一份；
提交版本的选择由 `work_result` 统一处理。
"""
import json

from lib import work_periodic
import re
from functools import cache
from bisect import bisect_right

from lib.position import archived_recipients
from storage import PROJECT_ARCHIVE_PREFIX

from work_history import (history as _history, material_changes as _material_changes,
                          relation_changes_many as _relation_changes_many, review_view as _review_view,
                          usage_many as _usage_many)
from work_result import (ResultRefused, WRITE, change_set_of, may_read_work,
                         now_text, final_submission, require_actor, require_text,
                         require_version, require_registered_scopes, _work_row, _chunks,
                         current_submission, current_submissions, responsible_people)
from work_flow import (WORK_ACTIVE, WORK_SUBMITTED, WORK_DONE, WORK_CANCELLED,
                       _require_current_sub,
                       _require_open, _bump, _is_holder, _scopes)
from work_runnable import (TODO_PREVIEW_LIMIT, WORK_PLANNED, WORK_OPEN, _open_dependencies, _positions_held,
                           assignee_ready, can_replace_submission, can_review_submission,
                           runnable_work, same_submitter, same_submitter_many)

#: 关系词表：`belongs_to` / `modifies` / `waits_for` / `based_on` / `references`（后端规格 §4.2）。
RELATIONS = ("belongs_to", "modifies", "waits_for", "based_on", "references")
#: 单值的两种"属于/修正"关系：一个 Work 只属于一个父、只修正一个源。
#: 列表能筛的角色。`all` 是"我能看到的每一件"，逐项判权。
LIST_ROLES = ("assigned", "review", "managed", "all")
RESULT_PREVIEW_CHARS = 240
HANDOFF_NOTE_CHARS = 600
ASSIST_SOURCE_PREFIX = "work.submission.source:"
HANDOFF_PREVIEW_LIMIT = 5


# --------------------------------------------------------------------------- 共用取行

def _project_row(conn, project_ref, *, or_none=False):
    """项目行。`or_none=True` 给"读不到就当没有"的调用方（关系校验自己给同一句拒绝）。"""
    prow = conn.execute("SELECT * FROM projects WHERE project_ref=?", (project_ref,)).fetchone()
    if prow is None and not or_none:
        raise ResultRefused("not_found", "项目 %r 不存在" % project_ref,
                            en="project %r does not exist" % project_ref, project_ref=project_ref)
    return prow


def _roles_of(conn, actor, row, *, can_manage, holders=None):
    """我在这件 Work 上是什么角色：`assignee` / `reviewer` / `manager` 的子集。

    承办与审核是本模块的现存事实（当前任职、当前审核人）；`manager` 只有调用方给的管理判据
    能回答 —— **本模块不自己判**。`get` 曾经少传这一格，于是同一个人的 `your_roles` 在列表里
    是 `["manager"]`、在详情里是 `[]`，管理按钮一条都不给（实测）。
    """
    roles = set()
    if holders is None:
        holders = _positions_held(conn, actor)
    if row["assignee_ref"] == actor or row["assignee_ref"] in holders:
        roles.add("assignee")
    if row["reviewer_ref"] == actor or row["reviewer_ref"] in holders:
        roles.add("reviewer")
    if can_manage(row["project_ref"]):
        roles.add("manager")
    return roles


def _resolve_person(conn, name, what, is_registered):
    name = name.strip() if isinstance(name, str) else name
    require_text(name, what)
    position_only = name.startswith("@")
    name = name.removeprefix("@")
    if archived_recipients(conn, (name,)):
        raise ResultRefused("conflict", "信箱 %r 已归档，请选择有效的责任地址" % name,
                            en="Mailbox %r is archived. Choose an active address." % name,
                            field=what, reason_code="mailbox_archived")
    if not is_registered(name, conn, position_only=position_only):
        raise ResultRefused("not_found", "责任地址 %r 未登记" % name,
                            en="Responsibility address %r is not registered" % name, field=what,
                            reason_code="position_unregistered" if position_only else "box_unregistered")
    return name


def _review_mode(conn, reviewer, is_registered):
    if reviewer in (None, "", "none"):
        return "none", None
    return "reviewer", _resolve_person(conn, reviewer, "review", is_registered)


def _require_independent_review(conn, assignee, reviewer, pending=None):
    if not reviewer:
        return
    people = responsible_people(conn, (reviewer, assignee))
    holder = people[reviewer]
    if (assignee == reviewer or (holder and people[assignee] == holder)
            or (pending is not None and holder and same_submitter(
                conn, pending['work_ref'], pending['sub_ref'], pending['submitted_by'], holder) is not False)):
        raise ResultRefused("conflict", "请指定独立的审核人，承办人和提交人不能自审",
                            en="Choose an independent reviewer. The assignee or submitter cannot review their own work.",
                            reason_code="self_review")


def _scope_list(conn, prow, scope):
    """交付范围：没给就用这个项目**已登记的工作区**（`project_refs` 里 kind=workspace）。

    不在这一层编一个目录名：范围是"能交付到哪"的判据，猜错会让正常交付被拒
    （`repo/app/r.md` 不在 `['prj-1']` 之下）。一个都没登记时退回项目引用本身。
    """
    if scope is None:
        rows = conn.execute("SELECT ref FROM project_refs WHERE project_ref=? AND kind='workspace'"
                            " ORDER BY ref", (prow["project_ref"],)).fetchall()
        scope = [r["ref"] for r in rows] or [prow["project_ref"]]
    if isinstance(scope, str):
        scope = [scope]
    if not isinstance(scope, (list, tuple)) or not scope:
        raise ResultRefused("invalid_request", "scope 必须是非空列表或字符串",
                            en="scope must be a non-empty list or a string", field="scope")
    out = []
    for s in scope:
        if not isinstance(s, str) or not s.strip():
            raise ResultRefused("invalid_request", "scope 每项必须是非空字符串",
                                en="each scope item must be a non-empty string", field="scope")
        out.append(s.strip())
    require_registered_scopes(conn, prow["project_ref"], out)
    return out


# --------------------------------------------------------------------------- create

def create(storage, conn, actor, *, project_ref, objective, assignee, review=None,
           acceptance=None, references=(), relations=(), scope=None, planned=False, act_key,
           now_ts=None, can_manage, is_registered, temporary=False, recurrence=None):
    """建一件 Work 并在**同一事务**里派工、定审核、挂关系。返回可直接执行的结果。

    `can_manage(project_ref) -> bool`：调用方在同一事务里给的判权（有没有本项目的 `project.manage`），
    **必传** —— 判据只有那一份，本模块不写第二份、也没有缺省实现。
    """
    require_actor(actor)
    objective = (objective or "").strip()
    _require_objective(objective)
    if type(planned) is not bool:
        raise ResultRefused("invalid_request", "planned 必须是布尔值",
                            en="planned must be a boolean", field="planned")
    params = {"project_ref": project_ref, "objective": objective, "assignee": assignee,
              "review": review, "acceptance": acceptance, "references": list(references or ()),
              "relations": list(relations or ()), "scope": scope}
    if planned:
        params["planned"] = True
    if temporary:
        params["temporary"] = True
    if recurrence is not None:
        params["recurrence"] = recurrence
    replay, digest = storage.action_replay(conn, actor, "work.create", act_key, params)
    if replay is not None:
        return replay, False

    prow = _project_row(conn, project_ref)
    manage = _given(can_manage, project_ref)
    if not manage(project_ref):
        raise ResultRefused("unauthorized_attempt",
                            "%r 在这个项目上没有 project.manage，不能建 Work" % actor,
                            en="%r holds no project.manage on this project and cannot create Work"
                               % actor, project_ref=project_ref, reason_code="not_project_manager",
                            needs="project.manage")
    if conn.execute("SELECT 1 FROM meta WHERE k=?", (PROJECT_ARCHIVE_PREFIX + project_ref,)).fetchone():
        raise ResultRefused("conflict", "项目已归档", en="The project is archived", reason_code="project_archived")
    who = _resolve_person(conn, assignee, "assignee", is_registered)
    mode, reviewer = _review_mode(conn, review, is_registered)
    _require_independent_review(conn, who, reviewer)
    scopes = _scope_list(conn, prow, scope)
    state = WORK_PLANNED if planned else WORK_ACTIVE
    refs, rels = _check_additions(conn, actor, project_ref, references, relations, manage)

    now = now_text(now_ts)
    seq = conn.execute("SELECT COUNT(*) AS n FROM work WHERE project_ref=?",
                       (project_ref,)).fetchone()[0] + 1
    work_ref = "%s/W%d" % (project_ref, seq)
    conn.execute(
        "INSERT INTO work(work_ref, project_ref, objective, acceptance_json, scope_ref,"
        " review_mode, assignee_ref, version, epoch, state, created_at, created_by,"
        " acceptance_text, reviewer_ref, resource_scope_json)"
        " VALUES(?,?,?,'[]',?,?,?,1,1,?,?,?,?,?,?)",
        (work_ref, project_ref, objective, scopes[0], mode, who, state, now, actor,
         acceptance, reviewer, json.dumps(scopes, ensure_ascii=False)))
    _insert_additions(conn, work_ref, refs, rels, actor, now, act_key)
    payload = {"objective": objective, "assignee": who, "reviewer": reviewer, "state": state,
               "review_mode": mode, "scope": scopes, "relations": rels,
               "references": [r["resource"] for r in refs]}
    conn.execute("INSERT INTO work_events(work_ref, op, payload_json, version_after, epoch_after,"
                 " actor, acted_at, act_key) VALUES(?,?,?,1,1,?,?,?)",
                 (work_ref, "work.create",
                  json.dumps(payload, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")), actor, now, act_key))
    result = {"ok": True, "work_ref": work_ref, "version": 1, "state": state,
              "project_ref": project_ref, "objective": objective, "assignee": who,
              "review": {"mode": mode, "reviewer": reviewer}, "scope": scopes,
              "references": refs, "relations": rels, "created_at": now}
    storage.record_action(conn, actor, "work.create", act_key, digest, result, now_ts)
    return result, True


def _given(judge, work_ref, what="管理判据"):
    """调用方**必须**在同一事务里给的判据（有没有本项目的 `project.manage`，不在这里自己算）。

    本模块曾经自带一份兜底（只查 `grants`，无治理身份、无到期、无 scope 覆盖、无岗位现任）：
    它被 `work.list`/`work.get` 真正走着，于是"治理身份在自己的列表里看不到自己在管的项目"
    （实测 `role=managed → 0`，接上 Core 判据后为 1）。判据只能有一份，与 `release.record` 的
    `may_release` 同口径：不给就拒，不猜。
    """
    if not callable(judge):
        raise ResultRefused("invalid_request",
                            "这条入口需要调用方在同一事务里给出%s" % what,
                            en="this entry needs the caller to supply that judgement in the same "
                               "transaction", work_ref=work_ref, reason_code="no_authority_given")
    return judge


# --------------------------------------------------------------------------- references / relations

def _check_additions(conn, actor, project_ref, references, relations, may_read):
    """一批**新增**（资料引用 + 关系）在写之前全验完：`(refs, rels)`。形状由形状自己说明。

    `create` 与 `update(action="references")` 的 `add` 那一半是同一件事，所以只有这一份；
    `update` 的 `remove` / 冲突判定 / 撤回 / 解锁事实不在这里 —— 它换的是已有事实，不是同一段。
    """
    refs = [_check_reference(conn, it, actor) for it in (references or ())]
    rels = [_check_relation(conn, it, actor, project_ref, may_read) for it in (relations or ())]
    return refs, rels


def _insert_additions(conn, work_ref, refs, rels, actor, now, act_key):
    """把验过的一批新增落行：资料三条前进 `inputs`，关系落 `work_relations`。"""
    _insert_inputs(conn, work_ref, refs, actor, now)
    for rel in rels:
        _insert_relation(conn, work_ref, rel, actor, now, act_key)


def _insert_inputs(conn, work_ref, refs, actor, now):
    """材料引用落行 —— `create` 与 `update(references)` 的 `add` 共用这一句。

    `exact_version` 是 NOT NULL：不带版本的引用写空串，读面再按 `or None` 给回"没有版本"。
    """
    for it in refs:
        conn.execute("INSERT INTO inputs(work_ref, ref, kind, exact_version, sub_ref, note,"
                     " recorded_by, acted_at) VALUES(?,?,?,?,?,?,?,?)",
                     (work_ref, it["resource"], "resource", it["version"] or "",
                      it["sub"], it["note"], actor, now))


def _check_reference(conn, item, actor):
    """一条材料引用：`{resource, version?, sub?, note?}`。只收能定位的东西。"""
    if isinstance(item, str):
        item = {"resource": item}
    if not isinstance(item, dict) or not item.get("resource"):
        raise ResultRefused("invalid_request", 'references 每项须为 {"resource", …}',
                            en='each references item must be {"resource", …}', field="references")
    resource = item["resource"]
    if not isinstance(resource, str) or not resource.strip():
        raise ResultRefused("invalid_request", "resource 必须是非空字符串",
                            en="resource must be a non-empty string", field="references")
    return {"resource": resource.strip(), "version": item.get("version"),
            "sub": item.get("sub"), "note": item.get("note") or ""}


def _require_holder(conn, actor, row, zh, work_ref, en=None):
    """执行者那道门（等待/继续、补记资料共用）：本人或本人**当前**持的岗位。"""
    if not _is_holder(conn, actor, row):
        raise ResultRefused("unauthorized_attempt", "%s由当前执行者操作" % zh,
                            en=en or "only the current assignee does this", work_ref=work_ref,
                            reason_code="not_assignee", needs="assignee")


def _require_manage(manage, project_ref, zh, en, work_ref):
    """管理者那道门：四个动作（改派/改审核/改约定/取消）共用一份判据与一种拒绝。"""
    if not manage(project_ref):
        raise ResultRefused("unauthorized_attempt", "只有这个项目的管理者可以" + zh,
                            en="only a manager of this project can " + en, work_ref=work_ref,
                            reason_code="not_project_manager", needs="project.manage")


def _require_objective(objective):
    """目标那一句：`create` 与 `update(edit)` 共用（两处曾各写一遍）。"""
    if not objective:
        raise ResultRefused("invalid_request", "objective 不能为空",
                            en="objective must not be empty", field="objective")


def _rel_text(rel):
    """一段关系的可读写法（两处拒绝共用同一个形状）。"""
    return "%s %s" % (rel["relation"], rel["work"])


def _is_relation(item):
    """`add` / `remove` 里的一项是不是**关系**（`{work, …}`）而不是资料引用（`{resource, …}`）。"""
    return isinstance(item, dict) and "work" in item


def _live_relation(conn, work_ref, rel):
    """同一段关系**现在还在吗**（撤回过的行不算）。`add` 用它拒重复、`remove` 用它定位那一行。"""
    return conn.execute("SELECT id FROM work_relations WHERE work_ref=? AND target_work_ref=?"
                        " AND relation=? AND removed_at IS NULL ORDER BY id DESC LIMIT 1",
                        (work_ref, rel["work"], rel["relation"])).fetchone()


def _insert_relation(conn, work_ref, rel, actor, now, act_key):
    """一条关系落一行 —— `create` 与 `update` 共用这一处（形状由 `_check_relation` 定）。"""
    conn.execute("INSERT INTO work_relations(work_ref, target_work_ref, relation, note,"
                 " actor, acted_at, act_key) VALUES(?,?,?,?,?,?,?)",
                 (work_ref, rel["work"], rel["relation"], rel["note"], actor, now, act_key))


def _check_relation(conn, item, actor, project_ref, may_read):
    """一条关系：`{work, relation?, note?}`。目标 Work 必须存在，且**这一方读得到它**。

    不可读与不存在给同一个回答（不泄露存在性）：否则"关联到一个私密 Work"就成了把私密引用
    写进公开 Work 的通道。
    """
    if not isinstance(item, dict) or set(item) - {"work", "relation", "note"}:
        raise ResultRefused("invalid_request", 'relations 每项须为 {"work","relation","note"?}',
                            en='each relations item must be {"work","relation","note"?}',
                            field="relations")
    target = item.get("work")
    rel = item.get("relation") or "references"
    if rel not in RELATIONS:
        raise ResultRefused("invalid_request", "relation 只能是 %s" % (list(RELATIONS),),
                            en="relation must be one of %s" % (list(RELATIONS),), field="relations")
    if not isinstance(target, str) or not target:
        raise ResultRefused("invalid_request", "relations.work 必须是 Work 引用",
                            en="relations.work must be a Work reference", field="relations")
    other = conn.execute("SELECT * FROM work WHERE work_ref=?", (target,)).fetchone()
    prow = _project_row(conn, other["project_ref"], or_none=True) if other is not None else None
    if other is None or not may_read_work(conn, actor, other, prow, management=may_read):
        raise ResultRefused("not_found", "关联的 Work %r 不存在或你无权读取" % target,
                            en="the related Work %r does not exist or is not readable" % target,
                            field="relations")
    return {"work": target, "relation": rel, "note": item.get("note") or ""}


# --------------------------------------------------------------------------- get

def _summary_many(conn, work_refs):
    refs = list(dict.fromkeys(work_refs))
    counts = dict.fromkeys(refs, 0)
    for chunk in _chunks(refs):
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
                "SELECT work_ref, COUNT(*) AS n FROM reviews WHERE work_ref IN (" + marks + ") GROUP BY work_ref",
                chunk):
            counts[row["work_ref"]] = row["n"]
    usages = _usage_many(conn, refs)
    return {ref: {"review_count": counts[ref], "usage": usages[ref]} for ref in refs}


def get(conn, actor, *, work_ref, now_ts=None, can_manage, history=False, summary=False, loc="zh",
        todo=False, person=None, material=None, source=None, cursor=None):
    """一件 Work 的现状：目标、责任、当前/最终提交、退回意见、参考、关系、角色、能做什么。

    形状是**一层的**：调用方不用再拼第二遍。允许动作按角色算一次（与按钮、与撤回/审核的
    判据同一句话），不在展示层另判。

    `can_manage(project_ref)` = 有没有本项目的 `project.manage`：既是**经理角色**（`your_roles` 与
    `available_actions` 的管理按钮），也是私密项目里"能不能打开"的那一条（本件与关系对端同一句）。
    由调用方在同一事务里给，本模块不自己算。

    `history=True`：多给一份完整履历（事件流、已决定的审核轮次、材料与关系的全部变化）。
    默认不给 —— 履历随历史线性增长，而日常处理靠的是现状、准确提交和最近一次退回。
    `summary=True`：图和抽屉使用现状、审核数和用量，省去材料引用和完整履历。`history` 优先。
    `todo=True`：附带 `runnable_work` 的完整计数和有界预览。
    """
    row = _work_row(conn, work_ref)
    if not _may_read(conn, actor, work_ref, can_manage):
        raise ResultRefused("forbidden", "读不到这件 Work",
                            en="this Work is not readable by you", work_ref=work_ref)
    roles = sorted(_roles_of(conn, actor, row,
                              can_manage=_given(can_manage, work_ref)))
    # 桌上那一份只有开口的 Work 才有：Done/Cancelled 的那一份是**最终**提交（`final_submission`），
    # 同一个事实不在两个键里各说一遍。
    current = current_submission(conn, row["work_ref"]) if row["state"] in (*WORK_OPEN, WORK_PLANNED) else None
    # Done 才有"最终提交"：开口的 Work 那份是**桌上**那一份（current_submission）。
    final = final_submission(conn, row) if row["state"] == WORK_DONE else None
    feedback = _latest_return(conn, work_ref)
    out = {
        "work_ref": row["work_ref"], "project_ref": row["project_ref"],
        "objective": row["objective"], "acceptance": row["acceptance_text"],
        "state": row["state"], "version": row["version"], "epoch": row["epoch"],
        "assignee": row["assignee_ref"], "reviewer": row["reviewer_ref"],
        "review_mode": row["review_mode"],
        "scope": _scopes(row),
        "waiting": _waiting(row),
        "current_submission": _sub_brief(conn, current),
        "final_submission": _sub_brief(conn, final),
        "completion_basis": row["completion_basis"],
        "latest_feedback": feedback,
        "relations": _relations(conn, work_ref, include_reverse=True,
                                 may_read=_other_readable(conn, actor, can_manage)),
        "your_roles": roles,
        "available_actions": _available_actions(conn, row, roles, current, person or actor),
        "created_at": row["created_at"], "created_by": row["created_by"],
    }
    if ("review" in out["available_actions"] and current is not None and feedback is not None
            and feedback["sub_ref"] != current["sub_ref"]):
        out["review_compare_to"] = feedback["sub_ref"]
    if not summary or history or material is not None:
        out["references"] = _references(conn, work_ref)
    if (material is not None or not (summary or history)) and row["state"] in (*WORK_OPEN, WORK_PLANNED):
        relations = out["relations"]
        if any(edge["relation"] == "waits_for" for edge in relations["relations"]) or not relations["relations_complete"]:
            blockers = set(_open_dependencies(conn, [work_ref]).get(work_ref, ()))
            if blockers:
                out["has_blocking_dependencies"] = True
            for edge in relations["relations"]:
                if edge["relation"] == "waits_for" and edge["work"] in blockers:
                    edge["dependency_pending"] = True
            from lib.work_once import waiting_failures
            issues = {run["relation_id"]: run["status"] for run in waiting_failures(conn, work_ref)} if blockers else {}
            for edge in relations["relations"]:
                if status := issues.pop(edge["relation_id"], None):
                    edge["dependency_status"] = status
                    if status == "blocked":
                        edge["assistant_status"] = status
            if issues and "update:references" in out["available_actions"]:
                relations["blocked_private"] = [{"relation_id": ref, "dependency_status": status}
                                                for ref, status in sorted(issues.items())]
    if material is not None or source is not None or cursor is not None:
        return _material_view(conn, out, material, source, cursor)
    if row["state"] in (*WORK_OPEN, WORK_PLANNED) and not (summary or history):
        omitted = _add_handoffs(conn, out["relations"]["relations"])
        if omitted:
            out["relations"]["handoffs_omitted"] = omitted
    if history:
        out_history = _history(conn, work_ref, loc=loc,
                               may_read=_other_readable(conn, actor, can_manage))
        out_history["review_mode"] = row["review_mode"]
        out_history["completion_basis"] = row["completion_basis"]
        out["history"] = out_history
    elif summary:
        out["summary"] = _summary_many(conn, [work_ref])[work_ref]
    if todo:
        out["todo"] = runnable_work(
            conn, actor, now_ts=now_ts, person=person, preview_limit=TODO_PREVIEW_LIMIT)
    return out


def compact_materials(work, *, full_note=None, cursor=None):
    relations = work["relations"]
    relations["relations"].sort(key=lambda edge: (
        not edge.get("dependency_status"), not edge.get("dependency_pending"), not edge.get("final_submission")))
    submissions = (work["current_submission"], work["final_submission"], work.get("submission"))
    start = cursor or 0
    end = start + 20
    more = False
    for container, key in ((relations, "relations"), (relations, "reversed"),
                           (relations, "blocked_private"), (work, "references"),
                           *((submission, "files") for submission in submissions)):
        if not container or key not in container:
            continue
        values = container[key]
        if len(values) > end:
            more = True
            container[key + "_omitted"] = len(values) - end
        container[key] = values[start:end]
    if more and cursor is not None:
        work["next_cursor"] = end
    remaining = 4 * 1024
    for item in (*submissions, *relations["relations"], *work["references"]):
        if item and item is not full_note and item.get("note"):
            encoded = item["note"].encode("utf-8")
            limit = min(600, remaining)
            preview = encoded[:limit].decode("utf-8", errors="ignore")
            if len(encoded) > limit:
                item.update(note=preview, note_omitted=True)
            remaining -= len(preview.encode("utf-8"))


def _material_view(conn, work, material, source, cursor):
    if not isinstance(material, str) or not material.strip():
        raise ResultRefused("invalid_request", "material 须为非空字符串",
                            en="material must be a non-empty string", field="material")
    term = material.strip().casefold()
    if cursor is not None and (type(cursor) is not int or cursor < 0):
        raise ResultRefused("invalid_request", "cursor 须为非负整数",
                            en="cursor must be a nonnegative integer", field="cursor")
    browse = term == "*"
    if source is not None and (not isinstance(source, str) or not source.strip()):
        raise ResultRefused("invalid_request", "source 须为非空字符串",
                            en="source must be a non-empty string", field="source")
    source = source.strip().casefold() if source is not None else None

    def matches(*values):
        return browse or any(term in str(value).casefold() for value in values if value is not None)

    relations = work["relations"]
    view = {"work_ref": work["work_ref"], "relations": {
        "relations": [edge for edge in relations["relations"]
                      if browse or term in (edge["work"].casefold(), edge["relation"], f'relation:{edge["relation_id"]}')],
        "reversed": [edge for edge in relations["reversed"]
                     if browse or term in (edge["work"].casefold(), edge["relation"])],
        "blocked_private": [edge for edge in relations.get("blocked_private", ())
                            if browse or term in ("waits_for", f'relation:{edge["relation_id"]}')],
    }, "references": [ref for ref in work["references"]
                       if matches(ref["resource"], ref["sub"]) or term == f'ref:{ref["seq"]}']}
    if source:
        for edges in view["relations"].values():
            edges.clear()
        view["references"] = [ref for ref in view["references"] if ref.get("sub") and
                              source in (ref["sub"].casefold(), ref["sub"].rsplit("/", 1)[0].casefold())]
    full_note = next((ref for ref in view["references"] if term == f'ref:{ref["seq"]}'), None)
    if full_note is None:
        full_note = next((edge for edge in view["relations"]["relations"]
                          if term == f'relation:{edge["relation_id"]}'), None)
    for key in ("current_submission", "final_submission"):
        submission = work[key]
        if submission and source not in (None, work["work_ref"].casefold(), submission["sub_ref"].casefold()):
            submission = None
        if submission and term == submission["sub_ref"].casefold():
            full_note = submission
        elif submission:
            files = [file for file in submission["files"] if matches(file["ref"])]
            submission = {**submission, "files": files} if files else None
        view[key] = submission
    if browse and source:
        own, _, revision = source.rpartition("/")
        if own == work["work_ref"].casefold() and not any(view[key] for key in ("current_submission", "final_submission")):
            submission = conn.execute(
                "SELECT * FROM subs WHERE work_ref=? AND sub_ref=?",
                (work["work_ref"], f'{work["work_ref"]}/{revision.upper()}')).fetchone()
            if submission is not None:
                view["submission"] = _sub_brief(conn, submission)
    selected = view["relations"]["relations"]
    if selected:
        omitted = _add_handoffs(conn, selected)
        if omitted:
            view["relations"]["handoffs_omitted"] = omitted
    else:
        inputs = _input_edges(relations["relations"])
        children = {edge["work"]: edge for edge in relations["reversed"] if edge["relation"] == "belongs_to"}
        edges = {**children, **inputs}
        if source:
            edges = {ref: edge for ref, edge in edges.items()
                     if source == ref.casefold() or source.rpartition("/")[0] == ref.casefold()}
        for upstream in _completed_inputs(conn, edges):
            ref = upstream["work_ref"]
            submission = final_submission(conn, upstream)
            if not submission or source not in (None, ref.casefold(), submission["sub_ref"].casefold()):
                continue
            if browse and source:
                view["submission"] = _sub_brief(conn, submission)
                break
            by_submission = term == submission["sub_ref"].casefold()
            delivery = _sub_brief(conn, submission, preview=True,
                                  file_match=None if by_submission else lambda file: matches(file["ref"]))
            if delivery["files"] or by_submission:
                group = selected if ref in inputs else view["relations"]["reversed"]
                group.append({**edges[ref], "final_submission": delivery})
    # A reverse Work ID match and a delivery match can point to the same child.
    view["relations"]["reversed"] = list({
        (edge["work"], edge["relation"]): edge for edge in view["relations"]["reversed"]}.values())
    compact_materials(view, full_note=full_note, cursor=cursor or 0)
    return view


def _waiting(row):
    """等待说明：终态残留字段不再冒充有效等待；读不懂的 json 也照实给原文。"""
    if row["state"] in (WORK_DONE, WORK_CANCELLED):
        return None
    raw = row["waiting_json"]
    if not raw:
        return None
    try:
        got = json.loads(raw)
    except ValueError:
        return {"raw": raw}
    return got if isinstance(got, dict) else {"raw": raw}


def _sub_brief(conn, s, *, preview=False, file_match=None):
    """一份提交的摘要：**文件清单在这里**（`ref` / `op` / `exact_version`），正文仍由 `work.read` 给。

    清单只有一个出处 —— `subs.change_set_json`，解析也只走 `work_result.change_set_of`。
    没有它，评审者拿到一份多文件提交就只能靠"猜路径"去读（`work.read` 不给 `path` 时只会说
    "有多个文件，请选一个"）；有了它，读哪一份、哪一版都是明写的。
    """
    if s is None:
        return None
    changes = [c for c in change_set_of(s["change_set_json"] or "[]") if isinstance(c, dict)]
    if file_match is not None:
        changes = [file for file in changes if file_match(file)]
    shown = changes[:4] if preview else changes
    files = [{"ref": c.get("ref"), "op": c.get("op") or WRITE, "exact_version": c.get("exact_version")}
             for c in shown]
    note, source = s["note"] or "", submission_source(conn, s["sub_ref"])
    if preview:
        return {"sub_ref": s["sub_ref"], **submission_handoff(note, source=source),
                "files": files, "omitted_files": len(changes) - len(shown)}
    return {"sub_ref": s["sub_ref"], "seq": s["seq"], "submitted_by": s["submitted_by"],
            "state": s["state"], "created_at": s["created_at"],
            "sub_digest": s["sub_digest"], "note": note,
            **({"source_version": source} if source else {}),
            "files": files,
            "final": bool(s["final"]) if "final" in s.keys() else None}


def _input_edges(relations):
    edges = {edge["work"]: edge for edge in relations if edge["relation"] == "based_on"}
    edges.update((edge["work"], edge) for edge in relations if edge["relation"] == "waits_for")
    return edges


def _completed_inputs(conn, edges, *, recent=False):
    if not edges:
        return []
    # Compare publication and acceptance on the same action ledger, including same-second receipts.
    order = (" ORDER BY (SELECT max(coalesce(a.rowid, s.rowid)) FROM subs s"
             " LEFT JOIN reviews r ON r.work_ref=s.work_ref AND r.sub_ref=s.sub_ref AND r.decision='accept'"
             " LEFT JOIN actions a ON a.actor=coalesce(r.decided_by,s.submitted_by)"
             " AND a.op=CASE WHEN r.act_key IS NULL THEN 'work.publish' ELSE 'work.review' END"
             " AND a.act_key=coalesce(r.act_key,s.act_key)"
             " WHERE s.work_ref=w.work_ref AND s.state IN ('accepted','effective')) DESC" if recent else "")
    return conn.execute("SELECT w.work_ref,w.epoch,w.completion_basis FROM work w WHERE w.state=?"
                        " AND w.work_ref IN (SELECT value FROM json_each(?))" + order,
                        (WORK_DONE, json.dumps(list(edges)))).fetchall()


def _add_handoffs(conn, relations):
    """Default details show the latest hard inputs first, keeping all readable links."""
    edges = _input_edges(relations)
    completed = _completed_inputs(conn, edges, recent=True)
    completed.sort(key=lambda w: edges[w["work_ref"]]["relation"] != "waits_for")
    for work in completed[:HANDOFF_PREVIEW_LIMIT]:
        if delivery := _sub_brief(conn, final_submission(conn, work), preview=True):
            edges[work["work_ref"]]["final_submission"] = delivery
    return max(0, len(completed) - HANDOFF_PREVIEW_LIMIT)


def input_file_refs(conn, relations):
    for work in _completed_inputs(conn, _input_edges(relations)):
        if submission := final_submission(conn, work):
            yield from (file["ref"] for file in change_set_of(submission["change_set_json"])
                        if isinstance(file, dict) and file.get("ref"))


def _references(conn, work_ref):
    """还挂着的材料引用。**投影只有一份**（`work_history.material_changes`），默认读带
    `live_only`：由 SQL 滤掉已撤的，不把历史行取回来再丢。"""
    return _material_changes(conn, work_ref, live_only=True)["live"]


def _may_read(conn, actor, work_ref, may_read):
    """"这一件 Work（按 `work_ref`）我读不读得到" —— 关系两个方向、对端、`get` 都问这一句。

    判据只有 `work_result.may_read_work` 一份；`may_read` 是调用方给的**读权判据**（按项目回答，
    即有没有本项目的 `project.manage`）。这里只替它把行取出来 —— 关系行只带 `work_ref`，不带项目。
    """
    row = _work_row(conn, work_ref, or_none=True)
    if row is None:
        return False
    return may_read_work(conn, actor, row, _project_row(conn, row["project_ref"], or_none=True),
                         management=may_read, holders=_positions_held(conn, actor))


def _other_readable(conn, actor, may_read):
    """给关系投影的"对端读不读得到"：判据仍是 `may_read_work` 一处，这里只替它取行。

    反向关系行里带着另一件 Work 的 `work_ref`。不判就漏：一个只能读公开 Work 的人，会从
    "谁修正了它 / 谁属于它"里读到私密项目那一端的编号（他对那件 Work 本身是 `forbidden`）。

    `may_read` 是调用方在同一事务里给的判据（有没有本项目的 `project.manage`）。
    """
    return lambda work_ref: _may_read(conn, actor, work_ref, may_read)


def _relations(conn, work_ref, *, include_reverse=False, may_read=None):
    return _relations_many(conn, [work_ref], include_reverse=include_reverse, may_read=may_read)[work_ref]


def _relations_many(conn, work_refs, *, include_reverse=False, may_read=None):
    """当前页共用一份关系投影；`live_only` 与两个方向的读权语义不变。"""
    changes = _relation_changes_many(conn, work_refs, live_only=True,
                                     reverse=include_reverse, may_read=may_read)
    result = {}
    for ref, ch in changes.items():
        mine = ch["mine"]
        parents = [row["work"] for row in mine if row["relation"] == "belongs_to"]
        children = [{"work": row["work"], "relation": row["relation"]}
                    for row in ch["toward_me"] if row["relation"] in (
                        "belongs_to", "waits_for", "modifies", "references", "based_on")]
        result[ref] = {"relations": mine, "belongs_to": parents[0] if parents else None,
                       "belongs_to_all": parents, "reversed": children,
                       "relations_complete": ch["mine_complete"],
                       "reversed_complete": ch["toward_me_complete"]}
    return result


def _latest_return(conn, work_ref):
    last = conn.execute("SELECT * FROM reviews WHERE work_ref=? ORDER BY rowid DESC LIMIT 1",
                        (work_ref,)).fetchone()
    return _review_view(last) if last is not None and last["decision"] == "return" else None


def assistant_returned(state, run, feedback):
    return (state == WORK_ACTIVE and run.get("status") == "delivered" and feedback
            and feedback["sub_ref"] == run.get("sub_ref"))


def reported_source(note):
    """Preserve source text from older receipts and ordinary submissions as a claim."""
    is_provenance = re.compile(r"Source: (git:(?:[a-f0-9]{40}|[a-f0-9]{64})|live workspace \(unfrozen\))").fullmatch
    first, separator, result = note.partition("\n\n")
    if separator and (source := is_provenance(first)):
        return result, source[1]
    result, separator, last = note.rpartition("\n\n")
    if separator and (source := is_provenance(last)):
        return result, source[1]
    return note, None


def submission_source(conn, sub_ref):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (ASSIST_SOURCE_PREFIX + sub_ref,)).fetchone()
    return row["v"] if row is not None else None


def preview_note(note, limit):
    return note[:limit - 1] + "…" if len(note) > limit else note


def submission_handoff(note, *, source=None, limit=HANDOFF_NOTE_CHARS):
    metadata = {}
    if source:
        metadata["source_version"] = source
    else:
        note, source = reported_source(note)
        if source:
            metadata["reported_source_version"] = source
    if len(note) > limit:
        metadata["note_truncated"] = True
    return {"note_preview": preview_note(note, limit), **metadata}


def collaboration(conn, actor, parent, can_manage, *, run_prefix, preview_limit=None):
    """Read only authorized direct children. The agent preview omits the graph and usage rollup."""
    ref = parent["work_ref"]
    children = [edge["work"] for edge in parent["relations"]["reversed"]
                if edge["relation"] == "belongs_to" and edge["work"] != ref]
    if not children:
        return [], 0
    rows = conn.execute("SELECT w.*, m.v AS assistant_run FROM work w LEFT JOIN meta m ON m.k=? || w.work_ref"
                        " WHERE w.work_ref IN (SELECT value FROM json_each(?)) ORDER BY w.created_at, w.work_ref",
                        (run_prefix, json.dumps(children))).fetchall()
    entries = []
    waits_for = {edge["work"] for edge in parent["relations"]["relations"] if edge["relation"] == "waits_for"}
    for row in rows:
        child, state = row["work_ref"], row["state"]
        run = json.loads(row["assistant_run"]) if row["assistant_run"] else {}
        feedback = _latest_return(conn, child) if state == WORK_ACTIVE and run.get("status") == "delivered" else None
        status, reason = run.get("status"), run.get("reason")
        if assistant_returned(state, run, feedback):
            status, reason = "returned", "manager_takeover"
        report = run.get("report") or ""
        if status == "blocked" and state != WORK_PLANNED:
            status, reason, report = None, None, ""
        entries.append((row, status, reason, feedback or {}, report))
    detailed = preview_limit is None
    handoffs = {}
    input_edges = {}
    if detailed:
        relations = _relations_many(conn, children, include_reverse=True,
                                    may_read=_other_readable(conn, actor, can_manage))
        usage = _usage_many(conn, children)
    else:
        input_edges = _input_edges(parent["relations"]["relations"])
        handoffs = {ref: edge["final_submission"] for ref, edge in input_edges.items()
                    if edge.get("final_submission")}
        completed = {row["work_ref"]: i for i, row in enumerate(_completed_inputs(conn, children, recent=True))}
        entries.reverse()
        entries.sort(key=lambda item: (
            0 if item[1] == "blocked" and item[0]["work_ref"] in waits_for else
            1 if item[1] in ("returned", "blocked") else
            2 if item[0]["state"] == WORK_DONE else 3,
            completed.get(item[0]["work_ref"], len(completed))))
        entries = entries[:preview_limit]
    internal = {ref, *children}
    result = []
    for row, status, reason, feedback, report in entries:
        child, state = row["work_ref"], row["state"]
        handoff = handoffs.get(child)
        include_preview = state != WORK_DONE or child not in input_edges
        final = final_submission(conn, row) if state == WORK_DONE and include_preview else None
        item = {"work_ref": child, "state": state}
        if include_preview:
            if final:
                preview = submission_handoff(final["note"] or "", limit=RESULT_PREVIEW_CHARS,
                                             source=submission_source(conn, final["sub_ref"]))
                item["result_preview"] = preview.pop("note_preview")
                item.update(preview)
            else:
                item["result_preview"] = preview_note(feedback.get("reason") or report, RESULT_PREVIEW_CHARS)
        if delivery := handoff or final:
            item["final_sub_ref"] = delivery["sub_ref"]
        if status:
            item.update(temporary_worker=True, assistant_status=status)
        if reason:
            item["assistant_reason"] = reason
        if detailed:
            item.update(project_ref=row["project_ref"], objective=row["objective"],
                        assignee=row["assignee_ref"], usage=usage[child])
            for key in ("relations", "reversed"):
                item[key] = [{"work": edge["work"], "relation": edge["relation"]}
                             for edge in relations[child][key]
                             if edge["work"] not in internal and edge["relation"] != "belongs_to"]
        result.append(item)
    return result, len(rows) - len(result)

def _available_actions(conn, row, roles, current, person):
    acts = []
    planned = row["state"] == WORK_PLANNED
    open_ = planned or row["state"] in WORK_OPEN
    terminal = row["state"] in (WORK_DONE, WORK_CANCELLED)
    submitter = None
    if current is not None and (("assignee" in roles and open_)
                                or ("reviewer" in roles and row["state"] == WORK_SUBMITTED)):
        submitter = same_submitter(conn, row["work_ref"], current["sub_ref"], current["submitted_by"], person)
    if "assignee" in roles and (open_ or terminal):
        if open_:
            if current is not None and submitter is True:
                acts.append("withdraw")
            if current is None or can_replace_submission(row["state"], current["final"], submitter):
                if row["state"] != WORK_SUBMITTED:
                    acts.append("save")
                if not planned and not _open_dependencies(conn, [row["work_ref"]]):
                    acts.append("publish")
        # `references` is the documented terminal exception; it is still the
        # same permission and CAS path as any other Work update.
        acts.append("update:references")
        if row["state"] == WORK_ACTIVE:
            acts.append("update:wait")
            if row["waiting_json"]:
                acts.append("update:continue")
    if "reviewer" in roles and can_review_submission(row["state"], current, submitter):
        acts.append("review")
    if planned and {"manager", "assignee"}.intersection(roles):
        acts.append("update:start")
    if "manager" in roles and (open_ or terminal):
        mgr_acts = ("update:assign", "update:reviewer", "update:cancel", "update:references")
        if planned or row["state"] == WORK_ACTIVE:
            mgr_acts = ("update:assign", "update:reviewer", "update:edit", "update:cancel",
                        "update:references")
        elif terminal:
            mgr_acts = ("update:references",)
        acts += [a for a in mgr_acts if a not in acts]
    return acts


def _validate_waits_batch(conn, work_ref, state, add_rels):
    """Validate hard waits_for additions against the graph's actual blocking predecessors."""
    added = [rel for rel in add_rels if rel["relation"] == "waits_for"]
    if not added:
        return
    if state not in (WORK_PLANNED, WORK_ACTIVE):
        raise ResultRefused("conflict", "只有已计划或进行中的 Work 可以新增硬依赖；待审请先退回或撤回",
                            en="only Planned or Active Work may add a hard waits_for; return or withdraw first",
                            work_ref=work_ref, reason_code="dependency_requires_active")
    for rel in added:
        if rel["work"] == work_ref:
            raise ResultRefused("conflict", "Work 不能依赖自己",
                                en="a Work cannot wait for itself",
                                work_ref=work_ref, reason_code="dependency_cycle")
    # Who (still open) waits for this Work, transitively? The index is target_work_ref,
    # so the reverse walk is one recursive query. Finished nodes cannot be part of a live cycle.
    rows = conn.execute(
        "WITH RECURSIVE pred(ref) AS ("
        " SELECT r.work_ref FROM work_relations r JOIN work w ON w.work_ref=r.work_ref"
        "  WHERE r.target_work_ref=? AND r.relation='waits_for' AND r.removed_at IS NULL"
        "  AND w.state NOT IN ('Done','Cancelled')"
        " UNION"
        " SELECT r.work_ref FROM work_relations r JOIN pred p ON r.target_work_ref=p.ref"
        "  JOIN work w ON w.work_ref=r.work_ref"
        "  WHERE r.relation='waits_for' AND r.removed_at IS NULL"
        "  AND w.state NOT IN ('Done','Cancelled'))"
        " SELECT ref FROM pred", (work_ref,)).fetchall()
    predecessors = {r["ref"] for r in rows}
    for rel in added:
        if rel["work"] in predecessors:
            raise ResultRefused("conflict", "这会形成间接依赖环：%s" % _rel_text(rel),
                                en="this would create an indirect waits_for cycle: %s" % _rel_text(rel),
                                work_ref=work_ref, reason_code="dependency_cycle")


# --------------------------------------------------------------------------- update

UPDATE_ACTIONS = {
    "assign": ("assignee", "scope"),
    "start": (),
    "reviewer": ("review",),
    "edit": ("objective", "acceptance"),
    "references": ("add", "remove"),
    "wait": ("reason", "on"),
    "continue": ("note",),
    "cancel": ("reason",),
    "schedule": ("recurrence", "assignee", "scope"),
}


def update(storage, conn, actor, *, work_ref, action, expected_version=None, assignee=None,
           scope=None, review=None, objective=None, acceptance=None, add=None, remove=None,
           reason=None, on=None, note=None, recurrence=None, act_key, now_ts=None, can_manage, is_registered):
    """改派 / 审核安排 / 修改约定 / 补参考与关系 / 等待 / 继续 / 取消。

    每一个动作都在**同一个事务**里：核权 → 核 CAS → 写一处 → 版本 +1 → 写事件 → 记幂等。
    确实变更时返回旧行，供同事务的通知使用。
    """
    if action not in UPDATE_ACTIONS:
        raise ResultRefused("invalid_request", "action 只能是 %s" % sorted(UPDATE_ACTIONS),
                            en="action must be one of %s" % sorted(UPDATE_ACTIONS), field="action")
    given = {k: v for k, v in dict(assignee=assignee, scope=scope, review=review,
                                   objective=objective, acceptance=acceptance, add=add,
                                   remove=remove, reason=reason, on=on, note=note, recurrence=recurrence).items()
             if v is not None}
    extra = set(given) - set(UPDATE_ACTIONS[action])
    if extra:
        raise ResultRefused("invalid_request", "action=%s 不接受字段 %s" % (action, sorted(extra)),
                            en="action=%s does not accept fields %s" % (action, sorted(extra)),
                            field=sorted(extra)[0])
    params = {"work_ref": work_ref, "action": action, "expected_version": expected_version,
              "fields": given}
    replay, digest = storage.action_replay(conn, actor, "work.update", act_key, params)
    if replay is not None:
        return replay, None

    row = _work_row(conn, work_ref)
    prow = _project_row(conn, row["project_ref"])
    if action != "references":
        _require_open(row, work_ref, "修改")
    require_version(row, expected_version, work_ref)
    manage = _given(can_manage, work_ref)
    now = now_text(now_ts)
    sets, payload = {}, {"action": action}
    changed = None

    if action == "assign":
        _require_manage(manage, row["project_ref"], "改派", "reassign", work_ref)
        who = _resolve_person(conn, assignee, "assignee", is_registered)
        _require_independent_review(conn, who, row['reviewer_ref'])
        previous_scopes = _scopes(row)
        scopes = _scope_list(conn, prow, scope) if scope is not None else previous_scopes
        scope_changed = scopes != previous_scopes
        if row["state"] == WORK_SUBMITTED and scope_changed:
            raise ResultRefused(
                "conflict",
                "待审期间不能修改交付范围；请先退回或由提交人撤回后再修改并重新提交",
                en="Cannot change delivery scope while a submission awaits review; return or withdraw it first, then edit and resubmit",
                work_ref=work_ref, state=row["state"], reason_code="submitted_contract_frozen",
            )
        changed = who != row["assignee_ref"] or scope_changed
        sets = {"assignee_ref": who, "scope_ref": scopes[0],
                "resource_scope_json": json.dumps(scopes, ensure_ascii=False)}
        payload.update(to=who, scope=scopes, **{"from": row["assignee_ref"]})
    elif action == "start":
        if not manage(row["project_ref"]):
            _require_holder(conn, actor, row, "开工", work_ref, en="only the assignee or project manager may start this Work")
        from lib.work_once import RUN_PREFIX, read
        if (read(conn, RUN_PREFIX + work_ref) or {}).get("status") == "running":
            raise ResultRefused("conflict", "临时工正在执行这件 Work", en="A temporary worker is running this Work",
                                work_ref=work_ref, reason_code="assistant_running")
        if row["state"] not in (WORK_PLANNED, WORK_ACTIVE):
            raise ResultRefused("conflict", "只有已计划的 Work 可以开工",
                                en="only Planned Work can start", work_ref=work_ref, reason_code="not_planned")
        changed = row["state"] == WORK_PLANNED
        sets = {"state": WORK_ACTIVE}
    elif action == "reviewer":
        _require_manage(manage, row["project_ref"], "改审核安排", "change the reviewer", work_ref)
        mode, reviewer = _review_mode(conn, review, is_registered)
        if mode == "none":
            if row["state"] == WORK_SUBMITTED:
                raise ResultRefused("conflict", "已有待审提交，请换审，或由提交人先撤回再设为免审",
                                    en="A submission awaits review. Assign a reviewer or have the submitter withdraw it first.",
                                    reason_code="pending_review_required", work_ref=work_ref)
            require_text(review, "review")
        _require_independent_review(conn, row['assignee_ref'], reviewer, current_submission(conn, row["work_ref"]))
        changed = mode != row["review_mode"] or reviewer != row["reviewer_ref"]
        sets = {"review_mode": mode, "reviewer_ref": reviewer}
        payload.update(mode=mode, to=reviewer)
    elif action == "edit":
        _require_manage(manage, row["project_ref"], "修改约定", "edit the goal", work_ref)
        if objective is not None:
            if not isinstance(objective, str):
                raise ResultRefused("invalid_request", "objective 必须是非空字符串",
                                    en="objective must be a non-empty string", field="objective")
            objective = objective.strip()
            _require_objective(objective)
            sets["objective"] = objective
        if acceptance is not None:
            if not isinstance(acceptance, str):
                raise ResultRefused("invalid_request", "acceptance 必须是字符串",
                                    en="acceptance must be a string", field="acceptance")
            sets["acceptance_text"] = acceptance
        if not sets:
            raise ResultRefused("invalid_request", "action=%s 没有可应用的变化" % action,
                                en="action=%s has nothing to apply" % action, field="action")
        objective_changed = "objective" in sets and sets["objective"] != row["objective"]
        acceptance_changed = (
            "acceptance_text" in sets
            and (sets["acceptance_text"] or "") != (row["acceptance_text"] or "")
        )
        changed = objective_changed or acceptance_changed
        if row["state"] == WORK_SUBMITTED and changed:
            raise ResultRefused(
                "conflict",
                "待审期间不能修改目标或验收约定；请先退回或由提交人撤回后再修改并重新提交",
                en="Cannot edit objective or acceptance while a submission awaits review; return or withdraw it first, then edit and resubmit",
                work_ref=work_ref, state=row["state"], reason_code="submitted_contract_frozen",
            )
        payload.update(objective=sets.get("objective", row["objective"]),
                       acceptance=sets.get("acceptance_text", row["acceptance_text"]))
    elif action == "references":
        # 判权与其它写动作同一条线：**当前执行者或这个项目的管理者**。它豁免终态（已完成/已取消
        # 仍可把既有事实记准），但不豁免"谁能改"——工具说明里那句"判权与版本核对不变"就是这条。
        if not manage(row["project_ref"]):
            _require_holder(conn, actor, row, "补记/移除资料", work_ref,
                            en="only the current assignee or a manager of this project may change "
                               "the references")
        # 同一次 add/remove 混着"资料引用"与"关系"：形状自己说明是哪一种（`{work,…}` 是关系）。
        # 规格 §3.2 要的就是 `work.update(relations)` 能增能删；不另开动作。整批先验后写。
        # `add` 那一半与 `create` 同一件事：同一个形状校验、同一批落行。
        add_refs, add_rels = _check_additions(
            conn, actor, row["project_ref"],
            [it for it in (add or ()) if not _is_relation(it)],
            [it for it in (add or ()) if _is_relation(it)], manage)
        rm_refs, rm_rels = [], []
        for it in (remove or ()):
            if isinstance(it, dict) and set(it) == {"relation_id"} and type(it["relation_id"]) is int:
                from lib.work_once import waiting_failures
                rid = it["relation_id"]
                if not any(run["relation_id"] == rid for run in waiting_failures(conn, work_ref)):
                    raise ResultRefused("not_found", "没有这条可移除的失效前置",
                                        en="No such unavailable prerequisite on this Work", field="remove")
                rm_rels.append((rid, {"relation": "waits_for", "relation_id": rid}))
                continue
            if _is_relation(it):
                rel = _check_relation(conn, it, actor, row["project_ref"], manage)
                cur = _live_relation(conn, work_ref, rel)
                if cur is None:
                    raise ResultRefused("not_found", "要撤回的关系不存在或已撤回：%s" % _rel_text(rel),
                                        en="the relation to withdraw does not exist or is already "
                                           "withdrawn: %s" % _rel_text(rel), field="remove")
                rm_rels.append((cur["id"], rel))
                continue
            # 与 `add` 走同一个形状校验：这里原先自己 `it.get("resource")`，于是"加的时候
            # 去掉了空白、撤的时候没去掉" —— 同一份输入加得进、撤不掉（`not_found`）。
            ref = _check_reference(conn, it, actor)["resource"]
            cur = conn.execute("SELECT seq FROM inputs WHERE work_ref=? AND ref=? AND removed_at IS NULL"
                               " ORDER BY seq DESC LIMIT 1", (work_ref, ref)).fetchone()
            if cur is None:
                raise ResultRefused("not_found", "要移除的引用不存在或已移除：%r" % ref,
                                    en="the reference to remove does not exist or is already removed: %r"
                                       % ref, field="remove")
            rm_refs.append((cur["seq"], ref))
        removed_waits = {rel["work"] for _, rel in rm_rels if rel["relation"] == "waits_for" and "work" in rel}
        add_rels = [rel for rel in add_rels if not (rel["relation"] == "waits_for"
                                                    and rel["work"] in removed_waits
                                                    and _live_relation(conn, work_ref, rel) is not None)]
        for rel in add_rels:                          # `update` 才有的那一条：不许重复加
            if _live_relation(conn, work_ref, rel) is not None:
                raise ResultRefused("conflict", "这段关系已经在：%s" % _rel_text(rel),
                                    en="this relation is already there: %s" % _rel_text(rel), field="add")
        _validate_waits_batch(conn, work_ref, row["state"], add_rels)
        # 撤回 `waits_for` 之后，"我"是不是真的从**被依赖挡住**变成可续：判据只有既有那一份
        # （`work_runnable._open_dependencies`）—— 撤之前有没有开着的依赖、撤之后还开不开。
        waits_dropped = any(rel["relation"] == "waits_for" for _, rel in rm_rels)
        was_blocked = bool(waits_dropped and _open_dependencies(conn, [work_ref]).get(work_ref))
        _insert_inputs(conn, work_ref, add_refs, actor, now)
        for rel in add_rels:
            _insert_relation(conn, work_ref, rel, actor, now, act_key)
        for seq, _ref in rm_refs:
            conn.execute("UPDATE inputs SET removed_at=? WHERE seq=?", (now, seq))
        for rid, _rel in rm_rels:
            conn.execute("UPDATE work_relations SET removed_at=? WHERE id=?", (now, rid))
        payload.update(added=add_refs, removed=[ref for _, ref in rm_refs],
                       relations_added=add_rels, relations_removed=[rel for _, rel in rm_rels])
        changed = bool(add_refs or rm_refs or add_rels or rm_rels)
        # Removing several edges can make one assignee runnable only once.
        if (was_blocked and assignee_ready(row["state"], row["waiting_json"], False)
                and not _open_dependencies(conn, [work_ref])):
            relation_id, removed = next((rid, rel) for rid, rel in rm_rels if rel["relation"] == "waits_for")
            payload["unblocked"] = [{"work_ref": work_ref, "assignee": row["assignee_ref"],
                                     "reviewer": row["reviewer_ref"], "objective": row["objective"],
                                     "because": "dependency_withdrawn",
                                     "relation_id": relation_id, "version": row["version"] + 1,
                                     **({"restricted": True} if "work" not in removed else {})}]
    elif action in ("wait", "continue"):
        # 与"能不能补记资料"同一个集合（本人 + 当前持岗），这句话也只说一次。
        _require_holder(conn, actor, row, "等待说明" if action == "wait" else "解除等待", work_ref)
        if action in ("wait", "continue") and row["state"] != WORK_ACTIVE:
            raise ResultRefused("conflict", "等待说明只约束 Active 的承办执行；待审请先退回或撤回",
                                en="a wait note constrains Active execution only; return or withdraw first",
                                work_ref=work_ref, reason_code="wait_requires_active")
        for field, value in (("reason", reason), ("on", on)):
            if value is not None and not isinstance(value, str):
                raise ResultRefused("invalid_request", "%s 必须为字符串" % field,
                                    en="%s must be a string" % field, field=field)
        if action == "continue" and not row["waiting_json"]:
            raise ResultRefused("conflict", "当前没有等待说明",
                                en="there is no wait note right now", reason_code="not_waiting")
        waiting = {"reason": reason or "", "by": actor, "at": now}
        if on is not None:
            waiting["on"] = on
        if action == "wait":
            previous = _waiting(row) or {}
            changed = any(waiting.get(key) != previous.get(key) for key in ("reason", "on"))
            if not changed:
                waiting = previous
            elif "key" in previous:
                waiting["key"] = previous["key"]
            sets = {"waiting_json": json.dumps(waiting, ensure_ascii=False)}
            payload.update(waiting=waiting)
            # D3 接线用：跃迁判据需要「改之前是否已在等」。row 是改之前的行，
            # 这里把事实随结果带出（纯数据，不在这里发信 —— 统筹信在 Core 的同一事务里发）。
            payload.update(was_waiting=bool(row["waiting_json"]))
        else:
            changed = True
            sets = {"waiting_json": None}
            payload.update(waiting=None, note=note or "")
    elif action == "schedule":
        _require_manage(manage, row["project_ref"], "定时设置", "schedule", work_ref)
        periodic = work_periodic.read(conn, work_ref)
        if not isinstance(recurrence, dict) or not periodic:
            raise ResultRefused("invalid_request", "请输入周期 Work 设置", en="Recurring Work settings are required")
        if set(recurrence) in ({"paused"}, {"close_cycle"}) and (assignee is not None or scope is not None):
            raise ResultRefused("invalid_request", "请在编辑周期设置时更换承办人或工作区",
                                en="Edit the recurring settings to change the assignee or workspace")
        who = _resolve_person(conn, assignee, "assignee", is_registered) if assignee is not None else row["assignee_ref"]
        old_scope = _scopes(row)
        scopes = _scope_list(conn, prow, scope) if scope is not None else old_scope
        if who != row["assignee_ref"] or scopes != old_scope:
            if periodic.get("active") or row["state"] == WORK_SUBMITTED:
                raise ResultRefused("busy", "本轮完成后才能换承办人或工作区",
                                    en="Wait for this run before changing assignee or workspace")
            _require_independent_review(conn, who, row["reviewer_ref"])
            sets = {"assignee_ref": who, "scope_ref": scopes[0],
                    "resource_scope_json": json.dumps(scopes, ensure_ascii=False)}
            payload.update(to=who, scope=scopes, **{"from": row["assignee_ref"]})
        payload["recurrence"] = recurrence
        changed = True

    elif action == "cancel":
        _require_manage(manage, row["project_ref"], "取消", "cancel", work_ref)
        sets = {"state": WORK_CANCELLED, "waiting_json": None}
        payload.update(reason=reason or "")

    if not sets and action not in ("references", "schedule"):
        raise ResultRefused("invalid_request", "action=%s 没有可应用的变化" % action,
                            en="action=%s has nothing to apply" % action, field="action")
    if changed is False:
        result = {"ok": True, "work_ref": work_ref, "action": action, "version": row["version"],
                  "state": row["state"], "assignee": row["assignee_ref"],
                  "reviewer": row["reviewer_ref"], "waiting": _waiting(row)}
        if action == "wait":
            result["was_waiting"] = bool(row["waiting_json"])
        storage.record_action(conn, actor, "work.update", act_key, digest, result, now_ts)
        return result, None
    # `references` 的变化落在 `inputs`/`work_relations` 行上，不是 `work` 的某一列 —— 版本照样
    # +1（业务动作，读面据"有没有变过"判引用），所以它不参与上面那条"没有变化"的拒绝。
    version = _bump(conn, row, "work." + action, payload, actor, now, act_key, sets)
    after = _work_row(conn, work_ref)
    result = {"ok": True, "work_ref": work_ref, "action": action, "version": version,
              "state": after["state"], "assignee": after["assignee_ref"],
              "reviewer": after["reviewer_ref"], "waiting": _waiting(after)}
    if action == "references":
        result["added"] = payload["added"]
        result["removed"] = payload["removed"]
        result["added_relations"] = payload["relations_added"]
        result["removed_relations"] = payload["relations_removed"]
        if payload.get("unblocked"):
            result["unblocked"] = payload["unblocked"]
    if action == "wait":
        result["was_waiting"] = payload["was_waiting"]
    storage.record_action(conn, actor, "work.update", act_key, digest, result, now_ts)
    if changed is None:
        changed = any(row[key] != value for key, value in sets.items())
    return result, row if changed else None


# --------------------------------------------------------------------------- list

def _overview_roots(conn, visible, project_ref, *, include_revisions=True):
    """Collapse visible Work along its same-project parent and revision links."""
    allowed = set(visible)
    children = {}
    nested = set()
    query = """SELECT r.work_ref, r.target_work_ref FROM work_relations r
               JOIN work child ON child.work_ref = r.work_ref
               JOIN work parent ON parent.work_ref = r.target_work_ref
               WHERE r.removed_at IS NULL AND (r.relation = 'belongs_to' OR (r.relation = 'modifies' AND ?))
                 AND child.project_ref = parent.project_ref"""
    args = [include_revisions]
    if project_ref is not None:
        query += " AND child.project_ref = ?"
        args.append(project_ref)
    for child, parent in conn.execute(query, args):
        if child in allowed and parent in allowed:
            children.setdefault(parent, set()).add(child)
            nested.add(child)

    roots = set()
    seen = set()
    # Visit natural roots first. If an existing cycle leaves a group unreachable,
    # expose an entry point instead of dropping every Work in the group.
    for ref in sorted(visible, key=nested.__contains__):
        if ref in seen:
            continue
        roots.add(ref)
        pending = [ref]
        while pending:
            node = pending.pop()
            if node not in seen:
                seen.add(node)
                pending.extend(children.get(node, ()))
    return roots


def list_work(conn, actor, *, project_ref=None, role=None, state=None, limit=20, cursor=None, top_level=False,
              reviewable=False, summary=False, main_only=False, periodic=None, query=None, person=None, now_ts=None,
              can_manage):
    """我相关的 Work（服务端过滤 + 分页）。`role` 缺省 = assigned + review + managed。

    `role="all"` 是"这个项目里我能打开的每一件"（私密项目逐件判权）。列表里没有的，要么我无权
    打开，要么不符合筛选条件 —— 不会出现"能打开却列不出来"。

    `can_manage(project_ref)` = 有没有本项目的 `project.manage`：既是**经理角色**（`role="managed"`、
    `your_roles`），也是私密项目里"能不能打开"的那一条 —— 读与管同一个判据，不再有只读授权。
    """
    if role is not None and role not in LIST_ROLES:
        raise ResultRefused("invalid_request", "role 只能是 %s" % (list(LIST_ROLES),),
                            en="role must be one of %s" % (list(LIST_ROLES),), field="role")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise ResultRefused("invalid_request", "limit 须为 1..200 的整数",
                            en="limit must be an integer 1..200", field="limit")
    if not isinstance(top_level, bool):
        raise ResultRefused("invalid_request", "top_level 须为布尔值",
                            en="top_level must be a boolean", field="top_level")
    if not isinstance(main_only, bool):
        raise ResultRefused("invalid_request", "main_only 须为布尔值",
                            en="main_only must be a boolean", field="main_only")
    if not isinstance(reviewable, bool):
        raise ResultRefused("invalid_request", "reviewable 须为布尔值",
                            en="reviewable must be a boolean", field="reviewable")
    states = None
    if state is not None:
        states = [state] if isinstance(state, str) else list(state)
        bad = [s for s in states if s not in (WORK_PLANNED, *WORK_OPEN, WORK_DONE,
                                              WORK_CANCELLED)]
        if bad:
            raise ResultRefused("invalid_request",
                                "state 只能是 Planned/Active/Submitted/Done/Cancelled，得到 %s" % bad,
                                en="state must be Planned/Active/Submitted/Done/Cancelled, got %s" % bad,
                                field="state")
    manage = cache(_given(can_manage, project_ref))
    project = cache(lambda ref: _project_row(conn, ref, or_none=True))
    holders = _positions_held(conn, actor)
    where, args = [], []
    if project_ref is not None:
        _project_row(conn, project_ref)
        where.append("project_ref=?")
        args.append(project_ref)
    if periodic is not None:
        if periodic not in ("active", "all"):
            raise ResultRefused("invalid_request", "无效的周期 Work 筛选", en="Invalid recurring Work filter")
        where.append("EXISTS(SELECT 1 FROM meta WHERE k=?||work_ref" +
                     (" AND json_extract(v,'$.paused')=0)" if periodic == "active" else ")"))
        args.append(work_periodic.PREFIX)
        if periodic == "active":
            where.append("state='Active'")
    elif main_only:
        where.append("NOT EXISTS(SELECT 1 FROM meta WHERE k=?||work_ref)")
        args.append(work_periodic.PREFIX)
    if states is not None:
        where.append("state IN (%s)" % ",".join("?" for _ in states))
        args.extend(states)
    if query is not None:
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 200:
            raise ResultRefused("invalid_request", "搜索词须为 1..200 个字符",
                                en="query must contain 1..200 characters", field="query")
        where.append("(lower(work_ref)=lower(?) OR instr(lower(objective),lower(?))>0)")
        args.extend([query.strip()] * 2)
    if reviewable:
        where.append("state=?")
        args.append(WORK_SUBMITTED)
    if reviewable or role in ("assigned", "review"):
        people = sorted(holders | {actor})
        marks = ",".join("?" for _ in people)
        column = "reviewer_ref" if reviewable or role == "review" else "assignee_ref"
        where.append(f"{column} IN ({marks})")
        args.extend(people)
    sql = ("SELECT work_ref, project_ref, assignee_ref, reviewer_ref, state, created_at, version,"
           " COALESCE(waiting_json <> '', 0) AS waiting_json FROM work")
    if where:
        sql += " WHERE " + " AND ".join(where)

    picked = []
    for row in conn.execute(sql + " ORDER BY created_at, work_ref", args):
        mine = _roles_of(conn, actor, row, can_manage=manage, holders=holders)
        is_manager = "manager" in mine
        if role == "all":
            if not may_read_work(conn, actor, row, project(row["project_ref"]),
                                 management=manage, holders=holders):
                continue
        elif not {"assigned": bool(mine & {"assignee"}), "review": bool(mine & {"reviewer"}),
                  "managed": is_manager}.get(role, bool(mine or is_manager)):
            # 四个角色一把尺：`assigned`/`review` 看我在不在那个角色上，`managed` 看管理权，
            # 不给 role 就看"我在这件 Work 上有没有事"。读不到就不是我的。
            continue
        picked.append((row, sorted(mine)))

    if reviewable:
        current_of = current_submissions(conn, (row["work_ref"] for row, roles in picked if "reviewer" in roles))
        candidates = [(row, roles) for row, roles in picked
                      if "reviewer" in roles and row["work_ref"] in current_of]
        submitters = same_submitter_many(
            conn,
            ((row["work_ref"], current_of[row["work_ref"]]["sub_ref"],
              current_of[row["work_ref"]]["submitted_by"]) for row, _ in candidates),
            person or actor)
        picked = [(row, roles) for row, roles in candidates if can_review_submission(
            row["state"], current_of[row["work_ref"]],
            submitters[(row["work_ref"], current_of[row["work_ref"]]["sub_ref"])])]

    if (top_level or main_only) and picked:
        roots = _overview_roots(conn, [row["work_ref"] for row, _ in picked], project_ref,
                                include_revisions=not main_only)
        picked = [(row, roles) for row, roles in picked if row["work_ref"] in roots]

    total = len(picked)
    start = 0
    if cursor is not None:
        anchor = _work_row(conn, cursor, or_none=True) if isinstance(cursor, str) else None
        if (anchor is None or (project_ref is not None and anchor["project_ref"] != project_ref)
                or not may_read_work(conn, actor, anchor, project(anchor["project_ref"]),
                                     management=manage, holders=holders)):
            raise ResultRefused("invalid_request", "此续页位置不可用，请省略 cursor 重新列出",
                                en="This cursor is unavailable. Omit cursor to start the list again.", field="cursor")
        # The anchor may have left the current filter since the previous page.
        start = bisect_right(picked, (anchor["created_at"], anchor["work_ref"]),
                             key=lambda item: (item[0]["created_at"], item[0]["work_ref"]))
    page = picked[start:start + limit]
    page_refs = [row["work_ref"] for row, _ in page]
    # Authorization, totals and cursor order use the lightweight rows. Only the page needs the text.
    objectives = dict(conn.execute(
        "SELECT work_ref, objective FROM work WHERE work_ref IN (SELECT value FROM json_each(?))",
        (json.dumps(page_refs),))) if page_refs else {}
    if not reviewable:
        current_of = current_submissions(conn, page_refs)
    items = [{"work_ref": row["work_ref"], "project_ref": row["project_ref"],
              "objective": objectives[row["work_ref"]], "state": row["state"],
              "assignee": row["assignee_ref"], "reviewer": row["reviewer_ref"],
              "waiting": row["state"] not in (WORK_DONE, WORK_CANCELLED)
                         and bool(row["waiting_json"]), "your_roles": roles,
              "pending_submission": (current_of[row["work_ref"]]["sub_ref"]
                                     if row["work_ref"] in current_of else None),
              "version": row["version"]}
             for row, roles in page]
    if summary:
        refs = [item["work_ref"] for item in items]
        summaries = _summary_many(conn, refs)
        relations = _relations_many(conn, refs, include_reverse=True,
                                    may_read=_other_readable(conn, actor, manage))
        for item in items:
            item["summary"] = summaries[item["work_ref"]]
            item["relations"] = relations[item["work_ref"]]
    more = start + limit < total
    return {"items": items, "total": total, "has_more": more,
            "next_cursor": items[-1]["work_ref"] if more and items else None}


# --------------------------------------------------------------------------- withdraw

def withdraw(storage, conn, actor, *, work_ref, sub_ref, expected_version=None, act_key,
             now_ts=None, person=None):
    """撤回本人仍在待审的提交。判据是"是不是我的"，与审核的"不能审自己的"同一个比较。"""
    params = {"work_ref": work_ref, "sub_ref": sub_ref, "expected_version": expected_version}
    replay, digest = storage.action_replay(conn, actor, "work.withdraw", act_key, params)
    if replay is not None:
        return replay, None
    row = _work_row(conn, work_ref)
    current = _require_current_sub(conn, row, sub_ref)
    if same_submitter(conn, work_ref, sub_ref, current["submitted_by"], person) is not True:
        raise ResultRefused("unauthorized_attempt", "只能撤回本人的提交",
                            en="you can only withdraw your own submission",
                            sub_ref=sub_ref, reason_code="not_submitter", needs="submitter")
    _require_open(row, work_ref, "撤回")
    require_version(row, expected_version, work_ref)
    now = now_text(now_ts)
    conn.execute("UPDATE subs SET state=? WHERE sub_ref=?", ("withdrawn", sub_ref))
    sets = {"state": row["state"]}
    if row["state"] == WORK_SUBMITTED:
        sets = {"state": WORK_ACTIVE, "waiting_json": None}
    version = _bump(conn, row, "work.withdraw", {"sub_ref": sub_ref}, actor, now, act_key, sets)
    result = {"ok": True, "work_ref": work_ref, "sub_ref": sub_ref, "version": version,
              "state": sets["state"]}
    storage.record_action(conn, actor, "work.withdraw", act_key, digest, result, now_ts)
    return result, row
