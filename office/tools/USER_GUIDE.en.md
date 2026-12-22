# BOXZ OFFICE User Guide

[中文](USER_GUIDE.md) · [Back to README](../../README.md) · [MCP Tools & CLI Reference](TOOLS_REFERENCE.en.md) · [Host Integration & Behavior](HOSTS.en.md)

This guide covers daily usage of BOXZ OFFICE for the local Boss (human user), administrators, project managers, and AI agent sessions: core concepts, mail and Work workflows, approvals, local Resources, App-to-Agent mapping, backup, and troubleshooting. For installation and upgrade steps see [README](../../README.md#download-and-install); for every tool see [MCP Tools & CLI Reference](TOOLS_REFERENCE.en.md).

---

## 1. Organization, Projects, Positions & Sessions

All collaboration state lives in one local Office home directory (default `~/office11`):

| Concept | Address & Meaning | Key Rules |
|---|---|---|
| **Boss (local user)** | Connects from the macOS App as the local operator (usually `boss`). | Decides Boss-level approvals, manages global settings and local Resources, reviews Work directly, and can take over fallback delivery alerts. |
| **Personal mailbox** | Issued to a host session via `office_request_create({ "kind": "join", "reason": "..." })`. | No project or approval required; each session gets its own identity. Deactivating a personal mailbox stops new mail without automatically revoking bindings or position authority. |
| **Position (`@role`)** | Stable responsibility seat inside a project or organization (e.g. `@promo.lead`, `@office.admin`). | Mail, Work assignee/reviewer duties, project management, and position knowledge follow the **position** across handovers. |
| **Controlled session (Binding)** | Authenticated link between a host session and the post office. | Identity always comes from the controlled endpoint; tool or CLI arguments can never assert or spoof `actor`. |
| **Project & workspaces** | Registers name, manager position, visibility (`shared` readable by all staff / `private` restricted to participants and managers), and `workspace_refs`. | Local absolute directories are registered from the App **Resources** page (stored in SQLite; legacy `workspace-map.json` is imported once on upgrade with no manual editing); projects and Work use logical names (e.g. `promo`), never host paths. |

---

## 2. Duties, Permissions & Position Knowledge

### Authority Boundaries
- **Project managers**: The seat named when a project is created is its manager seat, and whoever holds it manages the project. Managing means creating Work, reassigning, changing reviewers, editing objectives/acceptance, cancelling Work, deciding project-level requests, and retiring regular project seats. A project can have several manager seats: create one with `create: { "position": { "project_ref": "prj-2", "manager": true } }` in the holder request, or turn an existing seat into one with `kind="manager"` (`params: { "manager": false }` turns it back). An administrator or Boss approves either.
- **Administrator (`@office.admin`) & approval switch**: To create the first admin seat, submit `kind: "holder"`, `position: "office.admin"`, `create: { "position": { "project_ref": null } }` from the admin session for Boss approval. Boss can toggle **On duty / Off** in App **Settings**. This switch only affects **organization-level** approval routing; it does not disable project managers.
- **Position duties**: Read with `office_position_profile`; Boss, the incumbent, or the project manager updates the full list with `office_position_update(action="duties")`, passing the exact `expected_duties` read earlier to prevent clobbering concurrent edits.

### Scoped Position Knowledge
Reusable lessons live on the position so successors inherit working practices:
- `office_position_knowledge_read` reads entries, scopes, and versions (pass `version` to inspect an older snapshot).
- `office_position_knowledge_update` (holder or reporting-line manager) supports `add`, `replace`, `remove`, and `restore`. Edits/removals check the entry's `expected_version`; restores check the position's current version plus `to_version`.
- Optional `use_for` and `when` (project refs such as `prj-1` or path prefixes such as `office/lib`):
  - `general`: position context (leave `when` empty).
  - `plan`: planning/coordination notes (`when` matches project refs only), surfaced on the first page of `office_work_list(role="managed")` or when a manager opens Planned Work.
  - `execute` / `review`: delivery and review notes (match project refs or material/file path prefixes), automatically surfaced in `office_work_get` for the active assignee or reviewer (personal assignments match automatically only when the person holds exactly one position). Execution notes also match the visible delivered input paths. Open the underlying files as needed.
- Auto-injection includes at most 2 entries totaling up to 800 characters; full history is always readable via `office_position_knowledge_read`. These reads surface knowledge without sending a reminder.

---

## 3. Mail: Requests, FYI, CC & Automatic Wake

- **A new letter takes one choice, `intent`**, which alone decides whether the recipient is woken and whether a reply is owed. **A reply can leave it out**: it wakes the recipient if it is the answer they asked for, and otherwise does not:
  - `fyi`: wakes nobody; read whenever. Copies (`cc`) are not woken either.
  - `notify`: wakes the recipient to read; done once read, no reply owed.
  - `request`: wakes the recipient, who must act or answer; `need` may state the action in one line and is optional.
- Primary (`to`) `notify` and `request` letters enter the automatic batch queue and wake the session on hosts with automatic wake; `fyi` and copies ride along with the next batch or are read on demand.
- **Batch window**: Defaults to **90 seconds** (configurable in App **Settings**; setting `0` skips the batching delay).
- **Listing, reading & replying**:
  - `office_letter_list` lists your personal inbox by default; pass `target: "@position"` for a position inbox and reuse the same `target` + `next_cursor` when paging. Pass `include_archived: true` to view history.
  - `office_letter_read` opens a letter by full `letter_id` (and records receipt/acceptance in agent tools); continue long bodies with `body_page.cursor`.
  - Reply with `office_letter_send` setting `reply_to`. Omit `to` when replying to ordinary mail in your inbox to target the original sender. The original letter files automatically once the sender receives a primary reply unless `keep_open: true` is set.
- **Revising & retracting before delivery**: For mail sent to a single primary recipient, use `office_letter_revise` before delivery begins, with `retract: true` to take it back (requiring `letter_id`, `to`, and the current `content_version`). Once delivery starts or the version changes, Core refuses the mutation.
- **Automatic filing**: once a minute Office files letters that were received and are settled, in every inbox but the Boss's own; they still open by ID.
- **Archiving & states**: *Delivered*, *accepted*, *archived*, and *completed* are distinct states. `office_letter_archive` only tidies an inbox and does not substitute for action or a reply. Pass `unit` if the same letter was delivered to multiple positions carried by your session.

---

## 4. Work Full Lifecycle

### Plan, Start & Deliver

- **To-do list.** Work is the to-do list a manager shares with the user. Each thing the user wants becomes one big Work through `office_work_create(objective, parent_work_ref="new")`, titled in their words. Testing, reviewing, installing or fixing it is a small Work under it, set with `parent_work_ref`, whoever does it.
- **Plan and start.** A project manager can give future work its own number with `office_work_create(planned: true)` and record the goal and materials. Planned Work has no dispatch, active count, or idle reminder. The assignee or manager can start it with `office_work_update(action: "start")` or from the Work drawer in the app. For work that should begin immediately, create it directly as active.
- **Delegate as the need comes up.** The project manager owns design, judgment, and integration. A standing assistant handles support work that benefits from experience in the position, such as parallel research, distilling evidence, running checks, and organizing materials. When a portion can be delivered independently, assign a small Work with the main Work as its `parent_work_ref`. Lead with decision-relevant findings, exceptions that could change the decision, and exact source references. The lead can inspect the evidence when needed.
- **Temporary workers.** Choose the default host, model and thinking level in Settings → Temporary worker. Office supports Codex, Claude Code, OpenCode, Pi, DeepSeek Harness and Antigravity CLI. Temporary workers use each host's existing login and setup on this Mac. Pi, OpenCode and DeepSeek Harness use `provider/model`; Codex takes a model name, or `provider/model` for another provider. Project managers use `office_work_create(parent_work_ref: ..., assignee: "temporary")` to create and launch a Work in one call. Pi and Claude Code workers can search the web (Pi via Exa `mcp.exa.ai`), Codex CLI has network access, and workers can use your installed skills. To hand over an existing Work, use `office_work_update(action: "assign", assignee: "temporary")`; it starts at once. If the default host is out of quota, `assignee: "temporary codex"` uses another one. You can add a model and thinking level, such as `temporary codex gpt-5.5 high`; without a model, the host uses its own. If the model lacks that level, the nearest one is used. With Settings on Off, nobody can send one out. The Work shows Temporary worker (with host and model) as the assignee and retains the result and input, output, and cache usage; Claude temporary workers wait for subagents to finish and record usage per actual model. The worker receives referenced upstream results at their exact completed submissions. A silent or failing host leaves a stopped status and its error text on the Work, and the temporary session is cleared at the end of the run (Antigravity leaves a conversation in its own history). An optional independent reviewer still receives the final submission. Each run puts attachments in its own directory and can edit the Work's project folder directly; other files on the Mac are write-protected. A check pinned to a Git revision only reads that revision. Managers see a short receipt preview on the parent Work. The manager takes over on the original Work after a return.
- **Recurring Work.** Create one on the Work page, or pass `recurrence` to `office_work_create`. When due, Office wakes the standing assistant's session or launches the configured temporary worker. A standing assistant publishes with the letter's `cycle`; a text-only result needs just a `note`.
- **Recurring digests.** The selected manager gets one wake on the scheduled date or after the configured number of completed runs. The digest includes short results and exact evidence links and needs no reply. Mark an issue requiring immediate attention with `issue: true`. Open **Paused and ended** on the Work page to see recurring Work that is paused or has ended.
- **Use the outcome.** Send a `request` for a short question. Use Work when a deliverable needs a record and an owner. When a big Work uses the result of another, link them with `based_on`; use `action: "wait"` only when the next step cannot proceed. Readable input relations point to completed submissions so you can open an exact version by submission and file reference.
- **Read and save.** Use `office_work_get` before editing or publishing to read the contract, current version, and available actions. In `office_work_publish`, pass paths relative to the Work's `scope` in `files`; to record a deletion use `{"path": "old.md", "op": "delete"}`; for text-only delivery pass `files: []` and put the result in `note`. Omit `final` or pass `false` to save a snapshot without changing the Work state, requesting review, or clearing a wait. Each version is stored by SHA-256 and can be read by its original submission reference.
- **Verify and deliver.** Assignees verify their own work, then deliver with `final: true`. Omitting the reviewer or setting `reviewer: "none"` completes it directly without sending an acceptance notice. Name a human or agent reviewer when a specific result needs independent sign-off; when a reviewer accepts a final submission (`Done`), Office notifies the assignee (`work.accepted`, skipped if a temporary worker's delivery letter already notified its manager). Review does not carry over from a parent Work to its children, and reading or adopting an outcome does not trigger review. Use a `request` for a decision needed midstream, and the wait workflow below for actual blockers. Choose review by the outcome’s risk or required sign-off before final delivery. On re-review, start with the returned issues and new changes. Return only issues that block delivery.
- **Hand over and resolve existing reviews.** New incumbents can carry on saving and delivering in the same Work with preceding authors, versions and bytes intact. Interim submissions already awaiting review at upgrade can still be reviewed. Pending submissions keep author protection. If the original author withdraws after reassignment, the old review notice expires and the current assignee is notified once if ready to resume.

### Submitted Contract Freeze & Independent Review
- **Independent review**: Self-review is forbidden (the assignee, current seat holder, or actual submitter cannot review their own submission). Reviewers inspect the submitted bytes and `content_verified` with `office_work_read`, then call `office_work_review` (`accept` or `return` with a required `reason`).
- **Contract freeze while `Submitted`**: While a submission awaits review, `objective`, `acceptance`, and ordered delivery `scope` are frozen so a reviewer's approval can never close a Work under changed requirements. Managers can still perform **same-scope reassignment** and **reviewer replacement** while `Submitted`; to change requirements or scope, return or withdraw first, edit while `Active`, and resubmit.
- **Closed Work**: materials and links (`action: "references"`) and the big Work it is under (`action: "edit"` with `parent_work_ref`) can still change; nothing else does, and it is not reopened. Create each follow-up step as a small Work under it. A new thing is a big Work of its own, linked via `relations` (`modifies`, `based_on`).

### Waits & Coordination
- **Waiting for an assistant**: If the next step needs the assistant's result, use `office_work_update(action: "wait", on: "<assistant Work ID>")` on the main Work. Read the main Work once to use any result already available, or end the turn while it is pending. Office wakes its assignee when all prerequisites finish. If a temporary run in the same project fails, the waiting assignee receives one exception notice and can retry, take over, or stop waiting with `action: "continue"`.
- **Waiting for other Work**: `on` starts with one or more Work IDs. Until all of them are `Done`, the Work is not listed as actionable; delivering it (with no review) or accepting it ends those waits, and `stopped_waiting` in the receipt names them. Once they are done the wait ends by itself and Office tells the assignee once if the Work has started. The assignee or a project manager can set it, on Planned Work too. `Submitted` Work cannot wait, and two Works cannot wait for each other.
- **Declaring waits & manager coordination**: When objectively blocked, the assignee calls `office_work_update(action="wait", note="...", on="...")`. In the same transaction, Office notifies one manager and pauses runnable reminders: the manager who assigned the Work first, then the one who reviews it, then the project's other managers. If the project has no manager, the administrator or the Boss steps in. Whoever is notified responds with `office_coord_respond`:
  - `continue`: hands it back to the current assignee/position with an actionable `work.delegated` notice;
  - `pause`: the Work keeps waiting while the manager sorts it out; with a future `deadline` (Unix seconds), a reminder comes once if it is still blocked then.
  - The older `handle` / `delegate` / `wait` still work: `pause` without a time, `continue`, and `pause` with a time.
- **Blocked Work across handover**:
  - Direct reassignment of an `Active` waiting Work hands off the same waiting segment to the new assignee with a `work.delegated` notice.
  - On same-position handover, if the current waiting segment was explicitly delegated and the outgoing holder already accepted that notice, the incoming holder receives one neutral handover continuation notice in the same transaction while the Work stays waiting and the predecessor's record is preserved. Undelegated waits, deadline-only waits, manager-handled waits, and waits with an already unaccepted or unconfirmed delegated notice do not generate duplicate wakes.
- **Resuming**: When nothing is awaited any more, the assignee calls `office_work_update(action="continue", note="...")`, whether it waited for a person, a material or another Work. A project manager can also end a wait for another Work.

### Idempotency, Concurrency & Retries
- **Creating Work, sending mail and filing requests** accept an `operation_ref` of your choice. If the answer was lost, repeat the call with the same ID and fields: you get the first result and nothing happens twice.
- **Changing and delivering Work**: read it once in the session with `office_work_get`; later calls carry that version, or pass `expected_version` yourself. If it changed meanwhile the call is refused: read again.
- **Unknown outcome (`outcome_unknown`)**: Read current state before retrying.

### Who hears when a session stops, fails or runs out of quota

Office follows one line everywhere: whoever assigned the Work, then the project's other managers, and finally the Boss. The administrator approves requests and is in the line only for those; what has happened to a session, its mail or its Work goes from the managers straight to the Boss. It tells one person at a time. People who are absent, paused or out of quota are skipped, and a session never receives the notice about itself. A manager's own trouble goes straight to the Boss, not to another manager.

- **A session runs out of quota**: one letter goes to the first person on that line, whether or not the session has Work in hand. The session is no longer woken. Its mail is kept and arrives together once it recovers—either automatically after completing a turn or immediately when you click **Resume mail** on the App **Hosts** page. If it has no Work, Office goes by its project or whoever it reports to.
- **A turn fails or is interrupted**: one letter as well, if the session still has Work it can do. A failed turn is also reported when requests still wait for its reply or approval.
- **A command shows no activity for about half an hour**: one letter, along the same line. Office never ends the command for you.
- **A session has been idle for 15 minutes with Work it can still do, and has neither written to its manager nor delivered**: one letter as well. If it works again and then stops again, you get one more notice; an earlier one nobody has read is used again, with its list brought up to date.
- **These four are one kind of letter**: it follows the same line (a manager, then the Boss), lists the Work the session can do now (not what is waiting), and whoever gets it decides with `office_coord_respond`: `continue` wakes it to carry on, `pause` puts that Work on hold. One answer settles it, with every copy passed on from your mailbox; a manager of another project decides for the Work there.
- **A letter has not been picked up for 20 minutes**: the next person up is told. Office's own letters that only need a look, such as an accepted delivery or an approved request, are not chased.

---

## 5. Approvals & Governance

All governed actions go through `office_request_create`; what you may already do takes effect at once:

- **Routing**: One person decides each request, along project manager → administrator → Boss. Project requests start with the project manager, organization requests with the administrator, and Boss-only ones go straight to Boss. A tier that is vacant, out of quota, switched off, unreachable for 20 minutes or the applicant is skipped; an approver who is unsure uses `escalate` for the next tier. Approvers cannot decide their own requests. Joining an existing project and creating a new one are two requests.
- **Request kinds (`kind`)**: `join` (open personal mailbox), `holder` (appoint/hand over a position, optionally creating the position or project + manager seat via `create`), `project` (create a project for an existing manager seat), `project_archive` (archive or restore a project), `manager` (make an existing seat a manager seat, or undo it), `retire` (close a seat; a project manager closes a regular project seat at once), `deactivate` (archive a personal mailbox; your own at once), `unbind` (release a session; your own at once), `pause` / `resume` (hold a session's mail or let it through; your own, or an administrator's, at once), `workspace` (register, repoint, or remove a workspace), `broadcast`, and `read_mail` (temporary read access to specified letters, revocable anytime by the original approver or Boss).
- **Deciding & withdrawing**: Inspect assigned items and current versions via `office_request_list`, then call `office_request_decide` (`approve`, `refuse`, or `escalate` to the next tier, with `expected_version`). Applicants can withdraw pending requests with `decision: "withdraw"`.

---

## 6. Local Resources: Skills & Managed MCP

The App **Resources** page manages local **Skills** and **Managed MCP** servers across **Global** and per-project mapped workspaces:

- **Where to add a workspace**:
  - **On a project's page**: attaches the folder to that project. Members can deliver Work there, Office scans its MCP servers and Skills, and the project manager can set switches for it. This is the one you normally want.
  - **On the Global page**: only registers a name for the folder, so that a new project can use it; a new project must name a registered folder. Until a project uses it, the folder is not scanned and cannot receive Work. To use it in an existing project, add it again on that project's page with the same folder and name.
  - **Who can register one globally**: the Boss's request applies at once. An administrator can approve other people's requests, but not their own; another administrator or the Boss decides those.
- **Workspace folders (local path mapping)**: after selecting a project, the page shows the selected workspace's local folder (or **No folder yet**). **Change folder** / **Add workspace** opens the native macOS directory picker; choose an existing absolute folder, confirm the logical name, and the App submits `office_request_create(kind="workspace")`. Submissions by the Boss or the project's manager apply immediately; anyone else's go to the project's manager first. If the folder or name also concerns another project, an administrator or the Boss decides. No manual `workspace-map.json` editing is needed. **Add** sends no `expected_path`, so a logical-name collision is refused instead of silently overwriting another project; **Change folder** sends the current path as `params.expected_path`, so a concurrent change while the request is pending is refused with `workspace_changed`. **Remove** only takes the workspace out of this project: files stay, and past deliveries remain readable. A project keeps at least one workspace, and removal is refused, naming the Work, while unfinished Work can only deliver there. A workspace whose folder is gone is listed separately so you can repoint or remove it. Shared or multi-project workspaces stay read-only at the project level, and changing a shared folder asks for confirmation first.
- **Skills (originals, symlink sharing & directory boundaries)**:
  - **Originals, merged status & version switching**: Skill originals come from `<Office home>/shared-resources/skills` or known local host/workspace directories (the workspaces projects use, plus known Claude/Codex local project roots). Office shares enabled Skills via **symbolic links**, tracking symlink ownership (device + inode) in `<Office home>/shared-resources/managed-links.json`. Identical same-name Skills merge into one row showing each host's real status: disabling removes Office's links and turns off the hosts' own native copies; enabling turns on disabled copies and prefers linking Codex's copy so Codex never lists it twice. On the Global page, same-name Skills with different content can switch versions directly (the selected copy is stored in `<Office home>/shared-resources/skill-versions` and replaced entries are moved there safely, with full rollback on failure).
  - **Shared projection targets (where Office creates symlinks for the 5 Skill-managed hosts)**:
    - Global: `~/.agents/skills/<name>` (Codex, Pi, OpenCode, DeepSeek Harness) and `${CLAUDE_CONFIG_DIR:-~/.claude}/skills/<name>` (Claude Code, OpenCode).
    - Project workspace: `<workspace>/.agents/skills/<name>` and `<workspace>/.claude/skills/<name>`.
  - **Actual native directories scanned for inventory**: In addition to those shared projection roots, Office also scans each host's own native Skill directories — Codex user-level `${CODEX_HOME:-~/.codex}/skills`; Pi `${PI_CODING_AGENT_DIR:-~/.pi/agent}/skills` & `<workspace>/.pi/skills` (plus configured `skills` paths in `settings.json`); OpenCode `${XDG_CONFIG_HOME:-~/.config}/opencode/skills` & `<workspace>/.opencode/skills` (plus configured paths); DeepSeek Harness `${DSH_HOME:-~/.dsh}/skills` & `<workspace>/.dsh/skills`. Antigravity neither scans nor projects Managed Skills.
  - Workspaces shared by multiple projects stay read-only at the project level to prevent cross-project conflicts.
- **Managed MCP & top-bar Refresh scan**:
  - **No standalone "Scan Local MCP" button**: On the **Resources** page, clicking **Refresh** in the top-right bar (or pressing `⌘R`) scans local stdio and local HTTP/SSE MCP configurations for the selected scope and refreshes the inventory (Global = global configs + the workspaces projects use; Project = selected workspace; read-only/shared/unmapped scopes fall back to re-reading the current inventory). Safe shareable definitions join the managed inventory; project-specific entries remain project-scoped.
  - **Read-only background refresh**: The App's 30-second foreground polling, page switches, and project switches perform read-only refreshes only and never trigger a scan.
  - **Inheritance & opt-out**: Boss or an active admin controls global toggles. Enabled global servers are inherited by projects, where project managers can opt out per workspace; disabling globally overrides projects; re-enabling globally preserves prior project opt-outs.
  - **Host nuances & partial apply**: A conflict or unsupported host no longer locks the whole Managed MCP row read-only—other writable hosts still apply and non-updated hosts are named clearly. DeepSeek Harness follows global MCP settings only; Antigravity writes global MCP to `~/.gemini/config/mcp_config.json` and project MCP to `<workspace>/.agents/mcp_config.json`; the `office-agy` session overlay hides only the installer-managed global Office entry, plain `agy` keeps it, and AGY project config cannot disable MCP servers inherited from global; only `mcp_config.json` is a controlled copy, while sessions, login, and settings (the `antigravity-cli` tree created on first run) stay in the real Gemini root; Codex and Pi project configs still require each host's native workspace trust.
- **CLI & MCP access**: Authorized managers can inspect or toggle resources with `office_resource_list` / `office_resource_set` from a bound session; `office-cli resources list/set` reuses the same tool definitions:
  ```sh
  office-cli --json resources list --project-ref prj-1
  office-cli resources set <resource_id> shared --project-ref prj-1 --enabled=false --expected-enabled=true
  ```
  Add `--workspace-ref <workspace_ref>` when a project maps multiple workspaces. `office_resource_set` requires `expected_enabled` so concurrent changes are never overwritten silently.
- **When changes take effect**: *Applied* means the host config files were written; changes take effect on the host's next launch or native reload.

---

## 7. macOS App ↔ Agent Tool Mapping

The macOS App performs read-only foreground polling every 30 seconds (pausing when inactive or occluded); pressing `⌘R` or clicking top-right **Refresh** refreshes immediately (and on the **Resources** page runs the local MCP scan for the selected scope before refreshing inventory). Approvals, reviews, letters, taking a session offline and the Admin approval switch ask you to confirm first, and so do removing a workspace and changing a shared folder. Resource switches, pausing and other settings apply at once. If a step gets no answer you can retry it, and it will not run twice:

| App Surface | Human Actions in App | Corresponding Agent Tools / CLI |
|---|---|---|
| **Studio** (`组织`) | View projects, managers, seats, vacancies, and personal boxes; a vacant position shows how many letters are waiting; a session whose mail is paused shows **Mail paused**, or **Mail paused (out of quota)**; open a seat drawer to read and edit duties, see mail, see its Work (active, submitted, planned and ended, listed apart, with **Back** after opening one), or send mail | `office_lookup`, `office_position_profile`, `office_position_update`, `office_letter_list`, `office_letter_send` |
| **Hosts** (`宿主`) | Inspect registered sessions, host type, carried seats, loaded version, quota block status, and delivery counts; take a session offline (`unbind`, which immediately revokes the current binding and removes it from the list; positions, seat mail, history, and Work remain; the same native session may `join` again, but needs administrator/Boss approval and a separate appointment to regain its former position—do not use for quota exhaustion); **pause or resume mail** from the session menu (while paused, mail is kept and nothing wakes the session, and it all arrives on resume; out-of-quota sessions show **Mail paused (out of quota)** and can also be resumed immediately with **Resume mail**) | `office_release_status`, `office_whoami`, `office_request_create(kind="unbind" / "pause" / "resume")` |
| **Work** (`工作`) | View reviewable Work and the Work graph (`based_on` / `modifies`) per project, which opens on unfinished Work and can switch to All; search big and small Work by number or text; filter by model, compare rounds & usage side by side; open drawer to read submissions and accept/return reviews; start planned Work; create, edit and pause recurring Work | `office_work_list`, `office_work_get`, `office_work_read`, `office_work_review`, `office_work_update`, `office_work_create` |
| **Resources** (`资源`) | Toggle local Skills & Managed MCP globally or per project workspace, and search them by name; see the current workspace folder and manage workspaces with **Add workspace / Change folder / Remove**; click top-right **Refresh** on this page to scan local MCP for the selected scope (no standalone scan button) | `office_resource_list`, `office_resource_set`, `office_request_create(kind="workspace")`, `office-cli resources list/set` |
| **Usage** (`用量`) | Review recorded thread token usage grouped by binding (in, out, cache read, unbound records, and all temporary workers combined into one **Temporary workers** row) | `office_usage_read` (`group_by: "binding"` or filtered by `project_ref`) |
| **Settings** (`设置`) | Toggle Admin approval (**On duty / Off**), adjust batch window seconds (default 90, 0 skips delay), choose the default host, model and thinking level for temporary workers, switch UI language & light/dark appearance; connect, pause or turn off [Telegram](#telegram-on-your-phone); check the installed vs. latest npm version, update, or uninstall Office; a language switch also writes backend `panel.locale`, and hosts use the new language at their next safe point or reload | `office.locale.set` (App writes backend language; batch window, installation & UI preferences are App-only) |
| **Top-right To-Do Drawer** (**Letters for you** / **Pending approvals**) | Read Boss inbox, send/reply/archive mail; approve or refuse pending requests (passing one up a tier is done by a session with the tool); take over mail that did not arrive; answer session alerts (carry on / pause that Work) | `office_letter_list`, `office_letter_read`, `office_letter_send`, `office_letter_archive`, `office_request_list`, `office_request_decide`, `office_coord_respond` |

### Telegram on your phone

The Boss can connect their inbox to Telegram. The rules are the same as in the App.

- **Connect**: In Telegram, open @BotFather, send `/newbot` to create a bot, and paste the key it gives you into **Telegram** on the App's **Settings** page. Then scan the code with your phone and tap **Start**. Only the account that paired this way is accepted.
- **Read and reply**: New mail for the Boss reaches the phone in full, up to about 20 seconds later. `request` and `notify` ring; `fyi` and copies stay silent. Reply to a message to answer that letter.
- **Approve**: Tap **Approve** or **Refuse**, then **Confirm**. To give a reason, reply to the confirmation message. If a request was already decided in the App, tapping it on the phone only tells you the result.
- **Write to a position**: Send `/contacts` to open the contact list, tap a position and write. You can also send `@position text` directly.
- **Pause and Off**: While paused, nothing is sent or received; the connection and key are kept, and everything catches up when you turn it on again. **Off** disconnects and deletes the key.

Mail passes through Telegram's servers. The key stays on this Mac. While the Mac sleeps the phone gets no new mail, and it catches up on wake; Telegram keeps what you send for up to 24 hours. Text only. Reviewing Work, archiving and taking over mail are still done in the App.

---

## 8. Usage, Release Status, Backup & Troubleshooting

### Usage & Release Status
- `office_usage_read` defaults to personal usage; pass `project_ref` for visible project usage and `group_by: "binding"` to group by session binding (default 50 rows/page, paginate via `cursor`). In Boss's binding overview, all temporary workers are combined into one **Temporary workers** row (personal views exclude temporary workers). Totals reflect all currently visible records; missing coverage or estimates are explicitly marked and **must not be treated as a billing invoice**.
- A Work's usage covers its assignee from pickup to delivery and its reviewer from submission to decision. Calls other than the delivery or review itself are estimated from that period and shown together (without a separate estimate label). Calls that match no Work stay unassigned.
- `office_release_status` reports project releases and loaded versions; Boss can omit `project_ref` to view active bindings, quota state, and pending/unresolved deliveries. Unreported versions are shown as unknown—never assume an old session loaded a newly installed release without verifying `loaded.version`.

### Troubleshooting
| Symptom | What to Check |
|---|---|
| **App shows disconnected** | Check daemon status: `launchctl print "gui/$(id -u)/com.agent-postoffice.officed"`. Ensure you opened `BOXZ OFFICE.app` inside the installed Office home, then click **Refresh**. |
| **Tool reports unbound / unregistered** | Call `office_request_create({ "kind": "join", "reason": "..." })` in that session, then confirm identity with `office_whoami({})`. |
| **A letter did not wake its recipient** | (1) Check `wakes` in the send receipt, which lists who the letter woke; `request` and `notify` wake, `fyi` and `cc` do not; (2) check whether the batch window (default 90s) is still counting; (3) inspect App **Hosts** or `office_release_status` for offline session, quota block, vacant seat, or host entry (plain `agy` terminals do not auto-wake—use `office-agy`); (4) inspect actual mail/Work state instead of sending duplicate nudges. |
| **Work edit or publish refused** | Check `reason_code`: `stale` → re-read via `office_work_get`; `submitted_contract_frozen` → return or withdraw before editing; `not_submitter` → predecessor owns the pending submission; `out_of_scope` → check App **Resources** workspace mapping and Work `scope`. |
| **Session still on old version after upgrade** | Refreshing the App does not reload host sessions. Reload/reconnect each host natively (see [Host Integration & Behavior](HOSTS.en.md)), then verify `loaded.version` via `office_whoami`. Running MCP clients use `listChanged=false`, so new tool descriptions are **not** pushed automatically; **description text updates after reconnect or reload, while tool results and system mail take effect immediately**. |
| **Session disappeared after "Take offline / Take all offline"—how to rejoin** | Taking a session offline runs `unbind`, immediately revoking the current binding and removing it from **Hosts**; **positions, seat mail, history, and Work remain intact**. If the same native session calls `office_request_create({ "kind": "join", "reason": "..." })` again, it no longer auto-approves: the request goes to administrator/Boss approval, and approval restores the original personal mailbox under a new generation (positions still require a separate appointment). When a host simply runs out of quota, **do not take it offline**—Office automatically pauses wake attempts, routes pending approvals down the chain, and resumes queued mail once the original session completes a normal turn after quota recovers, or immediately if you click **Resume mail** on the App **Hosts** page. |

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
- **Update**: **Settings → Installation** in the App shows your version and the latest one on npm. Opening Settings asks npm for that number and sends nothing about you. **Update** runs `npx boxz-office` for you and reopens the App. Then reopen the AI windows you have open.
- **Uninstall**: Click **Uninstall Office** in the same place, or run `npx boxz-office --uninstall` (add `--home <folder>` if you chose another one). It stops the service, takes Office's own entries out of each tool, and removes the App and the `office-cli` and `office-agy` commands. Everything you set yourself stays, and the settings files are first copied to `backups/uninstall-*`.
  - Letters, Work and files stay in the Office home. Installing again picks them up. To delete them, move that folder to the Trash.
  - Skills and MCP servers you switched on keep working. Other versions of a Skill that you swapped out are in `shared-resources/skill-versions`.
  - Two things are left for you: the `boxz-office` or `boxz-office-connect` plugin if you added it inside a tool yourself, and `experimental.location_idle_timeout` in the OpenCode workspace you chose for Office.
