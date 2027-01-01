"""Take Office out of every tool it was connected to. Letters, Work and files stay in the Office home."""
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import tempfile
import tomllib
from pathlib import Path

from lib import mcp_native
from lib.managed_skills import MANIFEST, SHARED_TOOLS
from storage import _atomic_config_write

SERVER = "/ext/office-mcp-server.mjs"


def read_json(path, parse=json.loads):
    """A settings file as its tool reads it. Empty counts as not set up. The error names the file and the line."""
    try:
        raw = path.read_text(encoding="utf-8") if path.exists() else ""
        data = parse(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise ValueError("it does not hold an object")
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Office cannot read {path}: {exc}") from exc
    return data


def read_jsonc(path):
    """OpenCode and Antigravity take comments in their settings. Claude Code does not."""
    return read_json(path, lambda raw: json.loads(mcp_native._jsonc_mask(raw)))


def _dump(data):
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n" if data else None


def _runs_server(entry):
    return isinstance(entry, dict) and any(str(arg).endswith(SERVER) for arg in entry.get("args") or ())


def _without_hooks(data, ours):
    """Drop Office's own hooks, and only the groups and events that held nothing else."""
    hooks = {}
    for event, groups in (data.get("hooks") or {}).items():
        kept = []
        for group in groups:
            left = [hook for hook in group.get("hooks") or () if not ours(hook)]
            if left or not group.get("hooks"):
                kept.append({**group, "hooks": left} if "hooks" in group else group)
        if kept or not groups:
            hooks[event] = kept
    rest = {key: value for key, value in data.items() if key != "hooks"}
    return {**rest, "hooks": hooks} if hooks else rest


def _claude(folder):
    settings, plugin = folder / "settings.json", folder / "office-plugin"
    data = read_json(settings)
    if data:
        cleaned = _without_hooks(data, lambda hook: any(
            str(arg).endswith("/office/ext/office_claude_hook.mjs") for arg in hook.get("args") or ()))
        env = dict(cleaned.get("env") or {})
        env.pop("POSTOFFICE_HOME", None)
        dirs = [item for item in env.pop("CLAUDE_CODE_PLUGIN_DIRS", "").split(os.pathsep) if item and item != str(plugin)]
        if dirs:
            env["CLAUDE_CODE_PLUGIN_DIRS"] = os.pathsep.join(dirs)
        cleaned = {key: value for key, value in {**cleaned, "env": env}.items() if key != "env" or env}
        if cleaned != data:
            yield settings, _dump(cleaned)
    for name in (".mcp.json", ".claude-plugin/plugin.json"):
        if (plugin / name).exists():
            yield plugin / name, None


def _codex(folder):
    config, hooks = folder / "config.toml", folder / "hooks.json"
    data = read_json(config, tomllib.loads)
    text = config.read_text(encoding="utf-8") if config.exists() else ""
    if _runs_server(data.get("mcp_servers", {}).get("office")):
        kept, ours = [], False
        for line in text.splitlines(keepends=True):
            if re.match(r"\s*\[", line):
                ours = re.match(r"\s*\[\s*mcp_servers\s*\.\s*[\"']?office[\"']?\s*[.\]]", line) is not None
            if not ours:
                kept.append(line)
        cleaned = "".join(kept)
        del data["mcp_servers"]["office"]
        if not data["mcp_servers"]:
            del data["mcp_servers"]
        if tomllib.loads(cleaned) != data:
            raise RuntimeError(f"Could not take only the office entry out of {config}. Remove [mcp_servers.office] by hand, then run this again.")
        yield config, cleaned
    data = read_json(hooks)
    cleaned = _without_hooks(data, lambda hook: "/office/ext/office_codex_delivery.mjs" in str(hook.get("command")))
    if cleaned != data:
        yield hooks, _dump(cleaned)


def _pi(folder):
    entry = folder / "extensions/office-tools.ts"
    if entry.exists() and "/ext/native_pi_bootstrap.ts" in entry.read_text(encoding="utf-8"):
        yield entry, None


def _opencode(folder):
    entry = folder / "plugins/office-postoffice/index.ts"
    if entry.exists() and "/office/opencode/postoffice.ts" in entry.read_text(encoding="utf-8"):
        yield entry, None


def _agy(config):
    data = read_jsonc(config)
    if _runs_server((data.get("mcpServers") or {}).get("office")):
        del data["mcpServers"]["office"]
        yield config, mcp_native._jsonc_edit(config.read_text(encoding="utf-8"), data)


def _dsh(patch, take_out):
    text = patch.read_text(encoding="utf-8") if patch.exists() else ""
    lines, found = take_out(text)
    if found is None:
        return
    at = found[0]
    if at and lines[at - 1].strip() == "- insert:":         # the list Office added for its own entry
        depth = len(lines[at - 1]) - len(lines[at - 1].lstrip())
        if at == len(lines) or len(lines[at]) - len(lines[at].lstrip()) <= depth:
            del lines[at - 1]
    cleaned = "\n".join(lines).rstrip() + "\n"
    if not any(line.strip() and not line.strip().startswith("#") for line in lines):
        cleaned = cleaned.lstrip("\n") + "[]\n"
    yield patch, cleaned


def _keep_skills(home):
    """A shared Skill can live inside the Office home. Put the real folder where its link was."""
    manifest = home / "shared-resources" / MANIFEST
    data = read_json(manifest)
    for scope in (data.get("links") or {}).values():
        for links in scope.values():
            for name in [name for name in links if Path(name).is_symlink()]:
                link = Path(name)
                source = link.resolve()
                if not source.is_relative_to(home) or not source.is_dir():
                    continue
                if link.name == SHARED_TOOLS:          # Lists tools that only Office can run.
                    link.unlink()
                    del links[name]
                    continue
                staged = Path(tempfile.mkdtemp(prefix=".office-skill-", dir=link.parent))
                try:
                    shutil.copytree(source, staged / "skill", symlinks=True)
                    link.unlink()
                    (staged / "skill").rename(link)
                finally:
                    shutil.rmtree(staged, ignore_errors=True)
                del links[name]
    if data:
        _atomic_config_write(manifest, _dump(data).encode())


def _quit_app(app):
    listing = subprocess.run(["/bin/ps", "-axo", "pid=,comm="], capture_output=True, text=True).stdout
    for line in listing.splitlines():
        pid, _, command = line.strip().partition(" ")
        if command.strip().startswith(str(app) + "/"):
            try:
                os.kill(int(pid), signal.SIGTERM)
            except ProcessLookupError:
                pass


def uninstall(home, stop_service, dsh_take_out, check_path):
    """Plan every edit first, so a file Office cannot read stops the run before anything changes."""
    user, app = Path.home(), home / "BOXZ OFFICE.app"
    launch = user / "Library/LaunchAgents/com.agent-postoffice.officed.plist"
    service = plistlib.loads(launch.read_bytes()).get("EnvironmentVariables", {}) if launch.exists() else {}
    if service.get("POSTOFFICE_HOME") and Path(service["POSTOFFICE_HOME"]).resolve() != home:
        raise RuntimeError(f"Office on this Mac uses {service['POSTOFFICE_HOME']}. Run this again with --home {service['POSTOFFICE_HOME']}")
    if not launch.exists() and not (home / "runtime").is_symlink():
        raise RuntimeError(f"Office is not installed in {home}")
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "XDG_CONFIG_HOME", "DSH_HOME", "DSH_PROFILE"):
        if service.get(key):
            os.environ.setdefault(key, service[key])
    folder = lambda key, default: Path(os.environ.get(key) or user / default).expanduser().resolve()
    # Office writes to the profile in use at the time, so an earlier one may still hold an entry.
    patches = sorted({patch.resolve() for root in (folder("DSH_HOME", ".dsh"), user / ".dsh")
                      for patch in root.glob("profiles/*/cordis.patch.yml")})
    edits = [*_claude(folder("CLAUDE_CONFIG_DIR", ".claude")), *_codex(folder("CODEX_HOME", ".codex")),
             *_pi(folder("PI_CODING_AGENT_DIR", ".pi/agent")), *_opencode(folder("XDG_CONFIG_HOME", ".config") / "opencode"),
             *_agy(mcp_native.path("agy")),
             *(edit for patch in patches for edit in _dsh(patch, dsh_take_out))]
    commands = [path for path in (user / ".local/bin/office-cli", user / ".local/bin/office-agy")
                if path.is_symlink() and Path(os.readlink(path)).is_relative_to(home / "runtime")]
    releases = user / ".local/share/boxz-office/releases"
    for path in [*(path for path, _ in edits), *commands, launch, home, releases]:
        check_path(path)
    before = {path: path.read_bytes() for path, _ in edits}

    backups = home / "backups"
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="uninstall-", dir=backups))
    for path, content in before.items():
        saved = backup / path.relative_to(path.anchor)
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(content)

    stop_service()
    for path, content in edits:
        if path.read_bytes() != before[path]:
            raise RuntimeError(f"{path} changed while Office was being removed. Run this again.")
        if content is None:
            path.unlink()
        else:
            _atomic_config_write(path.resolve(), content.encode())
    for path in (folder("CLAUDE_CONFIG_DIR", ".claude") / "office-plugin/.claude-plugin",
                 folder("CLAUDE_CONFIG_DIR", ".claude") / "office-plugin",
                 folder("XDG_CONFIG_HOME", ".config") / "opencode/plugins/office-postoffice"):
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    _keep_skills(home)
    for path in commands:
        path.unlink()
    launch.unlink(missing_ok=True)
    (home / "runtime").unlink(missing_ok=True)      # last: until here, running this again finishes the job
    shutil.rmtree(home / "sock", ignore_errors=True)
    shutil.rmtree(releases, ignore_errors=True)
    shutil.rmtree(app, ignore_errors=True)
    _quit_app(app)
    return backup, service.get("OFFICE_OPENCODE_WORKSPACE")
