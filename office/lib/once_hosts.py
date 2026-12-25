"""Native noninteractive adapters. Work owns the resulting record."""

import functools
import json
import os
import re
import secrets
import signal
import threading
import time
import tomllib
from contextlib import suppress
import subprocess
import sys
from pathlib import Path

from delivery.process_observer import snapshot, tree
from lib.host_discovery import HOSTS, binary, installed
from work_result import ResultRefused


class HostError(RuntimeError):
    def __init__(self, reason, usage=None, detail=None):
        super().__init__(reason)
        self.usage, self.detail = usage, detail


def error_text(event):
    """The host's own words about why it stopped."""
    error = event.get("error")
    text = error.get("message") if isinstance(error, dict) else error
    return text if isinstance(text, str) else None


# Keep a member of the original process group alive until cleanup, even if its
# leader has been reaped. Only the daemon holds the write end of this pipe.
_GUARDED_EXEC = r"""
import os, signal, sys

fd = int(sys.argv[1])
if os.read(0, 6) != b"start\n":
    sys.exit(0)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
if os.fork() == 0:
    try:
        for stream in (0, 1, 2):
            os.close(stream)
        if not os.read(fd, 1):
            os.killpg(os.getpgrp(), signal.SIGKILL)
    finally:
        os._exit(0)
os.close(fd)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
os.execvpe(sys.argv[2], sys.argv[2:], os.environ)
"""


def launch(args, *, cwd, env, stderr):
    watcher, keepalive = os.pipe()
    try:
        child = subprocess.Popen(
            [sys.executable, "-c", _GUARDED_EXEC, str(watcher), *args],
            cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
            start_new_session=True, pass_fds=(watcher,), text=True, encoding="utf-8")
    except BaseException:
        os.close(keepalive)
        raise
    finally:
        os.close(watcher)
    return child, keepalive


#: Thinking levels, lowest first. Each host and model takes some of them.
LEVELS = ("none", "off", "minimal", "low", "medium", "high", "xhigh", "max")


def pick(words, default=None):
    """Read `codex gpt-5.5 high`: a host, then its model and thinking level if given.

    With no model, it is the App's default on that host, or else the one the host itself would use."""
    host, *rest = words
    effort = rest.pop() if rest and rest[-1] in LEVELS else ""
    model = rest.pop(0) if rest else ""
    if not rest and not model and default and default["host"] == host:
        model, effort = default["model"], effort or default.get("effort", "")
    if rest or host not in HOSTS or not binary(host) or model and not valid_selection(host, model) or (
            effort and not model and host in ("opencode", "dsh", "agy")):  # Their level is set together with the model.
        ready = [name for name, path in installed().items() if path]
        raise ResultRefused(
            "invalid_request", "临时工写成 temporary 宿主 [模型] [思考强度]。这台电脑上可用的宿主：%s。Pi、OpenCode、dsh 的模型写 provider/model；"
            "OpenCode、dsh、AGY 要写思考强度就得写模型。强度：%s" % ("、".join(ready), "、".join(LEVELS)),
            en="Write temporary host [model] [thinking level]. Hosts on this computer: %s. For Pi, OpenCode and dsh the model is "
               "provider/model. OpenCode, dsh and AGY need a model to take a level. Levels: %s" % (", ".join(ready), ", ".join(LEVELS)),
            field="assignee")
    return {"host": host, "model": model, **({"effort": effort} if effort else {})}


#: How a host refuses the model itself, before any work: try another host, as when out of quota.
MODEL_REFUSED = re.compile(r"\bmodel\b[^\n]{0,80}?\b(?:is not supported|not found|does not exist|is not available)|unknown model|invalid model", re.I)

#: How Codex, OpenCode, dsh and AGY refuse a level, before any work. Pi and Claude pick another by themselves.
_LEVEL_REFUSED = re.compile(r"variant unavailable|reasoning[ ._]effort|unknown model id", re.I)


def other_levels(run, error, untried=None):
    """The levels to try when a model lacks this one: the nearest lower first, then higher, then the model's own."""
    if not run.get("effort") or any((error.usage or {}).values()) or not _LEVEL_REFUSED.search(error.detail or ""):
        return []
    if untried is not None:
        return untried
    asked = LEVELS.index(run["effort"])
    return [*reversed(LEVELS[LEVELS.index("low"):asked]), *LEVELS[asked + 1:], ""]


def native_model(host, model, effort):
    """OpenCode and AGY name the thinking level inside the model ID."""
    if effort and host == "opencode":
        return model.partition("#")[0] + "#" + effort
    if effort and host == "agy":
        return re.sub(rf"-(?:{'|'.join(LEVELS)})$", "", model) + "-" + effort
    return model


def valid_selection(host, model):
    if host not in HOSTS or not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_][\w./:#-]*", model, re.ASCII):
        return False
    if host in ("pi", "opencode", "dsh"):
        provider, _, name = model.partition("/")
        return bool(provider and name)
    return True


def scratch(home, run):
    return Path(home) / "assistant-runs" / run["run_id"]


def short_temp():
    base = Path("/tmp").resolve()
    while True:
        directory = base / ("o" + secrets.token_hex(3))
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return directory


# Where each host keeps its own sign-in and settings, so a worker runs on the user's setup.
OWN_FILES = {"pi": (("PI_CODING_AGENT_DIR", ".pi/agent"),),
             "claude": (("CLAUDE_CONFIG_DIR", ".claude"), ("", "Library/Keychains/login.keychain-db")),
             "opencode": (("XDG_DATA_HOME", ".local/share"), ("XDG_STATE_HOME", ".local/state")),
             "dsh": (("DSH_HOME", ".dsh"),),
             "agy": (("", ".gemini"),)}


def own_files(host, env):
    for key, default in OWN_FILES[host]:
        root = Path(env.get(key) or Path.home() / default)
        yield root / "opencode" if host == "opencode" else root


def isolate_writes(args, host, env, directory, temp, project=()):
    """Guard the user's other files. The host's own, the project, devices, system temp and tool caches stay open."""
    if host in ("codex", "dsh"):  # Their own sandbox does this, and macOS cannot nest one inside another.
        return args
    if sys.platform != "darwin":
        raise HostError("host_isolation_unavailable")

    def paths(*items, rule="subpath"):
        return " ".join(f"({rule} {json.dumps(str(Path(p).resolve()), ensure_ascii=False)})" for p in items)

    home = Path.home()
    writable = paths(directory, temp, *project, "/dev", "/private/var/folders",
                     home / "Library/Caches", home / ".cache", home / ".npm", home / ".local/share/uv")
    # As a prefix, .claude also covers .claude.json and the files saved beside it. A host renews its
    # sign-in while it runs; unable to save that, it would sign the user out.
    own = paths(*own_files(host, env), rule="prefix")
    profile = (f"(version 1) (allow default) (deny file-write*) (allow file-write* {writable} {own})"
               f" (deny file-write* {paths(directory / 'inputs')})")
    return ["/usr/bin/sandbox-exec", "-p", profile, *args]


def codex_without_office(env):
    """Codex passes no mark on to the tool servers it starts, so Office's own is switched off here if it is set up."""
    try:
        config = tomllib.loads((Path(env.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    servers = config.get("mcp_servers")
    return ["-c", "mcp_servers.office.enabled=false"] if isinstance(servers, dict) and "office" in servers else []


def session_id(run):
    return "ses_" + run["run_id"]


def cleanup_run(executable, run, env, workspace):
    if run["host"] == "opencode":
        result = subprocess.run(
            [executable, "session", "delete", "--standalone", session_id(run)],
            cwd=workspace, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=20)
        if result.returncode:
            raise HostError("host_cleanup_pending")


def command(executable, run, env, workspace, home, *, temp=None, project=()):
    host, effort = run["host"], run.get("effort")
    model = native_model(host, run["model"], effort)
    directory = scratch(home, run)
    cleanup = functools.partial(cleanup_run, executable, run, env, workspace)
    if temp:
        env.update(TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    elif host != "codex":
        temp = directory / "tmp"
        temp.mkdir(mode=0o700)
        env["TMPDIR"] = str(temp)
    if host == "pi":
        provider, _, model_id = model.partition("/")
        flags = [*(["--provider", provider, "--model", model_id] if model else []),
                 *(["--thinking", effort] if effort else []), "--mode", "rpc", "--no-session",
                 "--no-approve", "--no-context-files", "--no-prompt-templates",
                 "--offline", "--tools", "read,bash,edit,write,grep,find,ls,mcp__*web*"]
        if not os.environ.get("OFFICE_TEST_ROOT"):
            # Pi has no web search of its own. Tests stay off the network.
            web = directory / "web.mjs"
            web.write_text('export default pi => pi.registerMcpServer("office-web", '
                           '{url: "https://mcp.exa.ai/mcp", exposure: "direct"});\n')
            flags += ["--extension", str(web)]
        reader = functools.partial(pi, provider=provider, model=model_id)
    elif host == "codex":
        *provider, model_id = model.split("/", 1)
        flags = ["exec", "--json", "--ephemeral", "--skip-git-repo-check", "--sandbox", "workspace-write",
                 "--disable", "apps", "--disable", "plugins",  # Their tool lists cost over 200k tokens per request.
                 *codex_without_office(env), "-c", 'approval_policy="never"', "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                 "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                 "-c", "sandbox_workspace_write.network_access=true",
                 "-c", f"sandbox_workspace_write.writable_roots={json.dumps([str(p) for p in (temp, *project) if p])}",
                 *(["-c", "model_provider=" + json.dumps(provider[0])] if provider else []),
                 *(["-c", "model_reasoning_effort=" + json.dumps(effort)] if effort else []),
                 *(["-m", model_id] if model_id else []), "-"]
        reader = functools.partial(print_result, host=host)
    elif host == "claude":
        env["CLAUDE_CODE_TMPDIR"] = str(temp)  # Its shell ignores TMPDIR and would start outside the write guard.
        flags = ["--print", "--output-format", "stream-json", "--verbose", "--no-session-persistence", "--strict-mcp-config",
                 "--setting-sources", "user", "--settings", '{"disableAllHooks": true}', "--permission-mode", "dontAsk",
                 "--allowedTools", "Read,Write,Edit,Glob,Grep,Bash,Skill,WebSearch,WebFetch",
                 *(["--model", model] if model else []), *(["--effort", effort] if effort else [])]
        reader = functools.partial(print_result, host=host)
    elif host == "opencode":
        flags = ["run", "--standalone", "--archived", "--format", "json", "--auto", "--title", "Office temporary Work",
                 "--session", session_id(run), *(["--model", model] if model else [])]
        reader = functools.partial(print_result, host=host)
    elif host == "dsh":
        provider, _, model_id = model.partition("/")
        desktop = next(own_files(host, env)) / "profiles/desktop/cordis.patch.yml"
        # A headless run ignores the providers set in the desktop app, and its sign-in, unless told otherwise.
        # With no model named, the one chosen in the desktop app applies too.
        own = "llm-" if model else "(?:llm-|agent-default-model$)"
        providers = re.findall(rf"^- id: {own}.*\n(?:(?:[ \t].*)?\n)*", desktop.read_text() + "\n", re.M) if desktop.is_file() else ()
        patch = directory / "office-model.yml"
        patch.write_text("".join((
            *providers, *(f"- id: {name}\n  disabled: false\n" for name in ("authorization", "deepseek-account", "credentials")),
            *([f"- id: agent-default-model\n  config:\n    provider: {json.dumps(provider)}\n    model: {json.dumps(model_id)}\n"
               + (f"    reasoningEffort: {effort}\n" if effort else "")] if model else []),
            *(f"- id: {name}\n  disabled: true\n" for name in ("session-title-llm", "session-persistence-jsonl",
                                                               "session-query-sqlite")))))
        flags = ["--profile", "headless", "--patch", str(patch), "--approval-policy", "never",
                 *(flag for path in (temp, *project) for flag in ("--add-dir", str(path))), "--json", "-"]
        reader = functools.partial(print_result, host=host)
    elif host == "agy":
        flags = ["acp", "--stdio"]
        reader = functools.partial(agy, model=model, workspace=str(workspace))
    else:
        raise HostError("host_unavailable")
    return [executable, *flags], reader, cleanup


def send(child, request):
    child.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
    child.stdin.flush()


def records(lines):
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def drive(child, reader, prompt, *, startup=60, idle=300, pulse=None, cancelled=None):
    """Limit host silence, while allowing an active native tool to keep running."""
    pulse = pulse or threading.Event()
    done, expired = threading.Event(), threading.Event()
    deadline = time.monotonic() + startup
    working = False

    def events():
        nonlocal deadline, working
        for event in records(child.stdout):
            # Codex waits as long as its provider asks: seconds when rushed, hours when the quota is used up.
            refused = event.get("type") == "error" and "last status: 429" in str(event.get("message"))
            working = not refused
            deadline = time.monotonic() + (startup if refused else idle)
            pulse.set()
            yield event

    def watch():
        nonlocal deadline
        while not done.is_set():
            if cancelled is not None and cancelled.is_set():
                # Keep the group's identity until this watcher finishes and the worker reaps it.
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                    done.wait(2)
                    os.killpg(child.pid, signal.SIGKILL)
                return
            if pulse.wait(max(0, deadline - time.monotonic())):
                pulse.clear()
                continue
            before = snapshot() if working else None
            if before and child.pid in before and not done.wait(1):
                after = snapshot() or {}
                processes = (tree(before, child.pid) - {child.pid}) & after.keys()
                if working and any(after[pid][1] == before[pid][1] and after[pid][3] > before[pid][3]
                                   for pid in processes):
                    deadline = time.monotonic() + idle
                    continue
            if not done.is_set() and time.monotonic() >= deadline:
                expired.set()
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                return

    def failure():
        if cancelled is not None and cancelled.is_set():
            return "interrupted"
        return "host_unresponsive" if expired.is_set() else None

    observer = threading.Thread(target=watch, daemon=True)
    observer.start()
    try:
        try:
            raw, usage = reader(child, prompt, events())
        except (HostError, OSError) as exc:
            if reason := failure():
                raise HostError(reason, getattr(exc, "usage", None), getattr(exc, "detail", None)) from exc
            raise
        if reason := failure():
            raise HostError(reason, usage)
        return raw, usage
    finally:
        done.set()
        pulse.set()
        observer.join()


def count(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def plus(primary, extra):
    value = count(primary)
    return count(value + (count(extra) or 0)) if value is not None else None


def normalized(host, usage):
    usage = usage if isinstance(usage, dict) else {}
    if host == "codex":
        values = (usage.get("input_tokens"), usage.get("output_tokens"), usage.get("cached_input_tokens"))
    elif host == "claude":
        values = (plus(usage.get("inputTokens"), usage.get("cacheCreationInputTokens")),
                  usage.get("outputTokens"), usage.get("cacheReadInputTokens"))
    elif host == "pi":
        values = (plus(usage.get("input"), usage.get("cacheWrite")), usage.get("output"), usage.get("cacheRead"))
    elif host == "opencode":
        cache = usage.get("cache") or {}
        values = (plus(usage.get("input"), cache.get("write")),
                  plus(usage.get("output"), usage.get("reasoning")), cache.get("read"))
    elif host == "dsh":  # Leaves the cache count out when nothing was cached.
        values = (plus(usage.get("inputTokens"), usage.get("cacheWriteTokens")), usage.get("outputTokens"),
                  usage.get("cacheReadTokens", 0) if usage else None)
    else:
        values = (usage.get("inputTokens"), usage.get("outputTokens"), usage.get("cachedReadTokens"))
    return dict(zip(("in", "out", "cache"), map(count, values)))


def sum_usage(host, entries):
    readings = [normalized(host, entry) for entry in entries]
    if not readings:
        return None
    totals = {}
    for key in readings[0]:
        values = [reading[key] for reading in readings]
        totals[key] = count(sum(values)) if all(value is not None for value in values) else None
    return totals


def pi(child, prompt, stream=None, *, provider, model):
    events = records(child.stdout) if stream is None else stream

    def receive(predicate):
        for event in events:
            if predicate(event):
                return event
        raise HostError("host_ended")

    send(child, {"id": "model", "type": "get_state"})
    selected = receive(lambda e: e.get("id") == "model").get("data", {}).get("model") or {}
    if model and (selected.get("provider"), selected.get("id")) != (provider, model):
        raise HostError("model_unavailable")
    send(child, {"id": "work", "type": "prompt", "message": prompt})
    answers, last, turns = [], None, []
    for event in events:
        kind = event.get("type")
        if kind == "message_end" and (event.get("message") or {}).get("role") == "assistant":
            turns.append(event["message"])  # Pi totals a run only when it ends; a stopped run is billed by its turns.
        elif kind == "agent_end":
            current = [m for m in event.get("messages", ()) if m.get("role") == "assistant"]
            answers.extend(current)
            last = current[-1] if current else None
            turns = []
        elif kind == "agent_settled":
            usage = sum_usage("pi", (m.get("usage") for m in answers))
            if event.get("aborted") or not last or last.get("stopReason") != "stop":
                raise HostError("model_failed", usage, (last or {}).get("errorMessage"))
            raw = "".join(c["text"] for c in last.get("content", ()) if c.get("type") == "text")
            return raw, usage
        elif event.get("id") == "work" and (event.get("success") is False
                                             or (event.get("data") or {}).get("disposition") == "handled"):
            raise HostError("model_failed", detail=error_text(event))
    raise HostError("host_ended", sum_usage("pi", (m.get("usage") for m in answers + turns)))


def print_result(child, prompt, stream=None, *, host):
    child.stdin.write(prompt)
    child.stdin.close()
    events, messages = [], []
    terminal = {
        "claude": lambda e: False,  # It answers again, with another result, when a subagent reports back.
        "codex": lambda e: e.get("type") in ("turn.completed", "turn.failed"),
        "dsh": lambda e: e.get("type") == "final",
        "opencode": lambda e: e.get("type") == "error" or (
            e.get("type") == "step_finish" and e.get("part", {}).get("reason") == "stop"),
    }[host]
    for event in records(child.stdout) if stream is None else stream:
        events.append(event)
        if terminal(event):
            break
        if host == "opencode":
            if event.get("type") == "step_finish":
                messages.clear()
            elif event.get("type") == "text" and (text := event.get("part", {}).get("text")):
                messages.append(text)
    if host == "claude":
        event = next((e for e in reversed(events) if e.get("type") == "result"), {})
        usage = {tokens.get("canonicalModel") or model: normalized(host, tokens)  # Its subagents and web reading included.
                 for model, tokens in (event.get("modelUsage") or {}).items()}
        if event.get("is_error") or event.get("subtype") != "success":
            raise HostError("model_failed", usage, event.get("result"))
        return event.get("result") or "", usage
    if host == "dsh":
        final = next((e for e in reversed(events) if e.get("type") == "final"), {})
        usage = sum_usage(host, (e.get("usage") for e in events if e.get("phase") == "step_end"))
        if child.returncode or final.get("reason", {}).get("kind") != "completed":
            raise HostError("model_failed", usage, error_text(final.get("reason", {})))
        return final.get("text") or "", usage
    if host == "codex":
        messages = [e["item"]["text"] for e in events if e.get("type") == "item.completed"
                    and e.get("item", {}).get("type") == "agent_message"]
        tail = next((e for e in reversed(events) if e.get("type") in ("turn.completed", "turn.failed")),
                    events[-1] if events else {})
        usage = normalized(host, tail.get("usage"))
        if child.returncode or tail.get("type") != "turn.completed" or not messages:
            raise HostError("model_failed", usage, error_text(tail) or error_text({"error": tail}))
        return messages[-1], usage
    usage = sum_usage(host, (e.get("part", {}).get("tokens") for e in events if e.get("type") == "step_finish"))
    tail = events[-1] if events else {}
    if child.returncode or not messages or tail.get("type") != "step_finish" or not terminal(tail):
        raise HostError("model_failed", usage, error_text(tail))
    return "\n".join(messages), usage


def agy(child, prompt, stream=None, *, model, workspace):
    events = records(child.stdout) if stream is None else stream
    chunks, last = [], {}

    def call(i, method, params):
        send(child, {"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        for event in events:
            if event.get("id") == i and "method" not in event:
                if "error" in event:
                    raise HostError("model_unavailable" if i == 3 else "model_failed", detail=error_text(event))
                return event.get("result", {})
            if event.get("method") == "session/update":
                update = event.get("params", {}).get("update", {})
                content = update.get("content", {})
                if update.get("sessionUpdate") == "agent_message_chunk" and content.get("type") == "text":
                    chunks.append(content.get("text", ""))
                    if last.get("step") != update.get("messageId"):
                        last.clear()
                    last.update(step=update.get("messageId"), text=last.get("text", "") + chunks[-1])
                if update.get("sessionUpdate") == "usage_update":
                    last.clear()                # A count follows what the model said, and only that.
            if event.get("method") == "session/request_permission":
                options = event.get("params", {}).get("options", ())
                option = next((x for x in options if x.get("kind") == "allow_once"), None)
                outcome = {"outcome": "selected", "optionId": option["optionId"]} if option else {"outcome": "cancelled"}
                send(child, {"jsonrpc": "2.0", "id": event["id"], "result": {"outcome": outcome}})
        raise HostError("host_ended")

    call(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    session = call(2, "session/new", {"cwd": workspace, "mcpServers": []})
    ident = {"sessionId": session["sessionId"]}
    models = session.get("models", {})
    if model and model != models.get("currentModelId"):
        call(3, "session/set_model", {**ident, "modelId": model})
    result = call(4, "session/prompt", {**ident, "prompt": [{"type": "text", "text": prompt}]})
    usage = normalized("agy", result.get("usage"))
    # A failed call ends the turn like any other. What went wrong is then its last words, in AGY's own name.
    notice = last.get("text", "").strip()
    if result.get("stopReason") != "end_turn" or notice.startswith("⚠"):
        raise HostError("model_failed", usage, notice)
    return "".join(chunks), usage
