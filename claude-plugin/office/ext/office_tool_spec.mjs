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

export const OFFICE_TOOLS = [
	read("office_whoami", "office.context",
		"查看身份、岗位、职责、权限、额度和收信状态。",
		"Your identity, positions, duties, authority, quota and mail delivery.", {
			include_todo: B("附上现在能动手的 Work。", "Also list Work you can act on now."),
		}),
	read("office_lookup", "office.lookup",
		"查项目、经理和能写信的地址。给出项目可查它的子项目、岗位和 Work 参与人，你管理的项目还会给项目文件夹的名字。",
		"Find projects, managers and mail addresses. Name a project for its sub-projects, positions and Work participants, plus its project folders if you manage it.", {
			query: S("信箱、@岗位、项目名开头，或 manager；填“未任职”列出还没有岗位的会话。", "A mailbox, @position, start of a project name, or manager. \"no position\" lists the sessions that have yet to get one."),
			project_ref: S("项目编号，如 prj-1。", "Project ID, e.g. prj-1."),
			roster: B("列出项目名册。", "List the project roster."),
		}),

	write("office_work_create", "work.create",
		"在和用户共用的待办清单里记一件：有好几步的、要交出东西的、要等的、交给别人的。用户要的新事是大 Work；为它做的（测试、安装、补修、他看过后要的修改）是挂在下面的小 Work，它做完了也照样挂。审核不另记一件，填 reviewer。同样的活再做一次不新建：在原来那件上再来一轮，要定时做就给它设 recurrence。",
		"Add to the to-do list you share with the user a job that has several steps, hands something over, must wait, or is for someone else. A new thing they want is a big Work; what is done for it (a test, install, fix, a change they ask for after seeing it) is a small Work under it, even once it is done. A review is no Work of its own: name a reviewer. The same job done again is no new Work but another round of the one it has; for rounds by the clock, give that one a recurrence.", {
			project_ref: S("管多个项目时填，如 prj-1。交给下面的子项目时不用填，看 assignee 在哪个项目。", "Needed only if you manage several projects, e.g. prj-1. Not for a sub-project: whoever does it decides which."),
			parent_work_ref: S("这是为哪件大 Work 做的，填它的编号，做完的也行；不记得就先用 office_work_list(query) 找。用户要的新事填 new，接着做过的哪件来的，把那件写进 references。派给别人时，回执回到那里。",
				"The big Work this is for, by ID, even a finished one; look it up with office_work_list(query) if unsure. new for a new thing they want; if it follows from earlier Work, name that in references. If someone else does it, the receipt goes there."),
			objective: S("用户的原话，让他一眼认出。派给助手时写要做的事。",
				"The user's own words, so they recognise it. For a helper, the job to do."),
			assignee: S("谁来做。不填就是自己；temporary 是临时工，用户在 App 里设了才有；要换别的宿主就写 temporary codex，后面可加模型和思考强度（查某个 Git 版本时加引用 git:<完整 SHA>）；交给别人填员工或只有一人在岗的岗位。",
				"Defaults to you. temporary is a temporary worker, if the user has set one up in the App; to use another host than the one set, temporary codex, then optionally a model and thinking level. To check a Git revision, add a git:<full SHA> reference. Or name a person, or a role with exactly one holder."),
			reviewer: S("默认 none，小活不用审。做出来的东西要别人点头（如改代码），就在做它的这件上填那个人或岗位，不另建一件请他审，也不写信；已经做好的，连 result 一起填，当场送审。要用户签收才填 boss。",
				"Default none; small jobs need no review. If someone must pass what is made, such as a code change, name them here, on the Work that makes it, not in a letter or a Work of its own. Already made: give result too, and it goes to them at once. boss only for the user's sign-off."),
			planned: B("先记下，以后用 office_work_update 开工。", "Record it now and start it later with office_work_update."),
			recurrence: loose(
				"定时重复，到点邮局自动开下一轮：{interval:秒}；{at:{time:'09:00'}} 每天；{at:{time:'09:00',days:[0,3]}} 只在周一和周四，周一为 0；不按这台电脑的时区才填 timezone。加 report_every:轮数 或 report_at（写法同 at）就定期汇总，不填只在出问题时告诉 recipient，默认项目经理岗位。",
				"Repeat by the clock; Office opens the next round when it is due: {interval:seconds}; {at:{time:'09:00'}} every day; {at:{time:'09:00',days:[0,3]}} Mondays and Thursdays only, Monday=0; timezone only if not this computer's. report_every:rounds or report_at (written like at) adds a regular digest; otherwise only problems are told to recipient, by default the project manager position."),
			result: S("已经做完才来记的：写做成了什么、文件在哪，直接记成已完成，填了 reviewer 就送审，不用再交付。没做完的、派给别人的不填。",
				"For a job you have already finished: what came of it, and where any file is. It is recorded as done, or goes to the reviewer you name, with nothing left to deliver. Leave it out if the job is unfinished or someone else's."),
			acceptance: S("怎样算做好。容易理解不一致时给个检查办法。", "What a usable result looks like, with a check if it could be read differently."),
			references: A({ anyOf: [STRING, RESOURCE] }, "用到的东西：文件或网址的位置，别的 Work 就写编号（如 prj-1/W3）：接着它做的、用到它成果的都写上，成果会一起给做的人，用户在图上看得到这件是从哪来的。要加说明写 {resource, note}。",
				"What this builds on: where a file or page is, or another Work by its ID, e.g. prj-1/W3, if this follows from it or uses its result. Whoever does the job gets that result, and the user sees on the map where this came from. {resource, note} says more."),
			project_folder: S("项目有多个项目文件夹时选一个，填名字，如 repo/app。", "Which project folder to deliver to if the project has several; a name such as repo/app."),
			operation_ref: OPERATION_REF,
		}, ["objective", "parent_work_ref"]),
	write("office_work_update", "work.update",
		"改一件没结束的 Work，一次一个 action。做完的可以用 again 再来一轮；已结束的别的只能改 parent_work_ref 和 references。",
		"Change an open Work, one action per call. A finished one can be done again with again; otherwise closed Work takes only parent_work_ref and references.", {
			work_ref: S("Work 编号，如 prj-1/W17。只改 parent_work_ref 时可以一次写几件，用逗号隔开。",
				"Work ID, e.g. prj-1/W17. Several, separated by commas, when only parent_work_ref changes."),
			expected_version: I("改目标或验收、schedule、cancel：office_work_get 给的 work_version。本会话读过就不用填。",
				"objective, acceptance, schedule, cancel: work_version from office_work_get. Omit if this session has read the Work.", { minimum: 1 }),
			action: S("assign 换人做，start 开工，again 做完的再来一轮：同样的活，只是这次内容不同，原来做的人或临时工接着做；要做的是别的东西就另建 Work；自己一轮接一轮做的，交付时填 next_round 更省，不用再调这个，reviewer 定审核人，没审过就做完的也行，当场送审，edit 改目标、验收或归属，references 改资料和关系，wait 等待，continue 不再等，cancel 取消，定时的就是以后不再做，schedule 让它定时重复（做完的也行），或改时间、暂停，withdraw 撤回自己待审的提交。",
				"assign; start a planned Work; again: the same job once more with other content, by whoever did it, a temporary worker too (something else to make is a Work of its own; going round after round yourself, give next_round when you deliver and skip this); reviewer: who reviews it, a finished unreviewed Work too, which goes to them at once; edit the goal, acceptance or parent; references (materials and links); wait; continue, to stop waiting; cancel, which for a repeating one means no more rounds; schedule: have it repeat by the clock, a finished one too, or change or pause that; withdraw your submission before it is reviewed.",
				{ enum: ["assign", "start", "again", "reviewer", "edit", "references", "wait", "continue", "cancel", "schedule", "withdraw"] }),
			sub_ref: S("withdraw：要撤回的提交编号，如 prj-1/W17/S2。", "withdraw: the submission, e.g. prj-1/W17/S2."),
			assignee: S("assign、schedule：谁来做，写法同 office_work_create。assign 给 temporary 会马上开工。again：这次换人做才填。", "assign, schedule: who does it, as in office_work_create. Assigned to temporary, it starts at once. again: only if someone else does it this time."),
			parent_work_ref: S("edit：它是为哪件大 Work 做的，做完的也行；new 让它自己成为大 Work。", "edit: the big Work it is for, even a finished one; new makes it a big Work itself."),
			recurrence: loose("schedule：写法同 office_work_create；{paused:true/false} 暂停或恢复，停几天就加 until:'2027-01-04'，到那天自己接着做；{skip_round:true} 不要正在做的这一轮，等下一次；{stop:true} 不再重复，手上这一轮照常做完。",
				"schedule: written as in office_work_create; {paused:true|false} pauses or resumes; for a few days only, add until:'2027-01-04', and it goes on by itself from that day; {skip_round:true} drops the round under way and waits for the next time; {stop:true} has it repeat no more, and a round under way is still finished."),
			project_folder: S("assign：交付到哪个项目文件夹，填名字。", "assign: the name of the project folder to deliver to."),
			reviewer: S("reviewer：审核人或 none。again：这一轮换人审才填，不用审填 none。", "reviewer: a reviewer or none. again: only if someone else reviews this round, or none if it needs no review."),
			objective: S("edit：新目标。", "edit: the new goal."),
			acceptance: S("edit：新的验收要求。", "edit: the new acceptance."),
			add: A({ anyOf: [STRING, RESOURCE] }, "references、again：要加的材料和关系，写法同 office_work_create 的 references。",
				"references, again: what to add, written as references in office_work_create."),
			remove: A({ anyOf: [STRING, RESOURCE, object({ relation_id: { type: "integer", minimum: 1 } }, ["relation_id"])] },
				"references：要移除的，写法同 add；一段关系也可以写 {relation_id}。",
				"references: what to remove, written as in add, or {relation_id} for one link."),
			note: S("again：这一轮要做什么，必填。wait、continue、cancel：原因或说明。", "again: what to do this time, required. wait, continue, cancel: why."),
			on: S("wait：现在在等什么：人、资料，或 Work 编号，如 prj-1/W17（它做完就自动不等了）。", "wait: what for: a person, a material, or a Work ID such as prj-1/W17 (ends by itself when that is done)."),
		}, ["work_ref", "action"]),
	write("office_work_publish", "work.publish",
		"存稿或交付成果。final=true 正式交付，邮局把说明送给审核人或派活的人，不用另写信。退回后在原 Work 改好再交。",
		"Save a draft or deliver. final=true delivers, and Office sends your note to the reviewer or whoever assigned it; no letter needed. After a return, fix it on the same Work.", {
			work_ref: WORK,
			expected_version: WORK_VERSION,
			files: A({ anyOf: [STRING, object({ path: STRING, op: { type: "string", enum: ["write", "delete"] } }, ["path"])] },
				"要交的文件，路径相对这件 Work 的项目文件夹，如 export.py。删除用 {path, op:\"delete\"}。没有文件就不填，结论写在 note。",
				"Paths relative to this Work's project folder, e.g. export.py. Delete with {path, op:\"delete\"}. With no file, leave it out and put the result in note."),
			note: S("先说这版能直接用什么，再说怎么验的、还有什么没解决。", "What is ready to use, how it was checked, and what is unresolved."),
			final: B("true 正式交付，否则只存稿。还在待审时再交一次，就换掉上一份。", "true delivers; otherwise only a draft is saved. Delivering again while it is under review replaces what you sent."),
			next_round: S("交了这一轮、你在这件上还要接着做就填：下一轮做什么，可以是再来一遍，也可以是审过以后的真跑、放行。一次调用，这一轮交付、下一轮开工；有审核人的，通过了才开。最后一轮不填。",
				"If you still have more to do on this Work after this delivery: what the next round is to do, be it the same once more or what follows the review, such as a real run or a release. One call delivers this round and opens the next; with a reviewer, once this one is accepted. Leave it out on the last round."),
			issue: B("定时的 Work 才填：这一轮发现了要经理处理的问题，马上叫他。", "Work that repeats by the clock only: this round found a problem the manager must act on, so wake them now."),
		}, ["work_ref"]),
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
		"查 Work；填 query 时做完的也一起找。role=managed 加项目可看管理清单和统筹经验。",
		"Find Work; with query, finished Work too. role=managed with a project adds its planning notes.", {
			role: S("assigned 我承办，review 待我审，managed 我管理，all 全部可见。", "Assigned to you, for your review, managed by you, or all visible.",
				{ enum: ["assigned", "review", "managed", "all"] }),
			project_ref: PROJECT,
			top_level: B("只列大 Work，配 role=all。", "Big Work only, with role=all."),
			state: S("不填时列没结束的；填了 query 就全找。", "Defaults to open Work, or to all of it with query.", { enum: ["Planned", "Active", "Submitted", "Done", "Cancelled"] }),
			query: S("目标里的字，或 Work 编号。", "Words in the objective, or a Work ID.", { minLength: 1, maxLength: 200 }),
			cursor: CURSOR,
			limit: LIMIT,
		}),
	read("office_work_get", "work.get",
		"打开一件 Work，看目标、材料和可用动作。回执已经答了问题就不用再打开。复审时把 review_compare_to 交给 office_work_read 看改动。",
		"Open a Work: goal, materials and available actions. No need when a receipt already answers. For re-review, pass review_compare_to to office_work_read.", {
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
		"写信。只说“收到”的不用发；Work 做完不用写信汇报，交付时邮局会通知。回执里的 wakes 是这封信叫醒了谁。",
		"Write a letter. Skip one that only acknowledges; finished Work needs no report, as delivering it tells them. wakes in the result is who it woke.", {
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
		"读一封信。", "Read a letter.", {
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
			intent: S("改成叫醒对方还是不叫醒，写法同 office_letter_send。", "Whether it wakes them, as in office_letter_send.", { enum: ["fyi", "notify", "request"] }),
			need: S("要对方办什么、答什么，一行。", "What they must do or answer, one line."),
			body: S("新正文。", "New body."),
		}, ["letter_id", "to", "content_version"]),
	write("office_letter_archive", "letter.archive",
		"归档来信，不通知任何人。请求信回信或归档就算办完，回信时会自动归档；通知和告知送到就算办完，不用归档。",
		"File a letter; nobody is told. A request is done once answered or filed, and answering files it; a notice or FYI is done once delivered.", {
			letter_id: LETTER,
			target: S("收到它的信箱或 @岗位，不止一处时填。", "The mailbox or @position that received it, if several did."),
		}, ["letter_id"]),

	write("office_request_create", "request.create",
		"提申请：开信箱、上岗、建项目、要权限等。你有权的当场办好，其余送给能批的人。想上岗，先用 office_lookup 找到项目，再提 kind=holder。",
		"Apply for a mailbox, position, project or authority. What you may already do is done at once; the rest goes to whoever can approve it. To take a position, find the project with office_lookup, then use kind=holder.", {
			kind: S("join 开个人信箱；holder 任职；project 建项目，还没有的经理岗位一起建好；project_archive 归档或恢复项目；project_parent 把项目放到另一个项目下面，或拿出来；manager 让岗位管或不再管项目；retire 撤岗（先把它的 Work 和审核交代好）；deactivate 归档个人信箱；unbind 下线会话；pause、resume 暂停、恢复收信；project_folder 登记、改指或移除项目文件夹；read_mail 读别人的信；broadcast 全员公告。",
				"join a personal mailbox; holder appoints; project creates one, with its manager position if that is new; project_archive archives or restores; project_parent puts a project under another, or takes it out; manager makes a position manage its project or stop; retire closes a position (settle its Work and reviews first); deactivate archives a mailbox; unbind takes a session offline; pause, resume its mail; project_folder adds, repoints or removes one; read_mail reads someone's letters; broadcast tells everyone.",
				{ enum: ["join", "holder", "project", "project_archive", "project_parent", "manager", "retire", "deactivate", "unbind", "pause", "resume", "project_folder", "read_mail", "broadcast"] }),
			target: S("holder、pause、resume：信箱或 @岗位，deactivate：个人信箱，unbind：绑定编号，不填都指自己。manager：岗位。project：经理岗位，不填就按项目名起一个。project_archive、project_parent：项目。read_mail：信箱。project_folder：它的名字。broadcast：标题。",
				"holder, pause, resume: a mailbox or @position; deactivate: a mailbox; unbind: a binding ID; each defaults to you. manager: the position. project: its manager position; left out, one is named after the project. project_archive, project_parent: the project. read_mail: the mailbox. project_folder: its name. broadcast: the title."),
			reason: S("理由。", "Why."),
			position: S("holder、retire：岗位名。", "holder, retire: the position."),
			params: { type: "object", description: [
				"project：{name, project_folders:[名字], parent_project_ref?, holder?, description?, visibility?}；文件夹要先用 project_folder 登记好。填 parent_project_ref 就是建子项目：在你管的项目下面当场建好，不填文件夹就带上它现有的。holder 写谁来当经理，不填就是你。project_archive：{archived}。project_parent：{parent_project_ref}，填 null 就拿出来。manager：{manager:false} 表示不再管。retire：{cancel_work?}。project_folder：{path, project_ref?}，改指已有的加 expected_path 写原路径，移除填 {project_ref, remove:true}，不删文件。read_mail：{letter_ids}。broadcast：{body}。",
				"project: {name, project_folders:[names], parent_project_ref?, holder?, description?, visibility?}; register the folders with project_folder first. parent_project_ref makes it a sub-project: under a project you manage it is done at once, with the folders that one has now unless you name some. holder is who is to manage it, you if left out. project_archive: {archived}. project_parent: {parent_project_ref}, null to take it out. manager: {manager:false} to stop. retire: {cancel_work?}. project_folder: {path, project_ref?}, plus expected_path (the current path) to repoint one, or {project_ref, remove:true} to remove one; files stay. read_mail: {letter_ids}. broadcast: {body}."] },
			create: { type: "object", description: [
				"holder 要新建岗位时填。已有项目的岗位：{position:{project_ref:\"prj-2\"}}，经理岗写 {position:{project_ref:\"prj-2\", manager:true}}，组织岗位 project_ref 填 null。",
				"For holder, to create the position. In an existing project: {position:{project_ref:\"prj-2\"}}, or {position:{project_ref:\"prj-2\", manager:true}} if it manages the project; project_ref null for an organization role."] },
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
	write("office_coord_respond", "coord.respond",
		"答复 Work 卡住的通知，或说某个会话出事的提醒。", "Answer a notice that a Work is stuck, or an alert about a session.", {
			item: S("通知的信件编号。", "The notice's letter ID."),
			choice: S("continue 让它接着做。pause：卡住的 Work 照旧等，你来解决；会话出事的，把它没做完的 Work 标成等待。",
				"continue: it carries on. pause: a stuck Work keeps waiting while you sort it out; for a session in trouble, its unfinished Work goes on hold.",
				{ enum: ["continue", "pause"] }),
			reason: S("理由。", "Why."),
			deadline: I("pause 卡住的 Work 时可选：到时还在等就再提醒你一次，Unix 秒。", "Optional when pausing a stuck Work: one more reminder if it is still waiting by then, in Unix seconds."),
		}, ["item", "choice"]),

	read("office_position_profile", "position.profile",
		"看岗位职责，以及你能不能改。", "A position's duties, and whether you may edit them.", { position: POSITION }, ["position"]),
	write("office_position_update", "position.duties.set",
		"改岗位职责，或交还自己的岗位。", "Change a position's duties, or give up one you hold.", {
			position: POSITION,
			action: S("duties 改职责，在任的人会收到通知；return 交还自己的岗位，信、Work 和待办留在岗位上。",
				"duties replaces its duties and tells its holder; return gives up your position, leaving its mail, Work and to-dos with it.",
				{ enum: ["duties", "return"] }),
			duties: A(STRING, "duties：完整的新职责。", "duties: the full new list."),
			expected_duties: A(STRING, "duties：office_position_profile 读到的职责，原样填。", "duties: the list from office_position_profile, unchanged."),
		}, ["position", "action"]),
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
			when: A(STRING, "只用于这些项目，如 prj-3。general 留空。",
				"Only for these projects, e.g. prj-3. Empty for general.", { maxItems: 8 }),
			expected_version: I("replace、remove：条目的版本。restore：岗位当前版本。", "replace, remove: the entry's version. restore: the position's current version.", { minimum: 0 }),
			to_version: I("restore：要恢复的版本。", "restore: the snapshot to restore.", { minimum: 1 }),
		}, ["position", "action"]),

	write("office_project_document", "document.update",
		"项目文档的名单：以后的活要照着做的文件，开活时大家都会看到。用户交来的、你写出来的、干活时看到的，是这种就加，不用先问。只管一件活的报告和清单不加；一两句话的规矩记进岗位经验。",
		"The project's documents: files that later work must follow. Everyone sees the list when they start on Work. Whether the user gave it, you wrote it or you came across it, add such a file without asking. Leave out reports and checklists for a single job; a rule of a sentence or two goes into position knowledge.", {
			action: S("add 加进名单，同名就换成新的；remove 移出名单，不动文件。", "add puts it on the list, replacing one of the same name; remove takes it off and leaves the file.", { enum: ["add", "remove"] }),
			name: S("名字，如“对账方案”。", "Its name, e.g. Refund plan."),
			file: S("add：文件位置。", "add: where the file is."),
			about: S("add：它管什么，做哪些事之前要看。一句话。", "add: what it governs and when to read it, in one sentence."),
			project_ref: S("在多个项目任职时填，如 prj-1。", "Needed only if you hold positions in several projects, e.g. prj-1."),
		}, ["action", "name"]),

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
			project_folder: S("只看这个项目文件夹，填名字。", "Only this project folder, by name."),
		}),
	write("office_resource_set", "resource.visibility",
		"开关一个本机 Skill 或 MCP。项目里只能关掉，或重新跟随全局；全局没开的，项目里不能开。若提示归档项目的文件夹找不到，接回后再关一次。",
		"Turn a local Skill or MCP server on or off. A project can only turn one off or follow the global setting again, not turn on what is off globally. If told the folder of an archived project was not found, reconnect it and turn it off again.", {
			resource_id: S("资源编号。", "Resource ID."),
			host: S("shared 表示全部，或单个宿主：codex、claude、pi、opencode、dsh、agy。", "shared for all, or one of codex, claude, pi, opencode, dsh, agy."),
			enabled: B("要开还是关。", "The state you want."),
			expected_enabled: B("现在是开还是关。", "The state you see now."),
			project_ref: PROJECT,
			project_folder: S("只管这个项目文件夹，填名字。", "Only this project folder, by name."),
		}, ["resource_id", "host", "enabled", "expected_enabled"]),
	write("office_shared_tool_call", "shared_tool.call",
		"运行一个共享工具：各会话做好、登记给大家用的脚本、本地服务或 MCP 工具。有哪些、怎么填、坏了找谁，看 office-shared-tools 这个 Skill；什么都不填则列出全部。",
		"Run a shared tool: a script, local service or MCP tool that a session registered for everyone. The office-shared-tools Skill says which there are, their parameters and who to turn to; with nothing filled in, this lists them.", {
			name: S("工具名。", "Its name."),
			args: loose("它的参数，{参数名:值}。文件写完整路径。", "Its parameters as {name:value}. Write files as full paths."),
			run_id: S("还在跑时，用上次给的编号等结果。", "To wait for a run that is still going: the number you were given."),
		}),
	write("office_shared_tool_register", "shared_tool.register",
		"把你做好、别的会话也用得上的脚本、本地服务或 MCP 工具登记给大家用。登记就是提交申请，管理员或用户批准之前什么都不跑；批准后邮局用 test_args 真跑一次，跑通马上所有会话都能用，结果来信。更新时同一个 name 加 expected_version，只填要改的。",
		"Register a script, local service or MCP tool you made that other sessions could use too. This is the request itself: nothing runs until the admin or the user approves it. Then Office really runs it with test_args; if that works every session can use it, and a letter tells you. To update one, give the same name with expected_version and only what changes.", {
			name: S("小写字母、数字、短横线或下划线，如 say。", "Lowercase letters, digits, hyphens or underscores, e.g. say."),
			description: S("一句话：能做什么，给回什么。", "One sentence: what it does and what it gives back."),
			params: loose("{参数名:{type,description,default?,optional?,enum?}}，没有就不填；MCP 的不用填。",
				"{name:{type,description,default?,optional?,enum?}}. Omit if there are none, and for an MCP tool."),
			run: loose("三选一：{command:[程序,参数…],cwd?}，参数里写 {参数名}，结果打印出来，产出文件就打印完整路径；{url,method?}，参数按 JSON 发；{mcp:[程序,参数…],tool,cwd?}。文件写完整路径，放在长期保留的位置；密钥让脚本自己读。",
				"One of: {command:[program,arguments…],cwd?}, with {name} where a parameter goes; print the result, or the full path of a file it makes. {url,method?}, which gets the parameters as JSON. {mcp:[program,arguments…],tool,cwd?}. Files need full paths in a place that stays; let the script read any key itself."),
			service: loose("要先开着的本地服务才填：{check:开着时能打开的网址,start:[程序,参数…],stop?,cwd?}。没开时邮局会启动它。服务归别的程序管时，stop 写怎么停。",
				"Only if a local service must be running: {check:a URL that opens while it runs,start:[program,arguments…],stop?,cwd?}. Office starts it when it is down. If something else runs the service, stop is how to stop it."),
			maintainer: S("坏了找哪个岗位，自己或专门看着它的别人（登记好时邮局会告诉它）。没人管就不填。",
				"The position to turn to when it breaks: you, or someone else who looks after it (Office tells them when it is registered). Omit if nobody does."),
			test_args: loose("试跑用的参数，也会作为例子给别人看。", "Arguments for the trial run, also shown to others as the example."),
			expected_version: I("更新或删除时填现在的版本。", "To update or remove: its current version.", { minimum: 1 }),
			remove: B("不要了就填 true。", "true removes it."),
		}, ["name"]),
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
// A host may open before anyone can tell whose session it is. Recording the first task brings the rest.
const IF_MANAGER = [
	"如果你是邮局里的经理：有好几步的、要交出东西的、要等的、交给别人的事，先用 office_work_create 记下来，再动手。",
	"If you are a manager in Office: record a job that has several steps, hands something over, must wait or is for someone else with office_work_create first.",
];
const WORKFLOW = [
	"Work 是你和用户共用的待办清单，用户在 App 里看着它。没记进去的活，用户看不到，换会话也接不上。所以这几种要记：有好几步的，要交出东西的（报告、脚本、改产品），要等的，交给别人的。提问、聊天、问你看法、回一条、改一句、顺手改一下，都不用记；接连很多条的，整串记一件就够。%k1. 动手前用 office_work_create 记下来，objective 用用户的话。parent_work_ref 填这是为哪件做的：测试、安装、补修、他看过成果要的修改，都挂在原来那件大 Work 下面，它做完了也照样挂，以后才查得到每一步是为了什么；清单上看不到就用 office_work_list(query) 找。他要的新事填 new，接着哪件来的就写进 references。要以后做的加 planned=true。做完了才想到该记的，带 result 记一次就行。2. 再动手。用户说以后都照这个来的方案、规矩：存成项目里的文件，再用 office_project_document 加进项目文档，接手的会话才看得到。你写出来的、看到的这类文件也加。%h3. 做完用 office_work_publish(work_ref, note, final=true) 结掉，清单上时机到了的接着做。同样的活再做一次、只是这次内容不同（再跑一局、再改一版、下一批），不另建，在原来那件上再来一轮：自己接着做的，交付时用 next_round 写下一轮做什么；要别人再做的，用 office_work_update action=again。设计、代码、判断自己做，整套回归交常驻助理。要别人审的，在做它的那件上填 reviewer，不另建一件；退回的在原单上改。%r",
	"Work is the to-do list you share with the user, who watches it in the App. What is not on it is lost to them and the next session. Questions, chat, opinions, a reply, a rewording and a quick touch need no Work, or one for the whole run. Every other job does: several steps, something to hand over (report, script, product change), waiting, someone else's. %k1. Start with office_work_create, objective in their words. parent_work_ref says what it is for: a test, install, fix or later change goes under the big Work it serves, even a finished one; office_work_list(query) finds it. new: a new thing they want, its source Work in references. planned=true: what must wait. Already done: record it once, with result. 2. Do it. Save a plan or rules for all later work as a file and list it with office_project_document. %h3. Finish with office_work_publish(work_ref, note, final=true), then take what is ready. The same job again (next run, version, batch) is another round, not a new Work: your own, next_round in that call; someone else's, office_work_update action=again. Keep design, code and judgement. Full regression goes to a standing assistant. For review, name a reviewer on that Work. %r",
];

// Rules come along with new Work, but what is done without one is held to them too. Said only when the position has any.
const RULES = [
	"每段对话先用 office_position_knowledge_read 看一遍你岗位的规矩，再做别的，一段对话只看这一次；不记 Work 的活也照着做。",
	"In each conversation, call office_position_knowledge_read first: your position's rules hold for unrecorded jobs too. ",
];
const hasRules = ({ knowledge }) => Boolean(knowledge?.general?.length || Object.keys(knowledge?.others ?? {}).length);

// Which jobs to hand to a temporary worker. Said only when the user has set one up: %m is its model.
const HELP = [
	"帮手有两种。临时工（小 Work 的 assignee 填 temporary）用的是用户专门为这类活选的模型，现在是 %m，用户在 App 里也看得到进展。凡是写清楚就能单独做的活都交给它：调研、核对和挑毛病、从很多文件或网页里收集事实、跑检查或反复跑。你自己的子代理花的是你自己的额度，留给要用到这段对话、要用你自己的工具（比如浏览器）、或者下一步马上要等结果的活。几分钟能做完的自己做。互不相干的一次派几件，派出去的不用自己再做。",
	"A temporary worker (a small Work with assignee=temporary) runs on the model the user picked, now %m. Use it for any self-contained job: research, fault-finding, collecting facts, running checks. Your subagent spends your quota: keep it for what needs this conversation, your own tools such as the browser, or an answer before your next step. Do what takes minutes yourself. Send independent jobs together and leave them to it. ",
];

const RESULT = ["没别的事就结束本轮，结果会叫醒你。", "With nothing else to do, end the turn; the result wakes you."];
// One that joined with `office-cli join` is never woken.
const OWN_MAIL = ["邮局叫不醒你：没别的事就把 office-cli wait 放到后台，再结束本轮，结果来了它就结束。", "Office cannot wake you: with nothing else to do, run office-cli wait in the background and end the turn; it ends when the result comes."];

const workflow = (idx, model, ownMail, rules) => WORKFLOW[idx].replace("%k", () => rules ? RULES[idx] : "")
	.replace("%h", () => model ? HELP[idx].replace("%m", () => model) : "").replace("%r", () => (ownMail ? OWN_MAIL : RESULT)[idx]);

// What other sessions made and this one can use. Named here, explained in the Skill. Claude keeps 2,048 characters of all this.
const SHARED = ["\n这台 Mac 上还有共享工具：%s。要用它们，或用户想让别的会话、别的项目也能用你做的东西，先看 office-shared-tools 这个 Skill。", "\nThis Mac also has shared tools: %s. To use one or share yours, read the office-shared-tools Skill first."];
const NAMES_LIMIT = 75;

function sharedTools(idx, names) {
	if (!names?.length) return "";
	const shown = names.filter((_, i) => names.slice(0, i + 1).join(", ").length <= NAMES_LIMIT);
	return SHARED[idx].replace("%s", () => shown.join(", ") + (shown.length < names.length ? "…" : ""));
}

/** The guidance for someone Office knows to be a manager, or "" for anyone else. Naming the position is what makes it followed. */
export function managerInstructions(locale, context) {
	const idx = index(locale);
	const seats = context?.capabilities?.management ? context.positions.map((p) => "@" + p.role).join(", ") : "";
	return seats && MANAGER[idx].replace("%s", seats) + workflow(idx, context.temporary_worker, context.checks_own_mail, context.positions.some(hasRules));
}

/** What a session Office knows is told in its prompt: how a manager works, and which shared tools there are. */
export const sessionInstructions = (locale, context) =>
	(managerInstructions(locale, context) + sharedTools(index(locale), context?.shared_tools)).trim();

/** The same for a host that tells the model once at startup. No context means Office could not say whose session this is. */
export const startupInstructions = (locale, context) => context ? sessionInstructions(locale, context) : IF_MANAGER[index(locale)];
