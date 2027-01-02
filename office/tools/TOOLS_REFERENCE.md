# BOXZ OFFICE 工具与 CLI 参考

[English](TOOLS_REFERENCE.en.md) · [返回 README](../../README.zh-CN.md) · [使用指南](USER_GUIDE.md) · [宿主接入与行为差异](HOSTS.md)

六个宿主使用同一套 29 个公开工具，定义在 [office_tool_spec.mjs](../ext/office_tool_spec.mjs)。下表的 `*` 表示必填，每个字段的说明随工具一起给到模型。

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
| `office_letter_read` | 读一封信。 | `letter_id*`, `target`, `include_archived`, `cursor`, `limit` |
| `office_letter_send` | 写信。只说“收到”的不用发；Work 做完不用写信汇报，交付时邮局会通知。回执里的 wakes 是这封信叫醒了谁。 | `to`, `subject*`, `intent`, `need`, `body*`, `reply_to`, `keep_open`, `cc`, `operation_ref` |
| `office_letter_revise` | 投递开始前，改或撤回自己发的信。 | `letter_id*`, `to*`, `content_version*`, `retract`, `subject`, `need`, `body` |
| `office_letter_archive` | 归档来信，不通知任何人。请求信回信或归档就算办完，回信时会自动归档；通知和告知送到就算办完，不用归档。 | `letter_id*`, `target` |

### Work

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_work_list` | 查 Work；填 query 时做完的也一起找。role=managed 加项目可看管理清单和统筹经验。 | `role`, `project_ref`, `top_level`, `state`, `query`, `cursor`, `limit` |
| `office_work_get` | 打开一件 Work，看目标、材料和可用动作。回执已经答了问题就不用再打开。复审时把 review_compare_to 交给 office_work_read 看改动。 | `work_ref*`, `history`, `material`, `source`, `cursor` |
| `office_work_create` | 在和用户共用的待办清单里记一件：有好几步的、要交出东西的、要等的、交给别人的。用户要的新事是大 Work；为它做的（测试、安装、补修、他看过后要的修改）是挂在下面的小 Work，它做完了也照样挂。审核不另记一件，填 `reviewer`。同样的活再做一次不新建：在原来那件上再来一轮。小 Work 的 assignee 填 temporary，交给后台的临时工，适合杂活、核对和调研，回执会叫醒你。已经做完才来记的填 result（做成了什么），直接记成已完成。 | `project_ref`, `parent_work_ref*`, `objective*`, `assignee`, `reviewer`, `planned`, `recurrence`, `result`, `acceptance`, `references`, `relations`, `scope`, `operation_ref` |
| `office_work_update` | 改一件没结束的 Work，一次一个 action。做完的可以用 again 再来一轮；已结束的别的只能改 parent_work_ref 和 references。 | `work_ref*`, `expected_version`, `action*`, `sub_ref`, `assignee`, `parent_work_ref`, `recurrence`, `scope`, `reviewer`, `objective`, `acceptance`, `add`, `remove`, `note`, `on` |
| `office_work_publish` | 存稿或交付成果。final=true 正式交付，邮局把说明送给审核人或派活的人，不用另写信。退回后在原 Work 改好再交。 | `work_ref*`, `expected_version`, `files`, `note`, `replaces`, `final`, `next_round`, `cycle`, `issue` |
| `office_work_read` | 读提交里的文件。给 compare_to 看改了什么：先不填 path 看清单，要细看再填。 | `work_ref`, `sub_ref`, `compare_to`, `path`, `search`, `cursor`, `limit` |
| `office_work_review` | 按 Work 的要求判断这份提交。已有的证据直接用，重点查实质风险。复审先看上次的问题和这次的改动。只为影响交付的问题退回，并写清怎么复查。 | `work_ref*`, `sub_ref*`, `decision*`, `reason`, `evidence` |
| `office_coord_respond` | 答复 Work 卡住的通知，或说某个会话出事的提醒。 | `item*`, `choice*`, `reason`, `deadline` |

### 申请与授权

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_request_create` | 提申请：开信箱、上岗、建项目、要权限等。你有权的当场办好，其余送给能批的人。想上岗，先用 office_lookup 找到项目，再提 kind=holder。 | `kind*`, `target`, `reason*`, `position`, `params`, `create`, `operation_ref` |
| `office_request_list` | 列自己的申请和你能批的申请。 | `state`, `limit`, `cursor` |
| `office_request_decide` | 处理送到你这里的申请，或收回自己的。 | `request_ref*`, `decision*`, `reason`, `expected_version` |

### 岗位

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_position_profile` | 看岗位职责，以及你能不能改。 | `position*` |
| `office_position_update` | 改岗位职责，或交还自己的岗位。 | `position*`, `action*`, `duties`, `expected_duties` |
| `office_position_knowledge_read` | 读岗位经验。 | `position*`, `version` |
| `office_position_knowledge_update` | 维护岗位经验，改之前先读。 | `position*`, `action*`, `id`, `text`, `section`, `why`, `use_for`, `when`, `expected_version`, `to_version` |

### 项目文档

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_project_document` | 项目文档的名单：以后的活要照着做的文件，开活时大家都会看到。用户交来的、你写出来的、干活时看到的，是这种就加，不用先问。只管一件活的报告和清单不加；一两句话的规矩记进岗位经验。 | `action*`, `name*`, `file`, `about`, `project_ref` |

### 用量、版本与资源

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_usage_read` | 看自己或项目的模型用量。 | `project_ref`, `group_by`, `limit`, `cursor` |
| `office_release_status` | 看各窗口加载的邮局版本、额度和投递情况。outdated=true 的还在用旧版，要重开；running=false 的进程已退出，不用管。 | `project_ref` |
| `office_resource_list` | 列本机 Skills 和 MCP。 | `project_ref`, `workspace_ref` |
| `office_resource_set` | 开关一个本机 Skill 或 MCP。项目里只能关掉，或重新跟随全局；全局没开的，项目里不能开。若提示归档项目的文件夹找不到，接回后再关一次。 | `resource_id*`, `host*`, `enabled*`, `expected_enabled*`, `project_ref`, `workspace_ref` |

### 共享工具

| 工具 | 用途 | 字段 |
|---|---|---|
| `office_shared_tool_call` | 运行一个共享工具。不填 `name` 时列出现有的。超过 45 秒的给 `run_id`，跑完来信；带 `run_id` 再调一次可以现在等。 | `name`, `args`, `run_id` |
| `office_shared_tool_register` | 登记、更新或删掉一个共享工具。登记就是提交申请，批准之前什么都不跑；管理员或用户批准后，用 `test_args` 真跑一次，跑通才登记，结果来信。更新要带 `expected_version`，只写要改的几项（`params` 要改就整份写全）；改 `run`、`service`、`params` 要再批。 | `name*`, `description`, `params`, `run`, `service`, `maintainer`, `test_args`, `expected_version`, `remove` |

登记时：

- `run` 三选一：`{command:[程序, 参数…], cwd?}`，`{参数名}` 换成调用者填的值，不经过 shell；`{url, method?}`，参数作为 JSON 发过去，GET 放在网址后面；`{mcp:[程序, 参数…], tool, cwd?}`，参数从那个服务器读，不用写。
- `service` 只给要先开着的本机服务：`{check, start?, stop?, cwd?}`。`check` 是开着时能打开的网址，没开时邮局用 `start` 启动，15 分钟没人用就停掉。`stop` 只在服务归别的程序管时写（要和 `start` 一起写），比如开机自启的、Docker 里的：怎么停它。本来就开着的，邮局不会自己去停。
- 文件写完整路径，放在长期保留的位置。密钥不写进来，让脚本自己去读。
- `maintainer` 是出问题找的岗位，没人管就不填。写的是别人时，邮局写信通知它。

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

同样的活再来一轮：

```js
office_work_publish({ work_ref: "prj-1/W3", note: "第 1 局 412 分，开局没侦察", final: true, next_round: "第 2 局：先派一个侦察" })   // 自己接着做
office_work_update({ work_ref: "prj-1/W4", action: "again", note: "换成折线图" })   // 原来做的人或临时工再做一轮
```

等待与解除：

```js
office_work_update({ work_ref: "prj-1/W2", action: "wait", note: "等对方给接口密钥", on: "供应商" })
office_coord_respond({ item: "<阻塞通知的信件编号>", choice: "continue" })
office_work_update({ work_ref: "prj-1/W2", action: "continue", note: "密钥已到" })
office_work_update({ work_ref: "prj-1/W2", action: "wait", on: "prj-1/W5" })   // W5 做完自动不再等
```

登记一个共享工具，再用它：

```js
office_shared_tool_register({
  name: "say", description: "把英文文字读成语音，给回 wav 文件的完整路径",
  params: { text: { type: "string", description: "要读的英文" }, speed: { type: "number", description: "语速", default: 1.0 } },
  run: { command: ["python3", "/path/to/say/say.py", "{text}", "{speed}"] },
  maintainer: "@app.dev", test_args: { text: "Hello" }
})
// 批准并试跑通过后，任何会话都可以调用：
office_shared_tool_call({ name: "say", args: { text: "Your report is ready." } })
```

## 命令行

安装器把 `office-cli` 放进 `~/.local/bin`（装有 `agy` 时还有 `office-agy`）。

### `office-cli`

一条命令对应一次工具调用，字段与工具相同。`office-cli --help` 列出全部命令，`office-cli help work create` 说明一条命令的每个字段。

```sh
office-cli join qoder                      # 六个宿主之外的 agent 加入，见 HOSTS.md 的「其他 agent」
office-cli --box qoder-3f2a9c1d list       # 加入后每条命令带上拿到的名字
office-cli --box qoder-3f2a9c1d list @qa.seat   # 看自己岗位的信；列自己的信时，哪个岗位有没看的，会连这条命令一起给出
office-cli --box qoder-3f2a9c1d wait       # 放到后台等信，来信就结束；六个宿主里的会话不用它
office-cli whoami --include-todo
office-cli send @qa.seat --subject "发布清单" --intent request --need "核对并回复" --body-file note.md
office-cli --json work get prj-1/W1
```

对象字段写 JSON（如 `--create '{"position":{}}'`），列表用逗号隔开，内容里本来就有逗号时写成 JSON 数组，布尔字段写 `--final` 或 `--enabled=false`。

### `office-agy`（Antigravity 自动唤醒交互入口）
```sh
office-agy [--home DIR] [--cwd DIR] [--resume ID] [--model MODEL] [--agy BIN] [--app-data-dir DIR] [--gemini-dir DIR] [--debug] [-- <extra agy acp flags>]
```
会话内支持 `/model`（列出或切换模型）、`/cancel`（中断当前回合，等同 `Ctrl+C`）与 `/exit` / `/quit`（正常退出，等同 `Ctrl+D`）。

运行 `office-agy --revoke-office-permissions [--home DIR]` 可撤销选定 Office home 的持久 Office MCP 授权。授权流程见[宿主接入与行为差异](HOSTS.md#antigravity-agy)。
