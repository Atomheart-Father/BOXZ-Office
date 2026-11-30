"""One installed-host discovery shared by MCP scan, resource inventory and installers.

A host is installed only when its executable is present. Leftover configuration
for a host whose executable is gone is not treated as installed; callers keep the
config read-only and out of new discovery.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

HOSTS = ("codex", "claude", "pi", "opencode", "dsh", "agy")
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
