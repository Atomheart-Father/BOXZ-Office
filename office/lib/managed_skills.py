"""Office 托管的共享 Skill 原件：一份原件，靠宿主原生的 Skill 根目录链接供五个宿主发现。

共享原件放在 `$POSTOFFICE_HOME/shared-resources/skills/<name>/SKILL.md`。启用时维护两个宿主原生
Skill 根目录下的链接：

  · `.agents/skills/<name>` —— Codex、Pi、OpenCode、DeepSeek Harness 的原生扫描根；
  · `.claude/skills/<name>` —— Claude、OpenCode 的原生扫描根。

项目页把链接建在映射工作区里；全局页（`workspace is None`）复用 `native_resources` 的宿主目录解析，
把链接建在真实的用户级原生入口（含 `CLAUDE_CONFIG_DIR` 覆盖），因此两页与宿主发现共用同一套规则。
禁用只删 Office 自己建的链接，宿主目录本身保留；同名既有条目一律不动、原样保留并报冲突。
项目页还要求父路径留在工作区内，父目录若是指向全局或其他项目的链接则拒绝写入。

所有权靠 `shared-resources/managed-links.json` 里 Office 自己记的链接清单，而不是“目标恰好指向原件”
的推断：每条记录连同创建时的系统文件身份（`st_dev` + `st_ino`）一起保存，删掉重建的同目标链接是
另一个 inode，同样算既有条目，启用/禁用都不动它。启用前先确认两个父目录都可写；写入中途失败按
本次创建的 inode 回滚，不留没有归属记录的孤儿链接。
"""
import hashlib
import json
import os
import re
import stat
from pathlib import Path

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
                if (isinstance(path, str) and isinstance(identity, dict)
                        and isinstance(identity.get("dev"), int)
                        and isinstance(identity.get("ino"), int)):
                    parsed[path] = (identity["dev"], identity["ino"])
            if parsed:
                owned.setdefault(scope, {})[name] = parsed
    return owned


def _write_owned(office_home, links):
    path = _manifest_path(office_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"version": 1, "links": links}, ensure_ascii=False, indent=2) + "\n"
    _atomic_config_write(path, payload.encode("utf-8"))


def _identity(link):
    info = os.lstat(link)
    return (info.st_dev, info.st_ino) if stat.S_ISLNK(info.st_mode) else None


def _link_state(source, link, key, owned):
    """ours / absent / conflict。清单记过、是符号链接、文件身份没换、目标指向本原件，缺一不可。"""
    if not os.path.lexists(link):
        return "absent"
    if key not in owned:
        return "conflict"
    try:
        identity = _identity(link)
        target = Path(os.path.realpath(link))
    except OSError:
        return "conflict"
    if identity != owned[key] or target != source.resolve():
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


def _row(source, name, targets, owned, escaped=(), hosts=HOSTS):
    states = {directory: ("conflict" if directory in escaped
                          else _link_state(source, Path(directory) / name,
                                           str(Path(directory) / name), owned))
              for directory, _ in targets}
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
    fully = all(state == "ours" for state in states.values())
    return {
        "id": hashlib.sha256(("skill\0%s" % (source / "SKILL.md").resolve()).encode("utf-8")).hexdigest(),
        "kind": "skill",
        "name": name,
        "hosts": rows,
        "managed_control": {"enabled": fully, "can_toggle": not conflicts},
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


def inventory(office_home, workspace, writable, *, installed=None):
    """返回 (rows, controls)。只读模式下只认现状，不建目录、不注册控制。"""
    root = _shared_root(office_home)
    if not root.is_dir():
        return [], {}
    scope, all_targets = _targets(workspace)
    base = None if workspace is None else Path(workspace).resolve()
    installed = host_discovery.installed() if installed is None else installed
    active_hosts = [host for host in HOSTS if installed.get(host)]
    active_targets = [(directory, owners) for directory, owners in all_targets
                      if any(installed.get(host) for host in owners)]
    escaped = tuple() if base is None else tuple(
        directory for directory, _ in active_targets if _escapes(Path(directory), base))
    links = _owned_map(office_home).get(scope, {})
    rows, controls = [], {}
    for directory in sorted(root.iterdir(), key=lambda path: path.name):
        if directory.name.startswith(".") or not directory.is_dir():
            continue
        skill_md = directory / "SKILL.md"
        name = _skill_name(skill_md) if skill_md.is_file() else None
        if name is None:
            continue
        row, conflicts = _row(directory, name, active_targets, links.get(name, {}), escaped,
                              active_hosts)
        row["managed_control"]["can_toggle"] = bool(writable and active_hosts and not conflicts)
        if writable and active_hosts:
            # 有同名冲突也保留控制：开关会明确报 conflict，而不是被当成没有能力。
            controls[row["id"], SHARED] = (
                row["managed_control"]["enabled"],
                ManagedControl(office_home, scope, base, name, directory,
                               active_targets, all_targets))
        rows.append(row)
    return rows, controls


class ManagedControl:
    """一个共享原件在某个范围（项目工作区或全局用户根）的链接开关；重复执行幂等。"""

    def __init__(self, office_home, scope, base, name, source, targets, cleanup_targets=None):
        self.office_home = Path(office_home)
        self.scope = scope
        self.base = base
        self.name = name
        self.source = source.resolve()
        self.targets = targets                    # applicable (installed hosts) dirs
        self.cleanup_targets = tuple(cleanup_targets or targets)

    def _owned(self, links):
        return dict(links.get(self.scope, {}).get(self.name, {}))

    def current(self):
        if _skill_name(self.source / "SKILL.md") != self.name:
            raise NameConflict(self.name, [self.source])
        links = _owned_map(self.office_home)
        escaped = () if self.base is None else tuple(
            directory for directory, _ in self.targets if _escapes(Path(directory), self.base))
        row, _ = _row(self.source, self.name, self.targets, self._owned(links), escaped)
        return row["managed_control"]["enabled"]

    def _target(self, directory):
        return Path(directory) / self.name

    def precheck(self, enabled):
        """写任何宿主可见状态之前先找冲突与不可写父目录；禁用同样核对父路径与所有权。"""
        links = _owned_map(self.office_home)
        owned = self._owned(links)
        conflicts = []
        active = {directory for directory, _ in self.targets}
        for directory, _ in self.cleanup_targets:
            folder = Path(directory)
            if self.base is not None and _escapes(folder, self.base):
                conflicts.append(folder)
                continue
            target = self._target(directory)
            if os.path.lexists(target):
                if _link_state(self.source, target, str(target), owned) != "ours" and directory in active:
                    conflicts.append(target)
            elif enabled and directory in active:
                if os.path.lexists(folder) and not folder.is_dir():
                    conflicts.append(folder)
                elif not _parent_writable(folder):
                    conflicts.append(folder)
        if conflicts:
            raise NameConflict(self.name, conflicts)

    def write(self, enabled):
        self.precheck(enabled)
        links = _owned_map(self.office_home)
        before = json.dumps(links, sort_keys=True)
        names = links.setdefault(self.scope, {})
        owned = dict(names.get(self.name, {}))
        created = []
        try:
            if enabled:
                for directory, _ in self.targets:
                    folder = Path(directory)
                    folder.mkdir(parents=True, exist_ok=True)
                    target = self._target(directory)
                    if not os.path.lexists(target):
                        os.symlink(self.source, target, target_is_directory=True)
                        created.append(target)
                    identity = _identity(target)
                    if identity is None:
                        raise NameConflict(self.name, [target])
                    owned[str(target)] = identity
            else:
                # 清理所有 Office 建过的链接（含以前安装过、现在缺席的宿主）；
                # 预检之后被换掉的实例不删，缺席目录的冲突不阻塞。
                active = {directory for directory, _ in self.targets}
                doomed = []
                for directory, _ in self.cleanup_targets:
                    target = self._target(directory)
                    if not os.path.lexists(target):
                        continue
                    ours = _identity(target) == owned.get(str(target))
                    if ours:
                        doomed.append(target)
                    elif directory in active:
                        raise NameConflict(self.name, [target])
                for target in doomed:
                    target.unlink()
                    owned.pop(str(target), None)
            # 启停共用一次清单落盘。
            if owned:
                names[self.name] = {path: {"dev": dev, "ino": ino}
                                    for path, (dev, ino) in sorted(owned.items())}
            else:
                names.pop(self.name, None)
            if not names:
                links.pop(self.scope, None)
            if json.dumps(links, sort_keys=True) != before:
                _write_owned(self.office_home, links)
        except BaseException:
            for target in created:
                try:
                    if _identity(target) == owned.get(str(target)):
                        target.unlink()
                except OSError:
                    pass
            raise
