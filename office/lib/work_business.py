"""Work 的业务链 —— 派工（create）、读现状（get）、改约定与关系（update）、列表（list）。"""
import json

from lib import project_tree, work_schedule
import re
from functools import cache
from bisect import bisect_left, bisect_right

from lib.position import archived_recipients
from lib.fields import BOOL, TEXT, between, fields, one_of, optional
from storage import PROJECT_ARCHIVE_PREFIX

from work_history import (history as _history, material_changes as _material_changes,
                          relation_changes_many as _relation_changes_many, review_view as _review_view, rounds as _rounds,
                          usage_many as _usage_many)
from work_result import (ResultRefused, WRITE, change_set_of, may_read_work,
                         now_text, final_submission, latest_result, require_actor, require_text,
                         require_version, _project_row, _scope_list, _scopes, _work_row, _chunks,
                         current_submission, current_submissions, responsible_people)
from work_flow import (WORK_ACTIVE, WORK_SUBMITTED, WORK_DONE, WORK_CANCELLED,
                       _require_current_sub,
                       _require_open, _bump, _is_holder, end_waits, next_round, not_done_after_all, release_dependents, round_ask, waiting_on)
from work_runnable import (TODO_PREVIEW_LIMIT, WORK_PLANNED, WORK_OPEN, _open_dependencies, principals,
                           assignee_ready, can_replace_submission, can_review_submission,
                           runnable_work, same_submitter, same_submitter_many, small_under_way)

#: 一件 Work 接着哪件做、用到哪件的成果：`based_on`，图上画成来源 → 后续。`related` 是以前记的“只是相关”，不画。
#: 归属（`belongs_to`）和等待（`waits_for`）存在同一张表里，但各有自己的入口：归属写 `parent_work_ref`，等待用 wait / continue。
LINKS = ("based_on", "related")
#: `assignee` 填它就交给临时工，`parent_work_ref` 填它就是一件新的大 Work。
NEW_WORK = "new"
#: 列表能筛的角色。`all` 是"我能看到的每一件"，逐项判权。
LIST_ROLES = ("assigned", "review", "managed", "all")
RESULT_PREVIEW_CHARS = 240
HANDOFF_NOTE_CHARS = 600
RESULT_NOTE_CHARS = 3000      # In the letter that brings a result: most fit, so nobody has to open the Work for the rest.
ASSIST_SOURCE_PREFIX = "work.submission.source:"
HANDOFF_PREVIEW_LIMIT = 5


# --------------------------------------------------------------------------- 共用取行

def _roles_of(conn, actor, row, *, can_manage, holders=None):
    """我在这件 Work 上是什么角色：`assignee` / `reviewer` / `manager` 的子集。"""
    roles = set()
    if holders is None:
        holders = principals(conn, actor)
    if row["assignee_ref"] in holders:
        roles.add("assignee")
    if row["reviewer_ref"] in holders:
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
                            en="Responsibility address %r is not registered" % name, field=what, no_such=name,
                            reason_code="position_unregistered" if position_only else "box_unregistered")
    return name


def _review_mode(conn, reviewer, is_registered):
    if reviewer in (None, "", "none"):
        return "none", None
    return "reviewer", _resolve_person(conn, reviewer, "review", is_registered)


def _require_independent_review(conn, assignee, reviewer, pending=None, *, temporary=False):
    if not reviewer:
        return
    people = responsible_people(conn, (reviewer, assignee))
    holder = people[reviewer]
    if (assignee == reviewer or (holder and people[assignee] == holder)
            or (pending is not None and holder and same_submitter(
                conn, pending['work_ref'], pending['sub_ref'], pending['submitted_by'], holder) is not False)):
        if temporary:
            raise ResultRefused("conflict", "临时工的结果会直接交回给你，由你检查。去掉 reviewer 再建一次；要请别人审核时才写",
                                en="A temporary worker's result comes back to you to check. Create it again without"
                                   " reviewer; name one only if someone else must review it.",
                                reason_code="self_review")
        raise ResultRefused("conflict", "请指定独立的审核人，承办人和提交人不能自审",
                            en="Choose an independent reviewer. The assignee or submitter cannot review their own work.",
                            reason_code="self_review")


# --------------------------------------------------------------------------- create

def create(storage, conn, actor, *, project_ref, objective, assignee, review=None,
           acceptance=None, references=(), relations=(), scope=None, planned=False, act_key,
           now_ts=None, can_manage, is_registered, temporary=False, recurrence=None, parent_work_ref=None, outcome=None):
    """建一件 Work 并在**同一事务**里派工、定审核、归位、挂关系。返回可直接执行的结果。

    `parent_work_ref`：它为哪件大 Work 而做；不填或 `new` 就是一件新的大 Work。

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
    if parent_work_ref is not None:
        params["parent_work_ref"] = parent_work_ref
    if planned:
        params["planned"] = True
    if outcome:                                    # Delivered in the same call: `Core.work_create`.
        params["result"] = outcome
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
        raise not_a_manager(project_ref)
    _require_project_in_use(conn, project_ref)
    who = _resolve_person(conn, assignee, "assignee", is_registered)
    mode, reviewer = _review_mode(conn, review, is_registered)
    _require_independent_review(conn, who, reviewer, temporary=temporary)
    scopes = _scope_list(conn, prow, scope)
    state = WORK_PLANNED if planned else WORK_ACTIVE
    parent = _parent(conn, actor, parent_work_ref, manage, project_ref)
    refs, rels = _check_additions(conn, actor, [*(references or ()), *(relations or ())], manage)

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
    if parent:
        _insert_relation(conn, work_ref, {"work": parent, "relation": "belongs_to", "note": ""}, actor, now, act_key)
    payload = {"objective": objective, "assignee": who, "reviewer": reviewer, "state": state,
               "review_mode": mode, "scope": scopes, "relations": rels, "parent_work_ref": parent,
               "references": [r["resource"] for r in refs]}
    conn.execute("INSERT INTO work_events(work_ref, op, payload_json, version_after, epoch_after,"
                 " actor, acted_at, act_key) VALUES(?,?,?,1,1,?,?,?)",
                 (work_ref, "work.create",
                  json.dumps(payload, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")), actor, now, act_key))
    result = {"ok": True, "work_ref": work_ref, "version": 1, "state": state,
              "project_ref": project_ref, "objective": objective, "assignee": who,
              "review": {"mode": mode, "reviewer": reviewer}, "scope": scopes,
              "references": refs, "relations": rels, "created_at": now,
              **({"parent_work_ref": parent} if parent else {})}
    storage.record_action(conn, actor, "work.create", act_key, digest, result, now_ts)
    return result, True


def _given(judge, work_ref, what="管理判据"):
    """调用方**必须**在同一事务里给的判据（有没有本项目的 `project.manage`，不在这里自己算）。"""
    if not callable(judge):
        raise ResultRefused("invalid_request",
                            "这条入口需要调用方在同一事务里给出%s" % what,
                            en="this entry needs the caller to supply that judgement in the same "
                               "transaction", work_ref=work_ref, reason_code="no_authority_given")
    return judge


# --------------------------------------------------------------------------- references / relations

def _require_project_in_use(conn, project_ref):
    if conn.execute("SELECT 1 FROM meta WHERE k=?", (PROJECT_ARCHIVE_PREFIX + project_ref,)).fetchone():
        raise ResultRefused("conflict", "项目已归档，先恢复它", en="The project is archived. Restore it first", reason_code="project_archived")


def _project_of(work_ref):
    return work_ref.partition("/")[0]


def _is_for(conn, work_ref):
    row = conn.execute("SELECT target_work_ref FROM work_relations WHERE work_ref=? AND relation='belongs_to'"
                       " AND removed_at IS NULL ORDER BY id DESC LIMIT 1", (work_ref,)).fetchone()
    return row and row[0]


def big_of(conn, work_ref):
    """The big Work a Work stands for in its own project: itself, or the one it is a step of.

    Each project has these two layers. A Work handed to a sub-project is a step of a big Work in the project above and a
    big Work in its own, where it can have steps again."""
    seen = set()
    while work_ref not in seen:
        seen.add(work_ref)
        above = _is_for(conn, work_ref)
        if above is None or _project_of(above) != _project_of(work_ref):
            break
        work_ref = above
    return work_ref


def added_after_delivery(conn, step, big):
    """Whether this step was asked for once the big Work had been delivered: whoever wanted it had seen the result."""
    return conn.execute(
        "SELECT 1 FROM work_events delivered WHERE delivered.work_ref=? AND delivered.op='work.publish'"
        " AND json_extract(delivered.payload_json,'$.final') AND delivered.seq<"
        "(SELECT seq FROM work_events WHERE work_ref=? AND op='work.create')", (big, step)).fetchone() is not None


def _readable_big(conn, actor, ref, may_read, field):
    """给了小 Work 的编号，就算它那件大 Work。"""
    big = big_of(conn, _readable_work(conn, actor, ref, may_read, field))
    return _readable_work(conn, actor, big, may_read, field)


def _readable_work(conn, actor, ref, may_read, field):
    """不可读与不存在给同一个回答，不泄露存在性。"""
    row = conn.execute("SELECT * FROM work WHERE work_ref=?", (ref,)).fetchone() if isinstance(ref, str) else None
    if row is None or not may_read_work(conn, actor, row, management=may_read):
        raise ResultRefused("not_found", "Work %r 不存在或你无权读取" % (ref,),
                            en="Work %r does not exist or is not readable" % (ref,), field=field)
    return ref


def _parent(conn, actor, ref, manage, project):
    """The big Work this one is for. One in another project takes a say there, or a project above: what is under it is
    shown there, and its people are told when it is done."""
    if ref in (None, NEW_WORK):
        return None
    big = _readable_big(conn, actor, ref, manage, "parent_work_ref")
    there = _project_of(big)
    if there != project and not manage(there) and there not in project_tree.above(conn, project):
        raise ResultRefused("forbidden", "%s 是 %s 的，你不管那个项目，不能把活归到它下面。用到它的成果就把编号写进 references" % (big, there),
                            en="%s belongs to %s, which you do not manage, so nothing can be put under it. To use its result, put its ID in references" % (big, there),
                            field="parent_work_ref", reason_code="parent_not_yours")
    return big


def _move(conn, row, parent, actor, manage, now, act_key):
    """Put a Work under another big one, or make it big. Its own steps come along: there are only two layers."""
    ref = row["work_ref"]
    above = parent
    while above and above != ref:       # In another project, the one it would go under may itself be for this one.
        above = _is_for(conn, above)
        above = above and big_of(conn, above)
    if above:
        raise ResultRefused("conflict", "%s 不能归在自己或自己的小 Work 下面" % ref,
                            en="%s cannot go under itself or one of its own steps" % ref,
                            work_ref=ref, reason_code="parent_is_itself")
    live = conn.execute("SELECT work_ref, target_work_ref FROM work_relations WHERE relation='belongs_to'"
                        " AND removed_at IS NULL AND (work_ref=? OR (? AND target_work_ref=?))",
                        (ref, parent is not None, ref)).fetchall()
    if [edge["target_work_ref"] for edge in live if edge["work_ref"] == ref] == ([parent] if parent else []):
        return False
    within = parent is None or _project_of(parent) == _project_of(ref)
    if within and parent and (given := next((edge["target_work_ref"] for edge in live if edge["work_ref"] == ref
                                             and _project_of(edge["target_work_ref"]) != _project_of(ref)), None)):
        seen = _may_read(conn, actor, given, manage)
        raise ResultRefused("conflict", "%s 是为%s做的，挪到 %s 下面，那边就看不到它了。反过来把 %s 归到它下面；真要断开，先把它的 parent_work_ref 改成 new"
                            % (ref, " %s " % given if seen else "上级项目", parent, parent),
                            en="%s is for %s, which would lose sight of it under %s. Put %s under it instead; to cut it off, first set its parent_work_ref to new"
                               % (ref, given if seen else "the project above", parent, parent), work_ref=ref, reason_code="handed_down")
    # Going to another project it stays a big Work in its own, and keeps its steps.
    moving = list(dict.fromkeys((ref, *(edge["work_ref"] for edge in live if within))))
    for moved in moving:
        conn.execute("UPDATE work_relations SET removed_at=? WHERE work_ref=? AND relation='belongs_to'"
                     " AND removed_at IS NULL", (now, moved))
        if parent:
            _insert_relation(conn, moved, {"work": parent, "relation": "belongs_to", "note": ""}, actor, now, act_key)
    # A big Work does not come from its own steps. What the moved ones used stays, the new parent's result too.
    conn.execute("UPDATE work_relations SET removed_at=? WHERE removed_at IS NULL AND relation IN (SELECT value FROM json_each(?))"
                 " AND work_ref=? AND target_work_ref IN (SELECT value FROM json_each(?))",
                 (now, json.dumps(list(LINKS)), parent, json.dumps(moving)))
    return True


def moved_with(conn, work_ref, actor, act_key):
    """What one move took along: the Work itself and its steps."""
    return [work_ref, *(row[0] for row in conn.execute(
        "SELECT work_ref FROM work_relations WHERE relation='belongs_to' AND actor=? AND act_key=? AND work_ref<>? ORDER BY id",
        (actor, act_key, work_ref)))]


def open_steps(conn, work_ref, readable):
    """The small Work under this one that nobody has finished, as far as the reader may see it."""
    return [dict(row) for row in conn.execute(
        "SELECT w.work_ref, w.state, w.assignee_ref AS assignee, substr(w.objective, 1, 80) AS objective"
        " FROM work_relations r JOIN work w ON w.work_ref=r.work_ref WHERE r.target_work_ref=? AND r.relation='belongs_to'"
        " AND r.removed_at IS NULL AND w.state NOT IN (?,?) ORDER BY w.rowid", (work_ref, WORK_DONE, WORK_CANCELLED))
            if readable(row["work_ref"])]


def _check_additions(conn, actor, items, may_read, *, source=None):
    """一批**新增**在写之前全验完：`(refs, rels)`。资料和别的 Work 写在同一个列表里，写编号的就是关系。

    `create` 与 `update(action="references")` 的 `add` 那一半是同一件事，所以只有这一份；
    `update` 的 `remove` / 冲突判定 / 撤回 / 解锁事实不在这里 —— 它换的是已有事实，不是同一段。
    """
    links = [(it, _link_of(it)) for it in items]
    refs, rels = [_check_reference(conn, it, actor) for it, link in links if link is None], {}
    for _, link in links:
        if link is None:
            continue
        rel = _check_relation(conn, link, actor, may_read)
        if source in (rel["work"], big_of(conn, rel["work"])):
            raise ResultRefused("invalid_request", "%s 就是它自己，或是它自己的小 Work，不用记关系" % rel["work"],
                                en="%s is this Work or one of its own steps and needs no link" % rel["work"], field="references")
        rels.setdefault((rel["work"], rel["relation"]), rel)
    return refs, list(rels.values())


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


def not_a_manager(project_ref=None):
    """Said to whoever tries to create Work without managing the project: what to do instead."""
    return ResultRefused("unauthorized_attempt",
                         "只有项目的经理能建 Work。请经理派给你（office_lookup 写着经理是谁），或申请一个经理岗位。",
                         en="Only a manager of the project creates Work. Ask its manager to assign it to you (office_lookup shows who), "
                            "or request a manager position.",
                         project_ref=project_ref, reason_code="not_project_manager", needs="project.manage")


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


_WORK_ID = re.compile(r"\s*(prj-\d+/W\d+)\s*", re.ASCII)


def _link_of(item):
    """A material that is another Work, as `{work, relation?, note?}`: its ID alone, `{resource: ID, note?}`, or that shape itself."""
    if isinstance(item, dict) and "work" in item:
        return {**item, **({"relation": "based_on"} if item.get("relation") == "modifies" else {})}      # It was a kind of its own before.
    plain = item if isinstance(item, dict) else {"resource": item}
    if set(plain) <= {"resource", "note"} and isinstance(plain.get("resource"), str) and (named := _WORK_ID.fullmatch(plain["resource"])):
        return {"work": named[1], **({"note": plain["note"]} if plain.get("note") else {})}
    return None


_AWAITED = re.compile(r"\s*(prj-\d+/W\d+)(?:\s*(?:[,，、和&+]|and\b))?", re.ASCII)


def awaited_works(on):
    """The Work a wait opens with: "prj-1/W2 (the totals)" waits for that Work, "the boss, about prj-1/W2" for a person."""
    refs, at = [], 0
    while isinstance(on, str) and (found := _AWAITED.match(on, at)):
        refs.append(found[1])
        at = found.end()
    return list(dict.fromkeys(refs))


def _live_relation(conn, work_ref, rel):
    """同一段关系**现在还在吗**（撤回过的行不算）。`add` 用它拒重复。"""
    return conn.execute("SELECT id FROM work_relations WHERE work_ref=? AND target_work_ref=?"
                        " AND relation=? AND removed_at IS NULL ORDER BY id DESC LIMIT 1",
                        (work_ref, rel["work"], rel["relation"])).fetchone()


def _insert_relation(conn, work_ref, rel, actor, now, act_key):
    """一条关系落一行 —— `create` 与 `update` 共用这一处（形状由 `_check_relation` 定）。"""
    conn.execute("INSERT INTO work_relations(work_ref, target_work_ref, relation, note,"
                 " actor, acted_at, act_key) VALUES(?,?,?,?,?,?,?)",
                 (work_ref, rel["work"], rel["relation"], rel["note"], actor, now, act_key))


def _check_relation(conn, item, actor, may_read):
    """一条关系：`{work, relation?, note?}`，不写哪种就是用到、接着那一件。"""
    if set(item) - {"work", "relation", "note"}:
        raise ResultRefused("invalid_request", 'references 里的 Work 写编号，要加说明写 {"resource": 编号, "note"}',
                            en='name a Work in references by its ID, or as {"resource": ID, "note"} to say more',
                            field="references")
    rel = item.get("relation") or "based_on"
    if rel not in LINKS:
        raise ResultRefused("invalid_request", "references 里只写编号就行。归在哪件下面写 parent_work_ref，等待用 action=wait",
                            en="in references a Work needs only its ID. Where it sits is parent_work_ref; waiting is action=wait",
                            field="references")
    return {"work": _readable_work(conn, actor, item.get("work"), may_read, "references"),
            "relation": rel, "note": item.get("note") or ""}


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
    """一件 Work 的现状：目标、责任、当前/最终提交、退回意见、参考、关系、角色、能做什么。"""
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
        "completion_basis": row["completion_basis"] if row["state"] == WORK_DONE else None,
        **_round_view(conn, row),
        "latest_feedback": feedback,
        "relations": _relations(conn, work_ref, include_reverse=True,
                                 may_read=_other_readable(conn, actor, can_manage)),
        "your_roles": roles,
        "available_actions": _available_actions(conn, row, roles, current, person or actor),
        "created_at": row["created_at"], "created_by": row["created_by"],
    }
    big = big_of(conn, work_ref)
    if (big := big if big != work_ref else _is_for(conn, work_ref)) and _may_read(conn, actor, big, can_manage):
        out["parent_work_ref"] = big
    if ("review" in out["available_actions"] and current is not None and feedback is not None
            and feedback["sub_ref"] != current["sub_ref"]):
        out["review_compare_to"] = feedback["sub_ref"]
    if not summary or history or material is not None:
        out["references"] = _references(conn, work_ref)
    if row["state"] in (*WORK_OPEN, WORK_PLANNED):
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
        if row["epoch"] > 1:
            out["summary"]["rounds"] = _rounds(conn, work_ref)
        if big_of(conn, work_ref) == work_ref:
            _between_big(conn, {work_ref: out["relations"]}, _other_readable(conn, actor, can_manage), both=True)
        edges = out["relations"]["relations"] + out["relations"]["reversed"]        # the App shows what each link is
        if row["state"] == WORK_ACTIVE:
            readable = _other_readable(conn, actor, can_manage)
            out["small_waits"] = [wait for wait in small_waits(conn, [work_ref]).get(work_ref, ()) if readable(wait["work"])]
        waits = out.get("small_waits", [])
        titles = _titles(conn, edges + waits)
        for edge in edges:
            edge["objective"] = titles.get(edge["work"], "")
        for wait in waits:
            wait["on"] = wait["on"] or titles.get(wait["work"], "")
    if todo:
        out["todo"] = runnable_work(
            conn, actor, now_ts=now_ts, person=person, preview_limit=TODO_PREVIEW_LIMIT)
    return out


def _round_view(conn, row):
    """For a Work done more than once: which round this is, what it is to do, and what the one before delivered."""
    if row["epoch"] == 1:
        return {}
    last = latest_result(conn, row) if row["state"] != WORK_DONE else None
    ask = round_ask(conn, row["work_ref"])
    before = _sub_brief(conn, last, preview=True)
    if last is not None and (said := accepted_with(conn, last["sub_ref"])):
        before["review"] = preview_note(said, HANDOFF_NOTE_CHARS)
    return {"round": row["epoch"], **({"round_task": ask} if ask else {}), **({"last_round": before} if before else {})}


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
        if item and item is not full_note and item.get("review"):
            item["review"] = preview_note(item["review"], HANDOFF_NOTE_CHARS)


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
    # One of its earlier submissions, such as that of a round before this one: its files with source, its whole note as material.
    own, _, revision = ((source or "") if browse else term).rpartition("/")
    if own == work["work_ref"].casefold() and not any(view[key] for key in ("current_submission", "final_submission")):
        submission = conn.execute(
            "SELECT * FROM subs WHERE work_ref=? AND sub_ref=?",
            (work["work_ref"], f'{work["work_ref"]}/{revision.upper()}')).fetchone()
        if submission is not None:
            view["submission"] = _sub_brief(conn, submission)
            full_note = full_note if browse else view["submission"]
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
            submission = latest_result(conn, upstream)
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


def small_waits(conn, refs):
    """Of these Work, those whose small Work under way all wait, and for what in the end: {work_ref: [{"work", "on"}]}.
    `on` is what a small Work itself waits for; without it, `work` is the Work that others there wait for.

    For the App only, and read off each time: reminders and wakes go by `work_runnable`, and nobody has to end
    a wait that is over once one of the small Work moves on."""
    small, out = small_under_way(conn, refs), {}
    blocked = _open_dependencies(conn, [row["work_ref"] for row in small])
    for big in {row["big"] for row in small}:
        waits = {row["work_ref"]: _waiting(row) for row in small if row["big"] == big}
        if all(wait or ref in blocked for ref, wait in waits.items()):
            found = out[big] = {}
            for ref, wait in waits.items():
                if wait:
                    found[ref] = wait.get("on") or wait.get("reason") or wait.get("raw")
                found.update({other: None for other in blocked.get(ref, ()) if other not in waits})
    return {big: [{"work": ref, "on": on} for ref, on in found.items()] for big, found in out.items()}


def on_hold(conn, active):
    """Of these Active Work rows, the ones the App calls waiting, whatever it is that keeps them waiting."""
    held = {row["work_ref"] for row in active if row["waiting_json"]}
    rest = [row["work_ref"] for row in active if row["work_ref"] not in held]
    return {*held, *_open_dependencies(conn, rest), *small_waits(conn, rest)}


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
            "final": bool(s["final"]) if "final" in s.keys() else None,
            **({"review": said} if (said := accepted_with(conn, s["sub_ref"])) else {})}


def accepted_with(conn, sub_ref):
    """What the reviewer wrote on accepting this submission; empty if nothing, or if nobody reviewed it."""
    row = conn.execute("SELECT reason FROM reviews WHERE sub_ref=? AND decision='accept' ORDER BY rowid DESC LIMIT 1",
                       (sub_ref,)).fetchone()
    return (row["reason"] or "").strip() if row else ""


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
    return conn.execute("SELECT w.work_ref,w.state,w.epoch,w.completion_basis FROM work w WHERE (w.state=? OR w.epoch>1)"
                        " AND w.work_ref IN (SELECT value FROM json_each(?))" + order,
                        (WORK_DONE, json.dumps(list(edges)))).fetchall()


def _add_handoffs(conn, relations):
    """Default details show the latest hard inputs first, keeping all readable links."""
    edges = {ref: edge for ref, edge in _input_edges(relations).items() if not edge.get("dependency_pending")}
    completed = _completed_inputs(conn, edges, recent=True)
    completed.sort(key=lambda w: edges[w["work_ref"]]["relation"] != "waits_for")
    for work in completed[:HANDOFF_PREVIEW_LIMIT]:
        if delivery := _sub_brief(conn, latest_result(conn, work), preview=True):
            edges[work["work_ref"]]["final_submission"] = delivery
    return max(0, len(completed) - HANDOFF_PREVIEW_LIMIT)


def _references(conn, work_ref):
    """还挂着的材料引用。**投影只有一份**（`work_history.material_changes`），默认读带
    `live_only`：由 SQL 滤掉已撤的，不把历史行取回来再丢。"""
    return _material_changes(conn, work_ref, live_only=True)["live"]


def _may_read(conn, actor, work_ref, may_read):
    """`may_read_work` 按编号问：关系行只带 `work_ref`。`may_read` 回答有没有某项目的 `project.manage`。"""
    return may_read_work(conn, actor, _work_row(conn, work_ref, or_none=True), management=may_read)


def _other_readable(conn, actor, may_read):
    """给关系投影的"对端读不读得到"：判据仍是 `may_read_work` 一处，这里只替它取行。

    反向关系行里带着另一件 Work 的 `work_ref`。不判就漏：一个只能读公开 Work 的人，会从
    "谁修正了它 / 谁属于它"里读到私密项目那一端的编号（他对那件 Work 本身是 `forbidden`）。

    `may_read` 是调用方在同一事务里给的判据（有没有本项目的 `project.manage`）。
    """
    return lambda work_ref: _may_read(conn, actor, work_ref, may_read)


_STEPS = ("WITH RECURSIVE step(ref, big) AS (SELECT work_ref, target_work_ref FROM work_relations WHERE relation='belongs_to' AND removed_at IS NULL"
          " AND substr(work_ref,1,instr(work_ref,'/'))=substr(target_work_ref,1,instr(target_work_ref,'/')))"
          # Every big Work a Work stands for: that of its own project (near), then the one it is for in the project above, and so on.
          ", climb(ref, top, near) AS (SELECT w.work_ref, coalesce(step.big, w.work_ref), 1 FROM work w LEFT JOIN step ON step.ref=w.work_ref"
          "  UNION SELECT climb.ref, coalesce(up.big, r.target_work_ref), 0 FROM climb JOIN work_relations r ON r.work_ref=climb.top"
          "   AND r.relation='belongs_to' AND r.removed_at IS NULL LEFT JOIN step up ON up.ref=r.target_work_ref WHERE r.target_work_ref<>climb.ref)")


def _came_from(conn, refs):
    """Which other big Work each of these big ones came from, `{ref: {source: {links, note}}}`: what it names or waited for
    itself, and what its steps used or waited for, as far as that began before it did and does not say that it came from here.
    Writing one more down never takes another away."""
    found = {ref: {} for ref in refs}
    for row in conn.execute(
            _STEPS +
            ", began(ref, at) AS (SELECT coalesce(step.big, w.work_ref), min(w.rowid) FROM work w LEFT JOIN step ON step.ref=w.work_ref GROUP BY 1),"
            " used(work, source, place, own, note) AS (SELECT mine.top, other.top,"
            "   r.work_ref || ' ' || r.target_work_ref,"
            "   mine.top=r.work_ref, CASE WHEN mine.top=r.work_ref AND r.relation='based_on' THEN r.note ELSE '' END"
            "  FROM work_relations r JOIN work w ON w.work_ref=r.target_work_ref JOIN work me ON me.work_ref=r.work_ref"
            "  JOIN climb mine ON mine.ref=r.work_ref JOIN climb other ON other.ref=r.target_work_ref"
            "  WHERE r.removed_at IS NULL AND (mine.near AND other.near OR substr(mine.top,1,instr(mine.top,'/'))=substr(other.top,1,instr(other.top,'/')))"
            "  AND (r.relation='based_on' OR r.relation='waits_for'"
            # Received: it was done once, or the one that waited has delivered, which ends every other wait.
            "   AND (w.state=? OR w.epoch>1 OR me.state IN (?,?))))"
            " SELECT work, source, count(DISTINCT place) AS links, max(note) AS note FROM used JOIN began mine ON mine.ref=work JOIN began other ON other.ref=source"
            " WHERE work<>source AND work IN (SELECT value FROM json_each(?)) GROUP BY work, source"
            " HAVING max(own) OR other.at<mine.at AND NOT EXISTS (SELECT 1 FROM used said WHERE said.own AND said.work=used.source"
            "  AND said.source=used.work)",
            (WORK_DONE, WORK_SUBMITTED, WORK_DONE, json.dumps(list(found)))):
        found[row["work"]][row["source"]] = {"links": row["links"], "note": row["note"]}
    return found


def _between_big(conn, views, readable, *, both=False):
    """For the App, where people see big Work only: what each came from, and with `both` what came of it, one line to each."""
    def put(view, side, links):
        view[side] = [{"work": ref, "relation": "based_on", **link} for ref, link in links.items() if readable(ref)] + [
            edge for edge in view[side] if edge["relation"] != "based_on"]
    def nearby(ref, links):
        """One in another project is left out when a big Work here that it is for is in the list already."""
        def stands_in(other):
            while other := _is_for(conn, big_of(conn, other)):
                if _project_of(other) == _project_of(ref):
                    return big_of(conn, other) in links
        return {other: link for other, link in links.items() if _project_of(other) == _project_of(ref) or not stands_in(other)}
    for ref, sources in _came_from(conn, views).items():
        put(views[ref], "relations", nearby(ref, sources))
    if both:
        for ref, view in views.items():
            later = [row[0] for row in conn.execute(
                _STEPS + " SELECT DISTINCT mine.top FROM work_relations r JOIN climb mine ON mine.ref=r.work_ref"
                " JOIN climb other ON other.ref=r.target_work_ref WHERE r.removed_at IS NULL AND other.top=?"
                " AND r.relation IN ('based_on','waits_for') ORDER BY r.id", (ref,)) if row[0] != ref]
            put(view, "reversed", nearby(ref, {work: {"links": by[ref]["links"]} for work, by in _came_from(conn, later).items() if ref in by}))


def _titles(conn, links):
    return dict(conn.execute("SELECT work_ref, objective FROM work WHERE work_ref IN (SELECT value FROM json_each(?))",
                             (json.dumps([link["work"] for link in links]),)).fetchall())


def _relations(conn, work_ref, *, include_reverse=False, may_read=None):
    return _relations_many(conn, [work_ref], include_reverse=include_reverse, may_read=may_read)[work_ref]


def _relations_many(conn, work_refs, *, include_reverse=False, may_read=None):
    """当前页共用一份关系投影；`live_only` 与两个方向的读权语义不变。"""
    changes = _relation_changes_many(conn, work_refs, live_only=True,
                                     reverse=include_reverse, may_read=may_read)
    result = {}
    for ref, ch in changes.items():
        mine = ch["mine"]
        children = [{"work": row["work"], "relation": row["relation"]}
                    for row in ch["toward_me"] if row["relation"] in (
                        "belongs_to", "waits_for", *LINKS)]
        result[ref] = {"relations": mine, "reversed": children,
                       "relations_complete": ch["mine_complete"],
                       "reversed_complete": ch["toward_me_complete"]}
    return result


def _latest_return(conn, work_ref):
    last = conn.execute("SELECT r.* FROM reviews r JOIN work w ON w.work_ref=r.work_ref WHERE r.work_ref=?"
                        " AND r.epoch=w.epoch ORDER BY r.rowid DESC LIMIT 1", (work_ref,)).fetchone()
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
                        " WHERE w.work_ref IN (SELECT value FROM json_each(?)) ORDER BY w.created_at, w.rowid",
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
    # Of a Work in another project, how far its own steps are: they are not shown from here.
    inside = {big: {"steps_total": total, "steps_done": done} for big, total, done in conn.execute(
        "SELECT r.target_work_ref, count(*), sum(w.state='Done') FROM work_relations r JOIN work w ON w.work_ref=r.work_ref"
        " WHERE r.relation='belongs_to' AND r.removed_at IS NULL AND w.state<>'Cancelled' AND r.target_work_ref IN (SELECT value FROM json_each(?))"
        " GROUP BY 1", (json.dumps([child for child in children if _project_of(child) != _project_of(ref)]),))}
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
        final = latest_result(conn, row) if include_preview else None
        item = {"work_ref": child, "state": state, **({"round": row["epoch"]} if row["epoch"] > 1 else {}), **inside.get(child, {})}
        if include_preview:
            if final and not feedback:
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
            if can_replace_submission(row["state"], current, submitter):
                if row["state"] != WORK_SUBMITTED:
                    acts.append("save")
                if not planned:
                    acts.append("publish")          # Delivering while still waiting ends those waits.
        # `references` is the documented terminal exception; it is still the
        # same permission and CAS path as any other Work update.
        acts.append("update:references")
        if planned or row["state"] == WORK_ACTIVE:
            acts.append("update:wait")
            if row["waiting_json"] or _open_dependencies(conn, [row["work_ref"]]):
                acts.append("update:continue")
    if "reviewer" in roles and can_review_submission(row["state"], current, submitter):
        acts.append("review")
    if planned and {"manager", "assignee"}.intersection(roles):
        acts.append("update:start")
    if row["state"] == WORK_DONE and {"manager", "assignee"}.intersection(roles):
        acts.append("update:again")
    if "manager" in roles and (open_ or terminal):
        mgr_acts = ("update:assign", "update:reviewer", "update:cancel", "update:references")
        if planned or row["state"] == WORK_ACTIVE:
            mgr_acts = ("update:assign", "update:reviewer", "update:edit", "update:cancel", "update:references")
        elif terminal:
            mgr_acts = ("update:edit", "update:references")         # edit: only which big Work it is for
            if row["state"] == WORK_DONE and current_submission(conn, row["work_ref"]) is not None:
                mgr_acts += ("update:reviewer",)                    # Nobody has reviewed it yet.
        if (planned or row["state"] == WORK_ACTIVE) and not row["waiting_json"]:
            mgr_acts += ("update:wait", *(["update:continue"] if _open_dependencies(conn, [row["work_ref"]]) else ()))
        acts += [a for a in mgr_acts if a not in acts]
    return acts


def _links_named(conn, work_ref, item, readable):
    """The live links an item to remove means: `{relation_id}`, or the other Work by its ID, as office_work_get shows them."""
    key, value = ("id", item["relation_id"]) if "relation_id" in item else ("target_work_ref", item["work"])
    wanted = item.get("relation")
    if type(value) is not (int if key == "id" else str) or key == "id" and value >> 63 or wanted is not None and not isinstance(wanted, str):
        raise ResultRefused("invalid_request", 'remove 里的 Work 写编号，或写 {"relation_id"}',
                            en='name a Work to remove by its ID, or as {"relation_id"}', field="remove")
    def live(value):
        return conn.execute("SELECT id, target_work_ref AS work, relation FROM work_relations WHERE work_ref=?"
                            " AND removed_at IS NULL AND %s=? ORDER BY id" % key, (work_ref, value)).fetchall()
    def meant(rows):
        # A wait that is over holds nothing back any more: it goes like any other link.
        return [row for row in rows if wanted in (None, row["relation"]) and (row["relation"] in LINKS or row["relation"] == "waits_for"
                and _work_row(conn, row["work"])["state"] == WORK_DONE)]
    rows = live(value) if key == "id" or readable(value) else []
    found = meant(rows)
    if found:
        return [(row["id"], {"work": row["work"], "relation": row["relation"]}) for row in found]
    kinds = {row["relation"] for row in rows} & ({wanted} if wanted else {"belongs_to", "waits_for"})
    zh, en = (("。归在哪件下面用 action=edit 改 parent_work_ref", ". Change where it sits with action=edit, parent_work_ref")
              if "belongs_to" in kinds else ("。不用再等就用 action=continue", ". To stop waiting use action=continue")
              if "waits_for" in kinds else ("", ""))
    raise ResultRefused("not_found", "要撤回的关系不存在或已撤回" + zh,
                        en="the relation to withdraw does not exist or is already withdrawn" + en, field="remove")


def _wait_receipt(payload, row):
    if not payload["waits_for"]:
        return {"was_waiting": bool(row["waiting_json"])}
    return {"waiting": {"on": "、".join(payload["waits_for"])}}


def _still_to_wait_for(conn, actor, work_ref, refs, may_read):
    """The Work named in a wait that is not over yet. All of them over: nothing to wait for."""
    over, left = [], []
    for ref in refs:
        target = _work_row(conn, ref, or_none=True)
        if not may_read_work(conn, actor, target, management=may_read):
            raise ResultRefused("not_found", "Work %r 不存在或你无权读取" % ref,
                                en="Work %r does not exist or is not readable" % ref, field="on")
        if target["state"] in (WORK_DONE, WORK_CANCELLED):
            over.append((ref, target["state"]))
        else:
            left.append(ref)
    if not left:
        raise ResultRefused("conflict", "不用再等：" + "、".join(
                                "%s 已%s" % (ref, "完成" if state == WORK_DONE else "取消") for ref, state in over),
                            en="Nothing to wait for: " + ", ".join("%s is already %s" % (ref, state.lower()) for ref, state in over),
                            work_ref=work_ref, reason_code="wait_is_over")
    return left


def _refuse_wait_cycle(conn, work_ref, added):
    """Validate new waits against the graph's actual blocking predecessors."""
    if work_ref in added:
        raise ResultRefused("conflict", "Work 不能等自己", en="a Work cannot wait for itself",
                            work_ref=work_ref, reason_code="dependency_cycle")
    predecessors = waiting_on(conn, work_ref)
    for ref in added:
        if ref in predecessors:
            raise ResultRefused("conflict", "%s 正直接或间接地在等 %s，不能互相等" % (ref, work_ref),
                                en="%s is already waiting for %s, directly or through others" % (ref, work_ref),
                                work_ref=work_ref, reason_code="dependency_cycle")


# --------------------------------------------------------------------------- update

def _require_finished(conn, row):
    """Only what is done can be done again. What is under way takes more as it is."""
    ref = row["work_ref"]
    if row["state"] == WORK_CANCELLED:
        raise ResultRefused("conflict", "%s 已取消，不能再来一轮；另建一件" % ref,
                            en="%s was cancelled and cannot be done again; record a new one" % ref,
                            work_ref=ref, state=row["state"], reason_code="work_closed")
    if row["state"] == WORK_PLANNED:
        raise ResultRefused("conflict", "%s 这一轮还没开始，用 action=start 现在就做" % ref,
                            en="this round of %s has not started yet; action=start does it now" % ref,
                            work_ref=ref, state=row["state"], reason_code="round_planned")
    if row["state"] != WORK_DONE:
        raise ResultRefused("conflict", "%s 这一轮还没做完（%s），做完才能再来一轮。要加的直接在这一轮里做；"
                            "交付时用 next_round 写下一轮，就接着开" % (ref, row["state"]),
                            en="%s is still %s: it can be done again once this round is finished. Do what is to be added in this "
                               "round; deliver with next_round to go straight on to another" % (ref, row["state"]),
                            work_ref=ref, state=row["state"], reason_code="round_under_way")


def _require_unreviewed(conn, row, mode):
    """Thought of only once it was done: a review goes on the Work that made the thing, not on a Work of its own."""
    ref = row["work_ref"]
    if mode == "none":
        _require_open(row, ref, "修改")
    if current_submission(conn, ref) is None:
        reviewed = row["completion_basis"] == "review_accept"
        raise ResultRefused("conflict", ("%s 已经审过了；改过以后要再审，用 action=again 再来一轮" if reviewed else
                                         "%s 的最后一轮取消了，没有可以送审的交付；要审就用 action=again 再来一轮") % ref,
                            en=("%s has passed its review; once it is changed, have it reviewed again as another round, action=again"
                                if reviewed else "the last round of %s was called off, so there is nothing to review; "
                                                 "have it done again, action=again") % ref,
                            work_ref=ref, state=row["state"], reason_code="already_reviewed" if reviewed else "nothing_to_review")


UPDATE_ACTIONS = {
    "assign": ("assignee", "scope"),
    "start": (),
    "again": ("note", "assignee", "review", "add"),
    "reviewer": ("review",),
    "edit": ("objective", "acceptance", "parent_work_ref"),
    "references": ("add", "remove"),
    "wait": ("reason", "on"),
    "continue": ("note",),
    "cancel": ("reason",),
    "schedule": ("recurrence", "assignee", "scope"),
}


def _call_off(conn, row, payload):
    """Only the round at hand is called off: the Work is done with what the earlier ones delivered."""
    payload["round"] = row["epoch"]
    if row["state"] == WORK_PLANNED:
        payload["stopped"] = True       # Nobody had begun it: it just does not repeat any more.
    conn.execute("UPDATE subs SET state='withdrawn' WHERE work_ref=? AND epoch_at_submit=? AND state='effective'",
                 (row["work_ref"], row["epoch"]))
    return {"state": WORK_DONE, "waiting_json": None}


def update(storage, conn, actor, *, work_ref, action, expected_version=None, assignee=None,
           scope=None, review=None, objective=None, acceptance=None, add=None, remove=None,
           reason=None, on=None, note=None, recurrence=None, parent_work_ref=None, act_key, now_ts=None,
           can_manage, is_registered, stands_in=False, sender=None):
    """改派 / 审核安排 / 修改约定 / 补参考与关系 / 等待 / 继续 / 取消。

    每一个动作都在**同一个事务**里：核权 → 核 CAS → 写一处 → 版本 +1 → 写事件 → 记幂等。
    确实变更时返回旧行，供同事务的通知使用。
    """
    if action not in UPDATE_ACTIONS:
        raise ResultRefused("invalid_request", "action 只能是 %s" % sorted(UPDATE_ACTIONS),
                            en="action must be one of %s" % sorted(UPDATE_ACTIONS), field="action")
    offered = {k: v for k, v in dict(assignee=assignee, scope=scope, review=review,
                                   objective=objective, acceptance=acceptance, add=add,
                                   remove=remove, reason=reason, on=on, note=note, recurrence=recurrence,
                                   parent_work_ref=parent_work_ref).items()
               if v is not None}
    given = {k: v for k, v in offered.items() if k in UPDATE_ACTIONS[action]}
    # A field this action has no use for changes nothing, and the result says which ones those were.
    ignored = {"ignored": sorted(offered.keys() - given.keys())} if len(given) < len(offered) else {}
    params = {"work_ref": work_ref, "action": action, "expected_version": expected_version,
              "fields": given}
    replay, digest = storage.action_replay(conn, actor, "work.update", act_key, params)
    if replay is not None:
        return replay, None

    row = _work_row(conn, work_ref)
    prow = _project_row(conn, row["project_ref"])
    # What a finished Work was agreed to be stays. Where it sits and what it used can still be put right.
    placing = action == "edit" and given.keys() == {"parent_work_ref"}
    if action == "again":
        _require_finished(conn, row)
    elif action != "references" and not placing and not (action in ("reviewer", "schedule") and row["state"] == WORK_DONE):
        _require_open(row, work_ref, "修改")
    if action != "references" and not placing:      # An archived project has no open Work: this would open one again.
        _require_project_in_use(conn, row["project_ref"])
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
        sets = {"state": WORK_ACTIVE, **({"waiting_json": None} if changed else {})}
    elif action == "again":
        if not manage(row["project_ref"]):
            _require_holder(conn, actor, row, "再来一轮", work_ref,
                            en="only the assignee or project manager may have this Work done again")
        require_text(note.strip() if isinstance(note, str) else note, "note")
        who = _resolve_person(conn, assignee, "assignee", is_registered) if assignee is not None else row["assignee_ref"]
        if who != row["assignee_ref"]:
            _require_manage(manage, row["project_ref"], "改派", "reassign", work_ref)
        mode, reviewer = row["review_mode"], row["reviewer_ref"]
        if review is not None and (chosen := _review_mode(conn, review, is_registered)) != (mode, reviewer):
            _require_manage(manage, row["project_ref"], "改审核安排", "change the reviewer", work_ref)
            mode, reviewer = chosen
        if (who, reviewer) != (row["assignee_ref"], row["reviewer_ref"]):
            _require_independent_review(conn, who, reviewer)
        refs, rels = _check_additions(conn, actor, add or (), manage, source=work_ref)
        rels = [rel for rel in rels if _live_relation(conn, work_ref, rel) is None]
        _insert_additions(conn, work_ref, refs, rels, actor, now, act_key)
        opened = next_round(conn, row, note.strip(), actor, now, act_key,
                            **({"assignee_ref": who} if who != row["assignee_ref"] else {}),
                            **({"review_mode": mode, "reviewer_ref": reviewer} if reviewer != row["reviewer_ref"] else {}))
        result = {"ok": True, "work_ref": work_ref, "action": action, **opened, "assignee": who, "reviewer": reviewer,
                  **({"added": refs} if refs else {}), **({"added_relations": rels} if rels else {}), **ignored}
        storage.record_action(conn, actor, "work.update", act_key, digest, result, now_ts)
        return result, row
    elif action == "reviewer":
        _require_manage(manage, row["project_ref"], "改审核安排", "change the reviewer", work_ref)
        mode, reviewer = _review_mode(conn, review, is_registered)
        if row["state"] == WORK_DONE:
            _require_unreviewed(conn, row, mode)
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
        if row["state"] == WORK_DONE:
            sets.update(state=WORK_SUBMITTED, completion_basis=None)
            held = not_done_after_all(conn, work_ref, actor, now)
            ignored = {**ignored, **({"still_waiting_for_this": held} if held else {})}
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
        if not given:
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
        if not placing:
            payload.update(objective=sets.get("objective", row["objective"]),
                           acceptance=sets.get("acceptance_text", row["acceptance_text"]))
        if parent_work_ref is not None:
            payload["parent_work_ref"] = _parent(conn, actor, parent_work_ref, manage, row["project_ref"])
            moved = _move(conn, row, payload["parent_work_ref"], actor, manage, now, act_key)
            changed = changed or moved
    elif action == "references":
        # 判权与其它写动作同一条线：**当前执行者或这个项目的管理者**。它豁免终态（已完成/已取消
        # 仍可把既有事实记准），但不豁免"谁能改"——工具说明里那句"判权与版本核对不变"就是这条。
        if not manage(row["project_ref"]):
            _require_holder(conn, actor, row, "补记/移除资料", work_ref,
                            en="only the current assignee or a manager of this project may change "
                               "the references")
        # 整批先验后写。
        add_refs, add_rels = _check_additions(conn, actor, add or (), manage, source=work_ref)
        rm_refs, rm_rels, readable = [], [], _other_readable(conn, actor, manage)
        for it in (remove or ()):
            if link := it if isinstance(it, dict) and "relation_id" in it else _link_of(it):
                rm_rels += _links_named(conn, work_ref, link, readable)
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
        there = {(rel["work"], rel["relation"]): live["id"] for rel in add_rels
                 if (live := _live_relation(conn, work_ref, rel)) is not None}
        if both := [rel for rid, rel in rm_rels if rid in there.values()]:
            raise ResultRefused("conflict", "同一段关系不能又加又移除：%s" % _rel_text(both[0]),
                                en="the same link cannot be both added and removed: %s" % _rel_text(both[0]), field="add")
        add_rels = [rel for rel in add_rels if (rel["work"], rel["relation"]) not in there]        # Already said: nothing to add.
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
    elif action in ("wait", "continue"):
        # 等待是这件 Work 现在的状态，一次一个说法：等人、等资料，或等某几件 Work。再说一次就换成新的，
        # continue 就不再等。等 Work 记成 `waits_for` 那一行，所以那件做完时邮局会替它结束。
        # Whoever an alert about a session reached may put the Work on hold in its assignee's place.
        held, holder = _waiting(row) or {}, _is_holder(conn, actor, row)
        awaited = [] if stands_in or action == "continue" else awaited_works(on)
        open_waits = conn.execute(
            "SELECT r.id, r.target_work_ref AS work, r.note FROM work_relations r JOIN work t ON t.work_ref=r.target_work_ref"
            " WHERE r.work_ref=? AND r.relation='waits_for' AND r.removed_at IS NULL AND t.state<>? ORDER BY r.id",
            (work_ref, WORK_DONE)).fetchall()
        # Which Work comes first is the manager's to say as well as the assignee's. What it needs from a person is
        # the assignee's word, and a manager's does not replace it.
        if not (stands_in or (action == "continue" and held.get("stand_in") and held.get("by") == actor)
                or (not held and (awaited or action == "continue") and manage(row["project_ref"]))):
            _require_holder(conn, actor, row, "等待说明" if action == "wait" else "解除等待", work_ref)
        if row["state"] not in (WORK_PLANNED, WORK_ACTIVE):
            raise ResultRefused("conflict", "待审的 Work 不能改等待说明；请先退回或撤回",
                                en="a Work under review cannot be put on or off hold; return or withdraw first",
                                work_ref=work_ref, reason_code="wait_requires_active")
        for field, value in (("reason", reason), ("on", on)):
            if value is not None and not isinstance(value, str):
                raise ResultRefused("invalid_request", "%s 必须为字符串" % field,
                                    en="%s must be a string" % field, field=field)
        if action == "continue" and not row["waiting_json"] and not open_waits:
            raise ResultRefused("conflict", "当前没有等待说明",
                                en="there is no wait note right now", reason_code="not_waiting")
        if awaited:
            named = on.strip()
            note_text = "；".join(text for text in (reason, named if named not in awaited else None) if text)
            awaited = _still_to_wait_for(conn, actor, work_ref, awaited, manage)
        dropped = [edge for edge in open_waits if edge["work"] not in awaited]
        added = [ref for ref in awaited if ref not in {edge["work"] for edge in open_waits}]
        end_waits(conn, [edge["id"] for edge in dropped], now)
        if added:
            _refuse_wait_cycle(conn, work_ref, added)
        for ref in added:
            _insert_relation(conn, work_ref, {"work": ref, "relation": "waits_for", "note": note_text}, actor, now, act_key)
        reworded = [edge for edge in open_waits if edge["work"] in awaited and note_text and edge["note"] != note_text]
        for edge in reworded:
            conn.execute("UPDATE work_relations SET note=? WHERE id=?", (note_text, edge["id"]))
        payload["waits_for"] = awaited
        if not holder:
            payload["for_assignee"] = True          # whoever said it did not spend their time on this Work
        if action == "wait" and not awaited:
            waiting = {"reason": reason or "", "by": actor, "at": now}
            if on is not None:
                waiting["on"] = on
            if stands_in:
                waiting["stand_in"] = True          # held in the assignee's place: nobody is asked to unblock it
            changed = any(waiting.get(key) != held.get(key) for key in ("reason", "on"))
            if not changed:
                waiting = held
            elif "key" in held:
                waiting["key"] = held["key"]
            sets = {"waiting_json": json.dumps(waiting, ensure_ascii=False)}
            payload.update(waiting=waiting)
            # D3 接线用：跃迁判据需要「改之前是否已在等」。row 是改之前的行，
            # 这里把事实随结果带出（纯数据，不在这里发信 —— 统筹信在 Core 的同一事务里发）。
            payload.update(was_waiting=bool(row["waiting_json"]))
        else:
            changed = bool(added or dropped or reworded or row["waiting_json"])
            sets = {"waiting_json": None}
            payload.update(waiting=None, note=note or "")
            if action == "continue" and dropped and not holder and assignee_ready(row["state"], None, False):
                # The assignee hears of it once, whoever lifted the wait for them.
                first = dropped[0]
                readable = may_read_work(conn, actor, _work_row(conn, first["work"]), management=manage)
                payload["unblocked"] = [{"work_ref": work_ref, "assignee": row["assignee_ref"],
                                         "reviewer": row["reviewer_ref"], "objective": row["objective"],
                                         "because": "dependency_withdrawn",
                                         "relation_id": first["id"], "version": row["version"] + 1,
                                         **({} if readable else {"restricted": True})}]
    elif action == "schedule":
        _require_manage(manage, row["project_ref"], "定时设置", "schedule", work_ref)
        repeats = work_schedule.read(conn, work_ref)
        if work_schedule.switches(recurrence):
            if repeats is None:
                raise ResultRefused("invalid_request", "%s 没有设定时。先写 {interval} 或 {at}" % work_ref,
                                    en="%s is not on a schedule. Set one first with {interval} or {at}" % work_ref, field="recurrence")
            if assignee is not None or scope is not None:
                raise ResultRefused("invalid_request", "换人或换项目文件夹时，把定时设置一起写全",
                                    en="To change who does it or the project folder, give the schedule in full as well", field="recurrence")
            if "skip_round" in recurrence:
                if row["state"] != WORK_ACTIVE and not work_schedule.under_way(conn, work_ref):
                    raise ResultRefused("conflict", "%s 现在没有正在做的一轮" % work_ref, en="no round of %s is under way" % work_ref,
                                        work_ref=work_ref, state=row["state"], reason_code="no_round_under_way")
                sets = {"state": WORK_PLANNED, "waiting_json": None}
            # A round under way is finished as it would be. One that was only down for its time is not to come.
            if "stop" in recurrence and row["state"] == WORK_PLANNED and row["epoch"] > 1 and not work_schedule.under_way(conn, work_ref):
                sets = _call_off(conn, row, payload)
        who = (sender if work_schedule.by_temporary(repeats, assignee) and not work_schedule.switches(recurrence)
               else _resolve_person(conn, assignee, "assignee", is_registered) if assignee is not None else row["assignee_ref"])
        old_scope = _scopes(row)
        scopes = _scope_list(conn, prow, scope) if scope is not None else old_scope
        if who != row["assignee_ref"] or scopes != old_scope:
            if row["state"] in WORK_OPEN or work_schedule.under_way(conn, work_ref):
                raise ResultRefused("busy", "这一轮正在做，换人用 action=assign，以后也由新的人做",
                                    en="A round is under way: action=assign gives it to someone else, and the ones after it too")
            _require_independent_review(conn, who, row["reviewer_ref"])
            sets = {"assignee_ref": who, "scope_ref": scopes[0],
                    "resource_scope_json": json.dumps(scopes, ensure_ascii=False)}
            payload.update(to=who, scope=scopes, **{"from": row["assignee_ref"]})
        if row["state"] == WORK_DONE:       # It goes on from here: the next round is down for the clock to open.
            opened = next_round(conn, row, None, actor, now, act_key + ":round", scheduled=True)
            row = {**dict(row), "version": opened["version"], "state": opened["state"], "epoch": opened["round"]}
        payload["recurrence"] = recurrence
        changed = True

    elif action == "cancel":
        _require_manage(manage, row["project_ref"], "取消", "cancel", work_ref)
        sets = {"state": WORK_CANCELLED, "waiting_json": None}
        payload.update(reason=reason or "")
        if row["epoch"] > 1:
            sets = _call_off(conn, row, payload)

    if not sets and action not in ("references", "schedule") and not placing:
        raise ResultRefused("invalid_request", "action=%s 没有可应用的变化" % action,
                            en="action=%s has nothing to apply" % action, field="action")
    if changed is False:
        result = {"ok": True, "work_ref": work_ref, "action": action, "version": row["version"],
                  "state": row["state"], "assignee": row["assignee_ref"],
                  "reviewer": row["reviewer_ref"], "waiting": _waiting(row), **ignored}
        if action == "wait":
            result.update(_wait_receipt(payload, row))
        storage.record_action(conn, actor, "work.update", act_key, digest, result, now_ts)
        return result, None
    # `references` 的变化落在 `inputs`/`work_relations` 行上，不是 `work` 的某一列 —— 版本照样
    # +1（业务动作，读面据"有没有变过"判引用），所以它不参与上面那条"没有变化"的拒绝。
    # Moving a Work changes nothing it was asked to do: a temporary worker on it keeps going.
    version = _bump(conn, row, "work.place" if placing else "work." + action, payload, actor, now, act_key, sets)
    after = _work_row(conn, work_ref)
    result = {"ok": True, "work_ref": work_ref, "action": action, "version": version,
              "state": after["state"], "assignee": after["assignee_ref"],
              "reviewer": after["reviewer_ref"], "waiting": _waiting(after), **ignored}
    if action == "references":
        result["added"] = payload["added"]
        result["removed"] = payload["removed"]
        result["added_relations"] = payload["relations_added"]
        result["removed_relations"] = [rel if readable(rel["work"]) else {"relation_id": rid} for rid, rel in rm_rels]
    if "round" in payload:
        result.update(unblocked=release_dependents(conn, work_ref), **({"cancelled_round": payload["round"]} if action == "cancel" else {}))
    if "parent_work_ref" in payload:
        result["parent_work_ref"] = payload["parent_work_ref"] or NEW_WORK
    if payload.get("unblocked"):
        result["unblocked"] = payload["unblocked"]
    if action == "wait":
        result.update(_wait_receipt(payload, row))
    if action == "continue":
        readable = _other_readable(conn, actor, manage)
        for key, edges in (("no_longer_waits_for", dropped), ("still_waits_for", ())):
            if named := [edge["work"] for edge in edges if readable(edge["work"])]:
                result[key] = named
    storage.record_action(conn, actor, "work.update", act_key, digest, result, now_ts)
    if changed is None:
        changed = any(row[key] != value for key, value in sets.items())
    return result, row if changed else None


# --------------------------------------------------------------------------- list

def _overview_roots(conn, visible, project_ref):
    """The big Work among these, each standing for the small Work under it: `{big: [small, …]}`."""
    allowed = set(visible)
    children = {}
    nested = set()
    query = """SELECT r.work_ref, r.target_work_ref FROM work_relations r
               JOIN work child ON child.work_ref = r.work_ref
               JOIN work parent ON parent.work_ref = r.target_work_ref
               WHERE r.removed_at IS NULL AND r.relation = 'belongs_to'
                 AND child.project_ref = parent.project_ref"""
    args = []
    if project_ref is not None:
        query += " AND child.project_ref = ?"
        args.append(project_ref)
    for child, parent in conn.execute(query, args):
        if child in allowed and parent in allowed:
            children.setdefault(parent, set()).add(child)
            nested.add(child)

    roots = {}
    seen = set()
    # Visit natural roots first. If an existing cycle leaves a group unreachable,
    # expose an entry point instead of dropping every Work in the group.
    for ref in sorted(visible, key=nested.__contains__):
        if ref in seen:
            continue
        under = roots[ref] = []
        pending = [ref]
        while pending:
            node = pending.pop()
            if node not in seen:
                seen.add(node)
                if node != ref:
                    under.append(node)
                pending.extend(children.get(node, ()))
    return roots


@fields(role=optional(one_of(*LIST_ROLES)), limit=between(1, 200), top_level=BOOL, reviewable=BOOL,
        with_waits=BOOL, assignee=optional(TEXT))
def list_work(conn, actor, *, project_ref=None, role=None, state=None, limit=20, cursor=None, top_level=False,
              reviewable=False, summary=False, query=None, assignee=None, with_waits=False, person=None,
              now_ts=None, can_manage, runs=None):
    """我相关的 Work（服务端过滤 + 分页）。`role` 缺省 = assigned + review + managed。

    `runs`：自己直接当经理的项目。没点名项目时，“我管的”只算这些；下面子项目的活归它自己的经理，点名那个项目才列。"""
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
    holders = principals(conn, actor)
    where, args = [], []
    if project_ref is not None:
        _project_row(conn, project_ref)
        where.append("project_ref=?")
        args.append(project_ref)
    if states is not None and not top_level:
        where.append("state IN (%s)" % ",".join("?" for _ in states))
        args.extend(states)
    if query is not None:
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 200:
            raise ResultRefused("invalid_request", "搜索词须为 1..200 个字符",
                                en="query must contain 1..200 characters", field="query")
        # W461 and 461 name a Work as well as prj-1/W461 does.
        where.append("(lower(?) IN (lower(work_ref), lower(substr(work_ref,instr(work_ref,'/')+1)),"
                     " substr(work_ref,instr(work_ref,'/')+2)) OR instr(lower(objective),lower(?))>0)")
        args.extend([query.strip()] * 2)
    if assignee is not None:
        where.append("assignee_ref=?")
        args.append(assignee.removeprefix("@"))
    if reviewable:
        where.append("state=?")
        args.append(WORK_SUBMITTED)
    if reviewable or role in ("assigned", "review"):
        marks = ",".join("?" for _ in holders)
        column = "reviewer_ref" if reviewable or role == "review" else "assignee_ref"
        where.append(f"{column} IN ({marks})")
        args.extend(sorted(holders))
    sql = ("SELECT work_ref, project_ref, assignee_ref, reviewer_ref, state, created_at, version,"
           " COALESCE(waiting_json <> '', 0) AS waiting_json FROM work")
    if where:
        sql += " WHERE " + " AND ".join(where)

    picked, left = [], {}
    for row in conn.execute(sql + " ORDER BY created_at, work_ref", args):
        mine = _roles_of(conn, actor, row, can_manage=manage, holders=holders)
        is_manager = "manager" in mine and (project_ref is not None or runs is None or row["project_ref"] in runs)
        if role == "all":
            if not may_read_work(conn, actor, row, project(row["project_ref"]),
                                 management=manage, holders=holders):
                continue
        elif not {"assigned": bool(mine & {"assignee"}), "review": bool(mine & {"reviewer"}),
                  "managed": is_manager}.get(role, bool(mine - {"manager"} or is_manager)):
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

    if top_level and picked:
        roots = _overview_roots(conn, [row["work_ref"] for row, _ in picked], project_ref)
        state_of = {row["work_ref"]: row["state"] for row, _ in picked}
        picked = [(row, roles) for row, roles in picked if row["work_ref"] in roots]
        # Finished, and then given more to do: what goes on under it is found nowhere else on the map.
        ended_big = [row["work_ref"] for row, _ in picked if row["state"] in (WORK_DONE, WORK_CANCELLED)]
        below = {ref: [state_of[step] for step in roots[ref]] for ref in ended_big}
        readable = _other_readable(conn, actor, manage)
        for big, step, step_state in conn.execute(          # What was handed to other projects goes on under it too.
                "SELECT r.target_work_ref, w.work_ref, w.state FROM work_relations r JOIN work w ON w.work_ref=r.work_ref"
                " WHERE r.relation='belongs_to' AND r.removed_at IS NULL AND r.target_work_ref IN (SELECT value FROM json_each(?))"
                " AND substr(w.work_ref,1,instr(w.work_ref,'/'))<>substr(r.target_work_ref,1,instr(r.target_work_ref,'/'))", (json.dumps(ended_big),)):
            if readable(step):
                below[big].append(step_state)
        left = {ref: [one for one in states_below if one not in (WORK_DONE, WORK_CANCELLED)] for ref, states_below in below.items()}
        if states is not None:
            picked = [(row, roles) for row, roles in picked
                      if row["state"] in states or any(state in states for state in left.get(row["work_ref"], ()))]

    # A search, or what someone has done, is for something recent more often than not.
    newest_first = top_level or query is not None or assignee is not None
    ended = {}
    if newest_first and states is not None and set(states) <= {WORK_DONE, WORK_CANCELLED}:
        # Among ended Work, recent means ended last: nothing is delivered, reviewed or cancelled after that.
        ended = dict(conn.execute(
            "SELECT work_ref, MAX(seq) FROM work_events WHERE work_ref IN (SELECT value FROM json_each(?))"
            " AND op IN ('work.publish','work.review','work.cancel') GROUP BY work_ref",
            (json.dumps([row["work_ref"] for row, _ in picked] + [cursor]),)))

    wanted = query.strip().lower() if query is not None else None

    def order_key(row):
        ref = row["work_ref"]
        number = ref.partition("/")[2].lower()
        # The Work a search names comes before those that only mention the number.
        named = wanted in (ref.lower(), number, number[1:])
        # Within a project, a longer canonical Work number is newer at the same timestamp.
        return named, ended.get(ref, 0), row["created_at"], row["project_ref"] if newest_first else "", len(ref) if newest_first else 0, ref

    def picked_key(item):
        return order_key(item[0])

    total = len(picked)
    anchor = None
    if cursor is not None:
        anchor = _work_row(conn, cursor, or_none=True) if isinstance(cursor, str) else None
        if (anchor is None or (project_ref is not None and anchor["project_ref"] != project_ref)
                or not may_read_work(conn, actor, anchor, project(anchor["project_ref"]),
                                     management=manage, holders=holders)):
            raise ResultRefused("invalid_request", "此续页位置不可用，请省略 cursor 重新列出",
                                en="This cursor is unavailable. Omit cursor to start the list again.", field="cursor")
    # The anchor may have left the current filter since the previous page.
    if newest_first:
        picked.sort(key=picked_key)
        end = total if anchor is None else bisect_left(picked, order_key(anchor), key=picked_key)
        start = max(0, end - limit)
        page, more = picked[start:end][::-1], start > 0
    else:
        start = 0 if anchor is None else bisect_right(picked, order_key(anchor), key=picked_key)
        page, more = picked[start:start + limit], start + limit < total
    page_refs = [row["work_ref"] for row, _ in page]
    # Authorization, totals and cursor order use the lightweight rows. Only the page needs the text.
    texts = conn.execute("SELECT work_ref, objective, epoch FROM work WHERE work_ref IN (SELECT value FROM json_each(?))",
                         (json.dumps(page_refs),)).fetchall() if page_refs else []
    objectives, rounds = {row["work_ref"]: row["objective"] for row in texts}, {row["work_ref"]: row["epoch"] for row in texts}
    if not reviewable:
        current_of = current_submissions(conn, page_refs)
    items = [{"work_ref": row["work_ref"], "project_ref": row["project_ref"],
              "objective": objectives[row["work_ref"]], "state": row["state"],
              "assignee": row["assignee_ref"], "reviewer": row["reviewer_ref"],
              "waiting": row["state"] not in (WORK_DONE, WORK_CANCELLED)
                         and bool(row["waiting_json"]), "your_roles": roles,
              "pending_submission": (current_of[row["work_ref"]]["sub_ref"] if row["work_ref"] in current_of
                                     and row["state"] not in (WORK_DONE, WORK_CANCELLED) else None),
              "version": row["version"]}
             for row, roles in page]
    for item in items:
        if left.get(item["work_ref"]):
            item["open_steps"] = len(left[item["work_ref"]])
        # What it is doing this time, where the goal alone reads the same every time.
        if rounds.get(item["work_ref"], 1) > 1 and item["state"] not in (WORK_DONE, WORK_CANCELLED):
            ask = round_ask(conn, item["work_ref"])
            item.update(round=rounds[item["work_ref"]], **({"round_task": ask[:200]} if ask else {}))
    work_schedule.mark(conn, items)
    if with_waits:
        held = on_hold(conn, [row for row, _ in page if row["state"] == WORK_ACTIVE])
        for item in items:
            item["waiting"] = item["waiting"] or item["work_ref"] in held
    if query is not None and page_refs:
        # Says which hits are small Work, so a new step is not put under one of them.
        readable, shown = _other_readable(conn, actor, manage), {item["work_ref"]: item for item in items}
        for ref, item in shown.items():
            if (big := big_of(conn, ref)) != ref and readable(big):
                item["parent_work_ref"] = big
    if summary:
        refs = [item["work_ref"] for item in items]
        summaries = _summary_many(conn, refs)
        readable = _other_readable(conn, actor, manage)
        relations = _relations_many(conn, refs, include_reverse=True, may_read=readable)
        if top_level:
            _between_big(conn, relations, readable)
        for item in items:
            item["summary"] = summaries[item["work_ref"]]
            item["relations"] = relations[item["work_ref"]]
        elsewhere = [edge for ref in refs for edge in relations[ref]["relations"] if _project_of(edge["work"]) != _project_of(ref)]
        titles = _titles(conn, elsewhere)             # Not in this list itself, so its line would end at a bare number.
        for edge in elsewhere:
            edge["objective"] = titles.get(edge["work"], "")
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
