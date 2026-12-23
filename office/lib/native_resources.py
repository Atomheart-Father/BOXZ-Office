"""Native Skill inventory and host configuration utilities."""
import hashlib
import contextvars
from contextlib import contextmanager
import json
import os
import re
import tomllib
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path
from time import monotonic

from lib import host_discovery
from storage import _atomic_config_write

# Scoped to the current resource action; ordinary native controls pay no cost.
_resource_write = contextvars.ContextVar("resource_write", default=None)


class ConfigConflict(ValueError):
    """The requested change conflicts with the existing configuration."""


class ConfigWriteError(ConfigConflict):
    """A control failed; the receipt says whether rollback was verified."""

    def __init__(self, message, *, rollback_verified):
        super().__init__(message)
        self.rollback_verified = bool(rollback_verified)
        self.outcome_unknown = not self.rollback_verified


class ConfigSnapshot(dict):
    def __init__(self, paths):
        super().__init__((path, (path.resolve(), _config_bytes(path))) for path in dict.fromkeys(paths))
        self.written = {}
        self.ambiguous = set()
        self.deadline = None

    def remaining(self):
        if self.deadline is None:
            return 60
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError("native resource write timed out")
        return min(seconds, 60)

    def observe(self, path, before, after):
        path = Path(path)
        if path not in self:
            self.ambiguous.add(path)
            return
        expected = self.written.get(path, self[path][1])
        if before != expected:
            self.ambiguous.add(path)
        self.written[path] = after

    @contextmanager
    def writing(self, name, *, deadline=None):
        self.deadline = deadline
        token = _resource_write.set(self)
        try:
            yield
        except Exception as exc:
            failures = _restore_action(self)
            detail = f"{name}: {exc}"
            if failures:
                detail += f"; rollback failed: {failures}"
            raise ConfigWriteError(detail, rollback_verified=not failures) from exc
        finally:
            _resource_write.reset(token)


def _config_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _restore_action(snapshot):
    failures = [f"{path}: changed outside the action snapshot" for path in snapshot.ambiguous if path not in snapshot]
    for path, (original, content) in snapshot.items():
        try:
            if path.resolve() != original:
                raise OSError("configuration path changed during the update")
            current = _config_bytes(path)
            if current == content:
                continue
            if path in snapshot.ambiguous or path not in snapshot.written or current != snapshot.written[path]:
                raise OSError("concurrent or unverified native change; preserving current configuration")
            if path.resolve() != original or _config_bytes(path) != current:
                raise OSError("configuration changed during rollback; preserving current configuration")
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                _atomic_config_write(path, content)
            if path.resolve() != original or _config_bytes(path) != content:
                raise OSError("original configuration could not be verified")
        except OSError as exc:
            failures.append(f"{path}: {exc}")
    return failures


def _recorded_write(path, content):
    observer = _resource_write.get()
    if observer is None:
        return _atomic_config_write(path, content)
    path = Path(path)
    try:
        before = path.read_bytes()
    except FileNotFoundError:
        before = None
    _atomic_config_write(path, content)
    observer.observe(path, before, content)


def _recorded_unlink(path):
    observer = _resource_write.get()
    path = Path(path)
    if observer is None:
        return path.unlink(missing_ok=True)
    try:
        before = path.read_bytes()
    except FileNotFoundError:
        before = None
    path.unlink(missing_ok=True)
    observer.observe(path, before, None)


# The hosts whose own setting can turn one Skill off (MCP adapters live in host_discovery.HOSTS).
HOSTS = ("codex", "claude", "pi", "opencode", "agy")
NAME = re.compile(r"[A-Za-z0-9_-]+\Z")
JSONC_COMMENTS = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/')


def _object(value):
    return value if isinstance(value, dict) else {}


def _jsonc_comment_mask(raw):
    return JSONC_COMMENTS.sub(
        lambda match: match.group() if match.group().startswith('"') else " " * len(match.group()), raw)


def _jsonc_mask(raw):
    masked = _jsonc_comment_mask(raw)

    def trailing(match):
        if match.group().startswith('"'):
            return match.group()
        prefix = masked[:match.start()].rstrip()
        return " " if prefix and prefix[-1] not in "[{," else ","

    return re.sub(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])', trailing, masked)


def _jsonc_set(raw, keys, value):
    """Edit a field without rewriting comments or unrelated settings."""
    masked = _jsonc_mask(raw)
    decoder = json.JSONDecoder()
    field = re.compile(r'\s*("(?:\\.|[^"\\])*")\s*:\s*')
    start = len(masked) - len(masked.lstrip())
    obj = json.loads(masked)
    for index, key in enumerate(keys):
        if not isinstance(obj, dict):
            raise ValueError("expected a configuration object")
        if key not in obj:
            for parent in reversed(keys[index:]):
                value = {parent: value}
            fields = json.dumps(value, indent=2)[1:-1].rstrip()
            return raw[:start + 1] + fields + ("," if obj else "") + "\n" + raw[start + 1:]
        field_start = start + 1
        while match := field.match(masked, field_start):
            _, end = decoder.raw_decode(masked, match.end())
            if json.loads(match[1]) == key:
                start, value_end = match.end(), end
            field_start = re.match(r"\s*,?", masked[end:]).end() + end
        obj = obj[key]
    return raw if obj is value else raw[:start] + json.dumps(value, ensure_ascii=False, indent=2) + raw[value_end:]


def read_document(path):
    """Return raw text for safe rewriting and parsed data, or None data if unreadable."""
    try:
        raw = path.read_text(encoding="utf-8")
        if path.suffix == ".toml":
            return raw, tomllib.loads(raw)
        try:
            data = json.loads(raw)
        except ValueError:
            raw, data = None, json.loads(_jsonc_mask(raw))
        return (raw, data) if isinstance(data, dict) else (None, None)
    except FileNotFoundError:
        return (None, None) if path.is_symlink() else ("", {})
    except (OSError, ValueError):
        return None, None


def _read(path):
    raw, data = read_document(path)
    return raw, {} if data is None else data


def _oc_config(root):
    jsonc = root / "opencode.jsonc"
    return jsonc if jsonc.exists() else root / "opencode.json"


def _toml_change(raw, data, name, key, value, identity=None):
    parts = re.split(r"(?m)(^[ \t]*\[\[?[^\n]+?\]\]?[ \t]*(?:#[^\n]*)?\n)", raw + ("" if raw.endswith("\n") else "\n"))
    seen = False
    for i in range(1, len(parts), 2):
        header = parts[i].strip().split("#", 1)[0].strip()
        if header != name:
            continue
        if identity is not None:
            sample = tomllib.loads(parts[i] + parts[i + 1])
            rule = _object(sample.get("skills")).get("config", [{}])[0]
            if rule.get("path") != identity:
                continue
        rule = re.compile(r"(?m)^([ \t]*" + key + r"[ \t]*=[ \t]*)(true|false)([ \t]*(?:#[^\n]*)?)$")
        parts[i + 1], count = rule.subn(lambda m: m[1] + str(value).lower() + m[3], parts[i + 1])
        if not count:
            parts[i + 1] = f"{key} = {str(value).lower()}\n" + parts[i + 1]
        seen = True
        break
    changed = "".join(parts)
    if not seen:
        assignment = f"path = {json.dumps(identity, ensure_ascii=False)}\n" if identity is not None else ""
        changed += f"\n{name}\n{assignment}{key} = {str(value).lower()}\n"
    if tomllib.loads(changed) != data:
        raise ValueError("unsupported TOML layout")
    return changed


def _in_scope(path, root, resolve=Path.resolve):
    if not path.is_relative_to(root):
        return False
    real_root = resolve(root)
    return resolve(path) == real_root / path.relative_to(root)


@dataclass
class Control:
    path: Path
    root: Path
    family: str
    name: str
    identity: str | None = None

    def change(self, raw, data, enabled, *, render=True):
        if self.family == "codex-skill":
            entries = data.setdefault("skills", {}).setdefault("config", [])
            rule = next((r for r in entries if r.get("path") == self.identity), None)
            if rule is None:
                rule = {"path": self.identity}
                entries.append(rule)
            rule["enabled"] = enabled
            return _toml_change(raw, data, "[[skills.config]]", "enabled", enabled, self.identity)
        if self.family == "codex":
            data.setdefault("mcp_servers", {}).setdefault(self.name, {})["enabled"] = enabled
            return _toml_change(raw, data, f"[mcp_servers.{self.name}]", "enabled", enabled)
        if self.family == "claude-skill":
            overrides = data.setdefault("skillOverrides", {})
            if enabled:
                overrides.pop(self.name, None)
            else:
                overrides[self.name] = "off"
        elif self.family in ("oc-skill", "oc-mcp"):
            rules = data.setdefault("policies", [])
            entry = _oc_deny("skill.use" if self.family == "oc-skill" else "mcp.use", self.name)
            if enabled:
                data["policies"] = [rule for rule in rules if rule != entry]
            else:
                if entry in rules:
                    rules.remove(entry)
                rules.append(entry)
        elif self.family == "pi-skill":
            filters = data.setdefault("skills", [])
            entry = f"-{self.identity}"
            if enabled:
                data["skills"] = [pattern for pattern in filters if pattern != entry]
            elif entry not in filters:
                filters.append(entry)
        elif self.family == "agy-skill":
            names = data.setdefault("exclude", [])
            while self.name in names:
                names.remove(self.name)
            if not enabled:
                names.append(self.name)
        else:
            data.setdefault("mcpServers", {}).setdefault(self.name, {})["enabled"] = enabled
        if render:
            return json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    def prepared(self, enabled):
        if not _in_scope(self.path, self.root):
            raise ValueError("configuration path outside selected scope")
        raw, data = _read(self.path)
        if raw is None:
            raise ValueError("unsupported configuration format")
        return raw, self.change(raw, data, enabled)

    def writable(self, enabled, snapshot):
        raw, data = snapshot
        if raw is None:
            return False
        family = self.family
        if family == "codex-skill":
            rules = _object(data.get("skills")).get("config")
            # An append to an existing array of tables does not change any prior
            # table. Editing a rule or an unusual layout still uses the full check.
            if (self.identity and self.identity.isprintable() and ("skills" not in data or
                    isinstance(rules, list) and all(isinstance(rule, dict) and rule.get("path") != self.identity for rule in rules)
                    and re.search(r"(?m)^[ \t]*\[\[skills\.config\]\][ \t]*(?:#.*)?$", raw))):
                return True
        try:
            if family in ("codex", "codex-skill"):
                self.change(raw, deepcopy(data), enabled, render=False)
            else:
                key = {"claude-skill": "skillOverrides",
                       "oc-skill": "policies", "oc-mcp": "policies", "pi-skill": "skills",
                       "agy-skill": "exclude"}.get(family, "mcpServers")
                self.change(raw, {key: deepcopy(data[key])} if key in data else {}, enabled, render=False)
            return True
        except (OSError, TypeError, AttributeError, ValueError):
            return False

    def write(self, enabled):
        original, updated = self.prepared(enabled)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if _read(self.path)[0] != original:
            raise ValueError("configuration changed")
        _recorded_write(self.path, updated.encode())


def user_home():
    """User HOME under the same isolation rule as every host setting read."""
    isolated = os.environ.get("OFFICE_TEST_ROOT")
    user = Path.home()
    if isolated and not user.resolve().is_relative_to(Path(isolated).resolve()):
        user = Path(isolated) / "user"
    return user


def managed_global_dirs():
    """The two user-level native roots Office maintains shared-Skill links in."""
    configs = home_configs()
    return configs["codex"][2][0], configs["claude"][2][0]


def home_configs():
    """Host config roots and native discovery dirs, shared by inventory and managed links."""
    # Test daemon profiles never consult the machine's actual host settings.
    isolated = os.environ.get("OFFICE_TEST_ROOT")
    user = user_home()
    def location(key, default):
        path = Path(os.environ[key]).expanduser() if os.environ.get(key) else default
        if isolated and not path.resolve().is_relative_to(Path(isolated).resolve()):
            return default
        return path
    codex = location("CODEX_HOME", user / ".codex")
    claude = location("CLAUDE_CONFIG_DIR", user / ".claude")
    pi = location("PI_CODING_AGENT_DIR", user / ".pi/agent")
    oc = location("XDG_CONFIG_HOME", user / ".config") / "opencode"
    agy = user / ".gemini/config"
    return {
        "codex": (codex, codex / "config.toml", [user / ".agents/skills", codex / "skills"]),
        "claude": (claude, (claude if os.environ.get("CLAUDE_CONFIG_DIR") else user) / ".claude.json", [claude / "skills"]),
        "pi": (pi, pi / "mcp.json", [user / ".agents/skills", pi / "skills"]),
        "opencode": (oc, _oc_config(oc), [claude / "skills", user / ".agents/skills", oc / "skills"]),
        # Antigravity 1.6.2: a name in `exclude` here also hides a Skill found in ~/.agents/skills or in a project.
        "agy": (agy, agy / "skills.json", [user / ".agents/skills", agy / "skills",
                                      user / ".gemini/skills", user / ".gemini/antigravity-cli/skills"]),
    }


def _file_identity(path):
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino


def global_config_index():
    """Resolved names and inodes: aliases, projections and hard links are the same file."""
    configs = home_configs()
    paths = [config for _, config, _ in configs.values()]
    paths.extend(configs[host][0] / "settings.json" for host in ("claude", "pi"))
    paths.extend(configs["opencode"][0] / name for name in ("opencode.json", "opencode.jsonc"))
    keys, identities = set(), set()
    for path in dict.fromkeys(paths):
        target = Path(path).expanduser()
        try:
            resolved = target.resolve()
        except OSError:
            resolved = target
        keys.add(str(resolved).casefold())
        identity = _file_identity(target)
        if identity is not None:
            identities.add(identity)
    return frozenset(keys), frozenset(identities)


def is_global_config(path, index=None):
    keys, identities = global_config_index() if index is None else index
    target = Path(path).expanduser()
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    return str(resolved).casefold() in keys or _file_identity(target) in identities


def _oc_project_config(root):
    direct = _oc_config(root)
    nested = _oc_config(root / ".opencode")
    return nested if nested.exists() and not direct.exists() else direct


def _project_configs(root):
    return {
        "codex": (root / ".codex/config.toml", [root / ".agents/skills"]),
        "claude": (root / ".mcp.json", [root / ".claude/skills"]),
        "pi": (root / ".pi/mcp.json", [root / ".agents/skills", root / ".pi/skills"]),
        "opencode": (_oc_project_config(root), [root / ".claude/skills", root / ".agents/skills", root / ".opencode/skills"]),
        "dsh": (None, [root / ".dsh/skills", root / ".agents/skills"]),
        "agy": (root / ".agents/skills.json", [root / ".agents/skills", root / ".agent/skills"]),
    }


def _paths(folder):
    if folder.is_dir():
        # Keep visible top-level links that share skills with another host.
        found = {path for path in folder.glob("*/SKILL.md") if not path.parent.name.startswith(".")}
        for directory, children, files in os.walk(folder):
            children[:] = [name for name in children if not name.startswith(".")]
            if "SKILL.md" in files:
                found.add(Path(directory) / "SKILL.md")
        return found
    return {folder} if folder.name == "SKILL.md" and folder.is_file() else set()


def workspace_skill_sources(workspace_map, installed, read, paths):
    """Find originals in known local workspaces, separate from their use in Office."""
    roots = {root for root in workspace_map.values() if isinstance(root, str)}
    configs = home_configs()
    if installed.get("claude"):
        _, settings = read(configs["claude"][1])
        roots.update(_object(settings.get("projects")))
    if installed.get("codex"):
        _, state = read(configs["codex"][0] / ".codex-global-state.json")
        for project in _object(state.get("local-projects")).values():
            roots.update(path for path in _array(_object(project).get("rootPaths")) if isinstance(path, str))
    test_root = Path(os.environ["OFFICE_TEST_ROOT"]).resolve() if os.environ.get("OFFICE_TEST_ROOT") else None
    home = user_home().resolve()
    workspaces = set()
    sources = {}
    for value in sorted(roots):
        root = Path(value).expanduser()
        if not root.is_absolute():
            continue
        try:
            root = root.resolve()
            if (root in workspaces or root == home or not root.is_dir()
                    or test_root and not root.is_relative_to(test_root)):
                continue
            workspaces.add(root)
            folders = {folder for _, dirs in _project_configs(root).values() for folder in dirs}
            for folder in sorted(folders):
                for file in sorted(paths(folder)):
                    if _in_scope(file, root):
                        sources[file.parent] = root
        except (OSError, RuntimeError):
            continue
    return sources


def _skill_entries(data):
    """The `skills` setting of Pi and OpenCode: a list, or OpenCode's older {"paths": [...]}, which it still reads."""
    skills = data.get("skills")
    return _array(skills.get("paths") if isinstance(skills, dict) else skills)


def _configured_paths(data, root, *, strict=False):
    for entry in _skill_entries(data):
        if isinstance(entry, str) and entry and not entry.startswith(("-", "!", "http:", "https:")):
            try:
                path = Path(entry.removeprefix("+")).expanduser()
            except RuntimeError:
                if strict:
                    raise
                continue
            yield path if path.is_absolute() else root / path


def _stated(front, key):
    """One text a SKILL.md header states: plain, quoted, or folded over several lines."""
    found = re.search(rf"(?m)^{key}[ \t]*:[ \t]*(.*(?:\n[ \t]+.*)*)", front)
    text = " ".join(re.sub(r"^[>|][+-]?\d*(?=\s|$)", "", found[1]).split()) if found else ""
    if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].replace("\\\"", '"') if text[0] == '"' else text[1:-1].replace("''", "'")
    return text.strip() or None


def skill_header(path):
    """The name and description a SKILL.md states, each None when missing."""
    try:
        with path.open(encoding="utf-8") as stream:
            header = stream.read(8192)
    except (OSError, UnicodeError):
        header = ""
    front = header.split("\n---", 1)[0] if header.startswith("---\n") else ""
    return _stated(front, "name"), _stated(front, "description")


def _oc_deny(action, name):
    """The one OpenCode rule Office adds to turn a Skill or MCP off, and removes to turn it on."""
    return {"action": action, "resource": name, "effect": "deny"}


def _oc_policy(data, action, name):
    return next((r for r in reversed(_array(data.get("policies")))
                 if _object(r).get("action") == action and isinstance(r.get("resource"), str)
                 and fnmatchcase(name, r["resource"])), None)


def _oc_skill_control(global_data, local_data, workspace, config, root, name, default):
    action = "skill.use"
    upper = _oc_policy(global_data, action, name)
    own = _oc_policy(local_data if workspace else global_data, action, name)
    policy = upper or own
    enabled = default and (policy is None or policy.get("effect") != "deny")
    exact_deny = _oc_deny(action, name)
    controller = None
    reversible = enabled
    if own == exact_deny:
        scoped = local_data if workspace else global_data
        previous = _oc_policy({"policies": [r for r in _array(scoped.get("policies")) if r != exact_deny]}, action, name)
        reversible = previous is None or previous.get("effect") != "deny"
    if NAME.fullmatch(name) and (not workspace or not upper) and default and reversible:
        controller = Control(config, workspace or root, "oc-skill", name)
    return enabled, controller


def _agy_excludes(entry, folder):
    """A bare name is the folder's name; one with a slash is the end of its path."""
    return isinstance(entry, str) and (str(folder).endswith(entry) if "/" in entry else entry == folder.name)


def dsh_home():
    user_dsh = user_home() / ".dsh"
    root = Path(os.environ["DSH_HOME"]).expanduser() if os.environ.get("DSH_HOME") else user_dsh
    isolated = os.environ.get("OFFICE_TEST_ROOT")
    return user_dsh if isolated and not root.resolve().is_relative_to(Path(isolated).resolve()) else root


def _dsh_reads_all(root):
    """DSH uses every Skill in its folders. Someone may have listed exceptions in its patch file, which Office cannot weigh."""
    patch = root / "profiles" / (os.environ.get("DSH_PROFILE") or "desktop") / "cordis.patch.yml"
    try:
        return "excludedSkills" not in patch.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    except (OSError, UnicodeError):
        return False


def inventory_facts(workspace, writable, read=None, *, installed=None, paths=None, skill_name=None):
    """Group discovered Skills by original file with their actual host membership."""
    # One read per input for this request. Toggle writes still re-read live configuration.
    read = read or cache(_read)
    resolve = cache(Path.resolve)
    paths = paths or cache(_paths)
    listed_skill = cache(lambda path: skill_header(path)[1])
    installed = host_discovery.installed() if installed is None else installed
    global_configs = home_configs()
    dsh_reads_all = False
    if installed.get("dsh"):
        dsh = dsh_home()
        dsh_reads_all = _dsh_reads_all(dsh)
        global_configs["dsh"] = (dsh, None, [dsh / "skills", user_home() / ".agents/skills"])
    project_configs = _project_configs(workspace) if workspace else {}
    global_index = global_config_index() if workspace and writable else (frozenset(), frozenset())
    target_ok = cache(lambda path, root: (not workspace or not is_global_config(path, global_index))
                      and _in_scope(path, root, resolve))
    groups = defaultdict(dict)
    for host, (config_root, config, skill_dirs) in global_configs.items():
        if not installed.get(host):
            continue
        local, local_dirs = project_configs.get(host, (config, []))
        _, global_data = read(config) if config else ("", {})
        _, local_data = read(local) if workspace and local else ("", {})
        oc_layers = False
        if workspace and host == "opencode":
            nested = _oc_config(workspace / ".opencode")
            if local != nested and nested.exists():
                _, nested_data = read(nested)
                local_data = {**local_data, **nested_data,
                              "policies": [*_array(nested_data.get("policies")), *_array(local_data.get("policies"))],
                              "skills": [*_skill_entries(local_data), *_skill_entries(nested_data)]}
                oc_layers = True
        settings = config_root / "settings.json"
        local_settings = workspace / ".claude/settings.local.json" if workspace else settings
        _, user_settings = read(settings) if host == "claude" else ("", {})
        _, project_settings = read(workspace / ".claude/settings.json") if workspace and host == "claude" else ("", {})
        _, actual_settings = read(local_settings) if host == "claude" else ("", {})
        _, pi_settings = read(config_root / "settings.json") if host == "pi" else ("", {})
        _, pi_project = read(workspace / ".pi/settings.json") if workspace and host == "pi" else ("", {})
        if host == "pi":
            skill_dirs += list(_configured_paths(pi_settings, config_root))
            if workspace:
                local_dirs += list(_configured_paths(pi_project, workspace / ".pi"))
        if host == "opencode":
            skill_dirs += list(_configured_paths(global_data, workspace or config_root))
            if workspace:
                local_dirs += list(_configured_paths(local_data, workspace))

        user_skills = set().union(*(paths(folder) for folder in skill_dirs))
        for path in sorted(user_skills.union(*(paths(folder) for folder in local_dirs))):
            name = path.parent.name
            if skill_name is not None and name != skill_name:
                continue
            try:
                real = resolve(path)
            except (OSError, RuntimeError):
                continue
            if not listed_skill(real):
                continue
            if host == "agy" and path not in user_skills and not real.is_relative_to(resolve(workspace)):
                continue  # In a project it ignores a link that leads out of it.
            enabled, control = True, None
            if host == "codex":
                rules = _object(global_data.get("skills")).get("config", [])
                enabled = not any(_object(rule).get("path") == str(path) and _object(rule).get("enabled") is False for rule in _array(rules))
                if not workspace and NAME.fullmatch(name):
                    control = Control(config, config_root, "codex-skill", name, str(path))
            elif host == "claude":
                overrides = {**_object(user_settings.get("skillOverrides")),
                             **_object(project_settings.get("skillOverrides")),
                             **_object(actual_settings.get("skillOverrides"))}
                state = overrides.get(name, "on")
                enabled = state != "off"
                own_state = _object(actual_settings.get("skillOverrides")).get(name)
                inherited = {**_object(user_settings.get("skillOverrides")),
                             **_object(project_settings.get("skillOverrides"))}.get(name, "on")
                if (state in ("on", "off") and (enabled or own_state == "off") and NAME.fullmatch(name)
                        and (not workspace or inherited == "on")):
                    control = Control(local_settings, workspace or config_root, "claude-skill", name)
            elif host == "opencode":
                configured = [*_array(global_data.get("permissions")), *_array(local_data.get("permissions"))]
                matching = [r for r in configured if _object(r).get("action") == "skill"
                            and isinstance(r.get("resource"), str) and fnmatchcase(name, r["resource"])]
                allowed = not matching or matching[-1].get("effect") != "deny"
                enabled, control = _oc_skill_control(global_data, local_data, workspace, local, config_root, name, allowed)
            elif host == "dsh":
                enabled = True if dsh_reads_all else None
            elif host == "agy":
                lists = [_array(data.get("exclude")) for data in ((global_data, local_data) if workspace else (global_data,))]
                hits = [entry for entry in sum(lists, []) if _agy_excludes(entry, path.parent)]
                enabled = not hits
                if NAME.fullmatch(name) and set(hits) <= {name} and not (workspace and name in lists[0]):
                    control = Control(local, workspace or config_root, "agy-skill", name)
            else:
                project_skill = path not in user_skills
                profile = pi_project if project_skill else pi_settings
                filters = _array(profile.get("skills"))
                if project_skill:
                    base = workspace / (".agents" if path.is_relative_to(workspace / ".agents") else ".pi")
                else:
                    agents = skill_dirs[0].parent
                    base = agents if path.is_relative_to(agents) else config_root
                denies = [rule for rule in filters if isinstance(rule, str) and rule.startswith("-")
                          and resolve(base / rule[1:]) in (real, resolve(path.parent))]
                patterned = any(isinstance(rule, str) and rule.startswith("!") for rule in filters)
                enabled = False if denies else None if patterned else True
                # Pi applies project filters to project-discovered skills only.
                if (not workspace or project_skill) and not patterned and (enabled or set(denies) == {f"-{path}"}):
                    cfg = workspace / ".pi/settings.json" if workspace else config_root / "settings.json"
                    control = Control(cfg, workspace or config_root, "pi-skill", name, str(path))
            if host in groups[str(real)] and path.parent.is_symlink():
                continue  # It sees the folder itself too; a link to it is not a second copy.
            groups[str(real)][host] = (name, path, enabled, None if oc_layers else control)

    output, controls, facts = [], {}, {}
    for identity, hosts in groups.items():
        item_id = hashlib.sha256(f"skill\0{identity}".encode()).hexdigest()
        facts[item_id] = {host: hosts[host][2] for host in hosts}
        rows = []
        for host, (name, source, enabled, control) in hosts.items():
            available = bool(writable and control and enabled is not None
                             and target_ok(control.path, control.root)
                             and control.writable(not enabled, read(control.path)))
            if available:
                controls[item_id, host] = (enabled, control)
            rows.append({"host": host, "enabled": enabled, "can_toggle": available,
                         "source": str(source)})
        output.append({"id": item_id, "kind": "skill", "name": next(iter(hosts.values()))[0], "hosts": rows})
    return sorted(output, key=lambda row: (row["name"].lower(), row["id"])), controls, facts


def _array(value):
    return value if isinstance(value, list) else []
