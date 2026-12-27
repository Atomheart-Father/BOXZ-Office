"""Office 托管的共享 Skill 原件：一份原件，靠宿主原生的 Skill 根目录链接供六个宿主发现。"""
import json
import os
import re
import shutil
import stat
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from lib import host_discovery, native_resources
from storage import _atomic_config_write

SHARED = "shared"
HOSTS = ("codex", "claude", "pi", "opencode", "dsh", "agy")
#: 链接只放在用户级目录：全局决定有没有，项目只能再关掉。清单里别的范围是旧版在项目里放过的链接。
SCOPE = "global"
NAME = re.compile(r"[A-Za-z0-9_-]+\Z")
MANIFEST = "managed-links.json"
#: Office's own list of the shared tools (`lib/shared_tools.py`).
SHARED_TOOLS = "office-shared-tools"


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


def versions_root(office_home):
    """换版本时由邮局保管的各份内容：<随机目录>/<Skill 名>。"""
    return Path(office_home) / "shared-resources" / "skill-versions"


def kept_at(office_home, row):
    """这一版什么时候用到停用为止；不是邮局保管的 = 0。"""
    slot = Path(row.get("source_path") or "/").resolve().parents
    root = versions_root(office_home).resolve()
    return slot[1].stat().st_mtime if len(slot) > 2 and slot[2] == root else 0


def _skill_name(original):
    """保存目录名与 frontmatter 名一致，且原生发现需要的 description 存在。"""
    name, description = native_resources.skill_header(original)
    return name if description and name == original.parent.name and NAME.fullmatch(name) else None


# ------------------------------------------------------------------ 所有权清单
def _manifest_path(office_home):
    return Path(office_home) / "shared-resources" / MANIFEST


def _owned_map(office_home):
    """{范围: {name: {链接绝对路径: 文件编号}}}；读不到就当没有任何已证实的链接。"""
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
                    identity = identity.get("ino")
                elif data.get("version") == 1 and isinstance(identity, list) and len(identity) == 2:
                    identity = identity[1]  # Preview 3 wrote a [dev, ino] pair.
                if type(identity) is int:
                    parsed[path] = identity
            if parsed:
                owned.setdefault(scope, {})[name] = parsed
    return owned


def _write_owned(office_home, links):
    path = _manifest_path(office_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    recorded = {scope: {name: {path: {"ino": ino} for path, ino in entries.items()}
                        for name, entries in names.items()} for scope, names in links.items()}
    payload = json.dumps({"version": 1, "links": recorded}, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_config_write(path, payload.encode("utf-8"))


def _identity(link):
    """链接自己的文件编号。不带磁盘编号：macOS 每次开机都可能换一个。"""
    info = os.lstat(link)
    return info.st_ino if stat.S_ISLNK(info.st_mode) else None


def _link_state(source, link, owned):
    """ours / absent / conflict。清单记过、是符号链接、文件身份没换、目标指向本原件，缺一不可。"""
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


def _targets():
    """[(原生 Skill 根目录, 能看到它的宿主)]；与宿主发现共用目录解析。"""
    agents, claude = native_resources.managed_global_dirs()
    return [(str(agents), ("codex", "pi", "opencode", "dsh", "agy")),
            (str(claude), ("claude", "opencode"))]


def _link_states(source, name, targets, owned):
    return {directory: _link_state(source, Path(directory) / name, owned) for directory, _ in targets}


def _switch_state(targets, states, *, available, conflict):
    active = [states[directory] for directory, _ in targets]
    can_enable = bool(active and available and not conflict and "conflict" not in active)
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
        "id": native_resources.skill_id((source / "SKILL.md").resolve()),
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


def project_links(office_home, workspace):
    """旧版在这个项目里放过链接的 Skill。"""
    return _owned_map(office_home).get(str(Path(workspace).resolve()), {})


def withdraw(office_home, workspace, name):
    """收回旧版在这个项目里放的链接；换过的、父目录被改到别处的不动。"""
    base = Path(workspace).resolve()
    links = _owned_map(office_home)
    names, kept = links.get(str(base), {}), {}
    for path, identity in names.pop(name, {}).items():
        link = Path(path)
        if not os.path.lexists(link) or _identity(link) != identity:
            continue
        if link.parent.resolve() == link.parent:
            link.unlink()
        else:
            kept[path] = identity
    if kept:
        names[name] = kept
    if not names:
        links.pop(str(base), None)
    _write_owned(office_home, links)


def _native_names(rows):
    names = defaultdict(list)
    for row in rows:
        for host in row["hosts"]:
            path = Path(host["source"])
            names[host["host"], path.parent.name].append((row["id"], path))
    return names


def _reach(source, name, targets, states):
    """Where a link lets more hosts read the user's own Skill: not where it, or the user's link to it, already is."""
    return [(directory, hosts) for directory, hosts in targets
            if states[directory] == "ours" or (Path(directory) / name).resolve() != source]


def _name_conflicts(names, hosts, name, skill_id, ignore_ids=()):
    return {path for host in hosts for identity, path in names.get((host, name), ())
            if identity != skill_id and identity not in ignore_ids}


def inventory(office_home, writable, *, installed=None, sources=(), native_rows=(), own=()):
    """返回 (rows, controls)。只读模式下只认现状，不建目录、不注册控制。

    `own`：用户自己放在某个工具文件夹里的原件，只有一份；邮局给看不到它的工具补链接。
    """
    root = _shared_root(office_home)
    all_targets = _targets()
    installed = host_discovery.installed() if installed is None else installed
    active_targets = [(directory, tuple(host for host in owners if installed.get(host)))
                      for directory, owners in all_targets if any(installed.get(host) for host in owners)]
    active_hosts = [host for host in HOSTS if any(host in owners for _, owners in active_targets)]
    links = _owned_map(office_home).get(SCOPE, {})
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
    originals.update({directory.resolve(): (directory, None)
                      for directory in versions_root(office_home).glob("*/*") if directory.is_dir()})
    for directory, origin in sources:
        originals.setdefault(directory, (directory, origin))
    # A linked Skill stays manageable even if its source workspace falls out of discovery.
    recovered = {}
    for name, entries in links.items():
        for path, identity in entries.items():
            try:
                link = Path(path)
                if (NAME.fullmatch(name) and any(link == Path(directory) / name for directory, _ in all_targets)
                        and _identity(link) == identity):
                    source = link.resolve()
                    originals.setdefault(source, (source, None))
                    recovered[source] = name
            except (OSError, RuntimeError):
                continue
    taken = {directory.name for directory, _ in originals.values()}
    own = {source for source in own if source in originals or source.name not in taken}
    originals = {**{source: (source, None) for source in own}, **originals}
    rows, controls = [], {}
    for source, (directory, origin) in originals.items():
        skill_md = directory / "SKILL.md"
        original_name = _skill_name(skill_md)
        name = recovered.get(source) or original_name
        if name is None:
            continue
        available = name == original_name
        owned = links.get(name, {})
        states = _link_states(source, name, all_targets, owned)
        linked = "ours" in states.values()
        if not available and not linked:
            continue
        reach, hosts = active_targets, active_hosts
        if source in own:
            reach = _reach(source, name, active_targets, states)
            hosts = [host for host in active_hosts if any(host in owners for _, owners in reach)]
            if not reach:
                continue
        row, target_conflicts = _row(source, name, reach, states, hosts)
        row["source_path"] = str(directory / "SKILL.md")
        conflicts = sorted(set(target_conflicts) |
                           _name_conflicts(native_names, hosts, name, row["id"]))
        if conflicts:
            row["skill_conflict"] = True
        if not available:
            row["skill_source_unavailable"] = True
        if origin is not None:
            row["source_workspace"] = str(origin)
        enabled, can_toggle = _switch_state(reach, states, available=available, conflict=bool(conflicts))
        row["managed_control"] = {"enabled": enabled, "can_toggle": bool(writable and can_toggle)}
        if writable and (linked or (active_hosts and available)):
            controls[row["id"], SHARED] = (
                enabled, ManagedControl(office_home, name, source, reach, all_targets, conflicts=conflicts))
        rows.append(row)
    return rows, controls


class ManagedControl:
    """一个共享原件在用户级目录里的链接开关；重复执行幂等。"""

    def __init__(self, office_home, name, source, targets, cleanup_targets=None, *, conflicts=(), ignore_ids=()):
        self.office_home = Path(office_home)
        self.name = name
        self.source = source.resolve()
        self.ignore_ids = frozenset(ignore_ids)
        self.targets = targets                    # applicable (installed hosts) dirs
        self.cleanup_targets = tuple(cleanup_targets or targets)
        self.conflicts = tuple(conflicts)
        self.natives = ()  # 各工具自己的设置，跟着一起开关
        self.versions = None  # 设了它，启用就是换成这个版本：别的同名条目先由邮局保管起来

    def _owned(self, links):
        return dict(links.get(SCOPE, {}).get(self.name, {}))

    def current(self):
        owned = self._owned(_owned_map(self.office_home))
        states = _link_states(self.source, self.name, self.cleanup_targets, owned)
        return _switch_state(self.targets, states, available=_skill_name(self.source / "SKILL.md") == self.name,
                             conflict=bool(self.conflicts))[0]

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

    def _switching(self, enabled):
        # 换版本时宿主那份是另一个版本：只帮着打开，不跟着关
        return self.natives if enabled or self.versions is None else ()

    def precheck(self, enabled):
        for native in self._switching(enabled):
            native.precheck(enabled)
        owned = self._owned(_owned_map(self.office_home))
        states = _link_states(self.source, self.name, self.cleanup_targets, owned)
        if not enabled:
            if "ours" not in states.values():
                conflicts = [self._target(directory) for directory, _ in self.targets
                             if states[directory] == "conflict"]
                if conflicts:
                    raise NameConflict(self.name, conflicts)
            return
        if _skill_name(self.source / "SKILL.md") != self.name:
            raise NameConflict(self.name, [self.source])
        conflicts = set(self.conflicts)
        if self.versions is not None:
            conflicts.update(entry for entry in self._replaced() if not os.access(entry.parent, os.W_OK | os.X_OK))
        for directory, _ in self.targets:
            state = states[directory]
            if ((state == "conflict" and self.versions is None)
                    or (state != "ours" and not _parent_writable(Path(directory)))):
                conflicts.add(self._target(directory))
        if conflicts:
            raise NameConflict(self.name, sorted(conflicts))

    def _replaced(self):
        """全局各宿主 Skill 根里，会和这个版本抢名字的条目。"""
        roots = [directory for _, _, directories in native_resources.home_configs().values()
                 for directory in directories]
        roots += [native_resources.dsh_home() / "skills", *(Path(directory) for directory, _ in self.cleanup_targets)]
        owned = self._owned(_owned_map(self.office_home))
        entries = {root.resolve(): root / self.name for root in roots}.values()
        return [entry for entry in entries
                if os.path.lexists(entry) and _link_state(self.source, entry, owned) != "ours"]

    @contextmanager
    def _replacing(self):
        """选中的版本存一份在邮局，原来的同名条目挪过来保管；链接没建成就全部放回原处。"""
        self.versions.mkdir(parents=True, exist_ok=True)
        versions, source = self.versions.resolve(), self.source
        made, moved = [], []

        def slot():
            made.append(mkdtemp(dir=versions))
            return Path(made[-1]) / self.name

        with TemporaryDirectory(prefix=".links-", dir=versions) as links:
            try:
                if versions not in source.parents:
                    self.source = Path(shutil.copytree(source, slot(), ignore_dangling_symlinks=True))
                entries = self._replaced()
                originals = {entry.resolve() for entry in entries if not entry.is_symlink()}
                for entry in entries:
                    if entry.is_symlink():
                        aside, target = Path(links, str(len(moved))), entry.resolve()
                        if target.is_dir() and target not in originals and versions not in target.parents:
                            slot().symlink_to(target, target_is_directory=True)  # 原件在别处，留个入口好换回
                    else:
                        aside = slot()
                    entry.rename(aside)
                    moved.append((aside, entry))
                yield
            except BaseException:
                self.source = source
                for aside, entry in reversed(moved):
                    aside.rename(entry)
                for folder in made:  # 原件都已放回，剩下的只有空目录、副本和入口
                    shutil.rmtree(folder, ignore_errors=True)
                raise

    def write(self, enabled):
        self.precheck(enabled)
        for native in self._switching(enabled):
            native.write(enabled)
        links = _owned_map(self.office_home)
        before = links.get(SCOPE, {}).get(self.name, {})
        owned = dict(before)

        def save(entries):
            names = links.setdefault(SCOPE, {})
            if entries:
                names[self.name] = entries
            else:
                names.pop(self.name, None)
            if not names:
                links.pop(SCOPE)
            _write_owned(self.office_home, links)

        if not enabled:
            if self.versions is not None and self.versions.resolve() in self.source.parents:
                os.utime(self.source.parent)  # 停用后仍以它为准，见 kept_at
            for directory, _ in self.cleanup_targets:
                target = self._target(directory)
                state = _link_state(self.source, target, owned)
                if state == "ours":
                    target.unlink()
                if state != "conflict":
                    owned.pop(str(target), None)
            if owned != before:
                save(owned)
            return

        with ExitStack() as stack:
            states = _link_states(self.source, self.name, self.targets, owned)
            if self.versions is not None and set(states.values()) != {"ours"}:
                stack.enter_context(self._replacing())
            pending, published = [], []
            for directory, _ in self.targets:
                target = self._target(directory)
                state = _link_state(self.source, target, owned)
                if state == "ours":
                    continue
                if state == "conflict":
                    raise NameConflict(self.name, [target])
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = stack.enter_context(TemporaryDirectory(prefix=".office-skill-", dir=target.parent))
                staged = Path(temp) / "link"
                os.symlink(self.source, staged, target_is_directory=True)
                owned[str(target)] = _identity(staged)
                pending.append((staged, target))
            if not pending:
                return
            # Publish the ownership first, then place exactly that inode at the native path.
            # Hard-linking a symlink on the same volume preserves its identity and never overwrites a user entry.
            save(owned)
            try:
                for staged, target in pending:
                    os.link(staged, target, follow_symlinks=False)
                    published.append(target)
            except BaseException:
                remaining = dict(before)
                for target in published:
                    state = _link_state(self.source, target, owned)
                    if state == "ours":
                        target.unlink()
                    elif state == "conflict":
                        remaining[str(target)] = owned[str(target)]
                save(remaining)
                raise
