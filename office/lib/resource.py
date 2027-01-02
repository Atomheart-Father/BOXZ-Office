"""Resources 只有一条真实能力路径：读本机 Skills/MCP 清单、显式扫描登记 MCP、按全局或项目工作区切换宿主配置。"""
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from copy import copy
from functools import cache, partial
from pathlib import Path

from lib import host_discovery, local_mcp, managed_mcp, managed_skills, native_resources, project_tree, shared_tools
from storage import PROJECT_ARCHIVE_PREFIX, read_workspace_map

# Keep the stored key used by earlier versions. Both directions share the same pending scopes.
_MCP_PENDING_PREFIX = "resource.mcp.pending-off:"


def _mcp_pending(conn):
    return {key.removeprefix(_MCP_PENDING_PREFIX): set(json.loads(value)) for key, value in conn.execute(
        "SELECT k,v FROM meta WHERE k GLOB ?", (_MCP_PENDING_PREFIX + "*",))}


def _save_mcp_pending(conn, key, workspaces):
    if workspaces:
        conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                     (key, json.dumps(sorted(workspaces))))
    else:
        conn.execute("DELETE FROM meta WHERE k=?", (key,))


#: Why a tool still has a Skill after its row was turned off.
_LEFT_ON = {"global_only": "unsupported: can only be switched off globally",
            "no_switch": "unsupported: has no switch for one Skill"}
#: The desktop app hands these to its sessions as a plugin, which the switch for one Skill does not reach.
_CLAUDE_ACCOUNT = "unsupported: Claude Desktop takes it from the Claude account"

#: These follow the global MCP setting in every project.
_GLOBAL_MCP = ("agy", "dsh")

#: One row per Skill name: when it was first and last opened, how often, and in which tool last.
_SKILL_USE_PREFIX = "skill.used:"


def record_skill_use(conn, name, *, ts, host):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (_SKILL_USE_PREFIX + name,)).fetchone()
    use = json.loads(row[0]) if row else {"first": ts, "at": ts, "count": 0}
    if ts >= use["at"]:
        use.update(at=ts, **({"host": host} if host else {}))
    use.update(first=min(ts, use["first"]), count=use["count"] + 1)
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (_SKILL_USE_PREFIX + name, json.dumps(use)))


def _skill_uses(conn):
    return {key.removeprefix(_SKILL_USE_PREFIX): json.loads(value) for key, value in conn.execute(
        "SELECT k,v FROM meta WHERE k GLOB ?", (_SKILL_USE_PREFIX + "*",))}


def _same_file(left, right):
    """同一目录的别名（大小写、符号链接）按文件身份判断。"""
    try:
        return Path(left).samefile(right)
    except OSError:
        return Path(left) == Path(right)


def _inside(child, parent):
    """child 是否就是 parent 或在其物理目录之下；兼容 macOS 大小写别名。"""
    if _same_file(child, parent):
        return True
    try:
        Path(child).relative_to(parent)
        return True
    except ValueError:
        pass
    probe = Path(child).parent
    while True:
        if _same_file(probe, parent):
            return True
        if probe == probe.parent:
            return False
        probe = probe.parent


def _present(root):
    """Whether a registered folder is there and can be read."""
    try:
        return root is not None and root.is_dir()
    except OSError:
        return False


def _skill_source(row):
    """The original Skill directory, never a host link or a managed target."""
    source = row.get("source_path")
    if isinstance(source, str) and source:
        path = Path(source)
        return path.parent if path.name == "SKILL.md" else path
    for host in row.get("hosts", ()):
        source = host.get("source")
        if isinstance(source, str) and source:
            path = Path(source)
            return path.parent if path.name == "SKILL.md" else path
    return None


def _from_folder(row, root):
    """Whether this copy, or this version of it, comes from the project folder and from no tool's own."""
    if not row.get("source_workspace"):
        return False
    sources = next((version["sources"] for version in row.get("versions") or () if version["id"] == row["id"]), None)
    return any(Path(source).is_relative_to(root) for source in sources or [row["source_workspace"]])


def _in_use(group):
    """The row that stands for one name: the copy the tools use, or else the one Office does not keep."""
    return next((row for row in group if any(host["enabled"] for host in row["hosts"])),
                next((row for row in group if "source_path" not in row), group[0]))


def _from_claude_account(source):
    return (Path(native_resources.managed_global_dirs()[1]) / "synced").resolve() in Path(source).resolve().parents


def _only_copies(rows, installed, linked):
    """用户自己的 Skill 里只有一份、又不是每个工具都看得到的。Claude 账号同步来的由 Claude 增删，不往别处放。"""
    names = Counter(row["name"] for row in rows)
    everyone = {host for host in managed_skills.HOSTS if installed.get(host)}
    for row in rows:
        source = _skill_source(row)
        if source is None or names[row["name"]] > 1 or _from_claude_account(source):
            continue
        if row["name"] in linked or everyone - {host["host"] for host in row["hosts"]}:
            yield source.resolve()


def _spare(row):
    """邮局能启用、但这个范围里还没用上的 Skill 副本（宿主自己发现的行没有 linked）。"""
    return all(host.get("linked") is False for host in row["hosts"])


def _fingerprint(root):
    """One full-directory fingerprint; symlinks and unreadable files never merge."""
    digest, size, files = hashlib.sha256(), 0, 0
    root = Path(root)
    if not root.is_dir():
        return "", 0, 0, False
    comparable = True
    for base, dirs, names in os.walk(root, followlinks=False):
        for name in sorted(dirs):
            if Path(base, name).is_symlink():
                comparable = False
        dirs[:] = sorted(name for name in dirs if not Path(base, name).is_symlink())
        for name in sorted(names):
            path = Path(base, name)
            rel = path.relative_to(root).as_posix().encode()
            digest.update(rel + b"\0")
            if path.is_symlink():
                comparable = False
                continue
            try:
                data = path.read_bytes()
            except OSError:
                comparable = False
                continue
            digest.update(b"file\0")
            digest.update(data)
            size += len(data)
            files += 1
    return digest.hexdigest(), size, files, comparable


class SharedNativeSkillConflict(managed_skills.NameConflict):
    """A native Skill row has a host config that cannot be safely changed."""

    reason_code = "native_skill_not_writable"

    def message(self, locale="zh"):
        paths = ", ".join(self.paths)
        return ("这些宿主配置不能安全改写，未做任何更改: %s" % paths if locale == "zh"
                else "These host configs cannot be safely changed; nothing was changed: %s" % paths)


class SharedNativeSkillControl:
    """One native Skill row over all its installed hosts, switched as a unit.

    The member controls come from the catalog scan that produced the row. They are only
    used for membership: `precheck` snapshots every member's config, and `write` calls
    every member's existing `Control.write`, which re-reads and CAS-checks its own file.
    A host changed after inventory is therefore applied, not skipped from stale facts.

    `by_name`: a project's switches in tools that do not have this Skill yet. Off is written
    there too, so the project stays off when the Skill reaches those tools later.
    `linking`: (switch, on) for the tools that will read the link Office places when turning this on.
    `withdraw`: takes back the links an older Office put in the project.
    """

    def __init__(self, name, members, by_name=(), withdraw=None, linking=()):
        self.name = name
        self.members = tuple(members)
        self.by_name = tuple(by_name)
        self.withdraw = withdraw
        self.linking = tuple(linking)
        self._controls = self._snapshot = self._target = None

    def current(self):
        return all(enabled is True for enabled, _control in self.members)

    def precheck(self, enabled):
        writable = lambda control, on: control.writable(on, native_resources._read(control.path))
        wanted = [(control, enabled) for _, control in self.members] + list(self.linking if enabled else ())
        writes = [(control, on) for control, on in wanted if control.off() is on]
        blocked = [str(control.path) for control, on in writes if not writable(control, on)]
        if blocked:
            raise SharedNativeSkillConflict(self.name, blocked)
        self._controls = writes + [(control, enabled) for control in self.by_name
                                   if control.off() is enabled and writable(control, enabled)]
        self._snapshot = native_resources.ConfigSnapshot(control.path for control, _ in self._controls)
        self._target = enabled

    def write(self, enabled):
        if self._snapshot is None or self._target != enabled:
            self.precheck(enabled)
        try:
            with self._snapshot.writing(self.name):
                for control, on in self._controls:
                    control.write(on)
            if self.withdraw and not enabled:
                self.withdraw()
        finally:
            self._controls = self._snapshot = self._target = None


class ResourceOperations:
    def _upgrade_mcp_pending(self, conn):
        """Recover disabled definitions whose older receipts overstated what was applied."""
        migration = "resource.mcp.pending-off.upgraded-v4"
        if conn.execute("SELECT 1 FROM meta WHERE k=?", (migration,)).fetchone():
            return
        disabled = [definition for definition in managed_mcp._load(self.home).values() if not definition["enabled"]]
        if disabled:
            protected = self._resource_config_roots()
            if protected is None:
                return  # Retry the same readback on startup once ownership can be checked.
            roots = {}
            for project, ref, root in self._resource_workspaces(conn):
                if root is not None and any(_inside(path, root) for path in protected):
                    continue
                roots[f"{project}/{ref}"] = root if _present(root) else None
            scanned = {}
            for definition in disabled:
                pending = {scope for scope, root in roots.items()
                           if root is None or managed_mcp.sync_pending(definition, root, scanned)}
                if managed_mcp.sync_pending(definition, None, scanned):
                    pending.add("global")
                _save_mcp_pending(conn, _MCP_PENDING_PREFIX + managed_mcp._shared_id(definition["name"]), pending)
        conn.execute("INSERT INTO meta(k,v) VALUES(?,'1')", (migration,))

    def _resource_workspaces(self, conn):
        """Read registered roots, including offline ones that still constrain ownership."""
        mapping = read_workspace_map(self.home, conn)
        test_root = Path(test).resolve() if (test := os.environ.get("OFFICE_TEST_ROOT")) else None
        for project_ref, ref in conn.execute(
                "SELECT project_ref,ref FROM project_refs WHERE kind='workspace' ORDER BY length(project_ref),project_ref,ref"):
            entry = mapping.get(ref)
            try:
                root = Path(entry).resolve() if isinstance(entry, str) and Path(entry).is_absolute() else None
            except (OSError, RuntimeError, ValueError):
                root = None  # Retain the scope so an unreadable path cannot be mistaken for a settled one.
            if root is not None and test_root is not None and not root.is_relative_to(test_root):
                root = None
            yield project_ref, ref, root

    def _global_mcp_workspaces(self, conn, actor):
        """The project folders to write, and a word on each that is not there: it waits until it is back."""
        blocked = self._resource_config_roots()
        if blocked is None:
            raise self.CoreError("conflict", "无法核实资源保护路径，未修改 MCP 配置",
                                 en="Resource protection paths could not be verified. MCP settings were not changed.",
                                 reason_code="resource_paths_unavailable")
        workspaces, warnings = [], {}
        for project, ref, root in self._resource_workspaces(conn):
            if _present(root):
                if root not in workspaces and not any(_inside(path, root) for path in blocked):
                    workspaces.append(root)
            else:
                warnings[f"{project}/{ref}"] = "missing: " + (
                    "找不到该项目文件夹，未写入。文件夹恢复后请再次点击；不再使用时可在项目详情中移除"
                    if self._locale_of(self._config(), actor) == "zh" else
                    "project folder not found, so nothing was written there. Click again once it is back, or remove it in the project details")
        return workspaces, warnings

    def _resource_config_roots(self):
        """Return the complete protection set, or None when project writes cannot be verified."""
        try:
            blocked = [native_resources.user_home(), Path(self.home)]
            configs = native_resources.home_configs()
            for config_root, _, skill_dirs in configs.values():
                blocked.extend([config_root, *skill_dirs])
            pi_root = configs["pi"][0]
            oc_root = configs["opencode"][0]
            for root, config in ((pi_root, pi_root / "settings.json"),
                                 (oc_root, oc_root / "opencode.json"), (oc_root, oc_root / "opencode.jsonc")):
                _, data = native_resources.read_document(config)
                if data is None:
                    return None
                blocked.extend(native_resources._configured_paths(data, root, strict=True))
            resolved = set()
            for path in blocked:
                try:
                    resolved.add(path.resolve(strict=True))
                except FileNotFoundError:
                    resolved.add(path.resolve())
            return resolved
        except (OSError, RuntimeError, ValueError):
            return None

    def _inventory_scope(self, conn, actor, project_ref, workspace_ref):
        operator = actor == self._request_user()
        if project_ref is None:
            if workspace_ref is not None or not self._runs_office(conn, actor):
                raise self.CoreError("forbidden", "全局资源需要老板或在任管理员权限",
                                     en="Global resources require the Office operator or an active administrator")
            return None, {}, None, True
        if not operator and not self._can_manage_project(conn, actor, project_ref):
            raise self.CoreError("forbidden", "只能管理自己的项目资源", en="Only manage resources for your own projects")
        folders = {ref: (root, writable) for _, ref, root, writable in self._project_folders(conn, project_ref)}
        if workspace_ref is not None and workspace_ref not in folders:
            raise self.CoreError("not_found", "这个项目没有该文件夹，或文件夹已不在", en="The project has no such folder, or the folder is gone")
        selected = workspace_ref or next(iter(folders), None)
        root, writable = folders.get(selected, (None, False))
        return root, {ref: folder for ref, (folder, _) in folders.items()}, selected, writable

    def _project_folders(self, conn, project_ref=None):
        """(project, name, folder, writable) for each folder of an active project that is there.

        Read-only when a change in it would reach further than the project and those under it: another project uses
        the folder, or it holds the tools' own global configuration. A sub-project that works in the folder of one above
        has nothing of its own to switch there, so the list of every project leaves it out.
        """
        blocked = self._resource_config_roots()
        known = [scope for scope in self._resource_workspaces(conn) if scope[2] is not None]
        # Archive hides the project scope but retains its workspace ownership.
        archived = {row[0].removeprefix(PROJECT_ARCHIVE_PREFIX) for row in conn.execute(
            "SELECT k FROM meta WHERE k GLOB ?", (PROJECT_ARCHIVE_PREFIX + "*",))}
        for project, ref, root in known:
            if project_ref not in (None, project) or project in archived or not root.is_dir():
                continue
            if project_ref is None and not {(above, root) for above in project_tree.above(conn, project)}.isdisjoint(
                    (other, folder) for other, _, folder in known):
                continue
            yield project, ref, root, blocked is not None and not (
                self._shared_folder(project, root, known, project_tree.under(conn, (project,))) or any(_inside(path, root) for path in blocked))

    @staticmethod
    def _shared_folder(project, root, known, besides=()):
        """Whether the folder of another project, apart from those `besides`, is this one, holds it or lies in it."""
        return any(other != project and other not in besides and (_inside(root, folder) or _inside(folder, root))
                   for other, _, folder in known if folder is not None)

    def _merge_managed_skill_group(self, name, measured, controls, natives, *, home, writable, installed):
        # Codex lists same-name copies twice unless they are one file, so link the copy it already has.
        codex = (native_resources.home_configs()["codex"][2][-1] / name).resolve()
        source = _skill_source(min(measured, key=lambda row: _skill_source(row).resolve() != codex))
        all_targets = managed_skills._targets()
        # If Office already manages links for this content, follow the
        # manifest-owned target rather than whichever duplicate sorted first.
        owned = managed_skills._owned_map(home).get(managed_skills.SCOPE, {}).get(name, {})
        for item in measured:
            candidate = _skill_source(item)
            if candidate is None:
                continue
            if any((Path(link) / name).is_symlink()
                   and (Path(link) / name).resolve() == candidate.resolve()
                   and str(Path(link) / name) in owned
                   for link, _ in all_targets if (Path(link) / name).exists()):
                source = candidate
                break
        # The selected original is the only source this plan may distribute.
        # Existing links are accepted only through the manifest's ownership
        # facts; a same-looking path never upgrades itself to "ours".
        states = managed_skills._link_states(source, name, all_targets, owned)
        safe_targets = []
        for directory, owners in all_targets:
            hosts = tuple(host for host in owners if installed.get(host))
            if _inside(source, directory):
                # The source already lives in this native root; linking it to
                # itself is neither an assignment nor a conflict.
                continue
            if hosts and states[directory] in ("absent", "ours"):
                safe_targets.append((directory, hosts))
        if not safe_targets:
            return None
        target_hosts = {host for _, owners in safe_targets for host in owners}
        hosts = [host for host in managed_skills.HOSTS if installed.get(host) and host in target_hosts]
        row, _ = managed_skills._row(source, name, safe_targets, states, hosts)
        # The visible identity is the logical content, not whichever host copy
        # happened to sort first; it must survive enable -> disable -> enable.
        row["id"] = hashlib.sha256(
            f"skill\0{name}\0{measured[0]['content_sha']}".encode()).hexdigest()
        row["group_id"] = row["id"]
        row["source_path"] = str((source / "SKILL.md").resolve())
        row["sources"] = sorted({str(_skill_source(item).resolve())
                                 for item in measured if _skill_source(item) is not None})
        row["versions"] = [{"id": row["id"], "content_sha": measured[0]["content_sha"],
                            "content_bytes": measured[0].get("content_bytes", 0),
                            "sources": row["sources"],
                            "source_workspace": measured[0].get("source_workspace")}]
        row["version_selection_required"] = False
        if all(item.get("source_workspace") for item in measured):
            row["source_workspace"] = measured[0]["source_workspace"]
        host_map = {host["host"]: {**host, "linked": host["enabled"]} for host in row["hosts"]}
        for old in measured:
            for host in old.get("hosts", ()):
                # A host that already reads its own copy is on, whether or not Office links one.
                shown = host_map.setdefault(host["host"], host)
                if shown["enabled"] is not True and host["enabled"] is not False:
                    shown.update(enabled=host["enabled"], source=host["source"])
                if host.get("reason"):
                    shown["reason"] = host["reason"]
        row["hosts"] = list(host_map.values())
        enabled, can_toggle = managed_skills._switch_state(
            safe_targets, states, available=True, conflict=False)
        row["managed_control"] = {"enabled": enabled,
                                  "can_toggle": bool(writable and can_toggle)}
        if row["managed_control"]["can_toggle"]:
            control = managed_skills.ManagedControl(
                home, name, source, safe_targets, cleanup_targets=all_targets,
                ignore_ids=[item["id"] for item in measured])
            copies = [native for item in measured if (native := natives.get(item["id"]))]
            if copies:  # 宿主自己的那几份跟着同一个开关走，关就是真关
                copies[0].members = sum((native.members for native in copies), ())
                control.natives = copies[:1]
            controls[(row["id"], "shared")] = (enabled, control)
        return row

    def _group_skill_rows(self, rows, controls, natives, *, home, writable, installed):
        """Deduplicate only comparable identical same-name Skills.

        Different or non-comparable content stays a separate version of one group;
        enabling a version replaces the one in use. The merged case is one managed
        source whose switch also covers the hosts' own copies.
        """
        started = time.monotonic()
        by_name = {}
        for row in rows:
            if row.get("kind") == "skill":
                by_name.setdefault(row.get("name"), []).append(row)
        scan = {"candidates": 0, "compared": 0, "bytes": 0, "elapsed_ms": 0, "groups": []}
        live = list(rows)
        for name, candidates in by_name.items():
            if not name or len(candidates) < 2:
                continue
            scan["candidates"] += len(candidates)
            measured = []
            seen_sources = set()
            for row in candidates:
                root = _skill_source(row)
                if root is None:
                    continue
                resolved = root.resolve()
                if resolved in seen_sources:
                    continue
                digest, size, files, comparable = _fingerprint(root)
                if not digest:
                    continue
                seen_sources.add(resolved)
                row["content_sha"] = digest
                row["content_bytes"] = size
                row["content_files"] = files
                row["content_comparable"] = comparable
                row["sources"] = [str(resolved)]
                scan["compared"] += 1
                scan["bytes"] += size
                measured.append(row)
            if len(measured) < 2:
                continue
            good = [row for row in measured if row.get("content_comparable")]
            identical = (len(good) == len(measured)
                         and len({row["content_sha"] for row in good}) == 1)
            scan["groups"].append({"name": name, "versions": len(measured),
                                   "identical": identical})
            merged = (self._merge_managed_skill_group(
                name, measured, controls, natives, home=home, writable=writable,
                installed=installed) if identical else None)
            if merged is not None:
                merged_sources = {_skill_source(row).resolve() for row in measured
                                  if _skill_source(row) is not None}
                for row in candidates:
                    source = _skill_source(row)
                    if row in live and source is not None and source.resolve() in merged_sources:
                        live.remove(row)
                        controls.pop((row["id"], "shared"), None)
                        for host in row["hosts"]:
                            controls.pop((row["id"], host["host"]), None)
                live.append(merged)
                continue
            # 内容相同又没在用的副本不算另一个版本；优先留在用的，其次邮局保管的。
            kept, spares = {}, []
            kept_root = managed_skills.versions_root(home)
            ids = {row["id"] for row in candidates}
            for row in sorted(measured, key=lambda row: (
                    _spare(row), not _inside(_skill_source(row), kept_root))):
                same = kept.setdefault(row["content_sha"] if row["content_comparable"] else row["id"], [])
                if same and _spare(row):
                    same[0]["sources"] += row["sources"]
                    spares.append(row)
                else:
                    same.append(row)
            measured = [row for rows in kept.values() for row in rows]
            in_use = [row for row in measured if "source_path" not in row]
            writers = [controls.get((row["id"], "shared"), (False, None))[1] for row in in_use]
            if len(in_use) > 1:
                # 宿主多按名字开关，一关就是全部同名：在用的几份合成一行、一个开关。
                first, *rest = in_use
                for row in rest:
                    seen = {host["host"] for host in first["hosts"]}
                    first["hosts"] += [host for host in row["hosts"] if host["host"] not in seen]
                    first["sources"] += row["sources"]
                    spares.append(row)
                    measured.remove(row)
                controls.pop((first["id"], "shared"), None)
                first["managed_control"] = {"enabled": all(row["managed_control"]["enabled"] for row in in_use),
                                            "can_toggle": all(writers)}
                if all(writers):
                    writers[0].members = sum((writer.members for writer in writers), ())
                    controls[first["id"], "shared"] = first["managed_control"]["enabled"], writers[0]
            for row in spares:
                live.remove(row)
                for host in ("shared", *native_resources.HOSTS):
                    controls.pop((row["id"], host), None)
            if len(measured) < 2:
                continue
            group_id = hashlib.sha256(("skill-group\0" + name).encode()).hexdigest()
            versions = [{"id": row["id"], "content_sha": row.get("content_sha"),
                         "content_bytes": row.get("content_bytes"), "sources": row.get("sources", []),
                         "source_workspace": row.get("source_workspace"),
                         "content_comparable": row.get("content_comparable", False)}
                        for row in measured]
            for row in measured:
                row["group_id"] = group_id
                row["versions"] = versions
                row["version_selection_required"] = True
                row["sources"] = sorted({source for item in versions for source in item["sources"]})
                _, writer = controls.get((row["id"], "shared"), (False, None))
                if isinstance(writer, managed_skills.ManagedControl) and not row.get("skill_source_unavailable"):
                    writer.versions, writer.conflicts, writer.ignore_ids = kept_root, (), ids
                    writer.natives = [native for native in writers if native]
                    row.pop("skill_conflict", None)
                    enabled = writer.current()
                    row["managed_control"] = {"enabled": enabled, "can_toggle": True}
                    controls[row["id"], "shared"] = enabled, writer
        scan["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return live, scan

    def _shared_native_control(self, row, controls, writable):
        """Give one native Skill identity a single switch over its installed hosts."""
        # DSH uses whatever is in its folders, with no switch of its own Office can rely on.
        # Managed links retain their own switch.
        hosts = [host for host in row["hosts"] if host["host"] != "dsh"]
        # A host whose setting cannot be written stays out; the others still switch together.
        members = {host["host"]: controls[(row["id"], host["host"])][1]
                   for host in hosts
                   if host.get("enabled") is not None and (row["id"], host["host"]) in controls}
        can_toggle = bool(writable and members)
        hosts = [host for host in hosts if host["host"] in members] or hosts
        enabled = all(host.get("enabled") is True for host in hosts)
        row["managed_control"] = {"enabled": enabled, "can_toggle": can_toggle}
        return SharedNativeSkillControl(row["name"], [(host["enabled"], members[host["host"]]) for host in hosts]
                                        ) if can_toggle else None

    def _project_skills(self, workspace, rows, facts, controls, installed, writable):
        """The global page as one project sees it, plus the Skills in the project's own folders.

        Global decides what there is; a project can only turn off what it is given. One row per
        name, because the tools a project can switch do it by name.
        """
        home, links = Path(self.home), managed_skills.project_links(self.home, workspace)
        named, seen = {}, {}
        for row in rows:
            named.setdefault(row["name"], []).append(row)
        for fact in facts:
            named.setdefault(fact["name"], [fact])
            for host in fact["hosts"]:
                seen.setdefault(fact["name"], {}).setdefault(host["host"], []).append((fact["id"], host))
        out, switches = [], {}
        for name, group in named.items():
            shown = _in_use(group)
            row = {key: shown[key] for key in ("id", "kind", "name", "source_path", "sources", "source_workspace")
                   if key in shown}
            copies, listed, members = seen.get(name, {}), {}, []
            stuck = {host["host"] for item in group for host in item["hosts"]
                     if item not in facts and host.get("reason") == "no_switch"}  # on even when global is off
            for host in [host for item in (shown, *group) for host in item["hosts"]] + [
                    host for entries in copies.values() for _, host in entries]:
                listed.setdefault(host["host"], host["source"])
            row["hosts"] = []
            for host in (host for host in managed_skills.HOSTS if host in listed):
                entries = [(entry, controls.get((ref, host))) for ref, entry in copies.get(host, ())]
                states = [entry["enabled"] for entry, _ in entries]
                enabled = True if True in states else None if None in states else False
                own = [found for _, found in entries if found]
                source = next((entry["source"] for entry, _ in entries if entry["enabled"] is enabled), listed[host])
                item = {"host": host, "enabled": enabled, "can_toggle": bool(own), "source": source}
                if own:
                    members += own
                    switches[row["id"], host] = enabled, SharedNativeSkillControl(name, own)
                elif writable and enabled is not None:
                    item["reason"] = ("global_off" if not enabled else "global_only"
                                      if host not in stuck and not _inside(source, workspace) else "no_switch")
                row["hosts"].append(item)
            row["managed_control"] = {"can_toggle": False, "enabled": any(
                host["enabled"] and host["host"] not in stuck for host in row["hosts"])}
            if members:
                families = {control.family for _, control in members}
                by_name = (native_resources.project_switches(workspace, name, installed).values()
                           if native_resources.NAME.fullmatch(name) else ())
                switch = SharedNativeSkillControl(
                    name, members, [control for control in by_name if control.family not in families],
                    partial(managed_skills.withdraw, home, workspace, name) if name in links else None)
                row["managed_control"] = {"enabled": switch.current(), "can_toggle": True}
                switches[row["id"], "shared"] = switch.current(), switch
            elif not row["managed_control"]["enabled"]:
                row["managed_control"]["blocked_by_global"] = True
            out.append(row)
        return out, switches

    def _resource_catalog(self, workspace, writable, *, discover_sources=False, scan_out=None, installed=None):
        home = Path(self.home)
        installed = installed or host_discovery.installed()
        read, paths = cache(native_resources._read), cache(native_resources._paths)
        rows, controls = self._global_skills(home, installed, writable and workspace is None, read, paths,
                                             discover_sources=discover_sources, scan_out=scan_out)
        if workspace is not None:
            facts, native, _ = native_resources.inventory_facts(workspace, writable, read, installed=installed, paths=paths)
            rows, controls = self._project_skills(Path(workspace), rows, facts, native, installed, writable)
        # The list of shared tools is Office's own file. It is managed tool by tool, not as one more Skill.
        listing = native_resources.skill_id((shared_tools.skill_folder(home) / "SKILL.md").resolve())
        rows, controls = [row for row in rows if row["id"] != listing], {key: value for key, value in controls.items() if key[0] != listing}
        mcp, mcp_controls = managed_mcp.inventory(home, workspace, writable, installed=installed)
        controls.update(mcp_controls)
        mcp.sort(key=lambda row: row["id"])
        return sorted(rows + mcp, key=lambda row: (row["kind"], row["name"].lower())), controls

    def _global_skills(self, home, installed, writable, read, paths, *, discover_sources, scan_out):
        rows, controls, facts = native_resources.inventory_facts(
            None, writable, read, installed=installed, paths=paths)
        seen = {}
        for row in rows:
            for host in row["hosts"]:
                seen.setdefault(row["name"], {}).setdefault(host["host"], {})[row["id"]] = (
                    host["enabled"], controls.get((row["id"], host["host"]), (None, None))[1])
        mapping = read_workspace_map(home)
        sources = (native_resources.workspace_skill_sources(mapping, installed, read, paths).items()
                   if discover_sources else ())
        # Source discovery stays independent of the manifest: a real workspace
        # original remains visible to its authorized manager. Only links whose
        # ownership is proven by the manifest are recovered as managed sources.
        office_links = managed_skills._owned_map(home).get(managed_skills.SCOPE, {})
        own = set(_only_copies(rows, installed, office_links))
        managed, skill_controls = managed_skills.inventory(
            home, writable, installed=installed, sources=sources, native_rows=rows, own=own)
        controls.update(skill_controls)
        for row in managed:
            # 链接状态（Office 管的开关）与宿主原生有效状态（宿主规则）分开呈现；
            # 单宿主有效状态来自同一轮扫描。
            per_host = facts.get(row["id"], {})
            for host in row["hosts"]:
                host["linked"] = host["enabled"]
                if row.get("skill_source_unavailable"):
                    host["enabled"] = False
                elif host["host"] in per_host:
                    host["enabled"] = per_host[host["host"]]
                else:
                    host["enabled"] = False if not host["linked"] else None
        # 只有规范身份相同才去重；同名不同原件保留原生行与控制。
        owned = {row["id"]: row for row in managed}
        links = {link for paths in office_links.values() for link in paths}
        merged, natives = [], {}
        for row in rows:
            # 邮局自己建的链接由链接开关管，宿主装的那份才有原生开关。
            row["hosts"] = [host for host in row["hosts"]
                            if row["id"] not in owned or str(Path(host["source"]).parent) not in links]
            natives[row["id"]] = native = self._shared_native_control(row, controls, writable)
            if row["id"] in owned:
                mine = row["hosts"] if own and _skill_source(owned[row["id"]]).resolve() in own else []
                if mine:  # 本来就看得到的工具照用自己的开关，其余的靠邮局的链接；总开关两样一起管
                    both = {host["host"]: host for host in (*owned[row["id"]]["hosts"], *mine)}
                    owned[row["id"]]["hosts"] = [both[host] for host in managed_skills.HOSTS if host in both]
                    _, control = controls.get((row["id"], "shared"), (False, None))
                    if native and isinstance(control, managed_skills.ManagedControl):
                        control.natives = [native]
                else:  # 链接管不到、自己看得到的工具照实列出
                    listed = {host["host"] for host in owned[row["id"]]["hosts"]}
                    owned[row["id"]]["hosts"] += [host for host in row["hosts"] if host["host"] not in listed]
            else:
                if native:
                    controls[row["id"], "shared"] = row["managed_control"]["enabled"], native
                merged.append(row)
        merged.extend(managed)
        merged, skill_scan = self._group_skill_rows(
            merged, controls, natives, home=home, writable=writable, installed=installed)
        if scan_out is not None:
            scan_out.update(skill_scan)
        # Of several versions with none in use, the first stands for the name: the tools' own, or else the one used last.
        merged.sort(key=lambda row: ("source_path" in row, -managed_skills.kept_at(home, row) if len(row.get("versions") or ()) > 1 else 0, row["id"]))
        self._tool_switches(merged, seen, controls, writable)
        return merged, controls

    @staticmethod
    def _tool_switches(rows, seen, controls, writable):
        """One switch per tool on the row that stands for a name.

        A tool that sees the Skill is switched in its own settings, every copy at once. One that
        does not gets Office's link, and the tools reading the same folder stay as they were.
        """
        named = {}
        for row in rows:
            named.setdefault(row["name"], []).append(row)
        for name, group in named.items():
            copies = seen.get(name, {})
            on = {tool for tool, found in copies.items() if any(enabled is not False for enabled, _ in found.values())}
            standing = [_in_use(group)] if copies else group
            for row in group:
                _, everyone = controls.get((row["id"], "shared"), (False, None))
                links = writable and isinstance(everyone, managed_skills.ManagedControl) and not everyone.conflicts
                # The folder fewer tools read comes first: DeepSeek Harness uses all it finds in the other.
                places = [(place, native_resources.link_switches(Path(place[0]) / name / "SKILL.md", place[1]))
                          for place in reversed(everyone.targets)] if links else []
                original = links and native_resources.skill_id(everyone.source / "SKILL.md")
                for host in row["hosts"] if any(row is one for one in standing) else ():
                    tool, switch = host["host"], None
                    if found := list(copies.get(tool, {}).values()):
                        if not row.get("skill_source_unavailable"):
                            states = [enabled for enabled, _ in found]
                            host["enabled"] = True if True in states else None if None in states else False
                        if all(control for _, control in found):
                            switch = found[0][1] if len(found) == 1 else SharedNativeSkillControl(name, found)
                    elif place := next((place for place in places if tool in place[1]), None):
                        switch = copy(everyone)
                        switch.targets = [place[0]]
                        # A tool that has this very file off is off for the link too; a second rule would outlive the first.
                        switch.natives = [SharedNativeSkillControl(name, (), linking=[
                            (control, other == tool) for other, control in place[1].items()
                            if other == tool or other not in on and original not in copies.get(other, ())])]
                    host["can_toggle"] = bool(switch)
                    controls.pop((row["id"], tool), None)
                    if switch:
                        controls[row["id"], tool] = host["enabled"], switch
                if links:
                    left = [host["host"] for host in row["hosts"] if host["can_toggle"] and host["enabled"]]
                    if len(left) == 1:      # The last tool to go takes Office's links with it, or DeepSeek Harness would keep them.
                        controls[row["id"], left[0]] = True, everyone
                    everyone.natives = [*everyone.natives, SharedNativeSkillControl(name, (), linking=[
                        (control, True) for _, rules in places for control in rules.values()])]

    def _by_project(self, rows, folders, installed):
        """Say on the global rows what each project does differently: where it is off, and what only one project has."""
        skills, servers = {}, [row for row in rows if row["kind"] == "mcp"]
        for row in rows:
            if row["kind"] == "skill":
                skills.setdefault(row["name"], []).append(row)
        for project, ref, root, writable in folders:
            place = {"project_ref": project, "workspace_ref": ref}
            off_servers, off_skills = managed_mcp.project_offs(self.home, root), native_resources.project_offs(root, installed)
            offs = [(row, [host["host"] for host in row["hosts"] if host["enabled"] and host["host"] not in _GLOBAL_MCP])
                    for row in servers if row["name"] in off_servers]
            there = None
            for name, group in skills.items():
                on = {host["host"] for row in group for host in row["hosts"] if host["enabled"]}
                own = [row for row in group if not any(host["enabled"] for host in row["hosts"]) and _from_folder(row, root)]
                if own:
                    if there is None:
                        there = native_resources.project_readers(root, installed)
                    on |= there.get(name, set())
                for row in own:
                    row.setdefault("only_in", []).append({**place, "hosts": sorted(there.get(name, ()))})
                # A project switches by name, through the row that stands for the name.
                offs.append((_in_use(group), [host for host in off_skills.get(name, ()) if host in on]))
            for row, off in offs:
                if off:
                    row.setdefault("off_in", []).append({**place, "hosts": off, "can_toggle": writable})
            rows += [{**row, "only_in": [place]} for row in managed_mcp.project_only(self.home, root, writable, installed=installed)]

    @staticmethod
    def _switchable(folders, hosts, installed):
        """By kind: each project folder, and the tools that can turn something off for it alone."""
        able = {"skill": lambda root: list(native_resources.project_switches(root, "", installed)),
                "mcp": lambda root: [host for host in hosts if host not in _GLOBAL_MCP]}
        return {kind: [{"project_ref": project, "workspace_ref": ref, "hosts": tools(root), "can_toggle": writable}
                       for project, ref, root, writable in folders] for kind, tools in able.items()}

    def resource_inventory(self, actor, *, project_ref=None, workspace_ref=None, describe=False):
        """`describe` adds what a person needs: what a Skill says it is for, when it was last opened, and
        which projects can be switched on their own."""
        skill_scan = {"candidates": 0, "compared": 0, "bytes": 0, "elapsed_ms": 0, "groups": []}
        with self._txn(read_only=True) as conn:
            workspace, refs, selected, writable = self._inventory_scope(conn, actor, project_ref, workspace_ref)
            discover = self._runs_office(conn, actor)
            pending = _mcp_pending(conn)
            present = {f"{project}/{ref}": root for project, ref, root in self._resource_workspaces(conn)
                       if pending and _present(root)}
            missing = self._missing_workspaces(conn, project_ref, refs)
            folders = () if project_ref else list(self._project_folders(conn))
            used = _skill_uses(conn) if describe else {}
        rows, controls, scanned, installed = [], {}, {}, host_discovery.installed()
        hosts = [host for host in managed_skills.HOSTS if installed.get(host)]
        if workspace is not None or project_ref is None:
            rows, controls = self._resource_catalog(workspace, writable, discover_sources=discover,
                                                    scan_out=skill_scan, installed=installed)
            self._by_project(rows, folders, installed)
        for row in rows if describe else ():
            if row["kind"] == "skill":
                source = _skill_source(row)
                row["description"] = source and native_resources.skill_header(source / "SKILL.md")[1]
                row["used"] = used.get(row["name"])
        for row in rows:
            if row["kind"] != "mcp" or row["id"] not in pending:
                continue
            scopes = pending[row["id"]]
            workspaces = scopes - {"global"}
            if project_ref is not None:
                workspaces &= {f"{project_ref}/{selected}"}
            _, control = controls.get((row["id"], "shared"), (None, managed_mcp._Control(self.home, None, row["name"])))
            # A folder or a tool that is back may already say what it should; a tool that is not installed does not count.
            workspaces = {scope for scope in workspaces if scope not in present or control.pending(present[scope], scanned, installed)}
            everywhere = "global" in scopes and control.pending(None, scanned, installed)
            if workspaces or (project_ref is None and everywhere):
                row["managed_control"]["pending_workspaces"] = sorted(workspaces)
            if workspaces & present.keys() or (project_ref is None and everywhere):  # Switching again would settle it.
                row["managed_control"]["needs_reconcile"] = True
            if everywhere:
                row["managed_control"]["pending_global"] = True
        return {"items": rows, "workspace_refs": list(refs), "workspace_paths": {ref: str(root) for ref, root in refs.items()},
                "workspace_ref": selected, "shared_workspace": bool(workspace and not writable),
                **({"missing_workspaces": missing} if missing else {}), "skill_scan": skill_scan,
                **({"used_since": min((use["first"] for use in used.values()), default=None),
                    "installed_hosts": hosts, "projects": self._switchable(folders, hosts, installed)} if describe else {})}

    def _missing_workspaces(self, conn, project_ref, present):
        """Registered folders that are no longer there: the App can only repoint or remove them."""
        if project_ref is None or conn.execute("SELECT 1 FROM meta WHERE k=?||?",
                                               (PROJECT_ARCHIVE_PREFIX, project_ref)).fetchone():
            return {}
        mapping = read_workspace_map(self.home, conn)
        return {ref: mapping.get(ref) or "" for (ref,) in conn.execute(
            "SELECT ref FROM project_refs WHERE project_ref=? AND kind='workspace' ORDER BY ref", (project_ref,))
            if ref not in present}

    def resource_mcp_scan(self, actor, *, project_ref=None, workspace_ref=None, act_key):
        """Explicit local MCP scan: read host files, register portable definitions."""
        if not isinstance(act_key, str) or not act_key:
            raise self.CoreError("invalid_request", "扫描需要 act_key", en="A scan requires an act_key")
        with self._authority_lock():
            cache = {}
            with self._txn(read_only=True) as conn:
                workspace, _, selected, writable = self._inventory_scope(
                    conn, actor, project_ref, workspace_ref)
                roots = {f"{project}/{ref}": str(root) for project, ref, root in self._resource_workspaces(conn)
                         if root is not None}
                pending = {rid: {None if scope == "global" else roots[scope] for scope in scopes
                                 if scope == "global" or scope in roots} for rid, scopes in _mcp_pending(conn).items()}
                if project_ref is not None:
                    if workspace is None:
                        raise self.CoreError("conflict", "项目还没有可用的文件夹",
                                             en="The project has no folder that can be used")
                    if not writable:
                        raise self._shared_workspace(conn, project_ref, workspace)
                    workspaces = []
                else:
                    blocked = self._resource_config_roots()
                    known = [scope for scope in self._resource_workspaces(conn) if scope[2] is not None]
                    workspaces = [
                        root for project, _, root in known
                        if blocked is not None and root.is_dir() and not any(_inside(path, root) for path in blocked)
                        and not self._shared_folder(project, root, known, project_tree.under(conn, (project,)))
                    ]
                if workspace is not None and managed_mcp._project_targets_global(workspace, cache):
                    raise self._shared_workspace(conn, project_ref, workspace)
            if project_ref is None:
                workspaces = [root for root in workspaces
                              if not managed_mcp._project_targets_global(root, cache)]
            result = local_mcp.scan(self.home, workspace=workspace, workspaces=workspaces, cache=cache, pending=pending)
        return {"ok": True, **result, "project_ref": project_ref,
                "workspace_ref": selected}

    def _shared_workspace(self, conn, project_ref, root):
        above = next((level for level in project_tree.above(conn, project_ref)
                      for _, _, folder, writable in self._project_folders(conn, level) if folder == root and writable), None)
        if above:
            return self.CoreError("conflict", f"这个文件夹是上级项目 {above} 的，在它那里改，下面的项目一起生效", project_ref=above,
                                  en=f"This folder is that of {above}, the project this one is under. Change it there and it holds in every project under it")
        return self.CoreError("conflict", "几个项目共用这个文件夹，或里面有工具的全局配置，不能只为一个项目修改",
                              en="Several projects share this folder, or it holds a tool's global configuration, so it cannot be changed for one project")

    def resource_visibility(self, actor, *, resource_id, host, enabled, expected_enabled, act_key,
                            project_ref=None, workspace_ref=None):
        if (type(enabled) is not bool or type(expected_enabled) is not bool or not isinstance(resource_id, str)
                or host not in (*native_resources.HOSTS, "shared") or not act_key):
            raise self.CoreError("invalid_request", "资源开关参数无效", en="Invalid resource control")
        op = "resource.visibility"
        params = {"resource_id": resource_id, "host": host, "enabled": enabled, "expected_enabled": expected_enabled,
                  "project_ref": project_ref, "workspace_ref": workspace_ref}
        result = {"ok": True, "resource_id": resource_id, "host": host, "enabled": enabled}

        def unknown():
            return self.CoreError("outcome_unknown", "原生配置上次写入的结果未确认，请刷新后重新确认",
                                  en="The previous native settings change is unconfirmed. Refresh before making a new change.")

        def write_receipt(conn, data):
            conn.execute("UPDATE actions SET result_json=? WHERE actor=? AND op=? AND act_key=?",
                         (json.dumps(data), actor, op, act_key))

        # Scan without either the authority lock or a database write lock.
        with self._txn(read_only=True) as conn:
            workspace, _, _, writable = self._inventory_scope(conn, actor, project_ref, workspace_ref)
            if not writable:
                raise self._shared_workspace(conn, project_ref, workspace)
            discover = self._runs_office(conn, actor)
        rows, controls = self._resource_catalog(workspace, writable, discover_sources=discover)
        target = next((row for row in rows if row["id"] == resource_id), None)
        is_mcp = bool(target and target["kind"] == "mcp")
        found = controls.get((resource_id, host))
        recoverable_skill = found and isinstance(found[1], managed_skills.ManagedControl)

        with self._authority_lock():
            with self._txn(read_only=True) as conn:
                checked, _, _, still_writable = self._inventory_scope(conn, actor, project_ref, workspace_ref)
                if checked != workspace or not still_writable:
                    raise unknown()
                if discover and not self._runs_office(conn, actor):
                    raise self.CoreError("stale", "资源来源权限已变化，请刷新",
                                         en="Resource source access changed; refresh")
                replay, _ = self.storage.action_replay(conn, actor, op, act_key, params)
                if replay is not None and not replay.get("rolled_back"):
                    if not replay.get("outcome_unknown"):
                        return replay
                    if not recoverable_skill:
                        raise unknown()
            # A non-shared native control has no lightweight current reader.
            # Re-discover it under the lock until its native CAS is available.
            if found and host != "shared" and not is_mcp:
                _, controls = self._resource_catalog(workspace, writable, discover_sources=discover)
                found = controls.get((resource_id, host))
            if not found:
                if enabled and target and target["managed_control"].get("blocked_by_global"):
                    raise self.CoreError("conflict", "全局没有启用，项目里不能打开；请先在全局启用",
                                         en="It is off globally, so a project cannot turn it on. Turn it on globally first")
                if is_mcp and (resource_id, "shared") in controls:
                    raise self.CoreError("capability_missing", "MCP 只能全部宿主一起开关，请用 host=shared",
                                         en="An MCP server is switched for all hosts at once; use host=shared")
                raise self.CoreError("capability_missing", "当前范围没有可写的原生开关",
                                     en="No supported native control in this scope")
            current, control = found
            if host == "shared" and hasattr(control, "current"):
                try:
                    current = control.current()
                except (managed_mcp.ConflictError, managed_mcp.DefinitionError, managed_skills.NameConflict) as exc:
                    raise self.CoreError("conflict", "托管资源已变化，请刷新", en="Managed resource changed; refresh") from exc
            if current != enabled and current != expected_enabled:
                raise self.CoreError("stale", "原生配置已变化，请刷新", en="Native settings changed; refresh")
            precheck = getattr(control, "precheck", None)
            try:
                if precheck is not None:
                    precheck(enabled)
                if (enabled and project_ref is None
                        and isinstance(control, managed_skills.ManagedControl)):
                    with self._txn(read_only=True) as conn:
                        roots = {root for _, _, root in self._resource_workspaces(conn) if root is not None and root.is_dir()}
                    control.check_workspaces(sorted(roots), resource_id)
            except managed_skills.NameConflict as exc:
                raise self.CoreError("conflict", exc.message("zh"), en=exc.message("en"),
                                     reason_code=exc.reason_code, paths=exc.paths) from exc
            must_apply = current != enabled or host == "shared"
            receipt = {"outcome_unknown": True} if must_apply else result
            workspaces = None
            workspace_warnings = {}
            pending_key = _MCP_PENDING_PREFIX + resource_id
            prior_pending, carried_pending = set(), set()
            verify_roots = {}
            managed = isinstance(control, managed_mcp._Control)
            with self._txn() as conn:
                checked, _, selected, still_writable = self._inventory_scope(conn, actor, project_ref, workspace_ref)
                if checked != workspace or not still_writable:
                    raise unknown()
                replay, digest = self.storage.action_replay(conn, actor, op, act_key, params)
                retry = replay and (replay.get("rolled_back") or
                                    recoverable_skill and replay.get("outcome_unknown"))
                if replay is not None and not retry:
                    if replay.get("outcome_unknown"):
                        raise unknown()
                    return replay
                if managed:
                    prior = conn.execute("SELECT v FROM meta WHERE k=?", (pending_key,)).fetchone()
                    prior_pending = set(json.loads(prior["v"])) if prior else set()
                    if project_ref is None:
                        workspaces, workspace_warnings = self._global_mcp_workspaces(conn, actor)
                        verify_roots = {"global": None, **{
                            f"{project}/{ref}": root for project, ref, root in self._resource_workspaces(conn)
                            if root in workspaces or f"{project}/{ref}" in prior_pending}}
                    else:
                        verify_roots = {f"{project_ref}/{selected}": workspace}
                        carried_pending = prior_pending - verify_roots.keys()
                    # Persist the verification scope in the same transaction as the uncertain action.
                    _save_mcp_pending(conn, pending_key, carried_pending | verify_roots.keys() | workspace_warnings.keys())
                if retry:
                    write_receipt(conn, receipt)
                else:
                    self.storage.record_action(conn, actor, op, act_key, digest, receipt, None)
            if not must_apply:
                return result
            try:
                with self._txn(read_only=True) as conn:
                    checked, _, _, still_writable = self._inventory_scope(conn, actor, project_ref, workspace_ref)
                    if checked != workspace or not still_writable:
                        raise unknown()
                # The authority lock serializes managed authority changes. Native
                # writes and subprocesses do not hold SQLite's write transaction.
                if workspaces is not None:
                    control.write(enabled, workspaces=workspaces)
                else:
                    control.write(enabled)
                if managed:
                    scanned, installed = {}, host_discovery.installed()
                    zh = self._locale_of(self._config(), actor) == "zh"
                    for scope, root in verify_roots.items():
                        if scope in workspace_warnings:
                            continue
                        if ((scope != "global" and workspaces is not None and root not in workspaces)
                                or control.pending(root, scanned, installed)):
                            workspace_warnings[scope] = ("尚未核实 MCP 同步结果。" if zh
                                                         else "MCP synchronization has not been verified.")
                        elif control.pending(root, scanned):    # A removed tool still has it the other way: look again once it is back.
                            carried_pending.add(scope)
                host_results = getattr(control, "results", None)
                if host_results:
                    result["hosts"] = host_results
                    result["partial"] = any(str(value).startswith(("conflict:", "error:", "unsupported:"))
                                            for value in host_results.values())
                targets = getattr(control, "targets", None)
                if targets:
                    result["targets"] = [str(directory) for directory, _ in targets]
                left_on = {tool["host"]: _LEFT_ON[tool["reason"]] for tool in target["hosts"]
                           if tool.get("enabled") and tool.get("reason") in _LEFT_ON
                           } if host == "shared" and not enabled and not is_mcp else {}
                if not enabled and not is_mcp and host in ("shared", "claude") and any(
                        tool["host"] == "claude" and _from_claude_account(tool["source"]) for tool in target["hosts"]):
                    left_on["claude"] = _CLAUDE_ACCOUNT
                warnings = {**left_on, **(getattr(control, "warnings", None) or {}), **workspace_warnings}
                if warnings:
                    result["warnings"] = warnings
                    result["partial"] = True
                with self._txn() as conn:
                    checked, _, _, still_writable = self._inventory_scope(conn, actor, project_ref, workspace_ref)
                    if checked != workspace or not still_writable:
                        raise unknown()
                    if managed:
                        _save_mcp_pending(conn, pending_key, carried_pending | workspace_warnings.keys())
                    write_receipt(conn, result)
            except (native_resources.ConfigConflict, managed_mcp.DefinitionError) as exc:
                if isinstance(exc, native_resources.ConfigWriteError) and not exc.rollback_verified:
                    raise unknown() from exc
                try:
                    with self._txn() as conn:
                        if managed:
                            _save_mcp_pending(conn, pending_key, prior_pending)
                        write_receipt(conn, {"rolled_back": True})
                except sqlite3.Error:
                    raise unknown() from exc
                failed = {host: str(value).partition(": ")[2] or str(value)
                          for host, value in (getattr(control, "warnings", None) or {"": exc}).items()}
                detail = "; ".join(f"{host}: {text}" if host else text for host, text in failed.items())
                raise self.CoreError("conflict", f"未作任何更改，原设置保持不变。原因：{detail}",
                                     en=f"No changes were made; the previous settings are unchanged. Reason: {detail}") from exc
            except (self.CoreError, sqlite3.Error, OSError, TypeError, AttributeError, ValueError,
                    managed_skills.NameConflict) as exc:
                raise unknown() from exc

        return result
