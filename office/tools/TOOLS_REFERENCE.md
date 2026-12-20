# BOXZ OFFICE 1.1 Preview 5.3 工具与 CLI 参考

[English](TOOLS_REFERENCE.en.md) · [返回 README](../../README.zh-CN.md) · [使用指南](USER_GUIDE.md) · [宿主接入与行为差异](HOSTS.md)

六个宿主使用同一套 28 个公开工具，定义在 [office_tool_spec.mjs](../ext/office_tool_spec.mjs)。下表的 `*` 表示必填，每个字段的说明随工具一起给到模型。

## 通用规则

- **身份**由宿主的受控连接给出，参数里不能指定。
- **被拒绝**时返回 `reason_code` 和一句原因，没有改动任何东西。
- **版本**：改 Work 或交付前先用 `office_work_get` 读一次，之后会自动带上读到的版本。版本已变会以 `stale` 拒绝，重读即可。
- **写信的 `intent`**：新信三选一。`fyi` 不叫醒；`notify` 叫醒对方来看，不用回；`request` 叫醒，对方要办事或答复。只是答复的回信不用填，对方在等这个答复就会叫醒他。
- **结果未知（`outcome_unknown`）**：请求可能已经生效，先读回现状。新建 Work、发信和提申请可以带一个自选的 `operation_ref`，用同一编号重试不会办两次。
- **升级后**，已打开的会话重连或重载才会看到新的工具说明。

## 工具

### 身份与查找

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_whoami` | 查看身份、岗位、职责、权限、额度和收信状态。 | `include_todo` |
| `office_lookup` | 查项目、经理和能写信的地址。给出项目可查它的岗位和 Work 参与人，你管理的项目还会给工作区名字。 | `query`, `project_ref`, `roster` |

### 信件

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_letter_list` | 列收件箱，新的在前，默认个人箱。delivery_unresolved 的信不要自己重发。 | `target`, `include_archived`, `cursor`, `limit` |
| `office_letter_read` | 读一封信。读过不等于办完。 | `letter_id*`, `target`, `include_archived`, `cursor`, `limit` |
| `office_letter_send` | 写信。只是说“收到”的信不用发。下一步是你自己的就接着做。Work 做完了不用写信汇报，交付时邮局会通知派活的人，证据补到 Work 上。回执里的 wakes 是这封信叫醒了谁。 | `to`, `subject*`, `intent`, `need`, `body*`, `reply_to`, `keep_open`, `cc`, `operation_ref` |
| `office_letter_revise` | 投递开始前，改或撤回自己发的信。 | `letter_id*`, `to*`, `content_version*`, `retract`, `subject`, `need`, `body` |
| `office_letter_archive` | 归档来信，只是整理，不算办完，也不通知谁。回过的信会自动归档，通知看过就算结清，都不用再归档。 | `letter_id*`, `unit` |

### Work

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_work_list` | 查 Work，接到要求先看有没有原单；填 query 时做完的也一起找。role=managed 加项目可看管理清单和统筹经验。 | `role`, `project_ref`, `top_level`, `state`, `query`, `cursor`, `limit` |
| `office_work_get` | 打开一件 Work，看目标、材料和可用动作。助手的回执已经答了问题就直接用。临时工的交付被退回后由经理接手。复审时把 review_compare_to 交给 office_work_read 看改动。 | `work_ref*`, `history`, `material`, `source`, `cursor` |
| `office_work_create` | 在和用户共用的待办清单里记一件。用户要的一件新事是大 Work，有要求、有交付、能验收；几件一起发的一个版本也算。为某件做的每一步（测试、审核、安装、发它自己的版本、再跑一轮、补修、用户看过成果要的修改）是小 Work，挂在那件下面，谁做都行，那件做完了也照样挂。现在做不了的用 planned=true。小 Work 的 assignee 填 temporary，便宜的临时工就在后台做，和子代理一样，适合杂活、核对和调研。派出去的不用自己再做，接着做别的或结束本轮，回执会叫醒你。整套回归或需要岗位经验的交常驻助理。 | `project_ref`, `parent_work_ref*`, `objective*`, `assignee`, `reviewer`, `planned`, `recurrence`, `acceptance`, `references`, `relations`, `scope`, `operation_ref` |
| `office_work_update` | 改一件没结束的 Work，一次一个 action。已结束的只能改 parent_work_ref 和 references，后续要做的用 office_work_create 另建，挂在它下面。待审的先退回或撤回再改。 | `work_ref*`, `expected_version`, `action*`, `assignee`, `recurrence`, `scope`, `reviewer`, `objective`, `acceptance`, `add`, `remove`, `note`, `on`, `parent_work_ref` |
| `office_work_publish` | 存稿或交付成果。达到要求才用 final=true 正式交付，邮局会把交付说明送给审核人或派活的人，不用另写信汇报。退回后在原 Work 改好再交。 | `work_ref*`, `expected_version`, `files`, `note`, `replaces`, `final`, `cycle`, `issue` |
| `office_work_withdraw` | 撤回自己还没审的提交。 | `work_ref*`, `sub_ref*` |
| `office_work_read` | 读提交里的文件。给 compare_to 看改了什么：先不填 path 看清单，要细看再填。 | `work_ref`, `sub_ref`, `compare_to`, `path`, `search`, `cursor`, `limit` |
| `office_work_review` | 按 Work 的要求判断这份提交。已有的证据直接用，重点查实质风险。复审先看上次的问题和这次的改动。只为影响交付的问题退回，并写清怎么复查。 | `work_ref*`, `sub_ref*`, `decision*`, `reason`, `evidence` |
| `office_coord_respond` | 答复 Work 受阻的通知，或说某个会话出事的提醒。 | `item*`, `choice*`, `reason`, `deadline` |

### 申请与授权

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_request_create` | 提申请：开信箱、上岗、建项目、要权限等。你有权的当场办好，其余送给能批的人。想上岗，先用 office_lookup 找到项目，再提 kind=holder。 | `kind*`, `target`, `reason*`, `position`, `params`, `create`, `operation_ref` |
| `office_request_list` | 列自己的申请和你能批的申请。 | `state`, `limit`, `cursor` |
| `office_request_decide` | 处理送到你这里的申请，或收回自己的。 | `request_ref*`, `decision*`, `reason`, `expected_version` |
| `office_handover_return` | 交还自己的岗位。信、Work 和待办留在岗位上。 | `position*` |

### 岗位

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_position_profile` | 看岗位职责，以及你能不能改。 | `position*` |
| `office_position_duties_set` | 更新岗位职责，在任的人会收到通知。 | `position*`, `duties*`, `expected_duties*` |
| `office_position_knowledge_read` | 读岗位经验。 | `position*`, `version` |
| `office_position_knowledge_update` | 维护岗位经验，改之前先读。 | `position*`, `action*`, `id`, `text`, `section`, `why`, `use_for`, `when`, `expected_version`, `to_version` |

### 用量、版本与资源

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_usage_read` | 看自己或项目的模型用量。 | `project_ref`, `group_by`, `limit`, `cursor` |
| `office_release_status` | 看各窗口加载的邮局版本、额度和投递情况。outdated=true 的还在用旧版，要重开；running=false 的进程已退出，不用管。 | `project_ref` |
| `office_resource_list` | 列本机 Skills 和 MCP。 | `project_ref`, `workspace_ref` |
| `office_resource_set` | 开关一个本机 Skill 或 MCP。若提示归档的工作区离线，接回后再关一次。 | `resource_id*`, `host*`, `enabled*`, `expected_enabled*`, `project_ref`, `workspace_ref` |

## 例子

交付、退回与再交付：

```js
office_work_create({ project_ref: "prj-1", parent_work_ref: "new", objective: "导出报告", acceptance: "支持 TXT",
  assignee: "@dev.seat", reviewer: "@qa.seat", scope: "promo" })
office_work_get({ work_ref: "prj-1/W1" })
office_work_publish({ work_ref: "prj-1/W1", files: ["export.py"], final: true })
office_work_review({ work_ref: "prj-1/W1", sub_ref: "prj-1/W1/S1", decision: "return", reason: "空报告会报错" })
office_work_publish({ work_ref: "prj-1/W1", files: ["export.py"], final: true })
office_work_review({ work_ref: "prj-1/W1", sub_ref: "prj-1/W1/S2", decision: "accept" })
```

等待与解除：

```js
office_work_update({ work_ref: "prj-1/W2", action: "wait", note: "等对方给接口密钥", on: "供应商" })
office_coord_respond({ item: "<阻塞通知的信件编号>", choice: "delegate" })
office_work_update({ work_ref: "prj-1/W2", action: "continue", note: "密钥已到" })
office_work_update({ work_ref: "prj-1/W2", action: "wait", on: "prj-1/W5" })   // W5 做完自动不再等
```

## 命令行

安装器把 `office-cli` 放进 `~/.local/bin`（装有 `agy` 时还有 `office-agy`）。

### `office-cli`

一条命令对应一次工具调用，字段与工具相同。`office-cli --help` 列出全部命令。

```sh
office-cli whoami --include-todo
office-cli send @qa.seat --subject "发布清单" --intent request --need "核对并回复" --body-file note.md
office-cli --json work get prj-1/W1
```

对象字段写 JSON（如 `--create '{"position":{}}'`），布尔字段写 `--final` 或 `--enabled=false`。

### `office-agy`（Antigravity 自动唤醒交互入口）
```sh
office-agy [--home DIR] [--cwd DIR] [--resume ID] [--model MODEL] [--agy BIN] [--app-data-dir DIR] [--gemini-dir DIR] [--debug] [-- <extra agy acp flags>]
```
会话内支持 `/model`（列出或切换模型）、`/cancel`（中断当前回合，等同 `Ctrl+C`）与 `/exit` / `/quit`（正常退出，等同 `Ctrl+D`）。

运行 `office-agy --revoke-office-permissions [--home DIR]` 可撤销选定 Office home 的持久 Office MCP 授权。授权流程见[宿主接入与行为差异](HOSTS.md#antigravity-agy)。
