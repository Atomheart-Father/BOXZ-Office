"""用量与发版的读写。Core 混入，只依赖 Core 的显式契约；文字在 work_usage_text.json。"""
import hashlib
import json
import time
from functools import cache
from itertools import chain, islice
from pathlib import Path

from delivery.process_observer import births
from delivery.selection import delivery_projection
from delivery.worker import quota_state
from lib.fields import STRING, between, fields, optional
from lib.host_discovery import HOSTS, checks_own_mail, session_link
from work_history import USAGE_KEYS, UsageSum, attribute_usage, combine_usage
from work_release import not_releaser, release_projects
from work_result import may_read_work, now_text, principals

TEXT = json.loads(Path(__file__).with_name("work_usage_text.json").read_text(encoding="utf-8"))
ACTION = "usage.record"
ISSUED_AT = "SELECT MIN(acted_at_ms)/1000.0 FROM binding_events WHERE binding_id={} AND op='registered'"


RELEASE = Path(__file__).resolve().parents[2]
HOST_FILES = ("ext", "opencode", "bin/office-agy", "delivery/messages.json")


def _commit(release):
    try:
        return json.loads((release / "DEPLOY_SOURCE.json").read_text(encoding="utf-8")).get("commit")
    except (OSError, ValueError, AttributeError):
        return None


@cache
def running_version():
    """The release this daemon runs, or None for a source checkout."""
    return _commit(RELEASE)


def _host_files(release):
    office = release / "office"
    return {path.relative_to(office): path.read_bytes() for name in HOST_FILES
            for path in (office / name, *(office / name).rglob("*")) if path.is_file()}


@cache
def same_host_files(version):
    """Does a session that loaded this release run the same host code as ours? Not if that release is gone."""
    loaded = RELEASE.parent / version[:12]
    try:
        return _commit(loaded) == version and _host_files(loaded) == _host_files(RELEASE)
    except OSError:
        return False


def needs_reopening(version):
    """Whether a session that loaded this release still runs host code from before ours. An unknown one counts as ours."""
    return running_version() is not None and version not in (None, running_version()) and not same_host_files(version)


def record_temporary_usage(conn, run, manager, usage):
    """An ephemeral process uses its Work as the only attribution target."""
    # Claude names each model it used. The others run one, recorded as sessions do: without the provider.
    models = usage if run["host"] == "claude" else {run["model"].split("/", 1)[-1] or None: usage}
    for model, tokens in models.items():
        if not any(tokens.values()):
            continue
        conn.execute(
            "INSERT OR IGNORE INTO usage(entry_id,harness,actor,work_ref,role_in_work,model,"
            " tokens_in,tokens_out,tokens_cache,attribution,at) VALUES(?,?,?,?,'assignee',?,?,?,?,'temporary',?)",
            (f"work-once:{run['run_id']}:{model}", run["host"], manager, run["work_ref"], model,
             *(tokens.get(key) for key in USAGE_KEYS), time.time()))


class UsageOperations:
    def _usage_bad(self, field, msg, code="invalid_request", **kw):
        t = TEXT[msg]
        return self.CoreError(code, t["zh"].format(**kw), en=t["en"].format(**kw), field=field)

    def _usage_row(self, conn, actor, binding, surface, i, e, now_ts):
        """一条条目 → (行, 去重参数)。字段只在这里校验一遍。"""
        if not isinstance(e, dict):
            raise self._usage_bad("entries", "entry_shape", i=i)
        text = lambda v: v.strip() if isinstance(v, str) and v.strip() else None       # noqa: E731
        entry_id, harness = text(e.get("entry_id")), text(surface)
        if entry_id is None:
            raise self._usage_bad("entry_id", "entry_id", i=i)
        if harness is None:
            raise self._usage_bad("harness", "harness", i=i)
        at = e.get("at")
        at = (float(now_ts) if now_ts is not None else time.time()) if at is None else at
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            raise self._usage_bad("at", "at", i=i)
        tokens = e.get("tokens") if isinstance(e.get("tokens"), dict) else {}
        if set(tokens) - {"in", "out", "cache"}:
            raise self._usage_bad("tokens", "tokens_unknown", i=i, key=sorted(set(tokens) - {"in", "out", "cache"}))
        n = {}
        for key in ("in", "out", "cache"):
            v = tokens.get(key, e.get(key))
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
                raise self._usage_bad(key, "tokens", i=i, key=key)
            n[key] = v
        work_ref = role = None
        ref = text(e.get("ref"))
        if ref and (r := conn.execute("SELECT work_ref FROM subs WHERE sub_ref=? AND submitted_by=?",
                                      (ref, actor)).fetchone()):
            work_ref, role = r["work_ref"], "assignee"
        elif ref and (r := conn.execute("SELECT work_ref FROM reviews WHERE review_ref=? AND decided_by=?",
                                        (ref, actor)).fetchone()):
            work_ref, role = r["work_ref"], "reviewer"
        key = hashlib.sha256(("%s\n%s\n%s" % (harness, binding[0], entry_id)).encode()).hexdigest()
        return ((key, harness, binding[0] or None, actor, None, work_ref, role, e.get("model"),
                 n["in"], n["out"], n["cache"], "measured" if work_ref else "unassigned", float(at)),
                {"entry_id": entry_id, "harness": harness, "session_ref": binding[0], "at": e.get("at"),
                 "ref": ref})

    def usage_record(self, actor, *, entries, act_key, now_ts=None):
        self._check_actor(actor)
        if not isinstance(entries, (list, tuple)) or not entries:
            raise self._usage_bad("entries", "entries")
        with self._txn() as conn:
            binding = self._current_binding()
            surface = (self._pending_ctx_ctx() or {}).get("surface")
            got = [self._usage_row(conn, actor, binding, surface, i, e, now_ts)
                   for i, e in enumerate(entries)]
            replay, digest = self.storage.action_replay(conn, actor, ACTION, act_key,
                                                        {"entries": [p for _, p in got]})
            if replay is not None:
                return replay
            # 签发之前的条目不是本次绑定的用量（会话的旧记录在签发后才被适配层读到）：不入账，回执计数。
            issued = conn.execute(ISSUED_AT.format("?"), (binding[0],)).fetchone()[0]
            fresh = [r for r, _ in got if issued is None or r[-1] >= issued]
            added = 0
            for row in fresh:
                added += conn.execute(
                    "INSERT OR IGNORE INTO usage(entry_id, harness, binding_id, actor, position, work_ref,"
                    " role_in_work, model, tokens_in, tokens_out, tokens_cache, attribution, at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", row).rowcount
            if added:
                attribute_usage(conn, actor, now_text(min(row[-1] for row in fresh)))
            out = {"ok": True, "added": added, "duplicated": len(fresh) - added, "skipped": len(got) - len(fresh),
                   "binding_id": binding[0] or None, "generation": binding[1] or None}
            self.storage.record_action(conn, actor, ACTION, act_key, digest, out, now_ts)
            return out

    @fields(limit=optional(between(1, 200)), cursor=optional(STRING))
    def usage_read(self, actor, *, project_ref=None, group_by=None, limit=None, cursor=None, now_ts=None):
        """`project_ref` 缺省 = 我自己的用量；给了 = 这个项目里我读得到的 Work（读权 = `work.list role=all`）。
        `counted` 已计入（逐 Work×角色，只合计 token）；`uncovered`：`missing` 宿主没报的格各缺几条，
        个人视图另有 `unassigned` 归不到 Work 的（未归属只在个人汇总里出现），项目视图另有 `works` 还没有
        记录的 Work；`total` = 各组之和。"""
        self._check_actor(actor)
        if group_by not in (None, "binding") or (group_by == "binding" and project_ref is not None):
            raise self.CoreError("invalid_request", "group_by=binding 不与 project_ref 同用",
                                 en="group_by must be binding, without project_ref", field="group_by")
        by_binding = group_by == "binding"
        fields = ("binding_id", "actor", "harness", "position") if by_binding else ("work_ref", "role_in_work")
        # Temporary workers have no thread of their own and share one row.
        group_columns = ", ".join(f"iif(attribution='temporary', 'temporary', {field})"
                                  if field in ("actor", "harness") else field for field in fields)
        order = f"{fields[0]} IS NULL, {group_columns}"
        with self._txn(read_only=True) as conn:
            eligible = f"at >= COALESCE(({ISSUED_AT.format('usage.binding_id')}), at)"
            where, params = "actor=? AND ", (actor,)
            if by_binding and actor == self._request_user():
                where, params = "", ()
            elif project_ref is None:
                where += "attribution <> 'temporary' AND "
            if project_ref is not None:
                project = conn.execute("SELECT * FROM projects WHERE project_ref=?", (project_ref,)).fetchone()
                holders = principals(conn, actor) if project and project["visibility"] == "private" else None
                manage = cache(lambda pr: self._can_manage_project(conn, actor, pr))
                refs = [w["work_ref"] for w in conn.execute("SELECT * FROM work WHERE project_ref=?", (project_ref,))
                        if may_read_work(conn, actor, w, project, management=manage, holders=holders)]
                where, params = "work_ref IN (SELECT value FROM json_each(?)) AND ", (json.dumps(refs),)
            conn.create_aggregate("usage_sum", 5, UsageSum)
            rows = conn.execute(
                f"SELECT {group_columns}, usage_sum(harness, attribution, tokens_in, tokens_out, tokens_cache) AS totals"
                f" FROM usage WHERE {where}{eligible} GROUP BY {group_columns} ORDER BY {order}", params).fetchall()
        groups, missing = [], dict.fromkeys(USAGE_KEYS, 0)
        for row in rows:
            totals = json.loads(row["totals"])
            gaps = totals.pop("missing")
            if by_binding:
                key = dict(zip(fields, row))
            else:
                work_ref = row["work_ref"]
                key = {"work_ref": work_ref, "role": row["role_in_work"], "unassigned": work_ref is None}
                if work_ref:
                    for k in USAGE_KEYS:
                        missing[k] += gaps[k]
            groups.append({**key, **totals})
        out = {"ok": True, "actor": actor, "project_ref": project_ref,
               "groups": groups, "total": combine_usage(groups)}
        if by_binding:
            out["group_by"] = group_by
        else:
            counted = [r for r in groups if r["work_ref"]]
            uncovered = {"missing": missing}
            if project_ref is None:
                lost = [r for r in groups if not r["work_ref"]]
                uncovered["unassigned"] = combine_usage(lost) if lost else None
            else:
                uncovered["works"] = sorted(set(refs) - {r["work_ref"] for r in counted})
            out.update(counted=combine_usage(counted), uncovered=uncovered)
        if limit is not None or cursor is not None:
            keys = fields if by_binding else ("work_ref", "role")
            self._page_usage_details(out, keys, limit or 50, cursor)
        return out

    def _page_usage_details(self, out, keys, limit, cursor):
        uncovered = out.get("uncovered", {})
        details = chain((([g[key] for key in keys], g) for g in out["groups"]),
                        (([ref], ref) for ref in uncovered.get("works", ())))
        if cursor is not None:
            # Resume after the precise visible group, even if earlier groups were added.
            try:
                anchor = json.loads(cursor)
            except ValueError:
                anchor = None
            if not any(key == anchor for key, _ in details):
                raise self.CoreError("invalid_request", "用量明细已变化或游标无效，请从首页重读",
                                     en="Usage details changed or the cursor is invalid. Read the first page again.",
                                     field="cursor")
        page = list(islice(details, limit))
        if next(details, None) is not None:
            out["next_cursor"] = json.dumps(page[-1][0], ensure_ascii=False, separators=(",", ":"))
        if cursor is not None or "next_cursor" in out:
            out["group_count"] = len(out["groups"])
            if "works" in uncovered:
                uncovered["work_count"] = len(uncovered["works"])
        out["groups"] = [item for _, item in page if isinstance(item, dict)]
        if "works" in uncovered:
            uncovered["works"] = [item for _, item in page if isinstance(item, str)]

    @fields(project_ref=optional(STRING))
    def release_status(self, actor, *, project_ref=None, now_ts=None):
        """本项目的发版和窗口。跨项目发版沿用登记时的全项目授权要求。"""
        self._check_actor(actor)
        with self._txn(read_only=True) as conn:
            if project_ref is None and actor == self._request_user():
                return {"ok": True, "project_ref": None, "latest": None, "releases": [],
                        "windows": self._release_windows(conn, operator=True)}
            managed = self._managed_project_refs(conn, actor)
            if not managed or (project_ref is not None and project_ref not in managed):
                raise not_releaser(actor)
            if project_ref is None:
                own = self._projects_run_by(conn, actor)
                if len(own) != 1:
                    raise self.CoreError("invalid_request", "请指定要查的发版项目",
                                         en="Specify the project whose release status you want.",
                                         field="project_ref", projects=sorted(managed))
                project_ref = next(iter(own))
            releases = []
            for row in conn.execute("SELECT * FROM releases ORDER BY rowid DESC"):
                projects = release_projects(conn, json.loads(row["work_refs_json"]))
                if project_ref in projects and projects <= managed:
                    releases.append({k: row[k] for k in row.keys() if k != "work_refs_json"})
                    if len(releases) == 5:
                        break
            members = {actor, *self._project_managers(conn, project_ref)}
            members.update(r[0] for r in conn.execute(
                "SELECT position FROM position_holders WHERE project_ref=?"
                " UNION SELECT assignee_ref FROM work WHERE project_ref=?"
                " UNION SELECT reviewer_ref FROM work WHERE project_ref=?", (project_ref,) * 3) if r[0])
            holders = [r[0] for r in conn.execute(
                "SELECT holder FROM position_holders WHERE holder IS NOT NULL"
                " AND position IN (SELECT value FROM json_each(?))", (json.dumps(sorted(members)),))]
            members.update(holders)
            latest = releases[0]["version"] if releases else None
            windows = self._release_windows(conn, latest, sorted(members))
        return {"ok": True, "project_ref": project_ref, "latest": latest, "releases": releases, "windows": windows}

    @staticmethod
    def _harness(binding_id, ref):
        """Which host a session runs in, by its name; None if Office cannot tell."""
        name = binding_id.removesuffix("-" + ref) if ref else ""
        if ref and Path(ref).is_absolute() and Path(ref).suffix == ".jsonl":
            return "pi"
        return name if name != binding_id and (checks_own_mail(ref) or name in HOSTS) else None

    def _release_windows(self, conn, latest=None, members=None, *, operator=False):
        members = json.dumps(members) if members is not None else None
        windows, quota_by_session, processes = [], {}, {}
        for row in conn.execute(
                "SELECT b.binding_id, b.actor, b.generation, b.host_session_ref, bs.value_json"
                " FROM bindings b LEFT JOIN binding_state bs ON bs.binding_id=b.binding_id"
                " AND bs.generation=b.generation AND bs.key=? WHERE b.state='active' AND b.revoked_at IS NULL"
                " AND (? IS NULL OR b.actor IN (SELECT value FROM json_each(?))) ORDER BY b.binding_id",
                (self.LOADED_KEY, members, members)):
            state = json.loads(row["value_json"] or "{}")
            version = state.get("version")
            window = {k: row[k] for k in ("binding_id", "actor", "generation")}
            window.update(version=version, known=version is not None,
                          is_latest=None if version is None or latest is None else version == latest)
            if operator:
                ref = row["host_session_ref"]
                own_mail = checks_own_mail(ref)
                harness = self._harness(row["binding_id"], ref)
                position = "@" + row["actor"] if self._is_position_address(conn, row["actor"]) else None
                if ref and ref not in quota_by_session:
                    quota_by_session[ref] = quota_state(conn, row["binding_id"], row["generation"])
                delivery = delivery_projection(conn, row["actor"]) if ref else {}
                window.update(host_session_ref=ref or None, harness=harness, position=position, checks_own_mail=own_mail,
                              link=session_link(harness, ref, state.get("native_id")),
                              delivery_pending=delivery.get("pending"), delivery_automatic=delivery.get("automatic"),
                              delivery_in_flight=delivery.get("in_flight"), delivery_unresolved=delivery.get("unresolved"), quota=quota_by_session.get(ref))
            if state.get("process_birth"):
                processes[len(windows)] = (state["process_pid"], state["process_birth"]), state["at"]
            windows.append(window)
        # 报版本的是宿主自己的长驻进程，它不在了就不算。一个进程可以先后或同时带几个会话，以它最后一次上报为准。
        alive = births(pid for (pid, _), _ in processes.values())
        latest_in = {process: windows[index] for index, (process, _) in sorted(processes.items(), key=lambda item: item[1][1])}
        for index, ((pid, born), _) in processes.items() if alive is not None else ():
            running = alive.get(pid) == born
            windows[index]["running"] = running
            if running and operator:
                # moved_on：这个进程后来换成了别的会话（同一个终端里 /new、/resume）。
                windows[index].update(pid=pid, moved_on=latest_in[pid, born]["host_session_ref"] != windows[index]["host_session_ref"])
            if running_version():
                windows[index]["outdated"] = running and needs_reopening(latest_in[pid, born]["version"])
        return windows
