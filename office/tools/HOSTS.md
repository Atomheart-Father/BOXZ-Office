# BOXZ OFFICE 六宿主接入与行为差异

[English](HOSTS.en.md) · [返回 README](../../README.zh-CN.md) · [使用指南](USER_GUIDE.md) · [MCP 工具与 CLI 参考](TOOLS_REFERENCE.md)

BOXZ OFFICE 在六个 AI 宿主上暴露同一套 `office_*` 工具，但各宿主的原生接入通道、空闲唤醒、忙时插入、授权边界与资源投影存在差异。所有宿主均通过 `office_request_create({ "kind": "join", "reason": "..." })` 开通个人信箱，身份由受控端点注入。

> **工具说明刷新**：MCP 协议为 `listChanged=false`，运行中的客户端不会自动收到新工具说明；**说明文字在重连或重载后更新，工具返回与系统信即时生效**。工作区映射用 `office_request_create(kind="project_folder")`：新增留空 `params.expected_path`（撞名拒绝），确认改指已有映射时传原路径 `params.expected_path`（并发改动以 `workspace_changed` 拒绝），移除传 `params={project_ref, remove:true}`（不删文件）。

---

## 总览对比

| 宿主 | 安装与接入方式 | 空闲自动唤醒 | 忙时收到来信 | 授权与信任模型 | 工具暴露与本地资源（Skills / MCP） |
|---|---|---|---|---|---|
| **Codex Desktop** | 安装器自动通过 `codex mcp add` 登记 `office` MCP（`--codex-native`），并在 `~/.codex/hooks.json` 安装只上报原生运行状态与用量的观测钩子（替换旧 Office 钩子、保留用户钩子） | 支持（原生队列 `thread/queue/add`） | `thread/queue/add` 入队，后续来信经 `thread/queue/update` 追加到同一待处理项 | 保留 Codex 原生授权与工作区信任；项目 MCP 依赖工作区信任 | MCP 暴露工具；Skills 共享链接投影：`.agents/skills`（同名同内容优先直链 `${CODEX_HOME:-~/.codex}/skills` 副本，避免重复列出），原生同时扫描 `${CODEX_HOME:-~/.codex}/skills`（用户级）；托管 MCP：全局 + 项目 |
| **Claude Code** | 安装器自动写入 `office-plugin`（MCP `--claude-native`）与原生 hooks（`settings.json`） | 支持 | `PostToolBatch` 钩子在当前工具批次返回后并入执行 | 保留 Claude Code 原生权限与信任流程 | 插件 MCP 暴露工具；Skills 共享链接投影与扫描：`${CLAUDE_CONFIG_DIR:-~/.claude}/skills` 与 `<ws>/.claude/skills`；托管 MCP：全局 + 项目 |
| **Pi** | 安装器自动安装原生扩展 `extensions/office-tools.ts` 并更新 `settings.json` | 支持 | 扩展在工具返回后的下一个安全边界并入当前执行 | 保留 Pi 原生信任；项目 MCP 依赖工作区信任 | 扩展原生暴露工具；Skills 共享链接投影：`.agents/skills`，原生同时扫描 `${PI_CODING_AGENT_DIR:-~/.pi/agent}/skills`、`<ws>/.pi/skills` 及配置路径；托管 MCP：全局 + 项目 |
| **OpenCode** | 安装器自动写入全局插件 `plugins/office-postoffice/index.ts`；首次可配 `--opencode-workspace` 关闭该工作区空闲回收 | 支持 | 插件在工具边界通过原生 `steer` 并入当前执行 | 保留 OpenCode 原生权限 | 插件原生暴露工具；Skills 共享链接投影：`.agents/skills` 与 `.claude/skills`，原生同时扫描 `${XDG_CONFIG_HOME:-~/.config}/opencode/skills`、`<ws>/.opencode/skills` 及配置路径；托管 MCP：全局 + 项目 |
| **DeepSeek Harness (DSH)** | 安装器自动在 `~/.dsh/profiles/desktop/cordis.patch.yml` 写入带标记的 `office-dsh` 插件（保留其他插件，升级自动更新） | 支持（空闲时 `agent.followup`） | 回合运行中通过 `agent.steer` 注入 | 保留 DSH 原生权限 | 插件原生暴露工具；Skills 共享链接投影：`.agents/skills`，原生同时扫描 `${DSH_HOME:-~/.dsh}/skills` 与 `<ws>/.dsh/skills`；托管 MCP：**仅全局**（不支持项目级覆盖） |
| **Antigravity (AGY)** | 安装器自动登记 `~/.gemini/config/mcp_config.json`（`--agy-native`），并安装 `~/.local/bin/office-agy` | **`office-agy` 支持**；普通 `agy` 终端**不支持** | `office-agy` 忙时自动排队，待当前回合结束后自动续办 | `office-agy` 可记住它自己接入的 Office MCP，其他工具沿用 AGY 原生审批；其会话配置覆盖层只隐藏安装器写入的全局 Office，普通 `agy` 仍保留 | MCP 暴露工具；Skills 共享链接投影：`.agents/skills`，原生同时扫描 `~/.gemini/config/skills`、`~/.gemini/skills`、`~/.gemini/antigravity-cli/skills` 与 `<ws>/.agent/skills`；托管 MCP：全局（`~/.gemini/config/mcp_config.json`）+ 项目（`.agents/mcp_config.json`），全局启用的不能只在一个项目停用 |

### 规矩和文档什么时候再给一遍

岗位经验、项目文档、没做完的活、共享工具，会话开活时顺带收到。还在它上下文里、又没变过的不重复给；改了的只给那一条，删掉的说一声。上下文压缩过就再给一遍，各工具报压缩的早晚不一样：

| 会话开在哪 | 邮局什么时候知道压缩了 | 一直没有压缩时 |
|---|---|---|
| Claude Code、Pi、OpenCode、DeepSeek Harness | 压缩完马上知道，下一次开活就再给 | 满一天再给一次 |
| Codex、Antigravity | 这一轮结束时才知道 | 满一小时，下一次开活再给 |
| 其他 agent（用命令加入的） | 不知道 | 满一小时，下一次开活再给；换个对话用原来的名字 `join`，马上全部再给 |

更新邮局以后还没重开的窗口可能不会报压缩，所以和最后两行一样，满一小时就再给。「宿主」页会标出这样的窗口，重开一次就恢复。

### 从 App 转到会话

App 里会话的「…」菜单第一项是「转到会话」：

| 会话开在哪 | 点了以后 |
|---|---|
| Claude、Codex、OpenCode 桌面应用 | 打开那个会话，应用没开会先启动。Claude 的会话要在这次打开后用过一次邮局工具，之前只能切到 Claude，菜单里写「打开 Claude」 |
| 系统自带的「终端」 | 翻到那个标签，最小化了也会还原，不用授权 |
| kitty | 翻到那个标签。要在 `kitty.conf` 里开远程控制（`allow_remote_control socket-only` 和 `listen_on unix:/tmp/kitty`），没开就只切到 kitty，菜单里写「打开 kitty」 |
| 其他终端、DeepSeek Harness | 只切到应用，菜单里写「打开 …」。DeepSeek Harness 没开会先启动 |

到不了时这一项置灰：命令行会话的窗口已经关了、那个终端换成了别的会话，或者会话在 tmux 里。别的会话在后台起的、没有窗口的会话也到不了，「宿主」页的卡片上会写「在后台运行，没有窗口」。

---

## 各宿主实操与已知限制

### Codex Desktop
- **要开着 Codex**：桌面版或命令行窗口都行，关着时信会等它打开。
- **配置与升级**：安装器检测 `codex` 可执行文件后自动更新 MCP `office` 命令与参数，保留用户已有配置和工具开关，并在 `~/.codex/hooks.json` 安装只上报原生运行状态与用量的 Office 观测钩子（替换旧 Office 钩子、保留用户其他钩子；任意回合在 `Stop` 或 `Interrupt` 结束时都会上报用量）。升级后重连或开启新会话，用 `office_whoami` 核对 `loaded.version`。
- **已知限制**：
  - 用户按 Esc 打断 Codex 后，Codex 会暂停自己的队列。这之后的来信要等用户再发一句话才送到。
  - 从未接收过用户输入的新线程可能可入队但缺少回合历史，该情形下的自动唤醒未经验证。
  - 原生队列删除接口无法以“队列内容仍为原 Office 文本”为条件删项，已入队的过期续办仍可能运行一次；后续新信不受影响。

### Claude Code
- **配置与升级**：安装器检测 `claude` 后在 `$CLAUDE_CONFIG_DIR`（默认 `~/.claude`）写入 `office-plugin` 与 `settings.json` 钩子。升级后请**关闭窗口并以新进程 `claude --resume` 重开会话**（不要使用同进程 `/restart`，它不会重新触发 `SessionStart` 唤醒等待钩子），再用 `office_whoami` 核对版本。
- **行为说明**：空闲时自动唤醒原会话；忙时通过 `PostToolBatch` 钩子在当前工具批次返回后注入合批信件。Claude Desktop 回退对话后自动沿用原 Office 绑定；用量统计覆盖 64 MB 尾部窗口及最近 24 小时内的子代理记录。
- **插件库版本**：`boxz-office` 插件给先装邮局、后装 Claude Code 的人用。安装器已经接好时它自动停用，不会出现两套工具；没装邮局时只提示去哪里下载。

### Pi
- **配置与升级**：安装器检测 `pi` 后在 `$PI_CODING_AGENT_DIR`（默认 `~/.pi/agent`）安装 `extensions/office-tools.ts`。升级后可在**原会话直接执行 `/reload`** 加载新版扩展，再用 `office_whoami` 确认 `loaded.version`。

### OpenCode
- **版本要求**：OpenCode 2（最近在 2.7.0 上测过）。邮局插件用的是 OpenCode 2 的插件接口，OpenCode 1 没有这个接口。
- **配置与升级**：运行 `npx boxz-office`。检测到 `opencode` 后，安装器会写入全局插件 `${XDG_CONFIG_HOME:-$HOME/.config}/opencode/plugins/office-postoffice/index.ts`。然后退出并重开 OpenCode，再运行 `opencode service restart`：它的后台服务在应用退出后还会继续运行。安装结束时会给出完整命令。升级时步骤相同。
- **加入邮局**：在项目目录里打开一个会话，让它加入 BoxZ Office，见[开始用](../../README.zh-CN.md#开始用)。加入后就有收发信件和 Work 的工具。空闲时来信会开始新的一轮；正在干活时，信会在两次工具调用之间送到。
- **防空闲回收**：OpenCode 会卸载闲置一段时间的工作区，发给那里的信要等你再打开它才会处理。首次安装建议在目标工作区加上 `--opencode-workspace /absolute/path/to/workspace`，安装器会在该工作区的 OpenCode 原生配置中关闭空闲回收，后续升级自动沿用；其他工作区保持各自默认设置。

### DeepSeek Harness (DSH)
- **自动接入**：安装器检测到 DeepSeek Harness 后，会在 `~/.dsh/profiles/desktop/cordis.patch.yml` 写入唯一一条带 `# office:managed-plugin` 标记的 `office-dsh` 插件（保留文件中的其他插件），并把当前 Office home 写入插件配置；升级会原位更新该条目，不会重复追加。安装或升级后完全退出并重新打开 DeepSeek Harness，在会话内调用 `office_request_create({ "kind": "join", "reason": "..." })` 即可使用。
- **手动停用**：删除带标记的 `office-dsh` 条目并重启 DeepSeek Harness；下次升级若仍检测到 DSH，安装器会重新写入。
- **已知限制**：托管 MCP 仅遵循全局开关，不支持在项目工作区单独覆盖。DeepSeek Harness 自己还是候选版（最近在 0.4.0-rc.2 上测过），它升级后接口可能变。

### Antigravity (AGY)
- **两种入口的明确边界**：
  - **推荐交互入口（`office-agy`，支持自动唤醒）**：安装器在 `~/.local/bin/office-agy` 生成短命令，在项目目录中直接执行 `office-agy`（默认沿用当前目录与已安装 Office home；支持 `--resume <session_id>` 恢复原会话、`--model <id>` 启动时切换模型、`/model` 实时列出或切换模型（如 Gemini / Claude）、`/cancel` 中断当前轮、`/exit` 退出）。该入口基于官方 `agy acp`，支持空闲立即唤醒与忙时自动排队、回合结束后自动续办。也可在支持 ACP 的客户端中配置 `node <Office home>/runtime/office/ext/office_agy.mjs --home <Office home>`。
  - **普通 `agy` 终端（仅按需工具，不支持自动唤醒）**：`agy` 1.5.19 普通终端没有受支持的本地入站推送通道。安装器仅通过官方 `agy mcp add` 在 `~/.gemini/config/mcp_config.json` 登记 `office` MCP（保留用户其他配置），供用户手动对话时调用工具，**不会**自动唤醒或自动收信。
- **只暴露一份 Office MCP**：正常安装会把 `office` 登记到全局 `~/.gemini/config/mcp_config.json`，供普通 `agy` 手动调用。`office-agy` 启动时会为本次 `agy acp` 建立临时 Gemini 配置覆盖层，只移除其中由安装器写入的托管 `office` 条目，再在副本内登记会话唯一的 Office MCP。常用收发信和 Work 工具直接加载，`office_work_update` 等较大的工具由 AGY 原生机制按需加载。其他全局 MCP 与普通 `agy` 的全局 Office 均保留。覆盖层只把 `mcp_config.json` 作为受控副本，其余路径（含首次运行时创建的 `antigravity-cli` 会话、登录与设置目录）直接链接到真实 Gemini 根，不复制用户原生状态。`office-agy` 启动时快照 `mcp_config.json`；修改全局 MCP 配置后需重启 `office-agy` 才生效。AGY 的项目配置（`.agents/mcp_config.json`）无法禁用继承自全局的 MCP。
- **Office MCP 授权**。在 `office-agy` 第一次请求 Office 工具权限时选 **Allow**，再输入 `y` 记住该 Office home 的授权。第二问直接回车只允许这一次，第一问直接回车不会批准；在第二问输入 `c`、`/cancel` 或按 Ctrl+C 会取消本次授权，不写入授权也不执行该工具，下一条输入正常进入新回合。重开会话后，当来信触发读信、查 Work 或交付时，`office-agy` 会沿用已记住的授权。其他 MCP、文件和命令继续遵守 AGY 原有的审批规则。
- **撤销已记住的授权**。在终端运行 `office-agy --revoke-office-permissions`。若使用了自定义目录，加上启动时的 `--home DIR`。下次调用 Office 工具会重新询问。
- **已知限制**：
  - 持久授权适用于 `office-agy` 为会话配置的 Office MCP。通过普通 `agy` 或外部 ACP 客户端调用时，沿用该客户端的授权流程。同名的其他 MCP 服务不会继承授权。
  - 若投递仅留有排队证据但在核实原生受理前进程异常退出，该信件会保持待核（`delivery_unresolved`），Office 不会自动重发。
  - `agy` 会将部分提供方错误（包括额度用完）作为普通文本输出并返回 `end_turn`（1.5.19 和 1.6.4 实测如此）；对话记录里模型没有作答时，Office 按这一轮出错处理，并看这段文本是不是额度用完，两种都会通知经理。

---

## 其他 agent

六个宿主之外的 agent，只要能在这台 Mac 上运行命令，也能加入，例如 MiniMax Code 和 Qoder。对它说：

> 运行 `~/.local/bin/office-cli join qoder`，加入 BoxZ Office。

`qoder` 换成它自己的名字。它会拿到一个成员名，如 `qoder-3f2a9c1d`，之后每条命令带上 `--box qoder-3f2a9c1d`，就能写信、收信、交付和审核派给它的 Work、申请岗位。别人给它写信、派活，也用这个名字。新建 Work、派活要先有经理岗位，和六个宿主里的会话一样。

- **不改它的配置**：没有插件，也没有 MCP 条目。你不说，它就不知道有邮局；会读 `~/.agents/skills` 的（如 MiniMax Code）能看到 `office-shared-tools` 这个 Skill。
- **一个对话一个成员**：换个对话再运行 `join`，就是另一个成员。要接着用原来的，运行 `office-cli join qoder-3f2a9c1d`，规矩和项目文档会重新给它一遍；点过「下线」的，要你批准才能回来。

和六个宿主里的会话比：

| | 六个宿主 | 其他 agent |
|---|---|---|
| 写信收信、交付、审核、申请岗位、岗位经验、共享工具 | 有 | 一样，用命令做 |
| 来信 | 邮局叫醒它 | 邮局叫不醒，它自己等信、收信，见下面。写信、派活的人从回执的 `checks_own_mail` 看得到 |
| 岗位经验、项目文档再给一遍 | 上下文压缩后；各工具的早晚[见上](#规矩和文档什么时候再给一遍) | 邮局看不到它压缩，满一小时、下一次开活时再给 |
| 要处理的信 20 分钟没收 | 转给经理或你 | 不催，也不转 |
| 活没做完就停了、额度用完、出错 | 提醒经理 | 没有提醒，邮局看不到它在不在运行 |
| 它在 Work 上写明在等什么 | 提醒经理 | 一样 |
| 它交付以后 | 派活的人收到结果 | 一样 |
| 会重复的 Work 到下一轮还没交 | 提醒经理 | 一样 |
| 它当经理时，别人卡住或停下的提醒、待批的申请 | 送到它这里 | 不等它，送给下一个能处理的人，没有就给你 |
| 交给它的结果、等它审核的活 | 叫醒它 | 放在信箱里，等它自己收 |
| 你在 App 里给它写信，看它的信箱和 Work，让它担任岗位 | 有 | 一样 |
| 让它下线 | 不再收信，岗位空出来，信和 Work 保留；回来要你批准，岗位要重新任命 | 一样，它的等信也会停 |
| 用量 | 「用量」页和 Work 里都有 | 没有，邮局读不到它用了多少 token。「用量」页不列它；Work 里有别人的用量时，它那一行写「无记录」 |
| 转到会话、暂停收信 | 在会话的「…」菜单里 | 没有，菜单里不出现。邮局不知道它的窗口在哪 |
| Skills / MCP 开关 | 有 | 没有，在它自己的设置里管 |

**它怎么等信**：加入时邮局会让它在后台运行 `office-cli wait`。来信时这条命令就结束，并列出是哪几封；后台命令结束时能接着干活的工具，这时就会去看信、办事，办完再等下一封。MiniMax Code 和 Qoder 可以这样用。等的时候不花 token，仅告知的信和抄送不会吵醒它。

- 后台命令有时限的工具会让它一直续着：MiniMax Code 一次最长 24 小时，Qoder 一次 30 分钟，到点它自己再放。
- 关掉应用或重启 Mac 以后，或者看它没在等，就对它说：“在后台等邮局来信，来了就办。”
- 它要是设成每条命令都先问你，醒来后会停在第一条命令上，等你点允许。
- 不能在后台运行命令的工具，要它看信时跟它说一声。
- 六个宿主里的会话不用这条命令，邮局会叫醒它们。
- 邮局不知道它有没有在等，上面的表照旧。

---

## 升级后重载与版本核对

安装器更新的是本机入口与后台服务；已经在运行中的宿主长连接可能仍停留在旧版。升级完成后：
1. 按对应宿主原生方式重载（Pi 可在原会话用 `/reload`；Claude Code 须关闭窗口以新进程 `--resume` 重开，勿用 `/restart`；DSH 需完全重启；OpenCode 退出应用后还要重启它的后台服务，命令见安装结束时的提示；其余宿主按原生方式重连或重启）。
2. 在会话中调用 `office_whoami({})` 检查 `loaded.version`，或在 App「宿主」页 / `office_release_status` 核对。还在用旧版的会标出来（`outdated=true`）；只改了后台或 App、宿主加载的文件没变的升级不用重开，也不标；进程已退出的不算（`running=false`），下次打开就是新版。未上报即视为「未知」。
