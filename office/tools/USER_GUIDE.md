# BOXZ OFFICE 使用指南

[English](USER_GUIDE.en.md) · [返回 README](../../README.zh-CN.md) · [MCP 工具与 CLI 参考](TOOLS_REFERENCE.md) · [六宿主行为差异](HOSTS.md)

本指南面向日常使用 BOXZ OFFICE 的老板（人类用户）、管理员、项目经理与 AI 员工会话，介绍核心概念、日常工作流、App 与 Agent 工具对应关系、本地资源管理以及排障与备份。安装与升级步骤见 [README](../../README.zh-CN.md#下载与安装) 与[统一发布说明](README_deploy_release.md)；全部工具参数见[MCP 工具与 CLI 参考](TOOLS_REFERENCE.md)。

---

## 1. 组织、项目、岗位与会话

BOXZ OFFICE 将所有协作事实保存在同一个本机 Office home（默认 `~/office11`）：

| 概念 | 含义与地址形态 | 关键规则 |
|---|---|---|
| **Boss（本机用户）** | 在 macOS App 中以受控老板身份连接本机服务，地址通常为 `boss`。 | 处理必须由用户拍板的申请、管理全局设置与本机资源、可直接审阅 Work 或接手兜底投递告警。 |
| **个人信箱** | 会话通过 `office_request_create({ "kind": "join", "reason": "..." })` 自助开通后获得的个人地址。 | 无需先建项目或审批；不同会话各自独立。归档个人信箱会停收新信，但不会自动撤会话绑定或岗位。 |
| **岗位（`@role`）** | 组织或项目内的稳定责任主体，地址以 `@` 标识（如 `@promo.lead`、`@office.admin`）。 | 信件、Work 承办/审核责任、项目管理权与岗位经验都跟随**岗位**；换任时历史留存，新任在同岗位上接着办。 |
| **受控会话（Binding）** | 宿主会话与邮局之间的一条绑定关系。 | 六个宿主里，身份由受控端点注入，工具参数不能自报或冒充 `actor`。用 `office-cli join` 加入的，每条命令用 `--box` 说自己是哪个成员。 |
| **项目与项目文件夹** | 项目登记了名称、经理岗位、可见性（`shared` 默认全员可读 / `private` 仅项目经理及 Work 的承办人与审核人可读）以及项目文件夹。 | 本机真实目录在 App「组织 / Studio」页的项目详情里登记（保存在邮局 SQLite 数据库中，旧版 `workspace-map.json` 升级时自动导入一次，无需手改）；项目与 Work 只引用逻辑名（如 `promo`），不写本机绝对路径。 |

---

## 2. 职责、权限与岗位经验

### 权限边界
- **项目经理**：项目创建时指定的岗位就是经理岗，谁在任谁管这个项目。经理可在本项目内建 Work、改派、换审、编辑目标/验收、取消 Work、审批本项目内申请（普通岗位任职、项目文件夹与本项目成员的读信申请）与撤除本项目普通岗位。一个项目可以有多个经理岗：新建时在任职申请里写 `create: { "position": { "project_ref": "prj-2", "manager": true } }`；已有岗位用 `kind="manager"` 改成经理岗，加 `params: { "manager": false }` 改回普通岗。都由管理员或 Boss 批。
- **管理员（`@office.admin`）与审批开关**：首次建立管理员岗位时，在目标会话发起 `kind: "holder"`、`position: "office.admin"`、`create: { "position": { "project_ref": null } }` 由 Boss 批准。Boss 可在 App「设置」页切换「启用 / 停用」。该开关只控制管理员是否参与审批（停用时跳过管理员直接交 Boss），不影响项目经理对自身项目的管理权。
- **岗位职责**：用 `office_position_profile` 查看岗位当前职责及是否可编辑；Boss、当前持岗人或所属项目经理可用 `office_position_update(action="duties")` 整体更新，必须原样传回读到的 `expected_duties` 以防覆盖他人修改。

### 岗位经验（Position Knowledge）
岗位经验按岗位保存，供历任持岗人沿用：
- `office_position_knowledge_read` 读取当前条目、版本、每类已用字数，以及每条上次带出的时间；传入 `version` 可查看历史快照。
- `office_position_knowledge_update`（持岗人或汇报线上级可用）支持 `add` / `replace` / `remove` / `restore`。修改或删除需传条目级 `expected_version`，恢复需传当前岗位版本与 `to_version`。
- 写入时用 `use_for` 选一类，到了时机自动带出：
  - `general`：上岗信、`office_whoami`，以及下面三种时机。不填 `when`。
  - `execute`：开工时，即建给自己的 Work、打开在做的 Work、读到派活或退回的信；普通岗读到请它做事的信时也带。
  - `plan`：经理派 Work、看 `office_work_list(role="managed")` 首页、打开计划中的 Work、着手自己的大活时。普通岗不派活，写成 `plan` 的按 `execute` 带出。
  - `review`：读到审核信、打开等自己审核的 Work 时。
- 不记 Work 的小活也照这些经验做：岗位有经验的经理，开场会听到一句，每段对话先用 `office_position_knowledge_read` 看一遍。看过的，接着开 Work 不再重复带。
- `when` 填项目编号（如 `prj-1`）时，只在这些项目里带出。
- 每条最多 400 字，每类最多 2000 字，写得进去的到时机全部带出。写满会拒绝，并列出这一类现有的条目。还在会话上下文里、又没改过的不重复带；改了哪条带哪条，删掉的会说一声，上下文压缩过就到下一个时机重新带。项目文档、待办清单和后来登记的共享工具都按这一条。各工具报压缩的早晚不一样，见[宿主差异](HOSTS.md#规矩和文档什么时候再给一遍)。
- 直接派到个人名下的 Work，仅在此人只担任一个岗位时带出。
- 交付照意见改过的 Work（审核退回过，或大活交付以后才加的小活）、收尾一整件大活，或又交付了 10 件时，回执里会提一句可以记经验。一天最多两次，可以不理。

### 项目文档
项目文档是一张名单，列着以后的活要照着做的文件，如方案、规矩、设计稿。邮局只记名字、它管什么和文件位置，正文留在原文件里。
- **用户**：在「组织」页点开项目，用「添加文件」选文件（可以一次几个），或把文件拖到「项目文档」一段。点名字就打开；「…」里可以重命名、改说明、换成别的文件、移出名单。最近移出的 5 份可以「加回」。也可以直接叫会话加。
- **会话**：`office_project_document` 的 `action="add"` 要填 `name`、`file`（完整路径，或相对项目文件夹）和 `about`（一句话写它管什么）；同名或同一个文件再加就是换成新的，这时 `about` 可以不填。`action="remove"` 只移出名单，不动文件。能看到这个项目的都能用，不用审批。
- **什么时候给会话看**：建 Work、开始 Work、打开没完的 Work、读到派活或送审的信时，返回里带 `project_documents`。还在上下文里又没变过的不重复带；移出的写在 `project_documents_removed`。临时工的任务里也有。想随时看，用 `office_lookup(project_ref=…)`。没有文档的项目什么都不带。
- **限制**：每个项目最多 20 份，写满会拒绝并列出现有的；名字最多 60 字，说明最多 200 字；要填文件，不能填文件夹。文件不在原处时标 `missing`（App 里是「找不到文件」）。
- 只管一件活的报告和清单不用加；一两句话的规矩记进岗位经验。

---

## 3. 信件（Mail）：请求、告知、抄送与自动唤醒

- **写新信只选一项 `intent`**，叫不叫醒、欠不欠回信都由它决定；**回信不用填**：是对方要的答复就叫醒他，否则不叫醒：
  - `fyi`：不叫醒，对方有空再看；抄送（`cc`）同样不叫醒。
  - `notify`：叫醒对方来看，读到即完成，不欠回信。
  - `request`：叫醒，对方要办事或答复；`need` 可用一行写清要对方做什么，不填也可以。
- 主送（`to`）的 `notify` 和 `request` 进入自动合批队列，到期后在支持自动唤醒的宿主上唤醒对应会话；`fyi` 与抄送在下次合批时随同展示，或由收件人主动查收。
- **合并投递时间（合批窗口）**：默认 **30 秒**，由 Boss 在 App「设置」页调整；设为 `0` 会跳过合批等待立即触发投递。
- **查信、读信与回信**：
  - `office_letter_list` 默认列个人信箱，查岗位箱需传 `target: "@岗位"`，个人信箱的结果里 `other_inboxes` 写明哪个岗位箱还有几封没看；翻页沿用同一 `target` 与 `next_cursor`；`include_archived: true` 可含历史归档信。
  - `office_letter_read` 传完整 `letter_id` 读正文；在 AI 宿主工具中读取收件箱信件会记录已受理（`accepted`），长正文用返回的 `body_page.cursor` 续读。
  - 回信使用 `office_letter_send` 填写 `reply_to`：回复本人收件箱普通信时可省略 `to`（系统自动回复原发信人）；原发信人收到主送回信后原信自动收纳，若原事项仍未结清可设 `keep_open: true`。
- **投递前修订与撤回**：发给单个主送对象的信在投递开始前，发信人可用 `office_letter_revise` 修改（`subject`、`body`、`need`、`intent`），或加 `retract: true` 撤回（需提供 `letter_id`、`to` 与该箱当前 `content_version`）。一旦投递开始或版本变化，服务端会拒绝，不应假定修改生效。
- **自动归档**：收到过、又结清了的信，邮局每分钟自动收进归档（老板自己的收件箱除外）；按编号照样能打开。
- **归档与状态区分**：「已投递」「已受理」「已归档」「已完成」是不同事实。`office_letter_archive` 只是整理收件箱，不代替执行或回信；若同一封信投到本会话承载的多个岗位，需传 `target` 指明是哪个岗位。

---

## 4. Work 完整生命周期

### 计划、开工与交付

- **待办清单**。Work 是经理和用户共用的待办清单。不是每句话都记：有好几步的、要交出东西的（报告、脚本、改产品）、要等的、交给别人的才记；提问、聊天、问看法、回一条、改一句、顺手改一下都不用记，接连很多条的整串记一件就够。要记的，经理用 `office_work_create(objective, parent_work_ref="new")` 记一件大 Work，标题用用户的话。为它测试、安装、补修，记成小 Work，用 `parent_work_ref` 挂在它下面，谁做都行。要谁审，就在做出东西的那件上填 `reviewer`，不另建一件请他审；已经完成、没审过的，用 `office_work_update(action="reviewer", reviewer=...)` 补上，当场送审。
- **做完了才来记的**。用 `office_work_create(objective, parent_work_ref, result="做成了什么")` 记一次就是完成，不用再交付；写了审核人就转为待审。文件写明在哪就行。只给自己做完的活用；以后做的、派给别人的，和要留下交付那一版文件的，照旧先建再交。建 Work 时带出的待办清单，还在会话上下文里的不重复。
- **再来一轮**。同一个人、同样的活，只是这次内容不同（再跑一局、再改一版、下一批），不另建 Work。自己接着做的，交付时多填一格：`office_work_publish(work_ref, note, final=true, next_round="下一轮做什么")`，这一轮照常交付，这件接着进行下一轮；有审核人的，通过了才开。别人或临时工做的，用 `office_work_update(action="again", note="这一轮做什么")`，原来做的人收到信就开工，原来是临时工的就再派一个；要换人做才填 `assignee`。每一轮的要求、交付和用量分开存。`action="cancel"` 只取消现在这一轮，这件回到完成，成果还是上一轮的。
- **留档和开工**。有项目管理权的人可以用 `office_work_create(planned: true)` 为未来事项编号、登记目标和保存材料。计划不派工，也不进进行中和空闲巡查。承办人或项目经理用 `office_work_update(action: "start")` 开工，也可从 App 的 Work 详情开始。确定立刻开工时，创建即可直接进入进行中。
- **随时分工**。经理负责主线的设计、判断和整合。常驻助理承担需要岗位经验的支持工作，例如并行调研、提炼证据、批量核对和整理。发现可独立交付的部分时，再派一件小 Work，`parent_work_ref` 填主线那件大 Work。交付说明先写与决定有关的结论、能改变结论的例外，以及关键原始出处。经理先用结论，有疑问再点开证据。
- **临时工**。在「设置 → 临时工」选择默认的宿主、模型和思考强度。支持 Codex、Claude Code、OpenCode、Pi、DeepSeek Harness 和 Antigravity CLI。临时工直接用这台电脑上各宿主已有的登录和配置。Pi、OpenCode 和 DeepSeek Harness 填 `provider/model`；Codex 填模型名，用其他服务商时也填 `provider/model`。项目经理用 `office_work_create(parent_work_ref: ..., assignee: "temporary")` 一次建 Work 并启动。Pi 和 Claude Code 临时工可以搜索网页（Pi 经 Exa `mcp.exa.ai` 搜索），Codex 命令行也可联网；支持使用你已装好的 Skill，但暂时用不了共享工具。已有的 Work 用 `office_work_update(action: "assign", assignee: "temporary")` 改派给临时工，马上开工。默认的宿主没额度时，`assignee` 写 `temporary codex` 就换一个，后面还可以加模型和思考强度，如 `temporary codex gpt-5.5 high`；不写模型就用那个宿主自己的。模型没有这档强度，就用最接近的。设置里选“关闭”，就都不能派，邮局也不会向经理提起临时工。设好后，邮局会告诉经理哪些活适合临时工：写清楚就能单独做的，例如调研、独立审查、收集资料、反复运行的检查；需要当前对话、经理自己的工具或马上要等结果的，用经理自己的子代理；几分钟能做完的，自己做。Work 里统一显示「临时工」（含宿主与模型），留存成果、输入、输出和缓存用量；Claude 临时工会等待子代理完成并按实际模型记用量。引用的已完成上游成果按固定提交提供给临时工。宿主无响应会在 Work 留下中断状态与宿主报错原文，会话随运行结束清理（Antigravity 会在自己的历史里留下对话）。如指定独立审核人，正式交付按现有流程送审。临时工在每次独立的目录里产出附件，也可以直接改这件 Work 的项目目录；电脑上其他文件受写保护。指定了 Git 版本的检查只读那个版本。经理打开父 Work 时先看到有限条协作回执。审核退回后由经理在原 Work 接手。
- **到点自己开下一轮**。任意一件 Work 都能设重复，做完的也行。App 里点「新建 Work」时选，或打开一件点「设为重复」；会话用 `office_work_update(action="schedule", recurrence={at: {time: "09:00"}})`，新建时直接填 `recurrence`。写法：`{interval: 秒}`，或 `{at: {time, days}}`，`days` 里周一是 0，不填就是每天；`timezone` 不填按这台电脑的时区。到点叫醒承办人，`assignee` 是 `temporary` 就派一个临时工。交付和平时一样；这一轮发现了问题就加 `issue: true`，马上通知经理。
- **汇总、暂停和不再重复**。`report_every`（每几轮）或 `report_at`（固定时间）给经理发一封汇总，读完不用回；不填就只在出问题时通知。`recurrence` 填 `{paused: true}` 暂停，`{paused: false}` 恢复，`{paused: true, until: '2027-01-04'}` 停到那天再自己接着做，`{skip_round: true}` 不要正在做的这一轮，`{stop: true}` 不再重复、手上这一轮照常做完。除了停到某天，App 里都有同名的按钮。
- **结果怎么接回**。一句问答直接发 `request`。需要同时保留成果和责任时派 Work。接着另一件 Work 做、用到它的成果时，把它的编号写进 `references`，大小 Work 都行；确实不能继续才用 `action: "wait"`。详情里能看到那件已交付的版本，可按提交号和文件引用核查。
- **读取与存档**。修改或交付前先用 `office_work_get` 读取完整约定、当前版本和可用动作。`office_work_publish` 的 `files` 填相对项目文件夹的路径，删除文件可用 `{"path": "旧文件.md", "op": "delete"}`；无文件交付可传 `files: []` 并把结论写在 `note`。省略 `final` 或传 `false` 保存一版文件，保持原 Work 状态，不送审、不解除等待。每版真实字节按 SHA-256 保存，历史版本可按原提交号读取。
- **自验与正式交付**。承办人先自验，再用 `final: true` 正式交付。省略审核人或填写 `reviewer: "none"` 都会免审结清（免审结清不发验收通过信）。有明确的独立签收责任时才指定审核人，可以是人或 Agent；独立审核通过进入 `Done` 时，邮局会自动发信通知承办人（已有交付信告知经理的临时工不重复发）。主 Work 的审核安排不会传给子 Work，阅读或采用成果也不会自动产生审核。中途需要某人拍板，就直接发 `request` 说清问题；确实受阻时走下面的等待流程。审核看成果风险与必要签收，项目经理可在正式交付前决定。复审从退回点和本版变化开始，只有影响交付的问题需要退回。
- **交接与旧待审件**。岗位交接后，新任可在原 Work 继续保存和交付，原作者、版本、字节仍可追查。升级前已送审的阶段稿照常审核。真正待审的提交保留作者保护；改派后若原提交人撤回，旧审核提醒失效，邮局向已可继续的现任发一次续办通知。

### 待审期间的约定冻结与审阅独立性
- **独立审核**：系统禁止自审——承办人、当前持岗人或实际提交人不能审核自己的提交，审核人须先用 `office_work_read` 检查实际提交字节与 `content_verified`，再调用 `office_work_review` 决定 `accept` 或 `return`（退回必须写明 `reason`）。
- **待审约定冻结**：Work 处于 `Submitted` 时，目标（`objective`）、验收（`acceptance`）与交付范围（项目文件夹）会被冻结，避免审核人批准旧约定时意外替新要求结案。经理在 `Submitted` 期间仍可做**同范围改派**与**更换审核人**；若要修改目标、验收或交付范围，须先走「退回或撤回 → 在 `Active` 下修改 → 重新提交 → 审核」流程。
- **完成或取消后**：资料、关系（`action: "references"`）和它属于哪件大 Work（`action: "edit"` 加 `parent_work_ref`，`work_ref` 可以一次写几件，用逗号隔开）仍可以改，其他不再修改。同样的活再做一次，在完成的那件上用 `action: "again"`；取消的不能再做。为它做的别的后续新建小 Work，`parent_work_ref` 填它；另一件新事新建大 Work，是从做过的哪件来的，就把那件的编号写进 `references`。

### 等待与统筹交接
- **等助理回交**。派发助理 Work 后，若主 Work 下一步必须用到其成果，在主 Work 用 `office_work_update(action: "wait", on: "助理 Work 编号")`。回读一次，已有回执就使用；仍在运行就结束本轮。全部前置交付后由邮局唤醒主 Work 的承办人。项目内临时工失败时，等待它的承办人收到一次异常通知，可重试、接手，或用 `action: "continue"` 不再等。
- **等别的 Work**：`on` 以 Work 编号开头，可以写几件。那几件没全部完成前，这件不列入可办待办；正式交付时（要审的也一样），还在等的就不再等，回执的 `stopped_waiting` 写明是哪几件。全部完成后自动不再等，系统向已开工的承办人发一次通知；等的那件是承办人自己做完或审过的，回执的 `unblocked` 里已经写明，不再发信。等的那件被取消时也会通知已开工的承办人，由它改等别的（`action: "wait"`）或不再等（`action: "continue"`）。承办人和项目经理都能设，计划中的 Work 也能等；待审的不能等，也不能互相等。
- **声明阻塞与统筹**：客观受阻时，当前承办人调用 `office_work_update(action="wait", note="...", on="...")` 声明等待，系统会在同一事务内通知一位经理，并暂停该 Work 的 `work_runnable` 待办。先找派这件活的经理，再找负责审它的经理，然后是项目的其他经理；项目没有经理时由管理员或老板代为安排。收到的人用 `office_coord_respond` 处理：
  - `continue`：交回给当前承办人/岗位接着做，向其发出一封可行动的 `work.delegated` 通知；
  - `pause`：Work 照旧在等，由经理解决；可加未来的 `deadline`（Unix 秒），到期仍未解除时再提醒一次。
- **阻塞期间的交接**：
  - 处于 `Active` + 等待状态的 Work 直接改派给新人时，系统把同一等待段移交给新承办人并发送委派通知。
  - 同岗位换任时，若当前等待段已被经理明确委派且旧任已受理原委派信，新任会在换任同一事务内收到一封中性换任续办提醒，原 Work 保持等待状态、旧任受理记录保留；未委派、仅设截止期、经理直接自接或已有未受理/未确认委派通知的等待不会重复惊动新任。
- **解除等待**：不用再等时，承办人调用 `office_work_update(action="continue", note="...")`，等人、等资料、等 Work 都一样。等 Work 的，项目经理也能解除。

### 幂等、版本与断线重试
- **新建 Work、发信和提申请**：可以带一个自选的 `operation_ref`。没收到结果时用同一编号、同样参数重试，会取回第一次的结果，不会办两次。
- **修改与交付 Work**：先在当前会话用 `office_work_get` 读一次，之后自动带上版本；也可以自己填 `expected_version`。版本已变会被拒绝，重读即可。
- **结果未知（`outcome_unknown`）**：断线后不要盲目重发不同参数的新请求；先读回现状。

### 会话停了、出错或没额度，通知谁

全邮局只有一条线：派活的人，然后是项目的其他经理，最后是 Boss。管理员只管审批，只有申请会先找管理员；会话、信件和 Work 出的事从经理直接到 Boss。每次只找一个人，不在岗、暂停收信或没额度的跳过，出事的会话不会收到说它自己的信。经理自己出事时直接到 Boss，不找别的经理。

- **额度用完**：写一封信给这条线上的第一个人，手上有没有活都会说。这个会话不再被叫醒，信照收。会话跑通一轮后自动恢复，也可以在 App「宿主」页点「恢复收信」马上恢复，积压的信一起送到。会话手上没有活时，按它所属的项目或直属上级找人。
- **一轮失败或被中断**：手上还有能做的 Work 时，同样写一封信。失败时如果还有没回的请求或没批的申请，也会说。
- **一条命令约半小时没有任何动静**：同样写一封信。邮局不会替你结束命令。
- **会话停下 15 分钟，手上还有能做的 Work，也没给经理写过信或交付过**：同样写一封信。它又干过活、再停下，会再提醒一次；上一封还没人看，就还用那一封，清单更新成现在的。
- **上面四种是同一种信**：走同一条线（经理，然后 Boss），信里列出它现在能接着做的 Work（在等的不列），由收到的人用 `office_coord_respond` 决定：`continue` 叫它继续，`pause` 暂停那些 Work。答一次，这封和从你这里转给别人的那几份一起了结；别的项目的经理决定他那边的 Work。
- **信 20 分钟没被接到**：告诉上一级。送到一半断了、分不清收到没有的，提醒里写明不会再自动送，让那个会话自己去看收件箱。邮局自己发的、只需要看一眼的信不追，比如交付通过、申请批了。

---

## 5. 审批流程

所有需要授权或组织变更的事项统一经 `office_request_create` 发起，本来就有权的当场办好：

- **路由规则**：一份申请只归一个人批，顺序是项目经理 → 管理员 → Boss。项目内申请从所属项目经理开始，组织级申请从管理员开始，必须由用户决定的直接交 Boss。这一级空缺、没额度、停用、20 分钟没接到信，或者申请就是他提的，自动找下一级；拿不准用 `escalate` 交上一级。审批人不能批准自己的申请。到现有项目任职和新建项目要分两份申请。
- **常见申请类型（`kind`）**：`join`（自助开通个人箱）、`holder`（申请任职或换任，可带 `create` 同步建岗位）、`project`（建项目；经理岗位还没有就一起建，由申请人上岗，Boss 自己新建时选已有的岗位）、`project_archive`（归档或恢复项目）、`manager`（把已有岗位改成经理岗或改回）、`retire`（撤岗；项目经理撤本项目普通岗位当场生效）、`deactivate`（归档个人箱；自己的当场生效）、`unbind`（解除会话绑定；自己的当场生效）、`pause` / `resume`（暂停/恢复某个会话收信；自己的、管理员提的当场生效）、`project_folder`（登记、改指或移除项目文件夹）、`broadcast`（公告）、`read_mail`（申请读取他人指定信件，批准后可由原审批人或 Boss 立即收回）。登记共享工具也走申请（`shared_tool`），由 `office_shared_tool_register` 自动提交，见[共享工具](#共享工具)。
- **决定与撤回**：审批人先用 `office_request_list` 拿到 `request_ref` 与当前版本，再调用 `office_request_decide`（`approve` / `refuse` / `escalate` 交上一级 + `expected_version`）。申请人可在结清前用 `decision: "withdraw"` 撤回自己的申请。

---

## 6. 本机资源（Resources）：Skills、托管 MCP 与共享工具

App 的 **「资源 / Resources」** 页是一张全机清单，统一管理本机发现的 **Skills** 与 **托管 MCP**。开关对整台 Mac 生效，没有项目页签：

- **全局决定有没有，项目只能再关掉**：全局开启后所有项目都能用；全局停用时项目里不能打开。在 App 里点名称打开详情，「项目」一段给每个在用的项目一个开关：点「关」只在这个项目停用，点「开」重新跟随全局。项目经理和管理员也可以用 `office_resource_set(project_ref=…)` 做同样的事。之后全局停用再开启，或者又给了别的工具，它在这个项目里仍然停用。
- **在哪个项目停用了，清单上看得到**：名称后面标「在 某项目 停用」（多个项目写「在 2 个项目停用」）。详情的「项目」一段写明在哪几个工具里停用了；只停用了一部分时显示「部分」。全局停用时，项目开关是灰的。
- **哪些工具能只在一个项目停用**：Skill 是 Claude Code、OpenCode、Antigravity；MCP 是 Codex、Claude Code、Pi、OpenCode。其余工具只跟随全局：「项目」旁边的 i，鼠标放上去显示是哪几个；用工具停用时，返回结果也会点名哪几个还开着。项目设置只对在项目文件夹里打开的会话有效；临时工在邮局自己的文件夹里运行，只跟随全局。
- **项目自己带的 Skill 和 MCP**：放在项目文件夹里的 Skill，该项目的会话直接能用，不需要全局开启。清单里标「仅 某项目」，点「开」就给所有工具和所有项目用。装着的工具都读不到那个文件夹时，项目开关是灰的，在全局打开即可使用。只登记在一个项目里的 MCP 同样标「仅 某项目」，它的开关只管那个项目。
- **项目文件夹（工具参数里叫 `project_folder`）**：在 **「组织 / Studio」** 页点开项目，「项目文件夹」一段列出它登记的本机文件夹。成员在里面交付 Work，邮局扫描里面的 Skill 和 MCP。
  - **「添加文件夹 / Add folder」** 和 **「修改 / Change」** 会打开 macOS 的目录选择器。App 通过 `office_request_create(kind="project_folder")` 提交，Boss 和本项目经理提交后当场生效；其他人提交的先由本项目经理批；文件夹或名称还牵涉别的项目时，由管理员或 Boss 批。无需手改 `workspace-map.json`。添加时不传 `expected_path`，名称和其他项目重复会被拒绝，不会静默覆盖；修改时带上当前路径作为 `params.expected_path`，等待批准期间被别人改过，批准会以 `workspace_changed` 拒绝。
  - **「移除 / Remove」** 只把文件夹从这个项目里拿掉，不动文件，已交付的成果照样能读。项目至少留一个文件夹；还有未完成的 Work 只能在那里交付时会拒绝并列出编号。
  - 文件夹已经不在时标「找不到文件夹」，可以修改或移除。几个项目共用的文件夹，项目级开关只能看；修改它之前 App 会再次确认影响范围。
  - 新项目必须选一个登记过的文件夹。助手可以先用 `office_request_create(kind="project_folder")` 登记，再新建项目；没有项目使用它时，不会扫描，也不能交付 Work。
- **Skills 原件、符号链接共享与目录边界**：
  - **原件来源、合并显示与版本切换**：Skill 原件来自 `<Office home>/shared-resources/skills` 或已知宿主/本机文件夹（包括各项目的项目文件夹，及已知 Claude / Codex 本机项目根）。Office 启用共享 Skill 时以**符号链接**方式挂出，并在 `<Office home>/shared-resources/managed-links.json` 记录每个链接的 inode，凭它认出哪些是自己放的（重启 Mac 后照样认得）。同名同内容的 Skill 会合并为一行并按宿主显示各自真实状态：停用会同时移除邮局链接并关闭宿主自带副本；启用会打开未开的副本并优先直链 Codex 副本（避免 Codex 重复列出）；停用后再启用，用的还是上次那一版。同名不同内容的多版本 Skill 可在详情里直接选版本切换（选中内容存入 `<Office home>/shared-resources/skill-versions`，原条目移入保管，失败自动完整放回）。
  - **共享投影目录（Office 建链接的目标根，覆盖 6 个宿主）**：
    - `~/.agents/skills/<name>`（Codex、Pi、OpenCode、DeepSeek Harness、Antigravity）与 `${CLAUDE_CONFIG_DIR:-~/.claude}/skills/<name>`（Claude Code、OpenCode）；
    - 邮局不在项目文件夹里建链接。旧版建过的，在该项目停用这个 Skill 时收回。
  - **实际同时扫描的宿主原生目录（清单发现）**：除上述投影目录外，Office 还会扫描各宿主自身的原生 Skill 目录——Codex 用户级 `${CODEX_HOME:-~/.codex}/skills`；Pi 用户级 `${PI_CODING_AGENT_DIR:-~/.pi/agent}/skills` 与项目 `<workspace>/.pi/skills`（及 `settings.json` 中配置的 `skills` 路径）；OpenCode 用户级 `${XDG_CONFIG_HOME:-~/.config}/opencode/skills` 与项目 `<workspace>/.opencode/skills`（及配置路径）；DeepSeek Harness 用户级 `${DSH_HOME:-~/.dsh}/skills` 与项目 `<workspace>/.dsh/skills`。Antigravity 用户级 `~/.agents/skills`、`~/.gemini/config/skills`、`~/.gemini/skills`、`~/.gemini/antigravity-cli/skills` 与项目 `<workspace>/.agents/skills`、`<workspace>/.agent/skills`。
  - **单独开关一个工具**：详情里除 DeepSeek Harness 外，每个宿主有自己的开关；同名同内容的有几份时，一次开关这个宿主看到的全部几份。宿主本来看不到这个 Skill 时，打开它会放一个链接：Claude Code、OpenCode 放在 `~/.claude/skills`，Codex、Pi、Antigravity 放在 `~/.agents/skills`；也读那个文件夹、原来停用的宿主，邮局会先在它自己的设置里停用，状态不变。DeepSeek Harness 会一起用上 `~/.agents/skills` 里的链接，结果里会写明；关掉最后一个开着的宿主时，邮局的链接一起撤掉。同名但内容不同、还没选过版本的，只有看得到它的宿主有开关。邮局改的是各宿主自己的设置，只改自己那一处，你写的注释和排版保留。OpenCode 和 Antigravity 的设置文件可以带注释；Claude Code 和 Pi 自己不读带注释的 JSON，去掉注释才能开关。Antigravity 用 `~/.gemini/config/skills.json` 的 `exclude` 名单。只在一个项目停用时，写的是 Claude Code 的 `<workspace>/.claude/settings.local.json`（`skillOverrides`）、OpenCode 的项目配置（`policies`）和 Antigravity 的 `<workspace>/.agents/skills.json`（`exclude`）。DeepSeek Harness 不支持单独开关：它会使用自己读到的全部 Skill，读取的文件夹是 `~/.dsh/skills`、`~/.agents/skills`，以及项目里的 `.dsh/skills`、`.agents/skills`。不想让它使用某个 Skill，请把该 Skill 的文件夹移出这些位置；`~/.agents/skills` 由多个工具共用，移走后其他工具也无法使用。邮局管理的 Skill 在「全部工具」停用后，邮局会移除自己创建的链接，DeepSeek Harness 也就不再读到。
- **托管 MCP 与顶栏刷新扫描**：
  - **无独立「扫描本机 MCP」按钮**：切到「资源 / Resources」页后，点击右上角 **「刷新 / Refresh」**（或按 `⌘R`）即扫描本机 stdio 与本机 HTTP/SSE MCP 配置（全局配置和各项目的项目文件夹）并刷新清单。可安全共享的定义自动纳入托管清单，项目独有定义留在项目内。
  - **「部分」是什么意思**：MCP 是这台 Mac 上的程序，但每个宿主只认自己配置里写过的。刚扫到的 MCP 往往只写在一个宿主里，开关显示「部分」，两边都不选中：点「开」写进全部宿主，点「关」在全部宿主停用。宿主重启或重载后生效。Skill 也一样：每个宿主只看自己的 Skill 文件夹，只在一部分宿主里有就显示「部分」，点「开」由邮局给其余宿主补链接。Claude 账号同步来的 Skill 只留在能看到它的宿主里，名字后面标「工具专属」。关掉它，终端里的 Claude Code 就没有了；Claude 桌面版直接从账号拿，要到 Claude 账号设置里关。
  - **项目文件夹找不到时**：MCP 照常开关，结果和详情里写明哪个文件夹没有写入。文件夹恢复后，如果里面的设置和现在不一致，会显示「尚未写入」，再点一次即可；不再使用的，在项目详情里移除。已卸载的工具同理：它留下的设置不改动，也不影响开关；重新安装后不一致才提醒。
  - **后台轮询只读**：App 前台每 30 秒自动轮询与切换页面均只做只读刷新，不会触发扫描。
  - **谁能开关**：全局开关由 Boss 或在任管理员控制，项目里的停用由项目经理控制。
  - **宿主差异与部分应用**：单个宿主存在冲突或不支持时，不再让整行托管 MCP 变为只读——其余可写宿主会正常切换，未更新的宿主会在状态与结果中单独标出。DeepSeek Harness 仅沿用全局 MCP 设置（不支持项目级覆盖），邮局写在它设置页用的同一处（`~/.dsh/profiles/desktop/cordis.patch.yml`），你在它设置页里加的 MCP 也能扫描和开关；Antigravity 全局写入 `~/.gemini/config/mcp_config.json`，项目级写入 `<workspace>/.agents/mcp_config.json`；`office-agy` 的会话覆盖层只隐藏安装器写入的全局 Office，普通 `agy` 仍保留，AGY 项目配置无法禁用继承自全局的 MCP；覆盖层只把 `mcp_config.json` 作为受控副本，会话、登录与设置（首次运行时创建的 `antigravity-cli` 目录）仍落在真实 Gemini 根，共享 Skill（`~/.agents`）照常可用；Codex 与 Pi 的项目配置仍需各自宿主的原生工作区信任。
- **CLI 与 MCP 管理**：有权限的经理可在已绑定会话中用 `office_resource_list` / `office_resource_set` 查看或切换资源开关；`office-cli resources list/set` 复用同一套工具定义：
  ```sh
  office-cli --json resources list --project-ref prj-1
  office-cli resources set <resource_id> shared --project-ref prj-1 --enabled=false --expected-enabled=true
  ```
  项目有多个文件夹时追加 `--project-folder <名称>`。`office_resource_set` 必须带 `expected_enabled`，避免覆盖并发修改。
- **连续点击**：开关立即显示点击后的状态，邮局按顺序逐个写入；同一个开关连点，以最后一次为准。列表里点过的行留在原位，搜索、切换、展开收起、打开详情、刷新或离开页面后才换到对应的分段。详情里的结果固定显示在底部。
- **生效时机**：「已应用」表示宿主配置文件已写入；资源变更在对应宿主下次启动或原生重载后生效。

### 共享工具

一个会话做好的脚本、本机服务或 MCP 工具，登记一次，所有会话都能用。例如把文字读成语音、把录音转成文字。

- **让会话登记**：对做出它的会话说一句「登记成共享工具」或「让别的会话也能用」。它用 `office_shared_tool_register` 写明名字、用途、参数和怎么跑，提交申请。批准后邮局试跑一次，跑通就登记，来信告诉它结果。登记的写法和要求都在 `office-shared-tools` 这个 Skill 里，还没有任何共享工具时它也在。
- **谁批**：先到管理员，管理员看命令和参数，拿不准的转给你；没有管理员，或申请是管理员自己提的，直接到你，在 App 右上角或 Telegram 里批。批的时候看得到是谁登记的、做什么用、完整命令、服务、参数和试跑例子；更新时把改前改后排在一起。批准之前什么都不会运行。以后改命令、服务或参数要再批一次，改说明、换维护人不用。批的是命令：脚本文件以后改了，邮局不会再问。
- **会话怎么用**：新会话开场就看到有哪些，开着的会话在下一次办事时看到新登记的。它用 `office_shared_tool_call` 运行，参数看那个 Skill。超过 45 秒的，跑完来信。临时工暂时用不了共享工具。
- **维护人**：出问题找的岗位，可以是登记的人，也可以是专门看着它的别人，或者空着。指定了别人，邮局写信告诉它是谁指定的、这个工具怎么跑。没跑成时，报错写明原因和维护人，让用它的会话写信过去，会话也可能先问你一句；没有维护人，或那个岗位现在没人，报错里直接给出怎么跑，会话能修就修，修不了告诉你。
- **你在 App 里管**：「资源」页的「共享工具」一栏。点名称可以换维护人、开关、启动或停止它的服务、删除（只删登记，不删文件）。关掉「全部项目」，谁都用不了，正在跑的会停，也不能用同一个名字重新登记；只在某个项目关掉，那个项目的岗位看不到也用不了，立即生效。开关只管会话能不能用它，不停服务；要停服务，点名称后用「停止」（有会话正在用时，App 先让你确认，那次运行会中断）。
- **服务与内存**：需要本机服务的工具，用到时邮局自动启动服务，15 分钟没人用就停掉。想一直开着，在 App 里点「启动」，它会开到你点「停止」为止。开着的写明占多少内存。不是邮局启动的服务（比如开机自动启动的），邮局不会自己去停；登记时写了怎么停的，在 App 里也能手动停止和启动，开机自启不受影响。
- **密钥**：不要写进登记里，放在只有你能读、不进 git 的文件里，让脚本自己去读。看起来带密钥的，邮局不收。

---

## 7. 人类 App 与 Agent 工具对应

macOS App（老板值班台）是邮局的受控可视化客户端，前台每 30 秒只读自动刷新（不活跃或遮挡时暂停；在后台打开时先读一次），按 `⌘R` 或点顶栏「刷新」立即刷新（在「资源」页会先扫描本机 MCP 再重读清单）；审批、审核、写信、下线和管理员审批开关会先让你确认，移除项目文件夹和改共用文件夹也会再问一次；资源开关、暂停和其他设置点了就生效。一步操作没等到结果时可以重试，不会办两遍：

| App 位置 | 人类在 App 中的操作 | 对应的 Agent 工具 / CLI |
|---|---|---|
| **组织 / Studio** | 查看项目、经理、岗位、空缺与个人信箱；点开项目可以看到项目文件夹，并修改、移除和添加，也可以打开、添加和移出[项目文档](#项目文档)；空缺岗位会显示有几封信在等；会话暂停收信时标出「已暂停收信」，没额度停的标「已暂停收信（额度用完）」；每个岗位写着手上进行中和等待中的 Work 各几件；打开岗位抽屉先看到它承办的 Work（进行中、等待中、待审核、已计划、已结束分开列，点开一件后可以返回），旁边是收件箱和归档，也可以查看和编辑职责、查看岗位经验、给席位发信；会话在线时，页面上每个人右边的「…」、抽屉顶部名字旁边的「…」都是「宿主」页的会话菜单（转到会话、个人信箱、复制会话编号、暂停 / 恢复收信、下线） | `office_lookup`、`office_position_profile`、`office_position_update`、`office_position_knowledge_read`、`office_letter_list`、`office_letter_send`、`office_request_create(kind="project_folder")`、`office_project_document` |
| **宿主 / Hosts** | 查看全部已登记会话、宿主类型、承载岗位、加载版本、额度阻断与投递计数；在会话菜单里点**转到会话**，直接到它在桌面上的那个会话或终端标签（[各宿主能到哪一步](HOSTS.md#从-app-转到会话)）；执行会话下线（`unbind`，立即撤销当前绑定并从列表移除；岗位、岗位信箱、历史与 Work 保留；同一原会话可再次 `join`，但需管理员/Boss 审批，原岗位需另行任命；额度耗尽时无需下线）；在会话菜单里**暂停收信 / 恢复收信**（暂停时信照收、不叫醒，恢复后一起送到；额度用完时显示「已暂停收信（额度用完）」，同样可点「恢复收信」马上恢复）；用 `office-cli join` 加入的[其他 agent](HOSTS.md#其他-agent) 单独成组，标「自己收信」 | `office_release_status`、`office_whoami`、`office_request_create(kind="unbind" / "pause" / "resume")` |
| **工作 / Work** | 按项目查看待审 Work，和每件大 Work 从哪来、后来有了什么的图（小 Work 用到别处成果的，线画在它的大 Work 上），点 **新建 Work** 自己记一件；会重复的写着下一轮什么时候，逾期、没做成、发现问题的标红；打开时只看没结束的（做完后又加了小 Work、还没做完的也算），可切到全部；按编号或内容搜索大小 Work；按模型筛选；点 **比较**，右边开出一栏，在图里或搜索结果里点几件就能对着看：历时和用量画成条，承办、审核、小 Work 各算各的，再按模型分开，小 Work 还写明几件用过这个模型，中间的线可以拖宽窄；在等的 Work 标「等待中」，抽屉里写明在等什么；打开抽屉读提交并执行通过/退回审核；开始计划里的 Work；给一件 Work 设重复、暂停或不再重复 | `office_work_list`、`office_work_get`、`office_work_read`、`office_work_review`、`office_work_update`、`office_work_create` |
| **资源 / Resources** | 查看/开关本机 Skills、托管 MCP 与共享工具，能按名称或用途搜索；给[共享工具](#共享工具)换维护人、启动或停止服务、删除；一行一个资源、一列一个工具（只列装着而且有内容的），点名称在右侧看用途、各工具启用状态、使用情况、版本和文件位置；列表分「已启用」和「已停用」，都能收起，只能在某几个工具里用的 Skill 名字后面标「工具专属」，没用过的 Skill 在「已启用」内单独成组（记录从升级后开始，不满 14 天时叫「暂无使用记录」，之后叫「近 14 天未使用」）；在某个项目停用的标「在 某项目 停用」，点开可以给每个项目单独开关；只属于一个项目的标「仅 某项目」；在本页点右上角「刷新」扫描本机 MCP 并刷新清单（无独立扫描按钮） | `office_resource_list`、`office_resource_set`、`office_shared_tool_call`、`office_shared_tool_register`、`office-cli resources list/set` |
| **用量 / Usage** | 查看按会话绑定汇总的线程 token 用量（输入、输出、缓存读取、未绑定记录，以及合并为一行的「临时工」合计） | `office_usage_read`（`group_by: "binding"` 或按 `project_ref` 查询） |
| **设置 / Settings** | 切换管理员审批「启用 / 停用」、调整合并投递时间（默认 30 秒，0 跳过等待）、选择临时工默认的宿主、模型和思考强度、切换 App 界面语言与浅/深色主题；连接、暂停或关闭 [Telegram](#手机上的-telegram)；查看当前版本与 npm 最新版、更新或卸载邮局；语言切换会同步写入后端 `panel.locale`，各宿主在下次安全点或重载后按新语言输出 | `office.locale.set`（App 写后端语言；合批窗口、安装与界面偏好仅在 App 设置） |
| **右上角待办抽屉（信件 / 待批申请）** | 查看老板收件箱与未决计数，读信（长信打开后，「收起」一直停在底部，点标题那一行也能收）、回信、归档（红方块 = 等老板回复、处理或审核；人员抽屉里空心方块 = 对方尚未收到，虚线方块 = 送达未确认）；批准或拒绝待批申请（要交给上一级，由会话用工具办）；接手没送到的信；答复说会话出事的提醒（继续执行 / 暂停相关 Work）；邮局说某件 Work 的信，第一行是那件叫什么，审过的标“已结清”，可以直接打开那件。写新信在组织页点开收信的人 | `office_letter_list`、`office_letter_read`、`office_letter_send`、`office_letter_archive`、`office_request_list`、`office_request_decide`、`office_coord_respond` |

### 手机上的 Telegram

老板可以把自己的信箱接到 Telegram，规则和 App 里完全一样。

- **连接**：在 Telegram 里找 @BotFather，发 `/newbot` 建一个机器人，把它给的密钥粘贴到 App「设置」页的 Telegram，再用手机扫码点「开始」。只认扫码配对的那个账号。
- **收信和回信**：连上以后，新写给老板的信连正文发到手机，最多晚 20 秒左右。`request` 和 `notify` 会响，`fyi` 和抄送不响。直接回复那条消息就是回信。
- **审批**：点「批准」或「拒绝」，再点「确认」；想写原因，就回复那条确认消息。在 App 里已经处理过的，手机上再点只会告诉你结果。
- **写给岗位**：发 `/contacts` 打开通讯录，点一个岗位再写。也可以直接发「@岗位 内容」。
- **暂停和关闭**：「暂停」时不收也不发，连接和密钥都留着，开启后补上；「关闭」会断开并删掉密钥。

信的内容会经过 Telegram 的服务器，密钥只存在这台 Mac 上。电脑睡着时手机收不到新信，醒来后补上；手机上发的话 Telegram 最多保留 24 小时。只支持文字。审核 Work、归档和接手仍在 App 里做。

---

## 8. 用量、版本状态、备份与排障

### 用量与版本状态
- `office_usage_read` 默认返回本人已记录用量，填 `project_ref` 查可见项目，`group_by: "binding"` 按会话绑定分组，默认每页 50 条并用 `cursor` 续页。老板按线程总览时，全部临时工合并显示为一行「临时工」（个人视图不含临时工）。页面合计覆盖当前有权看到的完整数据；未覆盖、估算或缺少分项的记录会如实标出，**不能当作精确计费账单**。
- Work 的用量算承办人从接手到交付、审核人从送审到审完的调用。提交和审核之外的部分按这段时间估算，合在一起显示（不单独标出估算部分）；对不上任何 Work 的单列为未归属。
- `office_release_status` 查看项目发布与窗口实际加载版本；Boss 省略 `project_ref` 时可查看所有有效绑定、额度阻断与待投递/未决事实。未上报即显示「未知」，不能凭后台已升级推断旧长连接已加载新版。

### 排障速查
| 现象 | 排查与处理 |
|---|---|
| **安装结束时写着某个工具 `Not connected`** | 那个工具自己的设置文件有错，邮局读不懂，所以没动它，其余工具已接好。按提示里的文件和行号改好，再运行一次 `npx boxz-office`。Claude Code 的 `settings.json` 不能写注释。 |
| **App 提示「邮局后台服务未运行」** | 点提示右侧的「启动」。仍未启动时，会显示日志的位置。显示「上次安装未完成」或「尚未安装」时，运行 `npx boxz-office` 重新安装。 |
| **工具提示未绑定 / 未登记** | 在目标宿主会话先调用 `office_request_create({ "kind": "join", "reason": "..." })`，再用 `office_whoami({})` 确认个人地址。 |
| **信发出后对方没有被叫醒** | ① 看发信回执里的 `wakes`，里面是这封信叫醒了谁；`fyi` 和 `cc` 不叫醒，`request` 和 `notify` 才叫醒；② 检查合批窗口是否尚未到期（默认 30 秒）；③ 在 App「宿主」页或 `office_release_status` 核对对方是否在线、是否处于额度阻断、岗位是否空缺，以及宿主是否属于支持自动唤醒的入口（普通 `agy` 终端不支持自动唤醒，须用 `office-agy`；用 `office-cli join` 加入的 agent 自己收信，跟它说一声就行）；④ 读原信或 Work 现状，不要靠反复发信催促。 |
| **交付或编辑被拒** | 看返回 `reason_code`：`stale` 请先 `office_work_get` 取最新 `version`；`submitted_contract_frozen` 说明 Work 正在待审，请先退回或撤回再改；`not_submitter` 说明待审提交属于前任，须由原提交人撤回或审核人退回；`out_of_scope` 请核对 App「组织」页项目详情里的项目文件夹与 Work `scope`。 |
| **升级后旧会话仍是旧版本** | 刷新 App 不会重载宿主会话。请按各宿主原生方式重载/重连（详见[六宿主行为差异](HOSTS.md)），再用 `office_whoami` 核对 `loaded.version`。运行中的 MCP 客户端因协议 `listChanged=false` 不会自动推送新工具说明；**说明文字在重连或重载后更新，工具返回与系统信即时生效**。 |
| **点「下线 / 全部下线」后会话消失，如何恢复上线** | 「下线」执行 `unbind`，立即撤销当前绑定并从「宿主」页移除；**岗位、岗位信箱、历史信件与 Work 全部保留**。同一原会话再次调用 `office_request_create({ "kind": "join", "reason": "..." })` 时，不再自动通过，而是进入管理员/Boss 审批；批准后以新代次恢复原个人信箱，原岗位需另行任命。若是模型额度耗尽，**无需点下线**——邮局会自动暂停唤醒并将审批按顺位流转，额度恢复后在原会话完成一轮对话即自动解封并补送积压来信，也可以在 App「宿主」页点「恢复收信」马上恢复。 |

### 备份与停用 / 移除接入
- **安装回滚备份**：每次安装自动在 `<Office home>/backups/install-*` 保留最近 3 份入口备份（含 `paths.json`）；如需长期保留某份，可在该目录放一个 `.keep` 文件。
- **自动备份**：邮局每天备份一次数据库与成果库，安装新版之前也会备份一次，保留最近三天，每天留最后一份，放在 `<Office home>/backups/routine`；要长期保留某份，在该目录放一个 `.keep` 文件。上次备份的时间和没有成功的原因在「设置 → 安装」。连续两天没有成功会给老板写信。备份与数据在同一块磁盘上，磁盘损坏或电脑丢失时没有用，请另用 Time Machine 或下面的命令备到别处。
- **手动备份**（目标目录须为空或尚未创建，父目录已存在）：
  ```sh
  office_home="${POSTOFFICE_HOME:-$HOME/office11}"
  python3 "$office_home/runtime/office/officed.py" --home "$office_home" --routine-backup
  python3 "$office_home/runtime/office/officed.py" --home "$office_home" --backup "$HOME/office-manual-backup"
  ```
  `--routine-backup` 立即做一次当天的自动备份，`--backup` 备到你指定的目录。备份包含数据库、成果库和项目文件夹登记。要恢复原 Agent 会话，先停止原服务并保存同一时点的 `config.json`、`bindings.json` 和本机业务目录，再按 [运行环境恢复流程](README_deploy_release.md) 还原。
- **后台服务**：登录这台 Mac 后自动启动，意外退出后自动恢复，与 App 是否打开无关。状态和「重启」在「设置 → 安装」。重启约需几秒，正在运行的临时工会中断。
- **停止服务**：运行 `launchctl bootout "gui/$(id -u)/com.agent-postoffice.officed"`（不删除业务数据），需要时在 App 里点「启动」；若需禁止下次登录自启，另行移除 `~/Library/LaunchAgents/com.agent-postoffice.officed.plist`。
- **更新**：App「设置 → 安装」显示当前版本和 npm 上的最新版。打开设置页时会向 npm 查一次版本号，不发送任何本机信息。点「更新」就替你运行 `npx boxz-office`，完成后 App 自己重开。之后请重开正开着的 AI 窗口。
- **卸载**：在同一处点「卸载邮局」，或运行 `npx boxz-office --uninstall`（装在别的目录就加 `--home <目录>`）。它会停掉后台，从各个工具里拿走邮局自己的条目，删掉 App 和 `office-cli`、`office-agy` 两个命令。你自己的配置不动，改之前的配置文件先存进 `backups/uninstall-*`。
  - 信件、Work 和文件留在邮局目录，重新安装后接着用。想删掉，就把这个文件夹移到废纸篓。
  - 共享工具随邮局一起停用，它们的脚本和服务不动。
  - 已经打开的 Skill 和 MCP 照样能用。换下来的其他版本 Skill 在 `shared-resources/skill-versions`。
  - 有两样要自己处理：你在某个工具里自己装的 `boxz-office` 或 `boxz-office-connect` 插件；给邮局用的 OpenCode 工作区里的 `experimental.location_idle_timeout`。
