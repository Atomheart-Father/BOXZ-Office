# BOXZ OFFICE 1.1 Preview 4.1

[中文使用指南](office/tools/USER_GUIDE.md)

BOXZ OFFICE puts local organizations, projects, positions, mail, Work items (including helper tasks, pinned evidence, and recurring schedules), approvals, and local resources behind one controlled local post-office service. The macOS native App (Boss Duty Desk) and six AI hosts (Codex Desktop, Claude Code, Pi, OpenCode, DeepSeek Harness, and Antigravity) share the same local store and controlled endpoints.

## What's New in Preview 4.1

- **Simpler tool surface (29 tools)**: Consolidated 41 tools into 29—project creation, grants, seat retirement, deactivation, and unbinding go through `office_request_create`; withdrawing/revoking requests goes through `office_request_decide`; retracting mail goes through `office_letter_revise`. `operation_ref` is now optional, and text-only Work delivery works with `files: []` plus `note`.
- **Native temporary workers**: Temporary workers run directly on each host's existing login and setup on your Mac, can access the web (Pi via Exa, Claude Code natively, Codex with network access), use your installed Skills, and edit the Work's project folder directly while other files remain write-protected (checks pinned to a Git revision stay read-only). Claude temporary workers wait for subagents to finish and record usage per actual model.
- **Work usage & notifications**: Work usage now covers the full span from pickup to delivery (and review from submission to decision), marked *Incl. estimate* for estimated calls; Boss's Usage page groups all temporary workers into one **Temporary workers** row. Codex records usage whenever any turn ends, and Claude records subagent usage with a 64 MB window. Final Work acceptance by a reviewer now notifies the assignee.
- **Resources & App polish**: Identical same-name Skills merge into one row showing each host's real status, disabling turns off both Office's links and the hosts' native copies, and enabling prefers Codex's copy so Codex never lists it twice. Multi-version global Skills can switch versions directly with safe rollback. One conflicted or unsupported MCP host no longer makes the whole row read-only. Custom-drawn App menus and prefetched Usage/Resources open without waiting.

## Documentation Map

| Topic | English | 中文 | What You Will Find |
|---|---|---|---|
| Features & Workflows | [User Guide](office/tools/USER_GUIDE.en.md) | [使用指南](office/tools/USER_GUIDE.md) | Organizations/projects/positions/sessions, duties & knowledge, mail & wake, Work lifecycle, approvals, Resources, usage, App ↔ Agent mapping, backup & troubleshooting |
| Tools & CLI Reference | [MCP Tools & CLI Reference](office/tools/TOOLS_REFERENCE.en.md) | [MCP 工具与 CLI 参考](office/tools/TOOLS_REFERENCE.md) | All 29 public Office MCP tools grouped by task, common rules, examples, and `office-cli` / `office-agy` commands |
| Six-Host Matrix | [Host Integration & Behavior](office/tools/HOSTS.en.md) | [宿主接入与行为差异](office/tools/HOSTS.md) | Codex, Claude Code, Pi, OpenCode, DSH, and Antigravity integration, auto-wake, busy-turn handling, authorization, resource support, and known limits |
| Packaging & Install | — | [统一发布与安装说明](office/tools/README_deploy_release.md) | Immutable-commit staging, installation, upgrades, rollback, and OpenCode workspace setup |

## Install on macOS

Download the [Preview 4.1 universal macOS ZIP](https://github.com/Atomheart-Father/BOXZ-Office/releases/tag/v1.1.0-preview.4.1) and follow its included `INSTALL.txt`. The prebuilt universal package (Apple silicon & Intel) requires macOS 14+, Python 3.12+, and Node.js 22+; the App is ad-hoc signed and not notarized by Apple.

### Build and install on macOS

Requires **macOS 14+**, full **Xcode**, **Git**, **Node.js 22+**, **Bun**, and **Python 3.12+**.

- **First install or upgrading to a new commit (requires a brand-new, non-existent staging directory)**: `stage_release.py` refuses an existing directory. Check out the `v1.1.0-preview.4.1` tag and run from the repository root (if re-staging the same commit, pick a fresh directory name such as adding a timestamp):
  ```sh
  sha="$(git rev-parse HEAD)"
  release="$HOME/office-releases/office-${sha:0:8}"
  mkdir -p "$HOME/office-releases"
  python3 office/tools/stage_release.py "$sha" "$release"
  python3 "$release/office/tools/install_release.py" --home "${POSTOFFICE_HOME:-$HOME/office11}"
  ```
- **Reusing an already-staged release directory (re-installing or installing into another `--home`)**: skip `stage_release.py` and run `install_release.py` directly from that existing release directory:
  ```sh
  python3 "$release/office/tools/install_release.py" --home "${POSTOFFICE_HOME:-$HOME/office11}"
  ```
- **First-time OpenCode workspace**: append `--opencode-workspace /absolute/path/to/workspace`; subsequent upgrades retain it automatically.
- **Upgrading from an existing Office home on macOS**: extract a prebuilt release to a permanent folder (or stage a new commit) and run `install_release.py` against your existing `--home` (default `~/office11`). The installer backs up modified entries first, retains your Office data and workspace mappings, skips hosts that are not installed, and preserves existing Codex / Antigravity MCP user settings. After upgrading, open `BOXZ OFFICE.app` in that Office home, reload or restart each original host session (Claude Code requires a fresh process with `--resume`), and verify `loaded.version` via `office_whoami`.
- **All six hosts install automatically**: when DeepSeek Harness is detected, the installer writes the `office-dsh` plugin and preserves other plugins on upgrade; for Antigravity automatic wake, launch `office-agy` installed in `~/.local/bin/office-agy` (plain `agy` terminals expose tools on demand without automatic wake).

## First-Time Onboarding (First Mail & First Work Delivery)

1. **Open the macOS App**: open `BOXZ OFFICE.app` inside your chosen Office home (default `~/office11`). The daemon, App, and host integrations share this directory.
2. **Join with the future manager session**: in a connected host session, run:
   ```json
   office_request_create({ "kind": "join", "reason": "Open a personal mailbox" })
   ```
   Then run `office_whoami({})` and note the returned personal address (`<manager_box>`). To test agent-to-agent mail, join a second session as well and note its returned address (`<member_box>`).
3. **Register a local workspace**: in the App **Resources** page click **Add workspace**, choose an existing absolute folder with the native picker, and give it a logical name (e.g. `promo`); Boss submissions apply immediately, while other applicants wait for approval under pending approvals. You can also call `office_request_create({ "kind": "workspace", "target": "promo", "reason": "Map the project folder", "params": { "path": "/absolute/path/to/your/project" } })` for the same approval. Mappings are stored in SQLite (legacy `workspace-map.json` is imported once on upgrade), so no manual editing is needed.
4. **Create the project and manager seat in one request** (omit `target` to appoint the current session):
   ```json
   office_request_create({
     "kind": "holder",
     "position": "promo.lead",
     "reason": "Create the Promotion project and lead it from this session",
     "create": {
       "position": {},
       "project": { "name": "Promotion", "owner_ref": "promo.lead", "workspace_refs": ["promo"] }
     }
   })
   ```
5. **Approve in the App**: click the Boss button in the top-right corner, open pending approvals, verify the project/seat/session, and approve.
6. **Complete your first round-trip letter**:
   - Run `office_lookup({})` in the manager session and use the actual returned **project reference** (`<project_ref>`, e.g. `prj-1`) and recipient address (`<member_box>`, or `boss`).
   - Send an **action letter** (`intent: "request"` enters the batch window—90s by default—and auto-wakes supported hosts; `intent: "fyi"` does not wake automatically):
     ```json
     office_letter_send({
       "to": "<member_box>",
       "subject": "Project ready",
       "intent": "request",
       "need": "Check this message and reply to confirm",
       "body": "Setup is complete and ready to collaborate."
     })
     ```
   - In the recipient session (or in the App top-right drawer if sent to `boss`), list mail, read the returned `<letter_id>`, and reply with `reply_to` (omitting `to` replies to the original sender and files the original letter once received):
     ```json
     office_letter_list({})
     office_letter_read({ "letter_id": "<letter_id>" })
     office_letter_send({
       "reply_to": "<letter_id>",
       "subject": "Re: Project ready",
       "intent": "fyi",
       "body": "Received—ready for the first Work item."
     })
     ```
7. **Create, read, and deliver your first Work**:
   - Create the Work using the actual returned `<project_ref>` (set `reviewer` to another member or single-holder `@position` when review is required) and note the returned `<work_ref>` (e.g. `prj-1/W1`):
     ```json
     office_work_create({
       "project_ref": "<project_ref>",
       "objective": "Draft the initial project overview",
       "assignee": "@promo.lead",
       "reviewer": "none",
       "scope": "promo"
     })
     ```
   - **Read the full Work before publishing** (verifies full objective/scope and establishes the concurrency version baseline; list previews do not count):
     ```json
     office_work_get({ "work_ref": "<work_ref>" })
     ```
   - Write `notes.md` inside the mapped workspace (or pass `files: []` with a `note` for text-only delivery) and publish using the actual returned `<work_ref>`:
     ```json
     office_work_publish({
       "work_ref": "<work_ref>",
       "files": ["notes.md"],
       "final": true,
       "note": "Initial overview"
     })
     ```
   - Refresh the **Work** page in the App to inspect the completed delivery and its immutable snapshot.

Continue to the [User Guide](office/tools/USER_GUIDE.en.md) for daily operations, approvals, Resources, App-to-Agent mapping, and troubleshooting; see [MCP Tools & CLI Reference](office/tools/TOOLS_REFERENCE.en.md) for all 29 public tools; see [Host Integration & Behavior](office/tools/HOSTS.en.md) for the six-host matrix.
