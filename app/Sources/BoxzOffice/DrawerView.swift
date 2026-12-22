import SwiftUI
import OfficeClient

/// 右侧抽屉（440 宽，1px ink 左线，无模态框）：待办 / 项目 / Work 详情 / 席位信箱；动作（回信、写信、审核）以内联面板出现。
struct DrawerView: View {
    @ObservedObject var desk: DeskModel

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 16) {
                Text(desk.drawer.map(title) ?? "").font(Theme.Font.blockTitle).tracking(Theme.Track.blockTitle).lineLimit(1)
                Spacer(minLength: 0)
                if let last = desk.drawerTrail.last {
                    BoxButton(title: tr("返回", "Back")) { desk.drawerBack() }.help(title(last.drawer))
                }
                BoxButton(title: tr("关闭", "Close")) { desk.drawer = nil }
            }
            .padding(.leading, Theme.drawerPadLeading).padding(.trailing, Theme.drawerPad).padding(.vertical, Theme.drawerPad)
            .frame(minHeight: 72)
            if case .inbox = desk.drawer {
                InboxTabs(desk: desk).padding(.horizontal, Theme.drawerPad).padding(.bottom, 12)
            }
            Rule(color: Theme.ink)
            ScrollView(showsIndicators: false) {
                VStack(alignment: .leading, spacing: 0) {
                    if case .inbox = desk.drawer { UnresolvedActions(desk: desk) }
                    content
                }
                    .padding(.horizontal, 24).padding(.top, 22).padding(.bottom, 40)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            if let footer { Rule(color: Theme.ink); Text(footer).font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.horizontal, 24).padding(.vertical, 14) }
        }
        .background(Theme.paper)
    }

    private func title(_ drawer: Drawer) -> String {
        switch drawer {
        case .inbox: tr("待办", "To do")
        case .project(let ref): desk.projects.value?.first { $0.ref == ref }?.displayName ?? ref
        case .work(let ref): ref
        case .seat(let addr): desk.seatName(addr)
        }
    }

    private var footer: String? {
        guard case .inbox = desk.drawer, desk.inboxTab == .letters, let box = desk.inbox.value else { return nil }
        return tr("要处理 \(bounded(box.waiting, atLeast: !box.waitingIsExact))",
                  "To handle \(bounded(box.waiting, atLeast: !box.waitingIsExact))")
    }

    @ViewBuilder private var content: some View {
        switch desk.drawer {
        case .inbox where desk.inboxTab == .requests:
            RequestList(desk: desk)
        case .inbox:
            MailboxContents(desk: desk, inbox: desk.inbox)
        case .project(let ref):
            PanelBody(panel: desk.projects) { ps in
                if let p = ps.first(where: { $0.ref == ref }) { ProjectDetailView(desk: desk, project: p) }
                else { Text(tr("未知  项目不在当前读到的列表里", "Unknown  project not in the list read")).font(Theme.Font.body).foregroundStyle(Theme.ink2) }
            }
        case .work(let ref):
            PanelBody(panel: desk.workDetails[ref] ?? .loading) { WorkDetailView(desk: desk, detail: $0).id(ref) }
        case .seat(let addr):
            SeatDrawer(desk: desk, addr: addr).id(addr)
        case nil: EmptyView()
        }
    }
}

// MARK: - 抽屉里的小件

struct Sec: View {
    let title: String
    var count: String? = nil
    var body: some View {
        VStack(spacing: 0) {
            Rule(color: Theme.ink)
            HStack { Text(title); Spacer(); if let count { Text(count).monospacedDigit() } }
                .font(Theme.Font.f14Bold).padding(.top, 8)
        }
        .padding(.top, 24).padding(.bottom, 10)
    }
}

private struct KV: View {
    let k: String
    let v: String
    var mono = false
    var body: some View {
        if !v.trimmingCharacters(in: .whitespaces).isEmpty {
            HStack(alignment: .firstTextBaseline, spacing: 14) {
                Text(k).font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink3).frame(width: 92, alignment: .leading)
                Text(v).font(mono ? Theme.Font.mono : Theme.Font.f14).textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .padding(.vertical, 3)
        }
    }
}

private func shortTime(_ s: String) -> String {
    // "2026-11-21 02:11:12" → "11-21 02:11"
    let parts = s.split(separator: " ")
    guard parts.count >= 2, parts[0].count == 10, parts[1].count >= 5 else { return s }
    return String(parts[0].dropFirst(5)) + " " + String(parts[1].prefix(5))
}

private struct LetterLine: View {
    @ObservedObject var desk: DeskModel
    let letter: LetterRow
    let holders: [String: [String]]
    var target: String? = nil
    var canReply = true
    var archived = false
    @State private var expanded = false
    private var subject: String { letter.system ? PersonLabel.naming(letter.subject, holders: holders) : letter.subject }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 12) {
                PersonName(id: letter.from, holders: holders, context: .person)
                Spacer(minLength: 0)
                Text(shortTime(letter.createdAt)).font(Theme.Font.small.weight(.regular)).monospacedDigit().foregroundStyle(Theme.ink3)
            }
            Button { expanded.toggle() } label: {
                HStack(spacing: 6) {
                    Image(systemName: expanded ? "chevron.down" : "chevron.right").font(Theme.Font.small)
                    Text(subject).font(Theme.Font.f14).lineLimit(1)
                }
                .foregroundStyle(Theme.ink2).frame(maxWidth: .infinity, alignment: .leading).contentShape(Rectangle())
            }
            .buttonStyle(.plain).focusRing()
            HStack(spacing: 8) {
                if let kind = Self.kind(letter) { Chip(text: kind, style: letter.needsReply && canReply ? .red : .plain) }      // 红只给"等老板回"的信；别人信箱里的不红
                if letter.system { Chip(text: tr("系统", "System")) }
                if letter.deliveryUnresolved == true { Chip(text: tr("没确认送到", "Delivery unconfirmed"), style: .dashed) }
                if canReply {
                    // Your own box: you are reading it. Only a trouble letter you took over needs saying.
                    if letter.needsReply && letter.accepted == true { Text(tr("已接手", "Taken over")).font(Theme.Font.small).foregroundStyle(Theme.ink2) }
                } else if target != nil, !["fyi", "notify"].contains(letter.letterClass) {
                    Text(letter.accepted.map { $0 ? tr("已收到", "Received") : tr("还没收到", "Not received yet") } ?? tr("是否收到未知", "Receipt unknown")).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                }
            }
            .padding(.top, 4)
            if expanded {
                LetterBody(reads: desk.reads, letterID: letter.id, holders: letter.system ? holders : nil, target: target, archived: archived)
                    .id(letter.contentVersion).padding(.top, 8)
            }
            let key = "reply:" + letter.id
            let archiveKey = "archive:" + letter.id
            let takeoverKey = "takeover:" + letter.id
            let carryOnKey = "carry-on:" + letter.id
            let pauseKey = "pause-work:" + letter.id
            if canReply {
                HStack(spacing: 8) {
                    if let stopped = letter.stopped {
                        // 说会话出事的提醒的两个答复，和会话用的是同一个入口；去它的窗口里直接说也行，它再干活这封信就自己了结。
                        ActionStart(desk: desk, key: carryOnKey) {
                            BoxButton(title: tr("让它继续", "Carry on")) {
                                desk.beginAction(carryOnKey, .answerStop(letterID: letter.id, pause: false), subject: subject)
                            }
                        }
                        if !stopped.works.isEmpty {              // 等它审核的 Work 不能暂停
                            ActionStart(desk: desk, key: pauseKey) {
                                BoxButton(title: tr("暂停这些 Work", "Pause the Work")) {
                                    desk.beginAction(pauseKey, .answerStop(letterID: letter.id, pause: true), subject: subject)
                                }
                            }
                        }
                    } else if letter.deliveryTakeover == true {
                        ActionStart(desk: desk, key: takeoverKey) {
                            BoxButton(title: tr("接手", "Take over")) {
                                desk.beginAction(takeoverKey, .takeover(letterID: letter.id), subject: subject)
                            }
                        }
                    }
                    if letter.needsReply && !letter.system {
                        ActionStart(desk: desk, key: key) {
                            BoxButton(title: tr("回信", "Reply")) {
                                desk.beginAction(key, .reply(to: letter.from, replyTo: letter.id), subject: letter.subject.hasPrefix("Re: ") ? letter.subject : "Re: " + letter.subject)
                            }
                        }
                    }
                    ActionStart(desk: desk, key: archiveKey) {
                        BoxButton(title: tr("归档", "Archive")) {
                            desk.beginAction(archiveKey, .archive(letterID: letter.id), subject: subject)
                        }
                    }
                }.padding(.top, 6)
                ActionBox(desk: desk, key: key)
                ActionBox(desk: desk, key: archiveKey)
                ActionBox(desk: desk, key: takeoverKey)
                ActionBox(desk: desk, key: carryOnKey)
                ActionBox(desk: desk, key: pauseKey)
            }
        }
        .padding(.vertical, 14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .overlay(alignment: .bottom) { Rule() }
    }

    /// 只给认得的类；不认识的类不画标签（不默认成"告知"）。
    static func kind(_ l: LetterRow) -> String? {
        if l.needsReply { return l.system ? tr("要处理", "To handle") : tr("要回复", "To reply") }
        return LetterKind(rawValue: l.letterClass).flatMap { $0 == .request ? nil : $0.title }
    }
}

private struct LetterBody: View {
    let reads: OfficeReads
    let letterID: String
    /// 只有邮局自己写的通知才换名字；同事写的信原样显示。
    let holders: [String: [String]]?
    let target: String?
    let archived: Bool
    @State private var page: Panel<LetterPage> = .loading
    @State private var cursors = [1]
    @State private var digest: String?
    @State private var request = 0

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            PanelBody(panel: page) { current in
                if cursors.count > 1 || current.nextCursor != nil {
                    HStack(spacing: 8) {
                        if cursors.count > 1 {
                            BoxButton(title: tr("上一页", "Previous page")) {
                                cursors.removeLast()
                                load()
                            }
                        }
                        if let next = current.nextCursor {
                            BoxButton(title: tr("下一页", "Next page")) {
                                cursors.append(next)
                                load()
                            }
                        }
                    }
                }
                Text(verbatim: holders.map { PersonLabel.naming(current.text, holders: $0) } ?? current.text).font(Theme.Font.body).textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if page.value == nil, case .done = page {
                BoxButton(title: tr("重新读取", "Read again"), action: load)
            }
        }
        .task(id: request) {
            let cursor = cursors.last
            let result = await Task.detached { reads.letterPage(letterID, target: target, cursor: cursor, archived: archived) }.value
            guard !Task.isCancelled else { return }
            if case .ok(let incoming) = result {
                if let digest, digest != incoming.digest {
                    cursors = [1]
                    self.digest = nil
                    page = .done(.unknown(detail: tr("正文已变化，请重新读取", "The letter changed. Read it again.")))
                    return
                }
                digest = incoming.digest
            }
            page = .done(result)
        }
    }

    private func load() {
        page = .loading
        request += 1
    }
}

/// 席位抽屉：这个地址的信箱（letter.read 带 target，老板可直读）+ 写信（letter.send）。
private struct SeatDrawer: View {
    @ObservedObject var desk: DeskModel
    let addr: String
    var body: some View {
        let key = "compose:" + addr
        // 抽屉头已经写了名字；这里只在地址和名字不一样时补一行地址，同一个名字不写第二遍。
        if addr != desk.seatName(addr) { Text(addr).font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink3).padding(.bottom, 8) }
        ActionStart(desk: desk, key: key) {
            BoxButton(title: tr("写信", "Write")) { desk.beginAction(key, .compose(to: addr)) }
        }
        ActionBox(desk: desk, key: key)
        if addr.hasPrefix("@") || desk.hosts.value?.bindings.contains(where: { $0.position == addr }) == true {
            PositionDuties(desk: desk, address: addr)
        }
        MailboxContents(desk: desk, inbox: desk.seatMail[addr] ?? .loading, target: addr)
    }
}

private struct PositionDuties: View {
    @ObservedObject var desk: DeskModel
    let address: String
    @State private var profile: Panel<PositionProfile> = .loading

    var body: some View {
        let key = "duties:" + address
        VStack(alignment: .leading, spacing: 6) {
            Sec(title: tr("岗位职责", "Position duties"))
            PanelBody(panel: profile) { role in
                if role.duties.isEmpty {
                    Text(tr("尚未填写", "No duties listed")).font(Theme.Font.f14).foregroundStyle(Theme.ink3)
                } else {
                    ExpandableText(text: role.duties.joined(separator: "\n"))
                }
                if let reportsTo = role.reportsTo { KV(k: tr("汇报给", "Reports to"), v: "@" + reportsTo) }
                if role.canEdit {
                    ActionStart(desk: desk, key: key) {
                        BoxButton(title: tr("编辑职责", "Edit duties")) {
                            desk.beginAction(key, .positionDuties(position: address, expected: role.duties),
                                             text: role.duties.joined(separator: "\n"))
                        }
                    }
                }
            }
            ActionBox(desk: desk, key: key)
        }
        .task(id: desk.actions[key]?.phase) {
            switch desk.actions[key]?.phase {
            case nil, .done:
                let reads = desk.reads
                let result = await Task.detached { reads.positionProfile(address) }.value
                if !Task.isCancelled { profile = .done(result) }
            default: break
            }
        }
    }
}

private struct MailboxContents: View {
    @ObservedObject var desk: DeskModel
    let inbox: Panel<Inbox>
    var target: String? = nil
    @State private var archived = false
    @State private var page: Panel<Inbox> = .loading
    @State private var cursors: [String] = []
    @State private var pageRequest = 0
    private var readsPage: Bool { archived || !cursors.isEmpty }
    private var showsWork: Bool { target != nil && desk.seatShowsWork }

    var body: some View {
        let key = "archive-completed:" + (inbox.value?.box ?? target ?? "")
        let panel = readsPage ? page : inbox
        let count = panel.value.map { "\($0.count)" }
        VStack(alignment: .leading, spacing: 0) {
            Sec(title: showsWork ? "Work" : tr("信箱", "Mailbox"), count: showsWork ? nil : count)
            HStack(spacing: 8) {
                BoxButton(title: tr("收件箱", "Inbox"), primary: !archived && !showsWork) {
                    desk.seatShowsWork = false
                    if archived { archived = false; cursors = [] }
                }
                BoxButton(title: tr("归档", "Archive"), primary: archived && !showsWork) {
                    desk.seatShowsWork = false
                    if !archived { archived = true; cursors = []; loadPage() }
                }
                if target != nil { BoxButton(title: "Work", primary: showsWork) { desk.seatShowsWork = true } }
                Spacer(minLength: 0)
                if target == nil, !archived, let box = inbox.value, !box.letters.isEmpty, desk.actions[key] == nil {
                    BoxButton(title: tr("归档已结清", "Archive completed")) {
                        desk.beginAction(key, .archiveCompleted)
                        if desk.actions[key]?.phase == .editing { desk.confirmAction(key) }
                    }
                    .help(tr("把已结清的信移到归档", "Move completed letters to the archive"))
                    HeldMark(desk: desk, key: key)
                }
            }.padding(.bottom, 8)
            if showsWork, let target { SeatWork(desk: desk, address: target) } else { letters(panel, key: key) }
        }
        .task(id: readsPage ? pageRequest : nil) {
            guard readsPage else { return }
            let reads = desk.reads, cursor = cursors.last, archiveMode = archived
            let result = await Task.detached { reads.inbox(target: target, archived: archiveMode, cursor: cursor) }.value
            if !Task.isCancelled { page = .done(result) }
        }
        .onChange(of: desk.refreshedAt) { _, _ in
            if readsPage && !archived { pageRequest += 1 }
        }
        .onChange(of: desk.actions[key]?.phase) { _, phase in
            if case .done = phase { cursors = []; loadPage() }
        }
    }

    @ViewBuilder private func letters(_ panel: Panel<Inbox>, key: String) -> some View {
        ActionBox(desk: desk, key: key)
        PanelBody(panel: panel) { box in
            if box.letters.isEmpty { Text(tr("0 封", "0 letters")).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.vertical, 10) }
            LazyVStack(alignment: .leading, spacing: 0) {
                ForEach(box.letters) {
                    LetterLine(desk: desk, letter: $0, holders: desk.holders, target: target,
                               canReply: target == nil && !archived, archived: archived)
                }
            }.id(pageRequest)
        }
        HStack(spacing: 8) {
            if !cursors.isEmpty {
                BoxButton(title: tr("上一页", "Previous page")) { cursors.removeLast(); loadPage() }
            }
            if let next = panel.value?.nextCursor {
                BoxButton(title: tr("下一页", "Next page")) { cursors.append(next); loadPage() }
            }
            if readsPage, page.value == nil, case .done = page {
                BoxButton(title: tr("重新读取", "Read again"), action: loadPage)
            }
        }.padding(.top, 10)
    }

    private func loadPage() {
        page = .loading
        pageRequest += 1
    }
}

/// 这个地址承办的 Work：没做完的按状态分组排在前面，已结束的在后面翻页。
private struct SeatWork: View {
    @ObservedObject var desk: DeskModel
    let address: String
    @State private var open: Panel<WorkList> = .loading
    @State private var ended: Panel<WorkList> = .loading
    @State private var cursor: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            PanelBody(panel: open) { list in
                if list.items.isEmpty { Text(tr("没有未结束的 Work", "No open Work")).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.vertical, 10) }
                ForEach([WorkState.active, .submitted, .planned], id: \.number) { state in
                    let rows = list.items.filter { $0.state == state }
                    if !rows.isEmpty { group(state.displayName, bounded(rows.count, atLeast: list.hasMore), rows) { $0.waiting ? tr("等待中", "Waiting") : "" } }
                }
            }
            PanelBody(panel: ended) { list in
                if list.total > 0 { group(tr("已结束", "Ended"), "\(list.total)", list.items) { $0.state == .cancelled ? $0.state.displayName : "" } }
            }
            PageButtons(cursor: cursor, next: ended.value?.nextCursor) { cursor = $0 }.padding(.top, 12)
        }
        .task(id: desk.refreshedAt) {
            let result = await read(ended: false, cursor: nil)
            if !Task.isCancelled { open = .done(result) }
        }
        .task(id: "\(cursor ?? "")/\(desk.refreshedAt?.description ?? "")") {
            let result = await read(ended: true, cursor: cursor)
            if !Task.isCancelled { ended = .done(result) }
        }
    }

    private func read(ended: Bool, cursor: String?) async -> Outcome<WorkList> {
        let reads = desk.reads, address = address
        return await Task.detached { reads.assignedWork(address, ended: ended, cursor: cursor) }.value
    }

    private func group(_ title: String, _ count: String, _ rows: [WorkRow], trailing: @escaping (WorkRow) -> String) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 6) { Text(title); Text(count).monospacedDigit().foregroundStyle(Theme.ink3) }.font(Theme.Font.f14Bold).padding(.bottom, 4)
            ForEach(rows) { row in SeatWorkLine(desk: desk, row: row, trailing: trailing(row)) }
        }
        .padding(.top, 14).padding(.bottom, 8)
    }
}

/// 人的 Work 名单里的一行。没结束的，行尾有“取消”，确认框就开在这一行下面。
private struct SeatWorkLine: View {
    @ObservedObject var desk: DeskModel
    let row: WorkRow
    let trailing: String
    @State private var hover = false

    var body: some View {
        let open = [.planned, .active, .submitted].contains(row.state) && row.version > 0
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 0) {
                WorkLine(row: row, trailing: trailing) { desk.openWork(row.ref) }
                if open {
                    Button { desk.askCancel(row) } label: {
                        Text(tr("取消", "Cancel")).font(Theme.Font.small.weight(.semibold)).underline(hover)
                            .foregroundStyle(hover ? Theme.ink : Theme.ink3).padding(.leading, 14)
                            .frame(maxHeight: .infinity).contentShape(Rectangle())
                    }
                    .buttonStyle(.plain).focusRing().onHover { hover = $0 }
                    .disabled(desk.actions[row.cancelKey] != nil).opacity(desk.actions[row.cancelKey] == nil ? 1 : 0)
                    .accessibilityLabel(tr("取消 \(row.ref)", "Cancel \(row.ref)"))
                    .overlay(alignment: .bottom) { Rule() }
                }
            }
            .fixedSize(horizontal: false, vertical: true)
            if open { ActionBox(desk: desk, key: row.cancelKey).padding(.bottom, desk.actions[row.cancelKey] == nil ? 0 : 10) }
        }
    }
}

struct ExpandableText: View {
    let text: String
    @State private var expanded = false

    var body: some View {
        let compact = text.count > 100 || text.split(separator: "\n", omittingEmptySubsequences: false).count > 3
        VStack(alignment: .leading, spacing: 6) {
            Text(verbatim: text).font(Theme.Font.f14).lineSpacing(3)
                .lineLimit(compact && !expanded ? 3 : nil)
                .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
            if compact {
                BoxButton(title: expanded ? tr("收起全文", "Show less") : tr("展开全文", "Show full text")) {
                    expanded.toggle()
                }
            }
        }
    }
}

private struct ProjectDetailView: View {
    @ObservedObject var desk: DeskModel
    let project: ProjectDetail

    var body: some View {
        Text(project.ref).font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink3)
        Text(project.name).font(Theme.Font.h3).tracking(-0.52).padding(.top, 4).padding(.bottom, 8).fixedSize(horizontal: false, vertical: true)
        if project.workVisibility == .none {
            Sec(title: "Work", count: project.workVisibility.note)
        } else {
            group(tr("经理", "Managers"), project.managers, manager: true)
            group(tr("岗位", "Positions"), project.positions)
            group(tr("参与人", "Participants"), project.participants)
            projectWork
        }
    }

    @ViewBuilder private var projectWork: some View {
        let title = project.workVisibility.note.map { "Work · " + $0 } ?? "Work"
        Sec(title: title, count: desk.projectWork.value.map { "\($0.items.count) / \($0.total)" } ?? tr("未知", "Unknown"))
        PanelBody(panel: desk.projectWork) { list in
          ForEach(list.items) { w in
            Button { desk.openWork(w.ref) } label: {
                HStack(spacing: 10) {
                    WorkMark(state: w.state)
                    Text(w.ref).font(Theme.Font.mono)
                    Text(w.state.displayName).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                    Spacer()
                }
                .padding(.vertical, 6).contentShape(Rectangle())
            }
            .buttonStyle(.plain).focusRing()
          }
          PageButtons(cursor: desk.projectCursor, next: list.nextCursor, go: loadWork).padding(.top, 12)
        }
        if case .done = desk.projectWork, desk.projectWork.fact != nil {
            HStack {
                BoxButton(title: tr("重试", "Retry")) { loadWork(desk.projectCursor) }
                PageButtons(cursor: desk.projectCursor, next: nil, go: loadWork)
            }.padding(.top, 12)
        }
    }

    private func loadWork(_ cursor: String?) { Task { await desk.loadProjectWork(cursor: cursor) } }

    @ViewBuilder private func group(_ title: String, _ rows: [Party], manager: Bool = false) -> some View {
        Sec(title: title, count: "\(rows.count)")
        ForEach(rows) { p in
            VStack(alignment: .leading, spacing: 4) {
                if p.to.hasPrefix("employee-") {     // 个人：标题是岗位名 / 项目经理 / 个人身份，完整 id 只在这里出现
                    PersonName(id: p.to, holders: desk.holders, context: manager ? .manager : .person, full: true)
                } else {
                    Text(p.to).font(Theme.Font.bodyBold).lineLimit(2)
                }
                if !p.roles.isEmpty { HStack(spacing: 8) { ForEach(p.roles, id: \.self) { Chip(text: $0) } } }
            }
            .padding(.vertical, 6).frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

private struct WorkDetailView: View {
    @ObservedObject var desk: DeskModel
    let detail: WorkDetail
    var body: some View {
        let w = detail.row
        let children = detail.collaboration?.map(\.ref)
            ?? (detail.reversed ?? []).filter { $0.kind == "belongs_to" && $0.target != w.ref }.map(\.target)
        if let parent = detail.relations?.first(where: { $0.kind == "belongs_to" }) {
            Button { desk.openWork(parent.target, collaboration: true) } label: {
                Label(tr("返回 \(parent.target)", "Back to \(parent.target)"), systemImage: "chevron.left")
                    .font(Theme.Font.small).foregroundStyle(Theme.ink2)
            }
            .buttonStyle(.plain).focusRing().padding(.bottom, 8)
        }
        Text(w.objective).font(Theme.Font.h3Small).tracking(-0.4).padding(.top, 4).padding(.bottom, 10)
            .lineLimit(6).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
        if !children.isEmpty {
            BoxSegments(title: tr("Work 详情页签", "Work details tabs"), selection: $desk.workCollaborationSelected,
                        options: [(false, tr("详情", "Details")), (true, tr("协作（\(children.count)）", "Collaboration (\(children.count))"))])
                .padding(.bottom, 14)
        }
        if desk.workCollaborationSelected && !children.isEmpty {
            FlowLayout(spacing: 8) {
                ForEach(children, id: \.self) { ref in
                    WorkRefButton(ref: ref, project: w.projectRef) { desk.openWork(ref) }
                }
            }
        } else {
            details
        }
    }

    @ViewBuilder private var details: some View {
        let w = detail.row
        KV(k: tr("状态", "State"), v: "\(w.state.number) \(w.state.displayName)")
        KV(k: tr("承办", "Assignee"), v: w.temporaryWorker || w.recurrence?.settings.temporary == true
           ? [tr("临时工", "Temporary worker"), detail.assistantHost.map(hostName), detail.assistantModel].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
           : desk.seatName(w.assignee))
        KV(k: tr("审核", "Reviewer"), v: w.reviewer.isEmpty ? tr("无", "None") : desk.seatName(w.reviewer) + (detail.reviewRounds.map { tr(" · \($0) 轮", " · \($0) \(pl($0, "round"))") } ?? ""))
        KV(k: tr("创建", "Created"), v: shortTime(detail.createdAt))
        if !detail.acceptance.trimmingCharacters(in: .whitespaces).isEmpty {
            Sec(title: tr("验收", "Acceptance"))
            ExpandableText(text: detail.acceptance)
        }
        if let recurring = w.recurrence { RecurringWorkDetails(desk: desk, detail: detail, recurrence: recurring) }
        let startKey = "start:" + w.ref
        if let status = detail.assistantStatus {
            KV(k: tr("临时工状态", "Temporary worker status"), v: assistantStatus(status, reason: detail.assistantReason))
            if let report = detail.assistantReport, status != "returned" {
                Sec(title: tr("临时工报告", "Temporary worker report"))
                ExpandableText(text: report)
            }
        }
        let canStart = w.state == .planned && w.version > 0 && detail.availableActions?.contains("update:start") == true
        let canCancel = w.version > 0 && detail.availableActions?.contains("update:cancel") == true
        if canStart || canCancel {
            HStack(spacing: 8) {
                if canStart {
                    ActionStart(desk: desk, key: startKey) {
                        BoxButton(title: tr("开始 Work", "Start Work")) {
                            desk.beginAction(startKey, .startWork(workRef: w.ref, version: w.version))
                        }
                    }
                }
                if canCancel {
                    ActionStart(desk: desk, key: w.cancelKey) {
                        BoxButton(title: tr("取消 Work", "Cancel Work")) { desk.askCancel(w) }
                    }
                }
            }
            .padding(.top, 10)
        }
        ActionBox(desk: desk, key: startKey)
        ActionBox(desk: desk, key: w.cancelKey)
        submission(tr("当前提交", "Current submission"), detail.current)
        if let feedback = detail.latestFeedback ?? (detail.assistantStatus == "returned" ? detail.assistantReport : nil) {
            Sec(title: tr("上次退回意见", "Previous review feedback"))
            ExpandableText(text: feedback)
        }
        review
        submission(tr("最终提交", "Final submission"), detail.final)
        relationsSection
        usageSection
    }

    private func assistantStatus(_ status: String, reason: String?) -> String {
        if status == "blocked", let known = assistantTrouble(reason) { return known }
        return switch status {
        case "running": tr("运行中", "Running")
        case "delivered": tr("已交付", "Delivered")
        case "returned": tr("已退回 · 经理接手", "Returned · Manager takes over")
        case "blocked": tr("已中断", "Stopped")
        default: tr("未知", "Unknown")
        }
    }

    /// 接续：我指向谁（等待 / 依据 / …）+ 谁指向我（谁在等我）。后端没给 = 未知，不写"没有"。点编号打开那一件。
    @ViewBuilder private var relationsSection: some View {
        // 下属协作件已在「协作」页签里。
        let reversed = detail.reversed?.filter { detail.collaboration == nil || $0.kind != "belongs_to" }
        Sec(title: tr("接续", "Relations"))
        if detail.relations == nil && detail.reversed == nil { Text(tr("未知", "Unknown")).font(Theme.Font.f14).foregroundStyle(Theme.ink2) }
        else if (detail.relations ?? []).isEmpty && (reversed ?? []).isEmpty
                    && detail.relationsComplete && detail.reversedComplete {
            Text(tr("无", "None")).font(Theme.Font.f14).foregroundStyle(Theme.ink3)
        }
        ForEach(detail.relations ?? [], id: \.self) { r in
            relationRow(r.forwardLabel, r)
            ForEach(Array(sources(of: r).enumerated()), id: \.offset) { _, up in relationRow(up.relation.forwardLabel, up.relation, depth: up.depth) }
        }
        ForEach(reversed ?? [], id: \.self) { r in relationRow(r.reverseLabel, r) }
        if !detail.relationsComplete || !detail.reversedComplete {
            Text(tr("关系数据不完整：部分端点无权读取", "Relation data is incomplete: some endpoints are not readable"))
                .font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.top, 4)
        }
    }
    private func relationRow(_ label: String, _ r: WorkRelation, depth: Int = 0) -> some View {
        Button { desk.openWork(r.target) } label: {
            HStack(alignment: .firstTextBaseline, spacing: 14) {
                Text(label).font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink3).frame(width: 92, alignment: .leading)
                VStack(alignment: .leading, spacing: 2) {
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text(r.target).font(Theme.Font.mono).fixedSize()
                        Text(r.objective).font(Theme.Font.f14).lineLimit(1)
                    }
                    if !r.note.isEmpty {
                        Text(r.note).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                            .multilineTextAlignment(.leading).fixedSize(horizontal: false, vertical: true)
                    }
                }
                .padding(.leading, CGFloat(depth) * 16)
                Spacer(minLength: 0)
            }
            .padding(.vertical, 3).contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing().help(r.objective)
    }
    /// 来历：依据 / 修改的那件，又依据 / 修改了谁，一层层缩进列在它下面（用页上已经读到的详情往上走；没读到的就停在那一件）。
    private func sources(of relation: WorkRelation) -> [(depth: Int, relation: WorkRelation)] {
        var out: [(depth: Int, relation: WorkRelation)] = []
        var seen = Set([detail.row.ref] + (detail.relations ?? []).map(\.target))
        func walk(_ r: WorkRelation, _ depth: Int) {
            guard WorkEdge.Kind(rawValue: r.kind) != nil else { return }
            for up in desk.workDetails[r.target]?.value?.relations ?? []
            where WorkEdge.Kind(rawValue: up.kind) != nil && seen.insert(up.target).inserted {
                out.append((depth, up))
                walk(up, depth + 1)
            }
        }
        walk(relation, 1)
        return out
    }

    /// 这件活的用量：work.get 的用量卡（承办 / 审核各一行，下面按模型拆）。没给卡 = 未知；covered=false = 无记录。
    @ViewBuilder private var usageSection: some View {
        let card = detail.usage
        Sec(title: tr("用量", "Usage"))
        if card == nil { Text(tr("未知", "Unknown")).font(Theme.Font.f14).foregroundStyle(Theme.ink2) }
        else if card?.covered == false { Text(tr("无记录", "No records")).font(Theme.Font.f14).foregroundStyle(Theme.ink3) }
        else if let c = card {
            roleUsage(tr("承办", "Assignee"), c.assignee)
            roleUsage(tr("审核", "Reviewer"), c.reviewer)
            // All of it is counted the same way (deliveries, reviews and the time from taking a Work to handing it in),
            // so the card does not single out part of it as an estimate.
            if let t = c.total { UsageLine(label: tr("合计", "Total"), cell: t, caption: nil) }
        }
    }
    @ViewBuilder private func roleUsage(_ label: String, _ r: RoleUsage?) -> some View {
        let only = r?.byModel?.count == 1 ? r?.byModel?.first : nil
        UsageLine(label: label, cell: r?.cell, caption: only.map { $0.model ?? tr("模型未知", "Model unknown") })
        if let ms = r?.byModel {
            if only == nil { ForEach(Array(ms.enumerated()), id: \.offset) { _, m in
                UsageLine(label: "", cell: m.cell, caption: m.model ?? tr("模型未知", "Model unknown"))
            } }
        } else if r != nil {
            Text(tr("模型未知（后端没按模型拆）", "Model unknown (not split by model)")).font(Theme.Font.sub).foregroundStyle(Theme.ink3).padding(.leading, 106)
        }
    }

    /// 审核入口：只有后端对当前身份说 available_actions 含 review、Work 在待审、且有当前提交时才出现。
    @ViewBuilder private var review: some View {
        if let sub = detail.reviewable {
            let key = "review:" + sub.ref
            ActionStart(desk: desk, key: key) {
                BoxButton(title: tr("通过", "Accept")) {
                    desk.beginAction(key, .review(workRef: detail.row.ref, subRef: sub.ref, decision: .accept))
                }
                BoxButton(title: tr("退回", "Return")) {
                    desk.beginAction(key, .review(workRef: detail.row.ref, subRef: sub.ref, decision: .return))
                }
            }
            .padding(.top, 10)
            ActionBox(desk: desk, key: key)
        }
    }

    @ViewBuilder private func submission(_ k: String, _ s: SubmissionSummary?) -> some View {
        if let s {
            Sec(title: k)
            SubmissionDetails(reads: desk.reads, submission: s).id(s.ref)
        }
    }
}

private func executionSourceLabel(_ source: String) -> String {
    if source == "live workspace (unfrozen)" {
        return tr("执行环境：实时工作区（未冻结）", "Execution source: live workspace (unfrozen)")
    }
    return tr("执行环境：\(source)", "Execution source: \(source)")
}

private struct SubmissionDetails: View {
    let reads: OfficeReads
    let submission: SubmissionSummary
    @State private var filesOpen = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack { Text(submission.ref).font(Theme.Font.mono); Spacer(); Chip(text: Labels.submissionState(submission.state)) }
            Text(shortTime(submission.createdAt)).font(Theme.Font.small).monospacedDigit().foregroundStyle(Theme.ink3)
            if !submission.note.isEmpty { ExpandableText(text: submission.note) }
            if let source = submission.sourceVersion {
                Text(executionSourceLabel(source)).font(Theme.Font.small).foregroundStyle(Theme.ink3).textSelection(.enabled)
            }
            if let final = submission.final {
                Text(final ? tr("最终成果", "Final delivery") : tr("阶段成果", "Interim delivery"))
                    .font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink2)
            }
            if !submission.files.isEmpty {
                let n = submission.files.count
                DisclosureGroup(isExpanded: $filesOpen) {
                    if filesOpen {
                        LazyVStack(alignment: .leading, spacing: 0) {
                            ForEach(submission.files) { file in
                                SubmissionFileView(reads: reads, subRef: submission.ref, file: file)
                            }
                        }
                    }
                } label: {
                    Text(tr("\(n) 个交付文件", "\(n) delivered \(pl(n, "file"))")).font(Theme.Font.f14Bold)
                }.padding(.top, 3)
            }
        }
    }
}

struct SubmissionFileView: View {
    let reads: OfficeReads
    let subRef: String
    let file: SubmissionFile
    @State private var open = false
    @State private var cursor: String?
    @State private var page: Panel<ArtifactPage> = .loading
    @State private var request = 0
    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .top, spacing: 10) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(file.ref).font(Theme.Font.mono).lineLimit(open ? nil : 2)
                        .truncationMode(.middle).help(file.ref).textSelection(.enabled)
                    let change = file.op == "delete" ? tr("删除", "Deleted") : tr("写入", "Written")
                    Text(open ? "\(change) · \(file.version ?? tr("版本未知", "Version unknown"))" : change)
                        .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                        .help(file.version ?? "").textSelection(.enabled)
                }.frame(maxWidth: .infinity, alignment: .leading)
                if file.op != "delete" {
                    BoxButton(title: open ? tr("收起", "Close") : tr("读取", "Read")) {
                        open.toggle()
                        if open { cursor = nil; load() }
                    }.accessibilityLabel(open ? tr("收起文件", "Close file") : tr("读取文件", "Read file"))
                }
            }
            if open {
                PanelBody(panel: page) { value in
                    Text(verbatim: value.content).font(Theme.Font.f14).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                    if let next = value.cursor { BoxButton(title: tr("下一页", "Next page")) { cursor = next; load() } }
                }
                if page.value == nil, case .done = page { BoxButton(title: tr("重新读取", "Read again"), action: load) }
            }
        }.padding(.vertical, 8).overlay(alignment: .top) { Rule() }
        .task(id: request) {
            guard open else { return }
            let next = cursor
            let result = await Task.detached { reads.artifactPage(subRef: subRef, path: file.ref, cursor: next) }.value
            guard !Task.isCancelled else { return }
            page = .done(result)
        }
    }
    private func load() { page = .loading; request += 1 }
}

/// 一个角色格的 token：合计 + 入 / 出 / 缓存；缺的分量写"未知"。nil = 这个角色没有记录。
struct UsageLine: View {
    let label: String
    let cell: UsageCell?
    var caption: String? = nil
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 14) {
            Text(label).font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink3).frame(width: 92, alignment: .leading)
            if let c = cell {
                VStack(alignment: .leading, spacing: 2) {
                    if let caption { Text(caption).font(Theme.Font.sub.weight(.semibold)).foregroundStyle(Theme.ink2) }
                    Text(c.inOut.map { TokenFmt.short($0) + tr(" token", " " + pl($0, "token")) } ?? tr("未知", "Unknown")).font(Theme.Font.f14Bold).monospacedDigit()
                    Text(tr("入 \(f(c.tokensIn)) · 出 \(f(c.tokensOut)) · 缓存 \(f(c.tokensCache))", "In \(f(c.tokensIn)) · Out \(f(c.tokensOut)) · Cache \(f(c.tokensCache))"))
                        .font(Theme.Font.sub).monospacedDigit().foregroundStyle(Theme.ink3)
                }
            } else { Text(tr("无记录", "No records")).font(Theme.Font.f14).foregroundStyle(Theme.ink3) }
        }
        .padding(.vertical, 3)
    }
    private func f(_ n: Int?) -> String { n.map(TokenFmt.short) ?? tr("未知", "Unknown") }
}

/// 原行可能已经消失；未决操作仍从待办可见，由人选择是否同键重试。
private struct UnresolvedActions: View {
    @ObservedObject var desk: DeskModel
    var body: some View {
        if let error = desk.journalError { Text(error).foregroundStyle(Theme.bad).padding(.bottom, 12) }
        let entries = desk.book.unresolved
        if !entries.isEmpty {
            Text(tr("未决操作", "Unresolved actions")).font(Theme.Font.f14Bold).padding(.bottom, 8)
            ForEach(entries.keys.sorted(), id: \.self) { key in
                if let action = entries[key] {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(action.intent.title + " · " + key).font(Theme.Font.small.weight(.semibold))
                        if !action.subject.isEmpty { Text(action.subject).font(Theme.Font.small) }
                        if !action.text.isEmpty { Text(action.text).font(Theme.Font.small).textSelection(.enabled) }
                        if desk.book.isHeld(key) {
                            BoxButton(title: tr("查看并重试", "Review and retry")) { desk.beginAction(key, action.intent) }
                        }
                        ActionBox(desk: desk, key: key)
                    }.padding(.bottom, 12)
                }
            }
        }
    }
}
