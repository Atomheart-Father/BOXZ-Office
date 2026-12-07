# BOXZ OFFICE 1.1 Preview 4

[中文使用指南](office/tools/USER_GUIDE.md)

BOXZ OFFICE puts local organizations, projects, positions, mail, Work items (including Assist tasks, pinned evidence, and recurring schedules), approvals, and local resources behind one controlled local post-office service. The macOS native App (Boss Duty Desk) and six AI hosts (Codex Desktop, Claude Code, Pi, OpenCode, DeepSeek Harness, and Antigravity) share the same local store and controlled endpoints.

## What's New in Preview 4

- **Mainline Work & Assist**: Keep agreed deliverables on the main Work and attach independent checks or research as Assist tasks (`belongs_to` / `parent_work_ref`), using a standing seat or a one-shot temporary worker (`temporary: true`). Configure one temporary-worker host and model at a time in App **Settings**, covering all six hosts (Codex Desktop, Claude Code, Pi, OpenCode, DeepSeek Harness, and Antigravity).
- **Pinned evidence**: Submissions and Assist receipts pin exact artifact snapshots and source versions for direct readback (`office_work_read`, `content_verified`, and `review_compare_to`).
- **Recurring Work with pause & resume**: Run cyclical Work on an interval or fixed schedule (with IANA timezone), receive periodic digests or immediate exception alerts (`issue: true`), and pause or resume schedules at any time without losing history.

## Documentation Map

| Topic | English | 中文 | What You Will Find |
|---|---|---|---|
| Features & Workflows | [User Guide](office/tools/USER_GUIDE.en.md) | [使用指南](office/tools/USER_GUIDE.md) | Organizations/projects/positions/sessions, duties & knowledge, mail & wake, Work lifecycle, approvals, Resources, usage, App ↔ Agent mapping, backup & troubleshooting |
| Tools & CLI Reference | [MCP Tools & CLI Reference](office/tools/TOOLS_REFERENCE.en.md) | [MCP 工具与 CLI 参考](office/tools/TOOLS_REFERENCE.md) | All 41 public Office MCP tools grouped by task (roles, parameters, return/failure/retry semantics), copy-paste workflows, and `office-cli` / `office-agy` commands |
| Six-Host Matrix | [Host Integration & Behavior](office/tools/HOSTS.en.md) | [宿主接入与行为差异](office/tools/HOSTS.md) | Codex, Claude Code, Pi, OpenCode, DSH, and Antigravity integration, auto-wake, busy-turn handling, authorization, resource support, and known limits |
| Packaging & Install | — | [统一发布与安装说明](office/tools/README_deploy_release.md) | Immutable-commit staging, installation, upgrades, rollback, and OpenCode workspace setup |

## Install on macOS

Download the [Preview 4 universal macOS ZIP](https://github.com/Atomheart-Father/BOXZ-Office/releases/tag/v1.1.0-preview.4) and follow its included `INSTALL.txt`. The prebuilt universal package (Apple silicon & Intel) requires macOS 14+, Python 3.12+, and Node.js 22+; the App is ad-hoc signed and not notarized by Apple.

### Build and install on macOS

Requires **macOS 14+**, full **Xcode**, **Git**, **Node.js 22+**, **Bun**, and **Python 3.12+**.

- **First install or upgrading to a new commit (requires a brand-new, non-existent staging directory)**: `stage_release.py` refuses an existing directory. Check out the `v1.1.0-preview.4` tag and run from the repository root (if re-staging the same commit, pick a fresh directory name such as adding a timestamp):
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
2. **Join with the future manager session**: in a connected host session, run (`kind: "join"` does not require `operation_ref`):
   ```json
   office_request_create({ "kind": "join", "reason": "Open a personal mailbox" })
   ```
   Then run `office_whoami({})` and note the returned personal address (`<manager_box>`). To test agent-to-agent mail, join a second session as well and note its returned address (`<member_box>`).
3. **Register a local workspace**: in the App **Resources** page click **Add workspace**, choose an existing absolute folder with the native picker, and give it a logical name (e.g. `promo`); Boss submissions apply immediately, while other applicants wait for approval under pending approvals. You can also call `office_request_create({ "kind": "workspace", "target": "promo", "reason": "Map the project folder", "operation_ref": "init-promo-workspace-001", "params": { "path": "/absolute/path/to/your/project" } })` for the same approval. Mappings are stored in SQLite (legacy `workspace-map.json` is imported once on upgrade), so no manual `workspace-map.json` editing is needed.
4. **Create the project and manager seat in one request** (omit `target` to appoint the current session; a unique `operation_ref` is required on first call for non-`join` requests):
   ```json
   office_request_create({
     "kind": "holder",
     "position": "promo.lead",
     "reason": "Create the Promotion project and lead it from this session",
     "operation_ref": "init-promo-lead-001",
     "create": {
       "position": {},
       "project": { "name": "Promotion", "owner_ref": "promo.lead", "workspace_refs": ["promo"] }
     }
   })
   ```
5. **Approve in the App**: click the Boss button in the top-right corner, open pending approvals, verify the project/seat/session, and approve.
6. **Complete your first round-trip letter**:
   - Run `office_lookup({})` in the manager session and use the actual returned **project reference** (`<project_ref>`, e.g. `prj-1`) and recipient address (`<member_box>`, or `boss`).
   - Send an **action letter** (`intent: "request"` auto-wakes supported hosts; if you send `intent: "fyi"` instead, it does not wake automatically and the recipient must check mail actively via `office_letter_list`):
     ```json
     office_letter_send({
       "operation_ref": "hello-001",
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
       "operation_ref": "reply-hello-001",
       "reply_to": "<letter_id>",
       "subject": "Re: Project ready",
       "intent": "fyi",
       "body": "Received—ready for the first Work item."
     })
     ```
7. **Create, read, and deliver your first Work**:
   - Create the Work using the actual returned `<project_ref>` (set `reviewer` to another member or single-holder `@position` when review is required) and note the returned `<work_ref>` (e.g. `prj-1/W1`). Pass `relations: []` when the Work has no related items:
     ```json
     office_work_create({
       "project_ref": "<project_ref>",
       "objective": "Draft the initial project overview",
       "assignee": "@promo.lead",
       "reviewer": "none",
       "scope": "promo",
       "relations": [],
       "operation_ref": "promo-w1-001"
     })
     ```
   - **Read the full Work before publishing** (verifies full objective/scope and establishes the concurrency version baseline; list previews do not count):
     ```json
     office_work_get({ "work_ref": "<work_ref>" })
     ```
   - Write `notes.md` inside the mapped workspace and publish using the actual returned `<work_ref>` (omit `expected_version` only after this same session ran `office_work_get`, or pass the `version` it returned):
     ```json
     office_work_publish({
       "work_ref": "<work_ref>",
       "files": ["notes.md"],
       "final": true,
       "note": "Initial overview"
     })
     ```
   - Refresh the **Work** page in the App to inspect the completed delivery and its immutable snapshot.

Continue to the [User Guide](office/tools/USER_GUIDE.en.md) for daily operations, approvals, Resources, App-to-Agent mapping, and troubleshooting; see [MCP Tools & CLI Reference](office/tools/TOOLS_REFERENCE.en.md) for all 41 public tools and copyable workflows; see [Host Integration & Behavior](office/tools/HOSTS.en.md) for the six-host matrix.
