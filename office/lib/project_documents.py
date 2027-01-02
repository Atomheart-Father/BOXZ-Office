"""Project documents: the files that later Work in a project must follow.

One row per document: its name, what it governs, and which file. The text stays in the file and Office never copies it,
so whoever edits the file, and with what, the list still points at the current text. Everyone who can see the project can
change the list. It comes along when somebody starts on Work, and a project without documents gets nothing at all.
A sub-project goes by the documents of the projects it is under too; where both have one of the same name, its own counts.
"""
import errno
import os
import stat
from pathlib import Path

from lib import shared_tools
from lib.fields import FILLED, STRING, fields, one_of, optional
from storage import PROJECT_ARCHIVE_PREFIX

LIMIT = 20                  # Documents per project. Every session starting on Work reads the whole list.
NAME_LIMIT, ABOUT_LIMIT = 60, 200
REMOVED_SHOWN = 5           # How many of the ones taken off the App still offers to put back.

NOTE = {
    "read": ("和手上的活有关的先读；它管的规矩变了，就改那份文件。",
             "Read the ones that bear on your work first. When a rule in one changes, change that file."),
    "missing": ("标着 missing 的文件不在原处了：找得到就用 office_project_document 按原名重新加，找不到就告诉用户。",
                "A file marked missing is no longer there: if you can find it, add it again under the same name with office_project_document; otherwise tell the user."),
    "about": ("没写 about 的，读过后用 office_project_document 按原名重新加，补上它管什么。",
              "One without about: once you have read it, add it again under the same name with office_project_document and say what it governs."),
    "removed": ("project_documents_removed 里的已经移出名单，不用再照着做。",
                "Those in project_documents_removed were taken off the list. Stop following them."),
}


def _gone(path):
    """True only when the file is certainly not there. One Office may not look at counts as there."""
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except OSError as exc:
        return exc.errno in (errno.ENOENT, errno.ENOTDIR)


def _same_file(one, other):
    """However each is written: another case names the same file on most Macs."""
    try:
        return os.path.samefile(one, other)
    except OSError:
        return os.path.realpath(one) == os.path.realpath(other)


def load(conn, project, *, removed=False):
    return [dict(row) for row in conn.execute(
        "SELECT rowid, name, about, file, added_by, added_at, removed_by, removed_at FROM project_documents WHERE project_ref=?"
        + (" AND removed_at IS NOT NULL ORDER BY removed_at DESC, name LIMIT %d" % REMOVED_SHOWN if removed
           else " AND removed_at IS NULL ORDER BY rowid"), (project,))]


def versions(documents):
    """What a session has to hear of again when it changes: what a document governs, where it is, and that it went missing."""
    return {doc["name"]: [doc["about"], doc["file"], *(["missing"] if _gone(doc["file"]) else ())] for doc in documents}


def shown(documents):
    """The rows as a session reads them."""
    return [{"name": doc["name"], **({"about": doc["about"]} if doc["about"] else {}), "file": doc["file"],
             **({"project_ref": doc["of"]} if "of" in doc else {}), **({"missing": True} if _gone(doc["file"]) else {})} for doc in documents]


def beside(documents, gone, locale):
    """What goes beside the answer that opens a job: the documents to read, and the names of those taken off."""
    if not documents and not gone:
        return {}
    rows, lang = shown(documents), 0 if locale == "zh" else 1
    notes = [*(["read"] if rows else ()), *(["missing"] if any("missing" in row for row in rows) else ()),
             *(["about"] if any("about" not in row for row in rows) else ()), *(["removed"] if gone else ())]
    return {**({"project_documents": rows} if rows else {}), **({"project_documents_removed": gone} if gone else {}),
            "project_documents_note": ("" if lang == 0 else " ").join(NOTE[key][lang] for key in notes)}


def for_app(core, conn, project):
    """The rows with who put them there, and the ones taken off lately so they can be put back."""
    def rows(documents, what):
        return [{**row, what + "_by": core._shown_as(conn, doc[what + "_by"]), what + "_at": doc[what + "_at"]}
                for doc, row in zip(documents, shown(documents))]
    above = [doc for level, _all, documents in core._documents_by_level(conn, core._request_user(), project) if level != project for doc in documents]
    return {"documents": rows(load(conn, project), "added"), "documents_removed": rows(load(conn, project, removed=True), "removed"),
            **({"documents_above": rows(above, "added")} if above else {})}


class DocumentOperations:
    def _documents_by_level(self, conn, actor, project):
        """[(project, its whole list, those that count here)]: this project's own, then those of each project above that the
        reader may see. The ones from above say whose they are."""
        levels, names = [], set()
        for level in (project, *self._projects_above(conn, project)):
            if level != project and not self._sees_project(conn, actor, level):
                continue
            rows = load(conn, level)
            levels.append((level, rows, [{**doc, **({"of": level} if level != project else {})} for doc in rows if doc["name"] not in names]))
            names.update(doc["name"] for doc in rows)
        return levels

    def _documents_here(self, conn, actor, project):
        return [doc for _level, _all, counting in self._documents_by_level(conn, actor, project) for doc in counting]

    def _document_project(self, conn, actor, project_ref):
        """The project whose list this is about: the one named, or the only one this person has a position in."""
        mine = shared_tools._projects(conn, actor)
        if project_ref is None:
            if len(mine) != 1:
                raise self.CoreError("invalid_request", "请写明项目", en="Name the project", field="project_ref", projects=sorted(mine))
            return mine.pop()
        row = conn.execute("SELECT EXISTS(SELECT 1 FROM meta WHERE k=?||project_ref) AS archived FROM projects WHERE project_ref=?",
                           (PROJECT_ARCHIVE_PREFIX, project_ref)).fetchone()
        if row is None or not self._sees_project(conn, actor, project_ref):
            raise self.CoreError("not_found", "没有可见的项目", en="No visible project", project_ref=project_ref)
        if row["archived"]:
            raise self.CoreError("invalid_request", "项目已归档", en="The project is archived", project_ref=project_ref)
        return project_ref

    def _sees_project(self, conn, actor, project_ref):
        """Whether this person may know of it: a private one is for those who work in it, manage it or run Office."""
        return (conn.execute("SELECT visibility FROM projects WHERE project_ref=?", (project_ref,)).fetchone()[0] != "private" or self._runs_office(conn, actor) or project_ref in shared_tools._projects(conn, actor)
                or self._can_manage_project(conn, actor, project_ref))

    def _document_file(self, conn, project, file):
        """The full path of a file that is there. A relative one is looked up in the project's folders."""
        said = Path(file.strip()).expanduser()
        places = [said] if said.is_absolute() else [root / said for ref, _name, root in self._resource_workspaces(conn) if ref == project and root]
        found = list(dict.fromkeys(path for place in places if not _gone(path := os.path.abspath(place))))
        if not found and any(os.path.isdir(place) for place in places):
            # A folder counts as gone above, so a real file in another of the project's folders
            # still wins; only when there is no file anywhere is the folder itself the answer.
            raise self.CoreError("invalid_request", f"{file} 是文件夹。请填一个文件，比如里面的目录或总稿", field="file",
                                 en=f"{file} is a folder. Give one file, such as its index or main document")
        if not found:
            raise self.CoreError("invalid_request", f"没找到文件 {file}。先存好文件，再填它的完整路径", field="file",
                                 en=f"No file at {file}. Save the file first, then give its full path")
        if len(found) > 1:
            raise self.CoreError("invalid_request", "这个项目有几个文件夹都有它，请写完整路径：" + "、".join(found), field="file",
                                 en="Several folders of this project have it. Give the full path: " + ", ".join(found))
        return found[0]

    def _document_text(self, field, value, limit):
        value = " ".join((value or "").split())
        if len(value) > limit:
            raise self.CoreError("invalid_request", f"{field} 最多 {limit} 字，现在 {len(value)} 字", field=field,
                                 en=f"{field} holds at most {limit} characters; this has {len(value)}")
        return value

    @fields(action=one_of("add", "remove"), name=FILLED, file=optional(STRING), about=optional(STRING), renamed_from=optional(FILLED))
    def document_update(self, actor, *, action, name, file=None, about=None, renamed_from=None, project_ref=None, act_key, now_ts=None):
        """Put a file on the project's list or take it off. A file and a name each stand on it once: adding again replaces."""
        self._check_actor(actor)
        params = {"action": action, "name": name, "file": file, "about": about, "renamed_from": renamed_from, "project_ref": project_ref}
        with self._txn() as conn:
            return self.storage.once(conn, actor, "document.update", act_key, params, now_ts, lambda: self._document_change(
                conn, actor, action, self._document_text("name", name, NAME_LIMIT), file, about, renamed_from,
                self._document_project(conn, actor, project_ref), self._now(now_ts)))

    def _document_change(self, conn, actor, action, name, file, about, renamed_from, project, now):
        before = load(conn, project)
        wanted = renamed_from or name
        same = next((doc for doc in before if doc["name"] == wanted), None)
        if same is None and (action == "remove" or renamed_from) and (
                level := next((doc["of"] for doc in self._documents_here(conn, actor, project) if doc["name"] == wanted and "of" in doc), None)):
            raise self.CoreError("invalid_request", f"“{wanted}”在上级项目 {level} 的名单上，要改那边的就写 project_ref={level}", field="project_ref",
                                 en=f"“{wanted}” is on the list of {level}, which this project is under. To change it there, give project_ref={level}")
        if same is None and (action == "remove" or renamed_from):
            raise self.CoreError("invalid_request", f"名单上没有“{wanted}”。现有：" + ("、".join(doc["name"] for doc in before) or "无"), field="name",
                                 en=f"“{wanted}” is not on the list. It has: " + (", ".join(doc["name"] for doc in before) or "nothing"))
        if action == "remove":
            conn.execute("UPDATE project_documents SET removed_by=?, removed_at=? WHERE project_ref=? AND name=?", (actor, now, project, name))
        else:
            if not file and same is None:
                raise self.CoreError("invalid_request", "add 要填 file", en="add needs file", field="file")
            if renamed_from and name != renamed_from and any(doc["name"] == name for doc in before):
                raise self.CoreError("conflict", f"名单上已经有“{name}”", en=f"“{name}” is already on the list", field="name")
            path = self._document_file(conn, project, file) if file else same["file"]
            replaced = [doc for doc in before if doc["name"] in (name, renamed_from) or _same_file(doc["file"], path)]
            # Left out, it stays what it was: a newer file mostly governs the same thing.
            about = self._document_text("about", about, ABOUT_LIMIT) or next((doc["about"] for doc in replaced), "")
            if not about and actor != self._request_user():
                raise self.CoreError("invalid_request", "add 要填 about：它管什么，做哪些事之前要看", field="about",
                                     en="add needs about: what it governs and when to read it")
            if not replaced and len(before) >= LIMIT:
                zh, en = f"没加上，名单已满 {LIMIT} 份。", f"Not added: the list is full at {LIMIT}. "
                if actor == self._request_user():
                    zh, en = zh + "先移出一份不再用的，文件不动。", en + "Take off one that is no longer used; its file stays."
                else:
                    zh += ("先用 remove 移出一份不再用的（文件不动），再加一次；看不出哪份不用了，就在答复里告诉用户没加上。现有："
                           + "；".join(doc["name"] + (f"（{doc['about']}）" if doc["about"] else "") for doc in before))
                    en += ("Take off one that is no longer used with remove (its file stays) and add again; if you cannot tell which, "
                           "tell the user it was not added. On the list: "
                           + "; ".join(doc["name"] + (f" ({doc['about']})" if doc["about"] else "") for doc in before))
                raise self.CoreError("conflict", zh, field="name", reason_code="project_documents_full", en=en)
            # It keeps its place on the list. Who added it changes only when the file does.
            row = same or next(iter(replaced), None)
            conn.execute("DELETE FROM project_documents WHERE project_ref=? AND name=? AND removed_at IS NOT NULL", (project, name))
            conn.executemany("DELETE FROM project_documents WHERE rowid=?", [(doc["rowid"],) for doc in replaced if doc is not row])
            if row is None:
                conn.execute("INSERT INTO project_documents(project_ref, name, about, file, added_by, added_at) VALUES(?,?,?,?,?,?)",
                             (project, name, about, path, actor, now))
            else:
                by, at = (row["added_by"], row["added_at"]) if path == row["file"] else (actor, now)
                conn.execute("UPDATE project_documents SET name=?, about=?, file=?, added_by=?, added_at=? WHERE rowid=?",
                             (name, about, path, by, at, row["rowid"]))
        # Whoever changed the list knows the change, so it is no reason to tell them.
        before, after = versions(before), versions(load(conn, project))
        self._knows(conn, self._current_binding(), "documents:" + project,
                    {doc: after.get(doc) for doc in {**before, **after} if before.get(doc) != after.get(doc)})
        return {"ok": True, "project_ref": project, "name": name, "documents": len(after),
                **({"removed": True} if action == "remove" else {"file": path, **({"replaced": True} if replaced else {})})}
