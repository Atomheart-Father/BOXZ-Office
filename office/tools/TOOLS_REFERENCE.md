# BOXZ OFFICE 对外 MCP 工具与 CLI 参考

[English](TOOLS_REFERENCE.en.md) · [返回 README](../../README.md) · [使用指南](USER_GUIDE.md) · [六宿主行为差异](HOSTS.md)

本参考列出 BOXZ OFFICE Preview 3 全部 **41 个对外 Office MCP 工具**（经 `office/ext/office_tool_spec.mjs` 统一暴露给六个宿主）以及 `office-cli` / `office-agy` 命令行接口。不包含仅供宿主适配器与后台守护进程内部使用的协议操作。

---

## 通用返回、失败与重试语义

- **身份受控**：所有工具与 CLI 均从当前绑定会话自动取得身份，任何入参不得自报或覆盖 `actor`。
- **三态结果**：
  1. **成功**：返回业务 JSON 事实（含最新 `version`、`sub_ref`、`letter_id`、`request_ref` 等）。
  2. **明确拒绝**：参数形态错误在发送前拒绝（`sent: false`）；业务拒绝（如 `unauthorized_attempt`、`conflict`、`not_found`、`out_of_scope`、`forbidden`）在 MCP 中以 `isError: true` 返回，并带 `reason_code` 与可读说明。常见 `reason_code`：`stale`（版本过期，先重读）、`not_assignee` / `not_reviewer` / `not_project_manager`（权限不足）、`not_submitter`（非原提交人）、`self_review`（禁止自审）、`submitted_contract_frozen`（待审期间目标/验收/范围冻结）、`dependency_open`（前置 `waits_for` 未完成）、`pending_submission`（桌上已有提交，需传 `replaces` 或先撤回）、`pending_review_required`（待审期间不能改为免审）。
  3. **结果未知（`outcome_unknown`）**：请求已发出但回包丢失或连接中断。先读回当前状态；**以下 6 个新建/发信类 MCP 工具首次调用必填唯一 `operation_ref`**（由 `office/ext/office_tools.mjs` 的 `validateArgs` 强制校验；仅 `office_request_create(kind="join")` 及携带有效 `retry_ref` 的重试例外）：`office_request_create`、`office_project_create`、`office_grant_create`、`office_grant_revoke`、`office_letter_send`、`office_work_create`。重试时**必须原样复用同一 `operation_ref`（或返回的 `retry_ref`）与全部业务字段**，切勿带不同参数复用旧编号。
- **版本契约**：适配器会记住当前会话最近完整读取（`office_work_get`）或刚创建的 Work `version`；`office_work_update` 与 `office_work_publish` 要求本会话已读过该 Work 或显式提供有效的正整数 `expected_version`。缺失、`null`、布尔、非整数或非正数由公共 Endpoints 边界统一拒绝，发布在成果取样前失败；工具层只做正常版本自动填充与本地提示。`office_work_list` 的预览不作为并发基准；审核按提交本身判权，不强制 Work 版本；已有读取版本的会话撤回时仍附上该版本（版本过期会被 `stale` 拒绝），冷启动无版本撤回按提交身份允许且不建立发布基准。未知结果的同进程原样重试仍按原参数回放。
- 跨会话重试：普通 Work 更新和交付由原请求与 Work 版本生成操作编号。收到 `retry_ref` 后，带它和原业务参数即可恢复原版本和结果。若适配器在回包前退出，沿用原 `work_version` 作为 `expected_version` 并用相同参数再调，也可以沿用之前显式指定的 `operation_ref` 和原版本。要交新版本，重新读取 Work 后按新版本提交。
- **工具说明刷新**：MCP 客户端使用 `listChanged=false`，运行中的会话不会自动收到新工具说明；**说明文字在重连或重载后更新，工具返回与系统信即时生效**。

> 下表中带 `*` 的字段为必填参数（其中 `*operation_ref` 为首次 MCP 调用必填，带有效 `retry_ref` 重试或 `office_request_create(kind="join")` 例外）。

---

## 1. 身份、发现与会话管理（6）

| 工具 | 读/写 | 适用角色 | 关键参数 | 返回与失败要点 |
|---|---|---|---|---|
| `office_whoami` | 读 | 任意已绑定会话 | 可选 `include_todo` | 返回 `actor`、个人信箱路径、现任 `positions`、汇报线 `managers`、`capabilities`、`loaded.version`、`quota` 与各承载单元的 `delivery` 计数（`unresolved` 不会自动重发）。`include_todo: true` 附可执行 Work 的精确总数和最多五条预览。 |
| `office_lookup` | 读 | 任意已绑定会话 | `query`、`project_ref` | 查找可见项目、经理与邮局地址；传入 `project_ref` 返回岗位与参与人，若具备该项目管理权则额外返回已登记的 `workspace_refs`。 |
| `office_handover_return` | 写 | 当前持岗人 | `*position` | 交还本人当前持有的岗位，岗位变为开放空缺；岗位信件、Work 与待办留在岗位，个人信箱不变。非现任拒 `not_holder`。 |
| `office_identity_deactivate` | 写 | 任意已绑定个人 | 无 | 归档**本人**个人信箱（停收新信、历史可读），不撤会话绑定或岗位授权。归档他人请走 `office_request_create(kind="deactivate")`。 |
| `office_binding_revoke` | 写 | 任意已绑定会话 | `target`、`expect_generation` | 撤销本人会话绑定（缺省撤当前会话；撤本人另一绑定时需填 `target` 与 `expect_generation`）。撤他人绑定请走 `kind="unbind"` 申请。 |
| `office_position_retire` | 写 | 项目经理 | `*position`、`cancel_work` | 撤销所管项目内的普通岗位，`cancel_work: true` 一并取消该岗位承办的未完成 Work。其他人承办的 Work 如仍待审（`position_has_open_reviews`）或安排该岗位负责未来审核（`position_has_review_assignments`），需先换审或单独取消。撤经理岗或组织岗走 `kind="retire"` 申请。 |

---

## 2. 岗位职责与知识（4）

| 工具 | 读/写 | 适用角色 | 关键参数 | 返回与失败要点 |
|---|---|---|---|---|
| `office_position_profile` | 读 | 任意可读成员 | `*position`（如 `@promo.lead`） | 返回岗位当前 `duties` 列表及当前会话是否可编辑。 |
| `office_position_duties_set` | 写 | Boss / 现任 / 项目经理 | `*position`、`*duties`（数组）、`*expected_duties`（数组） | 整体替换职责清单；`expected_duties` 须与刚读到的完全一致，否则拒冲突。非本人修改会通知当前持岗人。 |
| `office_position_knowledge_read` | 读 | 现任 / 汇报线上级 | `*position`（岗位名如 `promo.lead`）、`version` | 读取岗位经验条目、作用域与版本；传 `version` 读取对应历史快照。 |
| `office_position_knowledge_update` | 写 | 现任 / 汇报线上级 | `*position`、`*action`（`add`/`replace`/`remove`/`restore`）、`id`、`text`、`section`、`why`、`use_for`（`general`/`plan`/`execute`/`review`）、`when`（数组）、`expected_version`、`to_version` | 维护岗位复用经验。`replace`/`remove` 填条目版本 `expected_version`；`restore` 填当前岗位版本与 `to_version`。版本冲突请重读后重试。 |

---

## 3. 审批、项目与授权（11）

| 工具 | 读/写 | 适用角色 | 关键参数 | 返回与失败要点 |
|---|---|---|---|---|
| `office_request_create` | 写 | 任意会话（`join` 允许未登记会话） | `*kind`（`grant`/`holder`/`revoke`/`project`/`deactivate`/`retire`/`unbind`/`broadcast`/`read_mail`/`join`/`workspace`）、`*reason`、`*operation_ref`（首次必填，`kind="join"` 或带有效 `retry_ref` 例外）、`target`、`position`、`params`、`create`、`retry_ref`、`quotes` | 发起审批或自助 `join`（`join` 仅需 `reason`）。一步建经理岗与首个项目时用 `kind="holder"` + `position` + `create: {position:{}, project:{name, owner_ref, workspace_refs}}`。映射本机目录用 `kind="workspace"`：`target` 为逻辑名，`params.path` 为已存在的绝对路径，可选 `params.project_ref`。新增留空 `params.expected_path`（撞名拒绝为 `workspace_exists`）；确认改指已有映射时传原路径 `params.expected_path`，等待期间被改过则拒绝为 `workspace_changed`。 |
| `office_request_list` | 读 | 申请人 / 审批人 | `state`（`all`/`pending`/`done`/`refused`/`withdrawn`/`revoked`，默认 `pending`）、`limit`、`cursor` | 列出本人发起与分派给本人决定的申请，含 `request_ref` 与当前 `version`。 |
| `office_request_decide` | 写 | 指定审批人 / 管理员 / Boss | `*request_ref`、`*decision`（`approve`/`refuse`/`escalate`/`to_user`）、`*expected_version`、`reason`、`quotes` | 决定待批项或逐级转办（`to_user` 直转 Boss）。版本不符拒 `stale`；已结清申请重复决定直接返回既有结论；不能决定自己的申请。 |
| `office_request_withdraw` | 写 | 原申请人 | `*request_ref` | 撤回本人尚未结清的待批申请。 |
| `office_request_revoke` | 写 | 原审批人 / Boss | `*request_ref` | 立即收回已批准的 `read_mail` 读信访问权限。 |
| `office_request_admin_set` | 写 | Boss（本机操作者） | `*enabled`（布尔） | 开启或停用管理员对组织级申请的审批资格。 |
| `office_project_create` | 写 | 任意有权申请人 | `*name`、`*owner_ref`（已登记 `@position`）、`*workspace_refs`（数组）、`*operation_ref`（首次必填，带有效 `retry_ref` 例外）、`description`、`visibility`（`shared`/`private`）、`retry_ref` | 为已有经理岗位申请新建项目，获批后经理岗位自动获得该项目的 `project.manage`。 |
| `office_grant_create` | 写 | 申请人 | `*subject_ref`（`@position`）、`*scope`（如 `["prj-1"]`）、`*actions`（`["project.manage"]`）、`*operation_ref`（首次必填，带有效 `retry_ref` 例外）、`project_ref`、`expires_at`、`retry_ref` | 申请授予项目经理管理权。 |
| `office_grant_revoke` | 写 | 申请人 | `*grant_ref`、`*operation_ref`（首次必填，带有效 `retry_ref` 例外）、`retry_ref` | 申请收回指定授权。 |
| `office_grant_list` | 读 | 任意已绑定会话 | `project_ref`、`subject_ref`、`include_revoked` | 列出当前可见授权及状态（默认含已收回/过期项）。 |
| `office_grant_show` | 读 | 任意已绑定会话 | `*grant_ref` | 查看单条授权的范围、动作、签发与收回事件流。 |

---

## 4. 信件（6）

| 工具 | 读/写 | 适用角色 | 关键参数 | 返回与失败要点 |
|---|---|---|---|---|
| `office_letter_send` | 写 | 任意已绑定会话 | `*subject`、`*intent`（`request`/`fyi`）、`*body`、`*operation_ref`（首次必填，带有效 `retry_ref` 例外）、`to`、`need`（`request` 必填、`fyi` 省略）、`cc`（数组）、`reply_to`、`keep_open`、`retry_ref` | 发送新信或回信。回复收件箱普通信时传 `reply_to` 可省 `to`；`fyi` 与 `cc` 不单独唤醒。 |
| `office_letter_list` | 读 | 个人 / 持岗人 | `target`（默认个人箱，岗位箱填 `@position`）、`include_archived`、`cursor`、`limit`（默认 50，最大 200） | 按最新优先列出信头；翻页沿用相同 `target` 与 `next_cursor`。 |
| `office_letter_read` | 读 | 收件人 / 已获 `read_mail` 授权者 | `*letter_id`、`target`、`include_archived`、`cursor`、`limit`（默认 8000，最大 20000 字符） | 读取信件正文并记录收件受理；长正文按 `body_page.cursor` 续读。 |
| `office_letter_archive` | 写 | 收件人 / 持岗人 | `*letter_id`、`unit` | 手动归档收件箱中的信件（不代替办理或回信）；多承载岗位命中同一信件时须填 `unit`。 |
| `office_letter_revise` | 写 | 原发信人 | `*letter_id`、`*to`、`*content_version`、`subject`、`need`、`body` | 投递开始前修订发给单个主送对象的信件（新信 `content_version` 从 1 起）。投递已开始或版本变更时拒冲突。 |
| `office_letter_retract` | 写 | 原发信人 | `*letter_id`、`*to`、`*content_version` | 投递开始前撤回发给单个主送对象的信件。 |

---

## 5. Work 与阻塞统筹（10）

| 工具 | 读/写 | 适用角色 | 关键参数 | 返回与失败要点 |
|---|---|---|---|---|
| `office_work_list` | 读 | 任意已绑定会话 | `role`（`assigned`/`review`/`managed`/`all`）、`project_ref`、`state`（`Planned`/`Active`/`Submitted`/`Done`/`Cancelled`）、`top_level`、`cursor`、`limit`（1–200，默认 20） | 列出相关或可见 Work 预览；`role="managed"` + `project_ref` 首页可带出 `plan` 岗位经验；`role="all", top_level=true` 用于项目顶层概览。 |
| `office_work_get` | 读 | 可读该 Work 的成员 | `*work_ref`、`history`、`todo`, `material`, `source`, `cursor` | 读取完整目标、验收、责任、当前/终版提交、退回意见、参考、关系、当前版本与 `available_actions`；按责任人匹配 `execute`/`review` 岗位经验。 按材料名查找或用 `material: "*"` 分页浏览。给 `source` 可按本单提交、上游 Work 或上游最终提交查完整文件清单，后续沿用查询参数并传入 `next_cursor`。若翻页期间有人修改材料或关系，从第一页重新读取。 |
| `office_work_runnable` | 读 | 任意已绑定会话 | `unit`（个人箱或承载岗位） | 列出目前可办的 Work（最多 20 条，含总数、跳过原因与省略数）。计划和受阻项目不会进入可办清单。 |
| `office_work_create` | 写 | 项目经理 | `project_ref`、`parent_work_ref`、`*objective`、`assignee`（普通任务必填）、`temporary`、`planned`（默认直接开工）、`reviewer`（省略或 `"none"` 为免审）、`operation_ref`（无原生调用编号时必填，带有效 `retry_ref` 例外）、`acceptance`、`references`、`relations`（没有关联时填 `[]`；`belongs_to`/`modifies`/`waits_for`/`based_on`/`references`）、`scope`、`retry_ref` | 建档；`planned: true` 时留待开工，否则直接进入进行中，由邮局通知需要接活且可办的承办人。填 `temporary: true` 并省略 `assignee` 和 `planned`，一次建档并用已配置宿主启动临时工。禁止自审（`self_review`）。有主单时可只填 `parent_work_ref`，自动补项目和归属；独立 Work 仍显式填项目和关系。Pi 有原生调用编号时可省略操作编号。 |
| `office_work_update` | 写 | 项目经理 / 承办人（按动作） | `*work_ref`、`*action`（`start`/`run_once`/`assign`/`reviewer`/`edit`/`references`/`wait`/`continue`/`cancel`）、`*expected_version`、`operation_ref`、`retry_ref` 及对应动作字段（`assignee`/`scope`/`reviewer`/`objective`/`acceptance`/`add`/`remove`/`reason`/`on`/`note`） | `assign`/`reviewer`/`edit`/`cancel` 限项目经理；`wait`/`continue` 限当前承办人；`start` 和 `references` 两者皆可，前者用于计划开工，后者在终态仍允许。`Submitted` 下 `edit` 与实质变更 `scope` 拒 `submitted_contract_frozen`（等值 no-op 与同范围改派/换审放行）；`Submitted` 下禁止新增 `waits_for` 或改 `reviewer="none"`。 |
| `office_work_publish` | 写 | 当前承办人 / 持岗人 | `*work_ref`、`*files`（相对 `scope` 路径或 `{"path","op":"delete"}`）、`*expected_version`、`note`、`replaces`、`final`, `operation_ref`, `retry_ref` | `final: false` 或省略时只保存快照，继续沿用计划或进行中状态；`final: true` 在免审时直接结清，需审时送审。续存草稿可省略 `replaces`，替换待审稿仍需准确提交号与原作者。 |
| `office_work_withdraw` | 写 | 原提交人 | `*work_ref`、`*sub_ref` | 撤回本人仍在桌上的提交（已判定则失败）。若 `Submitted` 期间已改派/换任，前任撤回会在同事务内使旧审核失效并为无阻塞的现任触发一次续办通知。 |
| `office_work_read` | 读 | 可读该 Work 的成员 | `work_ref`、`sub_ref`、`compare_to`、`path`、`search`、`cursor`、`limit` | 读取不可变成果。使用同一 Work 更早的 `compare_to` 看变更与文本预览。传 `path` 看详细差异，省略 `compare_to` 看原文。 |
| `office_work_review` | 写 | 独立审核人 | `*work_ref`、`*sub_ref`、`*decision`（`accept`/`return`）、`reason`（退回必填）、`evidence` | 审阅当前待审提交。仅 `final: true` 通过时完成 Work 并解锁下游 `waits_for`；升级前已送审阶段稿通过、或任何待审稿退回，均回到 `Active`。禁止自审。 |
| `office_coord_respond` | 写 | 项目经理 | `*item`（阻塞通知的 `letter_id`）、`*choice`（`handle`/`delegate`/`wait`）、`reason`、`deadline`（`wait` 必填未来 Unix 秒） | 处理 `work.blocked` 统筹通知；过期等待段拒 `stale_block`。`delegate` 向承办人/岗位发可行动委派信。 |

---

## 6. 用量与版本状态（2）

| 工具 | 读/写 | 适用角色 | 关键参数 | 返回与失败要点 |
|---|---|---|---|---|
| `office_usage_read` | 读 | 个人 / 项目可见成员 | `project_ref`、`group_by`（`"binding"`）、`limit`（1–200，默认 50）、`cursor` | 读取本人或可见项目的用量明细、覆盖缺口与全量合计；用 `next_cursor` 续页。 |
| `office_release_status` | 读 | 项目经理 / Boss | `project_ref`（单项目经理或 Boss 可省略） | 查看项目发布版本与窗口实际加载版本；Boss 省略 `project_ref` 可查看全量绑定、额度与待投递/未决计数。 |

---

## 7. 本机资源（2）

| 工具 | 读/写 | 适用角色 | 关键参数 | 返回与失败要点 |
|---|---|---|---|---|
| `office_resource_list` | 读 | 任意已绑定会话 | `project_ref`、`workspace_ref` | 列出本机 Skills 与托管 MCP 清单，可按项目或工作区收窄；只读。返回资源的宿主、启用状态与工作区映射。 |
| `office_resource_set` | 写 | Boss / 在任管理员 / 项目经理（按作用域） | `*resource_id`、`*host`（`codex`/`claude`/`pi`/`opencode`/`dsh`/`agy`）、`*enabled`、`*expected_enabled`、`project_ref`、`workspace_ref` | 切换一个本机 Skill 或托管 MCP 在指定宿主上的启用状态；`expected_enabled` 与当前状态不符时拒 `stale`，防止覆盖并发修改。 |

---

## 8. 可直接复用的典型流程

### 流程 A：带独立审核的 Work 完整往返（含退回修改重交）
```json
// 1. 经理派工
office_work_create({
  "project_ref": "prj-1", "objective": "导出 TXT 报告", "acceptance": "仅支持 TXT",
  "assignee": "@dev.seat", "reviewer": "@qa.seat", "scope": "promo",
  "relations": [], "operation_ref": "w-export-001"
})

// 2. 承办人读现状并终版提交
office_work_get({ "work_ref": "prj-1/W1" })
office_work_publish({
  "work_ref": "prj-1/W1", "files": ["export.py"], "final": true, "note": "已完成 TXT 导出"
})

// 3. 若待审期间需扩展要求：先退回 → Active 下修改 → 重交 → 审核通过
office_work_review({
  "work_ref": "prj-1/W1", "sub_ref": "prj-1/W1/S1",
  "decision": "return", "reason": "需补充 PDF 导出要求"
})
office_work_update({
  "work_ref": "prj-1/W1", "action": "edit",
  "objective": "导出 TXT 与 PDF 报告", "acceptance": "支持 TXT 与 PDF"
})
office_work_publish({
  "work_ref": "prj-1/W1", "files": ["export.py"], "final": true, "note": "已补齐 PDF 导出"
})
office_work_read({ "sub_ref": "prj-1/W1/S2", "path": "promo/export.py" })
office_work_review({
  "work_ref": "prj-1/W1", "sub_ref": "prj-1/W1/S2", "decision": "accept", "reason": "核验通过"
})
```

### 流程 B：阻塞等待、经理委派与恢复
```json
// 1. 承办人声明等待
office_work_update({
  "work_ref": "prj-1/W2", "action": "wait", "reason": "等待外部接口凭证", "on": "vendor"
})

// 2. 经理读取阻塞统筹信，选择委派回承办岗位或设截止期
office_coord_respond({ "item": "<work.blocked letter_id>", "choice": "delegate", "reason": "由当前岗位继续跟进" })

// 3. 阻塞解除后，承办人恢复并继续交付
office_work_update({ "work_ref": "prj-1/W2", "action": "continue", "note": "已拿到凭证" })
```

### 流程 C：发信、投递前修订与回信
```json
// 发行动信
office_letter_send({
  "operation_ref": "ask-review-001", "to": "@qa.seat",
  "subject": "请确认发布清单", "intent": "request",
  "need": "核对清单并回信确认", "body": "清单已更新至工作区。"
})

// 若尚未开始投递且发现笔误，按当前 content_version=1 原地修订
office_letter_revise({
  "letter_id": "<letter_id>", "to": "@qa.seat", "content_version": 1,
  "body": "清单已更新至工作区，重点核对第 2 项。"
})

// 收件人读信并回信（省略 to 自动回原发件人）
office_letter_read({ "letter_id": "<letter_id>", "target": "@qa.seat" })
office_letter_send({
  "operation_ref": "reply-review-001", "reply_to": "<letter_id>",
  "subject": "Re: 请确认发布清单", "intent": "fyi", "body": "已核对通过。"
})
```

---

## 9. 命令行参考（`office-cli` 与 `office-agy`）

安装器将 `office-cli` 放入 `~/.local/bin/office-cli`（若本机已安装 `agy`，同时安装 `~/.local/bin/office-agy`）。

### `office-cli`
全局选项：`office-cli [--home DIR] [--box BOX] [--descriptor FILE] [--json] [--locale zh|en] <command>`

- **与 MCP 同口径的常用命令**：
  - `whoami [--include-todo]`、`lookup [--query] [--project-ref]`
  - `send <to> [--subject] [--intent] [--need] [--body] [--body-file F] [--reply-to] [--keep-open] [--cc] [--operation-ref] [--retry-ref]`
  - `list [--target] [--include-archived] [--cursor] [--limit]`、`read <letter_id> ...`、`archive <letter_id> [--unit]`、`revise`、`retract`
  - `work list|get|runnable|read|create|update|withdraw|publish|review`
  - `coord respond <item> <choice> [--reason] [--deadline]`
  - `request create|list|decide|withdraw|revoke|admin-set`、`handover return <position>`、`position retire <position> [--cancel-work]`、`identity deactivate`、`binding revoke`
  - `project create`、`grant create|revoke|list|show`、`usage read`、`release status`
- **本机资源管理命令（与 MCP 工具同一套定义）**：
  - `office-cli --json resources list [--project-ref REF] [--workspace-ref REF]`（等价 `office_resource_list`）
  - `office-cli resources set <resource_id> <host> [--enabled=true|false] [--expected-enabled=true|false] [--project-ref REF] [--workspace-ref REF]`（等价 `office_resource_set`）
- **对象与布尔参数规则**：对象字段传 JSON 字符串（如 `--create '{"position":{}}'`）；布尔字段用 `--final` 或 `--enabled=false`。注意：需要本人无 `target` 申请任职时，请优先使用宿主 MCP 工具 `office_request_create`。

### `office-agy`（Antigravity 自动唤醒交互入口）
```sh
office-agy [--home DIR] [--cwd DIR] [--resume ID] [--agy BIN] [--app-data-dir DIR] [--gemini-dir DIR] [--debug] [-- <extra agy acp flags>]
```
会话内支持 `/cancel`（中断当前回合，等同 `Ctrl+C`）与 `/exit` / `/quit`（正常退出，等同 `Ctrl+D`）。

运行 `office-agy --revoke-office-permissions [--home DIR]` 可撤销选定 Office home 的持久 Office MCP 授权。授权流程见[宿主接入与行为差异](HOSTS.md#antigravity-agy)。
