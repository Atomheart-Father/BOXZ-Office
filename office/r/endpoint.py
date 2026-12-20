"""The controlled wire: three frame shapes, and nothing else."""
import traceback
import hashlib
import importlib.util
import json
import sys
from functools import partial
from pathlib import Path

from storage import StorageError, read_workspace_map


def _load_sibling_module(path, name):
    """按路径装载同目录的胶水模块（`r/artifact_read.py`、`r/publish.py`）。

    `r/publish.py` 用 `import artifact_read` 借同一个版本令牌拼法，所以装载前要把 `r/` 放进
    `sys.path`（只加这一层目录，不把整棵树摊进去）。
    """
    here = str(Path(path).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _bare_one(prefix, one):
    """相对交付根 → 相对交付范围的工作目录；`{path, op}` 只换 `path`，`op` 跟着走。

    曾经这里把每一项折成字符串，于是 `{"path": …, "op": "delete"}` 的 op 在分组时被丢掉：
    删除请求变成"写一个已经不存在的文件"，真实入口上**永远删不了**，只报"文件不存在"。
    """
    if isinstance(one, str):
        p = one
    else:
        p = one.get("path") if isinstance(one, dict) else None
        if not isinstance(p, str):
            return one
    bare = (p[len(prefix):].lstrip("/") or ".") if (p == prefix or p.startswith(prefix + "/")) else p
    if isinstance(one, str):
        return bare
    return {**one, "path": bare}


class Endpoints:
    """The controlled entry: register a binding, then dispatch requests for it."""

    def __init__(self, mod, core, directory=None):
        self.mod = mod
        self.core = core
        self.dir = Path(directory) if directory else None

    # ---------------------------------------------------------------- 受控入口
    def bind_and_open(self, binding_id, actor, generation, instance, *,
                      host_session_ref=None, channel_lifetime_ref=None,
                      surface=None):
        """Record the binding fact and return the trusted context the daemon will dispatch with.

        The caller passes no identity per request: this is the only place a connection becomes a
        person.
        """
        channel = channel_lifetime_ref or ("ch-" + binding_id)
        self.core.binding_register(binding_id, actor, generation, instance,
                                   channel_lifetime_ref=channel,
                                   host_session_ref=host_session_ref)
        ctx = {"actor": actor, "binding_id": binding_id, "generation": generation,
               "instance": instance, "channel_lifetime_ref": channel}
        if host_session_ref:
            ctx["host_session_ref"] = host_session_ref
        if surface is not None:
            ctx["surface"] = surface
        return dict(ctx)

    # ---------------------------------------------------------------- 公开形状 → 收件列表
    def translate_letter(self, req, actor):
        """`{to, cc, ...}` → Core 的收件列表 + 稳定信件编号。**只在这里翻一次。**

        为什么在这里：`to`/`cc` 是**工具面**的形状（spec public），`recipients` 是 Core 的形状；
        让每个客户端各翻一次，就会出现“CLI 认 @岗位、MCP 不认”这种两套解析。端点已经是唯一的
        受控入口，CLI/MCP/Pi 只把 `to` 原样交上来。登记由 Core 在实际写入前核对。
        """
        to = req.get("to")
        cc = req.get("cc") or []
        if not isinstance(to, str) or not to.strip():
            raise self.mod.CoreError("invalid_request", "letter.send 需要 to（信箱名或 @岗位）",
                                     en="letter.send needs to (a mailbox or @position)", field="to")
        if not isinstance(cc, list) or any(not isinstance(c, str) or not c.strip() for c in cc):
            raise self.mod.CoreError("invalid_request", "cc 必须是信箱名或 @岗位的数组",
                                     en="cc must be an array of mailboxes or @positions", field="cc")
        recipients = []
        for value, category in [(to, "to")] + [(c, "cc") for c in cc]:
            raw = value.strip()
            unit = self.mod.check_box_name(raw.removeprefix('@').strip())
            recipient = {"box": unit, "category": category}
            if raw.startswith("@"):
                recipient["logical_address"] = unit
            recipients.append(recipient)
        return recipients, self.letter_id_for(actor, req.get("act_key"))

    @staticmethod
    def letter_id_for(actor, act_key):
        """同一笔动作必然是同一封信：编号由 `(actor, act_key)` 定出来，与 act_key 一起生成。"""
        raw = "%s\x00%s" % (actor, act_key)
        return "L" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    # ---------------------------------------------------------------- 一帧
    @property
    def _artifacts(self):
        if getattr(self, "_artifact_mod", None) is None:
            self._artifact_mod = _load_sibling_module(
                Path(__file__).resolve().parent / "artifact_read.py", "office_r_artifact_read")
        return self._artifact_mod

    @property
    def _publisher(self):
        if getattr(self, "_publish_mod", None) is None:
            self._publish_mod = _load_sibling_module(
                Path(__file__).resolve().parent / "publish.py", "office_r_publish")
        return self._publish_mod

    _WIRE_ONLY = {
        "letter.send": {"op", "act_key", "to", "cc", "subject", "intent", "need", "body",
                        "reply_to", "keep_open"},
        "letter.archive": {"op", "act_key", "letter_id", "unit"},
        "work.publish": {"op", "act_key", "work_ref", "files", "note", "replaces", "expected_version", "final", "cycle", "issue"},
        # 分页和搜索参数留在端点给 `stream_view`，Core 只收 work_ref/sub_ref/path 并判读权。
        "work.read": {"op", "work_ref", "sub_ref", "compare_to", "path", "lines", "search", "cursor", "limit"},
    }

    def _with_prepared_change_set(self, req, *, workspace=None, report=None):
        """Wire files become a lazy snapshot, called only after Core authorizes access."""
        out = dict(req)
        files = out["files"]
        work_ref = out.get("work_ref")

        def groups_for():
            if workspace is None:
                if files == [] and isinstance(req.get("note"), str) and req["note"].strip():
                    return []
                return self._groups_for(work_ref, files)
            scope, expected, output = workspace
            if self.work_directory(work_ref, scope, conn=None) != expected:
                raise self.mod.CoreError("conflict", "工作目录已变更",
                                         en="The workspace mapping changed")
            groups = [(str(output), scope, [f"{scope}/{file}" for file in files])] if files else []
            groups.append((str(report.parent), scope, [report.name]))
            return groups

        def prepare(check_paths, *, verify_only):
            # Older action rows can only be matched to their original file digests.
            groups = groups_for()
            if not groups:
                check_paths([])
                return [], [], lambda: {}, lambda: None
            roots = [(root, prefix) for root, prefix, _ in groups]
            artifact_root = None if verify_only else str(self.core._artifact_root())
            change_set, skipped, commit, close = self._publisher.prepare_change_sets(
                groups, artifact_root=artifact_root, check_paths=check_paths)

            def guarded_commit():
                # A repoint between the snapshot and the Core transaction must not publish
                # bytes read under the old root: resolve the same scopes again before commit.
                now = [(root, prefix) for root, prefix, _ in groups_for()]
                if now != roots:
                    raise self._publisher.PublishRefused(
                        "工作区映射在读取成果后已变化，请重新提交交付",
                        en="The workspace mapping changed after the files were read; submit the publication again")
                return commit()

            return change_set, skipped, guarded_commit, close

        out["prepare"] = prepare
        return out

    #: 轮 op 在线上带 `box`，Core 的形参叫 `unit`；自己的箱不传。
    @property
    def _ROUND_OPS(self):
        return self.mod._ROUND_OPS
    #: 只用于**校对**、不进 Core 正文的身份字段（Core 的身份只来自 trusted_ctx）。
    _ROUND_CLAIMS = ("instance", "pi_instance", "binding_id", "binding_gen")

    def translate_round(self, req, trusted_ctx):
        """轮 op 的线上形状 → Core 的参数。唯一的一处换算。"""
        actor = trusted_ctx["actor"]
        out = dict(req)
        box = out.pop("box", None)
        if isinstance(box, str) and box and box != actor:
            out["unit"] = box
        out.pop("act_key", None)
        for name in self._ROUND_CLAIMS:
            claimed = out.get(name)
            if claimed is None:
                continue
            trusted = trusted_ctx.get(name if name != "binding_gen" else "generation")
            if name in ("instance", "pi_instance") and trusted and claimed != trusted:
                raise self.mod.CoreError("invalid_request", "%s 与可信上下文不一致" % name,
                                         en="%s does not match the trusted context" % name,
                                         field=name)
            if name in ("binding_id", "binding_gen"):
                continue          # 作为"声称"留给 Core 与冻结事实比较（不删）
            out.pop(name, None)
        if req.get("op") == "round.consume":
            instance = trusted_ctx.get("instance")
            if not isinstance(instance, str) or not instance:
                raise self.mod.CoreError("unauthorized_attempt",
                                         "round.consume 缺少可信连接实例",
                                         en="round.consume lacks a trusted connection instance")
            out["reported_instance"] = instance
        return out

    def _workspace_root(self, scope, mapping):
        """一个交付范围 → 本机上那个工作目录（`None` = 没映射）。

        范围可以带子目录（`repo/app`）而映射只登记到仓库根（`repo`）：那就取**最长的已映射祖先**
        再把剩余段接上去。登记根**就是** `workspace-map` 里那个范围自己（它可以是仓库的子目录，
        也可以是另一个仓库）—— 所以这里不拼仓库根。
        """
        name = str(scope or "").strip("/")
        while name:
            hit = mapping.get(name)
            if isinstance(hit, str) and hit.strip():
                return str(Path(hit) / "" if name == str(scope or "").strip("/")
                           else Path(hit) / str(scope).strip("/")[len(name) + 1:])
            name = name.rsplit("/", 1)[0] if "/" in name else ""
        return None

    def work_directory(self, work_ref, scope, *, conn):
        descriptor = self._groups_for(work_ref, [scope + "/.office-assistant"], conn=conn)[0]
        return self._work_directory(descriptor, scope)

    @staticmethod
    def _work_directory(group, scope):
        root, prefix, _ = group
        base = Path(root).resolve()
        directory = (base / scope[len(prefix):].lstrip("/")).resolve()
        return directory if directory.is_relative_to(base) else None

    def _groups_for(self, work_ref, files, *, conn=None):
        """Locate files under each Work scope's nearest authorized project root."""
        roots, project_roots = self.core.work_scope_roots(work_ref, conn=conn)
        mapping = read_workspace_map(self.core.home, conn)
        if not isinstance(files, list) or not files:
            raise self.mod.CoreError("invalid_request", "files 必须是非空列表", en="files must be a non-empty list")

        def matching_prefix(path, prefixes):
            return max((p for p in prefixes if self._publisher.carries_prefix(path, p, exact=True)),
                       key=len, default=None)

        buckets = {}
        for item in files:
            path = item if isinstance(item, str) else (
                item.get("path") if isinstance(item, dict) else None)
            if not isinstance(path, str) or not path:
                raise self.mod.CoreError("invalid_request", "每个文件必须提供路径", en="Each file must have a path")
            if path.startswith('/'):
                raise self.mod.CoreError('invalid_request', '交付路径须使用工作区相对路径',
                                         en='Publication paths must be workspace-relative')
            rel = path.rstrip("/")
            scope = matching_prefix(rel, roots)
            if scope is None and (root_key := matching_prefix(rel, project_roots)) is not None:
                # Preserve an explicit project reference for Core’s preflight and replay check.
                buckets.setdefault((root_key, root_key), []).append(_bare_one(root_key, item))
                continue
            scope = scope or next(iter(roots), None)
            root_key = roots.get(scope)
            if scope is None or root_key is None:
                raise self.mod.CoreError(
                    "out_of_scope", "Work 的交付范围 %r 没有已授权的项目根" % (scope,),
                    en="Work scope %r has no registered project root" % (scope,),
                    reason_code="workspace_not_registered", scope=scope)
            buckets.setdefault((scope, root_key), []).append(_bare_one(scope, item))
        groups = []
        for (scope, root_key), listing in buckets.items():
            mapped = self._workspace_root(root_key, mapping)
            if mapped is None:
                raise self.mod.CoreError(
                    "capability_missing",
                    "这件 Work 的交付范围 %r 在宿主的 workspace 映射里没有登记；不会回落到信箱目录"
                    % root_key,
                    en="this Work's delivery scope %r is not mapped in the host's workspace map; "
                       "there is no fallback to the mailbox directory",
                    reason_code="workspace_unmapped", scope=root_key)
            suffix = scope[len(root_key):].lstrip("/") if scope != root_key else ""
            root = str(Path(mapped))
            if not Path(root).is_dir():
                raise self.mod.CoreError(
                    "capability_missing",
                    "映射到的工作目录不在本机：%s" % root,
                    en="the mapped working directory is not on this machine: %s" % root,
                    reason_code="workspace_missing", scope=root_key, root=root)
            if suffix:
                listing = [{**item, "path": suffix + "/" + item["path"]} if isinstance(item, dict)
                           else suffix + "/" + item for item in listing]
            groups.append((root, root_key, listing))
        return groups

    def _require_work_version(self, req):
        """Replacing what a Work says, ending it or delivering it states the version it was decided on.

        This is the Endpoints boundary shared by App, CLI, MCP and native hosts. Publication also has to
        fail before files are read or staged. Other changes add to the Work or repeat harmlessly, so they
        may leave the version out; one that is given is always checked.
        """
        op = req.get("op")
        version = req.get("expected_version")
        if type(version) is int and version > 0:
            return
        if version is None and op == "work.update" and not (
                req.get("action") in ("schedule", "cancel")
                or req.get("action") == "edit" and {"objective", "acceptance"} & req.keys()):
            return
        raise self.mod.CoreError(
            "work_version_required",
            "%s 需要有效的 expected_version（当前 Work 版本）" % op,
            en="%s requires a valid expected_version (the current Work version)" % op,
            field="expected_version")

    def dispatch(self, req, trusted_ctx, *, one_shot=False, workspace=None, report=None, source_version=None):
        """One request → one frame. Never raises for a business refusal."""
        try:
            if isinstance(req, dict) and (internal := {"prepare", "render", "groups"} & req.keys()):
                raise self.mod.CoreError("invalid_request", f"线路不接受内部字段 {sorted(internal)}",
                                         en=f"The wire does not accept internal fields {sorted(internal)}")
            op = req.get("op") if isinstance(req, dict) else None
            if op in self._WIRE_ONLY:
                extra = sorted(set(req) - self._WIRE_ONLY[op])
                if extra:
                    return self.refused(self.mod.CoreError(
                        "invalid_request", "%s 不接受字段: %s" % (op, extra),
                        en="%s does not accept fields: %s" % (op, extra)))
                req = dict(req)
                if op == "letter.send":
                    if req.get("to") is None and req.get("reply_to"):
                        original = self.core.handle({"op": "letter.read", "letter_id": req["reply_to"],
                                                     "include_archived": True, "limit": 1}, trusted_ctx)
                        letter = original["letter"]
                        if letter.get("system"):
                            raise self.mod.CoreError("invalid_request", "系统信需要指定收件地址",
                                                     en="A reply to system mail needs an explicit recipient")
                        req["to"] = letter["from"]
                    recipients, letter_id = self.translate_letter(req, trusted_ctx["actor"])
                    req = dict(req)
                    req.pop("to", None)
                    req.pop("cc", None)
                    req["recipients"] = recipients
                    req["letter_id"] = letter_id
            if op in ("work.update", "work.publish"):
                self._require_work_version(req)
            if op in self._ROUND_OPS:
                req = self.translate_round(req, trusted_ctx)
            if op == "work.publish":
                if "files" not in req:
                    raise self.mod.CoreError('invalid_request', '交付须提供 files', en='Publication requires files')
                req = self._with_prepared_change_set(req, workspace=workspace, report=report)
            if op == "work.read":
                options = {k: req.pop(k) for k in ("lines", "search", "cursor", "limit") if k in req}
                view = self._artifacts.stream_view if req.get("compare_to") is None else self._artifacts.comparison_view
                req["render"] = partial(view, **options)
            if one_shot:
                req.pop("op")
                result = self.core._with_pending(trusted_ctx, lambda: self.core.work_publish(
                    trusted_ctx["actor"], **req, _once=True, _once_source=source_version))
            else:
                result = self.core.handle(req, trusted_ctx)
        except self.mod.CoreError as exc:
            return self.refused(exc)
        except StorageError as exc:
            code = exc.code if exc.code in getattr(self.mod, "CODES", ()) else "busy"
            return self.refused(self.mod.CoreError(code, exc.message, en=exc.message_en, **exc.detail))
        except Exception as exc:                                   # noqa: BLE001
            # 投递、成果、发布的拒绝也是业务拒绝。
            if exc.__class__.__name__ in ("DueRefused", "ResultRefused", "PublishRefused",
                                        "ArtifactReadRefused"):
                # `ResultRefused` 带机器码；`PublishRefused` / `ArtifactReadRefused` 没有，按 `invalid_request` 给。
                if not getattr(exc, "code", None):
                    exc.code = "invalid_request"
                return self.refused(exc)
            traceback.print_exc()           # 细节进邮局日志，不进回复
            return self.refused(self.mod.CoreError("internal", "内部错误：%s" % type(exc).__name__,
                                                   en="internal error: %s" % type(exc).__name__))
        return {"ok": True, "result": result}

    # ---------------------------------------------------------------- 三种帧
    @staticmethod
    def refused(exc, locale="zh"):
        """业务拒绝：码 + 一句人话 + 可复核的 detail（只带白名单里的键）。

        `CoreError` 之外，投递层的 `DueRefused`、成果层的 `ResultRefused`、发布层的
        `PublishRefused` 也是业务拒绝（各有自己的 code/message/en/detail），同样是 `ok:false`
        而不是"内部错误"。
        """
        text = getattr(exc, "text", None)
        message = text(locale) if callable(text) else (getattr(exc, "message", None) or str(exc))
        frame = {"ok": False, "code": getattr(exc, "code", "invalid_request"), "message": message}
        if locale == "zh" and callable(text):
            english = text("en")
            if english != message:
                frame["message_en"] = english
        detail = getattr(exc, "detail", None) or {}
        if detail.get("reason_code"):
            frame["reason_code"] = detail["reason_code"]
        rest = {k: v for k, v in detail.items() if k != "reason_code"}
        if rest:
            frame["detail"] = rest
        return frame
