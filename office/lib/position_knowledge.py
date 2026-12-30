"""岗位经验：条目、可恢复的版本快照，以及开工、派活、审核时各给出哪几条。"""
import base64
import json
import posixpath
from pathlib import Path

from work_result import now_text

USE_LIMIT = 2000             # 每一类的字数上限。写和看用同一个数：写得进去的，到时机就全部给出
ENTRY_LIMIT = 400            # 每条上限
WHEN_MAX = 8                 # 每条最多几个 when
WHEN_ITEM_MAX = 120
DEFAULT_SECTION = "Practice"
OPS = ("add", "replace", "remove", "restore")
HISTORY_SHOWN = 50           # 读口最多列几条快照索引
USE_FOR = ("general", "plan", "execute", "review")
GIVEN_EVERY = 3600           # 同一个会话多少秒内不重复给同一条
NOTE_EVERY = 86400           # 同一个岗位多久最多提醒一次；这段时间里改过经验的也不提
NOTE_AFTER = 10              # 离上次改经验或提醒，又交付了这么多件
_USE_MARKER = "OFFICE_KNOWLEDGE_USE:"
#: 每个岗位一行：各条上次在哪个会话、什么时候给出，以及上次提醒的时间。
_USED_PREFIX = "knowledge.used:"

TEXT = json.loads((Path(__file__).with_name("position_knowledge_text.json")).read_text(encoding="utf-8"))


class Refused(Exception):
    """本模块的拒绝。`code` 取 Core 的拒绝类别，`reason_code` 给机器判，两句话来自文字文件。"""

    def __init__(self, code, key, **fields):
        t = TEXT["refusal"][key]
        say = lambda lang: t[lang].format(**{**fields, **{name: TEXT[name][fields[name]][lang]
                                                         for name in ("what", "use_for") if name in fields}})
        super().__init__(say("zh"))
        self.code, self.reason_code, self.fields = code, key, fields
        self.zh, self.en = say("zh"), say("en")


# ------------------------------------------------------------------ 渲染（整版正文是派生物）
def render(position, entries):
    """条目 → 整版正文（确定性：同一批条目永远同一份字节）。`id/why/when` 不进正文。"""
    order, by_sec = [], {}
    for e in entries or []:
        sec = (e.get("section") or "").strip() or DEFAULT_SECTION
        if sec not in by_sec:
            by_sec[sec] = []
            order.append(sec)
        by_sec[sec].append((e.get("text") or "").strip())
    lines = ["# " + position]
    for sec in order:
        lines += ["", "## " + sec]
        # 续行保持缩进，旧版本读取快照也能区分条目和子项。
        lines += ["- " + t.replace("\n", "\n  ") for t in by_sec[sec] if t]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ when：确定性匹配
def _path_segments(value):
    """路径规范化：去 `./` 与首尾 `/`、折叠重复分隔；含 `..` 或为空 ⇒ None。"""
    p = posixpath.normpath("/" + str(value).strip().replace("\\", "/")).strip("/")
    if not p or ".." in str(value).replace("\\", "/").split("/"):
        return None
    return tuple(p.split("/"))


def _is_path(item):
    return "/" in item or item.startswith(".")


def normalize_when(when):
    """`when` 入参 → 规范化列表。接受 None / 字符串 / 字符串列表；项目引用小写，路径去 `./`。"""
    if when is None:
        return []
    items = [when] if isinstance(when, str) else when
    if not isinstance(items, (list, tuple)) or len(items) > WHEN_MAX:
        raise Refused("invalid_request", "when_invalid", max=WHEN_MAX, why="count")
    out = []
    for it in items:
        if not isinstance(it, str) or not it.strip() or len(it.strip()) > WHEN_ITEM_MAX:
            raise Refused("invalid_request", "when_invalid", max=WHEN_MAX, why="item")
        it = it.strip()
        if _is_path(it):
            seg = _path_segments(it)
            if seg is None:
                raise Refused("invalid_request", "when_invalid", max=WHEN_MAX, why=it)
            it = "/".join(seg) if len(seg) > 1 else "./" + seg[0]
        else:
            it = it.lower()
        if it not in out:
            out.append(it)
    return out


def _applies(entry, project_ref):
    """写了项目的条目只在那些项目里给。路径是给读的人看的说明，不拿来筛。"""
    projects = [item for item in entry["when"] if not _is_path(item)]
    return not projects or (project_ref or "").strip().lower() in projects


def _fitting(entries):
    """一类里给得出的条目，和放不下的条数。只有旧数据会超出上限，那时先给最近改过的。"""
    kept, left = set(), USE_LIMIT
    for entry in sorted(entries, key=lambda e: e["updated_at"], reverse=True):
        if len(entry["text"]) <= left:
            kept.add(entry["id"])
            left -= len(entry["text"])
    return [entry for entry in entries if entry["id"] in kept], len(entries) - len(kept)


def _brief(entry):
    paths = [item for item in entry["when"] if _is_path(item)]
    return {"id": entry["id"], "version": entry["version"], "text": entry["text"], **({"when": paths} if paths else {})}


def pick(conn, position, uses, project_ref, *, session, now, compacted=0):
    """这个时机要给的条目，按类分好；这个会话一小时内看过的不再给，除非 `compacted` 那一刻它的上下文压缩过。没有可给的就是 None。"""
    entries, given = _live(conn, position), _used(conn, position).get("given", {})
    out, omitted = {"position": position}, 0
    for use in uses:
        fitting, left_out = _fitting([e for e in entries if e["use_for"] == use and _applies(e, project_ref)])
        fresh = []
        for entry in fitting:
            version, at, seen_by = given.get(entry["id"], (None, 0, None))
            if (version, seen_by) != (entry["version"], session) or at <= max(now - GIVEN_EVERY, compacted):
                fresh.append(_brief(entry))
        if fresh:
            out[use] = fresh
            omitted += left_out
    if len(out) == 1:
        return None
    return {**out, "omitted": omitted} if omitted else out


def mark_given(conn, hint, *, session, now):
    """记下刚给出去的这几条。"""
    position = hint["position"]
    live = {entry["id"] for entry in _live(conn, position)}
    used = _used(conn, position)
    used["given"] = {**{ref: seen for ref, seen in used.get("given", {}).items() if ref in live},
                     **{entry["id"]: [entry["version"], now, session] for use in USE_FOR for entry in hint.get(use, ())}}
    _save_used(conn, position, used)


def _used(conn, position):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (_USED_PREFIX + position,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save_used(conn, position, used):
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (_USED_PREFIX + position, json.dumps(used)))


# ------------------------------------------------------------------ 提醒：交付时顺带一句，不要求做什么
def worth_noting(conn, position, *, corrected, closes_big, now):
    """刚交付的这件值不值得提一句：照别人的意见改过，收尾了一整件大活，或攒了不少件。一天最多一次。
    照意见改过的多半带着新规矩，所以当天因为后两种提过也照提。当天改过经验的都不提。"""
    changed = conn.execute("SELECT max(max(updated_at, coalesce(removed_at, ''))) FROM knowledge WHERE position=?",
                           (position,)).fetchone()[0] or ""
    noted, day = _used(conn, position).get("noted", {}), now_text(now - NOTE_EVERY)
    last = max([changed, *(now_text(at) for why, at in noted.items() if why == "corrected" or not corrected)])
    if last > day:
        return False
    return corrected or closes_big or conn.execute(
        "SELECT count(DISTINCT s.work_ref) FROM subs s JOIN work w ON w.work_ref=s.work_ref WHERE s.final=1"
        " AND s.created_at>? AND (w.assignee_ref=? OR w.assignee_ref=(SELECT holder FROM position_holders WHERE position=?))",
        (last, position, position)).fetchone()[0] >= NOTE_AFTER


def note(conn, position, locale, now, *, corrected):
    used = _used(conn, position)
    _save_used(conn, position, {**used, "noted": {**used.get("noted", {}), "corrected" if corrected else "other": now}})
    return TEXT["note"]["zh" if locale == "zh" else "en"].format(position=position)


def _stored_when(when, use_for=None):
    # 旧库与快照都保存字符串列表。旧版本会将此保留标记视为不匹配的项目引用；
    # 旧写入口将无斜线的选择器转为小写，不能意外写出该标记。
    if use_for == "general" and when:
        raise Refused("invalid_request", "general_scope")
    if not use_for:
        return when
    scope = json.dumps([use_for, when], ensure_ascii=False, separators=(",", ":")).encode()
    return [_USE_MARKER + base64.urlsafe_b64encode(scope).decode()]


# ------------------------------------------------------------------ 读
def _entry(r, manages):
    when = json.loads(r["when_json"])
    use_for = "execute" if when else "general"          # 早先的条目没写用途
    if len(when) == 1 and when[0].startswith(_USE_MARKER) and "/" not in when[0]:
        use_for, when = json.loads(base64.urlsafe_b64decode(when[0][len(_USE_MARKER):]))
    if use_for == "plan" and not manages:
        use_for = "execute"                             # 只有经理岗派活。别的岗位写成派活的，开工时给
    return {"id": r["entry_id"], "use_for": use_for, "section": r["section"], "text": r["text"], "why": r["why"],
            "when": when, "version": r["version"], "updated_by": r["updated_by"], "updated_at": r["updated_at"]}


def _live(conn, position):
    rows = conn.execute("SELECT * FROM knowledge WHERE position=? AND removed_at IS NULL", (position,)).fetchall()
    manages = conn.execute("SELECT 1 FROM position_holders WHERE position=? AND manager AND project_ref IS NOT NULL",
                           (position,)).fetchone() is not None
    return sorted((_entry(r, manages) for r in rows), key=lambda e: int(e["id"][1:]))


def _chars(entries):
    """各类已用的字数。"""
    return {use: sum(len(e["text"]) for e in entries if e["use_for"] == use) for use in USE_FOR}


def _with_given(conn, position, entries):
    """每条加上上次给出的时间；没有这一项就是还没给过。"""
    given = _used(conn, position).get("given", {})
    return [{**e, **({"given_at": now_text(given[e["id"]][1])} if e["id"] in given else {})} for e in entries]


def _version(conn, position):
    r = conn.execute("SELECT MAX(ver) AS v FROM knowledge_snapshot WHERE position=?", (position,)).fetchone()
    return int(r["v"] or 0)


def read(conn, position):
    """现行状态：条目 + 岗位版本 + 各类字数 + 最近的快照索引（正文要读用 `snapshot_text`）。"""
    entries = _live(conn, position)
    snaps = conn.execute("SELECT ver FROM knowledge_snapshot WHERE position=? ORDER BY ver DESC LIMIT ?",
                         (position, HISTORY_SHOWN)).fetchall()
    return {"position": position, "version": _version(conn, position),
            "entries": _with_given(conn, position, entries),
            "chars": _chars(entries), "use_limit": USE_LIMIT, "entry_limit": ENTRY_LIMIT,
            "snapshots": [s["ver"] for s in snaps]}


def _snapshot(conn, position, ver):
    r = conn.execute("SELECT text FROM knowledge_snapshot WHERE position=? AND ver=?", (position, ver)).fetchone()
    if r is None:
        raise Refused("not_found", "snapshot_not_found", ver=ver)
    raw = r["text"]
    marker = "# office-knowledge-metadata-v1 "
    body, sep, metadata = raw.rpartition("\n" + marker)
    if sep:
        try:
            entries = json.loads(metadata)
            if isinstance(entries, list):
                return {"text": body + "\n", "entries": entries}
        except (ValueError, TypeError):
            pass
    return {"text": raw}


def snapshot_text(conn, position, ver):
    return _snapshot(conn, position, ver)["text"]


# ------------------------------------------------------------------ 写
def _next_id(conn, position):
    rows = conn.execute("SELECT entry_id FROM knowledge WHERE position=?", (position,)).fetchall()
    return max([int(r["entry_id"][1:]) for r in rows] or [0]) + 1      # 含已删/已退役：永不复用


def _text(value, op):
    if not isinstance(value, str) or not value.strip():
        raise Refused("invalid_request", "text_required", op=op)
    return value.strip()


def _known_projects(conn, when):
    """项目写错的条目永远等不到那个项目，所以当场拒绝。"""
    known = {row[0].lower() for row in conn.execute("SELECT project_ref FROM projects")}
    for item in when:
        if not _is_path(item) and item not in known:
            raise Refused("not_found", "project_not_found", ref=item)
    return when


def _need_version(expected, op):
    if expected is None:
        raise Refused("invalid_request", "version_required", op=op)
    if isinstance(expected, bool) or not isinstance(expected, int):
        raise Refused("invalid_request", "field_type", field="expected_version")


def apply(conn, position, actor, now, **kw):
    """`_apply` 套一层保存点：拒绝时本次写入整体撤销（连接上是否另有事务都一样）。"""
    conn.execute("SAVEPOINT position_knowledge")
    try:
        out = _apply(conn, position, actor, now, **kw)
    except BaseException:
        conn.execute("ROLLBACK TO position_knowledge")
        conn.execute("RELEASE position_knowledge")
        raise
    conn.execute("RELEASE position_knowledge")
    return out


def _apply(conn, position, actor, now, *, op, id=None, text=None, section=None, why=None, when=None, use_for=None,
          expected_version=None, to_version=None):
    """在**调用方事务**里做一次写；返回结果事实。合并全由代码做，模型只给增量。"""
    if not isinstance(position, str) or not position.strip():
        raise Refused("invalid_request", "position_required")
    if op not in OPS:
        raise Refused("invalid_request", "op_unknown")
    if use_for is not None and (use_for not in USE_FOR or op not in ("add", "replace")):
        raise Refused("invalid_request", "use_for_invalid")
    for name, v in (("id", id), ("section", section), ("why", why)):
        if v is not None and not isinstance(v, str):
            raise Refused("invalid_request", "field_type", field=name)
    selectors = None if when is None else _known_projects(conn, normalize_when(when))
    entries = _live(conn, position)
    before = _chars(entries)
    pos_ver = _version(conn, position)
    now_ver = pos_ver + 1
    changed = None
    if op == "restore":
        if to_version is None or isinstance(to_version, bool) or not isinstance(to_version, int):
            raise Refused("invalid_request", "to_version_required")
        _need_version(expected_version, op)
        if expected_version != pos_ver:
            raise Refused("stale", "stale", what="position", expected=expected_version,
                          current=pos_ver)
        parts = _snapshot(conn, position, to_version).get("entries")
        if not isinstance(parts, list):
            raise Refused("capability_missing", "snapshot_metadata_missing", ver=to_version)
        conn.execute("UPDATE knowledge SET removed_at=? WHERE position=? AND removed_at IS NULL", (now, position))
        nid = _next_id(conn, position)
        for i, part in enumerate(parts):
            conn.execute("INSERT INTO knowledge VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                         (position, "K%d" % (nid + i), part["section"], part["text"], part["why"],
                          json.dumps(part["when"], ensure_ascii=False), 1, actor, now))
        after_entries = _live(conn, position)
    elif op == "add":
        body = _text(text, op)
        if len(body) > ENTRY_LIMIT:
            raise Refused("invalid_request", "entry_too_long", limit=ENTRY_LIMIT, chars=len(body), before=0)
        changed = "K%d" % _next_id(conn, position)
        conn.execute("INSERT INTO knowledge VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                     (position, changed, (section or "").strip() or DEFAULT_SECTION, body,
                      (why or "").strip(), json.dumps(_stored_when(selectors or [], use_for), ensure_ascii=False),
                      1, actor, now))
        after_entries = _live(conn, position)
    else:
        if not id or not id.strip():
            raise Refused("invalid_request", "id_required", op=op)
        cur = next((e for e in entries if e["id"] == id), None)
        if cur is None:
            raise Refused("not_found", "entry_not_found", id=id)
        _need_version(expected_version, op)
        if expected_version != cur["version"]:
            raise Refused("stale", "stale", what="entry", expected=expected_version,
                          current=cur["version"])
        changed = id
        if op == "remove":
            conn.execute("UPDATE knowledge SET removed_at=? WHERE position=? AND entry_id=?", (now, position, id))
        else:
            body = _text(text, op)
            if len(body) > ENTRY_LIMIT and len(body) > len(cur["text"]):
                raise Refused("invalid_request", "entry_too_long", limit=ENTRY_LIMIT, chars=len(body),
                              before=len(cur["text"]))
            use_for = use_for or cur["use_for"]
            selectors = cur["when"] if selectors is None else selectors
            conn.execute(
                "UPDATE knowledge SET text=?, why=?, when_json=?, section=?, version=version+1, updated_by=?, "
                "updated_at=? WHERE position=? AND entry_id=?",
                (body, (why if why is not None else cur["why"]).strip(),
                 json.dumps(_stored_when(selectors, use_for), ensure_ascii=False),
                 (section or "").strip() or cur["section"], actor, now, position, id))
        after_entries = _live(conn, position)
    after = _chars(after_entries)
    for use in USE_FOR if op != "restore" else ():                  # 事务内：拒绝由调用方回滚
        if after[use] > USE_LIMIT and after[use] > before[use]:
            raise Refused("invalid_request", "use_full", use_for=use, limit=USE_LIMIT, before=before[use], chars=after[use],
                          entries=[{"id": e["id"], "chars": len(e["text"]),
                                    **{key: e[key] for key in ("updated_at", "given_at") if key in e}}
                                   for e in _with_given(conn, position, entries) if e["use_for"] == use])
    metadata = [dict(section=e["section"], text=e["text"], why=e["why"],
                     when=_stored_when(e["when"], e["use_for"])) for e in after_entries]
    snapshot = render(position, after_entries) + "# office-knowledge-metadata-v1 " + json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    conn.execute("INSERT INTO knowledge_snapshot VALUES(?,?,?)", (position, now_ver, snapshot))
    entry = next((e for e in after_entries if e["id"] == changed), None)
    return {"ok": True, "position": position, "op": op, "id": changed, "version": now_ver,
            **({"entry_version": entry["version"], "use_for": entry["use_for"]} if entry else {}),
            "chars": after, "use_limit": USE_LIMIT, "entries": len(after_entries), "updated_by": actor, "updated_at": now}


# ------------------------------------------------------------------ 上岗与查询自己时的摘要
def general(conn, position):
    return _fitting([e for e in _live(conn, position) if e["use_for"] == "general"])


def summary(conn, position, spec):
    """送进 `office.context` 的**本岗**摘要：职责、通用经验，和到别的时机才给的还有几条。"""
    entries, omitted = general(conn, position)
    counts = {use: sum(e["use_for"] == use for e in _live(conn, position)) for use in USE_FOR[1:]}
    return {"duties": [d.strip() for d in ((spec or {}).get("duties") or []) if isinstance(d, str) and d.strip()],
            "knowledge": {"general": [_brief(e) for e in entries], "omitted": omitted,
                          "others": {use: count for use, count in counts.items() if count}}}
