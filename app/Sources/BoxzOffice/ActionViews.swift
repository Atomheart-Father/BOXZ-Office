import SwiftUI
import OfficeClient

/// 决策入口的内联面板：编辑 → 发送中 → 完成 / 被拒 / 版本已变 / 未知 / 未连接 / 夹具不能写，各说各的。
/// 只在用户点了按钮之后才出现；没有模态框。
struct ActionBox: View {
    @ObservedObject var desk: DeskModel
    let key: String
    var request: PendingRequest? = nil
    /// 自己有表单的入口被拒后，带着填过的内容重新打开。
    var editAgain: (() -> Void)? = nil

    var body: some View {
        if let a = desk.actions[key] {
            VStack(alignment: .leading, spacing: 10) {
                if case .editing = a.phase { editor(a) }
                else {
                    PhaseLine(phase: a.phase, intent: a.intent)
                    HStack(spacing: 8) {
                        switch a.phase {
                        case .refused(let code, _):
                            if case .decide(_, _, .approve) = a.intent, code == "invalid_request" {
                                Text(tr("请申请人更正申请内容后重新提交。", "The applicant must correct and resubmit this request."))
                                    .font(Theme.Font.small).foregroundStyle(Theme.ink2)
                            } else if case .archive = a.intent {
                                EmptyView()
                            } else if case .batchWindow = a.intent {
                                EmptyView()
                            } else if case .setUp = a.intent {
                                if let editAgain { BoxButton(title: tr("修改并重发", "Edit and resend"), action: editAgain) }
                            } else if case .takeover = a.intent {
                                EmptyView()
                            } else if case .pauseMail = a.intent {
                                EmptyView()
                            } else if case .answerStop = a.intent {
                                EmptyView()                 // 被拒就是这件事已经过去，改了重发也不会成
                            } else if case .decide = a.intent, request == nil {
                                EmptyView()                 // 申请已经不在名单里，没有可改的
                            } else {
                                BoxButton(title: tr("修改并重发", "Edit and resend")) { desk.reeditAction(key) }
                            }
                        case .versionChanged: BoxButton(title: tr("重新读取", "Reload")) { desk.reloadAfterConflict(key) }    // 重新读取后，在新版本上由你重新决定
                        case .unknown, .notConnected: BoxButton(title: tr("重试", "Retry")) { desk.confirmAction(key) }
                        case .done(let d):
                            // 交给子项目的人，就记在子项目里，这一页上没有。
                            if case .setUp = a.intent, let place = d.facts["work_ref"].map(WorkRow.project(of:)), place != desk.currentWorkTab {
                                BoxButton(title: tr("打开 \(desk.projectName(place))", "Open \(desk.projectName(place))")) { desk.workTab = place; desk.cancelAction(key) }
                            }
                        default: EmptyView()
                        }
                        if a.phase != .sending { BoxButton(title: tr("关闭", "Close")) { desk.cancelAction(key) } }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(12)
            .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair))
            .padding(.top, 8)
        }
    }

    @ViewBuilder private func editor(_ a: ActionState) -> some View {
        Text(a.intent.title).font(Theme.Font.bodyBold)
        // The row above already shows what is being decided; only a newer version needs saying.
        if case .decide(let ref, let version, _) = a.intent, request?.ref != ref || request?.version != version {
            Text(tr("申请版本已变化，请重新读取", "The request changed; reload it")).font(Theme.Font.small)
        }
        let keep = if case .cancelWork(_, _, let round) = a.intent {
            round == nil ? tr("保留 Work", "Keep Work") : tr("保留这一轮", "Keep this round")
        } else { tr("取消", "Cancel") }
        if case .cancelWork(_, _, let round) = a.intent {
            Text(a.subject).font(Theme.Font.f14).lineLimit(6).fixedSize(horizontal: false, vertical: true)
            Text(round == nil ? tr("取消后无法恢复，承办人将收到通知。", "This cannot be undone. The assignee will be notified.")
                 : tr("只取消这一轮，前面几轮的结果不变。承办人将收到通知。", "Only this round is cancelled. What the earlier ones delivered stays. The assignee will be notified."))
                .font(Theme.Font.small).foregroundStyle(Theme.ink3)
        }
        if let to = a.intent.recipient {
            Text(tr("收件人 \(to)", "To \(to)")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
            field(tr("主题", "Subject"), text: Binding(get: { desk.actions[key]?.subject ?? "" }, set: { desk.actions[key]?.subject = $0 }), lines: 1)
            let composing = if case .compose = a.intent { true } else { false }
            if composing {
                BoxSegments(title: tr("信件类型", "Letter type"), selection: Binding(get: { desk.actions[key]?.kind ?? .request }, set: { desk.actions[key]?.kind = $0 }),
                            options: LetterKind.allCases.map { ($0, $0.title) })
                Text(a.kind.hint(ownMail: desk.session(at: to)?.primary.checksOwnMail ?? false)).font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
            if a.kind == .request {
                field(composing ? tr("请求事项（必填）", "Requested action (required)")
                                : tr("其他请求事项（选填）", "Further request (optional)"),
                      text: Binding(get: { desk.actions[key]?.need ?? "" }, set: { desk.actions[key]?.need = $0 }), lines: 1)
            }
        }
        if a.intent.needsText {
            let placeholder = switch a.intent {
            case .positionDuties: tr("每行一条职责", "One duty per line")
            case .review(_, _, .accept): tr("意见（选填）", "Comment (optional)")
            case .review: tr("退回原因（必填）", "Reason for returning (required)")
            case .decide, .cancelWork: tr("原因（选填）", "Reason (optional)")
            case .answerStop: tr("附言（选填）", "Note (optional)")
            default: tr("正文（必填）", "Message (required)")
            }
            field(placeholder,
                  text: Binding(get: { desk.actions[key]?.text ?? "" }, set: { desk.actions[key]?.text = $0 }),
                  lines: 3)
        }
        HStack(spacing: 8) {
            BoxButton(title: a.intent.confirmTitle, primary: true, disabled: !desk.book.canSend(key)) { desk.confirmAction(key) }
            BoxButton(title: keep) { desk.cancelAction(key) }
        }
    }

    private func field(_ placeholder: String, text: Binding<String>, lines: Int) -> some View {
        TextField(placeholder, text: text, axis: .vertical)
            .textFieldStyle(.plain).font(Theme.Font.f14).lineLimit(lines...(lines + 3))
            .padding(8)
            .overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair))
    }
}

/// 一笔写的结果（非编辑态）的一行字。动作栏的内联面板和下线确认框共用。
struct PhaseLine: View {
    let phase: ActionPhase
    let intent: Intent
    var body: some View {
        switch phase {
        case .editing, .sending: line(tr("发送中…", "Sending…"), tone: Theme.ink3)
        case .done(let d): Text(intent.doneText(d)).font(Theme.Font.f14)
        case .refused(let code, let message): line(tr("被拒绝  \(code)  \(message)", "Refused  \(code)  \(message)"), tone: Theme.bad)
        case .versionChanged(let v):       // 别人先动过：这一笔没有发生。不自动重发。
            line(tr("版本已变", "Version changed") + (v.map { tr("（当前版本 \($0)）", "(current version \($0))") } ?? "") + tr("  操作未执行", "  The action was not performed"), tone: Theme.bad)
        case .unknown(let d): line(tr("结果未知  \(d)", "Result unknown  \(d)"))
        case .notConnected(let d): line(tr("未连接  \(d)  未发送", "Not connected  \(d)  Not sent"))
        }
    }
    private func line(_ s: String, tone: Color = Theme.ink2) -> some View {
        Text(s).font(Theme.Font.f14).foregroundStyle(tone).fixedSize(horizontal: false, vertical: true)
    }
}

/// 抽屉顶部的两个标签：给你的信 / 待批权限。
struct InboxTabs: View {
    @ObservedObject var desk: DeskModel
    var body: some View {
        HStack(spacing: 8) {
            BoxButton(title: tr("信件", "Letters"), primary: desk.inboxTab == .letters) { desk.inboxTab = .letters }
            BoxButton(title: tr("待批申请", "Pending requests"), primary: desk.inboxTab == .requests) { desk.inboxTab = .requests }
        }
    }
}

/// 待批申请来自服务端；只有显式夹具会标记为模拟数据。
struct RequestList: View {
    @ObservedObject var desk: DeskModel
    var body: some View {
        VStack(alignment: .leading) {
        PageButtons(cursor: desk.requestCursor, next: desk.requests.value?.nextCursor) { cursor in Task { await desk.loadRequests(cursor: cursor) } }
        if case .done = desk.requests, desk.requests.value == nil { BoxButton(title: tr("重试", "Retry")) { Task { await desk.loadRequests(cursor: desk.requestCursor) } } }
        PanelBody(panel: desk.requests) { page in
            VStack(alignment: .leading, spacing: 0) {
                ForEach(desk.lostDecisions(without: page.items), id: \.self) { key in    // 别处先处理了，名单里已经没有它：没成这件事还是要说
                    Text(key.dropFirst("decide:".count)).font(Theme.Font.mono.weight(.semibold))
                    ActionBox(desk: desk, key: key).padding(.bottom, 14)
                }
                if page.items.isEmpty { Text(tr("无", "None")).font(Theme.Font.body).foregroundStyle(Theme.ink3) }
                ForEach(page.items) { RequestRow(desk: desk, request: $0) }
            }
        }
        }
    }
}

/// 后端码 → 中文；认得的才译，不认得的原样显示。
enum Labels {
    static func requestKind(_ k: String) -> String {
        switch k {
        case "manager": tr("经理岗", "Manager position")
        case "holder": tr("任职", "Appointment")
        case "retire": tr("撤销岗位", "Retire position")
        case "project": tr("项目", "Project")
        case "project_parent": tr("上级项目", "Parent project")
        case "project_archive": tr("项目归档或恢复", "Archive or restore project")
        case "workspace": tr("项目文件夹", "Project folder")
        case "join": tr("恢复上线 / 会话加入", "Rejoin / Session join")
        case "unbind": tr("会话下线", "Take session offline")
        case "pause": tr("暂停收信", "Pause mail")
        case "resume": tr("恢复收信", "Resume mail")
        case "deactivate": tr("归档个人信箱", "Archive personal mailbox")
        case "read_mail": tr("读取信件", "Read mail")
        case "broadcast": tr("全员广播", "Broadcast")
        case "shared_tool": tr("共享工具", "Shared tool")
        default: k
        }
    }
    /// 提交状态：认得的才译，不认得的原样显示。
    static func submissionState(_ s: String) -> String {
        switch s { case "effective": tr("生效", "Effective"); case "accepted": tr("已通过", "Accepted"); case "returned": tr("已退回", "Returned"); case "replaced": tr("已替换", "Replaced"); default: s }
    }
}

/// What starts an action: gone while the action is open in its ActionBox.
struct ActionStart<Buttons: View>: View {
    @ObservedObject var desk: DeskModel
    let key: String
    @ViewBuilder let buttons: Buttons
    var body: some View {
        if desk.actions[key] == nil {
            HStack(spacing: 8) {
                buttons
                HeldMark(desk: desk, key: key)
            }
        }
    }
}

/// Paging for a list that remembers where it is: back to the first page, on to the next.
struct PageButtons: View {
    let cursor: String?
    let next: String?
    let go: (String?) -> Void
    var body: some View {
        HStack(spacing: 8) {
            if cursor != nil { BoxButton(title: tr("回到首页", "First page")) { go(nil) } }
            if let next { BoxButton(title: tr("下一页", "Next page")) { go(next) } }
        }
    }
}

/// 结果未知被收起来的那一笔：入口旁边留一个词，点同一个入口接着用同一个键重试。
struct HeldMark: View {
    @ObservedObject var desk: DeskModel
    let key: String
    var body: some View {
        if desk.book.isHeld(key) { Chip(text: tr("上次操作结果未知", "Previous result unknown"), style: .dashed) }
    }
}

private struct RequestRow: View {
    @ObservedObject var desk: DeskModel
    let request: PendingRequest

    /// 项目放到哪里：换上级时必写，新建项目时只在它是子项目时写。
    private var place: String? {
        if let parent = request.parentProject { return tr("放在 \(desk.projectPath(parent)) 下面", "Under \(desk.projectPath(parent))") }
        return request.kind == "project_parent" ? tr("放到最外层", "At the top level") : nil
    }

    var body: some View {
        let r = request
        let key = "decide:" + r.ref
        let canApprove = r.bossCanApprove
        let finished: Bool = { if case .done? = desk.actions[key]?.phase { return true }; return false }()
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 10) {
                Text(r.ref).font(Theme.Font.mono.weight(.semibold))
                Chip(text: Labels.requestKind(r.kind))
                Chip(text: r.state == "pending" ? tr("待批", "Pending") : r.state, style: r.state == "pending" && canApprove && !finished ? .red : .plain)
                Spacer(minLength: 0)
                Text(tr("版本 \(r.version)", "Version \(r.version)")).font(Theme.Font.small).foregroundStyle(Theme.ink3).monospacedDigit()
            }
            let target = r.target == r.applicant ? nil : r.target
            let position = r.position == r.target ? nil : r.position
            // Who asks, for whom, for which position. A session asking to join is named as on the hosts page.
            // Whoever holds the position it asks about already goes by its name, so it is said once.
            let names = ([r.applicant, target].compactMap { $0 }.map { $0.hasPrefix("prj-") ? desk.projectName($0) : desk.seatName($0) } + (position.map { ["@" + $0] } ?? []))
                .reduce(into: [String]()) { if $0.last != $1 { $0.append($1) } }
            Text(r.kind == "join" ? hostName(HostThread.harness(of: r.applicant)) + " · " + r.applicant.suffix(6)
                 : names.joined(separator: " → "))
                .font(Theme.Font.bodyBold).lineLimit(2)
            if !r.reason.isEmpty { Text(r.reason).font(Theme.Font.f14).foregroundStyle(Theme.ink2).fixedSize(horizontal: false, vertical: true) }
            if let where_ = place { Text(where_).font(Theme.Font.small).foregroundStyle(Theme.ink2) }
            if !r.details.isEmpty { Text(r.details.joined(separator: " · ")).font(Theme.Font.small).foregroundStyle(Theme.ink2) }
            if !r.facts.isEmpty {
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(Array(r.facts.enumerated()), id: \.offset) { _, fact in
                        Labelled(label: fact.label) {
                            Text(verbatim: fact.value).font(fact.code ? Theme.Font.mono : Theme.Font.small).lineSpacing(3)
                                .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
                .padding(.vertical, 4)
            }
            requestParameters(r)
            if let body = r.body { FoldingText(text: body).padding(.vertical, 4) }
            if canApprove {
                ActionStart(desk: desk, key: key) {
                    BoxButton(title: tr("批准", "Approve")) {
                        desk.beginAction(key, .decide(ref: r.ref, version: r.version, decision: .approve))
                    }
                    BoxButton(title: tr("拒绝", "Reject")) {
                        desk.beginAction(key, .decide(ref: r.ref, version: r.version, decision: .refuse))
                    }
                }
                .padding(.top, 4)
            }
            ActionBox(desk: desk, key: key, request: r)
        }
        .padding(.vertical, 14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .overlay(alignment: .bottom) { Rule() }
    }
}

@ViewBuilder private func requestParameters(_ request: PendingRequest) -> some View {
    if request.kind == "deactivate" {
        Text(tr("归档个人信箱后不再接收新信，历史信仍可读；会话仍然在线，岗位也不变。", "The personal mailbox stops receiving new mail; existing mail remains readable. The session stays online and keeps its positions."))
            .font(Theme.Font.f14.weight(.semibold))
    }
    if let cancel = request.cancelWork {
        Text(cancel ? tr("撤岗时同时取消该岗位承办的未完成 Work；单独审核的 Work 须先换审或取消", "Retirement cancels unfinished Work assigned to this position; other Work it reviews must first be reassigned or cancelled") : tr("撤岗时不取消 Work；仍有未完成职责时须先处理", "Do not cancel Work; outstanding duties must be resolved first"))
            .font(Theme.Font.f14.weight(.semibold))
    }
    if !request.paramsText.isEmpty {
        DisclosureGroup(tr("查看原始参数", "Raw parameters")) {
            Text(verbatim: request.paramsText).font(Theme.Font.small)
                .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
        }
        .font(Theme.Font.small)
        .foregroundStyle(Theme.ink3)
    }
}
