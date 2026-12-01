"""Resources 只有一条真实能力路径：读本机 Skills/MCP 清单、显式扫描登记 MCP、按全局或项目工作区切换宿主配置。

  · 清单：`resource.inventory` 把原生发现与托管条目合成一行一项，开关写回真实宿主配置；
  · 扫描：`resource.mcp_scan` 由 App 顶栏 Refresh 显式触发，只登记可移植的 stdio 定义；
  · 开关：`resource.visibility` 复用原生 CAS/回执，全局或项目工作区各写各的作用域。

历史 `resources` / `resource_links` 表不再提供登记、分配或状态入口；旧记录原样保留，不做迁移或兼容层。
权限一律复用：全局 = operator 或在任管理员；项目 = 本项目 `project.manage`。本类只依赖 Core 的显式契约（同 position.py）。
"""
import json
import os
import sqlite3
from functools import cache
from pathlib import Path

from lib import host_discovery, local_mcp, managed_mcp, managed_skills, mcp_native, native_resources
from storage import read_workspace_map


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
    """

    def __init__(self, name, hosts, members):
        self.name = name
        self._hosts = tuple((host["enabled"], members[host["host"]])
                            for host in hosts)
        self._snapshot = None
        self._target = None

    def current(self):
        return all(enabled is True for enabled, _control in self._hosts)

    def precheck(self, enabled):
        snapshot = native_resources.ConfigSnapshot(control.path for _, control in self._hosts)
        blocked = [str(control.path) for _enabled, control in self._hosts
                   if not control.writable(enabled, native_resources._read(control.path))]
        if blocked:
            raise SharedNativeSkillConflict(self.name, blocked)
        self._snapshot, self._target = snapshot, enabled

    def write(self, enabled):
        if self._snapshot is None or self._target != enabled:
            self.precheck(enabled)
        try:
            with self._snapshot.writing(self.name):
                for _, control in self._hosts:
                    control.write(enabled)
        finally:
            self._snapshot = self._target = None


class ResourceOperations:
    def _resource_workspaces(self, conn, *, require_complete=False):
        mapping = read_workspace_map(self.home)
        test_root = os.environ.get("OFFICE_TEST_ROOT")
        for project_ref, ref in conn.execute("SELECT project_ref,ref FROM project_refs WHERE kind='workspace' ORDER BY ref"):
            entry = mapping.get(ref)
            root = Path(entry).resolve() if isinstance(entry, str) and Path(entry).is_absolute() else None
            if root is None or not root.is_dir() or test_root and not root.is_relative_to(Path(test_root).resolve()):
                if require_complete:
                    raise self.CoreError("conflict", "项目工作区映射不完整，无法修改全局 MCP",
                                         en="Global MCP changes require a complete project workspace map",
                                         reason_code="workspace_map_unavailable", workspace_ref=ref)
                continue
            yield project_ref, ref, root

    def _resource_config_roots(self):
        blocked = [native_resources.user_home(), Path(self.home)]
        configs = native_resources.home_configs()
        for config_root, _, skill_dirs in configs.values():
            blocked.extend([config_root, *skill_dirs])
        pi_root = configs["pi"][0]
        oc_root, oc_config, _ = configs["opencode"]
        for root, config in ((pi_root, pi_root / "settings.json"), (oc_root, oc_config)):
            blocked.extend(native_resources._configured_paths(native_resources._read(config)[1], root))
        return {path.resolve() for path in blocked}

    def _inventory_scope(self, conn, actor, project_ref, workspace_ref):
        operator = actor == self._request_user()
        if project_ref is None:
            if workspace_ref is not None or (not operator and not self._is_governance(conn, actor)):
                raise self.CoreError("forbidden", "全局资源需要老板或在任管理员权限",
                                     en="Global resources require the Office operator or an active administrator")
            return None, [], None, True, not operator
        if not operator and not self._can_manage_project(conn, actor, project_ref):
            raise self.CoreError("forbidden", "只能管理自己的项目资源", en="Only manage resources for your own projects")
        refs, others = {}, []
        for other, ref, root in self._resource_workspaces(conn):
            if other == project_ref:
                refs[ref] = root
            else:
                others.append(root)
        if workspace_ref is not None and workspace_ref not in refs:
            raise self.CoreError("not_found", "找不到该项目工作区", en="Project workspace not found")
        selected = workspace_ref or next(iter(refs), None)
        root = refs.get(selected)
        blocked = self._resource_config_roots()
        # 当工作区本身是全局目录，或包含全局配置或 Skill 根时，只读。
        writable = (root is not None
                    and not any(_inside(root, other) or _inside(other, root) for other in others)
                    and not any(_inside(path, root) for path in blocked))
        return root, list(refs), selected, writable, False

    def _attach_shared_native_control(self, row, controls, writable):
        """Give one native Skill identity a single switch over its installed hosts."""
        # DSH publishes discovery facts only. The native switch still controls the hosts
        # whose settings Office knows how to write. Managed links retain their own switch.
        hosts = [host for host in row["hosts"] if host["host"] != "dsh"]
        members = {host["host"]: controls[(row["id"], host["host"])][1]
                   for host in hosts
                   if host.get("enabled") is not None and (row["id"], host["host"]) in controls}
        enabled = all(host.get("enabled") is True for host in hosts)
        can_toggle = bool(writable and hosts and not row.get("skill_conflict") and len(members) == len(hosts))
        row["managed_control"] = {"enabled": enabled, "can_toggle": can_toggle}
        if can_toggle:
            controls[(row["id"], "shared")] = (
                enabled, SharedNativeSkillControl(row["name"], hosts, members))

    def _resource_catalog(self, workspace, writable, *, mcp_only=False, discover_sources=False):
        home = Path(self.home)
        installed = host_discovery.installed()
        mcp, mcp_controls = managed_mcp.inventory(home, workspace, writable, installed=installed)
        if mcp_only:
            return mcp, mcp_controls
        read, paths = cache(native_resources._read), cache(native_resources._paths)
        rows, controls, facts = native_resources.inventory_facts(
            workspace, writable, read, installed=installed, paths=paths)
        sources = (native_resources.workspace_skill_sources(read_workspace_map(home), installed, read, paths).items()
                   if discover_sources else ())
        managed, skill_controls = managed_skills.inventory(
            home, workspace, writable, installed=installed, sources=sources, native_rows=rows)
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
        owned = {row["id"] for row in managed}
        merged = []
        for row in rows:
            if row["id"] in owned:
                for host in native_resources.HOSTS:
                    controls.pop((row["id"], host), None)
            else:
                self._attach_shared_native_control(row, controls, writable)
                merged.append(row)
        merged.extend(managed)
        merged.extend(mcp)
        controls.update(mcp_controls)
        return sorted(merged, key=lambda row: (row["kind"], row["name"].lower(), row["id"])), controls

    def resource_inventory(self, actor, *, project_ref=None, workspace_ref=None):
        with self._txn(read_only=True) as conn:
            workspace, refs, selected, writable, mcp_only = self._inventory_scope(conn, actor, project_ref, workspace_ref)
        rows = []
        if workspace is not None or project_ref is None:
            rows, _ = self._resource_catalog(workspace, writable, mcp_only=mcp_only,
                                             discover_sources=actor == self._request_user())
        return {"items": rows, "workspace_refs": refs, "workspace_ref": selected, "shared_workspace": bool(workspace and not writable)}

    def resource_mcp_scan(self, actor, *, project_ref=None, workspace_ref=None, act_key):
        """Explicit local MCP scan: read host files, register portable definitions."""
        if not isinstance(act_key, str) or not act_key:
            raise self.CoreError("invalid_request", "扫描需要 act_key", en="A scan requires an act_key")
        with self._authority_lock():
            cache = {}
            with self._txn(read_only=True) as conn:
                workspace, refs, selected, writable, mcp_only = self._inventory_scope(
                    conn, actor, project_ref, workspace_ref)
                if project_ref is not None:
                    if workspace is None:
                        raise self.CoreError("conflict", "项目没有已映射的本机工作区",
                                             en="The project has no mapped local workspace")
                    if not writable:
                        raise self.CoreError("conflict", "需要该项目独有的工作区",
                                             en="This change requires a workspace exclusive to the project")
                    workspaces = []
                else:
                    blocked = self._resource_config_roots()
                    mapped = list(self._resource_workspaces(conn))
                    workspaces = [
                        root for project, _, root in mapped
                        if not any(_inside(path, root) for path in blocked)
                        and not any(_inside(root, other_root) or _inside(other_root, root)
                                    for other_project, _, other_root in mapped if other_project != project)
                    ]
            if workspace is not None and managed_mcp._project_targets_global(workspace, cache):
                raise self.CoreError("conflict", "需要该项目独有的工作区",
                                     en="This change requires a workspace exclusive to the project")
            if project_ref is None:
                workspaces = [root for root in workspaces
                              if not managed_mcp._project_targets_global(root, cache)]
            result = local_mcp.scan(self.home, workspace=workspace, workspaces=workspaces, cache=cache)
        return {"ok": True, **result, "project_ref": project_ref,
                "workspace_ref": selected}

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
            workspace, _, _, writable, mcp_only = self._inventory_scope(conn, actor, project_ref, workspace_ref)
            if not writable:
                raise self.CoreError("conflict", "需要该项目独有的工作区", en="This change requires a workspace exclusive to the project")
        rows, controls = self._resource_catalog(workspace, writable, mcp_only=mcp_only,
                                               discover_sources=actor == self._request_user())
        is_mcp = any(row["id"] == resource_id and row["kind"] == "mcp" for row in rows)
        if mcp_only and not is_mcp:
            raise self.CoreError("forbidden", "管理员可管理全局 MCP", en="Administrators can manage global MCP")
        found = controls.get((resource_id, host))
        recoverable_skill = found and isinstance(found[1], managed_skills.ManagedControl)

        with self._authority_lock():
            with self._txn(read_only=True) as conn:
                checked, _, _, still_writable, checked_mcp_only = self._inventory_scope(conn, actor, project_ref, workspace_ref)
                if checked != workspace or not still_writable or (checked_mcp_only and not is_mcp):
                    raise unknown()
                replay, _ = self.storage.action_replay(conn, actor, op, act_key, params)
                if replay is not None and not replay.get("rolled_back"):
                    if not replay.get("outcome_unknown"):
                        return replay
                    if not recoverable_skill:
                        raise unknown()
            # A non-shared native control has no lightweight current reader.
            # Re-discover it under the lock until its native CAS is available.
            if host != "shared" and not is_mcp:
                _, controls = self._resource_catalog(workspace, writable)
                found = controls.get((resource_id, host))
            if not found:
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
                if enabled and project_ref is None and isinstance(control, managed_skills.ManagedControl):
                    with self._txn(read_only=True) as conn:
                        roots = {root for _, _, root in self._resource_workspaces(conn)}
                    control.check_workspaces(sorted(roots), resource_id)
            except managed_skills.NameConflict as exc:
                raise self.CoreError("conflict", exc.message("zh"), en=exc.message("en"),
                                     reason_code=exc.reason_code, paths=exc.paths) from exc
            must_apply = current != enabled or host == "shared"
            receipt = {"outcome_unknown": True} if must_apply else result
            workspaces = None
            with self._txn() as conn:
                checked, _, _, still_writable, checked_mcp_only = self._inventory_scope(conn, actor, project_ref, workspace_ref)
                if checked != workspace or not still_writable or (checked_mcp_only and not is_mcp):
                    raise unknown()
                replay, digest = self.storage.action_replay(conn, actor, op, act_key, params)
                retry = replay and (replay.get("rolled_back") or
                                    recoverable_skill and replay.get("outcome_unknown"))
                if replay is not None and not retry:
                    if replay.get("outcome_unknown"):
                        raise unknown()
                    return replay
                if isinstance(control, managed_mcp._Control) and project_ref is None:
                    blocked = self._resource_config_roots()
                    workspaces = [root for _, _, root in self._resource_workspaces(conn, require_complete=True)
                                  if not any(_inside(path, root) for path in blocked)]
                if retry:
                    write_receipt(conn, receipt)
                else:
                    self.storage.record_action(conn, actor, op, act_key, digest, receipt, None)
            if not must_apply:
                return result
            try:
                with self._txn(read_only=True) as conn:
                    checked, _, _, still_writable, checked_mcp_only = self._inventory_scope(conn, actor, project_ref, workspace_ref)
                    if checked != workspace or not still_writable or (checked_mcp_only and not is_mcp):
                        raise unknown()
                # The authority lock serializes managed authority changes. Native
                # writes and subprocesses do not hold SQLite's write transaction.
                if workspaces is not None:
                    control.write(enabled, workspaces=workspaces)
                else:
                    control.write(enabled)
                with self._txn() as conn:
                    checked, _, _, still_writable, checked_mcp_only = self._inventory_scope(conn, actor, project_ref, workspace_ref)
                    if checked != workspace or not still_writable or (checked_mcp_only and not is_mcp):
                        raise unknown()
                    write_receipt(conn, result)
            except (native_resources.ConfigConflict, managed_mcp.DefinitionError) as exc:
                if isinstance(exc, native_resources.ConfigWriteError) and not exc.rollback_verified:
                    raise unknown() from exc
                try:
                    with self._txn() as conn:
                        write_receipt(conn, {"rolled_back": True})
                except sqlite3.Error:
                    raise unknown() from exc
                raise self.CoreError("conflict", "托管资源未更改，原配置已保留",
                                     en="Managed resource was not changed. Previous settings are intact.") from exc
            except (self.CoreError, sqlite3.Error, OSError, TypeError, AttributeError, ValueError,
                    managed_skills.NameConflict) as exc:
                raise unknown() from exc

        return result
