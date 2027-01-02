import SwiftUI
import OfficeClient

/// Studio：老板 → 项目（01 02 03）→ 经理 / 岗位。项目、席位和 Work 统计来自 office.lookup。
/// 子项目在上级下面一行一个，点进去是同一张页，只看它和它下面的。
/// 版式取自设计稿 A-组织：68 标题、76 窄体编号、直角连线。
struct OrgPage: View {
    @ObservedObject var desk: DeskModel
    private let colSpacing: CGFloat = 40
    static let colWidth: CGFloat = 310

    var body: some View {
        PageScaffold {
                root
                switch desk.projects {
                case .done(.ok(let all)) where !all.isEmpty:
                    let path = desk.orgProject.map(all.path(to:)) ?? []
                    let siblings = all.under(path.dropLast().last?.ref)
                    let projects = path.last.map { [$0] } ?? siblings
                    // 老板灯往下的竖线接到第一列的方块
                    Color.clear.frame(height: 56)
                        .overlay(alignment: .leading) { if !path.isEmpty { crumbs(path).padding(.leading, 24) } }
                        .overlay(alignment: .topLeading) {
                            Rectangle().fill(Theme.wire).frame(width: Theme.Line.outline, height: 56 + 14).padding(.leading, 4.75)
                        }
                    ViewThatFits(in: .horizontal) {
                        projectGrid(projects, among: siblings, columns: 4)
                        projectGrid(projects, among: siblings, columns: 3)
                        projectGrid(projects, among: siblings, columns: 2)
                        projectGrid(projects, among: siblings, columns: 1)
                    }
                default:
                    PanelBody(panel: desk.projects) { _ in Text(tr("暂无项目", "No projects")).font(Theme.Font.body).foregroundStyle(Theme.ink3) }
                        .padding(.top, 40).padding(.leading, 30)
                }
                if desk.orgProject == nil { UnassignedBlock(desk: desk).padding(.top, 48).padding(.leading, 30) }
                ReadAt(desk: desk, what: tr("项目", "Projects"), fact: desk.projects.fact).padding(.top, 48).padding(.leading, 30)
        }
    }

    /// 从哪一层点进来的，点前面的名字退回去。
    private func crumbs(_ path: [ProjectDetail]) -> some View {
        HStack(spacing: 8) {
            LineButton(tr("全部项目", "All projects")) { desk.orgProject = nil }
            ForEach(path) { p in
                Text("›").foregroundStyle(Theme.ink3)
                if p.ref == path.last?.ref { Text(p.displayName).foregroundStyle(Theme.ink) } else { LineButton(p.displayName) { desk.orgProject = p.ref } }
            }
        }
        .font(Theme.Font.f14).lineLimit(1)
    }

    private func projectGrid(_ projects: [ProjectDetail], among siblings: [ProjectDetail], columns: Int) -> some View {
        let rows = stride(from: 0, to: projects.count, by: columns).map { Array(projects[$0..<min($0 + columns, projects.count)]) }
        return VStack(alignment: .leading, spacing: 56) {
            ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                HStack(alignment: .top, spacing: colSpacing) {
                    ForEach(Array(row.enumerated()), id: \.element.id) { i, p in
                        ProjectColumn(desk: desk, project: p, number: number(of: p, in: siblings), joinsRail: i > 0, spacing: colSpacing)
                            .frame(width: Self.colWidth, alignment: .topLeading)
                    }
                }
            }
        }.fixedSize(horizontal: true, vertical: false)
    }

    private func number(of p: ProjectDetail, in all: [ProjectDetail]) -> String {
        String(format: "%02d", (all.firstIndex(of: p) ?? 0) + 1)
    }

    // MARK: 顶部：老板 · 标题 · 统计
    private var titleBlock: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(Page.org.title).font(Theme.Font.viewTitle).tracking(Theme.Track.viewTitle).padding(.vertical, -6).lineLimit(1).fixedSize()
            if let address = desk.adminApproval.value?.studioAddress {
                Button {
                    if address == "@Boss" { desk.drawer = .inbox }
                    else { desk.openSeat(address) }
                } label: {
                    Text(address).font(Theme.Font.rowTitle).foregroundStyle(Theme.ink)
                }
                .buttonStyle(.plain).focusRing()
            }
        }
        .padding(.leading, 30)
    }

    private var root: some View {
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .bottom, spacing: 44) {
                titleBlock
                Spacer(minLength: 0)
                stats.padding(.bottom, 4)
            }
            // 窗口窄时把统计放到标题下方。
            VStack(alignment: .leading, spacing: 22) {
                titleBlock
                stats.padding(.leading, 30)
            }
        }
        .overlay(alignment: .topLeading) {
            GeometryReader { g in
                ZStack(alignment: .topLeading) {
                    Rectangle().fill(Theme.wire).frame(width: Theme.Line.outline, height: max(0, g.size.height - 33.5)).offset(x: 4.75, y: 33.5)
                    Lamp(kind: .human).offset(y: 28)
                }
            }
        }
    }

    @ViewBuilder private var stats: some View {
        HStack(alignment: .bottom, spacing: Theme.statGap) {
            if let all = desk.projects.value {
                let ps = desk.orgProject.flatMap { all.project($0) }.map { all.tree($0.ref) } ?? all
                Stat(value: "\(ps.count)", label: tr("项目", "Projects"))
                Stat(value: "\(ps.reduce(0) { $0 + $1.positions.count })", label: tr("岗位", "Positions"))
                let limited = ps.contains { $0.workVisibility != .full }
                Stat(value: workCount(ps, \.activeWorkCount), label: limited ? tr("可见进行中", "Visible active") : tr("进行中", "Active"))
                if ps.contains(where: { ($0.waitingWorkCount ?? 0) > 0 }) {
                    Stat(value: workCount(ps, \.waitingWorkCount), label: limited ? tr("可见等待中", "Visible waiting") : tr("等待中", "Waiting"))
                }
                Stat(value: workCount(ps, \.submittedWorkCount), label: limited ? tr("可见待审", "Visible in review") : tr("待审", "In review"))
            } else {
                Stat(value: tr("未知", "Unknown"), label: tr("项目", "Projects"))
                Stat(value: tr("未知", "Unknown"), label: tr("工作", "Work"))
            }
        }
    }

    private func workCount(_ projects: [ProjectDetail], _ key: KeyPath<ProjectDetail, Int?>) -> String {
        let visible = projects.filter { $0.workVisibility != .none }
        if !projects.isEmpty && visible.isEmpty { return tr("不可见", "Hidden") }
        let counts = visible.compactMap { $0[keyPath: key] }
        return counts.count == visible.count ? String(counts.reduce(0, +)) : tr("未知", "Unknown")
    }
}

// MARK: - 项目列
private struct ProjectColumn: View {
    @ObservedObject var desk: DeskModel
    let project: ProjectDetail
    let number: String
    let joinsRail: Bool
    let spacing: CGFloat

    var body: some View {
        let below = (desk.projects.value ?? []).under(project.ref)
        let hasRows = !project.managers.isEmpty || !project.positions.isEmpty || !below.isEmpty
        VStack(alignment: .leading, spacing: 0) {
            Button { desk.drawer = .project(project.ref) } label: { head(hasRows: hasRows, below: below.count) }.buttonStyle(.plain).focusRing()
            // 按 Core 返回的授权地址和岗位地址平铺；只合并完全相同的地址。
            let seatsList = ProjectSeats.entries(project)
            let threads = desk.hosts.value?.threads ?? []
            ForEach(Array(seatsList.enumerated()), id: \.element.id) { i, s in
                SeatRow(desk: desk, entry: s, isLast: i == seatsList.count - 1 && below.isEmpty,
                        threads: threads.filter { $0.carries(s.party.to) })
            }
            ForEach(below) { p in SubProjectRow(desk: desk, project: p, isLast: p.ref == below.last?.ref) }
        }
    }

    private func head(hasRows: Bool, below: Int) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(number).font(Theme.Font.sectionNum).tracking(Theme.Track.sectionNum).padding(.vertical, -9).padding(.top, 34)   // 横轨走在数字上方，不压字
            Text(project.displayName).font(Theme.Font.blockTitle).tracking(-0.33)
                .lineLimit(2).padding(.top, 12)
            let detail = project.workVisibility == .none
                ? [project.ref, project.workVisibility.note].compactMap { $0 }.joined(separator: " · ")
                : tr("\(project.ref) · 经理 \(project.managers.count) · 岗位 \(project.positions.count)", "\(project.ref) · Managers \(project.managers.count) · Positions \(project.positions.count)")
                    + (below == 0 ? "" : tr(" · 子项目 \(below)", " · Sub-projects \(below)"))
            Text(detail)
                .font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.top, 3)
        }
        .padding(.leading, 24).padding(.bottom, 14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .overlay(alignment: .topLeading) {
            ZStack(alignment: .topLeading) {
                if joinsRail {   // 横轨：从左边一列的方块中心接过来
                    Rectangle().fill(Theme.wire).frame(width: OrgPage.colWidth + spacing, height: Theme.Line.outline)
                        .offset(x: -(OrgPage.colWidth + spacing) + 5.5, y: 18.75)
                }
                Square(filled: true).offset(y: 14)
                if hasRows {
                    GeometryReader { g in
                        Rectangle().fill(Theme.wire).frame(width: Theme.Line.outline, height: max(0, g.size.height - 25)).offset(x: 4.75, y: 25)
                    }
                }
            }
        }
        .contentShape(Rectangle())
    }
}

// MARK: - 子项目：一行一个，点进去看它自己的
private struct SubProjectRow: View {
    @ObservedObject var desk: DeskModel
    let project: ProjectDetail
    let isLast: Bool
    @State private var hover = false

    var body: some View {
        Button { desk.orgProject = project.ref } label: {
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 7) {
                    Text(project.displayName).font(Theme.Font.rowTitle).tracking(-0.17).underline(hover).lineLimit(1).truncationMode(.tail)
                    Image(systemName: "chevron.right").font(.system(size: 9, weight: .bold))
                }
                Text(managers).lineLimit(1).truncationMode(.middle).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                Text(work).font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
            .padding(.leading, 46).padding(.vertical, 9)
            .frame(maxWidth: .infinity, minHeight: 56, alignment: .leading).contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing().onHover { hover = $0 }
        .overlay { SeatWire(isLast: isLast) { Square(filled: false) } }
    }

    private var managers: String {
        let here = project.managers.filter { !$0.isVacant }
        return here.isEmpty ? tr("经理空缺", "No manager") : here.map(\.to).joined(separator: "  ")
    }
    private var work: String {
        guard project.workVisibility != .none else { return project.workVisibility.note ?? "" }
        let below = (desk.projects.value ?? []).under(project.ref).count
        return (project.workLines + (below == 0 ? [] : [tr("子项目 \(below)", "Sub-projects \(below)")])).joined(separator: "   ")
    }
}

extension ProjectDetail {
    /// 进行中、等待中、待审各几件；后两样没有就不写。
    var workLines: [String] {
        guard let active = activeWorkCount else { return [tr("进行中 Work 未知", "Active Work unknown")] }
        return [tr("进行中 Work \(active)", "Active Work \(active)"),
                waitingWorkCount.flatMap { $0 > 0 ? tr("等待中 \($0)", "Waiting \($0)") : nil },
                submittedWorkCount.flatMap { $0 > 0 ? tr("待审 \($0)", "In review \($0)") : nil }].compactMap(\.self)
    }
}

/// 一行左边的线和标记：从项目方块的竖线接出来。
private struct SeatWire<Mark: View>: View {
    let isLast: Bool
    @ViewBuilder let mark: Mark
    var body: some View {
        let lineX: CGFloat = 5.5, left: CGFloat = 24
        GeometryReader { g in
            let mid = g.size.height / 2
            ZStack(alignment: .topLeading) {
                Rectangle().fill(Theme.wire).frame(width: Theme.Line.outline, height: isLast ? mid : g.size.height).offset(x: lineX - 0.75)
                Rectangle().fill(Theme.wire).frame(width: left - lineX, height: Theme.Line.outline).offset(x: lineX, y: mid - 0.75)
                mark.offset(x: left, y: mid - Theme.marker / 2)
            }
        }
        .allowsHitTesting(false)
    }
}

// MARK: - 席位行（灯 + 名 + 事实），自带连线；所有席位同一级
private struct SeatRow: View {
    @ObservedObject var desk: DeskModel
    let entry: SeatEntry
    let isLast: Bool
    let threads: [HostThread]

    var body: some View {
        let party = entry.party
        let mailbox = party.to
        let personalMailboxes = Set(threads.flatMap(\.bindings)
            .filter { $0.position == nil && $0.actor == party.holder && $0.mailbox != mailbox }.map(\.mailbox)).sorted()
        VStack(alignment: .leading, spacing: 2) {
            HStack(alignment: .firstTextBaseline, spacing: 9) {
                Button { desk.openSeat(party.to) } label: {
                    Text(party.to).font(Theme.Font.rowTitle).tracking(-0.17).lineLimit(1).minimumScaleFactor(0.75).truncationMode(.middle).help(party.to)
                }
                .buttonStyle(.plain).focusRing()
                if entry.isManager { Text(tr("经理", "Manager")).font(Theme.Font.small).foregroundStyle(Theme.ink3) }
                if party.isVacant { Text(tr("空缺", "Vacant")).font(Theme.Font.small).foregroundStyle(Theme.ink3) }
                ForEach(threads) { thread in
                    let host = hostName(thread.harness)
                    Button { desk.showOnHostPage(thread.id) } label: {
                        Text(host).font(Theme.Font.small).underline().lineLimit(1)
                    }
                    .buttonStyle(.plain).focusRing().layoutPriority(1)
                    .help(tr("在宿主页查看 \(host) 会话", "View \(host) session on Hosts"))
                }
            }
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 12) {
                    if let active = party.activeWorkCount {
                        Text(tr("进行中 Work \(active)", "Active Work \(active)"))
                        if let waiting = party.waitingWorkCount, waiting > 0 { Text(tr("等待中 \(waiting)", "Waiting \(waiting)")) }
                        if let submitted = party.submittedWorkCount, submitted > 0 { Text(tr("待审 \(submitted)", "In review \(submitted)")) }
                    } else { Text(tr("进行中 Work 未知", "Active Work unknown")) }
                    if let thread = threads.first {      // 上下两行都可能很长，只有这一行右边总有空
                        Spacer(minLength: 0)
                        SessionMenu(desk: desk, thread: thread, shown: [mailbox]).padding(.vertical, -4)
                    }
                }
                HStack(spacing: 12) {
                    Text(pendingDeliveryText(desk.deliveryPending(mailbox) ?? party.deliveryPending))
                    if let binding = threads.map(\.primary).first(where: \.mailHeld) { MailNote(binding: binding) }
                }
            }
            .font(Theme.Font.small).foregroundStyle(Theme.ink3)
            if let thread = threads.first { PauseOutcome(desk: desk, thread: thread) }
            ForEach(personalMailboxes, id: \.self) { address in
                if let pending = desk.deliveryPending(address), pending > 0 {
                    Button { desk.openSeat(address, mail: true) } label: {
                        Text(tr("个人信箱 · ", "Personal inbox · ") + pendingDeliveryText(pending))
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3).underline()
                    }
                    .buttonStyle(.plain).focusRing()
                }
            }
        }
        .padding(.leading, 46).padding(.vertical, 9)
        .frame(maxWidth: .infinity, minHeight: 56, alignment: .leading)
        .overlay { SeatWire(isLast: isLast) { Lamp(kind: .unknown) } }
    }

}


/// 和宿主页同一条规则：没任岗位就是未分配。
private struct UnassignedBlock: View {
    @ObservedObject var desk: DeskModel
    var body: some View {
        let panel: Panel = if case .done(let hosts) = desk.hosts { .done(hosts.map(\.unassigned)) } else { .loading }
        VStack(alignment: .leading, spacing: 0) {
            FoldRow(open: desk.unassignedOpen) { desk.unassignedOpen.toggle() } label: {
                Text(tr("未任职的会话", "Sessions without a position")).font(Theme.Font.rowTitle)
                Text(panel.text { "\($0.count)" }).font(Theme.Font.count).foregroundStyle(Theme.ink2)
            }
            if desk.unassignedOpen {
                PanelBody(panel: panel) { list in
                    VStack(alignment: .leading, spacing: 0) {
                        if list.isEmpty { Text("0").font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 10) }
                        ForEach(list) { b in
                            HStack(spacing: 14) {
                                Lamp(kind: .unknown)
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(b.bindingID).font(Theme.Font.mono).lineLimit(1)
                                    HStack(spacing: 10) {
                                        Text(hostName(b.harness)).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                                        Text(b.hostSessionRef ?? tr("会话 未知", "Session unknown")).font(Theme.Font.small).foregroundStyle(Theme.ink3).lineLimit(1)
                                    }
                                    MailNote(binding: b)
                                    if let thread = desk.session(at: b.mailbox) { PauseOutcome(desk: desk, thread: thread) }
                                }
                                Spacer(minLength: 0)
                                BoxButton(title: tr("查看会话", "View session")) { desk.showOnHostPage(b.bindingID) }
                                SessionMenu(desk: desk, thread: desk.session(at: b.mailbox), shown: [b.mailbox])
                            }
                            .padding(.vertical, 10).frame(maxWidth: 560, alignment: .leading)
                            .contentShape(Rectangle()).onTapGesture { desk.openSeat(b.actor) }       // 和宿主页卡片同一个抽屉：看信、写信
                            .overlay(alignment: .bottom) { Rule() }
                        }
                    }
                    .padding(.top, 8)
                }
            }
        }
    }
}
