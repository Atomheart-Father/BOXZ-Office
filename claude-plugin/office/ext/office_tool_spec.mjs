// The Office tools, as every host offers them: name, Core op, schema and wording in one place.
//
// A description is a `[zh, en]` pair; a host shows one language per session. Only business fields are
// here. Identity, versions, keys and notifications belong to the adapter and to Core, which authorizes
// every call.

const S = (zh, en, extra) => ({ type: "string", description: [zh, en], ...extra });
const I = (zh, en, extra) => ({ type: "integer", description: [zh, en], ...extra });
const B = (zh, en) => ({ type: "boolean", description: [zh, en] });
const A = (items, zh, en, extra) => ({ type: "array", items, description: [zh, en], ...extra });
const STRING = { type: "string" };
const object = (properties, required = []) => ({ type: "object", properties, required, additionalProperties: false });
const tool = (name, op, zh, en, properties = {}, required = []) =>
	({ name, op, description: [zh, en], parameters: object(properties, required) });
const read = (...args) => ({ ...tool(...args), write: false });
const write = (...args) => ({ ...tool(...args), write: true });

const WORK = S("Work 编号，如 prj-1/W17。", "Work ID, e.g. prj-1/W17.");
const SUBMISSION = S("提交编号，如 prj-1/W17/S2。", "Submission ID, e.g. prj-1/W17/S2.");
const WORK_VERSION = I("office_work_get 给的 work_version。本会话读过这件 Work 就不用填。",
	"work_version from office_work_get. Omit if this session has read the Work.", { minimum: 1 });
//: Office checks the shape of these; a looser schema here costs every window less to carry.
const loose = (zh, en) => ({ type: "object", description: [zh, en] });
const POSITION = S("岗位，如 @app.dev。", "Position, e.g. @app.dev.");
const PROJECT = S("只看这个项目。", "Only this project.");
const LETTER = S("完整的信件编号。", "Full letter ID.");
const CURSOR = S("上一页的 next_cursor。", "next_cursor from the previous page.");
const LIMIT = I("每页条数。", "Page size.", { minimum: 1, maximum: 200 });
const OPERATION_REF = S("可选的唯一编号。没收到结果时，用同一编号重试不会办两次。",
	"Optional unique ID. If the answer was lost, repeating the call with the same ID cannot act twice.");
const RESOURCE = object({ resource: STRING, version: STRING, sub: STRING, note: STRING }, ["resource"]);
const RELATION = object({ work: STRING, note: STRING,
	relation: { type: "string", enum: ["belongs_to", "modifies", "waits_for", "based_on", "references"] } }, ["work"]);

export const OFFICE_TOOLS = [
	read("office_whoami", "office.context",
		"查看身份、岗位、职责、权限、额度和收信状态。",
		"Your identity, positions, duties, authority, quota and mail delivery.", {
			include_todo: B("附上现在能动手的 Work。", "Also list Work you can act on now."),
		}),
	read("office_lookup", "office.lookup",
		"查项目、经理和能写信的地址。给出项目可查它的岗位和 Work 参与人，你管理的项目还会给工作区名字。",
		"Find projects, managers and mail addresses. Name a project for its positions and Work participants, plus its workspaces if you manage it.", {
			query: S("信箱、@岗位、项目名开头，或 manager。", "A mailbox, @position, start of a project name, or manager."),
			project_ref: S("项目编号，如 prj-1。", "Project ID, e.g. prj-1."),
			roster: B("列出项目名册。", "List the project roster."),
		}),

	write("office_work_create", "work.create",
		"在和用户共用的待办清单里记一件。用户要的一件新事是大 Work，有要求、有交付、能验收；几件一起发的一个版本也算。为某件做的每一步（测试、审核、安装、发它自己的版本、再跑一轮、补修、用户看过成果要的修改）是小 Work，挂在那件下面，谁做都行，那件做完了也照样挂。现在做不了的用 planned=true。小 Work 加 temporary=true，便宜的临时工就在后台做，和子代理一样，适合杂活、核对和调研。派出去的不用自己再做，接着做别的或结束本轮，回执会叫醒你。整套回归或需要岗位经验的交常驻助理。",
		"Add to the to-do list you share with the user. A new thing they want is a big Work, with a result they can accept; so is a version that ships several. Each step for one (a test, review, install, its own release, another run, a fix, a change they ask for after seeing it) is a small Work under it, whoever does it, even if the big Work is done. planned=true if it must wait. A small Work with temporary=true goes to a low-cost worker in the background, like a subagent: use it for chores, checks and research. Leave that piece to it: carry on or end the turn, and its receipt wakes you. Full regression or work needing role knowledge goes to a standing assistant.", {
			project_ref: S("管多个项目时填，如 prj-1。", "Needed only if you manage several projects, e.g. prj-1."),
			parent_work_ref: S("这是为哪件大 Work 做的，填它的编号，做完的也行；不记得就先用 office_work_list(query) 找。用户要的新事和周期 Work 填 new。派给别人时，回执回到那里。",
				"The big Work this is for, by ID, even a finished one; look it up with office_work_list(query) if unsure. new for a new thing they want or a recurring Work. If someone else does it, the receipt goes there."),
			objective: S("用户要什么，用用户的话写，让他一眼认出是哪次说的。派给助手时写要做的事。",
				"What the user asked for, in their words, so they recognise it at a glance. For a helper, the job to do."),
			assignee: S("不填就是自己。交给别人时填员工或只有一人在岗的岗位。",
				"Defaults to you. Name a person, or a role with exactly one holder, to hand it over."),
			reviewer: S("默认 none，小活不用审。成果要别人把关（如改代码）就在这里填那个人或岗位，不要另写信请审。要用户签收才填 boss。",
				"Default none; small jobs need no review. If someone must check the result, such as a code change, name them here instead of asking by letter. boss only for the user's sign-off."),
			planned: B("先记下，以后用 office_work_update 开工。", "Record it now and start it later with office_work_update."),
			temporary: B("用 App 里选好的宿主和模型派临时工，不填 assignee。查某个 Git 版本时加引用 git:<完整 SHA>。",
				"Launch a temporary worker on the host and model set in the App; omit assignee. To check a Git revision, add a git:<full SHA> reference."),
			recurrence: loose(
				"周期执行：{interval:秒} 或 {at:{time:'HH:mm',days:[0..6]},timezone:IANA 时区}，周一为 0。可加 report_every:完成轮数 或 report_at（写法同 at）定期汇报，都不填只报异常；recipient 默认项目经理岗位。",
				"Run on a schedule: {interval:seconds} or {at:{time:'HH:mm',days:[0..6]},timezone:IANA zone}, Monday=0. Optional: report_every:runs or report_at (written like at) for regular reports, otherwise only problems; recipient, by default the project manager position."),
			acceptance: S("怎样算做好。容易理解不一致时给个检查办法。", "What a usable result looks like, with a check if it could be read differently."),
			references: A({ anyOf: [STRING, RESOURCE] }, "参考资料的位置，或 {resource, version?, sub?, note?}。",
				"Materials: a location, or {resource, version?, sub?, note?}."),
			relations: A(RELATION, "与其他大 Work 的关系。用到它的成果用 based_on，推翻或改写它用 modifies，没有它就做不下去才用 waits_for。为它做的一步不写在这里，填 parent_work_ref。",
				"Links to other big Work: based_on to use its result, modifies to change what it decided, waits_for only if blocked without it. A step for it is not a link: use parent_work_ref."),
			scope: S("项目有多个工作区时选一个，填名字，如 repo/app。", "Which workspace to deliver to if the project has several; a name such as repo/app."),
			operation_ref: OPERATION_REF,
		}, ["objective", "parent_work_ref"]),
	write("office_work_update", "work.update",
		"改一件没结束的 Work，一次一个 action。已结束的只能用 references，后续要做的用 office_work_create 另建，挂在它下面。待审的先退回或撤回再改。",
		"Change an open Work, one action per call. Closed Work accepts only references; put what comes next under it with office_work_create. Return or withdraw a pending submission before changing what was agreed.", {
			work_ref: WORK,
			expected_version: I("edit、schedule、cancel：office_work_get 给的 work_version。本会话读过就不用填。",
				"edit, schedule, cancel: work_version from office_work_get. Omit if this session has read the Work.", { minimum: 1 }),
			action: S("assign 改派，start 开工，run_once 把没开工的 Work 交给临时工，reviewer 换审核人，edit 改目标或验收，references 改引用和关系，wait 等待，continue 继续，cancel 取消，schedule 改周期。",
				"assign; start a planned Work; run_once to hand your planned Work to a temporary worker; reviewer; edit the goal or acceptance; references; wait; continue; cancel; schedule a recurring Work.",
				{ enum: ["assign", "start", "run_once", "reviewer", "edit", "references", "wait", "continue", "cancel", "schedule"] }),
			assignee: S("assign：新承办人。schedule：新的常驻助理。", "assign: the new assignee. schedule: the new standing assistant."),
			recurrence: loose("schedule：新设置，写法同 office_work_create，temporary 也写在里面，或 {paused:true/false}。确认助理已停后，用 {close_cycle:N} 结束逾期的一轮。",
				"schedule: new settings, written as in office_work_create with temporary among them, or {paused:true|false}. {close_cycle:N} closes an overdue run once its assistant has stopped."),
			scope: S("assign：交付的工作区名字。", "assign: the workspace name to deliver to."),
			reviewer: S("reviewer：审核人或 none。Work 若在等这个决定，再用 office_coord_respond(delegate) 交回承办人。",
				"reviewer: a reviewer or none. If the Work was waiting on this, hand it back with office_coord_respond(delegate)."),
			objective: S("edit：新目标。", "edit: the new goal."),
			acceptance: S("edit：新的验收要求。", "edit: the new acceptance."),
			add: A({ anyOf: [STRING, RESOURCE, RELATION] }, "references：要加的资料或关系 {work, relation}。要等助手的成果，就用 waits_for 指向它的 Work，然后结束本轮。",
				"references: materials or relations {work, relation} to add. To wait for a helper, add waits_for to its Work and end the turn."),
			remove: A({ anyOf: [RESOURCE, RELATION, object({ relation_id: { type: "integer", minimum: 1 } }, ["relation_id"])] },
				"references：按 office_work_get 给的值移除：{resource}、{work, relation} 或 {relation_id}。",
				"references: remove by {resource}, {work, relation} or {relation_id}, as office_work_get shows them."),
			note: S("wait、continue、cancel：原因或说明。", "wait, continue, cancel: why."),
			on: S("wait：在等的人或资料，或者 Work 编号，如 prj-1/W17（那件做完就不再等）。", "wait: the person or material, or a Work ID such as prj-1/W17 (that wait ends when it is done)."),
		}, ["work_ref", "action"]),
	write("office_work_publish", "work.publish",
		"存稿或交付成果。达到要求才用 final=true 正式交付，邮局会把交付说明送给审核人或派活的人，不用另写信汇报。退回后在原 Work 改好再交。",
		"Save a draft or deliver. Use final=true once the result meets the Work's acceptance; Office sends your note to the reviewer or whoever assigned it, so no report letter is needed. After a return, fix and publish on the same Work.", {
			work_ref: WORK,
			expected_version: WORK_VERSION,
			files: A({ anyOf: [STRING, object({ path: STRING, op: { type: "string", enum: ["write", "delete"] } }, ["path"])] },
				"要交的文件，路径相对本 Work 的工作区，如 export.py。删除用 {path, op:\"delete\"}。没有文件就不填，结论写在 note。",
				"Paths relative to this Work's workspace, e.g. export.py. Delete with {path, op:\"delete\"}. With no file, leave it out and put the result in note."),
			note: S("先说这版能直接用什么，再说怎么验的、还有什么没解决。", "What is ready to use, how it was checked, and what is unresolved."),
			replaces: S("要换掉的待审终稿编号。", "Your pending final submission that this replaces."),
			final: B("true 正式交付，否则只存稿。", "true delivers; otherwise only a draft is saved."),
			cycle: I("周期 Work 来信里的轮次。", "Run number from the recurring Work letter.", { minimum: 1 }),
			issue: B("这一轮有异常，立刻叫经理。", "This run found a problem: wake the manager."),
		}, ["work_ref"]),
	write("office_work_withdraw", "work.withdraw",
		"撤回自己还没审的提交。", "Withdraw your submission before it is reviewed.",
		{ work_ref: WORK, sub_ref: SUBMISSION }, ["work_ref", "sub_ref"]),
	write("office_work_review", "work.review",
		"按 Work 的要求判断这份提交。已有的证据直接用，重点查实质风险。复审先看上次的问题和这次的改动。只为影响交付的问题退回，并写清怎么复查。",
		"Judge this submission against the Work's acceptance. Reuse existing evidence and check material risks. On re-review, start with the returned issues and the new changes. Return only for issues that block delivery, each with a concrete check.", {
			work_ref: WORK,
			sub_ref: SUBMISSION,
			decision: { type: "string", enum: ["accept", "return"] },
			reason: S("理由，退回必填。", "Why; required for return."),
			evidence: A({ type: "object" }, "可选的依据。", "Optional evidence."),
		}, ["work_ref", "sub_ref", "decision"]),
	read("office_work_list", "work.list",
		"查 Work，接到要求先看有没有原单；填 query 时做完的也一起找。role=managed 加项目可看管理清单和统筹经验。",
		"Find Work; look for an existing one before creating another. With query, finished Work is searched too. role=managed with a project adds its planning notes.", {
			role: S("assigned 我承办，review 待我审，managed 我管理，all 全部可见。", "Assigned to you, for your review, managed by you, or all visible.",
				{ enum: ["assigned", "review", "managed", "all"] }),
			project_ref: PROJECT,
			top_level: B("只列顶层成果，配 role=all。", "Top-level results only, with role=all."),
			state: S("不填时列没结束的；填了 query 就全找。", "Defaults to open Work, or to all of it with query.", { enum: ["Planned", "Active", "Submitted", "Done", "Cancelled"] }),
			query: S("目标里的字，或 Work 编号。", "Words in the objective, or a Work ID.", { minLength: 1, maxLength: 200 }),
			cursor: CURSOR,
			limit: LIMIT,
		}),
	read("office_work_get", "work.get",
		"打开一件 Work，看目标、材料和可用动作。助手的回执已经答了问题就直接用。临时工的交付被退回后由经理接手。复审时把 review_compare_to 交给 office_work_read 看改动。",
		"Open a Work: goal, materials and available actions. If a helper's receipt answers your question, use it. A manager takes over a temporary worker's returned delivery. For re-review, pass review_compare_to to office_work_read.", {
			work_ref: WORK,
			history: B("附全部历史。", "Include the full history."),
			material: S("按名字找材料、关系和交付文件。* 浏览全部；ref:<seq>、relation:<id> 或提交编号读完整备注。",
				"Find materials, links or delivered files by name. * browses all; ref:<seq>, relation:<id> or a submission ID reads its full note.", { minLength: 1 }),
			source: S("配 material：只找这件 Work、提交或上游里的。", "With material: only in this Work, submission or upstream Work.", { minLength: 1 }),
			cursor: I("上一页的 next_cursor。", "next_cursor from the previous page.", { minimum: 0 }),
		}, ["work_ref"]),
	read("office_work_read", "work.read",
		"读提交里的文件。给 compare_to 看改了什么：先不填 path 看清单，要细看再填。",
		"Read the files in a submission. With compare_to, see what changed: omit path for the list, then pass one for detail.", {
			work_ref: S("读这件 Work 当前的提交。", "Reads this Work's current submission."),
			sub_ref: S("读指定的提交，如 prj-1/W17/S2。", "Reads this submission, e.g. prj-1/W17/S2."),
			compare_to: S("更早的提交。没重交的文件不算删除。", "An earlier submission. A file not resubmitted is not a deletion."),
			path: S("文件路径。提交里不止一个文件时要填。", "File path. Needed if the submission has several."),
			search: S("在文件里找的字。", "Text to find in the file."),
			cursor: { anyOf: [{ type: "integer", minimum: 1 }, STRING], description: ["上一页的 cursor。", "cursor from the previous page."] },
			limit: I("最多几行。", "Maximum lines."),
		}),

	write("office_letter_send", "letter.send",
		"写信。只是说“收到”的信不用发。下一步是你自己的就接着做。Work 做完了不用写信汇报，交付时邮局会通知派活的人，证据补到 Work 上。回执里的 wakes 是这封信叫醒了谁。",
		"Write a letter. Don't send one that only acknowledges. If the next step is yours, carry on. Don't report finished Work by letter: publishing it tells whoever assigned it, and evidence goes on the Work. wakes in the result is who this letter woke.", {
			to: S("信箱或 @岗位，用 office_lookup 查。回给原发件人时不用填。", "Mailbox or @position from office_lookup. Omit to reply to the sender."),
			subject: S("事由，一行。", "Subject, one line."),
			intent: S("写新信必填。只是答复的回信不用填：对方要过答复就会叫醒他，否则不叫醒。回信里要对方接着办事，填 request。fyi：不叫醒，对方有空再看。notify：叫醒对方来看，不用回。request：叫醒，对方要办事或答复。", "For a new letter. Leave it out of a reply that only answers: that wakes the recipient if they asked for an answer, and otherwise does not. A reply that gives them something to do is a request. fyi: wakes nobody, read whenever. notify: wakes them to read, no reply owed. request: wakes them, they must act or answer.", { enum: ["fyi", "notify", "request"] }),
			need: S("只有 request 用，可不填：要对方办什么、答什么，一行。回信不填就是不用再回。", "request only, optional: what they must do or answer, one line. A reply without it owes nothing back."),
			body: S("先写结论，附 Work 或成果编号。", "Conclusion first, with the Work or artifact reference."),
			reply_to: S("要回的信。回给原发件人后，原信自动归档。", "The letter you answer. It is filed once its sender gets the reply."),
			keep_open: B("原信的事还没完，先不归档。", "The original still needs action; keep it open."),
			cc: A(STRING, "抄送的信箱或 @岗位，不叫醒。", "Mailboxes or @positions to copy; not woken."),
			operation_ref: OPERATION_REF,
		}, ["subject", "body"]),
	read("office_letter_list", "letter.read",
		"列收件箱，新的在前，默认个人箱。delivery_unresolved 的信不要自己重发。",
		"List an inbox, newest first; yours by default. Never resend delivery_unresolved letters yourself.", {
			target: S("@岗位或信箱。", "@position or mailbox."),
			include_archived: B("包括已归档的。", "Include archived letters."),
			cursor: CURSOR,
			limit: LIMIT,
		}),
	read("office_letter_read", "letter.read",
		"读一封信。读过不等于办完。", "Read a letter. Reading is not handling it.", {
			letter_id: LETTER,
			target: S("信在哪个信箱，读别人获批的信时填。", "Its mailbox, when reading someone else's letter by approval."),
			include_archived: B("已归档的也读。", "Read it even if archived."),
			cursor: I("长信续读：上一页的 body_page.cursor。", "For long letters: body_page.cursor from the previous page."),
			limit: I("每页字数，默认 8000，最多 20000。", "Characters per page, default 8000, at most 20000."),
		}, ["letter_id"]),
	write("office_letter_revise", "letter.revise",
		"投递开始前，改或撤回自己发的信。", "Change or retract a letter you sent, before delivery begins.", {
			letter_id: LETTER,
			to: S("主送收件人。", "The direct recipient."),
			content_version: I("信的版本，新信是 1。", "Its version; a new letter is 1.", { minimum: 1 }),
			retract: B("撤回这封信。", "Retract the letter."),
			subject: S("新事由。", "New subject."),
			need: S("新的行动要求，仅告知填 FYI。", "New action, or FYI if none."),
			body: S("新正文。", "New body."),
		}, ["letter_id", "to", "content_version"]),
	write("office_letter_archive", "letter.archive",
		"归档来信，只是整理，不算办完，也不通知谁。回过的信会自动归档，通知看过就算结清，都不用再归档。",
		"File a letter. This is only tidying: it handles nothing and notifies nobody. Never needed for letters you answered, which are filed for you, or notices, which are settled once seen.", {
			letter_id: LETTER,
			unit: S("收到它的信箱或 @岗位，不止一处时填。", "The mailbox or @position that received it, if several did."),
		}, ["letter_id"]),

	write("office_request_create", "request.create",
		"提申请：开信箱、上岗、建项目、要权限等。你有权的当场办好，其余送给能批的人。想上岗，先用 office_lookup 找到项目，再提 kind=holder。",
		"Apply for a mailbox, position, project or authority. What you may already do is done at once; the rest goes to whoever can approve it. To take a position, find the project with office_lookup, then use kind=holder.", {
			kind: S("join 开个人信箱，只填 reason。holder 任职。project 建项目。project_archive 归档或恢复项目。manager 让已有岗位管它的项目，或不再管。retire 撤岗。deactivate 归档个人信箱。unbind 解除会话绑定。pause、resume 暂停或恢复某个会话收信，暂停时信留着、不叫醒。workspace 登记、改指或移除工作区。read_mail 读别人的信。broadcast 广播。",
				"join: open a personal mailbox, reason only. holder: appoint. project: create. project_archive: archive or restore. manager: make an existing position manage its project, or stop. retire: close a position. deactivate: archive a personal mailbox. unbind: release a session. pause, resume: hold a session's mail without waking it, or let it through again. workspace: register, repoint or remove a project's folder. read_mail: read someone's letters. broadcast: announce.",
				{ enum: ["join", "holder", "project", "project_archive", "manager", "retire", "deactivate", "unbind", "pause", "resume", "workspace", "read_mail", "broadcast"] }),
			target: S("holder、deactivate：个人信箱，unbind：绑定编号，pause、resume：信箱或 @岗位，不填都指自己。project、manager：经理岗位。project_archive：项目。read_mail：信箱。workspace：工作区名。broadcast：标题。",
				"holder, deactivate: a mailbox; unbind: a binding ID; pause, resume: a mailbox or @position; each defaults to you. project, manager: the manager position. project_archive: the project. read_mail: the mailbox. workspace: its name. broadcast: the title."),
			reason: S("理由。", "Why."),
			position: S("holder、retire：岗位名。", "holder, retire: the position."),
			params: { type: "object", description: [
				"project：{name, workspace_refs, description?, visibility?}。project_archive：{archived}。manager：{manager:false} 表示不再管。retire：{cancel_work?}。workspace：{path, project_ref?}，改指已有的加 expected_path 写原路径，移除填 {project_ref, remove:true}，不删文件。read_mail：{letter_ids}。broadcast：{body}。",
				"project: {name, workspace_refs, description?, visibility?}. project_archive: {archived}. manager: {manager:false} to stop. retire: {cancel_work?}. workspace: {path, project_ref?}, plus expected_path (the current path) to repoint one, or {project_ref, remove:true} to remove one; files stay. read_mail: {letter_ids}. broadcast: {body}."] },
			create: { type: "object", description: [
				"holder 要新建岗位时填。已有项目的岗位：{position:{project_ref:\"prj-2\"}}，经理岗写 {position:{project_ref:\"prj-2\", manager:true}}，组织岗位 project_ref 填 null。连项目一起建：position=promo.lead，create={position:{}, project:{name:\"推广\", owner_ref:\"promo.lead\", workspace_refs:[\"promo\"]}}。",
				"For holder, to create the position. In an existing project: {position:{project_ref:\"prj-2\"}}, or {position:{project_ref:\"prj-2\", manager:true}} if it manages the project; project_ref null for an organization role. With its project: position=promo.lead, create={position:{}, project:{name:\"Promotion\", owner_ref:\"promo.lead\", workspace_refs:[\"promo\"]}}."] },
			operation_ref: OPERATION_REF,
		}, ["kind", "reason"]),
	read("office_request_list", "request.list",
		"列自己的申请和你能批的申请。", "Your requests, and those you can decide.", {
			state: S("默认 pending。", "Defaults to pending.", { enum: ["all", "pending", "done", "refused", "withdrawn", "revoked"] }),
			limit: I("每页条数。", "Page size.", { minimum: 1, maximum: 100 }),
			cursor: I("上一页的 next_cursor。", "next_cursor from the previous page.", { minimum: 1 }),
		}),
	write("office_request_decide", "request.decide",
		"处理送到你这里的申请，或收回自己的。", "Decide a request sent to you, or take back your own.", {
			request_ref: S("申请编号。", "Request ID."),
			decision: S("approve 批准，refuse 拒绝，escalate 交上一级，withdraw 收回自己的申请，revoke 撤销已批的读信。",
				"approve; refuse; escalate to the next tier; withdraw your own; revoke an approved read_mail.",
				{ enum: ["approve", "refuse", "escalate", "withdraw", "revoke"] }),
			reason: S("理由。", "Why."),
			expected_version: I("你看到的申请版本。", "The request version you read."),
		}, ["request_ref", "decision"]),
	write("office_handover_return", "handover.return",
		"交还自己的岗位。信、Work 和待办留在岗位上。", "Give up a position you hold. Its mail, Work and to-dos stay with it.",
		{ position: POSITION }, ["position"]),
	write("office_coord_respond", "coord.respond",
		"答复 Work 受阻的通知，或说某个会话出事的提醒。", "Answer a notice that a Work is blocked, or an alert about a session.", {
			item: S("通知的信件编号。", "The notice's letter ID."),
			choice: S("受阻：handle 自己接手，delegate 交回承办人，wait 继续等。会话出事（停下、出错、中断、命令卡住、没额度）：continue 叫它继续，pause 暂停它没做完的 Work。",
				"Blocked: handle it yourself, delegate to the assignee, or wait. A session in trouble (stopped, failed, interrupted, hung command, out of quota): continue wakes it to carry on, pause puts its unfinished Work on hold.",
				{ enum: ["handle", "delegate", "wait", "continue", "pause"] }),
			reason: S("理由。", "Why."),
			deadline: I("wait 必填：等到什么时候，Unix 秒。", "Required for wait: until when, in Unix seconds."),
		}, ["item", "choice"]),

	read("office_position_profile", "position.profile",
		"看岗位职责，以及你能不能改。", "A position's duties, and whether you may edit them.", { position: POSITION }, ["position"]),
	write("office_position_duties_set", "position.duties.set",
		"更新岗位职责，在任的人会收到通知。", "Replace a position's duties. Its holder is told.", {
			position: POSITION,
			duties: A(STRING, "完整的新职责。", "The full new list."),
			expected_duties: A(STRING, "office_position_profile 读到的职责，原样填。", "The list from office_position_profile, unchanged."),
		}, ["position", "duties", "expected_duties"]),
	read("office_position_knowledge_read", "knowledge.read",
		"读岗位经验。", "Read a position's knowledge.", {
			position: POSITION,
			version: I("看某个旧版本。", "Read an older snapshot.", { minimum: 1 }),
		}, ["position"]),
	write("office_position_knowledge_update", "knowledge.update",
		"维护岗位经验，改之前先读。", "Maintain a position's knowledge. Read it before editing.", {
			position: POSITION,
			action: { type: "string", enum: ["add", "replace", "remove", "restore"] },
			id: S("replace、remove：条目号，如 K3。", "replace, remove: the entry, e.g. K3."),
			text: S("add、replace：正文。", "add, replace: the text."),
			section: S("主题。", "Topic heading."),
			why: S("来由，比如哪次事故。", "The incident or reason behind it."),
			use_for: S("general 通用，plan 派工时，execute 做事时，review 审核时。", "general, or when you plan, execute or review Work.", { enum: ["general", "plan", "execute", "review"] }),
			when: A(STRING, "只用于这些项目（prj-3）或路径（office/lib）。general 留空，plan 只看项目。",
				"Only for these projects (prj-3) or paths (office/lib). Empty for general; plan matches projects only.", { maxItems: 8 }),
			expected_version: I("replace、remove：条目的版本。restore：岗位当前版本。", "replace, remove: the entry's version. restore: the position's current version.", { minimum: 0 }),
			to_version: I("restore：要恢复的版本。", "restore: the snapshot to restore.", { minimum: 1 }),
		}, ["position", "action"]),

	read("office_usage_read", "usage.read",
		"看自己或项目的模型用量。", "Model usage, yours or a project's.", {
			project_ref: S("看这个项目，不填看自己。", "This project; omit for yourself."),
			group_by: S("binding 按会话分组。", "binding groups by session.", { enum: ["binding"] }),
			limit: LIMIT,
			cursor: CURSOR,
		}),
	read("office_release_status", "release.status",
		"看各窗口加载的邮局版本、额度和投递情况。outdated=true 的还在用旧版，要重开；running=false 的进程已退出，不用管。", "Which Office version each window loaded, with quota and delivery state. outdated=true still runs an old version and needs reopening; running=false has exited and can be ignored.", {
			project_ref: S("管多个项目时填。", "Needed if you manage several projects."),
		}),
	read("office_resource_list", "resource.inventory",
		"列本机 Skills 和 MCP。", "List local Skills and MCP servers.", {
			project_ref: PROJECT,
			workspace_ref: S("只看这个工作区。", "Only this workspace."),
		}),
	write("office_resource_set", "resource.visibility",
		"开关一个本机 Skill 或 MCP。若提示归档的工作区离线，接回后再关一次。",
		"Turn a local Skill or MCP server on or off. If told an archived workspace is offline, reconnect it and disable again.", {
			resource_id: S("资源编号。", "Resource ID."),
			host: S("shared 表示全部，或单个宿主：codex、claude、pi、opencode、dsh、agy。", "shared for all, or one of codex, claude, pi, opencode, dsh, agy."),
			enabled: B("要开还是关。", "The state you want."),
			expected_enabled: B("现在是开还是关。", "The state you see now."),
			project_ref: PROJECT,
			workspace_ref: S("只管这个工作区。", "Only this workspace."),
		}, ["resource_id", "host", "enabled", "expected_enabled"]),
];

export const TOOL_NAMES = OFFICE_TOOLS.map((t) => t.name);

//: Until the session's own language is known, a host registers its tools in this one.
export const DEFAULT_LOCALE = "en";
export const isLocale = (loc) => loc === "zh" || loc === "en";
export const normLocale = (loc) => isLocale(loc) ? loc : DEFAULT_LOCALE;
const index = (locale) => normLocale(locale) === "en" ? 1 : 0;

/** A schema in one language. `description` is also a field name in some schemas, so only a pair is text. */
function localize(node, idx) {
	if (Array.isArray(node)) return node.map((n) => localize(n, idx));
	if (!node || typeof node !== "object") return node;
	return Object.fromEntries(Object.entries(node).map(([k, v]) =>
		[k, k === "description" && Array.isArray(v) ? v[idx] : localize(v, idx)]));
}

/** The shared tool catalog in one language. */
export const toolSpecs = (locale = DEFAULT_LOCALE) => OFFICE_TOOLS.map((t) => localize(t, index(locale)));

const MANAGER = ["你是邮局里的经理 %s。", "You are a manager in Office: %s. "];
const IF_MANAGER = ["经理看这里：", "For managers: "];
const WORKFLOW = [
	"Work 是你和用户共用的待办清单，用户在 App 里看着它。没记进去的活，用户看不到，换会话也接不上。所以用户提了要改、要查、要做的事：1. 先用 office_work_create 记下来，objective 用用户的话。parent_work_ref 填这是为哪件做的：测试、审核、安装、再跑一轮、补修、他看过成果要的修改，都挂在原来那件大 Work 下面，它做完了也照样挂，以后才查得到每一步是为了什么；清单上看不到就用 office_work_list(query) 找。他要的新事填 new。要以后做的加 planned=true。2. 再动手。查资料、读很多材料的活派给临时工，和子代理一样，不占你的上下文：小 Work 加 temporary=true。互不相干的一次派几件，派出去的不用自己再做，没别的事就结束本轮，回执会叫醒你。自己几分钟能做完的不要派：派一次要写任务、等回执、读结果，比自己做还费。3. 做完用 office_work_publish(work_ref, note, final=true) 结掉，清单上时机到了的接着做。设计、代码、判断自己做，整套回归交常驻助理。审核退回的在原单上改。周期检查等人决定时可暂停。",
	"Work is the to-do list you share with the user, who watches it in the App. Unrecorded work is invisible to them and lost to the next session. So for every task they give you, even a small fix: 1. Start with office_work_create, objective in their words. parent_work_ref says what it is for: a test, review, install, another run, a fix, or a change they ask for after seeing the result goes under the big Work it serves, even a finished one, so anyone can later see what each step was for. If it is not on the list, find it with office_work_list(query). Use new for a new thing they want. Use planned=true for what must wait. 2. Do the task. Research and reading-heavy chores go to a temporary worker, like a subagent, to save your context: a small Work with temporary=true. Send independent ones together and leave that part to them. With nothing else to do, end the turn; the receipt wakes you. Do not hand off what you can finish in a few minutes: each handoff costs you a brief, a wait and a read. 3. Finish with office_work_publish(work_ref, note, final=true), then pick up what is now ready on the list. Keep design, code and judgement. Full regression goes to a standing assistant. A returned delivery is fixed on the same Work. Pause recurring checks while waiting for a decision.",
];

/** The guidance for someone Office knows to be a manager, or "" for anyone else. Naming the position is what makes it followed. */
export function managerInstructions(locale, context) {
	const idx = index(locale);
	const seats = context?.capabilities?.management ? context.positions.map((p) => "@" + p.role).join(", ") : "";
	return seats && MANAGER[idx].replace("%s", seats) + WORKFLOW[idx];
}

/** The same for a host that tells the model once at startup, when Office may not know the session yet. */
export const startupInstructions = (locale, context) =>
	managerInstructions(locale, context) || IF_MANAGER[index(locale)] + WORKFLOW[index(locale)];
