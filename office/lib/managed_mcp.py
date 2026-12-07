"""Office shared MCP definitions, global master switches and project exceptions.

One JSON file under ``<Office home>/shared-resources/mcp/`` is one registered
resource.  The definition's ``enabled`` is the global master switch; a project
sidecar may only deny it.  Effective enablement is therefore global AND not
project-denied.  Native projections live in :mod:`lib.mcp_native`.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import nullcontext
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from lib import host_discovery, mcp_native, native_resources
from lib.native_resources import ConfigConflict as ConflictError, ConfigWriteError as ControlError


HOSTS = mcp_native.HOSTS
NAME = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
ROOT = Path("shared-resources") / "mcp"
DSH_MARKER = mcp_native.DSH_MARKER


class DefinitionError(ValueError):
    """The shared definition itself is invalid."""


def _host_relative_launch(definition):
    if definition["transport"] != "stdio":
        return False
    command, cwd = definition["command"], definition.get("cwd")
    if "/" in command and not Path(command).is_absolute() or cwd and not Path(cwd).is_absolute():
        return True
    args = definition.get("args", ())
    if cwd or not args or args[0].startswith("-"):
        return False
    script = Path(args[0])
    return (not script.is_absolute()
            and re.fullmatch(r"node(?:js)?|python[\d.]*|bun|bash|sh|zsh", Path(command).name) is not None
            and (args[0].startswith(("./", "../")) or script.suffix in (".js", ".cjs", ".mjs", ".ts", ".py", ".sh")))


def _string_map(raw, name, field):
    value = raw.get(field, {})
    if not isinstance(value, dict):
        raise DefinitionError(f"{name}: {field} 必须是字符串映射")
    mapped = {key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, str)}
    if set(mapped) != set(value):
        raise DefinitionError(f"{name}: {field} 必须映射到字符串")
    return mapped


# Automatic sharing accepts launch metadata with a known shape, never arbitrary payloads.
LAUNCH_WORDS = frozenset({
    "mcp", "stdio", "serena", "start-mcp-server", "-y", "--yes", "--project-from-cwd",
    "--context", "ide", "codex", "claude-code", "--open-web-dashboard", "true", "false",
    "--transport", "--from", "git+https://github.com/oraios/serena",
})
SCRIPT_ARG = re.compile(r"(?:/|\.{1,2}/)?(?:[\w.-]+/)*[\w.-]+\.(?:[cm]?js|ts|py|sh)\Z")
MCP_PACKAGE = re.compile(r"(?:@[a-z0-9_.-]+/)?(?:mcp[-._][a-z0-9_.-]+|[a-z0-9_.-]+[-._]mcp)(?:@[\d.]+)?\Z")
LOG_LEVELS = {"trace", "debug", "info", "warn", "warning", "error", "critical", "fatal"}
# Interpreters/package launchers need a script/package argument; a bare one would open an
# interactive REPL and never speak MCP.
BARE_LAUNCHER = re.compile(r"node(?:js)?|python[\d.]*|bun|bash|sh|zsh|uvx|npx|bunx\Z")


def bare_launcher(command, args):
    return not args and BARE_LAUNCHER.fullmatch(Path(str(command or "")).name) is not None


def scan_is_portable(*, command="", args=(), env=None, headers=(), url=""):
    if headers or (env and (not isinstance(env, dict) or any(
            key != "LOG_LEVEL" or not isinstance(value, str) or value.lower() not in LOG_LEVELS
            for key, value in env.items()))):
        return False
    if url:
        try:
            addr = urlsplit(url)
            return (addr.scheme in ("http", "https") and addr.hostname is not None
                    and addr.username is None and not addr.query and not addr.fragment
                    and addr.path.rstrip("/") in ("", "/mcp", "/sse"))
        except ValueError:
            return False
    if bare_launcher(command, args):
        return False
    runner = Path(command).name
    return all(arg in LAUNCH_WORDS or SCRIPT_ARG.fullmatch(arg)
               or (runner in ("uvx", "npx", "bunx") and MCP_PACKAGE.fullmatch(arg))
               for arg in args)


def _normalize(raw, name):
    if not NAME.fullmatch(name):
        raise DefinitionError(f"非法 MCP 名称：{name!r}")
    if not isinstance(raw, dict):
        raise DefinitionError(f"{name}: 定义必须是 JSON 对象")
    unknown = set(raw) - {"name", "description", "transport", "command", "args", "cwd",
                          "env", "url", "headers", "enabled", "discovered"}
    if unknown:
        raise DefinitionError(f"{name}: 不认识的字段 {sorted(unknown)}")
    if raw.get("name") not in (None, name):
        raise DefinitionError(f"{name}: name 必须与文件名一致")
    transport = raw.get("transport")
    if transport not in ("stdio", "streamable-http"):
        raise DefinitionError(f"{name}: transport 必须是 stdio 或 streamable-http")
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        raise DefinitionError(f"{name}: enabled 必须是布尔值")
    description = raw.get("description")
    if description is not None and not isinstance(description, str):
        raise DefinitionError(f"{name}: description 必须是字符串")
    definition = {"name": name, "transport": transport, "enabled": enabled}
    if raw.get("discovered") is True:
        definition["discovered"] = True
    if description is not None:
        definition["description"] = description
    if transport == "stdio":
        if set(raw) & {"url", "headers"}:
            raise DefinitionError(f"{name}: stdio 定义不能带 url/headers")
        command = raw.get("command")
        if not isinstance(command, str) or not command.strip():
            raise DefinitionError(f"{name}: stdio 需要非空 command")
        args = raw.get("args", [])
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise DefinitionError(f"{name}: args 必须是字符串数组")
        env = _string_map(raw, name, "env")
        cwd = raw.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            raise DefinitionError(f"{name}: cwd 必须是字符串")
        definition.update(command=command, args=list(args), env=env)
        if cwd:
            definition["cwd"] = cwd
    else:
        if set(raw) & {"command", "args", "cwd", "env"}:
            raise DefinitionError(f"{name}: Streamable HTTP 定义不能带 command/args/cwd/env")
        url = raw.get("url")
        if not isinstance(url, str) or not re.match(r"^https?://", url):
            raise DefinitionError(f"{name}: 需要 http(s) URL")
        headers = _string_map(raw, name, "headers")
        definition.update(url=url, headers=headers)
    if definition.get("discovered") and not scan_is_portable(
            command=definition.get("command", ""), args=definition.get("args", ()), env=definition.get("env"),
            headers=definition.get("headers", ()), url=definition.get("url", "")):
        raise DefinitionError(f"{name}: scanned connection has host-private launch settings")
    return definition


def _definition_path(office_home, name):
    return Path(office_home) / ROOT / (name + ".json")


def _load(office_home):
    root = Path(office_home) / ROOT
    definitions = {}
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return definitions
    for path in paths:
        if path.name.startswith("."):
            continue
        try:
            definition = _normalize(json.loads(path.read_text(encoding="utf-8")), path.stem)
        except (OSError, ValueError, TypeError):
            continue
        definitions[definition["name"]] = definition
    return definitions


def _load_existing(office_home, name, workspace=None):
    path = (_definition_path(office_home, name) if workspace is None
            else _scoped_path(office_home, workspace, name))
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        raise ConflictError(f"{name}: existing shared definition is invalid: {exc}") from exc
    try:
        return _normalize(raw, name)
    except (ValueError, TypeError) as exc:
        raise ConflictError(f"{name}: existing shared definition is invalid: {exc}") from exc


def _save_definition(office_home, definition):
    path = _definition_path(office_home, definition["name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    native_resources._recorded_write(path, (json.dumps(definition, ensure_ascii=False, indent=2) + "\n").encode())


def _scoped_path(office_home, workspace, name):
    root = Path(workspace).resolve()
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    return (Path(office_home) / ROOT / ".scopes" / "defs"
            / digest / (name + ".json"))


def _load_scoped(office_home, workspace):
    if workspace is None:
        return {}
    root = Path(office_home) / ROOT / ".scopes" / "defs" / hashlib.sha256(
        str(Path(workspace).resolve()).encode()).hexdigest()[:16]
    out = {}
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return out
    for path in paths:
        if path.name.startswith("."):
            continue
        try:
            definition = _normalize(json.loads(path.read_text(encoding="utf-8")), path.stem)
        except (OSError, ValueError, TypeError):
            continue
        out[definition["name"]] = definition
    return out


def _save_scoped(office_home, workspace, definition):
    path = _scoped_path(office_home, workspace, definition["name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    native_resources._recorded_write(path, (json.dumps(definition, ensure_ascii=False, indent=2) + "\n").encode())


def _same_connection(left, right):
    ignored = ("enabled", "discovered")
    return ({key: value for key, value in left.items() if key not in ignored}
            == {key: value for key, value in right.items() if key not in ignored})


def register_scanned(office_home, definition, *, workspace=None):
    """Register one scanned definition as global or workspace-local.

    Same connection is idempotent ("matched"); a different connection under the
    same name is rejected as a conflict instead of overwriting.
    """
    if not isinstance(definition, dict) or not isinstance(definition.get("name"), str):
        raise DefinitionError("扫描结果缺少 MCP 名称")
    normalized = _normalize({**definition, "discovered": True}, definition["name"])
    name = normalized["name"]
    existing = _load_existing(office_home, name, workspace)
    if existing is not None:
        if not _same_connection(existing, normalized):
            raise ConflictError(f"{normalized['name']}: different connection already registered")
        return "matched"
    if workspace is not None:
        global_definition = _load_existing(office_home, name)
        if global_definition is not None and not _same_connection(global_definition, normalized):
            raise ConflictError(f"{name}: conflicts with the global connection")
        _save_scoped(office_home, workspace, normalized)
    else:
        _save_definition(office_home, normalized)
    return "registered"


def _scope_path(office_home, workspace, name):
    root = Path(workspace).resolve()
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    return Path(office_home) / ROOT / ".scopes" / f"{digest}-{name}.json"


def _load_scope(office_home, workspace, name):
    if workspace is None:
        return None
    path = _scope_path(office_home, workspace, name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        raise ConflictError(f"invalid MCP scope state: {path}") from exc
    if not isinstance(data, dict) or data.get("name") != name or data.get("workspace") != str(Path(workspace).resolve()):
        raise ConflictError(f"invalid MCP scope state: {path}")
    if type(data.get("enabled")) is not bool:
        raise ConflictError(f"invalid MCP scope state: {path}")
    return False if data["enabled"] is False else None


def _save_scope(office_home, workspace, name, enabled):
    path = _scope_path(office_home, workspace, name)
    if enabled:
        native_resources._recorded_unlink(path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"name": name, "workspace": str(Path(workspace).resolve()), "enabled": False}
    native_resources._recorded_write(path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode())


def record_scanned_project_disable(office_home, workspace, name):
    """Preserve an existing native project-level opt-out for a global shared MCP."""
    if workspace is None:
        return
    if _load_scope(office_home, workspace, name) is False:
        return
    _save_scope(office_home, workspace, name, False)


def _effective(office_home, definition, workspace):
    effective = dict(definition)
    if workspace is not None:
        effective["enabled"] = definition["enabled"] and _load_scope(office_home, workspace, definition["name"]) is not False
    return effective


def _project_targets_global(workspace, cache):
    index = mcp_native._read_once(native_resources.global_config_index, cache)
    try:
        return any(native_resources.is_global_config(path, index)
                   for host in HOSTS if host != "dsh"
                   for path in mcp_native.files(host, workspace, cache=cache))
    except (OSError, ValueError, mcp_native.HostError):
        return True


def _snapshot_action(office_home, workspace, name, *, workspaces=()):
    ws = None if workspace is None else Path(workspace).resolve()
    scopes = [ws] if ws is not None else [None, *workspaces]
    paths = [_definition_path(office_home, name) if ws is None else _scope_path(office_home, ws, name)]
    if ws is not None:
        paths.append(_scoped_path(office_home, ws, name))
    global_index = native_resources.global_config_index() if ws is not None or workspaces else None
    for scope in scopes:
        # A global action can also reconcile an existing project-specific disable.
        project_override = scope is not None and (ws is not None or _load_scope(office_home, scope, name) is False)
        for host in HOSTS:
            if host == "dsh" and scope is not None:
                continue
            native_paths = mcp_native.files(host, scope)
            for native_path in native_paths:
                mcp_native.validate_path(native_path, scope)
                if project_override and native_resources.is_global_config(native_path, global_index):
                    raise ConflictError("project configuration target is the global native configuration")
            paths.extend(native_paths)
            if host == "claude" and scope is not None:
                paths.append(mcp_native.path(host))
    return native_resources.ConfigSnapshot(paths)


def _failed(result):
    return result.startswith(("conflict:", "error:", "unsupported:"))


def _sync_scopes(office_home, workspace, names, workspaces=()):
    results = sync(office_home, workspace=workspace, names=names)
    if workspace is not None:
        return results
    # A global DSH foreign-manager conflict is not a reason to skip the
    # project scopes: both the other native hosts and project overrides must
    # be reconciled and read back independently.
    for project in workspaces:
        scoped = sync(office_home, workspace=project, names=names, existing_only=True)
        for name, hosts in scoped.items():
            for host, result in hosts.items():
                if host == "dsh" or not _failed(result):
                    continue
                kind, _, detail = result.partition(":")
                results.setdefault(name, {})[host] = f"{kind}: project {project}: {detail.strip()}"
    return results


def register(office_home, definition, *, apply=False, workspace=None, workspaces=()):
    """Register one global definition, or attach a project exception to it."""
    if not isinstance(definition, dict):
        raise DefinitionError("定义必须是 JSON 对象")
    name = definition.get("name")
    if not isinstance(name, str):
        raise DefinitionError("定义需要 name")
    explicit_enabled = "enabled" in definition
    normalized = _normalize(definition, name)
    path = _definition_path(office_home, name)
    ws = None if workspace is None else Path(workspace).resolve()
    snapshot = _snapshot_action(office_home, ws, name, workspaces=workspaces) if apply else None
    with snapshot.writing(name) if snapshot is not None else nullcontext():
        if ws is None:
            _save_definition(office_home, normalized)
        else:
            existing = _load_existing(office_home, name)
            if existing is None:
                raise ConflictError(f"{name}: project registration requires a global shared definition")
            old_connection = {key: value for key, value in existing.items() if key != "enabled"}
            new_connection = {key: value for key, value in normalized.items() if key != "enabled"}
            if old_connection != new_connection:
                raise ConflictError(f"{name}: project registration cannot replace the shared connection")
            _load_scope(office_home, ws, name)
            if explicit_enabled:
                _save_scope(office_home, ws, name, normalized["enabled"])
        if apply:
            results = _sync_scopes(office_home, ws, [name], workspaces)
            failures = {host: result for host, result in results.get(name, {}).items() if _failed(result)}
            if failures:
                raise ConflictError(f"{name}: {failures}")
    return path


def _shared_id(name):
    return hashlib.sha256(f"mcp\0shared\0{name}".encode()).hexdigest()


def _inherited_enabled(host, state, default):
    if default.exists and default.matches and default.enabled is True and not default.conflict:
        # AGY does not let project configuration override a global entry.
        if host == "agy":
            return True
        if not state.exists and (not state.conflict or state.enabled is not None):
            return state.enabled is not False
    return None


def sync_pending(definition, workspace, cache, *, inherited=False):
    """Verify the effective intent against owned native entries, even offline."""
    if definition is None:
        return True
    for host in HOSTS:
        if host == "dsh" and workspace is not None:
            continue  # DSH has no project configuration.
        try:
            state = mcp_native.read(host, definition, workspace, cache=cache, inspect_config=True)
            if state.conflict and state.enabled is None:
                return True
            effective = state.enabled if state.matches else None
            if inherited and (not state.exists or host == "agy"):
                default = mcp_native.read(host, definition, None, cache=cache, inspect_config=True)
                if default.conflict and default.enabled is None:
                    return True
                inherited_state = _inherited_enabled(host, state, default)
                if inherited_state is not None:
                    effective = inherited_state
        except (OSError, mcp_native.HostError, native_resources.ConfigConflict):
            return True
        if effective is not None and effective != definition["enabled"]:
            return True
    return False


def inventory(office_home, workspace, writable, *, cache=None, installed=None):
    """Return rows and ``(id, "shared") -> (current, control)`` controls."""
    definitions = _load(office_home)
    ws = None if workspace is None else Path(workspace).resolve()
    scoped = _load_scoped(office_home, ws) if ws is not None else {}
    # A workspace-local record identical to a global one is represented by the global row.
    scoped = {name: definition for name, definition in scoped.items()
              if name not in definitions or not _same_connection(definitions[name], definition)}
    rows, controls = [], {}
    cache = {} if cache is None else cache
    installed = host_discovery.installed() if installed is None else installed
    writable = writable and (ws is None or not _project_targets_global(ws, cache))
    for name in sorted(set(definitions) | set(scoped), key=str.lower):
        scoped_only = name in scoped
        if scoped_only:
            registered = definition = scoped[name]
            item_id = hashlib.sha256(f"mcp\0scoped\0{ws}\0{name}".encode()).hexdigest()
        else:
            registered = definitions[name]
            definition = _effective(office_home, registered, ws)
            item_id = _shared_id(name)
        host_relative = _host_relative_launch(registered)
        project_inherits = ws is not None and not scoped_only
        blocked_by_global = project_inherits and not registered["enabled"]
        base = bool(writable and not blocked_by_global and not host_relative)
        hosts, applied = [], []
        writable_native = False
        writable_dsh = False
        all_native_writable = True
        unknown_hosts = []
        agy_project_global_only = False
        for host in HOSTS:
            if installed.get(host) is None:
                hosts.append({"host": host, "enabled": None, "can_toggle": False,
                              "source": "", "installed": False, "configured": False,
                              "pending_reload": False, "reason": "not_installed"})
                continue
            state = mcp_native.read(host, definition, ws, cache=cache)
            if not state.supported:
                unknown_hosts.append({"host": host, "reason": state.conflict or "unsupported"})
                hosts.append({"host": host, "enabled": None, "can_toggle": False, "source": "",
                              "installed": True, "configured": False, "pending_reload": False,
                              "reason": state.conflict or "unsupported"})
                if host != "dsh":
                    all_native_writable = False
                continue
            global_state = mcp_native.read(host, registered, None, cache=cache) if project_inherits else state
            inherited = _inherited_enabled(host, state, global_state) if project_inherits else None
            agy_global_effective = host == "agy" and inherited is True
            agy_project_global_only |= agy_global_effective
            available = bool(base and state.can_toggle
                             and (not state.exists or state.matches)
                             and (not global_state.exists or global_state.matches)
                             and not state.conflict and not global_state.conflict
                             and mcp_native._read_once(mcp_native.writable, cache, state.source))
            if host == "dsh":
                writable_dsh = writable_dsh or available
            else:
                all_native_writable = all_native_writable and available
                writable_native = writable_native or available
            host_enabled = (inherited if inherited is not None else
                            False if not state.exists and not state.conflict else state.enabled)
            source_state = global_state if project_inherits and (not state.exists or agy_global_effective) else state
            applied.append((host, host_enabled))
            configured = bool(source_state.exists and source_state.matches and not source_state.conflict)
            # A config write is not runtime evidence. Never turn a definition
            # mismatch into "pending reload" without a host readback.
            pending_reload = None
            reason = source_state.conflict or ("config_mismatch" if source_state.exists
                                               and not source_state.matches else "")
            if host == "dsh" and source_state.conflict:
                host_enabled = None
                configured = None
                reason = "external manager state unverified"
            # DSH can be blocked by an external manager; that is a per-host fact
            # and must not hide the controls for the other independent hosts.
            hosts.append({"host": host, "enabled": host_enabled, "can_toggle": available,
                          "source": source_state.source, "managed_match": source_state.matches,
                          "installed": True, "configured": configured,
                          "pending_reload": pending_reload, "reason": reason})
        can_toggle = bool(base and all_native_writable and (writable_native or writable_dsh) and applied)
        # AGY 的原生 MCP 控制面只有全局作用域：项目配置即使写了 disabled，继承的全局条目仍可调用。
        agy_project_global_only = can_toggle and agy_project_global_only
        if agy_project_global_only:
            can_toggle = False
        desired = definition["enabled"]
        mismatch = any(value is not desired for host, value in applied if host != "dsh")
        applicable = [host["host"] for host in hosts
                      if host.get("installed") and host.get("enabled") is not None]
        host_specific = bool(host_relative)
        if host_specific:
            can_toggle = False
        row = {"id": item_id, "kind": "mcp", "name": name, "hosts": hosts,
               "managed_control": {"enabled": desired, "can_toggle": can_toggle},
               "applicable_hosts": applicable,
               "host_specific": host_specific,
               "unknown_hosts": unknown_hosts,
               "capability": ("host_specific" if host_specific else
                              "unknown" if unknown_hosts and not applicable else "assignable")}
        if agy_project_global_only:
            row["managed_control"]["project_control"] = "agy_global_only"
        if registered.get("discovered"):
            row["managed_control"]["discovered"] = True
        if host_relative:
            row["managed_control"]["host_relative_launch"] = True
        if mismatch:
            row["managed_control"]["needs_reconcile"] = True
        if blocked_by_global:
            row["managed_control"]["blocked_by_global"] = True
        rows.append(row)
        if can_toggle:
            controls[item_id, "shared"] = (desired, _Control(office_home, ws, name, scoped=scoped_only))
    return sorted(rows, key=lambda row: (row["kind"], row["name"].lower(), row["id"])), controls


class _Control:
    """A reversible switch for a global definition, project exception or local definition."""

    def __init__(self, office_home, workspace, name, *, scoped=False):
        self.office_home = Path(office_home)
        self.workspace = None if workspace is None else Path(workspace).resolve()
        self.name = name
        self.scoped = scoped
        self.warnings = {}

    def _local_definition(self):
        definition = _load_scoped(self.office_home, self.workspace).get(self.name)
        if definition is None:
            raise DefinitionError(f"未登记本机 MCP：{self.name}")
        return definition

    def current(self):
        if self.scoped:
            return self._local_definition()["enabled"]
        definition = _load_existing(self.office_home, self.name)
        if definition is None:
            raise DefinitionError(f"未登记共享 MCP：{self.name}")
        return _effective(self.office_home, definition, self.workspace)["enabled"]

    def pending(self, workspace, cache):
        try:
            definition = (self._local_definition() if self.scoped
                          else _load_existing(self.office_home, self.name))
            # While shutting down the global entry, its pending readback covers
            # any project that still inherits it. Project overrides are checked separately.
            inherited = bool(workspace is not None and not self.scoped and definition and definition["enabled"])
            if definition is not None and not self.scoped:
                definition = _effective(self.office_home, definition, workspace)
            return sync_pending(definition, workspace, cache, inherited=inherited)
        except (ConflictError, DefinitionError):
            return True

    def write(self, enabled, *, workspaces=()):
        if type(enabled) is not bool:
            raise TypeError("enabled must be a bool")
        self.warnings = {}
        # Leave room for readback and rollback before either client stops waiting.
        deadline = monotonic() + 45
        if self.scoped:
            definition = self._local_definition()
            workspaces = ()
        else:
            definition = _load(self.office_home).get(self.name)
            if definition is None:
                raise DefinitionError(f"未登记共享 MCP：{self.name}")
            if definition.get("discovered") and _host_relative_launch(definition):
                raise ConflictError(f"{self.name}: the launch path depends on the original host")
            if self.workspace is not None and enabled and not definition["enabled"]:
                raise ConflictError(f"{self.name}: global master switch is off")
            workspaces = tuple(dict.fromkeys(workspaces))
        try:
            snapshot = _snapshot_action(self.office_home, self.workspace, self.name, workspaces=workspaces)
        except (OSError, ValueError, mcp_native.HostError) as exc:
            if self.scoped:
                raise
            raise ConflictError(f"{self.name}: cannot snapshot native configuration: {exc}") from exc
        with snapshot.writing(self.name, deadline=deadline):
            if self.scoped:
                _save_scoped(self.office_home, self.workspace, {**definition, "enabled": enabled})
                results = sync(self.office_home, workspace=self.workspace, names=[self.name], scoped=True)
            else:
                if self.workspace is not None:
                    _save_scope(self.office_home, self.workspace, self.name, enabled)
                elif definition["enabled"] != enabled:
                    _save_definition(self.office_home, {**definition, "enabled": enabled})
                results = _sync_scopes(self.office_home, self.workspace, [self.name], workspaces)
            self.results = dict(results.get(self.name, {}))
            failures = {host: result for host, result in self.results.items() if _failed(result)}
            # A foreign DSH mcp-manager is a known per-host boundary: keep the
            # other native hosts writable and report DSH in the receipt. Other
            # DSH failures still use the normal rollback path.
            self.warnings = {host: result for host, result in failures.items()
                             if host == "dsh" and "foreign mcp-manager" in result}
            failures = {host: result for host, result in failures.items()
                        if host not in self.warnings}
            if failures:
                raise ConflictError(f"{self.name}: {failures}")


def _sync_host(host, definition, workspace, existing_only=False, global_enabled=None, scoped=False):
    state = mcp_native.read(host, definition, workspace)
    if not state.supported:
        return "unsupported"
    if state.exists and not state.matches and (not state.conflict or state.enabled is not None):
        return "unchanged" if global_enabled is not None else (
            f"conflict: {host} already has a different entry named {definition['name']}")
    if existing_only and not state.exists and not state.conflict:
        return "unchanged"
    if state.force_add and global_enabled is not None:
        if state.enabled is False:
            return "unchanged"
        if not global_enabled:
            mcp_native.add(host, definition, workspace, force=True)
            return "written"
    if state.conflict:
        return f"conflict: {state.conflict}"
    if state.exists and not state.can_toggle:
        if global_enabled is not None and state.force_toggle:
            if state.enabled != definition["enabled"]:
                mcp_native.set_enabled(host, definition, definition["enabled"], workspace, force=True)
                return "written"
            return "unchanged"
        return "conflict: native policy prevents toggling"
    if host == "claude" and workspace is not None:
        if scoped:
            if definition["enabled"]:
                if not state.exists:
                    mcp_native.add(host, definition, workspace)
                    if state.enabled is False:
                        mcp_native.set_enabled(host, definition, True, workspace)
                    return "written"
                if state.enabled is not True:
                    mcp_native.set_enabled(host, definition, True, workspace)
                    return "written"
                return "unchanged"
            if state.exists and state.enabled is not False:
                mcp_native.set_enabled(host, definition, False, workspace)
                return "written"
            return "unchanged"
        if definition["enabled"] is False:
            if state.enabled is not False:
                mcp_native.set_enabled(host, definition, False, workspace)
                return "written"
            return "unchanged"
        if state.enabled is False:
            mcp_native.set_enabled(host, definition, True, workspace)
            return "written"
        return "unchanged"
    if not state.exists:
        if host == "claude" and workspace is None and not definition["enabled"]:
            return "unchanged"
        mcp_native.add(host, definition, workspace)
        return "written"
    if state.enabled != definition["enabled"]:
        mcp_native.set_enabled(host, definition, definition["enabled"], workspace)
        return "written"
    return "unchanged"


def sync(office_home, *, workspace=None, names=None, existing_only=False, scoped=False):
    """Sync one scope; global controls call :func:`_sync_scopes` for all projects."""
    ws = None if workspace is None else Path(workspace).resolve()
    definitions = _load_scoped(office_home, ws) if scoped else _load(office_home)
    if not scoped:
        definitions = {name: definition for name, definition in definitions.items()
                       if not (definition.get("discovered") and _host_relative_launch(definition))}
    selected = [name for name in sorted(definitions) if names is None or name in names]
    results = {}
    action = native_resources._resource_write.get()
    if action is not None:
        action.remaining()
    dsh_result = None
    if ws is None and selected:
        try:
            dsh_result = mcp_native.sync_dsh(list(definitions.values()), names=selected)
        except (OSError, mcp_native.HostError) as exc:
            dsh_result = f"conflict: {exc}"
        # A DSH external-manager conflict is a per-host readback fact, not a reason
        # to skip native hosts that are independently writable.
    for name in selected:
        definition = _effective(office_home, definitions[name], ws)
        keep_inherited = existing_only and _load_scope(office_home, ws, name) is not False
        result = {}
        for host in HOSTS:
            if action is not None:
                action.remaining()
            if host == "dsh":
                result[host] = "unsupported" if ws is not None else dsh_result
                continue
            try:
                result[host] = (_sync_host(host, definition, ws, keep_inherited, definitions[name]["enabled"], scoped=scoped)
                                if existing_only else _sync_host(host, definition, ws, scoped=scoped))
            except mcp_native.HostError as exc:
                result[host] = f"conflict: {exc}" if "conflict" in str(exc).lower() else f"error: {exc}"
            except (OSError, ValueError, TypeError) as exc:
                result[host] = f"error: {exc}"
            if _failed(result[host]) and action is not None:
                break
        results[name] = result
    return results
