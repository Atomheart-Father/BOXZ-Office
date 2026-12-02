"""Office 托管的共享 Skill 原件：一份原件，靠宿主原生的 Skill 根目录链接供五个宿主发现。

共享原件来自 Office 共享目录或已知本机工作目录。启用时维护两个宿主原生 Skill 根目录的链接：

  · `.agents/skills/<name>` —— Codex、Pi、OpenCode、DeepSeek Harness 的原生扫描根；
  · `.claude/skills/<name>` —— Claude、OpenCode 的原生扫描根。

项目页把链接建在映射工作区里；全局页（`workspace is None`）复用 `native_resources` 的宿主目录解析，
把链接建在真实的用户级原生入口（含 `CLAUDE_CONFIG_DIR` 覆盖），因此两页与宿主发现共用同一套规则。
禁用只删 Office 自己建的链接，宿主目录本身保留；同名既有条目一律不动、原样保留并报冲突。
项目页还要求父路径留在工作区内，父目录若是指向全局或其他项目的链接则拒绝写入。

所有权靠 `shared-resources/managed-links.json` 里 Office 自己记的链接清单，而不是“目标恰好指向原件”
的推断：每条记录连同创建时的系统文件身份（`st_dev` + `st_ino`）一起保存，删掉重建的同目标链接是
另一个 inode，同样算既有条目，启用/禁用都不动它。启用前先确认原生目录可写。先登记暂存链接的 inode，再发布到宿主可见路径，
中断时已发布的链接仍可验证归属。
"""
import hashlib
import json
import os
import re
import stat
from collections import defaultdict
from contextlib import ExitStack
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory

from lib import host_discovery, native_resources
from storage import _atomic_config_write

SHARED = "shared"
HOSTS = ("codex", "claude", "pi", "opencode", "dsh")
#: 项目页的宿主原生 Skill 根（相对映射工作区）与能看到它的宿主。opencode 两个目录都扫。
ROOTS = ((".agents/skills", ("codex", "pi", "opencode", "dsh")),
         (".claude/skills", ("claude", "opencode")))
NAME = re.compile(r"[A-Za-z0-9_-]+\Z")
MANIFEST = "managed-links.json"


class NameConflict(Exception):
    """同名既有条目不是 Office 的链接：保留原条目，拒绝覆盖或删除。"""

    reason_code = "name_conflict"

    def __init__(self, name, paths):
        self.name = name
        self.paths = [str(path) for path in paths]
        super().__init__("同名条目已存在，保留原条目: %s" % ", ".join(self.paths))

    def message(self, locale="zh"):
        if locale == "en":
            return ("An existing entry with the same name is preserved, not overwritten: %s"
                    % ", ".join(self.paths))
        return "同名条目已存在，保留原条目: %s" % ", ".join(self.paths)


def _shared_root(office_home):
    return Path(office_home) / "shared-resources" / "skills"


def _skill_name(original):
    """保存目录名与 frontmatter 名一致，且原生发现需要的 description 存在。"""
    fields = {}
    try:
        with original.open(encoding="utf-8") as lines:
            if lines.readline() != "---\n":
                return None
            for line in lines:
                if line.startswith("---"):
                    break
                key, sep, value = line.partition(":")
                if sep:
                    fields[key.strip()] = value.strip()
    except (OSError, UnicodeError):
        return None
    name = fields.get("name", "")
    if not NAME.fullmatch(name) or name != original.parent.name or not fields.get("description"):
        return None
    return name


# ------------------------------------------------------------------ 所有权清单
def _manifest_path(office_home):
    return Path(office_home) / "shared-resources" / MANIFEST


def _owned_map(office_home):
    """{范围: {name: {链接绝对路径: (dev, ino)}}}；读不到就当没有任何已证实的链接。"""
    try:
        data = json.loads(_manifest_path(office_home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    links = data.get("links") if isinstance(data, dict) else None
    if not isinstance(links, dict):
        return {}
    owned = {}
    for scope, names in links.items():
        if not isinstance(scope, str) or not isinstance(names, dict):
            continue
        for name, entries in names.items():
            if not isinstance(entries, dict):
                continue  # 旧格式没有身份，无法证实，按未登记处理
            parsed = {}
            for path, identity in entries.items():
                if isinstance(identity, dict):
                    identity = (identity.get("dev"), identity.get("ino"))
                elif not (data.get("version") == 1 and isinstance(identity, list) and len(identity) == 2):
                    continue  # Preview 3 also wrote the same identity as a pair.
                if all(type(value) is int for value in identity):
                    parsed[path] = tuple(identity)
            if parsed:
                owned.setdefault(scope, {})[name] = parsed
    return owned


def _write_owned(office_home, links):
    path = _manifest_path(office_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    recorded = {scope: {name: {path: {"dev": dev, "ino": ino} for path, (dev, ino) in entries.items()}
                        for name, entries in names.items()} for scope, names in links.items()}
    payload = json.dumps({"version": 1, "links": recorded}, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_config_write(path, payload.encode("utf-8"))


def _identity(link):
    info = os.lstat(link)
    return (info.st_dev, info.st_ino) if stat.S_ISLNK(info.st_mode) else None


def _link_state(source, link, owned, base):
    """ours / absent / conflict。清单记过、是符号链接、文件身份没换、目标指向本原件，缺一不可。"""
    if base is not None and _escapes(link.parent, base):
        return "conflict"
    if not os.path.lexists(link):
        return "absent"
    expected = owned.get(str(link))
    if expected is None:
        return "conflict"
    try:
        identity = _identity(link)
        target = Path(os.path.realpath(link))
    except OSError:
        return "conflict"
    if identity != expected or target != source.resolve():
        return "conflict"
    return "ours"


def _targets(workspace):
    """(范围键, [(原生 Skill 根目录, 能看到它的宿主)])；全局页与宿主发现共用目录解析。"""
    if workspace is None:
        agents, claude = native_resources.managed_global_dirs()
        return "global", [(str(agents), ("codex", "pi", "opencode", "dsh")),
                          (str(claude), ("claude", "opencode"))]
    base = Path(workspace).resolve()
    return str(base), [(str(base / directory), hosts) for directory, hosts in ROOTS]


def _link_states(source, name, targets, owned, base=None):
    return {directory: _link_state(source, Path(directory) / name, owned, base)
            for directory, _ in targets}


def _switch_state(targets, states, *, available, inherited, conflict):
    active = [states[directory] for directory, _ in targets]
    can_enable = bool(active and available and not inherited and not conflict and "conflict" not in active)
    can_cleanup = "ours" in states.values()
    enabled = all(state == "ours" for state in active) if can_enable else can_cleanup
    return enabled, can_enable or can_cleanup


def _row(source, name, targets, states, hosts):
    conflicts = [Path(directory) / name for directory, _ in targets
                 if states[directory] == "conflict"]
    rows = []
    for host in hosts:
        directories = [directory for directory, owners in targets if host in owners]
        enabled = all(states[directory] == "ours" for directory in directories)
        linked = next((Path(directory) / name / "SKILL.md" for directory in directories
                       if states[directory] == "ours"), None)
        conflicting = next((Path(directory) / name for directory in directories
                            if states[directory] == "conflict"), None)
        rows.append({"host": host, "enabled": enabled, "can_toggle": False,
                     "source": str(linked or conflicting or source / "SKILL.md")})
    return {
        "id": hashlib.sha256(("skill\0%s" % (source / "SKILL.md").resolve()).encode("utf-8")).hexdigest(),
        "kind": "skill",
        "name": name,
        "hosts": rows,
    }, conflicts


def _parent_writable(folder):
    """最近的已存在祖先可写即可建出目标目录；真正的写失败由写入阶段的回滚兜住。"""
    probe = folder
    while not os.path.lexists(probe):
        probe = probe.parent
    return probe.is_dir() and os.access(probe, os.W_OK | os.X_OK)


def _escapes(folder, base):
    """项目页的父路径必须留在工作区：任一层已存在的符号链接都算逃逸。"""
    probe = folder
    while probe != base:
        if os.path.islink(probe):
            return True
        probe = probe.parent
    return False


def _native_names(rows):
    names = defaultdict(list)
    for row in rows:
        for host in row["hosts"]:
            path = Path(host["source"])
            names[host["host"], path.parent.name].append((row["id"], path))
    return names


def _name_conflicts(names, hosts, name, skill_id, ignore_ids=()):
    return {path for host in hosts for identity, path in names.get((host, name), ())
            if identity != skill_id and identity not in ignore_ids}


def inventory(office_home, workspace, writable, *, installed=None, sources=(), native_rows=()):
    """返回 (rows, controls)。只读模式下只认现状，不建目录、不注册控制。"""
    root = _shared_root(office_home)
    scope, all_targets = _targets(workspace)
    base = None if workspace is None else Path(workspace).resolve()
    installed = host_discovery.installed() if installed is None else installed
    active_hosts = [host for host in HOSTS if installed.get(host)]
    active_targets = [(directory, tuple(host for host in owners if installed.get(host)))
                      for directory, owners in all_targets if any(installed.get(host) for host in owners)]
    ownership = _owned_map(office_home)
    links = ownership.get(scope, {})
    global_targets = [(directory, hosts) for directory, hosts in _targets(None)[1]
                      if any(installed.get(host) for host in hosts)] if base is not None else []
    native_names = _native_names(native_rows)
    host_roots = [Path(path) for path in native_resources.managed_global_dirs()]
    def _host_link(directory):
        if not directory.is_symlink():
            return False
        target = directory.resolve()
        return any(target == root or root in target.parents for root in host_roots)
    originals = {directory.resolve(): (directory, None) for directory in root.iterdir()
                 if (not directory.name.startswith(".") and directory.is_dir()
                     and not _host_link(directory))} if root.is_dir() else {}
    for directory, origin in sources:
        if origin != base:
            originals.setdefault(directory, (directory, origin))
    # A linked Skill stays manageable even if its source workspace falls out of discovery.
    recovered = {}
    for name, entries in links.items():
        for path, identity in entries.items():
            try:
                link = Path(path)
                if (NAME.fullmatch(name) and any(link == Path(directory) / name for directory, _ in all_targets)
                        and (base is None or not _escapes(link.parent, base)) and _identity(link) == identity):
                    source = link.resolve()
                    originals.setdefault(source, (source, None))
                    recovered[source] = name
            except (OSError, RuntimeError):
                continue
    rows, controls = [], {}
    for source, (directory, origin) in originals.items():
        skill_md = directory / "SKILL.md"
        original_name = _skill_name(skill_md)
        name = recovered.get(source) or original_name
        if name is None:
            continue
        available = name == original_name
        owned = links.get(name, {})
        states = _link_states(source, name, all_targets, owned, base)
        local_link = "ours" in states.values()
        if not available and not local_link:
            continue
        row, target_conflicts = _row(source, name, active_targets, states, active_hosts)
        row["source_path"] = str(directory / "SKILL.md")
        conflicts = sorted(set(target_conflicts) |
                           _name_conflicts(native_names, active_hosts, name, row["id"]))
        global_states = _link_states(source, name, global_targets, ownership.get("global", {}).get(name, {}))
        inherited = bool(global_states and all(state == "ours" for state in global_states.values()))
        if inherited:
            row["skill_inherited"] = True
        if conflicts:
            row["skill_conflict"] = True
        if not available:
            row["skill_source_unavailable"] = True
        if origin is not None:
            row["source_workspace"] = str(origin)
        enabled, can_toggle = _switch_state(active_targets, states, available=available,
                                            inherited=inherited, conflict=bool(conflicts))
        row["managed_control"] = {"enabled": enabled, "can_toggle": bool(writable and can_toggle)}
        if writable and (local_link or (active_hosts and available and not inherited)):
            controls[row["id"], SHARED] = (
                enabled, ManagedControl(office_home, scope, base, name, source, active_targets,
                                        all_targets, conflicts=conflicts, inherited=inherited))
        rows.append(row)
    return rows, controls


class ManagedControl:
    """一个共享原件在某个范围（项目工作区或全局用户根）的链接开关；重复执行幂等。"""

    def __init__(self, office_home, scope, base, name, source, targets, cleanup_targets=None,
                 *, conflicts=(), inherited=False, stable=None, ignore_ids=()):
        self.office_home = Path(office_home)
        self.scope = scope
        self.base = base
        self.name = name
        self.source = source.resolve()
        self.stable = None if stable is None else Path(stable)
        self.ignore_ids = frozenset(ignore_ids)
        self.targets = targets                    # applicable (installed hosts) dirs
        self.cleanup_targets = tuple(cleanup_targets or targets)
        self.conflicts = tuple(conflicts)
        self.inherited = inherited
        self.cleanup_only = False
        self.warnings = {}

    def _stable_ready(self):
        """The Office-owned stable entry, created on first assignment."""
        if self.stable is None:
            return None
        if not os.path.lexists(self.stable):
            return "absent"
        try:
            if self.stable.is_symlink() and (self.stable / "SKILL.md").is_file():
                # A readable symlink is not enough: it must still point at the
                # selected original.  A user-replaced link to another version
                # is a conflict, never an Office-owned entry to overwrite.
                return "ours" if self.stable.resolve() == self.source else "conflict"
        except OSError:
            pass
        return "conflict"

    def _ensure_stable(self):
        state = self._stable_ready()
        if state == "conflict":
            raise NameConflict(self.name, [self.stable])
        if state == "ours":
            return
        self.stable.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Never replace an entry that appeared after the precheck.  The
            # directory creation is the atomic claim; a race is a conflict.
            os.symlink(self.source, self.stable, target_is_directory=True)
        except FileExistsError:
            if self._stable_ready() != "ours":
                raise NameConflict(self.name, [self.stable])
            return
        if self._stable_ready() != "ours":
            raise NameConflict(self.name, [self.stable])

    def _owned(self, links):
        return dict(links.get(self.scope, {}).get(self.name, {}))

    def current(self):
        owned = self._owned(_owned_map(self.office_home))
        states = _link_states(self.source, self.name, self.cleanup_targets, owned, self.base)
        return _switch_state(self.targets, states, available=_skill_name(self.source / "SKILL.md") == self.name,
                             inherited=self.inherited, conflict=self.cleanup_only or bool(self.conflicts))[0]

    def _target(self, directory):
        return Path(directory) / self.name

    def check_workspaces(self, workspaces, skill_id):
        """Check the installed hosts that will see the global link from each workspace."""
        installed = {host: True for _, hosts in self.targets for host in hosts}
        read, paths = cache(native_resources._read), cache(native_resources._paths)
        conflicts = set()
        for workspace in workspaces:
            rows, _, _ = native_resources.inventory_facts(
                workspace, False, read, installed=installed, paths=paths, skill_name=self.name)
            conflicts.update(_name_conflicts(_native_names(rows), installed, self.name, skill_id,
                                             getattr(self, "ignore_ids", ())))
        if conflicts:
            raise NameConflict(self.name, sorted(conflicts))

    def precheck(self, enabled):
        owned = self._owned(_owned_map(self.office_home))
        states = _link_states(self.source, self.name, self.cleanup_targets, owned, self.base)
        if not enabled:
            if "ours" not in states.values():
                conflicts = [self._target(directory) for directory, _ in self.targets
                             if states[directory] == "conflict"]
                if conflicts:
                    raise NameConflict(self.name, conflicts)
            return
        if self.inherited or _skill_name(self.source / "SKILL.md") != self.name:
            raise NameConflict(self.name, [self.source])
        if self.stable is not None and self._stable_ready() == "conflict":
            raise NameConflict(self.name, [self.stable])
        conflicts = set(self.conflicts)
        for directory, _ in self.targets:
            state = states[directory]
            if state == "conflict" or (state == "absent" and not _parent_writable(Path(directory))):
                conflicts.add(self._target(directory))
        if conflicts:
            raise NameConflict(self.name, sorted(conflicts))

    def write(self, enabled):
        self.precheck(enabled)
        links = _owned_map(self.office_home)
        before = links.get(self.scope, {}).get(self.name, {})
        owned = dict(before)

        def save(entries):
            names = links.setdefault(self.scope, {})
            if entries:
                names[self.name] = entries
            else:
                names.pop(self.name, None)
            if not names:
                links.pop(self.scope)
            _write_owned(self.office_home, links)

        if not enabled:
            for directory, _ in self.cleanup_targets:
                target = self._target(directory)
                state = _link_state(self.source, target, owned, self.base)
                if state == "ours":
                    target.unlink()
                if state != "conflict":
                    owned.pop(str(target), None)
            if owned != before:
                save(owned)
            return

        if self.stable is not None:
            self._ensure_stable()
        link_source = self.stable or self.source
        with ExitStack() as stack:
            pending, published = [], []
            for directory, _ in self.targets:
                target = self._target(directory)
                state = _link_state(self.source, target, owned, self.base)
                if state == "ours":
                    continue
                if state == "conflict":
                    raise NameConflict(self.name, [target])
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = stack.enter_context(TemporaryDirectory(prefix=".office-skill-", dir=target.parent))
                staged = Path(temp) / "link"
                os.symlink(link_source, staged, target_is_directory=True)
                owned[str(target)] = _identity(staged)
                pending.append((staged, target))
            if not pending:
                return
            # Publish the ownership first, then place exactly that inode at the native path.
            # Hard-linking a symlink on the same volume preserves its identity and never overwrites a user entry.
            save(owned)
            try:
                for staged, target in pending:
                    if self.base is not None and _escapes(target.parent, self.base):
                        raise NameConflict(self.name, [target])
                    os.link(staged, target, follow_symlinks=False)
                    published.append(target)
            except BaseException:
                remaining = dict(before)
                for target in published:
                    state = _link_state(self.source, target, owned, self.base)
                    if state == "ours":
                        target.unlink()
                    elif state == "conflict":
                        remaining[str(target)] = owned[str(target)]
                save(remaining)
                raise
