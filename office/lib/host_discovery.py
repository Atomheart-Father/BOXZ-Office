"""One installed-host discovery shared by MCP scan, resource inventory and installers.

A host is installed only when its executable is present. Leftover configuration
for a host whose executable is gone is not treated as installed; callers keep the
config read-only and out of new discovery.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from urllib.parse import quote

HOSTS = ("codex", "claude", "pi", "opencode", "dsh", "agy")
#: Any other agent joins with `office-cli join` under a name it gives itself, such as qoder-3f2a9c1d.
OTHER = re.compile(r"([a-z][a-z0-9-]{0,30})-([0-9a-f]{8})")


def checks_own_mail(session_ref):
    """Whether this session joined with `office-cli join`: Office has no way into it, so nothing wakes it."""
    return re.fullmatch(r"[0-9a-f]{8}", session_ref or "") is not None


def is_issued(actor, binding_id, session_ref):
    """Whether this is the personal identity Office gave that session. One that joined with `office-cli join`
    goes by the name it was told, so people can write to it and assign it Work by that name."""
    if checks_own_mail(session_ref):
        return actor == binding_id
    return re.fullmatch(r"employee-[0-9a-f]{32}", actor or "") is not None


#: The address a desktop app gives each of its sessions, for opening one from outside.
LINKS = {
    "claude": "claude://claude.ai/epitaxy/{}",
    "codex": "codex://threads/{}",
    "opencode": "opencode://session/{}",
}


def session_link(host, session_ref, native_id=None):
    """The address that opens this session in its desktop app, or None. Claude Desktop goes by an ID of its own,
    which the session reports when it loads Office."""
    ref = native_id if host == "claude" else session_ref
    return LINKS[host].format(quote(ref, safe="")) if host in LINKS and ref else None


DEFAULT_BINARIES = {
    "dsh": "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh",
    "codex": "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "claude": str(Path.home() / ".local/bin/claude"),
    "pi": "/opt/homebrew/bin/pi",
    "opencode": "/Applications/OpenCode.app/Contents/Resources/opencode-cli",
    "agy": str(Path.home() / ".local/bin/agy"),
}


def _usable(value):
    return bool(value) and Path(value).is_file() and os.access(value, os.X_OK)


def binary(host):
    """Executable proving a host is installed, or None."""
    explicit = os.environ.get("OFFICE_%s_BIN" % host.upper())
    if explicit:
        return explicit if _usable(explicit) else None
    found = shutil.which(host)
    if _usable(found):
        return found
    default = DEFAULT_BINARIES.get(host)
    if _usable(default):
        return default
    if host == "codex" and default:
        for candidate in sorted(Path("/Applications").glob(
            "ChatGPT.app/Contents/Resources/codex-cli/*/Contents/MacOS/codex"
        )):
            if _usable(candidate):
                return str(candidate)
    return None


def installed():
    """``{host: executable-or-None}`` for the six known hosts."""
    return {host: binary(host) for host in HOSTS}
