"""Work 可续判据 —— 这个人此刻还有没有**能动手**的责任。"""
import json

WORK_PLANNED = "Planned"
WORK_OPEN = ("Active", "Submitted")
WORK_DONE = "Done"
TODO_PREVIEW_LIMIT = 20

#: 被滤掉的原因码。值就是返回值里 `skipped` 的键，外部（看门狗、页面）不要另起词。
SKIP_CLOSED = "closed"                    # 已经 Done/Cancelled：不再有责任
SKIP_NOT_MINE = "not_current_holder"      # 承办/审核写的是别人或已换任
SKIP_DEPENDENCY = "dependency_open"       # 还有 waits_for 没完成
SKIP_WAITING = "waiting"                  # 明确写了等待说明
SKIP_WAITING_REVIEW = "waiting_for_review"  # 球在审核人手上
SKIP_HELPER = "helper_in_flight"          # 名下的帮手还在干，交回或报异常时会叫醒承办人
SKIP_SELF_REVIEW = "self_review"          # 自己交的，不能自己审
SKIP_UNIT = "unit_not_mine"               # 问的那个投递单元不是本人的任职

#: 当前持岗的取值处只有 `work_result._positions_held` 一处：读权、承办、可续问的是同一句。
from work_result import _chunks, _positions_held, current_submissions  # noqa: E402,F401


def _holders(conn, actor):
    """这个会话此刻**替谁**承办：本人 + 本人现任的岗位。

    `unit` 不在这里 —— 它是"问哪个单元的队"，不是身份。把它当身份加进来，任何人只要在参数里
    写一个岗位地址就能领走那个岗位的全部待办，这正是受控入口不允许的自报身份。
    """
    return {actor} | _positions_held(conn, actor)


def _open_rows(conn, holders, *, preview=False):
    """现在仍是开口状态、且承办或审核落在这几个地址上的 Work。"""
    marks = ",".join("?" * len(holders))
    args = tuple(sorted(holders))
    # The preview is still a recognizable queue: keep the project and a short
    # objective, but never materialize the full objective for every candidate.
    detail = ("project_ref, substr(objective, 1, 200) AS objective, version,"
              if preview else "project_ref, objective, version,")
    return conn.execute(
        f"SELECT work_ref, {detail} state, assignee_ref, reviewer_ref, waiting_json"
        "  FROM work"
        " WHERE state IN (?, ?)"
        "   AND (state='Submitted' OR NOT EXISTS(SELECT 1 FROM meta p WHERE p.k='work.periodic:'||work_ref"
        "       AND (json_extract(p.v,'$.active') IS NULL OR json_extract(p.v,'$.active.temporary')=1)))"
        "   AND (assignee_ref IN (%s) OR reviewer_ref IN (%s))"
        " ORDER BY created_at, work_ref" % (marks, marks),
        (WORK_OPEN[0], WORK_OPEN[1]) + args + args).fetchall()


def _open_dependencies(conn, work_refs):
    """这些 Work 还开着的 `waits_for`：`work_ref` → 尚未完成的目标清单。"""
    out = {}
    refs = list(work_refs)
    for chunk in _chunks(refs):
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
                "SELECT w.work_ref, w.target_work_ref, t.state AS target_state"
                "  FROM work_relations w"
                "  LEFT JOIN work t ON t.work_ref = w.target_work_ref"
                " WHERE w.relation = 'waits_for' AND w.removed_at IS NULL"
                "   AND w.work_ref IN (%s)" % marks, tuple(chunk)).fetchall():
            if r["target_state"] != WORK_DONE:
                out.setdefault(r["work_ref"], []).append(r["target_work_ref"])
    return out


def _helpers_in_flight(conn, work_refs):
    """这些 Work 里名下还有帮手在干的：帮手交回或报异常时邮局会叫醒承办人，这段时间承办人是在等结果。"""
    out = set()
    for chunk in _chunks(list(work_refs)):
        marks = ",".join("?" * len(chunk))
        out.update(r[0] for r in conn.execute(
            "SELECT DISTINCT r.target_work_ref FROM work_relations r JOIN work c ON c.work_ref = r.work_ref"
            " WHERE r.relation = 'belongs_to' AND r.removed_at IS NULL AND r.target_work_ref IN (%s)"
            "   AND ((c.state IN (?, ?) AND NOT EXISTS(SELECT 1 FROM meta p WHERE p.k='work.periodic:'||c.work_ref"
            "         AND json_extract(p.v,'$.paused')))"
            "     OR (c.state = ? AND EXISTS(SELECT 1 FROM meta m WHERE m.k='work.once:'||c.work_ref"
            "         AND json_extract(m.v,'$.status')='running')))" % marks,
            (*chunk, *WORK_OPEN, WORK_PLANNED)).fetchall())
    return out


ASSIGNEE_NOTICE_EVENTS = ("assigned", "returned", "stage_accepted", "unblocked")
ASSIGNEE_NOTICE_KINDS = tuple("work." + event for event in ASSIGNEE_NOTICE_EVENTS)


def assignee_ready(state, waiting, dependency_open):
    return state == WORK_OPEN[0] and not waiting and not dependency_open


def is_draft_submission(state, sub_final):
    """An effective saved version that has not entered a formal review."""
    return state in (WORK_PLANNED, WORK_OPEN[0]) and not bool(sub_final)


def can_replace_submission(state, sub_final, submitter):
    """Whether the current holder may publish over an existing effective submission."""
    return submitter is True or is_draft_submission(state, sub_final)


def can_review_submission(state, submission, submitter):
    return state == WORK_OPEN[1] and submission is not None and submitter is False


def same_submitter(conn, work_ref, sub_ref, submitted_by, person):
    facts = submitter_facts(conn, [(work_ref, sub_ref, submitted_by)])
    return submitter_state(facts.get((work_ref, sub_ref)), submitted_by, person)


def same_submitter_many(conn, pairs, person):
    """一次给分页前的全部候选取提交人三态；事实来源与 `same_submitter` 同一份。"""
    wanted = list(dict.fromkeys(pairs))
    facts = submitter_facts(conn, wanted)
    return {(work_ref, sub_ref): submitter_state(facts.get((work_ref, sub_ref)),
                                                 submitted_by, person)
            for work_ref, sub_ref, submitted_by in wanted}


def submitter_facts(conn, pairs):
    """`(work_ref, sub_ref)` 精确对应的提交事实：{pair: (submitted_person, 是否岗位)}。

    `pairs` 是 `(work_ref, sub_ref, submitted_by)` 的可迭代。事件事实有两种取法：
    小批/单件按对 `LIMIT 1`（与旧单件判据同一条 SQL）；大批一次物化候选对 + 自动索引 join，
    全表只扫一遍、只取命中对的行（不把一件 Work 的历史版本全捞回来）。
    """
    wanted = list(dict.fromkeys((work_ref, sub_ref, submitted_by)
                                for work_ref, sub_ref, submitted_by in pairs))
    if not wanted:
        return {}
    positions = {submitted_by for _, _, submitted_by in wanted if submitted_by}
    held = set()
    for chunk in _chunks(sorted(positions)):
        marks = ",".join("?" * len(chunk))
        held.update(row["position"] for row in conn.execute(
            "SELECT position FROM position_holders WHERE position IN (%s)" % marks, tuple(chunk)))
    published = {}
    pairs_only = sorted({(work_ref, sub_ref) for work_ref, sub_ref, _ in wanted})
    if len(pairs_only) <= 8:
        for work_ref, sub_ref in pairs_only:
            row = conn.execute(
                "SELECT json_extract(payload_json,'$.submitted_person') AS submitted_person"
                "  FROM work_events"
                " WHERE work_ref=? AND op='work.publish'"
                "   AND json_extract(payload_json,'$.sub_ref')=? LIMIT 1",
                (work_ref, sub_ref)).fetchone()
            if row and row["submitted_person"]:
                published[(work_ref, sub_ref)] = row["submitted_person"]
    else:
        candidates = json.dumps([{"w": work_ref, "s": sub_ref} for work_ref, sub_ref in pairs_only],
                                ensure_ascii=False, separators=(",", ":"))
        for row in conn.execute(
                "WITH wanted(work_ref, sub_ref) AS MATERIALIZED ("
                "  SELECT json_extract(value,'$.w'), json_extract(value,'$.s') FROM json_each(?)"
                ") SELECT e.work_ref, w.sub_ref,"
                "  json_extract(e.payload_json,'$.submitted_person') AS submitted_person"
                "  FROM work_events e JOIN wanted w"
                "    ON w.work_ref=e.work_ref"
                "   AND w.sub_ref=json_extract(e.payload_json,'$.sub_ref')"
                " WHERE e.op='work.publish'", (candidates,)):
            published.setdefault((row["work_ref"], row["sub_ref"]), row["submitted_person"])
    return {(work_ref, sub_ref): (published.get((work_ref, sub_ref)), submitted_by in held)
            for work_ref, sub_ref, submitted_by in wanted}


def submitter_state(fact, submitted_by, person):
    """提交人三态：事件里记了提交人 → 比较本人；提交人是岗位 → None；否则比较人。"""
    if not person:
        return None
    submitted_person, is_position = fact if fact is not None else (None, False)
    if submitted_person:
        return submitted_person == person
    if is_position:
        return None
    return submitted_by == person


def runnable_work(conn, actor, unit=None, *, now_ts=None, person=None, preview_limit=None):
    """现在就能动手的 Work（看门狗与续办入口的唯一判据）。

    `conn` 必须是调用方**已有的**读事务/连接；`actor` 是受控入口给出的身份，不从正文自报；
    `unit` 可选（个人箱或岗位地址）。`now_ts` 只用于回填返回值里的时刻，不参与判据 ——
    到期项（`due`）才是时间的判据，这条路不自己算时间。
    """
    if not isinstance(actor, str) or not actor:
        raise ValueError("runnable_work needs a controlled actor")
    if unit is not None:
        if not isinstance(unit, str) or not unit:
            raise ValueError("runnable_work takes a non-empty unit or None")
        # 只能替本人或本人现任的岗位回答（与 `letter.accept` 的单元合同同一口径）。
        if unit != actor and unit not in _positions_held(conn, actor):
            return {"actor": actor, "unit": unit, "count": 0, "items": [],
                    "skipped": {SKIP_UNIT: 1}, "at": now_ts}
    holders = {unit} if unit is not None else _holders(conn, actor)
    rows = _open_rows(conn, holders, preview=preview_limit is not None)
    deps = _open_dependencies(conn, [r["work_ref"] for r in rows])
    helpers = _helpers_in_flight(conn, [r["work_ref"] for r in rows if r["state"] == WORK_OPEN[0]])

    skipped = {}
    def skip(code):
        skipped[code] = skipped.get(code, 0) + 1

    # 依赖/等待先判：被阻塞的候选不进入提交人事实读取。
    runnable_rows = []
    for row in rows:
        ref = row["work_ref"]
        if row["state"] not in WORK_OPEN:
            skip(SKIP_CLOSED)
            continue
        # 依赖先判：它是不靠人的事实，和"谁该动"无关。
        if deps.get(ref):
            skip(SKIP_DEPENDENCY)
            continue
        # 明确写了等待（`waiting_json` 有内容）就照它办。读不懂的 json 也仍然算等待：
        # 宁可少报一次有活，也不误唤醒一个正在等的人。
        if row["state"] == WORK_OPEN[0] and row["waiting_json"]:
            skip(SKIP_WAITING)
            continue
        if row["state"] == WORK_OPEN[0] and ref in helpers and row["assignee_ref"] in holders:
            skip(SKIP_HELPER)
            continue
        runnable_rows.append(row)

    # 待审或存在非阶段现行提交的候选，提交人三态一次批量取（与分页前队列、详情、交付入口同一份事实）。
    pending = current_submissions(conn, (row["work_ref"] for row in runnable_rows
                                         if row["state"] == WORK_OPEN[1]))
    # In Active Work an unverified pending record can still block automatic publication.
    pending.update(current_submissions(conn, (row["work_ref"] for row in runnable_rows
                                              if row["state"] == WORK_OPEN[0]), verify=False))
    submitter_states = same_submitter_many(
        conn,
        [(row["work_ref"], pending[row["work_ref"]]["sub_ref"], pending[row["work_ref"]]["submitted_by"])
         for row in runnable_rows
         if row["work_ref"] in pending and (
             (row["state"] == WORK_OPEN[1] and row["reviewer_ref"] in holders)
             or (row["state"] == WORK_OPEN[0] and row["assignee_ref"] in holders
                 and not is_draft_submission(row["state"], pending[row["work_ref"]]["final"])))],
        person or actor)

    items = []
    count = 0
    for row in runnable_rows:
        ref = row["work_ref"]
        mine = row["assignee_ref"] in holders
        reviewing = row["reviewer_ref"] in holders
        sub = pending.get(ref)
        action = None
        if row["state"] == WORK_OPEN[1]:            # Submitted
            if sub is None:
                # 在审状态却没有现行提交：事实对不上，不猜"该谁动手"。
                skip(SKIP_NOT_MINE)
                continue
            if reviewing and can_review_submission(row["state"], sub, submitter_states.get((ref, sub["sub_ref"]))):
                action = "review"
            else:
                # 承办人在等审核人的结论（含"自己交的不能自己审"）。
                skip(SKIP_SELF_REVIEW if reviewing else SKIP_WAITING_REVIEW)
                continue
        else:                                        # Active
            if not mine:
                skip(SKIP_NOT_MINE)
                continue
            if sub is not None and not can_replace_submission(
                    row["state"], sub["final"], submitter_states.get((ref, sub["sub_ref"]))):
                skip(SKIP_NOT_MINE)
                continue
            action = "publish"

        count += 1
        if preview_limit is not None:
            if len(items) < preview_limit:
                item = {"work_ref": ref, "action": action, "state": row["state"],
                        "project_ref": row["project_ref"], "objective": row["objective"],
                        "version": row["version"]}
                if action == "review":
                    item["sub_ref"] = sub["sub_ref"]
                items.append(item)
            continue
        item = {"work_ref": ref, "action": action, "state": row["state"],
                "project_ref": row["project_ref"], "objective": row["objective"],
                "version": row["version"], "assignee": row["assignee_ref"],
                "reviewer": row["reviewer_ref"]}
        if action == "review":
            item["sub_ref"] = sub["sub_ref"]
        items.append(item)

    return {"actor": actor, "unit": unit, "count": count, "items": items,
            "skipped": skipped, "at": now_ts}
