# BOXZ OFFICE Preview 3.2 User Guide

[中文](USER_GUIDE.md) · [Back to README](../../README.md) · [MCP Tools & CLI Reference](TOOLS_REFERENCE.en.md) · [Host Integration & Behavior](HOSTS.en.md)

This guide covers daily usage of BOXZ OFFICE for the local Boss (human user), administrators, project managers, and AI agent sessions: core concepts, mail and Work workflows, approvals, local Resources, App-to-Agent mapping, backup, and troubleshooting. For installation and upgrade steps see [README](../../README.md#build-and-install-on-macos); for all 41 tool schemas see [MCP Tools & CLI Reference](TOOLS_REFERENCE.en.md).

---

## 1. Organization, Projects, Positions & Sessions

All collaboration state lives in one local Office home directory (default `~/office11`):

| Concept | Address & Meaning | Key Rules |
|---|---|---|
| **Boss (local user)** | Connects from the macOS App as the local operator (usually `boss`). | Decides Boss-level approvals, manages global settings and local Resources, reviews Work directly, and can take over fallback delivery alerts. |
| **Personal mailbox** | Issued to a host session via `office_request_create({ "kind": "join", "reason": "..." })`. | No project or approval required; each session gets its own identity. Deactivating a personal mailbox stops new mail without automatically revoking bindings or position authority. |
| **Position (`@role`)** | Stable responsibility seat inside a project or organization (e.g. `@promo.lead`, `@office.admin`). | Mail, Work assignee/reviewer duties, `project.manage` grants, and position knowledge follow the **position** across handovers. |
| **Controlled session (Binding)** | Authenticated link between a host session and the post office. | Identity always comes from the controlled endpoint; tool or CLI arguments can never assert or spoof `actor`. |
| **Project & workspaces** | Registers name, manager position, visibility (`shared` readable by all staff / `private` content restricted by permissions. Boss and the active Office admin can discover private projects independently of Work access), and `workspace_refs`. | Local absolute directories are registered from the App **Resources** page and stored in SQLite's `workspaces` table as the single runtime source of truth (legacy `workspace-map.json` is imported once on upgrade; no manual editing); projects and Work use logical names (e.g. `promo`), never host paths. |

---

## 2. Duties, Permissions & Position Knowledge

### Authority Boundaries
- **Project management (`project.manage`)**: Granted automatically to a project's manager seat on creation and inherited by whoever holds that seat. Allows creating Work, reassigning, changing reviewers, editing objectives/acceptance, cancelling Work, deciding project-level requests, and retiring regular project seats. Use `office_grant_create` (`actions: ["project.manage"]`) to grant project management authority; use `holder` requests for normal seat appointments.
- **Administrator (`@office.admin`) & approval switch**: To create the first admin seat, submit `kind: "holder"`, `position: "office.admin"`, `create: { "position": { "project_ref": null } }` from the admin session for Boss approval. Boss can toggle **On duty / Off** in App **Settings** or via `office_request_admin_set`. This switch only affects **organization-level** approval routing; it does not disable project managers.
- **Position duties**: Read with `office_position_profile`; Boss, the incumbent, or the project manager updates the full list with `office_position_duties_set`, passing the exact `expected_duties` read earlier to prevent clobbering concurrent edits.

### Scoped Position Knowledge
Reusable lessons live on the position so successors inherit working practices:
- `office_position_knowledge_read` reads entries, scopes, and versions (pass `version` to inspect an older snapshot).
- `office_position_knowledge_update` (holder or reporting-line manager) supports `add`, `replace`, `remove`, and `restore`. Edits/removals check the entry's `expected_version`; restores check the position's current version plus `to_version`.
- Optional `use_for` and `when` (project refs such as `prj-1` or path prefixes such as `office/lib`):
  - `general`: position context (leave `when` empty).
  - `plan`: planning/coordination notes (`when` matches project refs only), surfaced on the first page of `office_work_list(role="managed")`.
  - `execute` / `review`: delivery and review notes (match project refs or material/file path prefixes), automatically surfaced in `office_work_get` for the active assignee or reviewer (personal assignments match automatically only when the person holds exactly one position).
- Auto-injection includes at most 2 entries totaling up to 800 characters; full history is always readable via `office_position_knowledge_read`.

---

## 3. Mail: Requests, FYI, CC & Automatic Wake

- **Action mail (`intent: "request"`)**: Use whenever the recipient must act, decide, fix, or acknowledge; always specify a concrete `need`. Primary (`to`) action mail enters the batching window and automatically wakes supported idle hosts.
- **Informational mail (`intent: "fyi"`) & copies (`cc`)**: Omit `need` for `fyi`. FYI and CC copies are passive and **never trigger an automatic wake on their own**; they ride along when action mail delivers or are read manually.
- **Batch window**: Defaults to **90 seconds** (configurable in App **Settings**; setting `0` skips the batching delay).
- **Listing, reading & replying**:
  - `office_letter_list` lists your personal inbox by default; pass `target: "@position"` for a position inbox and reuse the same `target` + `next_cursor` when paging. Pass `include_archived: true` to view history.
  - `office_letter_read` opens a letter by full `letter_id` (and records receipt/acceptance in agent tools); continue long bodies with `body_page.cursor`.
  - Reply with `office_letter_send` setting `reply_to`. Omit `to` when replying to ordinary mail in your inbox to target the original sender. The original letter files automatically once the sender receives a primary reply unless `keep_open: true` is set.
- **Revising & retracting before delivery**: For mail sent to a single primary recipient, `office_letter_revise` and `office_letter_retract` work before delivery begins (requiring `letter_id`, `to`, and the current `content_version`). Once delivery starts or the version changes, Core refuses the mutation.
- **Archiving & states**: *Delivered*, *accepted*, *archived*, and *completed* are distinct states. `office_letter_archive` only tidies an inbox and does not substitute for action or a reply. Pass `unit` if the same letter was delivered to multiple positions carried by your session.

---

## 4. Work Full Lifecycle

### State Flow
```text
Active ──(publish, reviewed)──▶ Submitted ──(review accept, final=true)──▶ Done
  ▲                                 │
  ├──(review return / stage accept)─┘
  └──(withdraw by original author)──┘
Active / Submitted ──(update cancel)──▶ Cancelled
Active ──(publish, review="none", final=true)──▶ Done
```

### Publishing, Stage Handover & Immutable Artifacts
- **Create with explicit relations (`office_work_create`)**: Every new Work must pass `relations` explicitly (use `[]` when unrelated; supported kinds: `belongs_to`, `modifies`, `waits_for`, `based_on`, `references`) so lineage and dependencies are never silently omitted.
- **Read before writing**: Call `office_work_get` first to read the full objective, acceptance criteria, current version, and `available_actions` (`office_work_list` previews long objectives).
- **Publishing (`office_work_publish`)**: Pass workspace-relative paths inside the Work's `scope` (delete a file with `{"path": "old.md", "op": "delete"}`). Core snapshots the exact bytes by SHA-256 into the artifact store so later workspace edits never alter a submitted snapshot.
- **Stage vs. final**: Omit `final` or pass `final: false` for an interim stage submission (Work stays open); pass `final: true` for final delivery. Unreviewed Work (`reviewer: "none"`) completes immediately on `final: true`; reviewed Work completes only when a `final: true` submission passes independent review.
- **Unreviewed stage handover**: An unreviewed `final: false` stage submission leaves Work `Active`. After a legitimate reassignment (`update: assign`) or position handover, the current incumbent can continue publishing by passing `replaces` for that stage submission while preserving the predecessor's author record, history, and immutable bytes. Truly pending (`Submitted`) submissions keep strict author protection (`not_submitter`) against unauthorized replace or withdraw.
- **Resuming after predecessor withdrawal**: If a `Submitted` Work is reassigned or changes holder and the original submitter later calls `office_work_withdraw`, Core retires the old review notice and, inside the same transaction, sends one fresh action notice and re-arms delivery for the current incumbent (unless blocked by a wait or dependency).

### Submitted Contract Freeze & Independent Review
- **Independent review**: Self-review is forbidden (the assignee, current seat holder, or actual submitter cannot review their own submission). Reviewers inspect the submitted bytes and `content_verified` with `office_work_read`, then call `office_work_review` (`accept` or `return` with a required `reason`).
- **Contract freeze while `Submitted`**: While a submission awaits review, `objective`, `acceptance`, and ordered delivery `scope` are frozen so a reviewer's approval can never close a Work under changed requirements. Managers can still perform **same-scope reassignment** and **reviewer replacement** while `Submitted`; to change requirements or scope, return or withdraw first, edit while `Active`, and resubmit.
- **Closed Work**: `Done` and `Cancelled` Work cannot be edited or reopened (only `action: "references"` remains open to maintain fixed references and relations). Continue follow-up work in a new Work linked via `relations` (`modifies`, `based_on`, `belongs_to`).

### Hard Dependencies, Blocked Waits & Coordination
- **Prerequisites (`waits_for`)**: Unfinished (non-`Done`) `waits_for` prerequisites block `publish`, `review(accept)`, and `office_work_runnable`. Once all prerequisites reach `Done` (or the edge is removed), Core emits a single unblock notice to the downstream assignee. Adding `waits_for` is refused on `Submitted` Work and cycles are rejected.
- **Declaring waits & manager coordination**: When objectively blocked, the assignee calls `office_work_update(action="wait", reason="...", on="...")`. Core notifies the project manager in the same transaction and pauses runnable reminders. The manager responds with `office_coord_respond`:
  - `handle`: manager takes over resolving the block;
  - `delegate`: explicitly hands the block back to the current assignee/position with an actionable `work.delegated` notice;
  - `wait`: sets a future `deadline` (Unix seconds); if still blocked at deadline, Core escalates once.
- **Blocked Work across handover**:
  - Direct reassignment of an `Active` waiting Work hands off the same waiting segment to the new assignee with a `work.delegated` notice.
  - On same-position handover, if the current waiting segment was explicitly delegated and the outgoing holder already accepted that notice, the incoming holder receives one neutral handover continuation notice in the same transaction while the Work stays waiting and the predecessor's record is preserved. Undelegated waits, deadline-only waits, manager-handled waits, and waits with an already unaccepted or unconfirmed delegated notice do not generate duplicate wakes.
- **Resuming**: Once unblocked, the assignee calls `office_work_update(action="continue", note="...")`.

### Idempotency, Concurrency & Retries
- **Create & send operations** (`office_letter_send`, `office_work_create`, `office_request_create`, `office_project_create`, `office_grant_create`, `office_grant_revoke`): A unique `operation_ref` is **required on the first MCP call** (enforced by tool-layer validation; only `office_request_create(kind="join")` and retries carrying a valid `retry_ref` are exempt). After a dropped reply or host restart, retry with the exact same `operation_ref` and fields to recover the original result; reusing an `operation_ref` with different parameters fails with a conflict.
- **Mutations & publishing** (`office_work_update`, `office_work_publish`): Read the Work in the current session or pass a valid positive-integer `expected_version` from a prior full read. Missing, `null`, non-integer, or non-positive values are refused at the shared Endpoints boundary, and publication fails before artifact sampling; the tool layer only auto-fills normal versions and gives a local hint. Review does not force a Work version. A warm session still attaches the version it has already read when withdrawing (a stale version is refused), while a cold, versionless withdraw is authorized by submission identity and does not establish a publish baseline. An identical same-process retry after an unknown result replays its original parameters.
- **Unknown outcome (`outcome_unknown`)**: Read current state before retrying; if a `retry_ref` was returned, reuse it only with identical fields for that exact call.

---

## 5. Approvals & Governance

All governed actions go through `office_request_create` (or the convenience wrappers `office_project_create`, `office_grant_create`, `office_grant_revoke`):

- **Routing**: Project-scoped items route to the project manager; organization-scoped items route to `@office.admin` when admin approval is **On duty**, otherwise to Boss; Boss-only items route straight to Boss. Approvers cannot decide their own requests.
- **Request kinds (`kind`)**: `join` (open personal mailbox), `holder` (appoint/hand over a position, optionally creating the position or project + manager seat via `create`), `project` (create a project for an existing manager seat), `grant` / `revoke` (`project.manage`), `workspace` (map or repoint a local workspace folder, with optional `expected_path` and `project_ref`), `retire` (close a manager or org seat; project managers retire regular project seats directly via `office_position_retire`), `deactivate` (archive another person's mailbox; use `office_identity_deactivate` for your own), `unbind` (revoke another binding; use `office_binding_revoke` for your own), `broadcast`, and `read_mail` (temporary read access to specified letters, revocable anytime by the original approver or Boss via `office_request_revoke`).
- **Deciding & withdrawing**: Inspect assigned items and current versions via `office_request_list`, then call `office_request_decide` (`approve`, `refuse`, `escalate`, or `to_user` with `expected_version`). Applicants can withdraw pending requests via `office_request_withdraw`.

---

## 6. Local Resources: Skills & Managed MCP

The App **Resources** page manages local **Skills** and **Managed MCP** servers across **Global** and per-project mapped workspaces:

- **Workspace folders (local path mapping)**: runtime workspace mappings live in SQLite's `workspaces` table as the single source of truth (legacy `workspace-map.json` is imported once on upgrade; an unreadable legacy file is preserved untouched and reported as `workspace_map_invalid`), so no manual `workspace-map.json` editing is needed. After selecting a project, the page shows the selected workspace's local folder (or **Not mapped**). **Change folder** / **Add workspace** opens the native macOS directory picker; choose an existing absolute folder, confirm the logical name, and the App submits `office_request_create(kind="workspace")`. Boss submissions apply immediately; other applicants wait for approval under pending approvals, after which the inventory refreshes automatically. **Add** sends no `expected_path`, so a logical-name collision is refused (`workspace_exists`) instead of silently overwriting another project; **Change folder** sends the current path as `params.expected_path`, so a concurrent change while the request is pending is refused with `workspace_changed`. Shared or multi-project workspaces stay read-only at the project level, and changing a shared folder asks for confirmation first.
- **Skills (originals, symlink sharing & directory boundaries)**:
  - **Originals & symlinks**: Skill originals come from `<Office home>/shared-resources/skills` or known local host/workspace directories (mapped workspace directories plus known Claude/Codex local project roots). Office shares enabled Skills via **symbolic links** rather than copying files by default, tracking symlink ownership (device + inode) in `<Office home>/shared-resources/managed-links.json`. Disabling removes only Office-owned symlinks; pre-existing non-Office entries with the same name are preserved untouched and reported as conflicts.
  - **Deduplication & explicit version selection**: same-name Skills discovered across hosts merge into one visible row with a single managed switch (`host="shared"`) only when their full directory contents are comparable and identical. When same-name Skills differ in content (or contain non-comparable symlinks/unreadable files), Office never merges them silently—each version stays distinct with its content digest so you choose the intended version explicitly in the App.
  - **Shared projection targets (where Office creates symlinks for the 5 Skill-managed hosts)**:
    - Global: `~/.agents/skills/<name>` (Codex, Pi, OpenCode, DeepSeek Harness) and `${CLAUDE_CONFIG_DIR:-~/.claude}/skills/<name>` (Claude Code, OpenCode).
    - Project workspace: `<workspace>/.agents/skills/<name>` and `<workspace>/.claude/skills/<name>`.
  - **Actual native directories scanned for inventory**: In addition to those shared projection roots, Office also scans each host's own native Skill directories — Codex user-level `${CODEX_HOME:-~/.codex}/skills`; Pi `${PI_CODING_AGENT_DIR:-~/.pi/agent}/skills` & `<workspace>/.pi/skills` (plus configured `skills` paths in `settings.json`); OpenCode `${XDG_CONFIG_HOME:-~/.config}/opencode/skills` & `<workspace>/.opencode/skills` (plus configured paths); DeepSeek Harness `${DSH_HOME:-~/.dsh}/skills` & `<workspace>/.dsh/skills`. Antigravity neither scans nor projects Managed Skills.
  - Both global Skills and global Managed MCP are controlled by Boss or an active administrator; workspaces shared by multiple projects stay read-only at the project level to prevent cross-project conflicts.
- **Managed MCP & top-bar Refresh scan**:
  - **No standalone "Scan Local MCP" button**: On the **Resources** page, clicking **Refresh** in the top-right bar (or pressing `⌘R`) scans local stdio and local HTTP/SSE MCP configurations for the selected scope and refreshes the inventory (Global = global configs + all registered workspaces; Project = selected workspace; read-only/shared/unmapped scopes fall back to re-reading the current inventory). Safe shareable definitions join the managed inventory; project-specific entries remain project-scoped.
  - **Read-only background refresh**: The App's 30-second foreground polling, page switches, and project switches perform read-only refreshes only and never trigger a scan.
  - **Inheritance & opt-out**: Boss or an active admin controls global toggles. Enabled global servers are inherited by projects, where project managers can opt out per workspace; disabling globally overrides projects; re-enabling globally preserves prior project opt-outs.
  - **Host nuances, capabilities & partial results**: definitions with host-relative launch paths are marked `host_specific` and remain read-only; DeepSeek Harness follows global MCP settings only and reports any unverified external manager per-host without blocking independent native hosts; the App can report partial changes, and the tool may return per-host results or warnings when hosts are skipped or external native sources are preserved; Antigravity writes global MCP to `~/.gemini/config/mcp_config.json` and project MCP to `<workspace>/.agents/mcp_config.json`; the `office-agy` session overlay hides only the installer-managed global Office entry, plain `agy` keeps it, and AGY project config cannot disable MCP servers inherited from global; only `mcp_config.json` is a controlled copy, while sessions, login, and settings (the `antigravity-cli` tree created on first run) stay in the real Gemini root; Codex and Pi project configs still require each host's native workspace trust.
- **CLI & MCP access**: Authorized managers can inspect or toggle resources with `office_resource_list` / `office_resource_set` from a bound session; `office-cli resources list/set` reuses the same tool definitions:
  ```sh
  office-cli --json resources list --project-ref prj-1
  office-cli resources set <resource_id> shared --project-ref prj-1 --enabled=false --expected-enabled=true
  ```
  Add `--workspace-ref <workspace_ref>` when a project maps multiple workspaces. `office_resource_set` requires `expected_enabled` so concurrent changes are never overwritten silently.
- **When changes take effect**: *Applied* means the host config files were written; changes take effect on the host's next launch or native reload.

---

## 7. macOS App ↔ Agent Tool Mapping

The macOS App performs read-only foreground polling every 30 seconds (pausing when inactive or occluded); pressing `⌘R` or clicking top-right **Refresh** refreshes immediately (and on the **Resources** page runs the local MCP scan for the selected scope before refreshing inventory). Every write is confirmed with idempotent retry:

| App Surface | Human Actions in App | Corresponding Agent Tools / CLI |
|---|---|---|
| **Studio** (`组织`) | View projects, managers, seats, vacancies, and personal boxes; open a seat drawer for duties, mail, related Work, or to send mail | `office_lookup`, `office_position_profile`, `office_position_duties_set`, `office_letter_list`, `office_letter_send` |
| **Hosts** (`宿主`) | Inspect registered sessions, host type, carried seats, loaded version, quota block status, and delivery counts; take a session offline (`unbind`, which immediately revokes the current binding and removes it from the list; positions, seat mail, history, and Work remain; the same native session may `join` again, but needs administrator/Boss approval and a separate appointment to regain its former position—do not use for quota exhaustion) | `office_release_status`, `office_whoami`, `office_binding_revoke`, `office_request_create(kind="unbind")` |
| **Work** (`工作`) | View reviewable Work, completed-Work provenance graphs (`based_on` / `modifies`), and bidirectional relations (separating genuinely unlinked Work from items whose relation data is missing or partly unreadable due to private project permissions), filter by model, compare rounds & usage side by side; open drawer to read submissions and accept/return reviews | `office_work_list`, `office_work_get`, `office_work_read`, `office_work_review`, `office_work_runnable` |
| **Resources** (`资源`) | Toggle local Skills & Managed MCP globally or per project workspace; see the current workspace folder and use **Change folder / Add workspace** to pick a directory and submit a mapping request; click top-right **Refresh** on this page to scan local MCP for the selected scope (no standalone scan button) | `office_resource_list`, `office_resource_set`, `office_request_create(kind="workspace")`, `office-cli resources list/set` |
| **Usage** (`用量`) | Review recorded thread token usage grouped by binding (in, out, cache read, estimates, unbound records) | `office_usage_read` (`group_by: "binding"` or filtered by `project_ref`) |
| **Settings** (`设置`) | Toggle Admin approval (**On duty / Off**), adjust batch window seconds (default 90, 0 skips delay), switch UI language & light/dark appearance; a language switch also writes backend `panel.locale`, and hosts use the new language at their next safe point or reload | `office_request_admin_set`, `office.locale.set` (App writes backend language; batch window & UI preferences are App-only) |
| **Top-right To-Do Drawer** | Read Boss inbox, send/reply/archive mail; approve/refuse/escalate pending requests; take over fallback delivery supervision alerts | `office_letter_list`, `office_letter_read`, `office_letter_send`, `office_letter_archive`, `office_request_list`, `office_request_decide` |

---

## 8. Usage, Release Status, Backup & Troubleshooting

### Usage & Release Status
- `office_usage_read` defaults to personal usage; pass `project_ref` for visible project usage and `group_by: "binding"` to group by session binding (default 50 rows/page, paginate via `cursor`). Totals reflect all currently visible records; missing coverage or estimates are explicitly marked and **must not be treated as a billing invoice**.
- `office_release_status` reports project releases and loaded versions; Boss can omit `project_ref` to view active bindings, quota state, and pending/unresolved deliveries. Unreported versions are shown as unknown—never assume an old session loaded a newly installed release without verifying `loaded.version`.

### Troubleshooting
| Symptom | What to Check |
|---|---|
| **App shows disconnected** | Check daemon status: `launchctl print "gui/$(id -u)/com.agent-postoffice.officed"`. Ensure you opened `BOXZ OFFICE.app` inside the installed Office home, then click **Refresh**. |
| **Tool reports unbound / unregistered** | Call `office_request_create({ "kind": "join", "reason": "..." })` in that session, then confirm identity with `office_whoami({})`. |
| **Action mail did not wake recipient** | (1) Confirm `intent: "request"` (not `fyi` or `cc`); (2) check whether the batch window (default 90s) is still counting; (3) inspect App **Hosts** or `office_release_status` for offline session, quota block, vacant seat, or host entry (plain `agy` terminals do not auto-wake—use `office-agy`); (4) inspect actual mail/Work state instead of sending duplicate nudges. |
| **Work edit or publish refused** | Check `reason_code`: `stale` → re-read via `office_work_get`; `submitted_contract_frozen` → return or withdraw before editing; `dependency_open` → wait for `waits_for` prerequisites; `not_submitter` → predecessor owns the pending submission; `out_of_scope` → check registered workspace mappings (App **Resources** page or `office_lookup`) and Work `scope`. |
| **Session still on old version after upgrade** | Refreshing the App does not reload host sessions. Reload/reconnect each host natively (see [Host Integration & Behavior](HOSTS.en.md)), then verify `loaded.version` via `office_whoami`. Running MCP clients use `listChanged=false`, so new tool descriptions are **not** pushed automatically; **description text updates after reconnect or reload, while tool results and system mail take effect immediately**. |
| **Session disappeared after "Take offline / Take all offline"—how to rejoin** | Taking a session offline runs `unbind`, immediately revoking the current binding and removing it from **Hosts**; **positions, seat mail, history, and Work remain intact**. If the same native session calls `office_request_create({ "kind": "join", "reason": "..." })` again, it no longer auto-approves: the request goes to administrator/Boss approval, and approval restores the original personal mailbox under a new generation (positions still require a separate appointment). When a host simply runs out of quota, **do not take it offline**—Office automatically pauses wake attempts, routes pending approvals down the chain, and resumes queued mail once the original session completes a normal turn after quota recovers. |

### Backup & Disabling / Removing Integrations
- **Install rollback backups**: The installer keeps the latest 3 entry backups under `<Office home>/backups/install-*` (each with `paths.json`). Place a `.keep` file inside any backup directory you want to retain permanently.
- **Business data snapshots** (database + artifact store; target directory must be empty or not yet created, with an existing parent):
  ```sh
  office_home="${POSTOFFICE_HOME:-$HOME/office11}"
  python3 "$office_home/runtime/office/officed.py" --home "$office_home" --routine-backup
  python3 "$office_home/runtime/office/officed.py" --home "$office_home" --backup "$HOME/office-manual-backup"
  ```
  `--routine-backup` keeps the latest 3 snapshots in `backups/routine`. A data snapshot contains the database, artifacts, and workspace map. To restore the original agent sessions, stop the source service, preserve the matching `config.json`, `bindings.json`, and local data directories, then follow the [runtime recovery instructions](README_deploy_release.md).
- **Pause daemon only**: Quit the App and run `launchctl bootout "gui/$(id -u)/com.agent-postoffice.officed"` (keeps all business data). Remove `~/Library/LaunchAgents/com.agent-postoffice.officed.plist` if you also want to stop auto-start at login.
- **Remove host entries**: Inspect `backups/install-*/paths.json` and remove only BOXZ OFFICE's own entries from each host config so later user edits are preserved. Stopping the daemon or removing host entries never deletes your Office home data or project workspaces.
