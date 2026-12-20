# BOXZ OFFICE 1.1 Preview 5.3 Tools & CLI Reference

[中文](TOOLS_REFERENCE.md) · [Back to README](../../README.md) · [User Guide](USER_GUIDE.en.md) · [Host Integration & Behavior](HOSTS.en.md)

All six hosts offer the same 28 public tools, defined in [office_tool_spec.mjs](../ext/office_tool_spec.mjs). `*` marks a required field; each field is described to the model with the tool.

## Common rules

- **Identity** comes from the host's controlled connection and is never an argument.
- **A refusal** returns a `reason_code` and a sentence. Nothing was changed.
- **Versions**: read a Work with `office_work_get` before changing or delivering it; later calls carry that version. If it changed meanwhile the call is refused as `stale`: read again.
- **`intent` when writing**: a new letter takes one of three. `fyi` wakes nobody; `notify` wakes the recipient to read, no reply owed; `request` wakes them, and they must act or answer. Leave it out of a reply that only answers: it wakes the recipient if they were waiting for that answer.
- **Unknown outcome (`outcome_unknown`)**: the call may have taken effect, so read the current state first. Creating Work, sending mail and filing requests accept an `operation_ref` of your choice; repeating the call with it cannot act twice.
- **After an upgrade**, open sessions see new tool descriptions once they reconnect or reload.

## Tools

### Identity & lookup

| Tool | Purpose | Fields |
|---|---|---|
| `office_whoami` | Your identity, positions, duties, authority, quota and mail delivery. | `include_todo` |
| `office_lookup` | Find projects, managers and mail addresses. Name a project for its positions and Work participants, plus its workspaces if you manage it. | `query`, `project_ref`, `roster` |

### Mail

| Tool | Purpose | Fields |
|---|---|---|
| `office_letter_list` | List an inbox, newest first; yours by default. Never resend delivery_unresolved letters yourself. | `target`, `include_archived`, `cursor`, `limit` |
| `office_letter_read` | Read a letter. Reading is not handling it. | `letter_id*`, `target`, `include_archived`, `cursor`, `limit` |
| `office_letter_send` | Write a letter. Don't send one that only acknowledges. If the next step is yours, carry on. Don't report finished Work by letter: publishing it tells whoever assigned it, and evidence goes on the Work. wakes in the result is who this letter woke. | `to`, `subject*`, `intent`, `need`, `body*`, `reply_to`, `keep_open`, `cc`, `operation_ref` |
| `office_letter_revise` | Change or retract a letter you sent, before delivery begins. | `letter_id*`, `to*`, `content_version*`, `retract`, `subject`, `need`, `body` |
| `office_letter_archive` | File a letter. This is only tidying: it handles nothing and notifies nobody. Never needed for letters you answered, which are filed for you, or notices, which are settled once seen. | `letter_id*`, `unit` |

### Work

| Tool | Purpose | Fields |
|---|---|---|
| `office_work_list` | Find Work; look for an existing one before creating another. With query, finished Work is searched too. role=managed with a project adds its planning notes. | `role`, `project_ref`, `top_level`, `state`, `query`, `cursor`, `limit` |
| `office_work_get` | Open a Work: goal, materials and available actions. If a helper's receipt answers your question, use it. A manager takes over a temporary worker's returned delivery. For re-review, pass review_compare_to to office_work_read. | `work_ref*`, `history`, `material`, `source`, `cursor` |
| `office_work_create` | Add to the to-do list you share with the user. A new thing they want is a big Work, with a result they can accept; so is a version that ships several. Each step for one (a test, review, install, its own release, another run, a fix, a change they ask for after seeing it) is a small Work under it, whoever does it, even if the big Work is done. planned=true if it must wait. A small Work with assignee=temporary goes to a low-cost worker in the background, like a subagent: use it for chores, checks and research. Leave that piece to it: carry on or end the turn, and its receipt wakes you. Full regression or work needing role knowledge goes to a standing assistant. | `project_ref`, `parent_work_ref*`, `objective*`, `assignee`, `reviewer`, `planned`, `recurrence`, `acceptance`, `references`, `relations`, `scope`, `operation_ref` |
| `office_work_update` | Change an open Work, one action per call. Closed Work accepts only parent_work_ref and references; put what comes next under it with office_work_create. Return or withdraw a pending submission before changing what was agreed. | `work_ref*`, `expected_version`, `action*`, `assignee`, `recurrence`, `scope`, `reviewer`, `objective`, `acceptance`, `add`, `remove`, `note`, `on`, `parent_work_ref` |
| `office_work_publish` | Save a draft or deliver. Use final=true once the result meets the Work's acceptance; Office sends your note to the reviewer or whoever assigned it, so no report letter is needed. After a return, fix and publish on the same Work. | `work_ref*`, `expected_version`, `files`, `note`, `replaces`, `final`, `cycle`, `issue` |
| `office_work_withdraw` | Withdraw your submission before it is reviewed. | `work_ref*`, `sub_ref*` |
| `office_work_read` | Read the files in a submission. With compare_to, see what changed: omit path for the list, then pass one for detail. | `work_ref`, `sub_ref`, `compare_to`, `path`, `search`, `cursor`, `limit` |
| `office_work_review` | Judge this submission against the Work's acceptance. Reuse existing evidence and check material risks. On re-review, start with the returned issues and the new changes. Return only for issues that block delivery, each with a concrete check. | `work_ref*`, `sub_ref*`, `decision*`, `reason`, `evidence` |
| `office_coord_respond` | Answer a notice that a Work is blocked, or an alert about a session. | `item*`, `choice*`, `reason`, `deadline` |

### Requests & authority

| Tool | Purpose | Fields |
|---|---|---|
| `office_request_create` | Apply for a mailbox, position, project or authority. What you may already do is done at once; the rest goes to whoever can approve it. To take a position, find the project with office_lookup, then use kind=holder. | `kind*`, `target`, `reason*`, `position`, `params`, `create`, `operation_ref` |
| `office_request_list` | Your requests, and those you can decide. | `state`, `limit`, `cursor` |
| `office_request_decide` | Decide a request sent to you, or take back your own. | `request_ref*`, `decision*`, `reason`, `expected_version` |
| `office_handover_return` | Give up a position you hold. Its mail, Work and to-dos stay with it. | `position*` |

### Positions

| Tool | Purpose | Fields |
|---|---|---|
| `office_position_profile` | A position's duties, and whether you may edit them. | `position*` |
| `office_position_duties_set` | Replace a position's duties. Its holder is told. | `position*`, `duties*`, `expected_duties*` |
| `office_position_knowledge_read` | Read a position's knowledge. | `position*`, `version` |
| `office_position_knowledge_update` | Maintain a position's knowledge. Read it before editing. | `position*`, `action*`, `id`, `text`, `section`, `why`, `use_for`, `when`, `expected_version`, `to_version` |

### Usage, version & resources

| Tool | Purpose | Fields |
|---|---|---|
| `office_usage_read` | Model usage, yours or a project's. | `project_ref`, `group_by`, `limit`, `cursor` |
| `office_release_status` | Which Office version each window loaded, with quota and delivery state. outdated=true still runs an old version and needs reopening; running=false has exited and can be ignored. | `project_ref` |
| `office_resource_list` | List local Skills and MCP servers. | `project_ref`, `workspace_ref` |
| `office_resource_set` | Turn a local Skill or MCP server on or off. If told an archived workspace is offline, reconnect it and disable again. | `resource_id*`, `host*`, `enabled*`, `expected_enabled*`, `project_ref`, `workspace_ref` |

## Examples

Deliver, return and deliver again:

```js
office_work_create({ project_ref: "prj-1", parent_work_ref: "new", objective: "Export the report", acceptance: "TXT works",
  assignee: "@dev.seat", reviewer: "@qa.seat", scope: "promo" })
office_work_get({ work_ref: "prj-1/W1" })
office_work_publish({ work_ref: "prj-1/W1", files: ["export.py"], final: true })
office_work_review({ work_ref: "prj-1/W1", sub_ref: "prj-1/W1/S1", decision: "return", reason: "An empty report fails" })
office_work_publish({ work_ref: "prj-1/W1", files: ["export.py"], final: true })
office_work_review({ work_ref: "prj-1/W1", sub_ref: "prj-1/W1/S2", decision: "accept" })
```

Wait and continue:

```js
office_work_update({ work_ref: "prj-1/W2", action: "wait", note: "Waiting for the API key", on: "vendor" })
office_coord_respond({ item: "<letter ID of the blocked notice>", choice: "delegate" })
office_work_update({ work_ref: "prj-1/W2", action: "continue", note: "Key received" })
office_work_update({ work_ref: "prj-1/W2", action: "wait", on: "prj-1/W5" })   // ends by itself when W5 is done
```

## Command line

The installer places `office-cli` in `~/.local/bin`, and `office-agy` too when `agy` is installed.

### `office-cli`

One command is one tool call with the same fields. `office-cli --help` lists every command.

```sh
office-cli whoami --include-todo
office-cli send @qa.seat --subject "Release checklist" --intent request --need "Check it and reply" --body-file note.md
office-cli --json work get prj-1/W1
```

Write objects as JSON (`--create '{"position":{}}'`) and booleans as `--final` or `--enabled=false`.

### `office-agy` (Antigravity Interactive Auto-Wake Launcher)
```sh
office-agy [--home DIR] [--cwd DIR] [--resume ID] [--model MODEL] [--agy BIN] [--app-data-dir DIR] [--gemini-dir DIR] [--debug] [-- <extra agy acp flags>]
```
Interactive commands: `/model` (list or switch models), `/cancel` (cancel active turn, same as `Ctrl+C`), and `/exit` or `/quit` (close session cleanly, same as `Ctrl+D`).

Run `office-agy --revoke-office-permissions [--home DIR]` to revoke the remembered Office MCP grant for the selected Office home. See [Host Integration & Behavior](HOSTS.en.md#antigravity-agy) for setup.
