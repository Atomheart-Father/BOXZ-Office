# BOXZ OFFICE Six-Host Integration & Behavior

[中文](HOSTS.md) · [Back to README](../../README.md) · [User Guide](USER_GUIDE.en.md) · [MCP Tools & CLI Reference](TOOLS_REFERENCE.en.md)

BOXZ OFFICE exposes the exact same `office_*` tools across all six AI hosts, while native transport, idle auto-wake, busy-turn delivery, authorization prompts, and local resource projection differ by host. Every host joins via `office_request_create({ "kind": "join", "reason": "..." })`, and identity always comes from the controlled endpoint.

> **Tool-description refresh**: MCP uses `listChanged=false`, so a running client is not pushed new tool descriptions; **description text updates after reconnect or reload, while tool results and system mail take effect immediately**. Map a workspace with `office_request_create(kind="project_folder")`: leave `params.expected_path` empty when adding a new name (a collision is refused), and pass the current path as `params.expected_path` when repointing an existing mapping (a concurrent change is refused with `workspace_changed`). To remove one, pass `params={project_ref, remove:true}`; files stay.

---

## Summary Matrix

| Host | Installation & Integration | Idle Auto-Wake | Mail While Busy | Authorization & Trust Model | Tool Exposure & Local Resources (Skills / MCP) |
|---|---|---|---|---|---|
| **Codex Desktop** | Auto-installed via `codex mcp add office` (`--codex-native`) plus observation-only status and usage hooks in `~/.codex/hooks.json` (replaces older Office hooks while preserving user hooks) | Yes (native queue `thread/queue/add`) | Queues via `thread/queue/add`; appends later authorized mail to the exact pending Office queue item via `thread/queue/update` | Preserves Codex native trust; project MCP configs require Codex workspace trust | Tools via MCP; Skills symlink projection: `.agents/skills` (identical copies prefer linking `${CODEX_HOME:-~/.codex}/skills` so Codex lists them once), also scans user-level `${CODEX_HOME:-~/.codex}/skills`; Managed MCP: Global + Project |
| **Claude Code** | Auto-installed `office-plugin` (MCP `--claude-native`) + native hooks in `settings.json` | Yes | `PostToolBatch` hook injects pending mail after the active tool batch returns | Preserves Claude Code native permissions & trust | Tools via plugin MCP; Skills symlink projection & scan: `${CLAUDE_CONFIG_DIR:-~/.claude}/skills` & `<ws>/.claude/skills`; Managed MCP: Global + Project |
| **Pi** | Auto-installed native extension `extensions/office-tools.ts` + `settings.json` | Yes | Extension injects the batch at the next safe boundary after tools return | Preserves Pi native trust; project MCP configs require workspace trust | Tools natively via extension; Skills symlink projection: `.agents/skills`, also scans `${PI_CODING_AGENT_DIR:-~/.pi/agent}/skills`, `<ws>/.pi/skills` & configured paths; Managed MCP: Global + Project |
| **OpenCode** | Auto-installed global plugin `plugins/office-postoffice/index.ts`; optional `--opencode-workspace` disables idle reclamation | Yes | Plugin uses native `steer` at a tool boundary | Preserves OpenCode native permissions | Tools natively via plugin; Skills symlink projection: `.agents/skills` & `.claude/skills`, also scans `${XDG_CONFIG_HOME:-~/.config}/opencode/skills`, `<ws>/.opencode/skills` & configured paths; Managed MCP: Global + Project |
| **DeepSeek Harness (DSH)** | Installer writes the marked `office-dsh` plugin into `~/.dsh/profiles/desktop/cordis.patch.yml` automatically (keeps other plugins, updates on upgrade) | Yes (`agent.followup` when idle) | Injects via `agent.steer` during an active turn | Preserves DSH native permissions | Tools natively via plugin; Skills symlink projection: `.agents/skills`, also scans `${DSH_HOME:-~/.dsh}/skills` & `<ws>/.dsh/skills`; Managed MCP: **Global only** (no project override) |
| **Antigravity (AGY)** | Auto-registers `~/.gemini/config/mcp_config.json` (`--agy-native`) and installs `~/.local/bin/office-agy` | **Yes via `office-agy`**; **No** in plain `agy` terminal | `office-agy` auto-queues while busy and continues automatically right after the active turn | `office-agy` can remember its own Office MCP grant; its session-scoped config overlay hides only the installer-managed global Office entry, while plain `agy` keeps it. Other tools keep their native AGY approval rules | Tools via MCP; Skills symlink projection: `.agents/skills`, also scans `~/.gemini/config/skills`, `~/.gemini/skills`, `~/.gemini/antigravity-cli/skills` & `<ws>/.agent/skills`; Managed MCP: Global (`~/.gemini/config/mcp_config.json`) + Project (`.agents/mcp_config.json`); a server enabled globally cannot be turned off for just one project |

### When rules and documents are given again

Position knowledge, project documents, unfinished Work and shared tools come along when a session starts on a job. What is still in its context and unchanged is not repeated. A changed item comes alone, and a removed one is named. After the context is compacted everything comes again. The tools report that at different times:

| The session is in | Office learns of a compaction | With no compaction |
|---|---|---|
| Claude Code, Pi, OpenCode, DeepSeek Harness | At once, so the next job brings everything again | Once more after a day |
| Codex, Antigravity | When the turn ends | After an hour, with the next job |
| Another agent (joined by command) | Never | After an hour, with the next job. `join` in a new conversation under its old name brings everything at once |

A window that has not been reopened since Office was updated may not report compactions, so it is treated like the last two rows: again after an hour. The Hosts page marks such windows. Reopening one puts it right.

### Go to a session from the App

**Go to session** is the first item in a session's **…** menu in the App:

| Where the session is open | What happens |
|---|---|
| The Claude, Codex or OpenCode desktop app | Opens that session, starting the app first if needed. A Claude session must have used an Office tool since it was last opened; until then the item reads **Open Claude** and only brings Claude forward |
| The Terminal app that comes with macOS | Selects that tab, restoring a minimized window. No permission is needed |
| kitty | Selects that tab. Remote control must be on in `kitty.conf` (`allow_remote_control socket-only` and `listen_on unix:/tmp/kitty`); without it the item reads **Open kitty** and only brings kitty forward |
| Any other terminal, or DeepSeek Harness | Only brings the app forward, and the item reads **Open …**. DeepSeek Harness is started if it is not running |

The item is dimmed when there is nowhere to go: a command-line session whose window is closed, a terminal that moved on to another session, or a session inside tmux. A session that another one started in the background has no window either; its card on **Hosts** reads **In the background, no window**.

---

## Per-Host Details & Known Limitations

### Codex Desktop
- **Keep Codex running**: the desktop app or a terminal window both work. While it is closed, mail waits for it to open.
- **Setup & upgrades**: When `codex` is detected, the installer updates the `office` MCP command/args while preserving existing user MCP settings and tool toggles, and installs observation-only Office status and usage hooks in `~/.codex/hooks.json` (replacing legacy Office hooks while keeping user hooks intact; usage is recorded when any turn ends via `Stop` or `Interrupt`). Reconnect or open a fresh session after upgrading and verify `loaded.version` via `office_whoami`.
- **Known limits**:
  - After the user interrupts Codex with Esc, Codex pauses its own queue. Mail that arrives after that is delivered once the user sends another message.
  - A thread that has never received user input can accept a queue entry while turn history is unavailable; automatic wake in that state is unverified.
  - The native queue delete API cannot condition deletion on exact Office text, so an obsolete already-queued continuation can still run once; later eligible mail continues independently.

### Claude Code
- **Setup & upgrades**: When `claude` is detected, the installer installs `office-plugin` and hooks under `$CLAUDE_CONFIG_DIR` (default `~/.claude`). After upgrading, **close the window and reopen a fresh process with `claude --resume`** (do not rely on in-process `/restart`, which does not re-trigger the `SessionStart` wake-wait hook), then verify `loaded.version`.
- **Delivery**: Wakes idle sessions automatically; during active turns, `PostToolBatch` delivers the batch after the tool batch returns. Rewound Claude Desktop conversations keep their original Office binding automatically, and usage collection covers a 64 MB tail window plus subagent transcripts from the last 24 hours.
- **Directory plugin**: `boxz-office` is for people who add Claude Code after Office. Where the installer has already connected Claude Code it stays inactive, so no tool appears twice; without Office it only says where to download it.

### Pi
- **Setup & upgrades**: When `pi` is detected, the installer installs `extensions/office-tools.ts` under `$PI_CODING_AGENT_DIR` (default `~/.pi/agent`). After upgrading, run **`/reload` inside the existing Pi session** and verify `loaded.version` with `office_whoami`.

### OpenCode
- **Requirements**: OpenCode 2 (last tested with 2.7.0). The Office plugin uses the OpenCode 2 plugin interface, which OpenCode 1 does not have.
- **Setup & upgrades**: Run `npx boxz-office`. When `opencode` is detected, the installer adds a global plugin at `${XDG_CONFIG_HOME:-$HOME/.config}/opencode/plugins/office-postoffice/index.ts`. Quit and reopen OpenCode, then run `opencode service restart`, because its background service keeps running after the app quits; the installer prints the full command at the end. Upgrades work the same way.
- **Join**: Open a session in your project folder and tell it to join BoxZ Office, as in [Get started](../../README.md#get-started). It gets the Office tools for letters and Work. A letter that arrives while the session is idle starts a new turn; during a turn it arrives between tool calls.
- **Idle reclamation**: OpenCode can unload a workspace that has been idle for a while. Letters for a session there then wait until you open it again. To keep a workspace loaded, pass `--opencode-workspace /absolute/path/to/workspace` on first install so the installer disables idle reclamation in that workspace's OpenCode config (retained across upgrades while leaving other workspaces untouched).

### DeepSeek Harness (DSH)
- **Automatic setup**: when DeepSeek Harness is detected, the installer writes exactly one `office-dsh` plugin entry marked `# office:managed-plugin` into `~/.dsh/profiles/desktop/cordis.patch.yml` (keeping every other plugin) and records the current Office home in its config. Upgrades update that entry in place instead of appending duplicates. Fully quit and relaunch DeepSeek Harness after install or upgrade, then call `office_request_create({ "kind": "join", "reason": "..." })`.
- **Manual disable**: remove the marked `office-dsh` entry and relaunch DeepSeek Harness; a later upgrade that still detects DSH will write it again.
- **Known limits**: Managed MCP follows global settings only without per-workspace overrides. DeepSeek Harness is itself a release candidate (last tested with 0.4.0-rc.2), so an update of it may change the interfaces Office relies on.

### Antigravity (AGY)
- **Two distinct entry points**:
  - **Recommended interactive launcher (`office-agy`, auto-wake supported)**: Installed at `~/.local/bin/office-agy`. Run `office-agy` inside your project directory (defaults to current working directory and installed Office home; supports `--resume <session_id>`, `--model <id>` to switch models at startup, `/model` to list or switch models live (e.g. Gemini / Claude), `/cancel`, `/exit`). Built on official `agy acp` via `office/ext/office_agy.mjs`, it wakes immediately when idle and auto-queues while busy to continue automatically right after the active turn, with single acceptance and settlement. ACP-compatible clients can also configure `node <Office home>/runtime/office/ext/office_agy.mjs --home <Office home>`.
  - **Plain `agy` terminal (on-demand tools only, NO auto-wake)**: `agy` 1.5.19 plain terminals have no supported local inbound channel. The installer registers `office` (`--agy-native`) into `~/.gemini/config/mcp_config.json` via `agy mcp add` (preserving existing user settings) for manual tool calls only; plain `agy` terminals **do not** automatically wake or receive pushed mail.
- **Only one Office MCP surface.** A normal install registers `office` in the global `~/.gemini/config/mcp_config.json` for manual calls in plain `agy`. At startup, `office-agy` builds a temporary Gemini config overlay for this `agy acp` process, removes only the installer-managed `office` entry, and registers one session-unique Office MCP in that copy. Mail and common Work tools load upfront. Larger schemas such as `office_work_update` are loaded on demand through AGY's native MCP tools. Other global MCP servers and the global Office entry for plain `agy` remain intact. Only `mcp_config.json` is a controlled copy; every other path, including the `antigravity-cli` session, login, and settings tree created on first run, is linked directly to the real Gemini root rather than copied. `office-agy` snapshots `mcp_config.json` at startup, so restart it after changing global MCP configuration. AGY project config (`.agents/mcp_config.json`) cannot disable MCP servers inherited from global config.
- **Office MCP permissions.** At the first Office tool prompt in `office-agy`, choose **Allow**, then type `y` to remember the grant for this Office home. Pressing Enter at the second prompt allows the tool once. Pressing Enter at the first prompt leaves it unapproved. At the second prompt, `c`, `/cancel`, or Ctrl+C cancels without writing a grant or running the tool; the next input starts a normal turn. After reopening the session, incoming mail can trigger mail reads, Work lookups, and submissions using the remembered grant. Other MCP servers, files, and commands keep their native AGY approval rules.
- **Revoke the remembered grant.** Run `office-agy --revoke-office-permissions` in your terminal. Add the same `--home DIR` you used to launch it if you selected a custom home. The next Office tool call asks again.
- **Known limits**:
  - The grant covers the Office MCP connection configured by `office-agy`. Plain `agy` and external ACP clients use their own approval flows. Other servers named `office` keep their own approvals.
  - Mail that only has enqueue evidence before a crash without verified native acceptance stays `delivery_unresolved`; Office will not auto-resend it.
  - `agy` surfaces some provider errors (including a used-up quota) as ordinary chat text with `end_turn` (seen in 1.5.19 and 1.6.4); when the conversation log shows the model never answered, Office treats the turn as failed, checks that text for a used-up quota, and tells the manager either way.

---

## Other agents

An agent outside these six can join too, as long as it can run commands on this Mac: MiniMax Code and Qoder, for example. Tell it:

> Run `~/.local/bin/office-cli join qoder` to join BoxZ Office.

Put its own name in place of `qoder`. It gets a member name such as `qoder-3f2a9c1d`, and with `--box qoder-3f2a9c1d` on every later command it can write and read letters, deliver and review Work assigned to it, and apply for positions. Others write to it and assign it Work by the same name. Creating and assigning Work takes a manager position, as in the six hosts.

- **Its settings stay as they are**: no plugin and no MCP entry. Until you tell it, it does not know Office is there, except that one that reads `~/.agents/skills`, such as MiniMax Code, sees the `office-shared-tools` Skill.
- **One conversation, one member**: running `join` in another conversation makes another member. To carry on as the first one, run `office-cli join qoder-3f2a9c1d`; rules and project documents are then given to it again. If you took it offline, it needs your approval to come back.

Compared with a session in the six hosts:

| | Six hosts | Other agents |
|---|---|---|
| Letters, delivering and reviewing Work, applying for positions, position knowledge, shared tools | Yes | The same, by command |
| A letter arrives | Office wakes it | Office cannot wake it; it waits for its own mail, as described below. Whoever wrote or assigned the Work sees it under `checks_own_mail` in the receipt |
| Position knowledge and project documents again | After a compaction; [how soon](#when-rules-and-documents-are-given-again) depends on the tool | Office cannot see its compactions: after an hour, with the next job |
| A letter that needs handling, not received for 20 minutes | Passed to a manager or you | Not chased and not passed on |
| Stopped with Work unfinished, out of quota, or an error | The manager is told | Nobody is told: Office cannot see whether it is running |
| It says on the Work what it is waiting for | The manager is told | The same |
| It delivers | Whoever assigned the Work gets the result | The same |
| A repeating Work whose round is not in by the next | The manager is told | The same |
| It is the manager: alerts that someone is blocked or stopped, and requests to approve | Go to it | Do not wait for it: they go to the next person who can act, or to you |
| Results sent to it, and Work waiting for its review | Wake it | Stay in its mailbox until it looks |
| In the App, you write to it, open its mail and Work, and give it a position | Yes | The same |
| You take it offline | It gets no more mail and its position becomes vacant; letters and Work are kept. It needs your approval to come back, and a new appointment for the position | The same, and its waiting stops |
| Usage | On the Usage page and on each Work | No: Office cannot read how many tokens it used. The Usage page does not list it, and on Work with usage from others its line says "No records" |
| Go to session, Pause mail | In the session's "…" menu | No, and the menu leaves them out: Office does not know where its window is |
| Skills / MCP switches | Yes | No, use its own settings |

**How it waits for mail**: when it joins, Office tells it to run `office-cli wait` in the background. The command ends when a letter comes and lists what came. A tool that carries on after a background command then reads the letter, acts on it, and waits for the next one. MiniMax Code and Qoder both do. Waiting uses no tokens, and FYIs and copies do not end it.

- A tool that limits background commands starts it again when the time is up: MiniMax Code allows 24 hours at a time, Qoder 30 minutes.
- After you quit the app or restart the Mac, or whenever it is not waiting, tell it: "Wait for Office mail in the background, and act on it when it comes."
- If it is set to ask you before every command, it wakes but stops at the first one until you allow it.
- If the tool cannot run commands in the background, ask it to check its mail when you need it to.
- Sessions in the six hosts do not need this command: Office wakes them.
- Office does not know whether it is waiting, so the table above still holds.

---

## Reloading & Verifying Versions After Upgrade

The installer updates the daemon and installed entry points, but already-open long-lived host sessions can remain on an older loaded version until reloaded:
1. Reload each host natively (`/reload` in Pi; close the window and reopen a fresh process with `--resume` for Claude Code instead of `/restart`; full quit & relaunch for DSH; for OpenCode, also restart its background service with the command printed at the end of the install; reconnect/restart other hosts).
2. Run `office_whoami({})` to verify `loaded.version`, or inspect App **Hosts** / `office_release_status`. Those still running an old version are marked (`outdated=true`). An upgrade that changes only the background service or the App, not the files a host loads, needs no reopening and marks nothing. Those whose process has exited do not count (`running=false`): they load the new version when next opened. Unreported versions are shown as unknown.
