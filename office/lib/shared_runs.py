"""Run one shared tool: bring its service up if it is down, then run a command, a web request, or one tool of an MCP server.

Everything runs in the daemon, so all six hosts get the same result, and a service outlives the session that needed it.
"""
import base64
import ctypes
import http.client
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from delivery.process_observer import birth
from lib.local_mcp import _loopback
from lib.once_hosts import launch
from lib.work_once import assistant_env

RUN_LIMIT = 3600            # One run may take this long (seconds).
START_LIMIT = 300           # A service gets this long to answer, a large model included.
RETRY = 10                  # What runs a service may say no for this long: the last one is still leaving, or it is already on its way.
STOP_LIMIT = 20             # The command that stops a service gets this long (seconds).
IDLE = 900                  # A service started for a run is stopped after this long without one (seconds).
TEXT_LIMIT = 20000          # Characters of output handed to the model; the rest is in a file.
READ_LIMIT = 32 * 1024 * 1024
PLACE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
#: The background service starts with a bare PATH, so the usual places for programs are added.
PLACES = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.bun/bin", "~/.cargo/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


class Failed(Exception):
    """The tool did not give a result. Both sentences are for the session that called it."""

    def __init__(self, zh, en):
        super().__init__(en)
        self.zh, self.en = zh, en


def environment():
    env = assistant_env()
    paths = [*env.get("PATH", "").split(os.pathsep), *(os.path.expanduser(place) for place in PLACES)]
    return {**env, "PATH": os.pathsep.join(dict.fromkeys(filter(None, paths)))}


def program(command, cwd=None):
    """Where the program of a command is, or None."""
    name = command[0]
    if "/" in name and not name.startswith("/"):
        name = str(Path(cwd, name)) if cwd else name
    return shutil.which(name, path=environment()["PATH"])


def tail(text, limit=1500):
    text = text.strip()
    return text if len(text) <= limit else "…" + text[-limit:]


# ------------------------------------------------------------------ results
def _save(name, data, suffix):
    folder = Path(tempfile.gettempdir()) / "office-shared-tools"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / f"{name}-{time.strftime('%m%d-%H%M%S')}-{secrets.token_hex(2)}{suffix}"
    path.write_bytes(data)
    return str(path)


def _suffix(kind):
    """`.wav` for audio/wav, which Python's own table does not know."""
    return mimetypes.guess_extension(kind) or (("." + kind.partition("/")[2].removeprefix("x-")) if re.fullmatch(r"\w+/(x-)?\w{1,5}", kind) else ".bin")


def _output(name, text, files=()):
    """What a run gives back. Files Office had to keep itself are temporary, so the reader is told their paths apart."""
    text, files = text.strip(), list(files)
    if len(text) > TEXT_LIMIT:
        files.append(_save(name, text.encode(), ".txt"))
        text = text[:TEXT_LIMIT] + "…"
    return {"output": text, **({"saved_files": files} if files else {})}


# ------------------------------------------------------------------ processes
@contextmanager
def _process(command, cwd, stop):
    """A child that goes with everything it started when the run ends, is stopped, takes too long, or Office itself ends."""
    found = program(command, cwd)
    if found is None:
        raise Failed(f"找不到程序 {command[0]}", f"the program {command[0]} was not found")
    ended, lock = threading.Event(), threading.Lock()
    with tempfile.TemporaryFile() as stderr:
        try:
            child, keepalive = launch([found, *command[1:]], cwd=cwd or str(Path.home()), env=environment(), stderr=stderr)
        except OSError as exc:
            raise Failed(f"启动不了：{exc}", f"could not start: {exc}") from exc

        def release():
            nonlocal keepalive
            with lock:
                if keepalive is not None:
                    os.close(keepalive)         # The guard ends whatever is left of the group.
                    keepalive = None

        def watch():
            stop.wait(RUN_LIMIT)
            if not ended.is_set():
                stop.late = not stop.is_set()
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(child.pid, signal.SIGTERM)
                ended.wait(2)
                release()

        try:
            child.stdin.write("start\n")
            child.stdin.flush()
            threading.Thread(target=watch, daemon=True).start()
            yield child, stderr
        except BrokenPipeError as exc:
            raise Failed(*_ended(child, stderr, stop)) from exc
        finally:
            ended.set()
            with suppress(OSError):
                child.stdin.close()
            release()
            with suppress(subprocess.TimeoutExpired):
                child.wait(timeout=5)
            child.stdout.close()


def _ended(child, stderr, stop, output=""):
    """Why a process gave no result, in both languages."""
    if getattr(stop, "late", False):
        return f"跑了 {RUN_LIMIT // 60} 分钟还没结束，已停止", f"stopped after {RUN_LIMIT // 60} minutes without finishing"
    if stop.is_set():
        return "已被停止", "it was stopped"
    with suppress(subprocess.TimeoutExpired):
        child.wait(timeout=5)
    stderr.seek(max(0, stderr.seek(0, os.SEEK_END) - 8000))
    said = tail(stderr.read().decode("utf-8", "replace")) or tail(output)
    code = child.returncode
    return f"退出码 {code}。{said}", f"exit code {code}. {said}"


def _read(stream, limit=READ_LIMIT):
    """All of a stream, keeping no more than `limit` of it."""
    kept, size = [], 0
    while chunk := stream.read1(65536):
        if size < limit:
            kept.append(chunk)
        size += len(chunk)
    return b"".join(kept)


def _command(name, run, args, stop):
    def filled(part):
        return PLACE.sub(lambda m: _word(args[m[1]]) if m[1] in args else m[0], part)

    with _process([run["command"][0], *map(filled, run["command"][1:])], run.get("cwd"), stop) as (child, stderr):
        child.stdin.close()
        box = []
        reader = threading.Thread(target=lambda: box.append(_read(child.stdout.buffer)), daemon=True)
        reader.start()
        child.wait()
        # Something it left running may still hold the output open: what was said by now is the result.
        reader.join(timeout=1)
        if reader.is_alive():
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(child.pid, signal.SIGKILL)
            reader.join(timeout=5)
        said = b"".join(box).decode("utf-8", "replace")
        if child.returncode or stop.is_set():
            raise Failed(*_ended(child, stderr, stop, said))
        return _output(name, said)


def _word(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


# ------------------------------------------------------------------ web requests
def _open(request, timeout):
    """A program on this Mac is reached directly, whatever proxy the user has on."""
    url = request if isinstance(request, str) else request.full_url
    handlers = [urllib.request.ProxyHandler({})] if _loopback(url) else []
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


def _request(name, run, args, stop):
    in_url = set(PLACE.findall(run["url"])) & args.keys()
    url = PLACE.sub(lambda m: quote(_word(args[m[1]]), safe="") if m[1] in in_url else m[0], run["url"])
    rest = {key: value for key, value in args.items() if key not in in_url}
    method, body = run.get("method", "POST"), None
    if method in ("GET", "DELETE"):
        url += ("&" if "?" in url else "?") + urlencode({key: _word(value) for key, value in rest.items()}) if rest else ""
    else:
        body = json.dumps(rest, ensure_ascii=False).encode()
    request = urllib.request.Request(url, body, {"Content-Type": "application/json"} if body else {}, method=method)
    try:
        with _open(request, RUN_LIMIT) as reply:
            kind, data = reply.headers.get_content_type(), reply.read(READ_LIMIT * 8)
    except urllib.error.HTTPError as exc:
        said = tail(exc.read(8000).decode("utf-8", "replace"))
        raise Failed(f"它回了 HTTP {exc.code}。{said}", f"it answered HTTP {exc.code}. {said}") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise Failed(f"连不上 {url.partition('?')[0]}：{exc}", f"could not reach {url.partition('?')[0]}: {exc}") from exc
    if stop.is_set():
        raise Failed("已被停止", "it was stopped")
    if kind.startswith("text/") or kind.endswith(("json", "xml", "javascript")) or kind == "application/x-www-form-urlencoded":
        return _output(name, data.decode("utf-8", "replace"))
    if not data:
        return _output(name, "")
    return _output(name, "", [_save(name, data, _suffix(kind))])


# ------------------------------------------------------------------ MCP servers
@contextmanager
def _mcp(run, stop):
    """Talk to a stdio MCP server started for this one run. Yields `ask(method, params)`."""
    with _process(run["mcp"], run.get("cwd"), stop) as (child, stderr):
        ids = iter(range(1, 1 << 30))

        def say(message):
            try:
                child.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
                child.stdin.flush()
            except (OSError, ValueError) as exc:
                raise Failed(*_ended(child, stderr, stop)) from exc

        def ask(method, params):
            mine = next(ids)
            say({"id": mine, "method": method, "params": params})
            while line := child.stdout.buffer.readline():
                try:
                    message = json.loads(line)
                except ValueError:
                    continue                                    # Some servers print a banner first.
                if not isinstance(message, dict):
                    continue
                if "method" in message:
                    if "id" in message:                         # It asks for something only a full client has.
                        say({"id": message["id"], **({"result": {}} if message["method"] == "ping" else
                                                     {"error": {"code": -32601, "message": "not supported"}})})
                elif message.get("id") == mine:
                    if "error" in message:
                        said = tail(str((message["error"] or {}).get("message") or message["error"]))
                        raise Failed(said, said)
                    return message.get("result") or {}
            raise Failed(*_ended(child, stderr, stop))

        ask("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                           "clientInfo": {"name": "office", "version": "1"}})
        say({"method": "notifications/initialized"})
        yield ask


def _mcp_tool(name, run, args, stop):
    with _mcp(run, stop) as ask:
        result = ask("tools/call", {"name": run["tool"], "arguments": args})
    said, files = [], []
    for part in result.get("content") or []:
        if part.get("type") == "text":
            said.append(part.get("text") or "")
        elif part.get("data"):
            files.append(_save(name, base64.b64decode(part["data"]), _suffix(part.get("mimeType") or "")))
        else:
            said.append(json.dumps(part, ensure_ascii=False))
    text = "\n".join(said) or (json.dumps(result["structuredContent"], ensure_ascii=False) if result.get("structuredContent") else "")
    if result.get("isError"):
        raise Failed(tail(text), tail(text))
    return _output(name, text, files)


def mcp_parameters(run, stop):
    """The JSON Schema an MCP server gives for the chosen tool."""
    with _mcp(run, stop) as ask:
        names, cursor = [], None
        while True:
            page = ask("tools/list", {"cursor": cursor} if cursor else {})
            for tool in page.get("tools") or []:
                if tool.get("name") == run["tool"]:
                    return tool.get("inputSchema") or {}
                names.append(str(tool.get("name")))
            cursor = page.get("nextCursor")
            if not cursor:
                break
    raise Failed(f"这个 MCP 服务器里没有 {run['tool']}，有的是：{'、'.join(names) or '无'}",
                 f"this MCP server has no tool {run['tool']}. It has: {', '.join(names) or 'none'}")


# ------------------------------------------------------------------ services
_held = {}
_held_guard = threading.Lock()


def holding(check):
    """Held while the service is being started or stopped, so a run never gets one that is on its way out."""
    with _held_guard:
        return _held.setdefault(check, threading.Lock())


def service_state(url, timeout=3):
    """up; wait: something is there but not ready, such as a model still loading; down: nothing answers."""
    try:
        with _open(url, timeout):
            return "up"
    except urllib.error.HTTPError as exc:
        return "wait" if exc.code >= 500 else "up"
    except TimeoutError:
        return "up"                 # It took the connection and is busy: starting a second one would be wrong.
    except urllib.error.URLError as exc:
        return "up" if isinstance(exc.reason, TimeoutError) and _listening(url) else "down"
    except (http.client.HTTPException, ConnectionResetError):
        return "up"                 # Something answers there, only not in HTTP.
    except (OSError, ValueError):
        return "down"


def _listening(url):
    import socket
    address = urlsplit(url)
    with suppress(OSError):
        socket.create_connection((address.hostname, address.port or 80), timeout=1).close()
        return True
    return False


def members(group):
    """The processes still running in a process group, oldest first. None: could not tell."""
    try:
        lines = subprocess.run(["/bin/ps", "-axo", "pid=,pgid=,state="], capture_output=True, text=True, timeout=5).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    return sorted(int(pid) for pid, owner, state in map(str.split, lines) if owner == str(group) and state[0] != "Z")


def _sockets(check, state, host=""):
    """The processes on this Mac with a connection of this kind at the service's port. None: could not tell."""
    address = urlsplit(check)
    if not _loopback(check):
        return []
    port = address.port or (443 if address.scheme == "https" else 80)
    try:
        found = subprocess.run(["/usr/sbin/lsof", "-nP", "-t", f"-iTCP{host}:{port}", f"-sTCP:{state}"], capture_output=True, text=True, timeout=5)
        return [int(pid) for pid in found.stdout.split()]
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def listeners(check):
    return _sockets(check, "LISTEN")


def connected(check):
    """Something other than a shared tool, such as a session set up to use it directly, may be talking to it. Also when that cannot be told."""
    host = urlsplit(check).hostname
    return _sockets(check, "ESTABLISHED", f"@[{host}]" if ":" in host else "@" + host) != []


class _Usage(ctypes.Structure):
    """struct rusage_info_v0"""
    _fields_ = [("uuid", ctypes.c_uint8 * 16), *((name, ctypes.c_uint64) for name in (
        "user", "system", "idle_wakeups", "interrupt_wakeups", "pageins", "wired", "resident", "footprint", "started", "exited"))]


def memory(pids):
    """Bytes in use, as Activity Monitor counts them: with what macOS compressed, which `ps` leaves out."""
    total, usage = 0, _Usage()
    for pid in pids:
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(pid, 0, ctypes.byref(usage)) == 0:
            total += usage.footprint
    return total or None


def bring_up(name, service, logs, stop, started):
    """Make sure the service answers. Returns whether it had to be started; two callers start it once."""
    check = service["check"]
    with holding(check):
        if stop.is_set():
            raise Failed("已被停止", "it was stopped")
        state = service_state(check)
        if state == "up":
            return False
        if state == "down" and not service.get("start"):
            raise Failed(f"它的服务没开着（{check}），登记时没写怎么启动", f"its service is not running ({check}), and how to start it was not registered")
        child = None
        logs.mkdir(parents=True, exist_ok=True)
        log = logs / (name + ".log")
        if state == "down":
            found = program(service["start"], service.get("cwd"))
            if found is None:
                raise Failed(f"启动服务的程序 {service['start'][0]} 找不到", f"the program that starts the service, {service['start'][0]}, was not found")

            def launch():
                try:
                    with log.open("wb") as out:
                        return subprocess.Popen([found, *service["start"][1:]], cwd=service.get("cwd") or str(Path.home()),
                                                env=environment(), stdin=subprocess.DEVNULL, stdout=out,
                                                stderr=subprocess.STDOUT, start_new_session=True)
                except OSError as exc:
                    raise Failed(f"服务启动不了：{exc}", f"its service could not be started: {exc}") from exc
            child = launch()
        began = time.monotonic()
        deadline = began + START_LIMIT
        while time.monotonic() < deadline and not stop.is_set():
            if service_state(check) == "up":
                # A launcher may have left by now; what it started is still in its group, or listens there when something else runs it.
                live, group = members(child.pid) if child is not None else [], child and child.pid
                if live is None and child.poll() is None:
                    live = [child.pid]
                elif not live and child is not None and child.poll():
                    return False                    # It came up without this start.
                elif not live and child is not None and service.get("stop"):
                    live, group = listeners(check), None
                if live:
                    started({"pid": live[0], "birth": birth(live[0]), "group": group})
                return child is not None
            if child is not None and child.poll():      # 0 is a launcher that handed over and left.
                if not service.get("stop") or time.monotonic() - began > RETRY:
                    break
                stop.wait(1)
                if not stop.is_set() and service_state(check) == "down":
                    child = launch()
            stop.wait(0.3)
        if child is not None and members(child.pid) != []:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
        if child is not None and child.poll() == 0 and service.get("stop"):     # It was handed over: take it back.
            with suppress(Failed):
                hand_back(service)
        if stop.is_set():
            raise Failed("已被停止", "it was stopped")
        said = tail(log.read_bytes()[-8000:].decode("utf-8", "replace")) if child is not None else ""
        raise Failed(f"服务没起来（{check}）。{said}", f"its service did not come up ({check}). {said}")


def hand_back(service):
    """Stop a service that something else runs, such as launchd or Docker, with the command registered for it."""
    check, said = service["check"], ""
    try:
        found = program(service["stop"], service.get("cwd")) or service["stop"][0]
        done = subprocess.run([found, *service["stop"][1:]], cwd=service.get("cwd") or str(Path.home()), env=environment(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=STOP_LIMIT)
        said = tail(done.stdout.decode("utf-8", "replace"))
    except (OSError, subprocess.SubprocessError) as exc:
        said = str(exc)
    for _ in range(50):
        if service_state(check, 1) == "down":       # What counts, whatever the command said.
            return
        time.sleep(0.1)
    raise Failed(f"服务没停下来（{check}）。{said}", f"its service did not stop ({check}). {said}")


def end(ours):
    """End a service Office started, with everything it started."""
    group = ours["group"]
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(group, signal.SIGTERM)
        for _ in range(50):
            if members(group) == []:
                return
            time.sleep(0.1)
        os.killpg(group, signal.SIGKILL)


def perform(name, spec, args, *, logs, stop, started):
    """One run, from bringing up the service to the result. Raises `Failed`."""
    fresh = bring_up(name, spec["service"], logs, stop, started) if spec.get("service") else False
    if stop.is_set():
        raise Failed("已被停止", "it was stopped")
    run = spec["run"]
    kind = _command if "command" in run else _request if "url" in run else _mcp_tool
    return {**kind(name, run, args, stop), **({"service_started": True} if fresh else {})}
