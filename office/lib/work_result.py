"""成果可回读 —— 一条纵切：交上去的字节能按**那一版**再读回来。"""
import hashlib
import json
import os
import re
import time

_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")
WRITE, DELETE = "write", "delete"
VERIFIED, MISSING, MISMATCH = "verified", "missing", "mismatch"


class ResultRefused(Exception):
    """成果读写被拒。`code` 是机器码，`message` 是给人看的一句话。"""

    def __init__(self, code, message, en=None, **detail):
        super().__init__(message)
        self.code, self.message, self.en, self.detail = code, message, en, detail

    def text(self, locale="zh"):
        return self.en if locale == "en" and self.en else self.message

    def say_more(self, zh, en):
        self.message, self.en = self.message.rstrip("。") + zh, self.en and self.en.rstrip(".") + en


def require_text(value, what, *, limit=None):
    """"必须是字符串且非空"那一句（`_check_shape` 与 `_resolve_person` 共用这一份）。"""
    if not isinstance(value, str) or not value or (limit is not None and len(value) > limit):
        raise ResultRefused("invalid_request", "%s 必须是非空字符串" % what,
                            en="%s must be a non-empty string" % what, field=what)


def is_position(conn, name):
    """A registered position may be vacant."""
    return isinstance(name, str) and bool(name.strip()) and conn.execute(
        "SELECT 1 FROM position_holders WHERE position=?", (name,)).fetchone() is not None


def principals(conn, actor):
    """Everyone this session answers for: itself and the positions it holds now.

    The only place that decides it. Reading, carrying, reviewing and managing Work all ask here."""
    return {actor, *(row[0] for row in conn.execute("SELECT position FROM position_holders WHERE holder=?", (actor,)))}


def _chunks(refs, size=200):
    """Keep batched queries below SQLite's parameter limit."""
    for start in range(0, len(refs), size):
        chunk = refs[start:start + size]
        if chunk:
            yield chunk


def responsible_people(conn, addresses):
    """Resolve current holders, keeping vacant positions distinct from personal addresses."""
    people = {address: address for address in addresses}
    for chunk in _chunks(list(people)):
        marks = ",".join("?" * len(chunk))
        people.update(conn.execute(
            f"SELECT position, holder FROM position_holders WHERE position IN ({marks})", chunk))
    return people


def scope_covers(grant_scope, ref):
    """授权覆盖判定：精确相同，或授权项是被引用的父前缀（按 / 分段）。"""
    if ref in grant_scope:
        return True
    parts = ref.split("/")
    for i in range(1, len(parts)):
        if "/".join(parts[:i]) in grant_scope:
            return True
    return False


def require_registered_scopes(conn, project_ref, scopes):
    registered = {r["ref"] for r in conn.execute(
        "SELECT ref FROM project_refs WHERE project_ref=? AND kind='workspace'",
        (project_ref,)).fetchall()}
    for s in scopes:
        if registered and s != project_ref and not scope_covers(registered, s):
            # Name what would work: a guess that fails otherwise turns into a request to register it.
            raise ResultRefused("out_of_scope",
                                "项目文件夹 %r 不属于项目 %s；已登记的有：%s"
                                % (s, project_ref, "、".join(sorted(registered))),
                                en="%r is not a project folder of %s; registered: %s"
                                   % (s, project_ref, ", ".join(sorted(registered))),
                                project_ref=project_ref, scope=s,
                                reason_code="workspace_not_registered")


def _scope_list(conn, prow, scope):
    """交付范围：没给就用这个项目**已登记的项目文件夹**（`project_refs` 里 kind=workspace）。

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


def current_submissions(conn, work_refs, *, verify=True):
    """Select the effective submission in the current epoch from one shared query.

    Automatic publication can use a compact projection to detect even a damaged
    pending row. Displaying, accepting or delivering a review requires verification.
    """
    current = {}
    fields = "s.*" if verify else "s.work_ref, s.sub_ref, s.submitted_by, s.final"
    for chunk in _chunks(list(dict.fromkeys(work_refs))):
        marks = ",".join("?" * len(chunk))
        for sub in conn.execute(
                f"SELECT {fields} FROM subs s JOIN work w USING (work_ref)"
                " WHERE s.state='effective' AND s.epoch_at_submit=w.epoch"
                f" AND s.work_ref IN ({marks}) ORDER BY s.work_ref, s.seq", chunk):
            ref = sub["work_ref"]
            if not verify:
                current[ref] = sub
            elif ref not in current and _valid_submission(sub):
                current[ref] = sub
    return current


def _valid_submission(sub):
    changes = change_set_of(sub["change_set_json"])
    try:
        return sub["sub_digest"] == digest_change_set(changes)
    except (KeyError, TypeError):
        return False


def current_submission(conn, work_ref):
    return current_submissions(conn, [work_ref]).get(work_ref)


def require_actor(actor):
    """受控身份那一句：这一族模块共用**一份**判据与一份话术（曾经五处各写一遍）。"""
    if not isinstance(actor, str) or not actor:
        raise ResultRefused("invalid_request", "缺少受控身份", en="a controlled actor is required")

def require_version(row, expected_version, work_ref=None):
    """乐观并发：读者手里的版本与库里不一致就拒（`stale`）。三处曾各写一遍同一条判据。"""
    if expected_version is None or expected_version == row["version"]:
        return
    ref = work_ref if work_ref is not None else row["work_ref"]
    raise ResultRefused("conflict", "%s 在你查看后有变化（你看到 v%s，当前 v%s）"
                        % (ref, expected_version, row["version"]),
                        en="%s changed after you looked (you saw v%s, now v%s)"
                           % (ref, expected_version, row["version"]),
                        work_ref=ref, expected=expected_version, current=row["version"],
                        state=row["state"], reason_code="stale")


def _sub_row(conn, sub_ref):
    """一次提交的行；没有就是 `not_found`。"""
    sub = conn.execute("SELECT * FROM subs WHERE sub_ref=?", (sub_ref,)).fetchone()
    if sub is None:
        raise ResultRefused("not_found", "提交 %r 不存在" % sub_ref,
                            en="submission %r does not exist" % sub_ref, sub_ref=sub_ref)
    return sub


def _work_row(conn, work_ref, *, or_none=False):
    """一件 Work 的行；没有就是 `not_found`（曾经 `work_flow` 里也有一份一模一样的）。"""
    row = conn.execute("SELECT * FROM work WHERE work_ref=?", (work_ref,)).fetchone()
    if row is None and not or_none:
        raise ResultRefused("not_found", "Work %r 不存在" % work_ref,
                            en="Work %r does not exist" % work_ref, work_ref=work_ref)
    return row


def digest_change_set(change_set):
    """Hash the exact artifact manifest shared by submission, review, and readback."""
    items = sorted((str(c["ref"]), str(c["exact_version"]), str(c["op"])) for c in change_set)
    encoded = json.dumps(items, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def store_name(exact_version):
    """`sha256:<64 hex>` → 库里的对象名；任何别的形状都不猜。"""
    m = _DIGEST.fullmatch(exact_version) if isinstance(exact_version, str) else None
    if not m:
        raise ResultRefused("invalid_request", "exact_version 必须是 sha256:<64 hex>",
                            en="exact_version must be sha256:<64 hex>", field="exact_version")
    return m.group(1)


def change_set_of(raw):
    """`subs.change_set_json` → 变更项清单。**一处解析、一处兜坏数据。**

    坏数据当空清单：清单本来就是"这次提交改了哪些东西"，读不出来就只能当作没有可用项，
    让调用方按各自语义回答（读面报"不在提交里"、挑选器跳过它）。非 dict 元素一律丢。
    """
    try:
        items = json.loads(raw or "[]")
    except ValueError:
        return []
    return [c for c in items if isinstance(c, dict)] if isinstance(items, list) else []


def check_ref_shape(ref, *, what="ref", path=True):
    """Validate logical references and the stricter subset used as artifact paths."""
    require_text(ref, what, limit=200)
    if "\n" in ref or ref != ref.strip() or (not path and any(ch.isspace() for ch in ref)):
        zh, en = ("换行或首尾空格", "line breaks or outer spaces") if path else ("空格或换行", "spaces or line breaks")
        raise ResultRefused("invalid_request", "%s 不能含%s" % (what, zh),
                            en="%s must not contain %s" % (what, en), field=what)
    if ref.startswith("/") or ref.endswith("/"):
        raise ResultRefused("invalid_request", "%s 不能以 / 开头或结尾" % what,
                            en="%s must not start or end with /" % what, field=what)
    parts = ref.split("/")
    if ".." in parts or (path and "" in parts):
        raise ResultRefused("invalid_request", "%s 不能含空段或 .. 段" % what,
                            en="%s must not contain empty or .. segments" % what, field=what)
    return ref


def read_version(store_root, want, consume, *, max_bytes=None):
    """Consume a stored version and verify its entire digest before returning a result."""
    digest, size = hashlib.sha256(), 0

    def chunks(fh):
        nonlocal size
        for block in iter(lambda: fh.read(256 * 1024), b""):
            digest.update(block)
            size += len(block)
            yield block

    try:
        with open(os.path.join(str(store_root), want), "rb") as fh:
            if max_bytes is not None and os.fstat(fh.fileno()).st_size > max_bytes:
                return None, {"reason": "too_large"}
            blocks = chunks(fh)
            data = consume(blocks)
            for _ in blocks:                 # Verify even bytes outside the requested page.
                pass
    except OSError as e:
        return None, {"reason": MISSING, "detail": e.strerror or "unreadable"}
    got = digest.hexdigest()
    if got != want:
        return None, {"reason": MISMATCH, "detail": got}
    return data, {"reason": None, "bytes": size}


def verify_change_set(change_set, *, store_root, staged_bytes=None):
    """每一项的核验结论（**记在条目上**，不是整批一个布尔）。

    删除项没有新内容可核（`delete_has_no_content`），这与"核不到"不是同一件事。
    """
    staged_bytes = staged_bytes or {}
    out = []
    for item in change_set:
        entry = dict(item)
        if entry.get("op") == DELETE:
            entry["content_verified"] = False
            entry["content_check"] = {"reason": "delete_has_no_content"}
        else:
            digest = store_name(entry.get("exact_version"))
            if digest in staged_bytes:
                why = {"reason": None, "bytes": staged_bytes[digest]}
            else:
                _, why = read_version(store_root, digest, lambda _: None)
            entry["content_verified"] = why["reason"] is None
            entry["content_check"] = why
        out.append(entry)
    return out


def now_text(now_ts=None):
    """库里的一切时刻只有一种写法 —— 与 Core 的 `_now()` 同一个本机格式。

    两种写法混存会让"先还是后"的判断在字符串比较下出错（`T` 与空格不同字节），而这张库里的
    时刻本来就是给人看、给按字符串排序用的。
    """
    return time.strftime("%Y-%m-%d %H:%M:%S",
                         time.localtime(now_ts) if now_ts is not None else time.localtime())


def record_result(conn, actor, *, work_ref, change_set, store_root, epoch, act_key, note="",
                  final=False, now_ts=None, staged_bytes=None):
    """写一次提交（`subs` 一行），返回这次提交的事实。

    `final`：1.1 的最终交付标记，原样写进 `subs.final`。收不收、会不会因此关闭 Work 是审核/终交
    那一步的事，不在这里决定。
    """
    require_actor(actor)
    if not isinstance(change_set, (list, tuple)) or (not change_set and not (isinstance(note, str) and note.strip())):
        raise ResultRefused("invalid_request", "没有文件时，把结论写在 note",
                            en="With no file, put the result in note", field="note")
    checked, seen = [], set()
    for item in change_set:
        if not isinstance(item, dict):
            raise ResultRefused("invalid_request", "change_set 每项须为 {ref, exact_version, op}",
                                en="each change_set item must be {ref, exact_version, op}")
        ref, op = item.get("ref"), item.get("op") or WRITE
        check_ref_shape(ref)
        if op not in (WRITE, DELETE):
            raise ResultRefused("invalid_request", "op 只能是 write 或 delete",
                                en="op must be write or delete", field="op")
        if ref in seen:
            raise ResultRefused("invalid_request", "change_set 重复成果 %r" % ref,
                                en="change_set repeats %r" % ref, field="ref")
        seen.add(ref)
        if op == DELETE:
            checked.append({"ref": ref, "exact_version": "tombstone", "op": DELETE})
        else:
            # 写项先过令牌形状：一个写不进库的名字不该走到核验那一步。
            store_name(item.get("exact_version"))
            checked.append({"ref": ref, "exact_version": item["exact_version"], "op": WRITE})
    verified = verify_change_set(checked, store_root=store_root, staged_bytes=staged_bytes)

    digest = digest_change_set(checked)
    n = conn.execute("SELECT COUNT(*) AS n FROM subs WHERE work_ref=?", (work_ref,)).fetchone()[0] + 1
    sub_ref = "%s/S%d" % (work_ref, n)
    conn.execute(
        "INSERT INTO subs(sub_ref, work_ref, seq, change_set_json, sub_digest, submitted_by,"
        " epoch_at_submit, state, created_at, act_key, note, final) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (sub_ref, work_ref, n,
         json.dumps(checked, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
         digest, actor, epoch, "effective", now_text(now_ts), act_key, note or "",
         1 if final else 0))
    return {"sub_ref": sub_ref, "work_ref": work_ref, "seq": n, "sub_digest": digest,
            "final": bool(final), "change_set": verified}


def _project_row(conn, project_ref, *, or_none=False):
    """取项目行。`or_none=True` 时项目不在就给 None，由调用方决定要不要拒绝。"""
    prow = conn.execute("SELECT * FROM projects WHERE project_ref=?", (project_ref,)).fetchone()
    if prow is None and not or_none:
        raise ResultRefused("not_found", "项目 %r 不存在" % project_ref,
                            en="project %r does not exist" % project_ref, project_ref=project_ref)
    return prow


def may_read_work(conn, actor, row, prow=None, *, management=None, holders=None):
    """**唯一**的"这个人读不读得到这件 Work"。`prow` 只是省一次查询，不给就在这里取。"""
    if row is None:
        return False
    prow = prow or _project_row(conn, row["project_ref"], or_none=True)
    if prow is None:
        return False
    if (prow["visibility"] or "shared") != "private":
        return True
    if holders is None:
        holders = principals(conn, actor)
    if row["assignee_ref"] in holders or row["reviewer_ref"] in holders:
        return True
    return management is not None and management(row["project_ref"])


def require_read_work(conn, actor, row, prow=None, *, management=None, holders=None):
    """读权那道门：判据只有 `may_read_work` 一处，这句话也只有一处。"""
    if not may_read_work(conn, actor, row, prow, management=management, holders=holders):
        raise ResultRefused("forbidden", "读不到这件 Work",
                            en="this Work is not readable by you", work_ref=row["work_ref"])


def _latest_with_state(conn, work_ref, state):
    return conn.execute("SELECT * FROM subs WHERE work_ref=? AND state=? ORDER BY seq DESC LIMIT 1",
                        (work_ref, state)).fetchone()


def final_submission(conn, work):
    """Follow the completion decision; keep the old fallback for unmarked history.

    A round called off leaves the Work with what the one before it delivered."""
    ref = work["work_ref"]
    state = {"review_accept": "accepted", "final_unaudited": "effective"}.get(work["completion_basis"])
    if work["epoch"] > 1:
        found = round_result(conn, ref, work["epoch"])
        if found is not None:
            return found
    elif state is not None:
        return conn.execute(
            "SELECT * FROM subs WHERE work_ref=? AND state=? AND final=1 AND epoch_at_submit=?"
            " ORDER BY seq DESC LIMIT 1", (ref, state, work["epoch"])).fetchone()
    return (_latest_with_state(conn, ref, "accepted") or _latest_with_state(conn, ref, "effective"))


def round_result(conn, work_ref, upto, *, exactly=False):
    """What the last finished round up to this one delivered, or this very one. Only for rounds that are over: in the one
    under way, a delivery that waits for its review looks the same."""
    return conn.execute(
        "SELECT * FROM subs WHERE work_ref=? AND final=1 AND state IN ('accepted','effective')"
        " AND epoch_at_submit%s? ORDER BY epoch_at_submit DESC, seq DESC LIMIT 1" % ("=" if exactly else "<="),
        (work_ref, upto)).fetchone()


def latest_result(conn, work):
    """What this Work has to show for itself: its final delivery once done, that of the round before while another is under way."""
    if work["state"] == "Done":
        return final_submission(conn, work)
    return round_result(conn, work["work_ref"], work["epoch"] - 1) if work["epoch"] > 1 else None


def _match_path(changes, path):
    """`path` → 提交里那一项（**含删除记录**）。完整 ref 优先；没完全相同的才按路径段收尾找。"""
    want = path or ""
    while want.startswith("./"):        # 只去掉真正的 `./` 前缀（可以叠几层）
        want = want[2:]
    want = want.lstrip("/")            # ref 不以 `/` 开头；开头的 `/` 从来不是名字的一部分
    if not want:
        return None
    exact = [c for c in changes if isinstance(c, dict) and c.get("ref") == want]
    if exact:
        return exact[0]
    tail = [c for c in changes
            if isinstance(c, dict) and str(c.get("ref", "")).endswith("/" + want)]
    return tail[0] if len(tail) == 1 else None


def _previous_sub_with(conn, sub, ref):
    """同一件 Work 里、比这份更早、且把这个 `ref` 当**写入**的那一份 —— "旧版仍可读"的指向。"""
    for r in conn.execute("SELECT sub_ref, change_set_json FROM subs WHERE work_ref=? AND seq<? "
                          "ORDER BY seq DESC", (sub["work_ref"], sub["seq"])):
        for c in change_set_of(r["change_set_json"]):
            if isinstance(c, dict) and c.get("ref") == ref and (c.get("op") or WRITE) != DELETE:
                return r["sub_ref"]
    return None


def _deleted_in_submission(conn, sub, ref):
    """要读的那一项是**这一版的删除记录**：这一版没有字节，但这不是"没有这项成果"。

    `reason_code` 是给线路分辨用的（`refused()` 会把它提到顶层）：真的没有这一项时不带它，
    所以"删了"与"根本没有"在机器码这一层也分得开。
    """
    prev = _previous_sub_with(conn, sub, ref)
    hint_zh = "；更早的版本在 %r 里仍可读" % prev if prev else ""
    hint_en = "; the earlier version is still readable in %r" % prev if prev else ""
    raise ResultRefused(
        "not_found",
        "%r 在提交 %r 里是**删除记录**：这一版没有字节%s" % (ref, sub["sub_ref"], hint_zh),
        en="%r is a deletion record in submission %r: there are no bytes for this version%s"
           % (ref, sub["sub_ref"], hint_en),
        sub_ref=sub["sub_ref"], path=ref, ref=ref,
        reason_code="deleted_in_submission", previous_sub_ref=prev)


def _readable_submission(conn, actor, work_ref, sub_ref, management, holders):
    """Authorize before looking at an item's presence or metadata."""
    if sub_ref is not None:
        sub = _sub_row(conn, sub_ref)
        row = _work_row(conn, sub["work_ref"])
    else:
        if work_ref is None:
            raise ResultRefused("invalid_request", "需要 work_ref 或 sub_ref",
                                en="work_ref or sub_ref is required", field="work_ref")
        row = _work_row(conn, work_ref)
    require_read_work(conn, actor, row, management=management, holders=holders)
    if work_ref is not None and work_ref != row["work_ref"]:
        raise ResultRefused("invalid_request", "sub_ref 须属于指定的 Work",
                            en="sub_ref must belong to the given Work", field="sub_ref")
    if sub_ref is None:
        if row["state"] == "Done":
            sub = final_submission(conn, row)
        else:
            sub = (current_submission(conn, work_ref) or latest_result(conn, row)
                   or _latest_with_state(conn, work_ref, "accepted"))
        if sub is None:
            raise ResultRefused("not_found",
                                "%s 还没有待审或最终的提交（要读历史提交请给 sub_ref）" % work_ref,
                                en="%s has no pending or final submission (pass sub_ref to read an "
                                   "earlier one)" % work_ref, work_ref=work_ref)
    return row, sub


def compare_submissions(conn, actor, *, work_ref, sub_ref, compare_to, path, management):
    row, sub = _readable_submission(conn, actor, work_ref, sub_ref, management, None)
    require_text(compare_to, "compare_to", limit=200)
    # Both submissions belong to the Work just authorized. A foreign ref reveals no metadata.
    base = conn.execute("SELECT * FROM subs WHERE sub_ref=? AND work_ref=? AND seq<?",
                        (compare_to, row["work_ref"], sub["seq"])).fetchone()
    if base is None:
        raise ResultRefused("invalid_request", "compare_to 须为本 Work 更早的提交",
                            en="compare_to must be an earlier submission of this Work", field="compare_to")
    before, after = ({c["ref"]: c for c in change_set_of(s["change_set_json"])
                      if isinstance(c.get("ref"), str) and c["ref"]}
                     for s in (base, sub))
    changes = []
    for ref in sorted(before.keys() | after.keys()):
        old, new = before.get(ref, {}), after.get(ref, {})
        old_version = old.get("exact_version") if old.get("op") != DELETE else None
        new_version = new.get("exact_version") if new.get("op") != DELETE else None
        if not new:
            status = "not_submitted"
        elif new.get("op") == DELETE:
            status = "deleted"
        elif not old_version:
            status = "added"
        else:
            status = "unchanged" if old_version == new_version else "modified"
        changes.append({"ref": ref, "status": status, "exact_version": new_version,
                        "base_exact_version": old_version})
    if path is not None:
        hit = _match_path(changes, path)
        if hit is None:
            raise ResultRefused("not_found", "比较中未找到此路径（或需使用完整 ref）",
                                en="Path not found in comparison (or use its full ref)", path=path)
        changes = [hit]
    else:
        changes.sort(key=lambda item: item["status"] in ("unchanged", "not_submitted"))
    return {"work_ref": row["work_ref"], "sub_ref": sub["sub_ref"], "compare_to": base["sub_ref"],
            "project_ref": row["project_ref"]}, changes


def read_by_path(conn, actor, *, work_ref=None, sub_ref=None, path=None, management=None, holders=None):
    """定位并授权 Work 成果，返回不可变摘要供事务外读取。路径不唯一时要求写完整 ref。"""
    row, sub = _readable_submission(conn, actor, work_ref, sub_ref, management, holders)
    changes = change_set_of(sub["change_set_json"])
    if not changes:                                     # All there is to read is what they wrote.
        return {"work_ref": row["work_ref"], "sub_ref": sub["sub_ref"], "files": [], "note": sub["note"]}
    if path is None:
        if len(changes) != 1:
            raise ResultRefused("invalid_request", "这次提交有多个文件，需要 path 选一个",
                                en="This submission holds several files; pass path to choose one",
                                sub_ref=sub["sub_ref"], field="path", files=[c.get("ref") for c in changes][:20])
        path = changes[0].get("ref")
    hit = _match_path(changes, path)
    if hit is None:
        raise ResultRefused("not_found", "%r 不在提交 %r 里（或用完整 ref）" % (path, sub["sub_ref"]),
                            en="%r is not in submission %r (or the path is ambiguous; use the full ref)"
                               % (path, sub["sub_ref"]), sub_ref=sub["sub_ref"], path=path)
    if (hit.get("op") or WRITE) == DELETE:
        _deleted_in_submission(conn, sub, hit["ref"])
    exact_version = hit["exact_version"]
    return {"work_ref": row["work_ref"], "sub_ref": sub["sub_ref"], "ref": hit["ref"],
            "exact_version": exact_version, "project_ref": row["project_ref"]}
