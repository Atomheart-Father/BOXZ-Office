#!/usr/bin/env python3
"""Install one staged BOXZ OFFICE release for the current macOS user."""
import argparse
import fcntl
import hashlib
import stat
import json
import os
import plistlib
import re
import signal
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage import StorageError, _atomic_config_write, prune_backups
from lib import mcp_native
from lib.backups import before_upgrade
from tools import uninstall_release
from tools.uninstall_release import read_json, read_jsonc


_INSTALL_LOCK_FD = None
COMMAND_TIMEOUT = 60.0
CODEX_UPGRADE_TIMEOUT = 30.0
STOP_TIMEOUT = 15.0
READY_STEP_TIMEOUT = 5.0
READY_TOTAL_TIMEOUT = 20.0
TERMINATE_GRACE = 1.0
SOCKET_PATH_LIMIT = 103          # bytes, on macOS
TOOLS = {"codex": "Codex", "claude": "Claude Code", "pi": "Pi", "opencode": "OpenCode", "agy": "Antigravity", "dsh": "DeepSeek Harness"}


def _lock_inheritance():
    return {"pass_fds": (_INSTALL_LOCK_FD,)} if _INSTALL_LOCK_FD is not None else {}


def _signal_process(process, sig, *, kill_group=False):
    if kill_group:
        try:
            os.killpg(process.pid, sig)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    try:
        process.send_signal(sig)
    except ProcessLookupError:
        pass


def _terminate_process(process, *, kill_group=False, timed_out=False):
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    if timed_out or process.poll() is None:
        _signal_process(process, signal.SIGTERM, kill_group=kill_group)
        try:
            process.wait(timeout=TERMINATE_GRACE)
        except subprocess.TimeoutExpired:
            _signal_process(process, signal.SIGKILL, kill_group=kill_group)
            process.wait(timeout=5)
        if timed_out and kill_group:
            _signal_process(process, signal.SIGKILL, kill_group=True)


def _run_bounded(args, *, timeout=None, check=False, capture_output=False, text=False, env=None):
    limit = COMMAND_TIMEOUT if timeout is None else timeout
    stdout_pipe = subprocess.PIPE if capture_output else None
    stderr_pipe = subprocess.PIPE if capture_output else None
    process = subprocess.Popen(
        args, stdout=stdout_pipe, stderr=stderr_pipe, text=text, env=env,
        start_new_session=True, **_lock_inheritance(),
    )
    try:
        stdout, stderr = process.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        _terminate_process(process, kill_group=True, timed_out=True)
        raise
    except BaseException:
        _terminate_process(process, kill_group=True)
        raise
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, args, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def run(*args, **kw):
    return _run_bounded(args, check=True, **kw)


def install_codex(codex, node, runtime, home, env=None):
    args = [str(runtime / "ext/office-mcp-server.mjs"), "--codex-native", "--home", str(home)]
    old = subprocess.run([codex, "mcp", "get", "office", "--json"], capture_output=True, text=True,
                         env=env, timeout=COMMAND_TIMEOUT, **_lock_inheritance())
    if old.returncode:
        run(codex, "mcp", "add", "office", "--", node, *args, env=env)
    else:
        fields = {"command": node, "args": args}
        transport = json.loads(old.stdout)["transport"]
        edits = [{"keyPath": f"mcp_servers.office.{key}", "value": value, "mergeStrategy": "replace"}
                 for key, value in fields.items() if transport.get(key) != value]
        if edits:
            process = subprocess.Popen(
                [codex, "app-server", "--stdio"], bufsize=0,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
                start_new_session=True, **_lock_inheritance(),
            )
            timed_out = False
            try:
                payload = "".join(
                    json.dumps(dict(id=i, method=method, params=params)) + "\n"
                    for i, method, params in (
                        (1, "initialize", {"clientInfo": {"name": "office-install", "version": "1"}}),
                        (2, "config/batchWrite", {"edits": edits}),
                    )
                ).encode("utf-8")
                try:
                    process.stdin.write(payload)
                    process.stdin.flush()
                except BrokenPipeError:
                    pass
                deadline = time.monotonic() + CODEX_UPGRADE_TIMEOUT
                fd = process.stdout.fileno()
                buf = bytearray()
                while True:
                    while b"\n" in buf:
                        raw_line, _, rest = buf.partition(b"\n")
                        buf = bytearray(rest)
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        reply = json.loads(line)
                        if reply.get("id") == 2:
                            if "result" not in reply:
                                raise RuntimeError(reply["error"]["message"])
                            return
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        raise RuntimeError(f"Codex app-server timed out after {CODEX_UPGRADE_TIMEOUT:g}s")
                    ready, _, _ = select.select([fd], [], [], remaining)
                    if not ready:
                        timed_out = True
                        raise RuntimeError(f"Codex app-server timed out after {CODEX_UPGRADE_TIMEOUT:g}s")
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        tail = buf.decode("utf-8", errors="replace").strip()
                        if tail:
                            reply = json.loads(tail)
                            if reply.get("id") == 2:
                                if "result" not in reply:
                                    raise RuntimeError(reply["error"]["message"])
                                return
                        raise RuntimeError("Codex did not confirm the MCP upgrade")
                    buf.extend(chunk)
            finally:
                _terminate_process(process, kill_group=True, timed_out=timed_out)


DSH_PLUGIN_MARKER = "# office:managed-plugin"


DSH_ENTRY = re.compile(r'^(\s*)-\s*id:\s*["\']?office-dsh["\']?\s*(?:#.*)?$')


def _dsh_take_out(text):
    """Every line but Office's own, and where (line, indent) its first entry stood."""
    lines = [line for line in text.splitlines() if line.strip() != DSH_PLUGIN_MARKER]
    if [line for line in lines if line.strip() and not line.strip().startswith("#")] == ["[]"]:
        lines = []
    kept, first, i = [], None, 0
    while i < len(lines):
        match = DSH_ENTRY.match(lines[i])
        if not match:
            kept.append(lines[i])
            i += 1
            continue
        if first is None:
            first = (len(kept), len(match.group(1)))
        indent = len(match.group(1))
        i += 1
        while i < len(lines) and (not lines[i].strip()
                                  or len(lines[i]) - len(lines[i].lstrip()) > indent):
            i += 1
    return kept, first


def _dsh_managed_plugin(text, runtime, home):
    """Insert or update exactly one marked `office-dsh` entry; keep every other plugin."""
    kept, first = _dsh_take_out(text)

    def block(pad, *, insert):
        head = []
        if insert:
            head.append(pad + "- insert:")
            pad += "    "
        head.append(pad + DSH_PLUGIN_MARKER)
        return [*head, pad + "- id: office-dsh",
                pad + '  name: ' + json.dumps(str(runtime / "ext/office_dsh.mjs")),
                pad + "  config:", pad + "    home: " + json.dumps(str(home))]
    if first is None:
        if kept and kept[-1].strip():
            kept.append("")
        kept.extend(block("", insert=True))
    else:
        at, indent = first
        kept[at:at] = block(" " * indent, insert=False)
    updated = "\n".join(kept).rstrip() + "\n"
    if sum(1 for line in updated.splitlines() if DSH_ENTRY.match(line)) != 1:
        raise RuntimeError("cordis.patch.yml must end with exactly one office-dsh entry")
    return updated


def _agy_settings(path):
    data = read_jsonc(path)
    if not isinstance(data.setdefault("mcpServers", {}), dict):
        raise RuntimeError(f"Office cannot read {path}: mcpServers does not hold an object")
    return data


def install_agy(node, runtime, home, agy_mcp):
    """Point the Office entry at this release and keep everything else in the file."""
    raw = agy_mcp.read_text(encoding="utf-8") if agy_mcp.exists() else ""
    data = _agy_settings(agy_mcp)
    servers = data["mcpServers"]
    current = servers.get("office")
    kept = {k: v for k, v in current.items() if k not in ("url", "serverUrl")} if isinstance(current, dict) else {}
    servers["office"] = {**kept, "command": node, "args": [
        str(runtime / "ext/office-mcp-server.mjs"), "--agy-native", "--home", str(home)]}
    if servers["office"] != current:
        agy_mcp.parent.mkdir(parents=True, exist_ok=True)
        _atomic_config_write(agy_mcp, (mcp_native._jsonc_edit(raw, data).rstrip("\n") + "\n").encode())


def copy(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir() and not src.is_symlink():
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def _sync_tree(root):
    for path in root.rglob('*'):
        if path.is_file() and not path.is_symlink():
            with path.open('rb') as f: os.fsync(f.fileno())
    for path in [*sorted((p for p in root.rglob('*') if p.is_dir() and not p.is_symlink()), key=lambda p: len(p.parts), reverse=True), root]:
        fd = os.open(path, os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)


def _sync_items(items):
    for path in map(Path, items):
        if path.is_dir() and not path.is_symlink():
            _sync_tree(path)
        elif path.is_file() and not path.is_symlink():
            with path.open('rb') as f: os.fsync(f.fileno())
        if path.parent.is_dir():
            fd = os.open(path.parent, os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)


def _config_state(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"Expected a regular configuration file: {path}")
    return [hashlib.sha256(path.read_bytes()).hexdigest(), stat.S_IMODE(mode)]


def _checked_config(path, record):
    if str(path.resolve()) != record["target"]:
        raise ValueError("configuration target changed")
    return _config_state(Path(record["target"]))


def _publish_config(path, source, original, record, save):
    if _config_state(source) is None:
        return
    before = _config_state(original)
    payload = source.read_bytes()
    after = [hashlib.sha256(payload).hexdigest(), before[1] if before else 0o600]
    if after == before:
        return
    if _checked_config(path, record) != before:
        raise RuntimeError(f"Configuration changed during installation: {path}")
    target = Path(record["target"])
    target.parent.mkdir(parents=True, exist_ok=True)
    record["after"] = after
    save()
    if _checked_config(path, record) != before:
        raise RuntimeError(f"Configuration changed during installation: {path}")
    _atomic_config_write(target, payload, exclusive=before is None)


def _stop_service():
    service = f"gui/{os.getuid()}/com.agent-postoffice.officed"
    def launchctl(verb):
        return subprocess.run(["launchctl", verb, service], capture_output=True, timeout=STOP_TIMEOUT,
                              **_lock_inheritance()).returncode
    try:
        if launchctl("bootout") and not launchctl("print"):
            raise RuntimeError("Could not stop the Office service")
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Could not stop the Office service") from exc


def _recover_install(journal):
    if not journal.exists():
        return
    state = json.loads(journal.read_text())
    backup = Path(state['backup'])
    paths = json.loads((backup / 'paths.json').read_text())
    try:
        _stop_service()
    except RuntimeError as exc:
        raise RuntimeError("Office install recovery could not stop the service; files were not restored") from exc

    restored, conflicts = [], []
    shared = state.get("shared")
    for i, name in enumerate(paths):
        path = Path(name)
        original = backup / str(i)
        # Legacy journals have no write attribution for host configuration.
        record = shared.get(name) if shared is not None else (
            None if i in (0, 1, 3, 4) else {"target": str(path.resolve()), "after": None})
        if record is not None:
            try:
                current = _checked_config(path, record)
                before = _config_state(original)
                if current == before:
                    continue
                if current is None or current != record["after"] or _checked_config(path, record) != current:
                    raise ValueError("concurrent or unverified change")
                target = Path(record["target"])
                if before is None:
                    target.unlink()
                else:
                    _atomic_config_write(target, original.read_bytes())
                restored.append(target)
            except (OSError, ValueError) as exc:
                conflicts.append(f"{path}: {exc}")
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
        if original.exists() or original.is_symlink():
            copy(original, path)
        restored.append(path)
    _sync_items(restored)
    shutil.rmtree(backup / "staged", ignore_errors=True)
    journal.unlink()
    fd = os.open(journal.parent, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)
    for conflict in conflicts:
        print(f"Office rollback preserved configuration at {conflict}", file=sys.stderr)


def _write_journal(journal, state):
    tmp = journal.with_name(journal.name + '.tmp')
    with tmp.open('w') as f:
        json.dump(state, f)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, journal)
    fd = os.open(journal.parent, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def _opencode_config(workspace):
    nested = mcp_native.native_resources._oc_config(workspace / ".opencode")
    direct = mcp_native.native_resources._oc_config(workspace)
    target = nested if nested.exists() or nested.is_symlink() else direct
    if target == direct and not (direct.exists() or direct.is_symlink()):
        target = workspace / "opencode.jsonc"
    if target.is_symlink() or target.parent.is_symlink() or target.exists() and not target.is_file():
        raise RuntimeError(f"Expected an ordinary OpenCode project configuration: {target}")
    return target


def _opencode_keep_awake(target, source):
    raw = source.read_text(encoding="utf-8") if source.exists() else ""
    try:
        data = json.loads(mcp_native._jsonc_mask(raw or "{}"))
        updated = mcp_native._jsonc_edit(raw, {**data, "experimental": {**data.get("experimental", {}), "location_idle_timeout": False}})
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Invalid OpenCode project configuration: {target}") from exc
    if updated != raw:
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(updated, encoding="utf-8")


def _lasting(path):
    """fnm gives each shell its own link to Node and puts that link on PATH. The link goes, so follow it."""
    parts = Path(path).parts
    if "fnm_multishells" not in parts[:-1]:
        return path
    at = parts.index("fnm_multishells") + 2
    link = Path(*parts[:at])
    try:
        return str((link.parent / os.readlink(link)).joinpath(*parts[at:]))
    except OSError:
        return path


def _lasting_python():
    """The Python a virtual environment was made from: the environment may be deleted any day."""
    if sys.prefix == sys.base_prefix:
        return sys.executable
    try:
        lines = [line.partition("=") for line in (Path(sys.prefix) / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()]
        made_from = Path(next(value.strip() for key, _, value in lines if key.strip() == "home"), "python%d.%d" % sys.version_info[:2])
        return str(made_from) if os.access(made_from, os.X_OK) else sys._base_executable
    except (OSError, StopIteration):
        return sys._base_executable


def _last_line(log, start):
    """What the service said last, of what it wrote since `start`."""
    with log.open("rb") as f:
        f.seek(start)
        lines = [line.strip() for line in f.read().decode("utf-8", errors="replace").splitlines() if line.strip()]
    return f"The last line of {log}: {lines[-1]}" if lines else f"{log} says nothing about it."


def _install(package, home, journal, opencode_workspace=None):
    user = Path.home()
    label = "com.agent-postoffice.officed"
    app = "BOXZ OFFICE.app"
    source_app = package / "App.noindex" / app
    if not source_app.is_dir():
        source_app = package / app
    run("codesign", "--verify", "--strict", str(source_app))
    launch = user / "Library/LaunchAgents" / f"{label}.plist"
    previous_launch = launch.read_bytes() if launch.exists() else None
    previous = plistlib.loads(previous_launch) if previous_launch is not None else {}
    previous_env = previous.get("EnvironmentVariables", {})
    current_path, previous_path = (
        os.pathsep.join(map(_lasting, filter(None, env.get("PATH", "").split(os.pathsep)))) for env in (os.environ, previous_env))
    node = shutil.which("node", path=os.pathsep.join(filter(None, (previous_path, current_path))))
    if not node:
        raise RuntimeError("Node is required")
    hosts = {}
    host_env = {}
    for host in mcp_native.HOSTS:
        override = os.environ.get(f"OFFICE_{host.upper()}_BIN") or previous_env.get(f"OFFICE_{host.upper()}_BIN")
        binary = mcp_native._binary(host, optional=True, override=override)
        hosts[host] = binary
        if override:
            host_env[f"OFFICE_{host.upper()}_BIN"] = str(Path(binary).absolute())
    codex, claude, pi, opencode, agy, dsh = map(hosts.get, ("codex", "claude", "pi", "opencode", "agy", "dsh"))
    workspace = opencode_workspace or previous_env.get("OFFICE_OPENCODE_WORKSPACE")
    opencode_config = None
    if workspace:
        workspace = Path(workspace).expanduser().resolve()
        host_env["OFFICE_OPENCODE_WORKSPACE"] = str(workspace)
        if opencode and workspace.is_dir():
            opencode_config = _opencode_config(workspace)
        elif opencode_workspace and not workspace.is_dir():
            raise RuntimeError(f"OpenCode workspace does not exist: {workspace}")
    domain = f"gui/{os.getuid()}"
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "XDG_CONFIG_HOME"):
        value = os.environ.get(key) or previous_env.get(key)
        if isinstance(value, str) and value:
            host_env[key] = str(Path(value).expanduser().resolve())
    # DSH is a managed host now. Preserve an existing service's explicit
    # context; a detected DSH also keeps the caller's explicit profile.
    for key in ("DSH_HOME", "DSH_PROFILE"):
        value = (os.environ.get(key) if dsh else None) or previous_env.get(key)
        if isinstance(value, str) and value:
            host_env[key] = str(Path(value).expanduser().resolve()) if key == "DSH_HOME" else value
    dsh_patch = None
    if dsh:
        root = Path(host_env.get("DSH_HOME") or mcp_native.native_resources.dsh_home())
        dsh_patch = root / "profiles" / (host_env.get("DSH_PROFILE") or "desktop") / "cordis.patch.yml"
    install_env = {**os.environ, **host_env}
    codex_dir = Path(host_env.get("CODEX_HOME") or user / ".codex")
    claude_dir = Path(host_env.get("CLAUDE_CONFIG_DIR") or user / ".claude")
    pi_dir = Path(host_env.get("PI_CODING_AGENT_DIR") or user / ".pi/agent")
    oc_dir = Path(host_env.get("XDG_CONFIG_HOME") or user / ".config") / "opencode"
    agy_mcp = mcp_native.path("agy")
    # A tool whose own settings cannot be read is left as it is, and the rest go in.
    skipped = {}
    for host, read, file in (
            ("codex", lambda path: read_json(path, tomllib.loads), codex_dir / "config.toml"),
            ("codex", read_json, codex_dir / "hooks.json"), ("claude", read_json, claude_dir / "settings.json"),
            ("opencode", read_jsonc, opencode_config), ("agy", _agy_settings, agy_mcp)):
        try:
            if hosts[host] and file:
                read(file)
        except RuntimeError as exc:
            skipped.setdefault(host, str(exc))
    codex, claude, opencode, agy = (None if host in skipped else hosts[host] for host in ("codex", "claude", "opencode", "agy"))
    opencode_config = opencode_config if opencode else None
    runtime, cli = home / "runtime/office", user / ".local/bin/office-cli"
    agy_cli = user / ".local/bin/office-agy"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (home / "runtime").exists() and not (home / "runtime").is_symlink():
        raise RuntimeError("Office runtime must be a symbolic link")
    shared_files = [home / "bindings.json", home / "config.json", launch,
                    *([codex_dir / "config.toml", codex_dir / "hooks.json"] if codex else []),
                    *([claude_dir / "settings.json", claude_dir / "office-plugin/.mcp.json",
                       claude_dir / "office-plugin/.claude-plugin/plugin.json"] if claude else []),
                    *([pi_dir / "settings.json", pi_dir / "extensions/office-tools.ts"] if pi else []),
                    *([oc_dir / "plugins/office-postoffice/index.ts"] if opencode else []),
                    *([opencode_config] if opencode_config else []),
                    *([agy_mcp] if agy else []), *([dsh_patch] if dsh_patch else [])]
    if opencode and (oc_dir / "plugins/office-postoffice/index.ts").is_symlink():
        raise RuntimeError("Cannot replace a symlinked OpenCode Office plugin")
    shared = {str(path): {"target": str(path.resolve()), "after": None} for path in shared_files}
    items = [home / "runtime", home / app, cli, *([agy_cli] if agy else []), *map(Path, shared)]
    test_root = os.environ.get("OFFICE_TEST_ROOT")
    if test_root:
        guard = Path(test_root).resolve()
        for target in items:
            if not target.resolve().is_relative_to(guard):
                raise RuntimeError(f"Refusing to modify path outside OFFICE_TEST_ROOT: {target}")
    backups = home / "backups"
    if backups.is_symlink():
        raise RuntimeError("Office backup directory must not be a symbolic link")
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        before_upgrade(home, run)
    except (OSError, ValueError, StorageError, subprocess.SubprocessError) as exc:
        why = (getattr(exc, "stderr", None) or b"").decode(errors="replace").strip() or getattr(exc, "message_en", None) or exc
        print(f"Office could not back up its data before the upgrade, which goes ahead: {why}", file=sys.stderr)
    backup = Path(tempfile.mkdtemp(prefix="install-", dir=backups))
    stage = backup / "staged"
    def staged(path):
        return stage / path.relative_to(path.anchor)

    for i, path in enumerate(items):
        original = backup / str(i)
        record = shared.get(str(path))
        if record:
            if _checked_config(path, record) is not None:
                copy(Path(record["target"]), original)
                _config_state(original)
        elif path.exists() or path.is_symlink():
            copy(path, original)
    original_launch = backup / str(items.index(launch))
    if (original_launch.read_bytes() if original_launch.exists() else None) != previous_launch:
        raise RuntimeError(f"Configuration changed during installation: {launch}")
    (backup / "paths.json").write_text(json.dumps(list(map(str, items)), indent=2))
    _sync_items([backup])
    state = {"backup": str(backup), "shared": shared}
    def save():
        _write_journal(journal, state)
    save()
    stage_env = dict(install_env, CODEX_HOME=str(staged(codex_dir)), PI_CODING_AGENT_DIR=str(staged(pi_dir)),
                     CLAUDE_CONFIG_DIR=str(staged(claude_dir)), XDG_CONFIG_HOME=str(staged(oc_dir.parent)))
    try:
        for i, path in enumerate(items):
            original = backup / str(i)
            if str(path) in shared and original.exists():
                copy(original, staged(path))
        if dsh_patch:
            patch = staged(dsh_patch)
            patch.parent.mkdir(parents=True, exist_ok=True)
            raw = patch.read_text(encoding="utf-8") if patch.exists() else ""
            patch.write_text(_dsh_managed_plugin(raw, runtime, home), encoding="utf-8")
        loaded = subprocess.run(
            ["launchctl", "print", f"{domain}/{label}"],
            capture_output=True, timeout=STOP_TIMEOUT, **_lock_inheritance(),
        ).returncode == 0
        if loaded:
            run("launchctl", "bootout", f"{domain}/{label}", timeout=STOP_TIMEOUT)
        (home / "runtime").unlink(missing_ok=True)
        (home / "runtime").symlink_to(package)
        staged(home).mkdir(parents=True, exist_ok=True)
        if not staged(home / "bindings.json").exists():
            with staged(home / "bindings.json").open("w") as f:
                json.dump({"version": 1, "bindings": [{"binding_id": "boss", "actor": "boss", "generation": 1, "instance": "office-boss"}]}, f)
        if not staged(home / "config.json").exists():
            with staged(home / "config.json").open("w") as f:
                json.dump({"version": 2, "panel": {"operator": "boss"}}, f)
        (home / "logs").mkdir(exist_ok=True)
        staged(launch).parent.mkdir(parents=True, exist_ok=True)
        cfg = plistlib.loads((runtime / "docs/launchd" / f"{label}.plist").read_bytes())
        cfg["ProgramArguments"] = [_lasting_python(), str(runtime / "officed.py"), "--home", str(home), "--bindings", str(home / "bindings.json")]
        launch_paths = [str(Path(node).parent)]
        for binary in hosts.values():
            if binary:
                launch_paths.append(_lasting(str(Path(binary).expanduser().absolute().parent)))
        cfg["EnvironmentVariables"] = {**host_env, "POSTOFFICE_HOME": str(home), "PATH": os.pathsep.join(
            dict.fromkeys([*launch_paths, *current_path.split(os.pathsep)]))}
        cfg["StandardOutPath"] = cfg["StandardErrorPath"] = str(home / "logs/officed.log")
        staged(launch).write_bytes(plistlib.dumps(cfg))
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.unlink(missing_ok=True)
        cli.symlink_to(runtime / "bin/office-cli")
        if codex:
            staged(codex_dir).mkdir(parents=True, exist_ok=True)
            install_codex(codex, node, runtime, home, env=stage_env)
            run(node, cli, "install", "codex-hooks", "--home", str(home), env=stage_env)
        if pi:
            run(node, cli, "install", "pi", "--home", str(home), env=stage_env)
        if opencode:
            run(node, cli, "install", "opencode", "--home", str(home), env=stage_env)
            if opencode_config:
                _opencode_keep_awake(opencode_config, staged(opencode_config))
        if claude:
            run(node, runtime / "ext/office_claude_install.mjs", staged(claude_dir / "settings.json"),
                home, claude_dir / "office-plugin", env=stage_env)
        if agy:
            agy_cli.parent.mkdir(parents=True, exist_ok=True)
            agy_cli.unlink(missing_ok=True)
            agy_cli.symlink_to(runtime / "bin/office-agy")
            install_agy(node, runtime, home, staged(agy_mcp))
        for i, path in enumerate(items):
            if str(path) in shared:
                _publish_config(path, staged(path), backup / str(i), shared[str(path)], save)
        shutil.rmtree(stage)
        shutil.rmtree(home / app, ignore_errors=True)
        copy(source_app, home / app)
        log = home / "logs/officed.log"
        log.touch()
        said = log.stat().st_size
        run("launchctl", "bootstrap", domain, str(launch), timeout=STOP_TIMEOUT)
        deadline = time.monotonic() + READY_TOTAL_TIMEOUT
        for _ in range(40):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"Installed Office readiness check timed out after {READY_TOTAL_TIMEOUT:g}s")
            try:
                check = _run_bounded(
                    [node, cli, "--home", home, "--descriptor", home / "sock/boss.endpoint.json", "whoami"],
                    timeout=min(READY_STEP_TIMEOUT, remaining), capture_output=True, env=install_env,
                )
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Installed Office whoami timed out after {READY_TOTAL_TIMEOUT:g}s") from None
                continue
            if not check.returncode:
                _sync_items(shared.get(str(path), {}).get("target", path) for path in items)
                journal.unlink()
                fd = os.open(journal.parent, os.O_RDONLY)
                try: os.fsync(fd)
                finally: os.close(fd)
                break
            time.sleep(.25)
        else:
            raise RuntimeError("The Office service did not start. " + _last_line(log, said))
    except BaseException:
        _recover_install(journal)
        raise
    retained = prune_backups(backup, pattern=r"install-[a-z0-9_]{8}", marker="paths.json")
    if retained["retention_errors"]:
        print("Office could not prune older install backups:", ', '.join(retained["retention_errors"]), file=sys.stderr)
    return backup, [host for host in TOOLS if hosts[host] and host not in skipped], skipped


def _check_test_path(target, label="to modify path"):
    test_root = os.environ.get("OFFICE_TEST_ROOT")
    if test_root and not target.resolve().is_relative_to(Path(test_root).resolve()):
        raise RuntimeError(f"Refusing {label} outside OFFICE_TEST_ROOT: {target}")


@contextmanager
def _install_lock(home):
    """One user has one set of host configuration and launchd entries, even with multiple Office homes."""
    global _INSTALL_LOCK_FD
    # A test install must not create the lock directory or recover an old journal from
    # the real user's HOME. Do this before the first mkdir/open/recovery side effect.
    lock_dir = Path.home() / ".local/share/boxz-office"
    journal = lock_dir / "install.pending.json"
    for label, target in (("HOME", Path.home()), ("install lock directory", lock_dir),
                          ("install journal", journal), ("Office home", home)):
        _check_test_path(target, label)
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock_dir / "install.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("Office install lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        _INSTALL_LOCK_FD = fd
        _recover_install(journal)
        yield journal
    finally:
        _INSTALL_LOCK_FD = None
        os.close(fd)


def install(package, home, opencode_workspace=None):
    home, package = Path(home), Path(package).resolve()
    if not os.environ.get("OFFICE_TEST_ROOT") and any(
            package.is_relative_to(Path(temp).resolve()) for temp in ("/tmp", "/var/tmp", tempfile.gettempdir())):
        raise RuntimeError(f"Office runs from the package itself, and macOS empties {package.parent}. Move the package somewhere permanent and install again.")
    extra = len(os.fsencode(home / "sock/officed.sock")) - SOCKET_PATH_LIMIT
    if extra > 0:
        raise RuntimeError(f"The path of the Office folder is too long for macOS: {home}. Choose one that is at least {extra} bytes shorter.")
    with _install_lock(home) as journal:
        return _install(package, home, journal, opencode_workspace)


def uninstall(home):
    home = Path(home).resolve()
    with _install_lock(home):
        return uninstall_release.uninstall(home, _stop_service, _dsh_take_out, _check_test_path)


def connections(connected, skipped):
    """Which tools this install reached, and why it left one out."""
    text = "Connected: " + ", ".join(TOOLS[host] for host in connected) if connected else (
        "No tool is connected yet." if skipped else f"Connected: none. This Mac has no {', '.join(TOOLS.values())}. Install one, then run this again.")
    return "\n".join([text, *(f"Not connected: {TOOLS[host]}. {why}\n  Correct that file, then run this again." for host, why in skipped.items())])


def next_steps():
    """What the user still has to reopen: open windows keep the version they loaded."""
    text = "Reopen the windows that were open during the install. Until then they keep the old version."
    if opencode := mcp_native._binary("opencode", optional=True):
        text += "\nOpenCode keeps a background service after its app quits. Restart it too:\n  " + shlex.join([str(opencode), "service", "restart"])
    return text


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path(os.environ.get("POSTOFFICE_HOME") or Path.home() / "office11"))
    parser.add_argument("--opencode-workspace", type=Path, help="OpenCode workspace used by Office; retained on upgrades")
    parser.add_argument("--uninstall", action="store_true", help="disconnect every tool and remove Office; letters, Work and files stay in the Office home")
    args = parser.parse_args()
    home = args.home.resolve()
    if args.uninstall:
        try:
            backup, workspace = uninstall(home)
        except (OSError, ValueError, RuntimeError) as exc:
            sys.exit(f"Office was not removed: {exc}")
        print(f"Office is removed. Your letters, Work and files are still in {home}. To delete them too, move that folder to the Trash."
              f"\nThe settings files as they were: {backup}\nReopen the windows that were open.")
        if workspace:
            print(f"OpenCode still stays awake when idle in {workspace}. To undo that, delete experimental.location_idle_timeout from its OpenCode settings there.")
    else:
        try:
            backup, connected, skipped = install(Path(__file__).resolve().parents[2], home, args.opencode_workspace)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            sys.exit(f"Office was not installed: {exc}")
        print(f"Installed. Open {home / 'BOXZ OFFICE.app'}\nBackup: {backup}")
        print(connections(connected, skipped))
        print(next_steps())
