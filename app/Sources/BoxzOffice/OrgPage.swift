import SwiftUI
import OfficeClient

/// Studio：老板 → 项目（01 02 03）→ 经理 / 岗位。项目、席位和 Work 统计来自 office.lookup。
/// 子项目在上级下面一行一个，点进去是同一张页，只看它和它下面的。
/// 版式取自设计稿 A-组织：68 标题、76 窄体编号、直角连线。
struct OrgPage: View {
    @ObservedObject var desk: DeskModel
    private static let gap: CGFloat = 40
    @State private var room: CGFloat = 1376

    var body: some View {
        PageScaffold {
                root.pageHead()
                switch desk.projects {
                case .done(.ok(let all)) where !all.isEmpty:
                    let projects = all.under(nil)
                    // 老板灯往下的竖线接到第一列的方块
                    Color.clear.frame(height: 30)
                        .overlay(alignment: .topLeading) {
                            Rectangle().fill(Theme.wire).frame(width: Theme.Line.outline, height: 30 + 14).padding(.leading, 4.75)
                        }
                    // 有几个项目就分几列，把宽度用满；太窄了再换行
                    let columns = max(1, min(projects.count, Int((room + Self.gap) / (340 + Self.gap))))
                    projectGrid(projects, columns: columns, width: min(680, (room - CGFloat(columns - 1) * Self.gap) / CGFloat(columns)))
                default:
                    PanelBody(panel: desk.projects) { _ in Text(tr("暂无项目", "No projects")).font(Theme.Font.body).foregroundStyle(Theme.ink3) }
                        .padding(.top, 40).padding(.leading, 30)
                }
                if let hosts = desk.hosts.value, !hosts.unassigned.isEmpty { UnassignedBlock(desk: desk).padding(.top, 48).padding(.leading, 30) }
                ReadAt(desk: desk, what: tr("项目", "Projects"), fact: desk.projects.fact).padding(.top, 48).padding(.leading, 30)
        }
        .frame(minWidth: 0, maxWidth: .infinity, alignment: .topLeading)        // 列宽不撑窗口，窗口才缩得回来
        .onGeometryChange(for: CGFloat.self) { min($0.size.width, Theme.maxContent) - 2 * Theme.pad } action: { room = $0 }
    }

    private func projectGrid(_ projects: [ProjectDetail], columns: Int, width: CGFloat) -> some View {
        let rows = stride(from: 0, to: projects.count, by: columns).map { Array(projects[$0..<min($0 + columns, projects.count)]) }
        return VStack(alignment: .leading, spacing: 56) {
            ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                HStack(alignment: .top, spacing: Self.gap) {
                    ForEach(Array(row.enumerated()), id: \.element.id) { i, p in
                        ProjectColumn(desk: desk, project: p, number: number(of: p, in: projects), rail: i > 0 ? width + Self.gap : 0)
                            .frame(width: width, alignment: .topLeading)
                    }
                }
            }
        }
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
                    Rectangle().fill(Theme.wire).frame(width: Theme.Line.outline, height: max(0, g.size.height - 33.5 + 26)).offset(x: 4.75, y: 33.5)
                    Lamp(kind: .human).offset(y: 28)
                }
            }
        }
    }

    @ViewBuilder private var stats: some View {
        HStack(alignment: .bottom, spacing: Theme.statGap) {
            if let ps = desk.projects.value {
                Stat(value: "\(ps.count)", label: tr("项目", "Projects"))
                Stat(value: "\(ps.reduce(0) { $0 + $1.positions.count })", label: tr("岗位", "Positions"))
                let limited = ps.contains { $0.workVisibility != .full }
                Stat(value: workCount(ps, \.activeWorkCount), label: limited ? tr("可见进行中", "Visible active") : tr("进行中", "Active"), tone: .active)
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
    let rail: CGFloat                                        // 离左边一列多远；第一列 = 0

    var body: some View {
        let below = (desk.projects.value ?? []).under(project.ref)
        VStack(alignment: .leading, spacing: 0) {
            Button { desk.drawer = .project(project.ref) } label: { head(hasRows: !project.managers.isEmpty || !project.positions.isEmpty || !below.isEmpty, below: below.count) }.buttonStyle(.plain).focusRing()
            Crew(desk: desk, project: project)
        }
    }

    private func head(hasRows: Bool, below: Int) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            (Text(number).tracking(Theme.Track.sectionNum) + Text(" ")).font(Theme.Font.sectionNum).padding(.vertical, -9).padding(.top, 34)   // 横轨走在数字上方，不压字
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
                if rail > 0 {   // 横轨：从左边一列的方块中心接过来
                    Rectangle().fill(Theme.wire).frame(width: rail, height: Theme.Line.outline)
                        .offset(x: -rail + 5.5, y: 18.75)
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

// MARK: - 一个项目里的人：经理是块，岗位是行，子项目收在最后
private struct Crew: View {
    @ObservedObject var desk: DeskModel
    let project: ProjectDetail
    var level = 0

    var body: some View {
        // 按 Core 返回的授权地址和岗位地址平铺；只合并完全相同的地址。
        let seats = ProjectSeats.entries(project), managers = seats.filter(\.isManager), staff = seats.filter { !$0.isManager }
        let below = (desk.projects.value ?? []).under(project.ref)
        VStack(alignment: .leading, spacing: 0) {
            if !managers.isEmpty {
                let end = staff.isEmpty && below.isEmpty
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 4) { ForEach(managers) { ManagerCard(desk: desk, party: $0.party, level: level).frame(minWidth: 286, idealWidth: 286, maxWidth: .infinity) } }
                        .fixedSize(horizontal: false, vertical: true).padding(.leading, 24).overlay { SeatWire(isLast: end) { EmptyView() } }
                    VStack(spacing: 0) {
                        ForEach(managers) { s in
                            ManagerCard(desk: desk, party: s.party, level: level).padding(.leading, 24).padding(.bottom, s.id == managers.last?.id ? 0 : 4)
                                .overlay { SeatWire(isLast: end && s.id == managers.last?.id) { EmptyView() } }
                        }
                    }
                    .fixedSize(horizontal: false, vertical: true)
                }
                .padding(.bottom, 6).background(alignment: .bottomLeading) { if !end { Rectangle().fill(Theme.wire).frame(width: Theme.Line.outline, height: 8).offset(x: 4.75) } }
            }
            ForEach(staff) { s in StaffRow(desk: desk, party: s.party, isLast: below.isEmpty && s.id == staff.last?.id) }
            ForEach(below) { p in SubProject(desk: desk, project: p, isLast: p.ref == below.last?.ref, level: level) }
        }
    }
}

/// 岗位上的人：坐在哪个会话里，信箱和收信怎么样。
@MainActor private struct Seat {
    let desk: DeskModel, party: Party
    var threads: [HostThread] { (desk.hosts.value?.threads ?? []).filter { $0.carries(party.to) } }
    var hasWork: Bool { party.activeWorkCount == nil || [party.activeWorkCount, party.waitingWorkCount, party.submittedWorkCount].contains { ($0 ?? 0) > 0 } }
    var tone: Tone { (party.activeWorkCount ?? 0) > 0 ? .active : .done }

    func name(_ font: Font) -> some View {
        Button { desk.openSeat(party.to) } label: {
            Text(party.to).font(font).tracking(-0.17).lineLimit(1).minimumScaleFactor(0.75).truncationMode(.middle).help(party.to)
        }
        .buttonStyle(.plain).focusRing()
    }
    @ViewBuilder var hosts: some View {
        ForEach(threads) { thread in
            let host = hostName(thread.harness)
            Button { desk.showOnHostPage(thread.id) } label: { Text(host).lineLimit(1) }
                .buttonStyle(.plain).focusRing()
                .help(tr("在宿主页查看 \(host) 会话", "View \(host) session on Hosts"))
        }
        if party.isVacant { Text(tr("空缺", "Vacant")) }
    }
    @ViewBuilder var mail: some View {
        let pending = desk.deliveryPending(party.to) ?? party.deliveryPending
        if pending != 0 { Text(pendingDeliveryText(pending)).foregroundStyle(Theme.ink2).lineLimit(1) }
        if let binding = threads.map(\.primary).first(where: \.mailHeld) { MailNote(binding: binding) }
    }
    @ViewBuilder var menu: some View {
        if let thread = threads.first { SessionMenu(desk: desk, thread: thread, shown: [party.to]) } else { Color.clear.frame(width: 28, height: 24) }
    }
    @ViewBuilder var notes: some View {
        if let thread = threads.first { PauseOutcome(desk: desk, thread: thread) }
        let personal = Set(threads.flatMap(\.bindings).filter { $0.position == nil && $0.actor == party.holder && $0.mailbox != party.to }.map(\.mailbox)).sorted()
        ForEach(personal, id: \.self) { address in
            if let pending = desk.deliveryPending(address), pending > 0 {
                Button { desk.openSeat(address, mail: true) } label: {
                    Text(tr("个人信箱 · ", "Personal inbox · ") + pendingDeliveryText(pending)).font(Theme.Font.small).foregroundStyle(Theme.ink2).underline()
                }
                .buttonStyle(.plain).focusRing()
            }
        }
    }
}

/// 经理：派活、验收、批申请的人，一人一块。手上有活就是黑的；子项目里的矮一截。
private struct ManagerCard: View {
    @ObservedObject var desk: DeskModel
    let party: Party
    let level: Int
    var body: some View {
        let seat = Seat(desk: desk, party: party)
        let load = LoadFigures(active: party.activeWorkCount, waiting: party.waitingWorkCount, submitted: party.submittedWorkCount, small: level > 0, onTile: seat.tone == .active)
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: level > 0 ? .center : .top, spacing: 12) {
                VStack(alignment: .leading, spacing: 1) {
                    seat.name(level > 0 ? Theme.Font.rowTitle : Theme.Font.f(19, 700)).padding(.top, 1)
                    HStack(spacing: 12) { Text(tr("经理", "Manager")).foregroundStyle(Theme.ink); seat.hosts; if level > 0 { seat.mail } }.font(Theme.Font.small).foregroundStyle(Theme.ink2)
                }
                Spacer(minLength: 0)
                if level > 0 { load }
                seat.menu
            }
            seat.notes
            if level == 0 {
                Spacer(minLength: 12)
                HStack(alignment: .firstTextBaseline, spacing: 16) { if seat.hasWork { load }; HStack(spacing: 12) { seat.mail }.font(Theme.Font.small) }.frame(minHeight: 30, alignment: .bottom)
            }
        }
        .padding(.leading, 22).padding(.trailing, 8).padding(.vertical, level > 0 ? 10 : 12)
        .frame(maxWidth: .infinity, minHeight: level > 0 ? 62 : 116, maxHeight: .infinity, alignment: .topLeading).tile(seat.tone)
        .contentShape(Rectangle()).onTapGesture { desk.openSeat(party.to) }
    }
}

/// 岗位：一人一行。
private struct StaffRow: View {
    @ObservedObject var desk: DeskModel
    let party: Party
    let isLast: Bool
    var body: some View {
        let seat = Seat(desk: desk, party: party)
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 12) {
                seat.name(Theme.Font.button).layoutPriority(1)
                HStack(spacing: 10) { seat.hosts }.font(Theme.Font.small).foregroundStyle(Theme.ink3)
                Spacer(minLength: 0)
                HStack(spacing: 10) { seat.mail }.font(Theme.Font.small)
                LoadFigures(active: party.activeWorkCount, waiting: party.waitingWorkCount, submitted: party.submittedWorkCount, small: true)
                seat.menu
            }
            seat.notes
        }
        .padding(.leading, 46).padding(.trailing, 8).frame(maxWidth: .infinity, minHeight: 42, alignment: .leading)
        .contentShape(Rectangle()).onTapGesture { desk.openSeat(party.to) }
        .overlay { SeatWire(isLast: isLast) { if seat.tone == .active { StateSquare(tone: .active) } else { Lamp(kind: .unknown) } } }
    }
}

/// 子项目：平时只写经理和合计，点开就在原地看它的人，再往下几层都一样。底色一层深一层浅，看得出套在谁里面。
private struct SubProject: View {
    @ObservedObject var desk: DeskModel
    let project: ProjectDetail
    let isLast: Bool
    let level: Int
    @State private var hover = false

    var body: some View {
        let open = desk.openProjects.contains(project.ref)
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 12) {
                Button { if open { desk.openProjects.remove(project.ref) } else { desk.openProjects.insert(project.ref) } } label: {
                    HStack(spacing: 0) {
                        Image(systemName: "chevron.right").font(.system(size: 10, weight: .bold)).rotationEffect(.degrees(open ? 90 : 0)).frame(width: 11).padding(.trailing, 6)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(project.displayName).font(Theme.Font.rowTitle).tracking(-0.17).underline(hover).lineLimit(1)
                            Text(open ? counts : managers).font(Theme.Font.small).foregroundStyle(Theme.ink2).lineLimit(1).truncationMode(.middle)
                        }
                        Spacer(minLength: 12)
                        if !open {
                            let all = (desk.projects.value ?? []).tree(project.ref)
                            LoadFigures(active: sum(all, \.activeWorkCount), waiting: sum(all, \.waitingWorkCount), submitted: sum(all, \.submittedWorkCount), small: true)
                        }
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain).focusRing().onHover { hover = $0 }
                .accessibilityLabel(Text(project.displayName)).accessibilityValue(Text(open ? tr("已展开", "Expanded") : tr("已收起", "Collapsed")))
                LineButton(tr("详情", "Details")) { desk.drawer = .project(project.ref) }.font(Theme.Font.small)
            }
            .frame(minHeight: 60)
            if open { Crew(desk: desk, project: project, level: level + 1).padding(.bottom, 12) }
        }
        .padding(.leading, 5).padding(.trailing, 14).background(level % 2 == 0 ? Theme.field : Theme.paper, ignoresSafeAreaEdges: [])
        .padding(.leading, 24).padding(.top, 6)
        .overlay(alignment: .top) { SeatWire(isLast: isLast, at: 36) { EmptyView() } }
    }

    private func sum(_ all: [ProjectDetail], _ key: KeyPath<ProjectDetail, Int?>) -> Int? {
        let known = all.compactMap { $0[keyPath: key] }
        return known.isEmpty ? nil : known.reduce(0, +)
    }
    private var counts: String {
        let below = (desk.projects.value ?? []).under(project.ref).count
        return tr("经理 \(project.managers.count) · 岗位 \(project.positions.count)", "Managers \(project.managers.count) · Positions \(project.positions.count)") + (below == 0 ? "" : tr(" · 子项目 \(below)", " · Sub-projects \(below)"))
    }
    private var managers: String {
        let here = project.managers.filter { !$0.isVacant }
        return here.isEmpty ? tr("经理空缺", "No manager") : tr("经理  ", "Manager  ") + here.map(\.to).joined(separator: "  ")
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
    var at: CGFloat? = nil                                   // 横线接在多高；不给就是正中
    @ViewBuilder let mark: Mark
    var body: some View {
        let lineX: CGFloat = 5.5, left: CGFloat = 24
        GeometryReader { g in
            let mid = at ?? g.size.height / 2
            ZStack(alignment: .topLeading) {
                Rectangle().fill(Theme.wire).frame(width: Theme.Line.outline, height: isLast ? mid : g.size.height).offset(x: lineX - 0.75)
                Rectangle().fill(Theme.wire).frame(width: left - lineX, height: Theme.Line.outline).offset(x: lineX, y: mid - 0.75)
                mark.offset(x: left, y: mid - Theme.marker / 2)
            }
        }
        .allowsHitTesting(false)
    }
}

/// 几件进行中、几件等着：数字大，字小；零不写。
private struct LoadFigures: View {
    let active: Int?, waiting: Int?, submitted: Int?
    var small = false, onTile = false
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 16) {
            if active == nil { Text(tr("Work 未知", "Work unknown")).font(Theme.Font.small).foregroundStyle(Theme.ink2) }
            one(active, tr("进行中", "Active"), accent: true); one(waiting, tr("等待中", "Waiting")); one(submitted, tr("待审", "In review"))
        }
        .fixedSize()
    }
    @ViewBuilder private func one(_ n: Int?, _ name: String, accent: Bool = false) -> some View {
        if let n, n > 0 {
            HStack(alignment: .firstTextBaseline, spacing: 5) {
                Text("\(n)").font(small ? Theme.Font.loadSmall : Theme.Font.load).tracking(-0.6)
                Text(name).font(Theme.Font.small)
                if accent { Rectangle().fill(onTile ? Theme.accentOn : Theme.accentFlat).frame(width: 10, height: 10).accessibilityHidden(true) }
            }
        }
    }
}

/// 和宿主页同一条规则：没任岗位就是未分配。
private struct UnassignedBlock: View {
    @ObservedObject var desk: DeskModel
    var body: some View {
        let panel: Panel = if case .done(let hosts) = desk.hosts { .done(hosts.map(\.unassigned)) } else { .loading }
        FoldGroup(open: desk.unassignedOpen) { desk.unassignedOpen.toggle() } head: { fold in
            FoldRow(open: desk.unassignedOpen, toggle: fold) {
                Text(tr("未任职的会话", "Sessions without a position")).font(Theme.Font.rowTitle)
                Text(panel.text { "\($0.count)" }).font(Theme.Font.count).foregroundStyle(Theme.ink2)
                Spacer(minLength: 0)
            }
        } rows: {
            PanelBody(panel: panel) { list in
                VStack(alignment: .leading, spacing: 0) {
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
