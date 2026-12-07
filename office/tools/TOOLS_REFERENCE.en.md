# BOXZ OFFICE Public MCP Tools & CLI Reference

[中文](TOOLS_REFERENCE.md) · [Back to README](../../README.en.md) · [User Guide](USER_GUIDE.en.md) · [Host Integration & Behavior](HOSTS.en.md)

This reference documents all **41 public Office MCP tools** (defined in `office/ext/office_tool_spec.mjs` and exposed identically across all six hosts) plus the `office-cli` and `office-agy` command-line interfaces. Internal daemon/adapter protocol operations are excluded.

---

## Common Return, Refusal & Retry Semantics

- **Controlled identity**: Every tool and CLI call receives its authenticated identity from the host-bound controlled endpoint. Callers can never supply or override `actor`.
- **Three outcomes**:
  1. **Success**: Returns structured business JSON (`version`, `sub_ref`, `letter_id`, `request_ref`, etc.).
  2. **Refused**: Malformed input is rejected before sending (`sent: false`). Business refusals (`unauthorized_attempt`, `conflict`, `not_found`, `out_of_scope`, `forbidden`) return `isError: true` in MCP with a machine-readable `reason_code`. Common codes: `stale` (re-read latest version), `not_assignee` / `not_reviewer` / `not_project_manager`, `not_submitter`, `self_review`, `submitted_contract_frozen` (objective/acceptance/scope frozen while `Submitted`), `dependency_open` (unfinished `waits_for`), `pending_submission` (pass `replaces` or withdraw), `pending_review_required` (cannot switch to `review="none"` while `Submitted`).
  3. **Unknown outcome (`outcome_unknown`)**: The request may have been committed before a disconnect. Read back current state first. **On the first MCP call, a unique `operation_ref` is required** (enforced by `validateArgs` in `office/ext/office_tools.mjs`; only `office_request_create(kind="join")` and retries carrying a valid `retry_ref` are exempt) for these 6 create/send tools: `office_request_create`, `office_project_create`, `office_grant_create`, `office_grant_revoke`, `office_letter_send`, and `office_work_create`. When retrying, **reuse the exact same `operation_ref` (or returned `retry_ref`) and identical business fields**.
- **Version contract**: The adapter tracks the latest full `office_work_get` / `office_work_create` version in the current session. `office_work_update` and `office_work_publish` require a prior full read in this session or a valid positive-integer `expected_version`. Missing, `null`, boolean, non-integer, or non-positive values are refused at the shared Endpoints boundary, and publication fails before artifact sampling; the tool layer only auto-fills normal versions and gives a local hint. `office_work_list` previews do not establish a write baseline; review is authorized by the named submission and does not force a Work version. A warm session still attaches the version it already read when withdrawing (a stale version is refused), while a cold, versionless withdraw is authorized by submission identity and does not establish a publish baseline. An identical same-process retry after an unknown result still replays its original parameters.
- Cross-session retry: regular Work updates and publications derive their operation key from the original request and Work version. Pass a returned `retry_ref` with the same business fields to recover that version and result. If the adapter stopped before returning a receipt, use the original `work_version` as `expected_version` with the same fields, or an explicitly chosen `operation_ref` with the original version. To publish a new version, read the Work again and deliver against the new baseline.
- **Tool-description refresh**: MCP clients use `listChanged=false`, so a running session is not pushed new tool descriptions; **description text updates after reconnect or reload, while tool results and system mail take effect immediately**.

> Fields marked with `*` are required (`*operation_ref` is required on the first MCP call; valid `retry_ref` retries and `office_request_create(kind="join")` are exempt).

---

## 1. Identity, Discovery & Session Lifecycle (6)

| Tool | R/W | Applicable Role | Key Parameters | Return & Refusal Semantics |
|---|---|---|---|---|
| `office_whoami` | R | Any bound session | Optional `include_todo` | Returns `actor`, personal mailbox paths, held `positions`, `managers`, `capabilities`, `loaded.version`, `quota`, and per-unit `delivery` counts (`unresolved` sends are never retried automatically). Set `include_todo: true` to include the exact actionable Work count and up to five items. |
| `office_lookup` | R | Any bound session | `query`, `project_ref` | Lists visible projects, managers, and addresses. Selecting `project_ref` adds positions and Work participants; project managers also receive registered `workspace_refs`. |
| `office_handover_return` | W | Current holder | `*position` | Vacates a position you currently hold; mail, Work, and pending items stay with the position while your personal mailbox remains active. Non-holders receive `not_holder`. |
| `office_identity_deactivate` | W | Personal mailbox owner | None | Archives **your own** personal mailbox (stops new mail, keeps history readable) without revoking session bindings or position authority. Archiving another person requires `office_request_create(kind="deactivate")`. |
| `office_binding_revoke` | W | Binding owner | `target`, `expect_generation` | Revokes your own session binding (defaults to current session; pass `target` + `expect_generation` for another binding you own). Revoking another person's binding requires `kind="unbind"`. |
| `office_position_retire` | W | Project manager | `*position`, `cancel_work` | Retires a regular seat in a project you manage. `cancel_work: true` cancels unfinished Work assigned to that seat. For Work assigned to others, reassign pending reviews (`position_has_open_reviews`) and future review assignments (`position_has_review_assignments`), or explicitly cancel those items. Manager and organization seats use `kind="retire"`. |

---

## 2. Positions, Duties & Knowledge (4)

| Tool | R/W | Applicable Role | Key Parameters | Return & Refusal Semantics |
|---|---|---|---|---|
| `office_position_profile` | R | Any reader | `*position` (e.g. `@promo.lead`) | Returns current `duties` and whether the caller can edit them. |
| `office_position_duties_set` | W | Boss / Holder / Project manager | `*position`, `*duties` (array), `*expected_duties` (array) | Replaces the full duty list atomically; `expected_duties` must match the last read. Changes made by others notify the incumbent. |
| `office_position_knowledge_read` | R | Holder / Reporting-line manager | `*position` (e.g. `promo.lead`), `version` | Reads reusable position notes, scopes, and versions; pass `version` for a historical snapshot. |
| `office_position_knowledge_update` | W | Holder / Reporting-line manager | `*position`, `*action` (`add`/`replace`/`remove`/`restore`), `id`, `text`, `section`, `why`, `use_for` (`general`/`plan`/`execute`/`review`), `when` (array), `expected_version`, `to_version` | Maintains scoped position notes. `replace`/`remove` take entry `expected_version`; `restore` takes current position version and `to_version`. Refresh on version conflict. |

---

## 3. Approvals, Projects & Grants (11)

| Tool | R/W | Applicable Role | Key Parameters | Return & Refusal Semantics |
|---|---|---|---|---|
| `office_request_create` | W | Any session (`join` works before binding) | `*kind` (`grant`/`holder`/`revoke`/`project`/`deactivate`/`retire`/`unbind`/`broadcast`/`read_mail`/`join`/`workspace`), `*reason`, `*operation_ref` (required on first call; `kind="join"` or valid `retry_ref` exempt), `target`, `position`, `params`, `create`, `retry_ref`, `quotes` | Submits governed requests or self-service `join` (`reason` only). Use `kind="holder"` + `create: {position:{}, project:{name, owner_ref, workspace_refs}}` to create a manager seat and first project together. Map a local folder with `kind="workspace"`: `target` is the logical name, `params.path` is an existing absolute path, and `params.project_ref` is optional. Leave `params.expected_path` empty when adding a new name (a collision is refused as `workspace_exists`); pass the current path as `params.expected_path` when repointing an existing mapping (a concurrent change is refused as `workspace_changed`). |
| `office_request_list` | R | Applicant / Approver | `state` (`all`/`pending`/`done`/`refused`/`withdrawn`/`revoked`, default `pending`), `limit`, `cursor` | Lists your requests and items assigned to you to decide, with `request_ref` and current `version`. |
| `office_request_decide` | W | Assigned approver / Admin / Boss | `*request_ref`, `*decision` (`approve`/`refuse`/`escalate`/`to_user`), `*expected_version`, `reason`, `quotes` | Decides or escalates an assigned request (`to_user` routes directly to Boss). Version mismatch refuses `stale`; already-decided items return recorded outcome; self-approval is refused. |
| `office_request_withdraw` | W | Original applicant | `*request_ref` | Withdraws your own still-pending request. |
| `office_request_revoke` | W | Original approver / Boss | `*request_ref` | Immediately revokes an approved `read_mail` grant. |
| `office_request_admin_set` | W | Boss (local operator) | `*enabled` (boolean) | Enables or disables administrator approval for organization-level requests. |
| `office_project_create` | W | Authorized applicant | `*name`, `*owner_ref` (registered `@position`), `*workspace_refs` (array), `*operation_ref` (required on first call; valid `retry_ref` exempt), `description`, `visibility` (`shared`/`private`), `retry_ref` | Requests a new project owned by an existing manager seat; approval grants `project.manage` to that seat. |
| `office_grant_create` | W | Applicant | `*subject_ref` (`@position`), `*scope` (e.g. `["prj-1"]`), `*actions` (`["project.manage"]`), `*operation_ref` (required on first call; valid `retry_ref` exempt), `project_ref`, `expires_at`, `retry_ref` | Requests `project.manage` authority for a manager position. |
| `office_grant_revoke` | W | Applicant | `*grant_ref`, `*operation_ref` (required on first call; valid `retry_ref` exempt), `retry_ref` | Requests revocation of an existing grant. |
| `office_grant_list` | R | Any bound session | `project_ref`, `subject_ref`, `include_revoked` | Lists visible grants and their states (includes revoked/expired by default). |
| `office_grant_show` | R | Any bound session | `*grant_ref` | Shows full facts and issuance/revocation event stream for one grant. |

---

## 4. Mail (6)

| Tool | R/W | Applicable Role | Key Parameters | Return & Refusal Semantics |
|---|---|---|---|---|
| `office_letter_send` | W | Any bound session | `*subject`, `*intent` (`request`/`fyi`), `*body`, `*operation_ref` (required on first call; valid `retry_ref` exempt), `to`, `need` (required for `request`, omit for `fyi`), `cc` (array), `reply_to`, `keep_open`, `retry_ref` | Sends new mail or replies. With `reply_to`, omit `to` to reply to the sender of ordinary inbox mail; `fyi` and `cc` never wake alone. |
| `office_letter_list` | R | Personal / Seat holder | `target` (default personal inbox; `@position` for seat inbox), `include_archived`, `cursor`, `limit` (default 50, max 200) | Lists inbox headers newest-first; keep the same `target` when paging with `next_cursor`. |
| `office_letter_read` | R | Recipient / `read_mail` grantee | `*letter_id`, `target`, `include_archived`, `cursor`, `limit` (default 8000, max 20000 chars) | Reads letter body and records receipt; paginate long bodies via `body_page.cursor`. |
| `office_letter_archive` | W | Recipient / Seat holder | `*letter_id`, `unit` | Files a letter without acting or replying; specify `unit` when multiple carried seats received the same letter. |
| `office_letter_revise` | W | Original sender | `*letter_id`, `*to`, `*content_version`, `subject`, `need`, `body` | Revises a sent letter for one direct recipient before delivery starts (initial `content_version` is 1). Refused once delivery begins or version advances. |
| `office_letter_retract` | W | Original sender | `*letter_id`, `*to`, `*content_version` | Retracts a sent letter for one direct recipient before delivery begins. |

---

## 5. Work & Blocked-Work Coordination (10)

| Tool | R/W | Applicable Role | Key Parameters | Return & Refusal Semantics |
|---|---|---|---|---|
| `office_work_list` | R | Any bound session | `role` (`assigned`/`review`/`managed`/`all`), `project_ref`, `state` (`Planned`/`Active`/`Submitted`/`Done`/`Cancelled`), `top_level`, `cursor`, `limit` (1–200, default 20) | Lists Work previews; `role="managed"` + `project_ref` first page includes matching `plan` notes; `role="all", top_level=true` gives top-level project deliverables. |
| `office_work_get` | R | Any readable member | `*work_ref`, `history`, `todo`, `material`, `source`, `cursor` | Returns full objective, acceptance, responsibility, current/final submission, feedback, references, relations, version, `available_actions`, and matching `execute`/`review` notes. Find material by name or use `material: "*"` to browse. Set `source` to a submission on this Work, an upstream Work, or its final submission to browse its file manifest. Use `next_cursor` with the same query to continue. Restart at the first page if the material or links change while browsing. |
| `office_work_runnable` | R | Any bound session | `unit` (personal box or carried seat) | Lists up to 20 immediately actionable Work items, with totals, skipped and omitted counts. Planned and blocked items are excluded. |
| `office_work_create` | W | Project manager | `project_ref`, `parent_work_ref`, `*objective`, `assignee` (required for regular Work), `temporary`, `planned` (false by default), `reviewer` (omit or use `"none"` for unreviewed), `operation_ref` (Pi may supply the call ID; valid `retry_ref` exempt), `acceptance`, `references`, `relations` (standalone Work requires project and relations; with a parent, Office fills the project and parent relation; `belongs_to`/`modifies`/`waits_for`/`based_on`/`references`), `scope`, `retry_ref` | Records a plan when `planned: true`. Otherwise starts immediately and notifies the assignee when there is actionable work to pick up. Use `temporary: true` and omit `assignee` and `planned` to create and launch with the configured host in one call. Rejects self-review (`self_review`). |
| `office_work_update` | W | Manager / Assignee (by action) | `*work_ref`, `*action` (`start`/`run_once`/`assign`/`reviewer`/`edit`/`references`/`wait`/`continue`/`cancel`), `*expected_version`, `operation_ref`, `retry_ref`, plus action fields (`assignee`/`scope`/`reviewer`/`objective`/`acceptance`/`add`/`remove`/`reason`/`on`/`note`) | Manager: `assign`/`reviewer`/`edit`/`cancel`; Assignee: `wait`/`continue`; Both: `start` for planned Work and `references` (allowed even on closed Work). While `Submitted`, substantive `edit` or `scope` changes fail with `submitted_contract_frozen` (equivalent no-ops, same-scope `assign`, and `reviewer` changes succeed); adding `waits_for` or setting `reviewer="none"` while `Submitted` is refused. |
| `office_work_publish` | W | Current assignee / holder | `*work_ref`, `*files` (scope-relative paths or `{"path","op":"delete"}`), `*expected_version`, `note`, `replaces`, `final`, `operation_ref`, `retry_ref` | Omit `final` or use `false` to save a snapshot while keeping the Work planned or active. `final: true` completes unreviewed Work or sends it for review. Replacing a draft may omit `replaces`; replacing a pending submission still requires its exact reference and original submitter. |
| `office_work_withdraw` | W | Original submitter | `*work_ref`, `*sub_ref` | Withdraws your own current submission before judgment. If a `Submitted` Work was reassigned or changed holder, withdrawal atomically obsoletes the old review notice and wakes the unblocked current incumbent once. |
| `office_work_read` | R | Any readable member | `work_ref`, `sub_ref`, `compare_to`, `path`, `search`, `cursor`, `limit` | Reads immutable files. With `compare_to` from the same Work, shows changes and text previews. Pass `path` for a detailed diff, or omit `compare_to` to read the original. |
| `office_work_review` | W | Independent reviewer | `*work_ref`, `*sub_ref`, `*decision` (`accept`/`return`), `reason` (required on `return`), `evidence` | Judges the exact submission. Accepting a `final: true` submission completes the Work and unblocks downstream `waits_for`; accepting a legacy interim submission or returning any pending submission moves Work back to `Active`. Self-review is refused. |
| `office_coord_respond` | W | Project manager | `*item` (`work.blocked` `letter_id`), `*choice` (`handle`/`delegate`/`wait`), `reason`, `deadline` (future Unix seconds for `wait`) | Responds to a Work blockage notice (`stale_block` if the wait segment ended). `delegate` sends an actionable `work.delegated` notice to the assignee/position. |

---

## 6. Usage & Release Status (2)

| Tool | R/W | Applicable Role | Key Parameters | Return & Refusal Semantics |
|---|---|---|---|---|
| `office_usage_read` | R | Self / Project reader | `project_ref`, `group_by` (`"binding"`), `limit` (1–200, default 50), `cursor` | Returns personal or visible-project usage groups, coverage gaps, and overall totals; paginate with `next_cursor`. |
| `office_release_status` | R | Project manager / Boss | `project_ref` (optional for single-project manager or Boss) | Reports releases and loaded versions; Boss omitting `project_ref` sees all active bindings, quota blocks, and pending/unresolved delivery counts. |

---

## 7. Local Resources (2)

| Tool | R/W | Applicable Role | Key Parameters | Return & Refusal Semantics |
|---|---|---|---|---|
| `office_resource_list` | R | Any bound session | `project_ref`, `workspace_ref` | Lists local Skills and managed MCP servers, optionally narrowed to a project or workspace; read-only. Returns each resource's hosts, enabled state, and workspace mapping. |
| `office_resource_set` | W | Boss / active admin / project manager (by scope) | `*resource_id`, `*host` (`codex`/`claude`/`pi`/`opencode`/`dsh`/`agy`), `*enabled`, `*expected_enabled`, `project_ref`, `workspace_ref` | Toggles one local Skill or managed MCP server for a host; a mismatch with `expected_enabled` refuses `stale` so concurrent changes are not overwritten. |

---

## 8. Copyable End-to-End Workflows

### Workflow A: Reviewed Work Delivery, Return, Contract Edit & Acceptance
```json
// 1. Manager creates Work
office_work_create({
  "project_ref": "prj-1", "objective": "Export TXT report", "acceptance": "TXT only",
  "assignee": "@dev.seat", "reviewer": "@qa.seat", "scope": "promo",
  "relations": [], "operation_ref": "w-export-001"
})

// 2. Assignee reads Work and submits final delivery
office_work_get({ "work_ref": "prj-1/W1" })
office_work_publish({
  "work_ref": "prj-1/W1", "files": ["export.py"], "final": true, "note": "Implemented TXT export"
})

// 3. Requirement changes while Submitted: return -> edit while Active -> resubmit -> review
office_work_review({
  "work_ref": "prj-1/W1", "sub_ref": "prj-1/W1/S1",
  "decision": "return", "reason": "Add PDF export requirement"
})
office_work_update({
  "work_ref": "prj-1/W1", "action": "edit",
  "objective": "Export TXT and PDF reports", "acceptance": "Supports TXT and PDF"
})
office_work_publish({
  "work_ref": "prj-1/W1", "files": ["export.py"], "final": true, "note": "Added PDF export"
})
office_work_read({ "sub_ref": "prj-1/W1/S2", "path": "promo/export.py" })
office_work_review({
  "work_ref": "prj-1/W1", "sub_ref": "prj-1/W1/S2", "decision": "accept", "reason": "Verified TXT and PDF"
})
```

### Workflow B: Blocked Wait, Manager Delegation & Continuation
```json
// 1. Assignee records a wait
office_work_update({
  "work_ref": "prj-1/W2", "action": "wait", "reason": "Waiting for vendor API key", "on": "vendor"
})

// 2. Manager delegates handling back to the assignee seat
office_coord_respond({ "item": "<work.blocked letter_id>", "choice": "delegate", "reason": "Follow up with vendor" })

// 3. Assignee clears the wait and continues
office_work_update({ "work_ref": "prj-1/W2", "action": "continue", "note": "API key received" })
```

### Workflow C: Request Mail, Pre-Delivery Revision & Reply
```json
// Send action mail
office_letter_send({
  "operation_ref": "ask-check-001", "to": "@qa.seat",
  "subject": "Please verify release checklist", "intent": "request",
  "need": "Verify checklist and reply", "body": "Checklist updated in workspace."
})

// Revise before delivery begins (content_version=1)
office_letter_revise({
  "letter_id": "<letter_id>", "to": "@qa.seat", "content_version": 1,
  "body": "Checklist updated in workspace; pay special attention to item 2."
})

// Recipient reads and replies (omit `to` to reply to original sender)
office_letter_read({ "letter_id": "<letter_id>", "target": "@qa.seat" })
office_letter_send({
  "operation_ref": "reply-check-001", "reply_to": "<letter_id>",
  "subject": "Re: Please verify release checklist", "intent": "fyi", "body": "Verified."
})
```

---

## 9. CLI Reference (`office-cli` & `office-agy`)

The installer places `office-cli` at `~/.local/bin/office-cli` (and `~/.local/bin/office-agy` when `agy` is installed).

### `office-cli`
Global flags: `office-cli [--home DIR] [--box BOX] [--descriptor FILE] [--json] [--locale zh|en] <command>`

- **Business commands mirroring MCP tools**:
  - `whoami [--include-todo]`, `lookup [--query] [--project-ref]`
  - `send <to> [--subject] [--intent] [--need] [--body] [--body-file F] [--reply-to] [--keep-open] [--cc] [--operation-ref] [--retry-ref]`
  - `list [--target] [--include-archived] [--cursor] [--limit]`, `read <letter_id> ...`, `archive <letter_id> [--unit]`, `revise`, `retract`
  - `work list|get|runnable|read|create|update|withdraw|publish|review`
  - `coord respond <item> <choice> [--reason] [--deadline]`
  - `request create|list|decide|withdraw|revoke|admin-set`, `handover return <position>`, `position retire <position> [--cancel-work]`, `identity deactivate`, `binding revoke`
  - `project create`, `grant create|revoke|list|show`, `usage read`, `release status`
- **Local Resource commands (same definitions as the MCP tools)**:
  - `office-cli --json resources list [--project-ref REF] [--workspace-ref REF]` (equivalent to `office_resource_list`)
  - `office-cli resources set <resource_id> <host> [--enabled=true|false] [--expected-enabled=true|false] [--project-ref REF] [--workspace-ref REF]` (equivalent to `office_resource_set`)
- **Argument format**: Pass object flags as JSON strings (e.g. `--create '{"position":{}}'`) and booleans as `--final` or `--enabled=false`. For self-appointment without `target`, prefer calling `office_request_create` directly in the host session.

### `office-agy` (Antigravity Interactive Auto-Wake Launcher)
```sh
office-agy [--home DIR] [--cwd DIR] [--resume ID] [--agy BIN] [--app-data-dir DIR] [--gemini-dir DIR] [--debug] [-- <extra agy acp flags>]
```
Interactive commands: `/cancel` (cancel active turn, same as `Ctrl+C`) and `/exit` or `/quit` (close session cleanly, same as `Ctrl+D`).

Run `office-agy --revoke-office-permissions [--home DIR]` to revoke the remembered Office MCP grant for the selected Office home. See [Host Integration & Behavior](HOSTS.en.md#antigravity-agy) for setup.
