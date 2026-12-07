"""Native noninteractive adapters. Work owns the resulting record."""

import functools
import json
import os
import re
import secrets
import shutil
import signal
import threading
import time
from contextlib import suppress
import subprocess
import sys
from pathlib import Path

from delivery.process_observer import snapshot, tree
from lib.host_discovery import HOSTS


class HostError(RuntimeError):
    def __init__(self, reason, usage=None):
        super().__init__(reason)
        self.usage = usage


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


def isolate_writes(args, host, directory, temp=None):
    if host == "codex":
        return args
    if sys.platform != "darwin":
        raise HostError("host_isolation_unavailable")
    root = json.dumps(str(directory.resolve()), ensure_ascii=False)
    inputs = json.dumps(str((directory / "inputs").resolve()), ensure_ascii=False)
    temp_rule = f' (subpath {json.dumps(str(temp))})' if temp else ""
    profile = (f'(version 1) (allow default) (deny file-write*)'
               f' (allow file-write* (subpath {root}){temp_rule} (literal "/dev/null"))'
               f' (deny file-write* (subpath {inputs}))')
    return ["/usr/bin/sandbox-exec", "-p", profile, *args]


def session_id(run):
    return "ses_" + run["run_id"]


def cleanup_run(executable, run, env, workspace):
    if run["host"] == "opencode":
        if (data := workspace.parent / "data").is_dir():
            env = {**env, "XDG_DATA_HOME": str(data)}
        result = subprocess.run(
            [executable, "session", "delete", "--standalone", session_id(run)],
            cwd=workspace, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=20)
        if result.returncode:
            raise HostError("host_cleanup_pending")


def command(executable, run, env, workspace, home, *, temp=None):
    host, model = run["host"], run["model"]
    directory = scratch(home, run)
    cleanup = functools.partial(cleanup_run, executable, run, env, workspace)
    if temp:
        env.update(TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    elif host != "codex":
        temp = directory / "tmp"
        temp.mkdir(mode=0o700)
        env["TMPDIR"] = str(temp)
    if host == "pi":
        config = directory / "pi"
        source = Path(env.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi/agent")
        copy_config(source, config, ("auth.json", "models.json", "settings.json"))
        env["PI_CODING_AGENT_DIR"] = str(config)
        provider, model_id = model.split("/", 1)
        flags = ["--provider", provider, "--model", model_id, "--mode", "rpc", "--no-session",
                 "--no-approve", "--no-mcp", "--no-context-files", "--no-skills", "--no-prompt-templates",
                 "--offline", "--tools", "read,bash,edit,write,grep,find,ls"]
        reader = functools.partial(pi, provider=provider, model=model_id)
    elif host == "codex":
        flags = ["exec", "--json", "--ephemeral", "--skip-git-repo-check", "--sandbox", "workspace-write",
                 "-c", 'approval_policy="never"', "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                 "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                 "-c", f"sandbox_workspace_write.writable_roots={json.dumps([str(temp)] if temp else [])}",
                 "-m", model, "-"]
        reader = functools.partial(print_result, host=host)
    elif host == "claude":
        config = directory / "claude"
        source = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        copy_config(Path.home(), config, (".claude.json",))
        copy_config(source, config, (".claude.json", ".credentials.json", "settings.json"))
        env["CLAUDE_CONFIG_DIR"] = str(config)
        flags = ["--print", "--output-format", "stream-json", "--verbose", "--no-session-persistence", "--strict-mcp-config",
                 "--setting-sources", "user", "--permission-mode", "dontAsk",
                 "--allowedTools", "Read,Write,Edit,Glob,Grep,Bash", "--model", model]
        reader = functools.partial(print_result, host=host)
    elif host == "opencode":
        data = directory / "data"
        data.mkdir(mode=0o700)
        previous = Path(env.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        copy_config(previous / "opencode", data / "opencode", ("auth.json",))
        env.update(XDG_DATA_HOME=str(data), XDG_STATE_HOME=str(directory / "state"),
                   XDG_CACHE_HOME=str(directory / "cache"))
        flags = ["run", "--standalone", "--archived", "--format", "json", "--auto", "--title", "Office temporary Work",
                 "--session", session_id(run), "--model", model]
        reader = functools.partial(print_result, host=host)
    elif host == "dsh":
        source = Path(env.get("DSH_HOME") or Path.home() / ".dsh")
        copy_config(source, directory, (".credentials.yaml", ".anonymous-user-id"))
        env["DSH_HOME"] = str(directory)
        provider, model_id = model.split("/", 1)
        model_patch = directory / "office-model.yml"
        model_patch.write_text(
            "- id: agent-default-model\n  config:\n    provider: " + json.dumps(provider)
            + "\n    model: " + json.dumps(model_id) + "\n- id: session-title-llm\n  disabled: true\n")
        custom = source / "profiles" / "headless" / "cordis.patch.yml"
        flags = ["--profile", "headless", *(["--patch", str(custom)] if custom.is_file() else []),
                 "--patch", str(model_patch), "--approval-policy", "never", "--json", "-"]
        reader = functools.partial(print_result, host=host)
    elif host == "agy":
        source = Path(env.get("HOME") or Path.home()) / ".gemini"
        copy_config(source, directory, ("config/config.json", "antigravity-cli/settings.json",
                                        "antigravity-cli/installation_id", "antigravity-cli/jetski_state.pbtxt",
                                        "antigravity/installation_id", "antigravity/antigravity_state.pbtxt",
                                        "oauth_creds.json", "google_accounts.json"))
        flags = ["acp", "--stdio", "--gemini-dir", str(directory)]
        reader = functools.partial(agy, model=model, workspace=str(workspace))
    else:
        raise HostError("host_unavailable")
    return [executable, *flags], reader, cleanup


def copy_config(source, dest, names):
    for name in names:
        src = source / name
        if src.is_file():
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            target.chmod(0o600)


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
    started = False

    def events():
        nonlocal deadline, started
        for event in records(child.stdout):
            started = True
            deadline = time.monotonic() + idle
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
            before = snapshot() if started else None
            if before and child.pid in before and not done.wait(1):
                after = snapshot() or {}
                processes = (tree(before, child.pid) - {child.pid}) & after.keys()
                if any(after[pid][1] == before[pid][1] and after[pid][3] > before[pid][3] for pid in processes):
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
                raise HostError(reason, getattr(exc, "usage", None)) from exc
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
        values = (plus(usage.get("input_tokens"), usage.get("cache_creation_input_tokens")),
                  usage.get("output_tokens"), usage.get("cache_read_input_tokens"))
    elif host == "pi":
        values = (plus(usage.get("input"), usage.get("cacheWrite")), usage.get("output"), usage.get("cacheRead"))
    elif host == "opencode":
        cache = usage.get("cache") or {}
        values = (plus(usage.get("input"), cache.get("write")),
                  plus(usage.get("output"), usage.get("reasoning")), cache.get("read"))
    else:
        values = (plus(usage.get("inputTokens"), usage.get("cacheWriteTokens") if host == "dsh" else None),
                  usage.get("outputTokens"),
                  usage.get("cacheReadTokens" if host == "dsh" else "cachedReadTokens"))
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
    if (selected.get("provider"), selected.get("id")) != (provider, model):
        raise HostError("model_unavailable")
    send(child, {"id": "work", "type": "prompt", "message": prompt})
    answers, last = [], None
    for event in events:
        kind = event.get("type")
        if kind == "agent_end":
            current = [m for m in event.get("messages", ()) if m.get("role") == "assistant"]
            answers.extend(current)
            last = current[-1] if current else None
        elif kind == "agent_settled":
            usage = sum_usage("pi", (m.get("usage") for m in answers))
            if event.get("aborted") or not last or last.get("stopReason") != "stop":
                raise HostError("model_failed", usage)
            raw = "".join(c["text"] for c in last.get("content", ()) if c.get("type") == "text")
            return raw, usage
        elif event.get("id") == "work" and (event.get("success") is False
                                             or (event.get("data") or {}).get("disposition") == "handled"):
            raise HostError("model_failed")
    raise HostError("host_ended", sum_usage("pi", (m.get("usage") for m in answers)))


def print_result(child, prompt, stream=None, *, host):
    child.stdin.write(prompt)
    child.stdin.close()
    events, messages = [], []
    terminal = {
        "claude": lambda e: e.get("type") == "result",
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
        event = events[-1] if events else {}
        usage = normalized(host, event.get("usage"))
        if event.get("is_error") or event.get("subtype") != "success":
            raise HostError("model_failed", usage)
        return event.get("result") or "", usage
    if host == "dsh":
        final = next((e for e in reversed(events) if e.get("type") == "final"), {})
        usage = sum_usage(host, (e.get("usage") for e in events if e.get("phase") == "step_end"))
        if child.returncode or final.get("reason", {}).get("kind") != "completed":
            raise HostError("model_failed", usage)
        return final.get("text") or "", usage
    if host == "codex":
        messages = [e["item"]["text"] for e in events if e.get("type") == "item.completed"
                    and e.get("item", {}).get("type") == "agent_message"]
        tail = next((e for e in reversed(events) if e.get("type") in ("turn.completed", "turn.failed")), {})
        usage = normalized(host, tail.get("usage"))
        if child.returncode or tail.get("type") != "turn.completed" or not messages:
            raise HostError("model_failed", usage)
        return messages[-1], usage
    usage = sum_usage(host, (e.get("part", {}).get("tokens") for e in events if e.get("type") == "step_finish"))
    tail = events[-1] if events else {}
    if child.returncode or not messages or tail.get("type") != "step_finish" or not terminal(tail):
        raise HostError("model_failed", usage)
    return "\n".join(messages), usage


def agy(child, prompt, stream=None, *, model, workspace):
    events = records(child.stdout) if stream is None else stream
    chunks = []

    def call(i, method, params):
        send(child, {"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        for event in events:
            if event.get("id") == i and "method" not in event:
                if "error" in event:
                    raise HostError("model_unavailable" if i == 3 else "model_failed")
                return event.get("result", {})
            if event.get("method") == "session/update":
                update = event.get("params", {}).get("update", {})
                content = update.get("content", {})
                if update.get("sessionUpdate") == "agent_message_chunk" and content.get("type") == "text":
                    chunks.append(content.get("text", ""))
            if event.get("method") == "session/request_permission":
                params = event.get("params", {})
                allowed = params.get("toolCall", {}).get("kind") in ("read", "edit", "execute", "search")
                option = next((x for x in params.get("options", ()) if x.get("kind") == "allow_once"), None)
                outcome = {"outcome": "selected", "optionId": option["optionId"]} if allowed and option else {
                    "outcome": "cancelled"}
                send(child, {"jsonrpc": "2.0", "id": event["id"], "result": {"outcome": outcome}})
        raise HostError("host_ended")

    call(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    session = call(2, "session/new", {"cwd": workspace, "mcpServers": []})
    ident = {"sessionId": session["sessionId"]}
    models = session.get("models", {})
    if model != models.get("currentModelId"):
        call(3, "session/set_model", {**ident, "modelId": model})
    result = call(4, "session/prompt", {**ident, "prompt": [{"type": "text", "text": prompt}]})
    usage = normalized("agy", result.get("usage"))
    if result.get("stopReason") != "end_turn":
        raise HostError("model_failed", usage)
    return "".join(chunks), usage
