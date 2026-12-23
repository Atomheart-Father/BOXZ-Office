"""Explicit local MCP scan: read host-native definitions and register portable ones.

Scanning is user-triggered only (``resource.mcp_scan``): no polling, no JSON import,
no model context. It reads host files through ``mcp_native.scan_entries`` and evaluates
effective enablement/policy through ``mcp_native.read`` so scan and managed apply
interpret the exact same configuration facts.
"""
from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from urllib.parse import urlsplit

from lib import host_discovery, managed_mcp, mcp_native

# One adapter catalog: the shared installed-host discovery owns the host list.
KINDS = host_discovery.HOSTS
OFFICE_ENTRY = re.compile(r"(?i)office-mcp-server|office_dsh|office11/.*/ext/office")


def _loopback(url):
    try:
        host = urlsplit(url).hostname
        if host == "localhost":
            return True
        return ipaddress.ip_address(host).is_loopback
    except (ValueError, TypeError):
        return False


def _definition(name, entry):
    """Portable definition or ``(None, skip_reason)``."""
    if not isinstance(name, str) or not managed_mcp.NAME.fullmatch(name):
        return None, "invalid"
    command = entry.get("command")
    args = entry.get("args") if isinstance(entry.get("args"), list) else []
    if isinstance(command, list) and command:
        command, *head = command
        args = [*head, *args]
    if not all(isinstance(arg, str) for arg in args):
        return None, "invalid"
    text = " ".join([str(command or ""), *args])
    if OFFICE_ENTRY.search(text) or name.lower() in ("office", "office-mcp"):
        return None, "office"
    headers = entry.get("headers") or entry.get("http_headers") or {}
    env = entry.get("env") or entry.get("environment") or {}
    url = entry.get("url") or entry.get("serverUrl")
    stdio = isinstance(command, str) and command and "://" not in command
    if stdio and managed_mcp.bare_launcher(command, args):
        return None, "invalid"
    if (entry.get("bearer_token_env_var") or entry.get("env_vars") or not managed_mcp.scan_is_portable(
            command=command if isinstance(command, str) else "", args=args, env=env, headers=headers,
            url=url if not stdio and isinstance(url, str) else "")):
        return None, "credentials"
    enabled = entry.get("disabled") is not True and entry.get("enabled") is not False
    if stdio:
        raw = {"name": name, "transport": "stdio", "enabled": enabled, "command": command,
               "args": args,
               "env": {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}}
        if isinstance(entry.get("cwd"), str) and entry["cwd"]:
            raw["cwd"] = entry["cwd"]
        try:
            return managed_mcp._normalize(raw, name), None
        except ValueError:
            return None, "invalid"
    if isinstance(url, str) and url:
        if not _loopback(url):
            return None, "external"
        raw = {"name": name, "transport": "streamable-http", "enabled": enabled,
               "url": url, "headers": {}}
        try:
            return managed_mcp._normalize(raw, name), None
        except ValueError:
            return None, "invalid"
    return None, "plugin"


def _collect(workspace, cache):
    """Collect normalized per-host candidates using ``mcp_native.scan_entries``."""
    found, skipped = [], []
    for host in KINDS:
        entries, misses = mcp_native.scan_entries(host, workspace, cache=cache)
        skipped.extend(misses)
        for name, entry, source in entries:
            definition, reason = _definition(name, entry)
            if definition is None:
                skipped.append({"name": name, "host": host, "reason": reason, "source": source})
                continue
            if workspace is None and managed_mcp._host_relative_launch(definition):
                skipped.append({"name": name, "host": host, "reason": "host-relative-launch", "source": source})
                continue
            found.append((name, definition, host, source))
    return found, skipped


def _register(office_home, definition, *, workspace=None):
    try:
        return managed_mcp.register_scanned(office_home, definition, workspace=workspace)
    except managed_mcp.ConflictError:
        return "conflict"


def _source_list(pairs):
    seen, out = set(), []
    for host, source in pairs:
        key = (host, source)
        if key not in seen:
            seen.add(key)
            out.append({"host": host, "source": source})
    return out


def _conflict_item(name, reason, scope, sources):
    # Only safe location metadata (never credentials, env, headers, or command arguments).
    return {"name": name, "reason": reason,
            "scope": "global" if scope is None else "project",
            "sources": _source_list(sources)}


def _effective_global_enabled(definition, hosts, cache):
    """Deterministic, order-independent global master state from native ``mcp_native.read``."""
    states = [mcp_native.read(host, definition, None, cache=cache) for host in sorted(hosts)]
    if any(state.enabled is True for state in states):
        return True
    if any(state.enabled is False for state in states):
        return False
    return definition["enabled"]


def _project_opt_out(definition, scope, hosts, cache):
    """True iff any installed host has an effective project-scope disable (not inherited from global)."""
    for host in hosts:
        proj_state = mcp_native.read(host, definition, scope, cache=cache)
        if not proj_state.supported or proj_state.conflict or proj_state.enabled is not False:
            continue
        global_state = mcp_native.read(host, definition, None, cache=cache)
        connection = proj_state if proj_state.exists else global_state
        if global_state.enabled is not False and (not connection.exists or connection.matches):
            return True
    return False


def scan(office_home, *, workspace=None, workspaces=(), cache=None, pending=None):
    """Scan global (plus every registered workspace) or one project workspace."""
    registered = matched = 0
    skipped, names, conflict_items = [], [], []
    scopes = [(None, None)] if workspace is None else [(workspace, Path(workspace).resolve())]
    if workspace is None:
        scopes += [(root, Path(root).resolve()) for root in workspaces]
    cache = {} if cache is None else cache
    installed_hosts = [host for host, binary in host_discovery.installed().items() if binary is not None]
    global_seen, scoped_seen = {}, {}
    for scope, root in scopes:
        found, misses = _collect(scope, cache)
        skipped.extend(misses)
        for name, definition, host, source in found:
            key = (name,) if scope is None else (name, str(root))
            bucket = global_seen if scope is None else scoped_seen
            record = bucket.get(key)
            if record is None:
                bucket[key] = {
                    "definition": definition,
                    "hosts": {host},
                    "sources": [(host, source)],
                }
            else:
                record["hosts"].add(host)
                record["sources"].append((host, source))
                if record["definition"] is not None and not managed_mcp._same_connection(record["definition"], definition):
                    record["definition"] = None
    for (name,), record in sorted(global_seen.items()):
        definition = record["definition"]
        if definition is None:
            conflict_items.append(_conflict_item(name, "host_conflict", None, record["sources"]))
            continue
        definition = {**definition, "enabled": _effective_global_enabled(definition, record["hosts"], cache)}
        outcome = _register(office_home, definition)
        if outcome == "registered":
            registered += 1
            names.append(name)
        elif outcome == "matched":
            matched += 1
        else:
            conflict_items.append(_conflict_item(name, "registered_conflict", None, record["sources"]))
    global_definitions = managed_mcp._load(office_home)
    conflicted_scoped = set()
    for (name, scope), record in sorted(scoped_seen.items()):
        definition = record["definition"]
        if definition is None:
            conflicted_scoped.add((name, scope))
            conflict_items.append(_conflict_item(name, "host_conflict", scope, record["sources"]))
            continue
        global_definition = global_definitions.get(name)
        if global_definition is not None:
            if managed_mcp._same_connection(global_definition, definition):
                matched += 1
            else:
                conflicted_scoped.add((name, scope))
                conflict_items.append(_conflict_item(name, "global_conflict", scope, record["sources"]))
            continue
        # Project-only definition: any host disabling it in this project keeps initial state disabled.
        proj_disabled = any(
            mcp_native.read(host, definition, scope, cache=cache).enabled is False
            for host in sorted(record["hosts"])
        )
        definition = {**definition, "enabled": not proj_disabled}
        outcome = _register(office_home, definition, workspace=scope)
        if outcome == "registered":
            registered += 1
            names.append(name)
        elif outcome == "matched":
            matched += 1
        else:
            conflicted_scoped.add((name, scope))
            conflict_items.append(_conflict_item(name, "registered_conflict", scope, record["sources"]))
    # Preserve genuine native project opt-outs for currently enabled global definitions only.
    # When the global master switch is already off, project disables may be Office's own
    # global-off projection and must never be frozen into a permanent project opt-out.
    project_scopes = [str(root) for scope, root in scopes if scope is not None]
    pending = pending or {}
    for scope in project_scopes:
        for name, global_definition in sorted(global_definitions.items()):
            if not global_definition["enabled"] or (name, scope) in conflicted_scoped:
                continue
            unsettled = pending.get(managed_mcp._shared_id(name), ())
            if None in unsettled or scope in unsettled:
                continue
            if _project_opt_out(global_definition, scope, installed_hosts, cache):
                managed_mcp.record_scanned_project_disable(office_home, scope, name)
    return {"registered": registered, "matched": matched, "conflicts": len(conflict_items),
            "conflict_items": conflict_items,
            "skipped": len(skipped), "names": names,
            "skipped_reasons": _reason_counts(skipped),
            "skipped_items": skipped}


def _reason_counts(skipped):
    counts = {}
    for item in skipped:
        counts[item["reason"]] = counts.get(item["reason"], 0) + 1
    return counts
