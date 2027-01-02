import SwiftUI
import OfficeClient

/// 右侧抽屉（440 宽，1px ink 左线，无模态框）：待办 / 项目 / Work 详情 / 席位信箱；动作（回信、写信、审核）以内联面板出现。
struct DrawerView: View {
    @ObservedObject var desk: DeskModel

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 16) {
                heading
                if case .seat(let addr) = desk.drawer { SessionMenu(desk: desk, thread: desk.session(at: addr), shown: [addr]) }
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
            ScrollViewReader { scroll in
                ScrollView(showsIndicators: false) {
                    VStack(alignment: .leading, spacing: 0) {
                        if case .inbox = desk.drawer { UnresolvedActions(desk: desk) }
                        content
                    }
                    .padding(.horizontal, 24).padding(.top, 22).padding(.bottom, resource == nil && sharedTool == nil ? 40 : 80)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .environment(\.foldScroll, scroll)
                .overlay(alignment: .bottom) {
                    if let resource { ResourceOutcome(model: desk.resources, id: resource.id, name: resource.name) }
                    if let sharedTool { SharedToolOutcome(model: desk.sharedTools, name: sharedTool) }
                }
            }
            if let footer { Rule(color: Theme.ink); Text(footer).font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.horizontal, 24).padding(.vertical, 14) }
        }
        .background(Theme.paper)
    }

    /// Work 的标题在正文里，抽屉头只写编号。
    @ViewBuilder private var heading: some View {
        let text = Text(desk.drawer.map(title) ?? "").lineLimit(1)
        if case .work = desk.drawer { text.font(Theme.Font.head).foregroundStyle(Theme.ink2) }
        else { text.font(Theme.Font.blockTitle).tracking(Theme.Track.blockTitle) }
    }

    private func title(_ drawer: Drawer) -> String {
        switch drawer {
        case .inbox: tr("待办", "To do")
        case .project(let ref): desk.projects.value?.first { $0.ref == ref }?.displayName ?? ref
        case .work(let ref): ref
        case .seat(let addr): desk.seatName(addr)
        case .resource(_, let name), .sharedTool(let name): name
        }
    }

    private var resource: (id: String, name: String)? {
        if case .resource(let id, let name) = desk.drawer { (id, name) } else { nil }
    }

    private var sharedTool: String? {
        if case .sharedTool(let name) = desk.drawer { name } else { nil }
    }

    private var footer: String? {
        guard case .inbox = desk.drawer, desk.inboxTab == .letters, let box = desk.inbox.value else { return nil }
        return tr("待处理 \(bounded(box.waiting, atLeast: !box.waitingIsExact))",
                  "Needs action: \(bounded(box.waiting, atLeast: !box.waitingIsExact))")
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
                else { Text(tr("未知  当前列表中没有该项目", "Unknown  This project is not in the current list")).font(Theme.Font.body).foregroundStyle(Theme.ink2) }
            }
        case .work(let ref):
            PanelBody(panel: desk.workDetails[ref] ?? .loading) { WorkDetailView(desk: desk, detail: $0).id(ref) }
        case .seat(let addr):
            SeatDrawer(desk: desk, addr: addr).id(addr)
        case .resource(let id, let name):
            ResourceDrawer(model: desk.resources, id: id, name: name).id(id)
        case .sharedTool(let name):
            SharedToolDrawer(desk: desk, model: desk.sharedTools, name: name).id(name)
        case nil: EmptyView()
        }
    }
}

// MARK: - 抽屉里的小件

struct Sec: View {
    let title: String
    var note: String? = nil
    /// 标题后面的 i，鼠标放上去显示。
    var info: String? = nil
    /// 抽屉里的第一段：上面没有东西要隔开。
    var leads = false
    var body: some View {
        VStack(spacing: 0) {
            if !leads { Rule() }
            HStack(alignment: .firstTextBaseline) {
                Text(title).font(Theme.Font.head)
                if let info { InfoMark(text: info) }
                Spacer()
                if let note { Text(note).font(Theme.Font.status).monospacedDigit().foregroundStyle(Theme.ink2) }
            }
            .padding(.top, leads ? 0 : 18)
        }
        .padding(.top, leads ? 0 : 24).padding(.bottom, 10)
        .zIndex(info == nil ? 0 : 1)       // 说明盖在下面几行上面
    }
}

struct InfoMark: View {
    let text: String
    @State private var shown = false
    var body: some View {
        Image(systemName: "info.circle").font(.system(size: 13)).foregroundStyle(shown ? Theme.ink : Theme.ink3)
            .padding(4).contentShape(Rectangle()).onHover { shown = $0 }
            .overlay(alignment: .topLeading) {
                if shown {
                    Text(text).font(Theme.Font.small).foregroundStyle(Theme.ink).frame(width: 240, alignment: .leading)
                        .fixedSize(horizontal: false, vertical: true).tipBox().offset(y: 26)
                }
            }
            .accessibilityElement().accessibilityLabel(text)
    }
}

extension View {
    /// 鼠标悬停时浮出来的说明框。
    func tipBox() -> some View {
        padding(10).background(Theme.paper, ignoresSafeAreaEdges: [])
            .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair))
            .allowsHitTesting(false).accessibilityHidden(true)
    }
}

/// 左边标签、右边内容的一行。抽屉里所有标签对齐在同一列。
struct Labelled<Content: View>: View {
    let label: String
    @ViewBuilder let content: Content
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 14) {
            Text(label).font(Theme.Font.meta).foregroundStyle(Theme.ink3).frame(width: 92, alignment: .leading)
            content.frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.vertical, 4)
    }
}

struct KV: View {
    let k: String
    let v: String
    var body: some View {
        if !v.trimmingCharacters(in: .whitespaces).isEmpty {
            Labelled(label: k) { Text(v).font(Theme.Font.f14).textSelection(.enabled) }
        }
    }
}

@MainActor func workAssigneeText(_ detail: WorkDetail, desk: DeskModel) -> String {
    let w = detail.row
    guard w.temporaryWorker || w.recurrence?.settings?.temporary == true else { return desk.seatName(w.assignee) }
    // 没在跑时写下一轮要派的那个；没指定的，写上一轮是谁做的。
    let set = w.running ? [] : (w.recurrence?.settings?.temporaryHost ?? "").split(separator: " ").map(String.init)
    let who: [String?] = set.isEmpty ? [detail.assistantHost.map(hostName), detail.assistantModel] : [hostName(set[0]), set.dropFirst().joined(separator: " ")]
    return ([tr("临时工", "Temporary worker")] + who.compactMap { $0 }).filter { !$0.isEmpty }.joined(separator: " · ")
}

@MainActor func workReviewerText(_ detail: WorkDetail, desk: DeskModel) -> String {
    guard !detail.row.reviewer.isEmpty else { return tr("无", "None") }
    return desk.seatName(detail.row.reviewer) + (detail.reviewCount.flatMap { $0 == 0 ? nil : $0 }.map { tr(" · 审过 \($0) 次", " · \($0) \(pl($0, "review"))") } ?? "")
}

func shortTime(_ s: String) -> String {
    // "2026-11-21 02:11:12" → "11-21 02:11"
    let parts = s.split(separator: " ")
    guard parts.count >= 2, parts[0].count == 10, parts[1].count >= 5 else { return s }
    return String(parts[0].dropFirst(5)) + " " + String(parts[1].prefix(5))
}

/// 席位抽屉：这个地址的信箱（letter.read 带 target，老板可直读）+ 写信（letter.send）。
private struct SeatDrawer: View {
    @ObservedObject var desk: DeskModel
    let addr: String
    var body: some View {
        let key = "compose:" + addr
        // 抽屉头已经写了名字；这里只在地址和名字不一样时补一行地址，同一个名字不写第二遍。
        if addr != desk.seatName(addr) { Text(addr).font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink3).padding(.bottom, 8) }
        if let thread = desk.session(at: addr) { SessionPause(desk: desk, thread: thread).padding(.bottom, 8) }
        ActionStart(desk: desk, key: key) {
            BoxButton(title: tr("写信", "Compose")) { desk.beginAction(key, .compose(to: addr)) }
        }
        ActionBox(desk: desk, key: key)
        if addr.hasPrefix("@") || desk.hosts.value?.bindings.contains(where: { $0.position == addr }) == true {
            PositionDuties(desk: desk, address: addr)
            PositionExperience(desk: desk, address: addr)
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
                    FoldingText(text: role.duties.joined(separator: "\n"))
                }
                if let reportsTo = role.reportsTo { KV(k: tr("汇报给", "Reports to"), v: "@" + reportsTo) }
                if role.canEdit {
                    ActionStart(desk: desk, key: key) {
                        BoxButton(title: tr("编辑职责", "Edit duties")) {
                            desk.beginAction(key, .positionDuties(position: address, expected: role.duties),
                                             text: role.duties.joined(separator: "\n"))
                        }
                    }
                    .padding(.top, 8)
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

/// 这个岗位记下的经验，按什么时候给出来分开放。没有记过就不出现。
private struct PositionExperience: View {
    @ObservedObject var desk: DeskModel
    let address: String
    @State private var entries: [KnowledgeEntry] = []

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if !entries.isEmpty {
                Sec(title: tr("岗位经验", "Position knowledge"))
                ForEach(KnowledgeEntry.Use.allCases, id: \.self) { use in
                    let rows = entries.filter { $0.use == use }
                    if !rows.isEmpty { ExperienceGroup(title: use.title, entries: rows, projects: desk.projects.value ?? []) }
                }
            }
        }
        .task(id: desk.refreshedAt) {
            let reads = desk.reads
            let result = await Task.detached { reads.positionKnowledge(address) }.value
            if !Task.isCancelled, case .ok(let read) = result { entries = read }
        }
    }
}

extension KnowledgeEntry.Use {
    var title: String {
        switch self {
        case .general: tr("通用", "General")
        case .plan: tr("派活", "Planning")
        case .execute: tr("做事", "Execution")
        case .review: tr("审核", "Review")
        }
    }
}

private struct ExperienceGroup: View {
    let title: String
    let entries: [KnowledgeEntry]
    let projects: [ProjectDetail]
    @State private var open = false
    @State private var top = UUID()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            FoldRow(open: open) { open.toggle() } label: {
                Text(title).font(Theme.Font.f14Bold)
                Text("\(entries.count)").font(Theme.Font.count).foregroundStyle(Theme.ink3)
                Spacer(minLength: 0).frame(minHeight: 40)
            }
            if open {
                ForEach(entries) { entry in
                    VStack(alignment: .leading, spacing: 5) {
                        Text(verbatim: entry.text).font(Theme.Font.f14).lineSpacing(3).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                        if !entry.when.isEmpty { Text(verbatim: entry.when.map(name).joined(separator: "   ")).font(Theme.Font.meta).foregroundStyle(Theme.ink3) }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.vertical, 10).padding(.leading, FoldRow<EmptyView>.indent)
                    .contentShape(Rectangle()).help(entry.history)
                    .overlay(alignment: .top) { Rule().padding(.leading, FoldRow<EmptyView>.indent) }
                }
                CloseBar(top: top) { open = false }
            }
        }
        .overlay(alignment: .bottom) { Rule() }
        .opened(as: top)
    }

    private func name(_ scope: String) -> String { projects.first { $0.ref == scope }?.name ?? scope }
}

extension KnowledgeEntry {
    /// 鼠标放上去看：什么时候改的，上次什么时候给出来过。
    var history: String {
        tr("更新于 \(shortTime(updatedAt))", "Updated \(shortTime(updatedAt))") + "\n"
            + (givenAt.map { tr("上次带出 \(shortTime($0))", "Last given \(shortTime($0))") } ?? tr("还没有带出过", "Not given yet"))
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
            if target != nil { Rule(color: Theme.ink).padding(.bottom, 14) }
            HStack(spacing: 14) {
                BoxSegments(title: tr("信箱", "Mailbox"), selection: Binding(get: { showsWork ? 2 : archived ? 1 : 0 }, set: { tab in
                    desk.seatShowsWork = tab == 2
                    guard tab < 2, archived != (tab == 1) else { return }
                    archived = tab == 1
                    cursors = []
                    if archived { loadPage() }
                }), options: (target == nil ? [] : [(2, "Work")]) + [(0, tr("收件箱", "Inbox")), (1, tr("归档", "Archive"))])
                Spacer(minLength: 0)
                if target == nil, !archived, let box = inbox.value, !box.letters.isEmpty, desk.actions[key] == nil {
                    LineButton(tr("归档已结清", "Archive completed")) {
                        desk.beginAction(key, .archiveCompleted)
                        if desk.actions[key]?.phase == .editing { desk.confirmAction(key) }
                    }
                    .font(Theme.Font.small)
                    HeldMark(desk: desk, key: key)
                }
                if !showsWork, let count { Text(count).font(Theme.Font.f14Bold).monospacedDigit() }
            }
        }
        .padding(.top, target == nil ? 0 : 24)
        VStack(alignment: .leading, spacing: 0) {
            if showsWork, let target { SeatWork(desk: desk, address: target).padding(.top, 8) } else { letters(panel, key: key) }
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
            if box.letters.isEmpty { Text(tr("暂无信件", "No letters")).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.vertical, 10) }
            LetterDays(letters: box.letters) {
                LetterLine(desk: desk, letter: $0, holders: desk.holders, target: target,
                           canReply: target == nil && !archived, archived: archived)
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
                BoxButton(title: tr("重新读取", "Reload"), action: loadPage)
            }
        }.padding(.top, 10)
    }

    private func loadPage() {
        page = .loading
        pageRequest += 1
    }
}

/// 这个地址承办的 Work：没做完的按状态分组排在前面（真在动的最前，和组织页的数字一样分），已结束的在后面翻页。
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
                let active = Dictionary(grouping: list.items.filter { $0.state == .active }, by: \.waiting)
                unfinished(WorkState.active.displayName, active[false] ?? [], of: list)
                unfinished(active[true]?.first?.stateName ?? "", active[true] ?? [], of: list)
                ForEach([WorkState.submitted, .planned], id: \.number) { state in
                    unfinished(state.displayName, list.items.filter { $0.state == state }, of: list)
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

    @ViewBuilder private func unfinished(_ title: String, _ rows: [WorkRow], of list: WorkList) -> some View {
        if !rows.isEmpty { group(title, bounded(rows.count, atLeast: list.hasMore), rows) { $0.stateName == title ? "" : $0.stateName } }
    }

    private func group(_ title: String, _ count: String, _ rows: [WorkRow], trailing: @escaping (WorkRow) -> String) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 6) { Text(title); Text(count).monospacedDigit().foregroundStyle(Theme.ink3) }.font(Theme.Font.f14Bold).padding(.bottom, 4)
            ForEach(rows) { row in SeatWorkLine(desk: desk, row: row, trailing: trailing(row)) }
        }
        .padding(.top, 14).padding(.bottom, 8)
    }
}

/// 一件大 Work 下面的小 Work：没结束的列在前面，已结束的收成一行，点开才列，新的在前。
private struct SmallWork: View {
    @ObservedObject var desk: DeskModel
    let parent: String
    let rows: [WorkRow]
    @State private var top = UUID()

    var body: some View {
        let open = desk.endedSmallOpen == parent
        let ended = rows.filter(\.state.ended), left = rows.filter { !$0.state.ended }
        VStack(alignment: .leading, spacing: 0) {
            ForEach(left) { row in WorkLine(row: row, trailing: inside(row) ?? row.stateName) { desk.openWork(row.ref) } }
            if !ended.isEmpty {
                FoldRow(open: open) { desk.endedSmallOpen = open ? nil : parent } label: {
                    Text(tr("已结束", "Ended")).font(Theme.Font.f14Bold)
                    Text("\(ended.count)").font(Theme.Font.count).foregroundStyle(Theme.ink3)
                    Spacer(minLength: 0).frame(minHeight: 40)
                }
                .id(top).padding(.top, left.isEmpty ? 0 : 10)
                if open {
                    LazyVStack(spacing: 0) {
                        ForEach(ended.reversed()) { row in
                            WorkLine(row: row, trailing: inside(row) ?? (row.state == .cancelled ? row.state.displayName : workAssigneeName(row, desk: desk))) { desk.openWork(row.ref) }
                        }
                    }
                    CloseBar(top: top) { desk.endedSmallOpen = nil }
                }
            }
        }
    }

    /// 交给了别的项目的那件：在哪个项目、那边做到哪了。
    private func inside(_ row: WorkRow) -> String? {
        guard row.projectRef != WorkRow.project(of: parent) else { return nil }
        return [desk.projectName(row.projectRef), row.waiting || row.state.ended ? row.stateName : row.stepsInside ?? row.stateName].joined(separator: " · ")
    }
}

/// 人的 Work 名单里的一行。没结束的，行尾有“取消”，确认框就开在这一行下面。
private struct SeatWorkLine: View {
    @ObservedObject var desk: DeskModel
    let row: WorkRow
    let trailing: String
    @State private var hover = false

    var body: some View {
        let open = [.planned, .active, .submitted].contains(row.state) && row.version > 0 && row.canCallOff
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

private struct ProjectDetailView: View {
    @ObservedObject var desk: DeskModel
    let project: ProjectDetail

    var body: some View {
        Text(project.ref).font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink3)
        Text(project.name).font(Theme.Font.h3).tracking(-0.52).padding(.top, 4).padding(.bottom, 8).fixedSize(horizontal: false, vertical: true)
        ProjectParent(desk: desk, project: project)
        if let folders = project.folders { ProjectFolders(desk: desk, project: project.ref, folders: folders) }
        if let documents = project.documents { ProjectDocuments(desk: desk, project: project.ref, documents: documents, above: project.documentsAbove, removed: project.removedDocuments) }
        if project.workVisibility == .none {
            Sec(title: "Work", note: project.workVisibility.note)
        } else {
            group(tr("经理", "Managers"), project.managers, manager: true)
            group(tr("岗位", "Positions"), project.positions)
            group(tr("参与人", "Participants"), project.participants)
            projectWork
        }
    }

    @ViewBuilder private var projectWork: some View {
        let title = project.workVisibility.note.map { "Work · " + $0 } ?? "Work"
        Sec(title: title, note: desk.projectWork.value.map { "\($0.items.count) / \($0.total)" } ?? tr("未知", "Unknown"))
        PanelBody(panel: desk.projectWork) { list in
          ForEach(list.items) { w in
            Button { desk.openWork(w.ref) } label: {
                HStack(spacing: 10) {
                    WorkMark(state: w.shown)
                    Text(w.ref).font(Theme.Font.mono)
                    Text(w.stateName).font(Theme.Font.small).foregroundStyle(Theme.ink2)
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
        Sec(title: title, note: "\(rows.count)")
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

struct WorkDetailView: View {
    @State private var repeatForm: WorkForm?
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
        let (headline, rest) = Self.headline(w.objective)
        VStack(alignment: .leading, spacing: 12) {
            if !headline.isEmpty {
                Text(headline).font(Theme.Font.docTitle).tracking(-0.3).lineSpacing(4).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
            }
            if !rest.isEmpty { FoldingText(text: rest) }
        }
        .padding(.top, 4).padding(.bottom, 16)
        if !children.isEmpty {
            BoxSegments(title: tr("Work 详情页签", "Work details tabs"), selection: $desk.workCollaborationSelected,
                        options: [(false, tr("详情", "Details")), (true, tr("协作（\(children.count)）", "Collaboration (\(children.count))"))])
                .padding(.bottom, 14)
        }
        if desk.workCollaborationSelected && !children.isEmpty {
            if let small = detail.collaboration {
                SmallWork(desk: desk, parent: w.ref, rows: small)
            } else {        // 只读到了编号
                FlowLayout(spacing: 8) { ForEach(children, id: \.self) { ref in WorkRefButton(ref: ref, project: w.projectRef) { desk.openWork(ref) } } }
            }
        } else {
            details
        }
    }

    /// 标题只放得下一句话：交代得长的 Work，第一句当标题，其余当正文。引号、括号里的句号不算一句完。
    static func headline(_ objective: String) -> (title: String, rest: String) {
        let text = objective.trimmingCharacters(in: .whitespacesAndNewlines)
        guard text.count > 110 || text.contains("\n") else { return (text, "") }
        let head = text.prefix(110)
        var depth = 0
        guard let end = head.indices.first(where: { i in
            if "（(【[「『《“".contains(head[i]) { depth += 1 } else if "）)】]」』》”".contains(head[i]) { depth = max(0, depth - 1) }
            return depth == 0 && "\n。！？".contains(head[i]) && head.distance(from: head.startIndex, to: i) >= 6
        }) else { return ("", text) }
        let rest = text[text.index(after: end)...].trimmingCharacters(in: .whitespacesAndNewlines)
        return ("！？".contains(text[end]) ? String(text[...end]) : String(text[..<end]), rest)
    }

    @ViewBuilder private var details: some View {
        let w = detail.row
        Labelled(label: tr("状态", "State")) {
            HStack(spacing: 8) { WorkMark(state: w.shown); Text(w.stateName).font(Theme.Font.status).foregroundStyle(w.trouble == nil ? Theme.ink : Theme.bad)
                if let left = w.stepsLeft { Text(left).font(Theme.Font.f14).foregroundStyle(Theme.ink2) } }
        }
        if let round = w.round, !detail.roundTask.isEmpty, detail.rounds.last?.cancelled != true {
            Labelled(label: tr("第 \(round) 轮", "Round \(round)")) {
                Text(named(detail.roundTask)).font(Theme.Font.f14).lineSpacing(2).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            }
        }
        if let wait = detail.waitsFor {
            Labelled(label: tr("在等", "Waiting for")) {
                VStack(alignment: .leading, spacing: 4) {
                    if !wait.on.isEmpty { Text(named(wait.on)).font(Theme.Font.f14).lineSpacing(2) }
                    if !wait.reason.isEmpty { Text(named(wait.reason)).font(Theme.Font.meta).lineSpacing(2).foregroundStyle(Theme.ink3) }
                }
                .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            }
        }
        ForEach(detail.waits, id: \.self) { relationRow(tr("在等", "Waiting for"), $0) }
        KV(k: tr("承办", "Assignee"), v: workAssigneeText(detail, desk: desk))
        KV(k: tr("审核", "Reviewer"), v: workReviewerText(detail, desk: desk))
        KV(k: tr("创建", "Created"), v: shortTime(detail.createdAt))
        if let status = detail.assistantStatus {
            KV(k: tr("临时工状态", "Worker status"), v: assistantStatus(status, reason: detail.assistantReason))
        }
        let startKey = "start:" + w.ref
        let canStart = w.state == .planned && w.version > 0 && detail.availableActions?.contains("update:start") == true
        let canCancel = detail.canCancel && w.canCallOff
        let canRepeat = w.recurrence == nil && desk.canSchedule(detail)
        if canStart || canCancel || canRepeat {
            HStack(spacing: 8) {
                if canStart {
                    let start = Intent.startWork(workRef: w.ref, version: w.version, round: w.recurrence == nil ? nil : true)
                    ActionStart(desk: desk, key: startKey) { BoxButton(title: start.title) { desk.beginAction(startKey, start) } }
                }
                if canRepeat { BoxButton(title: tr("设为重复", "Repeat")) { repeatForm = WorkForm() } }
                if canCancel {
                    ActionStart(desk: desk, key: w.cancelKey) {
                        BoxButton(title: w.cancelIntent.title) { desk.askCancel(w) }
                    }
                }
            }
            .padding(.top, 14)
        }
        actionBox(startKey)
        actionBox(w.cancelKey)
        WorkRepeats(desk: desk, detail: detail, form: $repeatForm)
        if !detail.acceptance.trimmingCharacters(in: .whitespaces).isEmpty {
            Sec(title: tr("验收", "Acceptance"))
            FoldingText(text: detail.acceptance)
        }
        if let report = detail.assistantReport, let status = detail.assistantStatus, status != "returned" {
            Sec(title: tr("临时工报告", "Temporary worker report"))
            FoldingText(text: report)
        }
        submission(tr("当前提交", "Current submission"), detail.current)
        if let feedback = detail.latestFeedback ?? (detail.assistantStatus == "returned" ? detail.assistantReport : nil) {
            Sec(title: tr("上次退回意见", "Previous review feedback"))
            FoldingText(text: feedback)
        }
        review
        submission(tr("最终提交", "Final submission"), detail.final)
        roundsSection
        relationsSection
        usageSection
    }

    /// 做过不止一轮的：前面每一轮要做什么、交了什么、用了多少。正在做的那一轮和最终提交的那一轮，页上已经有了。
    @ViewBuilder private var roundsSection: some View {
        let earlier = detail.rounds.filter { ($0.sub != nil || $0.cancelled) && ($0.sub == nil || $0.sub != detail.final?.ref) }.reversed()
        if !earlier.isEmpty {
            DisclosureGroup(tr("前面几轮（\(earlier.count)）", "Earlier rounds (\(earlier.count))")) {
                LazyVStack(alignment: .leading, spacing: 14) {
                    ForEach(Array(earlier)) { round in
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(alignment: .firstTextBaseline, spacing: 8) {
                                Text(tr("第 \(round.number) 轮", "Round \(round.number)")).font(Theme.Font.status)
                                Text(round.cancelled ? tr("已取消", "Cancelled") : round.sub.map { WorkRefButton.short($0, in: detail.row.projectRef) } ?? "")
                                    .font(Theme.Font.mono).foregroundStyle(Theme.ink2).textSelection(.enabled)
                                Spacer(minLength: 0)
                                if let spent = round.usage?.spent?.inOut {
                                    Text(TokenFmt.short(spent) + tr(" token", " " + pl(spent, "token"))).font(Theme.Font.meta).monospacedDigit().foregroundStyle(Theme.ink3)
                                }
                            }
                            if !round.ask.isEmpty { Text(named(round.ask)).font(Theme.Font.f14).lineSpacing(2).foregroundStyle(Theme.ink2).textSelection(.enabled).fixedSize(horizontal: false, vertical: true) }
                            if !round.note.isEmpty { FoldingText(text: round.note) }
                            if let sub = round.sub { ForEach(round.files) { SubmissionFileView(reads: desk.reads, subRef: sub, file: $0) } }
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading).padding(.top, 8)
            }
            .font(Theme.Font.small).padding(.top, 14)
        }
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

    /// 我从哪件来的 + 后来有了哪件（大 Work 之间一对一条）+ 谁在等我。一条都没有就不占地方；后端没给 = 未知，要写出来。点一行打开那一件。
    @ViewBuilder private var relationsSection: some View {
        // 下属协作件已在「协作」页签里。
        // 等待：还在等的写在最上面了，等完了的不再列。
        let done = detail.row.state == .done
        let reversed = detail.reversed?.filter { (detail.collaboration == nil || $0.kind != "belongs_to") && !($0.kind == "waits_for" && done) }
        let relations = detail.relations?.filter { $0.kind != "waits_for" }
        let unread = detail.relations == nil && detail.reversed == nil, whole = detail.relationsComplete && detail.reversedComplete
        if unread || !whole || !(relations ?? []).isEmpty || !(reversed ?? []).isEmpty {
            Sec(title: tr("关联 Work", "Related Work"))
            if unread { Text(tr("未知", "Unknown")).font(Theme.Font.f14).foregroundStyle(Theme.ink2) }
            ForEach(relations ?? [], id: \.self) { r in
                relationRow(r.forwardLabel, r)
                ForEach(Array(sources(of: r).enumerated()), id: \.offset) { _, up in relationRow(up.relation.forwardLabel, up.relation, depth: up.depth) }
            }
            ForEach(reversed ?? [], id: \.self) { r in relationRow(r.reverseLabel, r) }
            if !whole {
                Text(tr("关系数据不完整：部分端点无权读取", "Relation data is incomplete: some endpoints are not readable"))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.top, 4)
            }
        }
    }
    private func named(_ text: String) -> String { PersonLabel.naming(text, holders: desk.holders) }
    private func relationRow(_ label: String, _ r: WorkRelation, depth: Int = 0) -> some View {
        Button { desk.openWork(r.target) } label: {
            Labelled(label: label) {
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Text(WorkRefButton.short(r.target, in: detail.row.projectRef)).font(Theme.Font.mono).foregroundStyle(Theme.ink2).fixedSize()
                    VStack(alignment: .leading, spacing: 3) {
                        Text(named(r.objective)).font(Theme.Font.f14).lineSpacing(2).lineLimit(2)
                        let more = !r.note.isEmpty ? r.note : r.links > 1 ? tr("用到 \(r.links) 处", "Used in \(r.links) places") : ""
                        if !more.isEmpty { Text(more).font(Theme.Font.meta).foregroundStyle(Theme.ink3) }
                    }
                    .multilineTextAlignment(.leading).fixedSize(horizontal: false, vertical: true)
                }
                .padding(.leading, CGFloat(depth) * 16)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing().help(r.objective)
    }
    /// 来历：来源的那件，又是从谁来的，一层层缩进列在它下面（用页上已经读到的详情往上走；没读到的就停在那一件）。
    private func sources(of relation: WorkRelation) -> [(depth: Int, relation: WorkRelation)] {
        var out: [(depth: Int, relation: WorkRelation)] = []
        var seen = Set([detail.row.ref] + (detail.relations ?? []).map(\.target))
        func walk(_ r: WorkRelation, _ depth: Int) {
            guard r.kind == WorkEdge.kind else { return }
            for up in desk.workDetails[r.target]?.value?.relations ?? []
            where up.kind == WorkEdge.kind && seen.insert(up.target).inserted {
                out.append((depth, up))
                walk(up, depth + 1)
            }
        }
        walk(relation, 1)
        return out
    }

    /// 这件活的用量：work.get 的用量卡（承办 / 审核各一行，下面按模型拆）。没给卡 = 未知；还没有记录就不占地方。
    @ViewBuilder private var usageSection: some View {
        if let c = detail.usage {
            if c.covered {
                Sec(title: tr("用量", "Usage"))
                roleUsage(tr("承办", "Assignee"), c.assignee)
                if c.reviewer != nil || !detail.row.reviewer.isEmpty { roleUsage(tr("审核", "Reviewer"), c.reviewer) }
                // All of it is counted the same way (deliveries, reviews and the time from taking a Work to handing it in),
                // so the card does not single out part of it as an estimate. One line needs no total under it.
                if let t = c.total, t != c.assignee?.cell { UsageLine(label: tr("合计", "Total"), cell: t, caption: nil) }
            }
        } else {
            Sec(title: tr("用量", "Usage"))
            Text(tr("未知", "Unknown")).font(Theme.Font.f14).foregroundStyle(Theme.ink2)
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
            Text(tr("模型未知（未按模型统计）", "Model unknown (no breakdown by model)")).font(Theme.Font.sub).foregroundStyle(Theme.ink3).padding(.leading, 106)
        }
    }

    private func actionBox(_ key: String) -> some View {
        ActionBox(desk: desk, key: key).padding(.top, desk.actions[key] == nil ? 0 : 14)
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
            .padding(.top, 18)
            actionBox(key)
        }
    }

    @ViewBuilder private func submission(_ k: String, _ s: SubmissionSummary?) -> some View {
        if let s {
            Sec(title: k, note: Labels.submissionState(s.state))
            SubmissionDetails(reads: desk.reads, submission: s).id(s.ref)
        }
    }
}

private func executionSourceLabel(_ source: String) -> String {
    if source == "live workspace (unfrozen)" {
        return tr("执行环境：项目文件夹，没有定住版本", "Execution source: the project folder, at no fixed version")
    }
    return tr("执行环境：\(source)", "Execution source: \(source)")
}

private struct SubmissionDetails: View {
    let reads: OfficeReads
    let submission: SubmissionSummary

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                Text(submission.ref).font(Theme.Font.mono).textSelection(.enabled)
                Text(shortTime(submission.createdAt)).monospacedDigit()
                if submission.final == false { Text(tr("阶段成果", "Interim delivery")) }
            }
            .font(Theme.Font.meta).foregroundStyle(Theme.ink3)
            if !submission.note.isEmpty { FoldingText(text: submission.note) }
            if let source = submission.sourceVersion {
                Text(executionSourceLabel(source)).font(Theme.Font.meta).foregroundStyle(Theme.ink3).textSelection(.enabled)
            }
            if !submission.files.isEmpty {
                let n = submission.files.count
                DisclosureGroup {
                    LazyVStack(alignment: .leading, spacing: 0) {
                        ForEach(submission.files) { file in
                            SubmissionFileView(reads: reads, subRef: submission.ref, file: file)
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
    @State private var top = UUID()
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if file.op == "delete" {
                VStack(alignment: .leading, spacing: 3) { name.textSelection(.enabled); Text(tr("删除", "Deleted")).font(Theme.Font.meta).foregroundStyle(Theme.ink3) }.padding(.vertical, 6).padding(.leading, FoldRow<EmptyView>.indent)
            } else {
                FoldRow(open: open) { open.toggle(); if open { cursor = nil; load() } } label: { name.frame(maxWidth: .infinity, alignment: .leading) }
                    .contextMenu { Button(tr("复制路径", "Copy path")) { NSPasteboard.general.clearContents(); NSPasteboard.general.setString(file.ref, forType: .string) } }
            }
            if open {
                let version = file.version ?? tr("版本未知", "Version unknown")
                Text(version).font(Theme.Font.meta).foregroundStyle(Theme.ink3).lineLimit(1).truncationMode(.middle).help(version).textSelection(.enabled)
                PanelBody(panel: page) { value in
                    Text(verbatim: value.content).font(Theme.Font.f14).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                    if let next = value.cursor { BoxButton(title: tr("下一页", "Next page")) { cursor = next; load() } }
                }
                if page.value == nil, case .done = page { BoxButton(title: tr("重新读取", "Reload"), action: load) }
                CloseBar(top: top) { open = false }
            }
        }.padding(.vertical, 2).overlay(alignment: .top) { Rule() }.opened(as: top)
        .task(id: request) {
            guard open else { return }
            let next = cursor
            let result = await Task.detached { reads.artifactPage(subRef: subRef, path: file.ref, cursor: next) }.value
            guard !Task.isCancelled else { return }
            page = .done(result)
        }
    }
    private var name: some View { Text(file.ref).font(Theme.Font.mono).lineLimit(open ? nil : 2).truncationMode(.middle).multilineTextAlignment(.leading).help(file.ref) }
    private func load() { page = .loading; request += 1 }
}

/// 一个角色格的 token：合计 + 入 / 出 / 缓存；缺的分量写"未知"。nil = 这个角色没有记录。
struct UsageLine: View {
    let label: String
    let cell: UsageCell?
    var caption: String? = nil
    var body: some View {
        Labelled(label: label) {
            if let c = cell {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text(c.inOut.map { TokenFmt.short($0) + tr(" token", " " + pl($0, "token")) } ?? tr("未知", "Unknown")).font(Theme.Font.status).monospacedDigit()
                        if let caption { Text(caption).font(Theme.Font.meta).foregroundStyle(Theme.ink2).lineLimit(1).truncationMode(.middle) }
                    }
                    Text(tr("入 \(f(c.tokensIn)) · 出 \(f(c.tokensOut)) · 缓存 \(f(c.tokensCache))", "In \(f(c.tokensIn)) · Out \(f(c.tokensOut)) · Cache \(f(c.tokensCache))"))
                        .font(Theme.Font.meta).monospacedDigit().foregroundStyle(Theme.ink3)
                }
            } else { Text(tr("无记录", "No records")).font(Theme.Font.f14).foregroundStyle(Theme.ink3) }
        }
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
