"""Shared tools: what one session made, registered once and usable by every session on this Mac.

A tool is one row: what it does, its parameters, how it runs (a command, a URL, or a tool of an MCP server), the
service it needs, and who looks after it. Office keeps the rows, runs the tools (`shared_runs`), and writes one
Skill that lists them all. Sessions get two Office tools, to run one and to register one.

Office runs a tool outside the limits its session works under, so nothing of a registration runs before somebody
approved how it runs. That is a request like any other (`handover`), and the trial follows the yes.
"""
import json
import os
import re
import secrets
import shlex
import sqlite3
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial
from pathlib import Path

from lib import host_discovery, managed_skills, project_tree, shared_runs, work_result
from lib.log import log
from lib.managed_mcp import bare_launcher, looks_private
from lib.shared_services import Services
from storage import PROJECT_ARCHIVE_PREFIX, StorageError, _atomic_config_write

SKILL = managed_skills.SHARED_TOOLS
CALL, REGISTER = "office_shared_tool_call", "office_shared_tool_register"
TEXT = json.loads(Path(__file__).with_name("shared_tools_text.json").read_text(encoding="utf-8"))
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
PARAMETER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")
TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}
DESCRIPTION_LIMIT = 200
WAIT = 45                       # A host gives up on a tool call after about a minute.
KEEP = 86400                    # How long a finished run can still be asked for.
RUNNING = "shared_tool.run:"    # A run whose caller was told to go on without it, until its letter is out.
HOW = ("run", "service", "params")          # What somebody approves. The rest can be changed freely.
#: Emptied by the system or by the tool that made them, so nothing there lasts.
TEMPORARY = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp", "/var/folders", "/private/var/folders",
             "~/Library/Caches", "~/.Trash")


def _say(key, **fields):
    entry = TEXT["say"][key]
    return tuple(entry[lang].format(**fields) for lang in ("zh", "en"))


# ------------------------------------------------------------------ rows
def _tool(row):
    return {**{key: row[key] for key in ("name", "version", "maintainer", "registered_by", "registered_at", "updated_at")},
            "enabled": bool(row["enabled"]), "off_in": json.loads(row["off_json"]), "used": json.loads(row["used_json"]),
            **json.loads(row["spec_json"])}


def load(conn, name=None):
    rows = conn.execute("SELECT * FROM shared_tools WHERE removed_at IS NULL AND (? IS NULL OR name=?) ORDER BY name", (name, name))
    return [_tool(row) for row in rows]


def _projects(conn, actor):
    """The active projects this person has a position in."""
    mine = sorted(work_result.principals(conn, actor))
    marks = ",".join("?" * len(mine))
    return {row[0] for row in conn.execute(
        f"SELECT project_ref FROM position_holders WHERE project_ref IS NOT NULL AND (holder IN ({marks}) OR position IN ({marks}))"
        " AND NOT EXISTS(SELECT 1 FROM meta WHERE k=?||project_ref)", (*mine, *mine, PROJECT_ARCHIVE_PREFIX))}


def _off_here(conn, tool, projects):
    """Off in every project this person is in. What is off in a project is off in those under it. Someone in no project is not affected."""
    return bool(projects) and projects <= project_tree.under(conn, tool["off_in"])


def visible(conn, actor):
    projects = _projects(conn, actor)
    return [tool for tool in load(conn) if tool["enabled"] and not _off_here(conn, tool, projects)]


def maintained_by(conn, actor):
    mine = work_result.principals(conn, actor)
    return [tool["name"] for tool in load(conn) if tool["maintainer"] in mine]


def keeper(core, conn, tool):
    """(who, state): ok; vacant, the position has nobody in it now; gone, it was retired; none."""
    who = tool["maintainer"]
    if not who:
        return None, "none"
    row = conn.execute("SELECT holder FROM position_holders WHERE position=?", (who,)).fetchone()
    if row is None:
        return (who, "ok") if core._is_registered_principal(who, conn) and not core._is_position_address(conn, who) else (who, "gone")
    if not core._position_exists(conn, who):
        return who, "gone"
    return who, "ok" if row["holder"] else "vacant"


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def plain(value):
    return value if isinstance(value, str) else _json(value)


def files(command, cwd):
    """The files a command is made of. The program itself only when it names no other: node or launchctl says nothing about the tool."""
    program, *rest = [(part, os.path.join(cwd or "", part)) for part in command]
    found = lambda words: [path for part, path in words if part.startswith("/") and os.path.exists(path) or cwd and os.path.isfile(path)]
    return found(rest) or found([program])


def short(description):
    """The first clause, for a line that names every tool."""
    clause = re.split(r"[，。；,;]|\. |\.$", description, maxsplit=1)[0].strip()
    return clause if len(clause) <= 40 else clause[:39] + "…"


# ------------------------------------------------------------------ asking for approval
def _how(spec):
    """What a yes is about. The parameters of an MCP tool come from its server, so they are not part of it."""
    return [spec.get(key) or None for key in HOW if key != "params" or "mcp" not in spec["run"]]


def _how_facts(spec, locale):
    """How a tool runs, as (what it is, the thing itself, whether it is code). Commands are given in full."""
    run, service = spec["run"], spec.get("service") or {}
    command = lambda parts: " ".join(shlex.quote(part) if not part or re.search(r"\s", part) else part for part in parts or ())
    found = [("url", f"{run['method']} {run['url']}" if "url" in run else ""), ("command", command(run.get("command"))),
             ("mcp", command(run.get("mcp"))), ("tool", run.get("tool")), ("cwd", run.get("cwd")), ("check", service.get("check")),
             ("start", command(service.get("start"))), ("stop", command(service.get("stop"))), ("service_cwd", service.get("cwd")),
             ("params", "\n".join(line.removeprefix("- ").replace("`", "", 2) for line in _parameter_lines(spec["params"], locale)) if spec.get("params") else "")]
    return [(TEXT["ask"][key][locale], value, key != "params") for key, value in found if value]


def facts(conn, name, params, locale):
    """What a request to register or change a tool asks for. Letters, the phone and the App all show this."""
    locale, words = "zh" if locale == "zh" else "en", TEXT["ask"]
    old = next(iter(load(conn, name)), None)
    out = [(words["update"][locale], words["version"][locale].format(version=old["version"]), False)] if old else []
    was = {what: (value, code) for what, value, code in _how_facts(old, locale)} if old else {}
    for what, value, code in _how_facts(params, locale):
        before = was.pop(what, None)                    # What changes stands next to what it is now.
        if old and before != (value, code):
            out += [(words["now"][locale].format(what=what), *before)] if before else []
            what = words["after"][locale].format(what=what)
        out.append((what, value, code))
    out += [(words["now"][locale].format(what=what), *before) for what, before in was.items()]
    if params.get("test_args"):
        out.append((words["example"][locale], plain(params["test_args"]), True))
    if params.get("maintainer"):
        out.append((words["maintainer"][locale], str(params["maintainer"]), False))
    return [{"label": what, "value": value, "code": code} for what, value, code in out]


def asked(conn, name, params, locale, session):
    """The same in a letter. A session is also told what to look at before it says yes."""
    lang = "zh" if locale == "zh" else "en"
    lines = [fact["label"] + TEXT["skill"]["colon"][lang] + ("\n" if "\n" in fact["value"] else "") + fact["value"]
             for fact in facts(conn, name, params, locale)]
    return "\n".join([*lines, *([TEXT["ask"]["check_it"][lang]] if session else [])])


def approve(conn, ref, name, actor):
    """Somebody said yes. Noted in the same transaction, so that a restart before the trial is reported too."""
    row = conn.execute("SELECT applicant FROM handover_requests WHERE request_ref=?", (ref,)).fetchone()
    conn.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                 (RUNNING + ref, json.dumps({"name": name, "actor": row["applicant"] if row else actor, "asked": True})))
    return {"op": "shared_tool.register", "name": name, "trial": "started"}


# ------------------------------------------------------------------ the Skill
def _parameter_lines(params, locale):
    if not params:
        return [TEXT["skill"]["no_params"][locale]]
    words = TEXT["skill"]
    lines = []
    for name, spec in params.items():
        need = (words["default"][locale].format(value=_json(spec["default"])) if spec.get("default", "") != ""
                else words["optional" if "default" in spec or spec.get("optional") else "required"][locale])
        choices = words["choices"][locale].format(values=" / ".join(map(str, spec["enum"]))) if spec.get("enum") else ""
        lines.append(f"- `{name}` ({spec['type']}, {need}{choices}){words['colon'][locale]}{spec['description']}")
    return lines


def _keeper_line(who, state, locale):
    return TEXT["skill"]["keeper"][state][locale].format(who=who)


def skill_text(core, conn, locale):
    """The Skill is there even with no tools: it is how a session learns that it can register one."""
    tools = [tool for tool in load(conn) if tool["enabled"]]
    words = {key: value[locale] for key, value in TEXT["skill"].items() if locale in value}
    names = words["and"].join(f"{tool['name']} ({short(tool['description'])})" for tool in tools)
    description = (words["description"].format(names=names if len(names) <= 700 else words["and"].join(tool["name"] for tool in tools)[:700])
                   if tools else words["description_none"])
    projects = dict(conn.execute("SELECT project_ref, name FROM projects"))
    out = ["---", "name: " + SKILL, "description: " + json.dumps(description, ensure_ascii=False), "---", "", words["intro"], "", *([] if tools else [words["none"], ""])]
    for tool in tools:
        everywhere_off = project_tree.under(conn, tool["off_in"])
        off = [name or ref for ref, name in projects.items() if ref in everywhere_off]
        out += ["## " + tool["name"], "", tool["description"], "", *_parameter_lines(tool["params"], locale),
                words["example"].format(args=json.dumps(tool["example"], ensure_ascii=False)),
                _keeper_line(*keeper(core, conn, tool), locale),
                words["made_by"].format(who=core._shown_as(conn, tool["registered_by"]), at=tool["registered_at"][:10], version=tool["version"])]
        if off:
            out.append(words["off_in"].format(projects=words["and"].join(off)))
        out.append("")
    return "\n".join([*out, words["guide"]]) + "\n"


# ------------------------------------------------------------------ what may be registered
class Registration:
    """Checks one registration and says what to change. `refuse` raises Core's refusal."""

    def __init__(self, core):
        self.core = core

    def refuse(self, key, code="invalid_request", **fields):
        zh, en = _say(key, **fields)
        return self.core.CoreError(code, zh, en=en, reason_code=key)

    def description(self, value):
        if not isinstance(value, str) or not value.strip():
            raise self.refuse("description_required")
        value = " ".join(value.split())
        if len(value) > DESCRIPTION_LIMIT:
            raise self.refuse("description_long", limit=DESCRIPTION_LIMIT, count=len(value))
        return value

    def parameters(self, given):
        """{name: {type, description, default | optional, enum}}. JSON Schema, as an MCP server gives it, is read too."""
        if given in (None, {}, []):
            return {}
        if not isinstance(given, dict):
            raise self.refuse("params_shape")
        needed = None
        if isinstance(given.get("properties"), dict) and given.get("type", "object") == "object":
            needed, given = given.get("required") or [], given["properties"]
        out = {}
        for name, spec in given.items():
            spec = {"description": spec} if isinstance(spec, str) else spec
            if not PARAMETER.fullmatch(str(name)) or not isinstance(spec, dict):
                raise self.refuse("params_shape")
            kind = spec.get("type", "string")
            kind = next((one for one in kind if one != "null"), "string") if isinstance(kind, list) else kind
            if kind not in TYPES:
                raise self.refuse("param_type", name=name, types=", ".join(TYPES))
            about = spec.get("description")
            if not isinstance(about, str) or not about.strip():
                if needed is None:
                    raise self.refuse("param_description", name=name)
                about = str(spec.get("title") or name)
            made = {"type": kind, "description": " ".join(about.split())}
            if isinstance(spec.get("enum"), list) and spec["enum"]:
                made["enum"] = spec["enum"]
            if spec.get("default") == "" and kind != "string":
                made["optional"] = True             # How a command keeps "may be left out" (see `fits`).
            elif spec.get("default") is not None:
                made["default"] = self.value(name, made, spec["default"])
            elif spec.get("optional") is True or spec.get("required") is False or needed is not None and name not in needed:
                made["optional"] = True
            out[name] = made
        return out

    def command(self, value, cwd, what):
        """A program and its arguments. No shell reads it, so what only a shell understands is refused."""
        if isinstance(value, str):
            if re.search(r"[|<>;&`$]", value):
                raise self.refuse("needs_script", what=what)
            try:
                value = shlex.split(value)
            except ValueError:
                raise self.refuse("needs_script", what=what) from None
        if not isinstance(value, list) or not value or not all(isinstance(part, str) for part in value) or not value[0].strip():
            raise self.refuse("command_shape", what=what)
        value = [os.path.expanduser(part) if part.startswith("~/") else part for part in value]
        if "/" in value[0] and not value[0].startswith("/") and not cwd:
            raise self.refuse("full_path", path=value[0])
        if bare_launcher(value[0], value[1:]):
            raise self.refuse("command_shape", what=what)
        found = shared_runs.program(value, cwd)
        if found is None:
            raise self.refuse("no_program", program=value[0])
        for part in (found, *value[1:]):
            self.lasting(part)
        if any(map(looks_private, value[1:])):
            raise self.refuse("secret", what=what)
        return value

    def folder(self, value):
        if value in (None, ""):
            return None
        path = os.path.expanduser(value) if isinstance(value, str) else ""
        if not path.startswith("/") or not Path(path).is_dir():
            raise self.refuse("no_folder", path=value)
        self.lasting(path)
        return path

    def lasting(self, part):
        """Refuse a file that will be gone tomorrow."""
        if not part.startswith("/") or not os.path.lexists(part):
            return
        path = Path(part)
        for root in map(os.path.expanduser, TEMPORARY):
            if path.is_relative_to(root) or path.resolve().is_relative_to(root):
                raise self.refuse("temporary_place", path=part)
        if "/.claude/worktrees/" in part + "/":
            raise self.refuse("temporary_place", path=part)

    def address(self, value, what):
        if not isinstance(value, str) or not re.match(r"https?://[^\s/]", value):
            raise self.refuse("url_shape", what=what)
        if looks_private(re.sub(r"[?&]", " ", value)) or re.search(r"://[^/\s]*@", value):
            raise self.refuse("secret", what=what)
        return value

    def only(self, given, known, what):
        if not isinstance(given, dict):
            raise self.refuse("object_shape", what=what, known=", ".join(known))
        if extra := sorted(given.keys() - set(known)):
            raise self.refuse("unknown_fields", what=what, extra=", ".join(extra), known=", ".join(known))

    def run(self, given):
        self.only(given, ("command", "url", "method", "mcp", "tool", "cwd"), "run")
        kinds = [kind for kind in ("command", "url", "mcp") if given.get(kind)]
        if len(kinds) != 1:
            raise self.refuse("run_shape")
        kind, cwd = kinds[0], self.folder(given.get("cwd"))
        if kind == "url":
            method = str(given.get("method") or "POST").upper()
            if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                raise self.refuse("run_shape")
            return {"url": self.address(given["url"], "run.url"), "method": method}
        made = {kind: self.command(given[kind], cwd, "run." + kind), **({"cwd": cwd} if cwd else {})}
        if kind == "mcp":
            if not isinstance(given.get("tool"), str) or not given["tool"].strip():
                raise self.refuse("mcp_tool")
            made["tool"] = given["tool"].strip()
        return made

    def service(self, given):
        if given in (None, {}):
            return None
        self.only(given, ("check", "start", "stop", "cwd"), "service")
        if given.get("stop") and not given.get("start"):
            raise self.refuse("stop_alone")
        cwd = self.folder(given.get("cwd"))
        return {"check": self.address(given.get("check"), "service.check"),
                **{key: self.command(given[key], cwd, "service." + key) for key in ("start", "stop") if given.get(key)},
                **({"cwd": cwd} if cwd else {})}

    def fits(self, spec):
        """Every parameter goes somewhere, and a command always has something to put in each place."""
        if "command" not in spec["run"]:
            return
        placed = set(shared_runs.PLACE.findall(" ".join(spec["run"]["command"][1:])))
        for name, param in spec["params"].items():
            if name not in placed:
                raise self.refuse("param_unused", name=name)
            if param.pop("optional", False):
                param["default"] = ""               # Left out, its place in the command is an empty string.

    def value(self, name, param, value):
        """The value as its type, forgiving what models write: a number or a list inside a string."""
        kind = param["type"]
        if isinstance(value, str) and kind != "string":
            try:
                value = json.loads(value.lower() if kind == "boolean" else value)
            except ValueError:
                pass
        if kind == "string" and isinstance(value, (int, float)):
            value = json.dumps(value)
        if kind == "integer" and isinstance(value, float) and value.is_integer():
            value = int(value)
        if not isinstance(value, TYPES[kind]) or isinstance(value, bool) and kind in ("integer", "number"):
            raise self.refuse("arg_type", name=name, type=kind)
        if param.get("enum") and value not in param["enum"]:
            raise self.refuse("arg_choice", name=name, choices=", ".join(map(str, param["enum"])))
        return value

    def arguments(self, tool, given, locale):
        """What the caller filled in, with defaults. A wrong call gets the parameters back, so the next one is right."""
        if isinstance(given, str):
            try:
                given = json.loads(given)
            except ValueError:
                pass
        given = {} if given is None else given
        params = tool["params"]
        table = "\n".join(_parameter_lines(params, locale))
        if not isinstance(given, dict):
            raise self.refuse("args_shape", table=table)
        if extra := sorted(given.keys() - params.keys()):
            raise self.refuse("args_unknown", names=", ".join(extra), table=table)
        given = {name: value for name, value in given.items() if value is not None}
        if missing := [name for name, spec in params.items() if name not in given and "default" not in spec and not spec.get("optional")]:
            raise self.refuse("args_missing", names=", ".join(missing), table=table)
        return {name: self.value(name, spec, given[name]) if name in given else spec["default"]
                for name, spec in params.items() if name in given or "default" in spec}


# ------------------------------------------------------------------ runs
class Run:
    """One run in the background. Its caller waits a while, then gets its number and later a letter.

    The trial of an approved registration has the number of its request, and nobody waits for it."""

    def __init__(self, name, actor, key, service, asked=None):
        self.id, self.name, self.actor, self.key = asked or "run-" + secrets.token_hex(4), name, actor, key
        self.service = service["check"] if service else None
        self.stop, self.done = threading.Event(), threading.Event()
        self.waiting, self.parked, self.ended, self.asked = 0, bool(asked), None, asked
        self.result = self.error = None


class SharedTools:
    """The daemon's side: answers the shared tool operations, runs the tools, and keeps the Skill current."""

    def __init__(self, core, endpoint, rearm, log):
        self.core, self.endpoint, self.rearm, self.log = core, endpoint, rearm, log
        self.rules = Registration(core)
        self.lock, self.skill_lock = threading.Lock(), threading.Lock()
        self.runs = {}
        self.stopping = False
        self.services = Services(core, lambda: list(self.runs.values()), log)

    # ---- requests
    def request(self, req, ctx):
        actions = {
            "shared_tool.call": (self.call, {"name", "args", "run_id"}),
            "shared_tool.register": (self.register, {"name", "description", "params", "run", "service", "maintainer",
                                                     "test_args", "expected_version", "remove"}),
            "shared_tool.list": (self.inventory, set()),
            "shared_tool.set": (self.set, {"name", "enabled", "maintainer", "remove", "running", "project_ref"}),
        }
        try:
            action, fields = actions.get(req["op"], (None, set()))
            extra = sorted(req.keys() - fields - {"op", "act_key"})
            if action is None or extra:
                raise self.rules.refuse("unknown_fields", what=req["op"], extra=", ".join(extra) or req["op"], known=", ".join(sorted(fields)))
            if action != self.inventory and (not isinstance(req.get("act_key"), str) or not req["act_key"]):
                raise self.core.CoreError("invalid_request", "act_key 必填", en="act_key is required")
            return {"ok": True, "result": self.core._with_pending(ctx, lambda: action(req, ctx["actor"]))}
        except (self.core.CoreError, work_result.ResultRefused) as exc:
            return self.endpoint.refused(exc)
        except StorageError as exc:
            return self.endpoint.refused(self.core.CoreError(exc.code, exc.message, en=exc.message_en, **exc.detail))

    def _locale(self, actor=None):
        return "zh" if self.core._locale_of(self.core._config(), actor) == "zh" else "en"

    # ---- calling
    def call(self, req, actor):
        if req.get("run_id"):
            with self.lock:
                run = self.runs.get(req["run_id"])
            if run is None or run.actor != actor:
                raise self.rules.refuse("no_run", "not_found", run_id=req["run_id"])
            return self.wait(run)
        name, locale = req.get("name"), self._locale(actor)
        with self.core._txn(read_only=True) as conn:
            tools = visible(conn, actor)
            if not name:
                return {"tools": [self._brief(conn, tool) for tool in tools]}
            tool = next((tool for tool in tools if tool["name"] == name), None)
            if tool is None:
                known = next(iter(load(conn, name)), None)
                if known is None:
                    raise self.rules.refuse("no_tool", "not_found", name=name, names=", ".join(one["name"] for one in tools) or "-")
                raise self.rules.refuse("off_here" if known["enabled"] else "off", "forbidden", name=name)
        args = self.rules.arguments(tool, req.get("args"), locale)
        return self.wait(self.begin(name, actor, req["act_key"], tool.get("service"), lambda run: self._use(tool, args, actor, run)))

    def _brief(self, conn, tool):
        who, state = keeper(self.core, conn, tool)
        return {**{key: tool[key] for key in ("name", "description", "params", "example")}, "maintainer": "@" + who if state == "ok" else None}

    def _perform(self, name, spec, args, run):
        service = spec.get("service")
        try:
            return shared_runs.perform(name, spec, args, logs=self.services.logs, stop=run.stop,
                                       started=partial(self.services.started, service, False))
        finally:
            if service:
                self.services.later(service["check"])

    def _use(self, tool, args, actor, run):
        try:
            result = self._perform(tool["name"], tool, args, run)
        except shared_runs.Failed as exc:
            if run.stop.is_set():                   # Called off, not broken.
                zh, en = _say("restarted" if self.stopping else "stopped", name=tool["name"])
                raise self.core.CoreError("shared_tool_failed", zh, en=en) from exc
            with self.core._txn() as conn:
                self._note_use(conn, tool["name"], actor, exc)
                broken = self._broken(conn, tool, actor, exc)
            raise broken from exc
        with self.core._txn() as conn:
            self._note_use(conn, tool["name"], actor)
        return {"name": tool["name"], **result, **({} if result["output"] or result.get("saved_files") else
                                                   {"note": _say("no_output")[self._locale(actor) == "en"]})}

    def _note_use(self, conn, name, actor, failed=None):
        row = conn.execute("SELECT used_json FROM shared_tools WHERE name=?", (name,)).fetchone()
        if row is None:
            return
        now, used = time.time(), json.loads(row["used_json"])
        used = {**used, "count": used.get("count", 0) + 1, "at": now, "by": self.core._shown_as(conn, actor),
                **({"error": failed.zh[:600], "error_en": failed.en[:600]} if failed else {"ok_at": now})}
        if not failed:
            used.pop("error", None), used.pop("error_en", None)
        conn.execute("UPDATE shared_tools SET used_json=? WHERE name=?", (json.dumps(used, ensure_ascii=False), name))

    def _broken(self, conn, tool, actor, failed):
        """What went wrong, when it last worked, and who to turn to."""
        who, state = keeper(self.core, conn, tool)
        if state == "ok" and who in work_result.principals(conn, actor):
            state = "you"
        ok_at = tool["used"].get("ok_at")
        how = json.dumps({key: tool[key] for key in ("run", "service") if tool.get(key)}, ensure_ascii=False)
        parts = []
        for at, lang in enumerate(("zh", "en")):
            last = TEXT["say"]["last_ok"][lang].format(at=time.strftime("%Y-%m-%d %H:%M", time.localtime(ok_at))) if ok_at else ""
            parts.append(TEXT["say"]["failed"][lang].format(name=tool["name"], error=(failed.zh, failed.en)[at]) + "\n" + last
                         + TEXT["turn_to"][state][lang].format(who=who, name=tool["name"], version=tool["version"], how=how))
        return self.core.CoreError("shared_tool_failed", parts[0], en=parts[1])

    # ---- runs
    def begin(self, name, actor, key, service, work, asked=None):
        with self.lock:
            now = time.time()
            self.runs = {ref: run for ref, run in self.runs.items() if run.ended is None or now - run.ended < KEEP}
            if again := next((run for run in self.runs.values() if (run.actor, run.key) == (actor, key)), None):
                return again
            if self.stopping:
                raise self.core.CoreError("busy", "邮局正在重启，请稍后再试", en="Office is restarting; try again shortly")
            run = Run(name, actor, key, service, asked)
            self.runs[run.id] = run
        threading.Thread(target=self._work, args=(run, work), daemon=True).start()
        return run

    def _work(self, run, work):
        try:
            run.result = work(run)
        except (self.core.CoreError, work_result.ResultRefused) as exc:
            run.error = exc
        except StorageError as exc:
            run.error = self.core.CoreError(exc.code, exc.message, en=exc.message_en)
        except Exception as exc:                    # noqa: BLE001  Whoever waits must get an answer.
            log(traceback.format_exc())
            run.error = self.core.CoreError("internal", f"{type(exc).__name__}: {exc}")
        run.stop.set()                              # Whoever watches its time limit need not wait any longer.
        with self.lock:
            run.ended = time.time()
            run.done.set()
            unread = run.parked and not run.waiting and not self.stopping
        if unread:
            self._report(run)

    def wait(self, run):
        with self.lock:
            run.waiting += 1
        run.done.wait(WAIT)
        with self.lock:
            run.waiting -= 1
            finished, parked = run.done.is_set(), run.parked
            run.parked = run.parked or not finished
        if not finished:
            if not parked:
                with self.core._txn() as conn:
                    conn.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                                 (RUNNING + run.id, json.dumps({"name": run.name, "actor": run.actor})))
                if run.done.is_set():
                    self._forget(run.id)            # It ended while this was being written down.
            return {"running": True, "name": run.name, "run_id": run.id,
                    "note": _say("still_running", run_id=run.id)[self._locale(run.actor) == "en"]}
        if parked:
            self._forget(run.id)
        if run.error is not None:
            raise run.error
        return run.result

    def _forget(self, run_id):
        with self.core._txn() as conn:
            conn.execute("DELETE FROM meta WHERE k=?", (RUNNING + run_id,))

    def _letter(self, conn, key, actor, ref, **fields):
        self.core.notice_letter(key, [actor], fields, letter_id=f"{key.replace('_', '-')}-{ref}", kind="shared_tool",
                                fact_key=f"{key}:{ref}", conn=conn)

    def _report(self, run):
        """The caller went on without it: tell them by letter, which wakes them."""
        try:
            with self.core._txn() as conn:
                conn.execute("DELETE FROM meta WHERE k=?", (RUNNING + run.id,))
                locale = self._locale(run.actor)
                if run.error is not None:
                    said = run.error.text(locale) if hasattr(run.error, "text") else str(run.error)
                else:
                    said = json.dumps(run.result, ensure_ascii=False)
                key = ("shared_tool_registered" if run.error is None else "shared_tool_not_registered") if run.asked else (
                    "shared_tool_done" if run.error is None else "shared_tool_failed")
                self._letter(conn, key, run.actor, run.id, name=run.name, run_id=run.id, result=said if len(said) <= 4000 else said[:4000] + "…")
            self.rearm()
        except (self.core.CoreError, sqlite3.Error, OSError) as exc:
            self.log(f"shared tool letter failed {run.id}: {exc}")

    def recover(self):
        """After a restart: say which runs were lost, and bring the Skill up to date."""
        with self.core._txn() as conn:
            for row in conn.execute("SELECT k, v FROM meta WHERE k GLOB ?", (RUNNING + "*",)).fetchall():
                run, run_id = json.loads(row["v"]), row["k"].removeprefix(RUNNING)
                if run.get("asked"):
                    said = _say("trial_lost")[self._locale(run["actor"]) == "en"]
                    self._letter(conn, "shared_tool_not_registered", run["actor"], run_id, name=run["name"], run_id=run_id, result=said)
                else:
                    self._letter(conn, "shared_tool_lost", run["actor"], run_id, name=run["name"])
                conn.execute("DELETE FROM meta WHERE k=?", (row["k"],))
        self.services.recover()
        self.refresh()

    def stop(self):
        with self.lock:
            self.stopping = True
            runs = [run for run in self.runs.values() if run.ended is None]
        for run in runs:
            run.stop.set()
        self.services.close()

    def _tidy_services(self, but=None):
        """Services that no tool needs any more are stopped: the App has no place left to do it."""
        with self.core._txn(read_only=True) as conn:
            needed = {tool["service"]["check"] for tool in load(conn) if tool.get("service")}
        self.services.keep_only(needed, but)

    # ---- registering
    def _maintainer(self, conn, value):
        who = str(value or "").strip().lstrip("@")
        if not who or who.lower() == "none":
            return None
        if not core_knows(self.core, conn, who):
            refusal = self.rules.refuse("no_maintainer", "not_found", who=who)
            refusal.detail["no_such"] = who
            raise refusal
        return who

    def _may_change(self, conn, tool, actor):
        who, state = keeper(self.core, conn, tool)
        if state != "ok" or self.core._runs_office(conn, actor):
            return True
        return bool({who, tool["registered_by"]} & work_result.principals(conn, actor))

    def _changing(self, conn, name, version, actor):
        """The registered tool, checked: it is this version, on, and this person's to change. None if there is none."""
        tool = next(iter(load(conn, name)), None)
        if tool is None:
            if version is not None:
                raise self.rules.refuse("no_tool", "not_found", name=name, names=", ".join(one["name"] for one in load(conn)) or "-")
            return None
        if not tool["enabled"]:
            raise self.rules.refuse("off", "forbidden", name=name)
        if version != tool["version"]:
            who, state = keeper(self.core, conn, tool)
            now = json.dumps({key: tool[key] for key in ("description", "params", "run", "service") if tool.get(key)}, ensure_ascii=False)
            raise self.rules.refuse("taken" if version is None else "stale", "conflict" if version is None else "stale", name=name,
                                    version=tool["version"], who="@" + who if state == "ok" else "-", now=now)
        if not self._may_change(conn, tool, actor):
            raise self.rules.refuse("not_yours", "forbidden", name=name, who=tool["maintainer"])
        return tool

    def _checked(self, req, actor):
        """The tool as it would be registered, or what to change. Nothing runs yet."""
        name, version, rules = req.get("name"), req.get("expected_version"), self.rules
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise rules.refuse("name_shape")
        with self.core._txn(read_only=True) as conn:
            old = self._changing(conn, name, version, actor)
            named = {"maintainer": self._maintainer(conn, req["maintainer"])} if "maintainer" in req else {}
        if req.get("remove"):
            if old is None:
                raise rules.refuse("no_tool", "not_found", name=name, names="-")
            return old, None, named, False
        if old is None and (missing := [key for key in ("description", "run") if not req.get(key)]):
            raise rules.refuse("fields_missing", names=", ".join(missing))
        spec = {key: old[key] for key in ("description", "params", "run", "service", "example") if old and old.get(key) is not None}
        for key, read in (("description", rules.description), ("params", rules.parameters), ("run", rules.run), ("service", rules.service)):
            if key in req or key not in spec and key == "params":
                spec[key] = read(req.get(key))
        spec = {key: value for key, value in spec.items() if value is not None}
        asks_server = "mcp" in spec["run"] and "params" not in req and ("run" in req or old is None)
        if asks_server:
            del spec["params"]
        else:
            rules.fits(spec)
            self._example(req, old, spec, actor)
        return old, spec, named, asks_server

    def _example(self, req, old, spec, actor):
        """The arguments of the trial run: as they were given, and complete."""
        given = req.get("test_args", old["example"] if old else {})
        try:
            return given, self.rules.arguments(spec, given, self._locale(actor))
        except self.core.CoreError as exc:
            raise self.rules.refuse("test_args", why=exc.message, why_en=exc.message_en) from exc

    def register(self, req, actor):
        old, spec, named, _ = self._checked(req, actor)
        if spec is None or old and not {*HOW, "test_args"} & req.keys():
            return self._commit(req["name"], spec, actor, req.get("expected_version"), named)
        if not self._approved(req["name"], old, spec):
            return self._ask(req, old, spec, actor)
        return self.wait(self.begin(req["name"], actor, req["act_key"], spec.get("service"), partial(self._try, req, actor)))

    def _approved(self, name, old, spec):
        """It runs as it does now, or as the last yes for it says: one whose trial failed is not asked about again."""
        if old and _how(old) == _how(spec):
            return True
        with self.core._txn(read_only=True) as conn:
            last = conn.execute(
                "SELECT r.state, r.params_json FROM handover_requests r LEFT JOIN shared_tools t ON t.name=r.position"
                " WHERE r.kind='shared_tool' AND r.position=? AND r.state IN ('done','refused')"
                " AND (t.removed_at IS NULL OR r.decided_at>t.removed_at) ORDER BY r.decided_at DESC, r.rowid DESC LIMIT 1", (name,)).fetchone()
        return bool(last and last["state"] == "done" and _how(json.loads(last["params_json"])) == _how(spec))

    def _ask(self, req, old, spec, actor):
        """Hand it to whoever approves. A corrected registration replaces the one still waiting."""
        name = req["name"]
        params = {**{key: spec[key] for key in ("description", *HOW) if key in spec},
                  **{key: req[key] for key in ("maintainer", "test_args", "expected_version") if key in req}}
        if old and old.get("service") and "service" not in spec:
            params["service"] = {}
        made = self.core.request_create(actor, kind="shared_tool", target=name, reason=spec["description"], params=params, act_key=req["act_key"])
        ref = made["request_ref"]
        if made["state"] == "done":                 # The user's own.
            return self.wait(self.approved(ref))
        with self.core._txn(read_only=True) as conn:
            earlier = [row[0] for row in conn.execute("SELECT request_ref FROM handover_requests WHERE kind='shared_tool' AND state='pending'"
                                                      " AND position=? AND applicant=? AND request_ref<>?", (name, actor, ref))]
            route = self.core._request_route(conn, self.core._request_row(conn, ref), self.core._approval_authority(conn))[1]
        for one in earlier:
            with suppress(self.core.CoreError):     # Decided this very moment.
                self.core.request_withdraw(actor, request_ref=one, act_key=f"{req['act_key']}:{one}")
        self.rearm()
        english = self._locale(actor) == "en"
        who = ", ".join("@" + one for one in route)
        who = _say("in_the_app")[english] if self.core._request_user() in route or not route else who if english else f" {who} "
        return {"name": name, "request_ref": ref, "state": "pending", "note": _say("asked", ref=ref, who=who)[english]}

    def approved(self, ref):
        """The yes is on record: try the tool, register it, and write to whoever asked."""
        with self.core._txn(read_only=True) as conn:
            row = self.core._request_row(conn, ref)
            if conn.execute("SELECT 1 FROM meta WHERE k=?", (RUNNING + ref,)).fetchone() is None:
                return None                         # Tried already; the answer to the approval was only repeated.
        req, actor = {"name": row["to_ref"], **json.loads(row["params_json"])}, row["applicant"]
        return self.begin(req["name"], actor, ref, req.get("service"), partial(self._try, req, actor), asked=ref)

    def _try(self, req, actor, run):
        """Run it once with its example, and register it if that works."""
        name = req["name"]
        old, spec, named, asks_server = self._checked(req, actor)
        service = spec.get("service") or {}
        try:
            if service:
                self.services.outdated(service, run)
            if asks_server:
                spec["params"] = self.rules.parameters(shared_runs.mcp_parameters(spec["run"], run.stop))
            given, args = self._example(req, old, spec, actor)
            result = self._perform(name, spec, args, run)
        except shared_runs.Failed as exc:
            self._tidy_services(run)
            zh, en = _say("trial_failed", error=exc.zh)[0], _say("trial_failed", error=exc.en)[1]
            raise self.core.CoreError("shared_tool_failed", zh, en=en) from exc
        spec["example"] = json.loads(given) if isinstance(given, str) else given
        made = {**self._commit(name, spec, actor, req.get("expected_version"), named, tried=True), "trial": result}
        if service.get("start") and service != (old or {}).get("service") and service["check"] not in self.services.ours():
            english = self._locale(actor) == "en"
            if not result.get("service_started"):
                made["note"] += " " + _say("service_was_on")[english]
            elif not service.get("stop"):
                made["note"] += " " + _say("service_left")[english]
        return made

    def _commit(self, name, spec, actor, version, named=None, tried=False):
        """Write the row, unless it changed meanwhile, then tell whoever has to know."""
        now = work_result.now_text(None)
        with self.core._txn() as conn:
            old = self._changing(conn, name, version, actor)
            maintainer = {**(old or {"maintainer": None}), **(named or {})}["maintainer"]
            if spec is None:
                conn.execute("UPDATE shared_tools SET removed_at=?, updated_by=?, updated_at=?, version=version+1 WHERE name=?", (now, actor, now, name))
                made = {"name": name, "removed": True}
            else:
                last = conn.execute("SELECT version FROM shared_tools WHERE name=?", (name,)).fetchone()
                made = {"name": name, "version": (last["version"] if last else 0) + 1}
                body = json.dumps(spec, ensure_ascii=False)
                if old:
                    conn.execute("UPDATE shared_tools SET version=?, spec_json=?, maintainer=?, updated_by=?, updated_at=? WHERE name=?",
                                 (made["version"], body, maintainer, actor, now, name))
                    if tried:                       # It works again: the App stops saying that the last run failed.
                        conn.execute("UPDATE shared_tools SET used_json=json_remove(used_json, '$.error', '$.error_en') WHERE name=?", (name,))
                else:
                    conn.execute("INSERT OR REPLACE INTO shared_tools(name, version, spec_json, maintainer, registered_by, registered_at,"
                                 " updated_by, updated_at) VALUES(?,?,?,?,?,?,?,?)", (name, made["version"], body, maintainer, actor, now, actor, now))
                self._appoint(conn, {**(old or {}), **spec, **made}, maintainer, old and old["maintainer"], actor)
                made["note"] = _say("registered" if old is None else "updated")[self._locale(actor) == "en"]
        if spec is None:
            self._end_runs(name)
        self._tidy_services()
        self.refresh()
        self.rearm()
        return made

    def _appoint(self, conn, tool, who, before, actor):
        """Tell the new maintainer, unless they did it themselves."""
        if not who or who == before or who in work_result.principals(conn, actor):
            return
        by = (_say("the_user")[self._locale(who) == "en"] if actor == self.core._request_user() else self.core._shown_as(conn, actor))
        how = json.dumps({key: tool[key] for key in ("run", "service") if tool.get(key)}, ensure_ascii=False)
        self._letter(conn, "shared_tool_maintainer", who, f"{tool['name']}-{tool['version']}-{secrets.token_hex(3)}", name=tool["name"],
                     who=by, description=tool["description"], how=how, version=tool["version"],
                     maker=self.core._shown_as(conn, tool.get("registered_by") or actor))

    # ---- the App
    def inventory(self, req, actor):
        with self.core._txn(read_only=True) as conn:
            self._user_only(conn, actor)
            tools, rows = load(conn), []
            for tool in tools:
                who, state = keeper(self.core, conn, tool)
                run, service = tool["run"], tool.get("service") or {}
                command = run.get("command") or run.get("mcp")
                paths = [path for words, cwd in ((command, run.get("cwd")), (service.get("start"), service.get("cwd"))) if words
                         for path in files(words, cwd)]
                example = tool["example"] or {}
                rows.append({**{key: tool[key] for key in ("name", "description", "enabled", "off_in", "used", "registered_at")},
                             "maintainer": who, "maintainer_state": state,
                             "registered_by": self.core._shown_as(conn, tool["registered_by"]),
                             "params": [{"name": name, "type": spec["type"], "description": spec["description"],
                                         "default": plain(spec["default"]) if spec.get("default", "") != "" else None,
                                         "example": plain(example[name]) if name in example else None,
                                         "optional": "default" in spec or bool(spec.get("optional")),
                                         "enum": [str(value) for value in spec.get("enum", ())]} for name, spec in tool["params"].items()],
                             "run": command or [run["method"], run["url"]], "run_tool": run.get("tool"), "run_url": "url" in run,
                             "service": {"check": service["check"], "start": service.get("start", []), "stop": service.get("stop", [])} if service else None,
                             "files": list(dict.fromkeys(paths))})
            projects = [{"project_ref": row[0], "name": row[1]} for row in conn.execute(
                "SELECT project_ref, name FROM projects p WHERE NOT EXISTS(SELECT 1 FROM meta WHERE k=?||p.project_ref) ORDER BY rowid",
                (PROJECT_ARCHIVE_PREFIX,))]
            positions = [row[0] for row in conn.execute("SELECT position FROM position_holders ORDER BY position")
                         if self.core._position_exists(conn, row[0])]
        services = {row["service"]["check"]: row["service"] for row in rows if row["service"]}
        if services:
            ours = self.services.ours()
            with ThreadPoolExecutor(max_workers=8) as pool:
                states = dict(zip(services, pool.map(lambda one: self.services.shown(one, ours.get(one["check"])), services.values())))
            for row in rows:
                if row["service"]:
                    row["service"].update(states[row["service"]["check"]])
        return {"items": rows, "projects": projects, "positions": positions}

    def _user_only(self, conn, actor):
        if not self.core._runs_office(conn, actor):
            raise self.core.CoreError("unauthorized_attempt", "只有用户和管理员能做", en="Only the user and the administrator can do this")

    def _known(self, conn, name):
        tool = next(iter(load(conn, name)), None)
        if tool is None:
            raise self.rules.refuse("no_tool", "not_found", name=name, names="-")
        return tool

    def _end_runs(self, name):
        for run in list(self.runs.values()):
            if run.name == name and run.ended is None:
                run.stop.set()

    def set(self, req, actor):
        """One switch in the App: on or off everywhere, on or off in one project, who looks after it, its service started or stopped, remove."""
        params = {key: value for key, value in req.items() if key not in ("op", "act_key")}
        name = req.get("name")
        with self.core._txn(read_only=True) as conn:
            self._user_only(conn, actor)
            tool = self._known(conn, name) if "running" in req else None
        if tool:
            return self._switch_service(tool, req["running"], actor, req["act_key"])

        def act(conn):
            tool = self._known(conn, name)
            project = req.get("project_ref")
            if project:
                if type(req.get("enabled")) is not bool or not conn.execute("SELECT 1 FROM projects WHERE project_ref=?", (project,)).fetchone():
                    raise self.core.CoreError("invalid_request", "项目开关参数无效", en="Invalid project switch")
                off = set(tool["off_in"]) - {project} | (set() if req["enabled"] else {project})
                conn.execute("UPDATE shared_tools SET off_json=? WHERE name=?", (json.dumps(sorted(off)), name))
            elif "enabled" in req:
                conn.execute("UPDATE shared_tools SET enabled=? WHERE name=?", (int(bool(req["enabled"])), name))
            if "maintainer" in req:
                who = self._maintainer(conn, req["maintainer"])
                conn.execute("UPDATE shared_tools SET maintainer=? WHERE name=?", (who, name))
                self._appoint(conn, tool, who, tool["maintainer"], actor)
            if req.get("remove"):
                conn.execute("UPDATE shared_tools SET removed_at=?, version=version+1 WHERE name=?", (work_result.now_text(None), name))
            return {"ok": True, "name": name}
        with self.core._txn() as conn:
            result = self.core.storage.once(conn, actor, "shared_tool.set", req["act_key"], params, None, lambda: act(conn))
        if req.get("remove") or req.get("enabled") is False and not req.get("project_ref"):
            self._end_runs(name)
        self._tidy_services()
        self.refresh()
        self.rearm()
        return result

    def _switch_service(self, tool, on, actor, key):
        service = tool.get("service")
        if type(on) is not bool or not service or on and not service.get("start"):
            raise self.core.CoreError("invalid_request", "这个工具没有邮局能启动的服务", en="This tool has no service that Office can start")
        if not on:
            try:
                self.services.stop(service["check"], service)
            except shared_runs.Failed as exc:
                raise self.core.CoreError("shared_tool_failed", f"{tool['name']}：{exc.zh}".strip(), en=f"{tool['name']}: {exc.en}".strip()) from exc
        elif not self.services.using(service["check"]) or shared_runs.service_state(service["check"]) == "up":
            self.begin(tool["name"], actor, key, service, lambda run: self.services.start(tool, run))
        return {"ok": True, "name": tool["name"]}

    # ---- the Skill
    def refresh(self):
        """Write the Skill again if anything it says has changed, and link it for every tool on this Mac."""
        try:
            with self.skill_lock:
                self._refresh()
        except (self.core.CoreError, managed_skills.NameConflict, sqlite3.Error, OSError) as exc:
            self.log(f"shared tools Skill not updated: {exc}")

    def _refresh(self):
        folder = skill_folder(self.core.home)
        with self.core._txn(read_only=True) as conn:
            text = skill_text(self.core, conn, self._locale())
        file = folder / "SKILL.md"
        if not (file.exists() and file.read_text(encoding="utf-8") == text):
            folder.mkdir(parents=True, exist_ok=True)
            _atomic_config_write(file, text.encode())
        targets, installed = managed_skills._targets(), host_discovery.installed()
        active = [(place, hosts) for place, hosts in targets if any(installed.get(host) for host in hosts)]
        control = managed_skills.ManagedControl(self.core.home, SKILL, folder, active, targets)
        owned = managed_skills._owned_map(self.core.home).get(managed_skills.SCOPE, {}).get(SKILL, {})
        states = managed_skills._link_states(folder, SKILL, active, owned)
        if active and set(states.values()) != {"ours"}:
            with self.core._authority_lock():
                control.write(True)


def skill_folder(home):
    return Path(home) / "shared-resources" / "skills" / SKILL


def core_knows(core, conn, who):
    """Someone who can look after a tool: a position in use, or a registered session. Not the user."""
    if who == core._request_user():
        return False
    return core._position_exists(conn, who) if core._is_position_address(conn, who) else core._is_registered_principal(who, conn)
