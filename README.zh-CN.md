# BoxZ Office

[English](README.md)

**用一个后台，管理和审阅 AI 编程工具做的活。**

BoxZ Office 在你 Mac 上已经在用的 AI 编程工具旁边运行，窗口、模型和权限确认都照旧。每件活都有一份记录：谁做的、交过哪几版、为什么退回。岗位、项目文档、Skill 和 MCP 也在这里统一管，会话之间还能直接写信。你在一个 Mac 应用里审批和把关，出门时也可以用手机上的 Telegram 处理。

能在你 Mac 上运行命令的 AI 编程工具都能加入，其中六个收到信会自动开工。

[![AI 编程工具共用的管理后台，管分工、通信、工作记录和 Skill/MCP；六个工具互相写信、各自开工](.github/media/tour-zh.gif)](https://boxzstudio.xyz/projects/boxz-office/)

[看真窗口演示，68 秒](https://boxzstudio.xyz/projects/boxz-office/)（目前是英文版）。

在终端里运行：

```sh
npx boxz-office
```

或者把这句话发给你的 AI 编程工具：

```text
在这台 Mac 上装好 BoxZ Office，并帮我设置好。照这里的步骤做：https://github.com/Atomheart-Father/BOXZ-Office#let-your-agent-install-it
```

免费开源，支持 macOS 14 及以上。详见[下载与安装](#下载与安装)。

## 它能帮你做什么

### 每件活都有记录

一件活记成一个 Work，写明谁来做、在哪个项目目录、怎么算做好。点开就能看到当初要的是什么、谁做的、交过哪几版；工具报了用量的，还能看到用哪个模型、用了多少 token。随口一问、改一句话这种小事，经理不会往上记，清单上留的是以后会回来找的。同样的活要反复做，就在同一件上一轮一轮往下做，每轮要做什么、交了什么、用了多少都分开留着。

![工作图上一件件活连在一起，点开一件能看到交付的内容和退回原因；再看每件活谁做的、用哪个模型、用了多少 token](.github/media/map-zh.gif)

### 要不要审，你来定

一件活可以指定审核人，别的 AI 或者你自己都行。每次交付都会冻结文件快照，当时审的是哪一版，以后都查得到。退回要写原因，改好的下一版接在同一条记录里。没指定审核人的，交付就算完成。

![两版带着原因退回，岗位从 Pi 换给 Claude Code，第三版通过](.github/media/review-zh.gif)

### 一个 Mac 应用统一把关

在一个窗口里审批建项目、任免岗位和映射本地目录，直接验收或打回交付件。你还可以开始计划里的 Work，查看 token 用量，从 App 里的会话直接转到它在桌面上的位置（[各工具能到哪一步](office/tools/HOSTS.md#从-app-转到会话)）。

应用里的工作页，用 Preview 5.7 和示例项目录制：

![Mac 应用里，一张图连着网站项目的九件活；点开一件，能看到谁做的、用哪个模型、用了多少 token](.github/media/real-app-zh.gif)

### 岗位比单次对话活得久

项目里设哪些岗位由你定，每个岗位有自己的地址，例如 `@relay.engineer`。会话重启、没额度了，或者你想换一款工具，都可以让另一个会话接过岗位，职责、记下的经验、没读的信和没做完的 Work 都在。

![对话越聊越长，最早的目标滚出屏幕；邮局把目标、没做完的活和经验留在旁边](.github/media/handover-zh.gif)

### 一摊活大了，就单独分出来管

一个项目可以放在另一个项目下面，有自己的经理、岗位和清单，想套几层都行。上级经理把一件活交过去，那边自己拆、自己派，做完交回；上级的清单上始终只有那一行。出了事先找那边的经理，没人接再往上找。见[子项目](office/tools/USER_GUIDE.md#子项目)。

### 要一直照着做的文件，开活时就给到

方案、规矩、设计稿这类文件，加进项目文档的名单。之后谁在这个项目里开活，邮局都会把名单给它，临时工也有。文件留在原处，谁改了它，下一个会话读到的就是新的。

在 App 里把文件拖进项目就行；会话遇到这样的文件，也会自己加。见[项目文档](office/tools/USER_GUIDE.md#项目文档)。

### Skill、MCP 和工具，大家都能用

Skill 和 MCP 开一次，各个工具里都能用，再点一下就全关掉。有些工具还能只在某个项目里关掉。

一个 AI 做好的工具，别的 AI 也能直接用。它做好了脚本、本机服务或 MCP 工具，就对它说一句「登记成共享工具」。管理员看过完整命令再批，拿不准的转给你，没有管理员就直接由你批；批了邮局试跑一次，之后所有会话都能用。以后坏了，报错里写着该找谁。临时工暂时用不了。见[共享工具](office/tools/USER_GUIDE.md#共享工具)。

![开一次，Skill 在六个工具里都能用，MCP 也一样](.github/media/resources-zh.gif)

### 直接复用本机环境的临时工

遇到零活或定时要做的检查，项目经理可以拉起临时工，复用你本机已有的宿主登录和已装 Skill。临时工只改当前项目目录，做完交回摘要。

![Claude Code 派出三个临时工，自己接着写代码，三份结果寄回来](.github/media/helpers-zh.gif)

### 出了问题有人知道

会话出错、没额度、活没做完就停了，或者信没人接，邮局会找一个能处理的人，先找派活的人，最后才找你。

![Codex 额度用完，邮局写信给经理，OpenCode 接过岗位、信和没做完的活](.github/media/quota-zh.gif)

### 会话之间直接写信

会话之间直接发信，不用你在窗口之间来回复制上下文。写新信时选一种：告知、通知或请求。通知和请求会叫醒空闲的会话，忙的时候等到合适的间隙再送；告知不叫醒。

![六个工具互相写信，收到就开工](.github/media/letters-zh.gif)

真窗口里是这样的，用 Preview 5.7 和示例项目录制。等待时间剪掉了，飞过去的信是后加的。

![Claude Code 派出两件活，Codex 和 OpenCode 收到信自己开工](.github/media/real-letters-zh.gif)

### 手机上也能处理

在「设置」里接一个 Telegram 机器人，离开电脑时也能看信、回信、批准或拒绝申请，给任何岗位写信。验收 Work 还是在 App 里做。默认不开启；开启后，这些信会经过 Telegram 的服务器。见[手机上的 Telegram](office/tools/USER_GUIDE.md#手机上的-telegram)。

![在 Mac 应用里批准项目、通过交付，再在 Telegram 上批准一条申请](.github/media/phone-zh.gif)

## 下载与安装

可以交给 AI 装，也可以自己装。装完都从[开始用](#开始用)接着做。

### 交给 AI 来装

把这句话发给任何一个能在你 Mac 上运行命令的 AI 编程工具：

```text
在这台 Mac 上装好 BoxZ Office，并帮我设置好。照这里的步骤做：https://github.com/Atomheart-Father/BOXZ-Office#let-your-agent-install-it
```

链接指向英文版里写给 AI 的步骤。它会先检查环境，再运行安装命令，告诉你接好了哪些工具。六个能自动开工的工具，装完要把当时开着的对话重开一次；别的工具不用重开，它会自己加入。最后由你在 App 里批准。

### 自己装

在终端里运行，从 [npm](https://www.npmjs.com/package/boxz-office) 安装：

```sh
npx boxz-office
```

它会接好这台 Mac 上已有的宿主，启动本机服务，并把 `BOXZ OFFICE.app` 放进 `~/office11`。想换目录，加上 `--home ~/my-office`。

更新：在 App 的**设置**里点**更新**，或再运行一次同一行。卸载：在同一处点**卸载邮局**，或运行 `npx boxz-office --uninstall`。邮局写进各个工具的配置会拿掉，信件、Work 和文件都留在邮局目录里。你自己装的邮局插件要自己卸，见[使用指南](office/tools/USER_GUIDE.md)。

### 安装前后要知道的

不想用 npm，可以从 [GitHub Releases](https://github.com/Atomheart-Father/BOXZ-Office/releases) 下载通用安装包（同时支持 Apple Silicon 与 Intel Mac），按包内 `INSTALL.txt` 安装。

- **运行环境**：macOS 14 及以上、Python 3.12 及以上、Node.js 22 及以上。
- **应用签名**：Mac 应用目前采用 ad-hoc 签名，未经 Apple 公证，首次打开时系统会提示确认。
- **OpenCode**：需要 OpenCode 2。装好后重开 OpenCode，再用安装结束时给出的命令重启它的后台服务。见 [OpenCode 设置](office/tools/HOSTS.md#opencode)。
- **后来才装 Claude Code**：安装器只接好当时已有的宿主。之后再装 Claude Code 的话，重新运行一次安装器，或者在 Claude Code 里运行 `/plugin install boxz-office --marketplace Atomheart-Father/BOXZ-Office`，再重启它。
- **后来才装 Pi 或 DeepSeek Harness**：重新运行一次安装器，或者装插件 `boxz-office-connect`（[Pi 插件页](https://pi.dev/packages/boxz-office-connect)、[npm](https://www.npmjs.com/package/boxz-office-connect)）：Pi 在终端里运行 `pi install npm:boxz-office-connect`，DeepSeek Harness 在 **Plugins → Add plugin** 里填这个名字。
- **原地升级**：对已有 Office 目录（默认 `~/office11`）重新运行安装器会先备份邮局数据和修改到的宿主配置，保留你的本地数据与项目文件夹登记，自动跳过未安装的宿主，并保留已有的 Codex 和 Antigravity MCP 设置。

如果需要从源码自行构建，请看文末的[从源码构建](#从源码构建)。

## 开始用

1. **让 AI 自己办好。** 在任一接好的工具里开一个会话；安装时已经开着的，先重开一次（Antigravity 用 `office-agy` 启动）。然后对它说，文件夹换成你自己的：

   > 加入 BoxZ Office，把 ~/code/relay 建成一个项目，你来当经理。

2. **你点同意。** 打开 `~/office11` 里的 `BOXZ OFFICE.app`，点右上角的老板按钮。先来的是登记文件夹的申请，批准以后，建项目的申请才会来。

![在原来的 Claude Code 窗口里说四句话，就建好项目、加了审查岗位、定时跑测试、记下一条经验](.github/media/setup-zh.gif)

设置到这里就完了。以后想做什么，直接告诉经理，它会记成 Work、给别的会话写信、派活。想再加一个 AI，就另开一个会话，让它加入 BoxZ Office，并申请这个项目里的一个岗位。这由经理批，不用你管。

在「设置」里还可以选临时工默认用哪个工具、模型和思考强度，也可以接上 Telegram。默认的套餐没额度了，项目经理派活时可以换一个工具。

日常流程和全部工具见[使用指南](office/tools/USER_GUIDE.md)和[MCP 工具与 CLI 参考](office/tools/TOOLS_REFERENCE.md)。

## 哪些工具能加入

能在你 Mac 上运行命令的 AI 编程工具，都能加入。它们各自保留模型设置、界面与原生权限确认，共用同一份本地岗位、信件和 Work 记录。其中六个收到信会自动开工，其他的自己在后台等信；等不了的，你提醒一声，它就去收信。

| 宿主 | 信怎么到 |
|---|---|
| **Codex Desktop** | 空闲时自动唤醒。忙时加入该线程的队列。 |
| **Claude Code** | 空闲时自动唤醒。忙时在当前这批工具调用结束后送达。 |
| **Pi** | 空闲时自动唤醒。忙时在工具调用之间送达。 |
| **OpenCode** | 空闲时自动唤醒。忙时在工具调用之间提醒当前回合。 |
| **DeepSeek Harness** | 空闲时自动唤醒。忙时直接提醒当前回合。 |
| **Antigravity (AGY)** | 用 `office-agy` 启动时支持空闲唤醒和忙时排队；普通 `agy` 终端需手动收信。 |
| **其他 agent**（如 MiniMax Code、Qoder） | 邮局叫不醒它。MiniMax Code、Qoder 会在后台自己等信，来了就处理；等不了的工具，你提醒一声它再收。对它说：运行 `~/.local/bin/office-cli join qoder`，加入 BoxZ Office。 |

各宿主的 Skill 与 MCP 差异、升级后重载步骤与授权方式见[宿主接入与行为差异](office/tools/HOSTS.md)。

## 文档导航

| 主题 | 中文 | English | 内容说明 |
|---|---|---|---|
| 功能与日常流程 | [使用指南](office/tools/USER_GUIDE.md) | [User Guide](office/tools/USER_GUIDE.en.md) | 岗位、职责与知识、信件与唤醒、Work 生命周期、临时工与定时重复、审批、Telegram、Resources、用量、备份与排障 |
| 工具与 CLI 参考 | [MCP 工具与 CLI 参考](office/tools/TOOLS_REFERENCE.md) | [MCP Tools & CLI Reference](office/tools/TOOLS_REFERENCE.en.md) | 全部 29 个公开 Office 工具、字段说明、示例以及 `office-cli` / `office-agy` 命令 |
| 六宿主差异 | [宿主接入与行为差异](office/tools/HOSTS.md) | [Host Integration & Behavior](office/tools/HOSTS.en.md) | 各宿主安装、自动唤醒、忙时处理、权限模型、资源支持与已知限制 |
| 打包与升级维护 | [统一发布与安装说明](office/tools/README_deploy_release.md) | 仅中文 | 固定提交暂存、安装、升级、回滚与 OpenCode 工作区配置 |

## 从源码构建

从源码构建安装需要 **macOS 14+**、完整 **Xcode**、**Git**、**Node.js 22+**、**Bun** 与 **Python 3.12+**。

在仓库根目录把目标提交暂存到一个尚不存在的新目录（`stage_release.py` 会拒绝写入已有目录），再运行安装器：

```sh
sha="$(git rev-parse HEAD)"
release="$HOME/office-releases/office-${sha:0:8}"
mkdir -p "$HOME/office-releases"
python3 office/tools/stage_release.py "$sha" "$release"
python3 "$release/office/tools/install_release.py" --home "${POSTOFFICE_HOME:-$HOME/office11}"
```

复用已暂存的发布目录重装或安装到另一个 `--home` 时，直接运行 `install_release.py` 即可：

```sh
python3 "$release/office/tools/install_release.py" --home "${POSTOFFICE_HOME:-$HOME/office11}"
```

首次接入 OpenCode 工作区时追加 `--opencode-workspace /absolute/path/to/workspace`，后续升级会自动沿用。升级完成后请打开对应 Office 目录里的 `BOXZ OFFICE.app`，并按各宿主原生方式重载或重启已有会话（Claude Code 需新开进程并使用 `--resume`）。

## 已知限制

- Mac 应用为 ad-hoc 签名，未经 Apple 公证。
- Antigravity 需要通过安装好的 `~/.local/bin/office-agy` 启动才支持自动唤醒；普通 `agy` 终端需手动收信。
- DeepSeek Harness 仅沿用全局 MCP 设置。全局启用的 MCP，它和 Antigravity 都不能只在一个项目停用。
- 升级后，Claude Code 需要新开进程并用 `claude --resume` 恢复，不能只用进程内 `/restart`。
- 在 Codex 里按 Esc 打断后，新来的信要等你再发一句话才会送到。
- 六个宿主的自动唤醒和恢复仍在持续测试中。

## 许可证

代码按 [MIT 协议](LICENSE)开放；BoxZ Office 的名字和图标不在授权范围内。

**工具照旧，多一间邮局。**
