# BOXZ OFFICE 统一发布

暂存需 Git、Node、Bun、Python 3.12+，构建 macOS App 另需 Xcode。安装只使用当前用户和所选 Office home。

```sh
python office/tools/stage_release.py <发布完整提交> <新发布目录>
python <新发布目录>/office/tools/install_release.py --home "${POSTOFFICE_HOME:-$HOME/office11}"
```

暂存从同一固定提交的 `office/` 和 `app/` 构建联合包，版本清单记录两份源码的提交。
目录的父目录须已存在，发布目录必须不存在，路径中的任何部分不能是符号链接。命令导出该提交的 `office/`，写入 `DEPLOY_SOURCE.json`，检查 CLI、officed、MCP 和 Pi/OpenCode 原生入口，并用现有 `releaseVersion` 读取版本。失败时移除本次创建的目录；不会覆盖已有目录。

安装备份受影响的入口，把 CLI、后台服务以及本机已发现的 Pi、OpenCode、Claude Code、Codex、DeepSeek Harness（DSH）和 Antigravity CLI（`agy`）指到所选 home 的 `runtime/office`（未安装的宿主跳过且不新建配置），把 App 放在同一个 home，启动服务并回读身份。首次安装保留宿主各自的原生信任流程。Codex 与 Antigravity MCP 已登记时只更新命令和参数，保留用户已有配置与工具开关。

首次指定邮局使用的 OpenCode 工作区时，安装命令加 `--opencode-workspace /工作区路径`。安装器在该目录的 OpenCode 原生配置中关闭空闲回收。后续升级沿用该目录，其他工作区继续使用各自的原生设置。

宿主配置先在私有暂存目录生成，发布前核对原文件。安装失败时，回滚只还原仍与本次写入一致的共享配置；并发改动保留原处并报告路径。文件回滚成功后，后台服务保持停机。解决报错后，用同一个 Office home 重新安装可用的发布包。若要退到不支持岗位经验分区的旧版，请将升级前的兼容备份还原到独立 Office home 后再安装。旧版打开新版数据后仍能编辑岗位经验，改写条目适用范围时会丢失该条目的分区。安装成功后打开 App 确认能读取邮局。

**回退到工作区映射仍读取 JSON 的旧版**。停止原服务后，用新版直接对原 Office home 执行 `--backup <快照目录>`。同时保存同一时点的 `config.json`、`bindings.json` 和本机业务目录（如 `shared-resources/`、需要保留的信箱目录）。用新版的 `--home <独立空目录> --restore <快照目录>` 恢复业务数据，再把这份配套文件放入恢复目录。保持绑定供给归当前系统用户所有，权限为 `0600` 或 `0400`。配套文件含本机身份资料，应和快照一样私下保管。

快照会导出与数据库一致的 `workspace-map.json`。安装旧版前核对投影中的工作区路径。将宿主指向恢复后的 Office home，由 daemon 重新生成 `sock/` 中的端点和凭据。核对原会话能以原身份运行 `office_whoami` 并读到原 Work。直接在原 home 换回旧 runtime 可能读到升级前的路径。

一次发布按同一个固定包切换后端和全局宿主入口。先备份配置、确认当前回合结束，再切换服务、更新入口并用宿主原生方式重载。检查现有宿主已发现新入口、实际工具或版本回执正常后，将旧包和已确认的重复 Office 入口移出加载目录。未重连的原会话单独记下实际加载状态。

OpenCode 2 全局入口在 `${XDG_CONFIG_HOME:-$HOME/.config}/opencode/plugins/office-postoffice/index.ts`。Pi 使用原生扩展，Claude Code 使用原生插件及钩子（升级后须关闭窗口以新进程 `claude --resume` 重开，勿用同进程 `/restart`，否则不会重新触发 `SessionStart` 唤醒等待钩子）。Codex 的工具走 MCP，收信走原生队列。安装会移除旧的 Office Codex 钩子并保留用户其他钩子。升级后通过宿主原生方式重载，再用受控身份回读业务数据和 `release.status` 的加载版本。各宿主的收信时机见[宿主接入与行为差异](HOSTS.md)。

本机 App 复用同一个安装目录下 `sock/` 的受控描述符。双击安装目录中的 `BOXZ OFFICE.app` 便会连接旁边的服务。显式指定 `BOXZ_OFFICE_HOME` 或 `POSTOFFICE_HOME` 可接隔离实例。

安装后请按[使用指南](USER_GUIDE.md)登记会话、创建第一个项目。

### DeepSeek Harness 桌面接入

安装器检测到 DeepSeek Harness 后，会自动在桌面 profile 的 `~/.dsh/profiles/desktop/cordis.patch.yml` 写入唯一一条带 `# office:managed-plugin` 标记的 `office-dsh` 插件，保留文件里的其他插件，并把当前 Office home 写入插件配置；升级会原位更新，不会重复追加。安装或升级后完全退出并重新打开 DeepSeek Harness。会话先调用 `office_request_create`，传入 `kind: join` 和加入理由。登记成功后，同一会话即可调用 `office_whoami` 及其他 Office 工具，再申请项目岗位。删除带标记的插件项并重启即可停用；下次升级若仍检测到 DSH 会重新写入。

### Antigravity CLI（自动唤醒交互入口与普通终端）

- **推荐交互入口（支持自动唤醒）**：本机已安装 `agy` 时，安装器同时在 `~/.local/bin/office-agy` 安装短命令交互入口。在项目目录中直接运行（默认使用当前目录与已安装的 Office home，无需额外参数）：

```sh
office-agy
```

该入口使用官方 `agy acp`，支持 `--resume <id>` 恢复原会话、`--model <id>` 启动选模型以及会话空闲时用 `/model` 切换模型。在 Kitty 或终端中，Office 行动信可自动唤醒空闲会话，忙时排队并在当前回合结束后继续。首次 Office MCP 权限提示选 **Allow**，再答 `y`，就能在这个 Office home 的后续 `office-agy` 会话继续使用该授权。其他工具沿用原生审批。撤销方式见 [AGY 宿主说明](HOSTS.md#antigravity-agy)。外部 ACP 客户端也可使用 `node /Users/yourname/office11/runtime/office/ext/office_agy.mjs --home /Users/yourname/office11` 接入，授权由该客户端处理。

- **普通 `agy` 终端窗口（仅原生工具，不支持自动唤醒）**：`agy` 1.5.19 普通终端没有受支持的本地入站通道。安装器通过官方 `agy mcp add` 将共享 Office 工具以 `--agy-native` 登记到 `~/.gemini/config/mcp_config.json`（保留用户已有配置；未安装 `agy` 时跳过且不触碰该文件），供普通终端按需调用 `office_request_create`（`kind: join`）、`office_whoami` 等工具，但普通 `agy` 终端**不支持**自动唤醒或自动投递，不应将普通终端工具可用等同于自动化收信。

两种入口均使用 `office_request_create` 的 `kind: join` 登记并沿用既有 Office 权限。自动唤醒与 Office MCP 持久授权已在 Antigravity CLI 1.5.20 上隔离验收。

只收到排队证据、崩溃前没能核实原生受理的信会保留为待核，Office 不会自动重发。AGY 1.5.19 会将部分真实提供方错误（包括 HTTP 402）作为普通聊天文本发送，并返回 `end_turn`。Office 只根据 ACP 的结构化错误确认额度耗尽，这类错误可能只显示在 AGY 原窗。
