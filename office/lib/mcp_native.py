"""Native host adapters for Office shared MCP definitions."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from functools import cache as cached
from pathlib import Path

from lib.native_resources import _jsonc_edit, _jsonc_mask, _object, _recorded_write as _atomic_config_write
from lib import host_discovery, native_resources, yaml_nodes


HOSTS = host_discovery.HOSTS
ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# DSH's settings page keeps its servers under this row of the profile's patch file. A server can also have a row of its own.
DSH_MANAGER = "@deepseek-ai/dsh-mcp-manager"

# The fields that say which server it is. Anything else in an entry, such as a timeout, is the host's own: it neither
# makes the server a different one nor changes when Office flips the switch.
CONNECTION = {"type", "transport", "command", "args", "env", "env_vars", "cwd", "url", "serverUrl", "headers", "http_headers",
              "env_http_headers", "bearer_token_env_var", "enabled", "disabled"}

# Where a host's own file keeps its servers by name. OpenCode and DSH have layouts of their own.
SERVERS_KEY = {"codex": "mcp_servers", "claude": "mcpServers", "pi": "mcpServers", "agy": "mcpServers"}


class HostError(RuntimeError):
    """A native host operation could not be completed safely."""


_CONFIG_READ_ERRORS = (OSError, RuntimeError, UnicodeError, yaml_nodes.Unreadable)


@dataclass
class State:
    supported: bool = True
    exists: bool = False
    matches: bool = False
    enabled: bool | None = None
    source: str = ""
    conflict: str = ""
    can_toggle: bool = True
    force_add: bool = False
    force_toggle: bool = False


def _workspace(workspace):
    return None if workspace is None else Path(workspace).resolve()


def validate_path(target, workspace=None):
    ws = _workspace(workspace)
    if ws is not None and not Path(target).expanduser().resolve().is_relative_to(ws):
        raise HostError("configuration path outside selected project")


def path(host, workspace=None):
    """Return the native config path for a host and scope."""
    ws = _workspace(workspace)
    if host == "dsh":
        root = native_resources.dsh_home()
        profile = os.environ.get("DSH_PROFILE") or "desktop"
        return root / "profiles" / profile / "cordis.patch.yml"
    if host == "agy":
        # Real `agy` (1.5.19) ignores GEMINI_HOME and always uses $HOME/.gemini/config/mcp_config.json.
        target = ws / ".agents/mcp_config.json" if ws else native_resources.user_home() / ".gemini/config/mcp_config.json"
        validate_path(target, ws)
        return target
    if ws:
        target = native_resources._project_configs(ws)[host][0]
        validate_path(target, ws)
        return target
    return native_resources.home_configs()[host][1]


def files(host, workspace=None, cache=None):
    """Return every native file one shared-definition action may change."""
    paths = [_read_once(path, cache, host, workspace) if cache is not None else path(host, workspace)]
    if host == "opencode" and workspace is not None:
        ws = _workspace(workspace)
        paths.extend((native_resources._oc_config(ws),
                      native_resources._oc_config(ws / ".opencode")))
    return list(dict.fromkeys(paths))


def _root(host, workspace):
    return _workspace(workspace) if workspace is not None else path(host).parent


def _binary(host, *, optional=False, override=None):
    explicit = override or os.environ.get(f"OFFICE_{host.upper()}_BIN")
    if explicit:
        if Path(explicit).is_file() and os.access(explicit, os.X_OK):
            return explicit
        raise HostError(f"missing or unusable native binary: {host}")
    value = host_discovery.binary(host)
    if value:
        return value
    if optional:
        return None
    raise HostError(f"missing or unusable native binary: {host}")


def _supported(host, workspace):
    if host == "dsh" and workspace is not None:
        return False
    # A truly missing CLI sits out this write round. Existing files are left
    # untouched; an explicit bad path or a native command failure is still
    # raised by _binary/read instead of being mistaken for absence.
    return bool(host_discovery.binary(host))


def _native_env(host, workspace):
    env = os.environ.copy()
    ws = _workspace(workspace)
    configs = native_resources.home_configs()
    if host == "codex":
        key, root = "CODEX_HOME", ws / ".codex" if ws else configs["codex"][0]
    elif host == "claude":
        # Claude defaults to HOME/.claude.json, not HOME/.claude/.claude.json.
        key = "CLAUDE_CONFIG_DIR"
        root = configs["claude"][0] if env.get(key) else native_resources.user_home()
    elif host == "pi":
        key, root = "PI_CODING_AGENT_DIR", configs["pi"][0]
    elif host == "opencode":
        key, root = "XDG_CONFIG_HOME", configs["opencode"][0].parent
    else:
        return env
    root.mkdir(parents=True, exist_ok=True)
    env[key] = str(root)
    return env


def _literal_values(definition):
    values = [*definition.get("env", {}).values(), *definition.get("headers", {}).values()]
    return sorted({value for value in values if isinstance(value, str) and value}, key=len, reverse=True)


def _redact(text, values):
    for value in values:
        text = text.replace(value, "***")
    return text


def _run(host, args, workspace=None, redact=()):
    command = [_binary(host), *args]
    ws = _workspace(workspace)
    validate_path(path(host, ws), ws)
    cwd = str(ws or native_resources.user_home())
    action = native_resources._resource_write.get()
    timeout = action.remaining() if action is not None else 60
    try:
        result = subprocess.run(command, cwd=cwd, env={**_native_env(host, ws), "PWD": cwd},
                                capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise HostError(f"{host} native command timed out") from exc
    if result.returncode:
        detail = _redact(result.stderr.strip() or result.stdout.strip(), redact)
        raise HostError(f"{host} native command failed: {detail}")
    return result.stdout


def _ref(value):
    match = ENV_REF.fullmatch(value) if isinstance(value, str) else None
    return match.group(1) if match else None


def _mapped(value, style):
    if style == "opencode":
        return ENV_REF.sub(lambda m: "{env:" + m.group(1) + "}", value)
    if style == "dsh":
        return ENV_REF.sub(lambda m: "${credential:" + m.group(1) + "}", value)
    return value


def projection(host, definition, enabled=None):
    """Expected native entry, excluding fields the host does not use."""
    enabled = definition["enabled"] if enabled is None else enabled
    stdio = definition["transport"] == "stdio"
    if host == "codex":
        entry = {"enabled": enabled}
        if stdio:
            env, env_vars = {}, []
            for key, value in definition["env"].items():
                ref = _ref(value)
                if ref:
                    if ref != key:
                        raise HostError(f"codex cannot rename credential ${{{ref}}} to {key}")
                    env_vars.append(key)
                elif ENV_REF.search(value):
                    raise HostError(f"codex cannot natively expand {key}={value}")
                else:
                    env[key] = value
            entry.update(command=definition["command"], args=list(definition["args"]))
            if env_vars:
                entry["env_vars"] = sorted(env_vars)
            if env:
                entry["env"] = env
        else:
            headers, bearer = {}, None
            for key, value in definition["headers"].items():
                match = re.fullmatch(r"(?i:Bearer) \$\{([A-Za-z_][A-Za-z0-9_]*)\}", value)
                if key.lower() == "authorization" and match:
                    bearer = match.group(1)
                elif ENV_REF.search(value):
                    raise HostError(f"codex cannot natively expand header {key}")
                else:
                    headers[key] = value
            entry["url"] = definition["url"]
            if bearer:
                entry["bearer_token_env_var"] = bearer
            if headers:
                entry["http_headers"] = headers
        if definition.get("cwd"):
            entry["cwd"] = definition["cwd"]
        return entry
    if host not in ("claude", "pi", "opencode", "dsh", "agy"):
        raise KeyError(host)
    if stdio:
        entry = {
            "claude": {"type": "stdio", "command": definition["command"]},
            "pi": {"command": definition["command"], "enabled": enabled},
            "opencode": {"type": "local", "command": [definition["command"], *definition["args"]],
                         "disabled": not enabled},
            "dsh": {"transport": "stdio", "command": definition["command"], "enabled": enabled},
            "agy": {"command": definition["command"], "disabled": not enabled},
        }[host]
        if host != "opencode" and definition["args"]:
            entry["args"] = list(definition["args"])
        if definition["env"]:
            key = "environment" if host == "opencode" else "env"
            style = host if host in ("opencode", "dsh") else None
            entry[key] = {k: _mapped(v, style) for k, v in definition["env"].items()}
    else:
        entry = {
            "claude": {"type": "http", "url": definition["url"]},
            "pi": {"url": definition["url"], "enabled": enabled},
            "opencode": {"type": "remote", "url": definition["url"], "disabled": not enabled},
            "dsh": {"transport": "streamable-http", "url": definition["url"], "enabled": enabled},
            "agy": {"serverUrl": definition["url"], "disabled": not enabled},
        }[host]
        if definition["headers"]:
            style = host if host in ("opencode", "dsh") else None
            entry["headers"] = {k: _mapped(v, style) for k, v in definition["headers"].items()}
    if definition.get("cwd"):
        entry["cwd"] = definition["cwd"]
    return entry


def _claude_matches(entry, expected):
    # Claude's native config may omit the transport type on a direct entry.
    return isinstance(entry, dict) and _same({"type": expected["type"], **entry}, expected)


DEFAULTS = (("command", ""), ("args", []), ("env", {}), ("cwd", ""), ("url", ""), ("headers", {}),
            ("enabled", True), ("disabled", False))


def _same(actual, expected):
    """Hosts may write out a default, such as empty args, that the Office projection omits."""
    def plain(entry):
        return {key: value for key, value in entry.items() if (key, value) not in DEFAULTS}
    return plain(actual) == plain(expected)


def _read_once(reader, cache, *args):
    if cache is None:
        return reader(*args)
    memoized = cache.get(reader)
    if memoized is None:
        cache[reader] = memoized = cached(reader)
    return memoized(*args)


def _cached_native(path, cache):
    raw, data = _read_once(native_resources.read_document, cache, Path(path))
    if data is None:
        raise HostError(f"unsupported configuration format: {path}")
    return raw, data


def _servers(host, source, cache=None):
    if host == "dsh":
        return _read_once(_dsh_servers, cache, source)
    return _object(_cached_native(source, cache)[1].get(SERVERS_KEY[host]))


def _dsh_rows(node):
    """Every row an entry of DSH's patch file adds or changes, including those inside groups."""
    if isinstance(node.value, dict):
        yield node
        for key in ("insert", "config"):
            if isinstance(node.value.get(key), list):
                yield from _dsh_rows(node.children[key])
    elif isinstance(node.value, list):
        for child in node.children:
            yield from _dsh_rows(child)


def _dsh_manager(text):
    """(the row that sets DSH's servers, names of the servers with a row of their own). A later row replaces an earlier one."""
    manager, apart = None, []
    for start, end in yaml_nodes.entries(text):
        if "mcp-manager" not in text[start:end]:
            continue  # Not about MCP, so Office need not be able to read it.
        for row in _dsh_rows(yaml_nodes.read_entry(text, start, end)):
            name = row.value.get("name")
            if name == DSH_MANAGER + "/server":
                apart.append(_object(row.value.get("config")).get("serverName"))
            elif row.value.get("id") == "mcp-manager" and name in (None, "", DSH_MANAGER) and "config" in row.value:
                manager = row
    return manager, apart


def _dsh_text(source):
    source = Path(source)
    return source.read_text(encoding="utf-8") if source.exists() else ""


def _dsh_servers(source):
    manager, apart = _dsh_manager(_dsh_text(source))
    servers = _object(_object(manager and manager.value["config"]).get("servers"))
    return {**servers, **dict.fromkeys(apart, "a row of its own")}


def _disabled_names(data):
    values = data.get("disabledMcpjsonServers", [])
    return {item for item in values if isinstance(item, str)} if isinstance(values, list) else set()


def _claude_project(workspace, cache):
    """Claude's own file and what it records for this project, including servers only this user sees."""
    target = _read_once(path, cache, "claude", None)
    projects = _object(_read_json_object(target, cache).get("projects"))
    return target, _object(projects.get(str(_read_once(_workspace, cache, workspace))))


def _claude_state(definition, workspace, source, cache):
    name = definition["name"]
    entry = _servers("claude", source, cache).get(name)
    config_root = _read_once(native_resources.home_configs, cache)["claude"][0]
    inherited = _disabled_names(_read_json_object(config_root / "settings.json", cache))
    disabled = False
    if workspace is not None:
        ws = _read_once(_workspace, cache, workspace)
        user_config, project = _claude_project(workspace, cache)
        local = _object(project.get("mcpServers"))
        if name in local:
            expected = projection(host="claude", definition=definition)
            if entry is not None and _claude_matches(local[name], expected) != _claude_matches(entry, expected):
                return State(exists=True, enabled=None, matches=False, source=str(source),
                             conflict="conflicting Claude project MCP entries", can_toggle=False)
            entry, source = local[name], user_config
        inherited |= _disabled_names(_read_json_object(ws / ".claude/settings.json", cache))
        inherited |= _disabled_names(_read_json_object(ws / ".claude/settings.local.json", cache))
        disabled = name in native_resources._array(project.get("disabledMcpServers"))
    enabled = name not in inherited and not disabled
    can_toggle = name not in inherited
    conflict = "inherited Claude disable policy" if not can_toggle else ""
    if entry is None:
        absent_ok = workspace is None and not definition["enabled"]
        return State(exists=False, matches=absent_ok, enabled=False if absent_ok or not enabled else None,
                     source=str(source), conflict=conflict, can_toggle=can_toggle)
    return State(exists=True, enabled=enabled,
                 matches=_claude_matches(entry, projection(host="claude", definition=definition)),
                 source=str(source), conflict=conflict, can_toggle=can_toggle)


def _set_claude_project(name, workspace, enabled):
    target = path("claude")
    settings = _read_json_object(target)
    projects = settings.setdefault("projects", {})
    if not isinstance(projects, dict):
        raise HostError("invalid Claude project settings")
    project = projects.setdefault(str(_workspace(workspace)), {})
    if not isinstance(project, dict) or not isinstance(project.get("disabledMcpServers", []), list):
        raise HostError("invalid Claude project MCP settings")
    previous = project.get("disabledMcpServers", [])
    changed = [item for item in previous if item != name] if enabled else previous + ([] if name in previous else [name])
    if changed != previous:
        project["disabledMcpServers"] = changed
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_config_write(target, (json.dumps(settings, ensure_ascii=False, indent=2) + "\n").encode())


def _opencode_layers(workspace, cache=None):
    """Return project config documents in OpenCode's low-to-high order."""
    ws = _read_once(_workspace, cache, workspace)
    if ws is None:
        return []
    key = ("opencode-layers", str(ws))
    if cache is not None and key in cache:
        return cache[key]
    direct, nested = [], []
    for root in reversed([ws, *ws.parents]):
        for target, bucket in ((native_resources._oc_config(root), direct),
                               (native_resources._oc_config(root / ".opencode"), nested)):
            if target.exists():
                bucket.append((target, _opencode_data(target, cache)))
    layers = [*direct, *nested]
    if cache is not None:
        cache[key] = layers
    return layers


def _opencode_entry(data, name):
    mcp = data.get("mcp") if isinstance(data, dict) else None
    if not isinstance(mcp, dict) or name == "servers":
        return False, None, False
    servers = mcp.get("servers", {})
    if not isinstance(servers, dict):
        return True, None, True
    if name in mcp:
        entry = mcp[name]
        if (name in servers or not isinstance(entry, dict)
                or "disabled" in entry or type(entry.get("enabled", True)) is not bool):
            return True, None, True
        return True, {**{key: value for key, value in entry.items() if key != "enabled"},
                      "disabled": not entry.get("enabled", True)}, False
    if name not in servers:
        return False, None, False
    entry = servers[name]
    return True, entry, not isinstance(entry, dict)


def _opencode_state(definition, workspace, cache=None):
    name = definition["name"]
    global_source = _read_once(path, cache, "opencode", None)
    global_data = _opencode_data(global_source, cache)
    present, entry, malformed = _opencode_entry(global_data, name)
    source = global_source
    policies = []
    own_source = None
    ambiguous = ancestor_owned = False
    if workspace is not None:
        present, entry, malformed = False, None, False
        ws = _read_once(_workspace, cache, workspace)
        layers = _opencode_layers(ws, cache)
        nested_layers = [item for item in layers if item[0].parent.name == ".opencode"]
        direct_layers = [item for item in layers if item[0].parent.name != ".opencode"]
        defined = []
        own_source = None
        for layer_source, data in [*reversed(nested_layers), *reversed(direct_layers)]:
            policies.extend(native_resources._array(data.get("policies")))
            if native_resources._oc_policy(data, "mcp.use", name) is not None:
                own_source = layer_source
        for layer_source, data in layers:
            found, value, bad = _opencode_entry(data, name)
            if found:
                defined.append((layer_source, value, bad))
        if defined:
            source, entry, malformed = defined[-1]
            present = True
            direct = _read_once(native_resources._oc_config, cache, ws)
            nested = _read_once(native_resources._oc_config, cache, ws / ".opencode")
            exact = [item for item in defined if item[0] in (direct, nested)]
            ambiguous = len(exact) > 1
            ancestor_owned = source not in (direct, nested)
        else:
            source = _read_once(path, cache, "opencode", workspace)
    policy_owned = workspace is None or own_source is None or own_source == source
    local_data = {"policies": policies}
    default_enabled = not isinstance(entry, dict) or entry.get("disabled") is not True
    upper = native_resources._oc_policy(global_data, "mcp.use", name)
    own = native_resources._oc_policy(local_data, "mcp.use", name)
    policy = upper or own
    denied = bool(policy and policy.get("effect") == "deny")
    reversible_deny = denied and workspace is not None and not upper and own == native_resources._oc_deny("mcp.use", name)
    enabled = None if malformed or ambiguous else default_enabled and not denied
    can_toggle = not (malformed or ambiguous or ancestor_owned or not policy_owned
                      or (workspace is not None and upper is not None)
                      or (denied and not reversible_deny))
    conflict = next((message for condition, message in (
        (malformed, "malformed OpenCode MCP server entry"),
        (ambiguous, "multiple OpenCode project layers define this server"),
        (ancestor_owned, "ancestor OpenCode configuration owns this server"),
    ) if condition), "")
    matches = isinstance(entry, dict) and _same(entry, projection("opencode", definition, default_enabled))
    force_add = bool(workspace is not None and ancestor_owned and matches
                     and not malformed and not ambiguous and not denied)
    force_toggle = bool(workspace is not None and present and matches
                        and policy and policy.get("effect") == "allow"
                        and not malformed and not ambiguous and not ancestor_owned)
    return State(exists=present, matches=matches, enabled=enabled,
                 source=str(source), conflict=conflict, can_toggle=can_toggle,
                 force_add=force_add, force_toggle=force_toggle)


def _enabled_state(entry, host, definition, source):
    if entry is None:
        return State(source=str(source))
    if not isinstance(entry, dict):
        return State(enabled=False, conflict=f"{host} keeps this server in a form Office does not change",
                     source=str(source), can_toggle=False)
    if host == "agy" and "url" in entry and "serverUrl" not in entry:
        entry = {**{key: value for key, value in entry.items() if key != "url"},
                 "serverUrl": entry["url"]}
    enabled = (entry.get("disabled") is not True) if host == "agy" else (entry.get("enabled") is not False)
    connection = {key: value for key, value in entry.items() if key in CONNECTION}
    return State(exists=True, enabled=enabled,
                 matches=_same(connection, projection(host, definition, enabled)), source=str(source))


def scan_entries(host, workspace=None, cache=None):
    """Enumerate raw native MCP entries for one host and scope using the same files/parsers as ``read``.

    Returns ``(entries, skipped)`` where:
      - ``entries`` is ``[(name, entry_dict, source_str), ...]``
      - ``skipped`` is ``[{"name": ..., "host": host, "reason": ..., "source": source_str}, ...]``
    Effective enablement/policy evaluation is intentionally left to :func:`read`.
    """
    source = ""
    try:
        source = _read_once(path, cache, host, workspace)
        if not _read_once(_supported, cache, host, workspace):
            return [], []
        return _scan_entries(host, workspace, cache, source)
    except _CONFIG_READ_ERRORS:
        return [], [_skipped(host, source)]


def _skipped(host, source):
    return {"name": "", "host": host, "reason": "config-unreadable", "source": str(source)}


def _scan_entries(host, workspace, cache, source):
    found, skipped = [], []
    if host == "opencode":
        for target in files(host, workspace, cache=cache):
            try:
                data = _opencode_data(target, cache) if Path(target).exists() else {}
            except _CONFIG_READ_ERRORS:
                skipped.append(_skipped(host, target))
                continue
            mcp = _object(data.get("mcp"))
            entries = {name: _opencode_entry(data, name) for name in sorted({*_object(mcp.get("servers")), *mcp})}
            found.append((target, {name: entry for name, (_, entry, malformed) in entries.items() if not malformed}))
    else:
        found.append((source, _servers(host, source, cache)))
        if host == "claude" and workspace is not None:
            user_config, project = _claude_project(workspace, cache)
            found.append((user_config, _object(project.get("mcpServers"))))
    return [(name, entry, str(target)) for target, servers in found
            for name, entry in servers.items() if isinstance(entry, dict)], skipped


def read(host, definition, workspace=None, cache=None, *, inspect_config=False):
    """Read one registered name without changing native configuration."""
    # Claude provides this name in its own per-project MCP menu.
    if host == "claude" and definition["name"] == "computer-use":
        return State(supported=False, can_toggle=False)
    source = ""
    try:
        source = _read_once(path, cache, host, workspace)
        # Readback first looks for an actual entry. An absent entry cannot
        # require sync merely because this host could not install the definition.
        if not inspect_config:
            if not _read_once(_supported, cache, host, workspace):
                return State(supported=False, can_toggle=False)
            projection(host, definition)
        if host == "claude":
            return _claude_state(definition, workspace, source, cache)
        if host == "opencode":
            return _opencode_state(definition, workspace, cache)
        return _enabled_state(_servers(host, source, cache).get(definition["name"]), host, definition, source)
    except yaml_nodes.Unreadable as exc:  # DSH reads more than Office does: the user's own layout, with nothing to retry.
        return State(enabled=False, conflict=f"{source}: {exc}", source=str(source), can_toggle=False)
    except _CONFIG_READ_ERRORS as exc:
        return State(enabled=None, conflict=str(exc), source=str(source), can_toggle=False)


def _toml_key(key):
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def _toml_value(value):
    return json.dumps(value, ensure_ascii=False)


def _codex_block(name, entry):
    lines = [f"[mcp_servers.{name}]"]
    for key in ("command", "url", "bearer_token_env_var", "cwd"):
        if key in entry:
            lines.append(f"{key} = {_toml_value(entry[key])}")
    if "args" in entry:
        lines.append("args = [" + ", ".join(_toml_value(arg) for arg in entry["args"]) + "]")
    if "env_vars" in entry:
        lines.append("env_vars = [" + ", ".join(_toml_value(key) for key in entry["env_vars"]) + "]")
    lines.append(f"enabled = {str(entry['enabled']).lower()}")
    for field in ("env", "http_headers"):
        if entry.get(field):
            lines.extend(["", f"[mcp_servers.{name}.{field}]"])
            lines.extend(f"{_toml_key(key)} = {_toml_value(value)}" for key, value in entry[field].items())
    return "\n".join(lines) + "\n"


def _codex_patch(definition, workspace=None):
    target = path("codex", workspace)
    entry = projection("codex", definition)
    text = target.read_text(encoding="utf-8") if target.exists() else ""
    if re.search(r"(?m)^[ \t]*mcp_servers\." + re.escape(definition["name"]) + r"\.", text):
        raise HostError("codex dotted-key layout is not supported")
    headers = list(re.finditer(r"(?m)^[ \t]*\[\[?[^\n]+?\]\]?[ \t]*(?:#[^\n]*)?$", text))
    spans = []
    for index, match in enumerate(headers):
        parts = match.group(0).strip().strip("[]").split(".")
        if len(parts) >= 2 and parts[0] == "mcp_servers" and parts[1] == definition["name"]:
            spans.append((match.start(), headers[index + 1].start() if index + 1 < len(headers) else len(text)))
    for start, end in reversed(spans):
        kept = "".join(line for line in text[start:end].splitlines(keepends=True)
                       if not line.strip() or line.lstrip().startswith("#"))
        text = text[:start] + kept + text[end:]
    updated = (text.rstrip() + "\n\n" if text.strip() else "") + _codex_block(definition["name"], entry)
    parsed = tomllib.loads(updated)
    if parsed.get("mcp_servers", {}).get(definition["name"]) != entry:
        raise HostError("codex TOML layout changed unexpectedly")
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_config_write(target, updated.encode())


def _json_patch_entry(target, name, updates):
    target = Path(target)
    raw, data = _cached_native(target, None)
    servers = data.setdefault("mcpServers", {})
    entry = servers.setdefault(name, {}) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        raise HostError(f"invalid MCP entry: {target}")
    entry.update(updates)
    if raw is None:
        raise HostError(f"unsupported configuration format: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_config_write(target, _jsonc_edit(raw, data).encode())


def _opencode_data(target, cache=None):
    return _cached_native(target, cache)[1]


def _jsonc_replace_server(target, name, entry):
    """Replace one exact Office-owned OpenCode server object, not the file."""
    target = Path(target)
    raw, data = _cached_native(target, None)
    present, _, malformed = _opencode_entry(data, name)
    if not present or malformed:
        raise HostError(f"cannot uniquely locate OpenCode server {name}")
    if name in data["mcp"]:
        data["mcp"][name] = {**{key: value for key, value in entry.items() if key != "disabled"},
                             "enabled": not entry.get("disabled", False)}
    else:
        data["mcp"]["servers"][name] = entry
    _atomic_config_write(target, _jsonc_edit(raw, data).encode())


def _dsh_patch_entry(target, name, updates):
    """Add one server where DSH's settings page keeps them, or change fields of it; the rest of the file stays as it is."""
    text = _dsh_text(target)
    manager, _ = _dsh_manager(text)
    if manager is None:
        text = re.sub(r"(?m)^\[\s*\].*$", "", text)  # DSH ships this file as an empty list, which nothing can follow.
        text += ("\n" if text and not text.endswith("\n") else "") + "- id: mcp-manager\n  config:\n    servers:\n"
        manager, _ = _dsh_manager(text)
    before = _object(_object(manager.value["config"]).get("servers"))
    old = before.get(name)  # A name with nothing after it is a server still to be written.
    for keys, value in [([name], updates)] if old is None else [([name, key], value) for key, value in updates.items()]:
        text = yaml_nodes.put(text, _dsh_manager(text)[0], ["config", "servers", *keys], value)
    if _dsh_manager(text)[0].value["config"]["servers"] != {**before, name: {**(old or {}), **updates}}:
        raise HostError("DSH configuration layout changed unexpectedly")
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_config_write(target, text.encode())


def _add_args(host, definition, workspace):
    name = definition["name"]
    if host == "codex":
        args = ["mcp", "add", name]
        if definition["transport"] == "streamable-http":
            args += ["--url", definition["url"]]
            bearer = projection(host, definition).get("bearer_token_env_var")
            if bearer:
                args += ["--bearer-token-env-var", bearer]
        else:
            projection(host, definition)
            args += ["--", definition["command"], *definition["args"]]
        return args
    args = {
        "claude": ["mcp", "add", "--scope", "project" if workspace is not None else "user", name],
        "pi": ["mcp", "add", name, *(["-l"] if workspace is not None else [])],
        "opencode": ["mcp", "add", *(["--global"] if workspace is None else []), name],
    }[host]
    if definition["transport"] == "streamable-http":
        args += (["--transport", "http", definition["url"]] if host == "claude"
                 else ["--url", definition["url"]])
    else:
        if host == "pi" and definition.get("cwd"):
            args += ["--cwd", definition["cwd"]]
        args += ["--", definition["command"], *definition["args"]]
    return args


def _read_json_object(target, cache=None):
    return _cached_native(target, cache)[1]


def _config_without_server(host, raw, name):
    """Parse the exact bytes to be journaled, removing only the affected entry."""
    text = raw.decode("utf-8") if raw else ""
    if host == "codex":
        config = tomllib.loads(text)
    else:
        config = json.loads((_jsonc_mask(text) if host == "opencode" else text) or "{}")
    if host == "opencode":
        _, entry, malformed = _opencode_entry(config, name)
        if malformed:
            raise ValueError("ambiguous native MCP entry")
        mcp = config.get("mcp", {})
        servers = mcp.get("servers", {})
        mcp.pop(name, None)
        servers.pop(name, None)
        if not servers:
            mcp.pop("servers", None)
        if not mcp:
            config.pop("mcp", None)
    else:
        key = SERVERS_KEY[host]
        servers = config.get(key, {})
        entry = servers.pop(name, None)
        if not servers:
            config.pop(key, None)
    return config, entry


def _run_config_command(host, args, definition, workspace, *, adding):
    observer = native_resources._resource_write.get()
    if observer is not None:
        target = path(host, workspace)
        before = native_resources._config_bytes(target)
    _run(host, args, workspace, redact=_literal_values(definition))
    if observer is None:
        return
    after = native_resources._config_bytes(target)
    if before == after:
        return
    try:
        name = definition["name"]
        initial, previous = _config_without_server(host, before, name)
        current, entry = _config_without_server(host, after, name)
        if host == "claude" and workspace is None:
            # The CLI can initialize these defaults in a previously uninitialized profile.
            for key in ("firstStartTime", "firstStartVersion", "machineID", "userID", "migrationVersion",
                        "opusProMigrationComplete", "seenNotifications", "hasResetAutoModeOptInForDefaultOffer"):
                if key not in initial:
                    current.pop(key, None)
        if initial != current:
            return
        if adding:
            expected = projection(host, definition, True)
            for key in ("env", "env_vars", "environment", "headers", "http_headers"):
                expected.pop(key, None)  # These are patched after the command.
            if host != "pi":
                expected.pop("cwd", None)
            if not expected.get("args"):
                expected.pop("args", None)
            if isinstance(entry, dict) and entry.get("args") == []:
                entry.pop("args")
            matches = _claude_matches if host == "claude" else _same
            verified = previous is None and isinstance(entry, dict) and matches(entry, expected)
        else:
            verified = previous is not None and entry is None
        if verified:
            observer.observe(target, before, after)
    except (AttributeError, TypeError, ValueError):
        return  # A failed proof leaves rollback conservative.


def _claude_preserve(target, before, name, adding):
    """Keep unrelated Claude keys that its native CLI sanitizes away."""
    after = _read_json_object(target)
    merged = {**before, **after}
    old_servers = before.get("mcpServers") if isinstance(before.get("mcpServers"), dict) else {}
    new_servers = after.get("mcpServers") if isinstance(after.get("mcpServers"), dict) else {}
    if adding:
        servers = {**old_servers, **new_servers}
    else:
        servers = {key: value for key, value in old_servers.items() if key != name}
        servers.update(new_servers)
    if servers or "mcpServers" in merged:
        merged["mcpServers"] = servers
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_config_write(target, (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode())


def add(host, definition, workspace=None, *, force=False):
    """Create one entry through the host's native MCP command."""
    if host in ("agy", "dsh"):
        _write_own(host, definition, workspace, new=True)
        return
    if host == "opencode":
        state = _opencode_state(definition, workspace)
        if force and (definition["enabled"] or not state.force_add):
            raise HostError("opencode forced add is not authorized")
        if (state.exists or state.conflict) and not (force and state.force_add):
            raise HostError(state.conflict or f"opencode already has {definition['name']}")
    before = _read_json_object(path(host, workspace)) if host == "claude" else None
    native_workspace = workspace
    if host == "opencode" and force:
        native_workspace = _workspace(workspace) / ".opencode"
        validate_path(native_workspace, workspace)
        native_workspace.mkdir(parents=True, exist_ok=True)
    _run_config_command(host, _add_args(host, definition, workspace), definition, native_workspace, adding=True)
    if host == "claude":
        _claude_preserve(path(host, workspace), before, definition["name"], True)
    if host == "codex":
        _codex_patch(definition, workspace)
        return
    updates = {}
    if definition["transport"] == "stdio":
        updates["env"] = dict(definition["env"])
        if definition.get("cwd"):
            updates["cwd"] = definition["cwd"]
    elif definition["headers"]:
        updates["headers"] = dict(definition["headers"])
    if updates and host != "opencode":
        _json_patch_entry(path(host, workspace), definition["name"], updates)
    if host == "pi":
        native_resources.Control(path(host, workspace), _root(host, workspace), "pi", definition["name"]).write(definition["enabled"])
    elif host == "opencode":
        _jsonc_replace_server(path(host, native_workspace), definition["name"], projection("opencode", definition))


def remove(host, definition, workspace=None):
    """Only Claude turns an entry off by removing it; every other host keeps the entry and flips a flag."""
    if host != "claude":
        raise HostError(f"{host} has no native MCP remove command")
    name = definition["name"]
    target = path(host, workspace)
    before = _read_json_object(target)
    _run_config_command(host, ["mcp", "remove", "--scope", "project" if workspace is not None else "user", name],
                        definition, workspace, adding=False)
    _claude_preserve(target, before, name, False)


def _write_own(host, definition, workspace, *, new):
    """Antigravity and DSH have no command for this, so Office edits their file itself."""
    name, target = definition["name"], path(host, workspace)
    entry, expected = _servers(host, target).get(name), projection(host, definition)
    if new:
        if entry is not None:
            raise HostError(f"{host} already has an entry named {name}")
    elif not isinstance(entry, dict):
        raise HostError(f"{host} has no entry named {name}")
    elif not _enabled_state(entry, host, definition, target).matches:
        raise HostError(f"conflict: {host} MCP entry changed")
    else:
        flag = "disabled" if host == "agy" else "enabled"
        expected = {flag: expected[flag]}
    (_json_patch_entry if host == "agy" else _dsh_patch_entry)(target, name, expected)


def set_enabled(host, definition, enabled, workspace=None, *, force=False):
    """Toggle one already-owned entry using the host's native control plane."""
    if host in ("agy", "dsh"):
        _write_own(host, {**definition, "enabled": enabled}, workspace, new=False)
    elif host == "claude":
        if workspace is None:
            (add if enabled else remove)(host, definition, workspace)
        else:
            _set_claude_project(definition["name"], workspace, enabled)
    elif host == "opencode":
        state = _opencode_state(definition, workspace)
        if force:
            if not state.exists or not state.matches or not state.force_toggle or state.conflict:
                raise HostError(state.conflict or "opencode forced toggle is not authorized")
        elif not state.exists or not state.can_toggle or state.conflict:
            raise HostError(state.conflict or "opencode server is not safely toggleable")
        source = Path(state.source)
        validate_path(source, workspace)
        if force or workspace is None:
            _jsonc_replace_server(source, definition["name"], projection("opencode", definition, enabled))
        else:
            entry = _opencode_entry(_opencode_data(source), definition["name"])[1] or {}
            if enabled and entry.get("disabled") is True:
                _jsonc_replace_server(source, definition["name"], projection("opencode", definition, enabled))
            native_resources.Control(source, source.parent, "oc-mcp", definition["name"]).write(enabled)
    elif host in ("codex", "pi"):
        target = path(host, workspace)
        root = _root(host, workspace)
        native_resources.Control(target, root, host, definition["name"]).write(enabled)
    else:
        raise HostError(f"unsupported native toggle: {host}")


def writable(target):
    if not target:
        return False
    target = Path(target)
    current = target if target.exists() else target.parent
    while not current.exists() and current != current.parent:
        current = current.parent
    return os.access(current, os.W_OK)
