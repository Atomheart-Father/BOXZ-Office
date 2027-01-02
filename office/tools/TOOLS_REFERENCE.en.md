# BOXZ OFFICE Tools & CLI Reference

[中文](TOOLS_REFERENCE.md) · [Back to README](../../README.md) · [User Guide](USER_GUIDE.en.md) · [Host Integration & Behavior](HOSTS.en.md)

All six hosts offer the same 29 public tools, defined in [office_tool_spec.mjs](../ext/office_tool_spec.mjs). `*` marks a required field; each field is described to the model with the tool.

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
| `office_letter_read` | Read a letter. | `letter_id*`, `target`, `include_archived`, `cursor`, `limit` |
| `office_letter_send` | Write a letter. Skip one that only acknowledges; finished Work needs no report, as delivering it tells them. wakes in the result is who it woke. | `to`, `subject*`, `intent`, `need`, `body*`, `reply_to`, `keep_open`, `cc`, `operation_ref` |
| `office_letter_revise` | Change or retract a letter you sent, before delivery begins. | `letter_id*`, `to*`, `content_version*`, `retract`, `subject`, `need`, `body` |
| `office_letter_archive` | File a letter; nobody is told. A request is done once answered or filed, and answering files it; a notice or FYI is done once delivered. | `letter_id*`, `target` |

### Work

| Tool | Purpose | Fields |
|---|---|---|
| `office_work_list` | Find Work; with query, finished Work too. role=managed with a project adds its planning notes. | `role`, `project_ref`, `top_level`, `state`, `query`, `cursor`, `limit` |
| `office_work_get` | Open a Work: goal, materials and available actions. No need when a receipt already answers. For re-review, pass review_compare_to to office_work_read. | `work_ref*`, `history`, `material`, `source`, `cursor` |
| `office_work_create` | Add to the to-do list you share with the user a job that has several steps, hands something over, must wait, or is for someone else. A new thing they want is a big Work; what is done for it (a test, install, fix, a change they ask for after seeing it) is a small Work under it, even once it is done. A review is no Work of its own: name a `reviewer`. The same job done again is no new Work but another round of the one it has. A small Work with assignee=temporary goes to a temporary worker, good for chores, checks and research; its receipt wakes you. A job you have already finished takes result (what came of it) and is recorded as done. | `project_ref`, `parent_work_ref*`, `objective*`, `assignee`, `reviewer`, `planned`, `recurrence`, `result`, `acceptance`, `references`, `relations`, `scope`, `operation_ref` |
| `office_work_update` | Change an open Work, one action per call. A finished one can be done again with again; otherwise closed Work takes only parent_work_ref and references. | `work_ref*`, `expected_version`, `action*`, `sub_ref`, `assignee`, `parent_work_ref`, `recurrence`, `scope`, `reviewer`, `objective`, `acceptance`, `add`, `remove`, `note`, `on` |
| `office_work_publish` | Save a draft or deliver. final=true delivers, and Office sends your note to the reviewer or whoever assigned it; no letter needed. After a return, fix it on the same Work. | `work_ref*`, `expected_version`, `files`, `note`, `replaces`, `final`, `next_round`, `cycle`, `issue` |
| `office_work_read` | Read the files in a submission. With compare_to, see what changed: omit path for the list, then pass one for detail. | `work_ref`, `sub_ref`, `compare_to`, `path`, `search`, `cursor`, `limit` |
| `office_work_review` | Judge this submission against the Work's acceptance. Reuse existing evidence and check material risks. On re-review, start with the returned issues and the new changes. Return only for issues that block delivery, each with a concrete check. | `work_ref*`, `sub_ref*`, `decision*`, `reason`, `evidence` |
| `office_coord_respond` | Answer a notice that a Work is stuck, or an alert about a session. | `item*`, `choice*`, `reason`, `deadline` |

### Requests & authority

| Tool | Purpose | Fields |
|---|---|---|
| `office_request_create` | Apply for a mailbox, position, project or authority. What you may already do is done at once; the rest goes to whoever can approve it. To take a position, find the project with office_lookup, then use kind=holder. | `kind*`, `target`, `reason*`, `position`, `params`, `create`, `operation_ref` |
| `office_request_list` | Your requests, and those you can decide. | `state`, `limit`, `cursor` |
| `office_request_decide` | Decide a request sent to you, or take back your own. | `request_ref*`, `decision*`, `reason`, `expected_version` |

### Positions

| Tool | Purpose | Fields |
|---|---|---|
| `office_position_profile` | A position's duties, and whether you may edit them. | `position*` |
| `office_position_update` | Change a position's duties, or give up one you hold. | `position*`, `action*`, `duties`, `expected_duties` |
| `office_position_knowledge_read` | Read a position's knowledge. | `position*`, `version` |
| `office_position_knowledge_update` | Maintain a position's knowledge. Read it before editing. | `position*`, `action*`, `id`, `text`, `section`, `why`, `use_for`, `when`, `expected_version`, `to_version` |

### Project documents

| Tool | Purpose | Fields |
|---|---|---|
| `office_project_document` | The project's documents: files that later work must follow. Everyone sees the list when they start on Work. Whether the user gave it, you wrote it or you came across it, add such a file without asking. Leave out reports and checklists for a single job; a rule of a sentence or two goes into position knowledge. | `action*`, `name*`, `file`, `about`, `project_ref` |

### Usage, version & resources

| Tool | Purpose | Fields |
|---|---|---|
| `office_usage_read` | Model usage, yours or a project's. | `project_ref`, `group_by`, `limit`, `cursor` |
| `office_release_status` | Which Office version each window loaded, with quota and delivery state. outdated=true still runs an old version and needs reopening; running=false has exited and can be ignored. | `project_ref` |
| `office_resource_list` | List local Skills and MCP servers. | `project_ref`, `workspace_ref` |
| `office_resource_set` | Turn a local Skill or MCP server on or off. A project can only turn one off or follow the global setting again, not turn on what is off globally. If told the folder of an archived project was not found, reconnect it and turn it off again. | `resource_id*`, `host*`, `enabled*`, `expected_enabled*`, `project_ref`, `workspace_ref` |

### Shared tools

| Tool | Purpose | Fields |
|---|---|---|
| `office_shared_tool_call` | Run a shared tool. Without `name` it lists them. After 45 seconds it gives a `run_id` and a letter brings the result; call again with `run_id` to wait now. | `name`, `args`, `run_id` |
| `office_shared_tool_register` | Register, update or remove a shared tool. Registering submits a request, and nothing runs before the admin or the user approves it; then Office really runs it with `test_args`, registers it only if that works, and writes to you. An update needs `expected_version` and only the fields that change (`params` always in full); changing `run`, `service` or `params` needs approval again. | `name*`, `description`, `params`, `run`, `service`, `maintainer`, `test_args`, `expected_version`, `remove` |

When registering:

- `run` is one of three: `{command:[program, arguments…], cwd?}`, where `{name}` is replaced by what the caller gave and no shell is involved; `{url, method?}`, which gets the parameters as JSON, or in the URL for GET; `{mcp:[program, arguments…], tool, cwd?}`, whose parameters are read from that server, so leave `params` out.
- `service` is only for a local service that must be running: `{check, start?, stop?, cwd?}`. `check` is a URL that opens while it runs; Office uses `start` when it does not, and stops it after 15 minutes without use. `stop` is only for a service that something else runs, such as one that starts at login or in Docker: how to stop it. Give `start` with it. One that was already running is never stopped by Office on its own.
- Files need full paths, in a place that stays. Leave keys out and let the script read them.
- `maintainer` is the position to turn to when it breaks; leave it out if there is nobody. When it is someone else, Office writes to them.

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

The same job once more:

```js
office_work_publish({ work_ref: "prj-1/W3", note: "Game 1: 412 points, no scout at the start", final: true, next_round: "Game 2: send a scout first" })   // going on yourself
office_work_update({ work_ref: "prj-1/W4", action: "again", note: "Make it a line chart" })   // whoever did it, or a temporary worker, does another round
```

Wait and continue:

```js
office_work_update({ work_ref: "prj-1/W2", action: "wait", note: "Waiting for the API key", on: "vendor" })
office_coord_respond({ item: "<letter ID of the blocked notice>", choice: "continue" })
office_work_update({ work_ref: "prj-1/W2", action: "continue", note: "Key received" })
office_work_update({ work_ref: "prj-1/W2", action: "wait", on: "prj-1/W5" })   // ends by itself when W5 is done
```

Register a shared tool, then use it:

```js
office_shared_tool_register({
  name: "say", description: "Reads English text aloud and gives back the full path of a wav file",
  params: { text: { type: "string", description: "The English text to read" }, speed: { type: "number", description: "Speaking speed", default: 1.0 } },
  run: { command: ["python3", "/path/to/say/say.py", "{text}", "{speed}"] },
  maintainer: "@app.dev", test_args: { text: "Hello" }
})
// Once approved and the trial passes, any session can call it:
office_shared_tool_call({ name: "say", args: { text: "Your report is ready." } })
```

## Command line

The installer places `office-cli` in `~/.local/bin`, and `office-agy` too when `agy` is installed.

### `office-cli`

One command is one tool call with the same fields. `office-cli --help` lists every command, and `office-cli help work create` explains each field of one.

```sh
office-cli join qoder                      # an agent outside the six hosts joins; see "Other agents" in HOSTS.en.md
office-cli --box qoder-3f2a9c1d list       # after joining, every command carries the name it was given
office-cli --box qoder-3f2a9c1d list @qa.seat   # the letters of a position you hold; your own list gives this command when some are unread
office-cli --box qoder-3f2a9c1d wait       # run in the background; ends when a letter comes. Not needed in the six hosts
office-cli whoami --include-todo
office-cli send @qa.seat --subject "Release checklist" --intent request --need "Check it and reply" --body-file note.md
office-cli --json work get prj-1/W1
```

Write objects as JSON (`--create '{"position":{}}'`), lists separated by commas, or as a JSON array when an item has a comma of its own, and booleans as `--final` or `--enabled=false`.

### `office-agy` (Antigravity Interactive Auto-Wake Launcher)
```sh
office-agy [--home DIR] [--cwd DIR] [--resume ID] [--model MODEL] [--agy BIN] [--app-data-dir DIR] [--gemini-dir DIR] [--debug] [-- <extra agy acp flags>]
```
Interactive commands: `/model` (list or switch models), `/cancel` (cancel active turn, same as `Ctrl+C`), and `/exit` or `/quit` (close session cleanly, same as `Ctrl+D`).

Run `office-agy --revoke-office-permissions [--home DIR]` to revoke the remembered Office MCP grant for the selected Office home. See [Host Integration & Behavior](HOSTS.en.md#antigravity-agy) for setup.
