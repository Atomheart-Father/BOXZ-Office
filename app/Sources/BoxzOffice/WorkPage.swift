import SwiftUI
import OfficeClient

/// 一个项目的大 Work，会重复的也在里面；小 Work 留在大 Work 的抽屉里。
struct WorkPage: View {
    @ObservedObject var desk: DeskModel
    @State private var reviewOpen = false
    @State private var newWork: WorkForm?
    @State private var pageSize = CGSize(width: 1376, height: 836)
    @State private var plan = MapPlan()
    @State private var search = ""
    @AppStorage("compareWidth") private var compareWidth = 560.0
    @State private var room: CGFloat = 1440

    private var workVisibility: ProjectDetail.WorkVisibility {
        desk.workVisibility(in: desk.currentWorkTab)
    }

    var body: some View {
        let most = max(ComparePanel.least, room - 440), width = min(max(compareWidth, ComparePanel.least), most)
        HStack(spacing: 0) {
            page
            if desk.comparing {
                PanelEdge(width: $compareWidth, shown: width, range: ComparePanel.least...most).zIndex(1)
                ComparePanel(desk: desk, width: width)
            }
        }
        .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)        // 按窗口给的宽度量，不按里面撑出来的量
        .onGeometryChange(for: CGFloat.self) { $0.size.width } action: { room = $0 }
    }

    private var page: some View {
        let nodes = desk.mainWorkInTab.map { NodeFacts(row: $0) }, query = search.trimmingCharacters(in: .whitespacesAndNewlines)
        return PageScaffold(maxWidth: .infinity) {          // 图用满窗口
            VStack(alignment: .leading, spacing: 0) {
                header
                if let tab = desk.currentWorkTab {
                    SubProjectTabs(desk: desk, current: tab).padding(.top, 18)
                    if workVisibility != .none { mainToolbar(nodes, searching: !query.isEmpty).padding(.top, 16) }
                }
            }
            .pageHead(bottom: 8)
            if reviewOpen { reviewList.padding(.top, 20).padding(.bottom, 20) }
            if let tab = desk.currentWorkTab {
                NewWork(desk: desk, project: tab, form: $newWork)
                if workVisibility == .none {
                    Text(workVisibility.note ?? "").font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 40)
                } else {
                    if !query.isEmpty {
                        WorkSearch(desk: desk, project: tab, query: query, choose: choose).id(tab).padding(.top, 16)
                    } else { PanelBody(panel: desk.mainWork) { list in
                        if list.items.isEmpty {
                            let message = desk.workPageMode.currentOnly
                                ? tr("没有未结束的 Work", "No open Work")
                                : tr("没有可见的 Work", "No visible Work")
                            Text(message).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.vertical, 20)
                        } else {
                            graph(nodes)
                        }
                    } }
                    if case .done = desk.mainWork, desk.mainWork.fact != nil {
                        BoxButton(title: tr("重试", "Retry")) { Task { await desk.loadMainWork() } }
                    }
                }
            } else {
                PanelBody(panel: desk.projects) { _ in
                    Text(tr("暂无项目", "No projects")).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 40)
                }
            }
            ReadAt(desk: desk, what: "Work", fact: desk.currentWorkTab == nil ? desk.projects.fact : workVisibility == .none ? nil : desk.mainWork.fact).padding(.top, 40)
        }
        .onGeometryChange(for: CGSize.self) { $0.size } action: { pageSize = $0 }
    }

    /// 比较栏开着、页面变窄时，两个按钮排到项目页签下面。
    private var header: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top, spacing: 12) { tabs; Spacer(minLength: 0); if pageSize.width >= 760 { buttons } }
            if pageSize.width < 760 { HStack(spacing: 12) { buttons } }
        }
    }

    @ViewBuilder private var tabs: some View {
        Text(Page.work.title).font(Theme.Font.sectionTitle).frame(height: Theme.control).padding(.trailing, 12)
        FlowLayout(spacing: 22) {
            ForEach(desk.workTabs, id: \.self) { ref in
                ProjectTab(title: desk.projectName(ref), on: ref == desk.currentWorkTab.flatMap { (desk.projects.value ?? []).path(to: $0).first?.ref }) { desk.workTab = ref }
            }
        }
    }

    @ViewBuilder private var buttons: some View {
        if desk.currentWorkTab != nil, workVisibility == .full { BoxButton(title: tr("新建 Work", "New Work")) { newWork = WorkForm() }.fixedSize() }
        let count = desk.reviews.text { "\($0.total)" }
        ReviewButton(title: tr("待你审核 \(count)", "Awaiting your review · \(count)"), waiting: (desk.reviews.value?.total ?? 0) > 0, open: reviewOpen) { reviewOpen.toggle() }.fixedSize()
    }

    /// 比较栏开着、窗口又窄时分成两行。
    private func mainToolbar(_ nodes: [NodeFacts], searching: Bool) -> some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: 12) { finding(searching); compareButton; Spacer(minLength: 0); counting(nodes, searching) }
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 12) { finding(searching) }
                HStack(spacing: 12) { compareButton; Spacer(minLength: 0); counting(nodes, searching) }
            }
        }
    }

    @ViewBuilder private func finding(_ searching: Bool) -> some View {
        BoxSegments(title: tr("显示哪些 Work", "Which Work to show"), selection: $desk.workPageMode,
                    options: WorkPageMode.allCases.map { ($0, $0.title) })
            .disabled(searching)
        SearchField(prompt: tr("搜索编号或内容", "Search by number or text"), text: $search)
    }

    private var compareButton: some View {
        let picked = desk.workPicked.isEmpty ? "" : tr("（\(desk.workPicked.count)）", " (\(desk.workPicked.count))")
        return BoxButton(title: tr("比较", "Compare") + picked, primary: desk.comparing, small: true) { desk.comparing.toggle() }.fixedSize()
    }

    @ViewBuilder private func counting(_ nodes: [NodeFacts], _ searching: Bool) -> some View {
        let names = Self.modelNames(nodes)
        if !searching, !names.isEmpty || !desk.workModels.isEmpty { modelFilter(names) }
        if !searching, let list = desk.mainWork.value {
            VStack(alignment: .trailing, spacing: 2) {
                Text(tr("\(list.items.count) 件", "\(list.items.count) \(pl(list.items.count, "item"))"))
                if let note = workVisibility.note { Text(note) }
            }
            .font(Theme.Font.small).foregroundStyle(Theme.ink3).fixedSize()
        }
    }

    private func loadReviews(_ cursor: String?) { Task { await desk.loadReviews(cursor: cursor) } }

    /// 待你审核的活：点一件打开抽屉，通过 / 退回在那里（原来的审核入口）。
    private var reviewList: some View {
        VStack(alignment: .leading, spacing: 0) {
            PanelBody(panel: desk.reviews) { page in
              VStack(alignment: .leading, spacing: 0) {
              if page.items.isEmpty { Text(tr("本页没有可审核的 Work", "No reviewable Work on this page")).foregroundStyle(Theme.ink3) }
              ForEach(page.items) { w in
                WorkLine(row: w, trailing: workAssigneeName(w, desk: desk)) { desk.openWork(w.ref) }
              }
              PageButtons(cursor: desk.reviewCursor, next: page.nextCursor, go: loadReviews).padding(.top, 12)
              }
            }
            if case .done = desk.reviews, desk.reviews.fact != nil {
                HStack {
                    BoxButton(title: tr("重试", "Retry")) { loadReviews(desk.reviewCursor) }
                    PageButtons(cursor: desk.reviewCursor, next: nil, go: loadReviews)
                }.padding(.top, 12)
            }
        }
        .frame(maxWidth: 640, alignment: .leading)
    }

    // MARK: 图

    private func graph(_ all: [NodeFacts]) -> some View {
        let room = CGSize(width: max(320, pageSize.width - 2 * Theme.pad), height: max(320, pageSize.height - 300))
        let others = elsewhere(all.map(\.row)), all = all + others
        let layout = plan.layout(all.map(\.row), room)
        let open: String? = if case .work(let ref) = desk.drawer { ref } else { nil }
        return WorkMap(layout: layout, nodes: all, maxHeight: room.height, open: open, picked: desk.comparing ? desk.workPicked : [], covered: desk.drawer != nil, models: desk.workModels, choose: choose) { f in
            if f.elsewhere { ElsewhereNode(row: f.row, open: open == f.row.ref) { choose(f.row.ref) } }
            else { GraphNode(desk: desk, facts: f, picked: desk.workPicked.contains(f.row.ref), dim: f.isDim(desk.workModels)) { choose(f.row.ref) } }
        }
        .equatable()
        .id((desk.currentWorkTab ?? "") + (desk.workPageMode.currentOnly ? "/current" : ""))      // 换项目、换视图就重新看整张
    }

    /// 图上的来源在别的项目里：上级交下来的那件；看全部时还有用到的别的项目的成果。只知道编号、内容和在哪个项目。
    private func elsewhere(_ rows: [WorkRow]) -> [NodeFacts] {
        var seen = Set(rows.map(\.ref)), out: [NodeFacts] = []
        for r in rows {
            for link in r.summary?.relations ?? [] where WorkRow.project(of: link.target) != r.projectRef
                && (link.kind == "belongs_to" || link.kind == WorkEdge.kind && !desk.workPageMode.currentOnly) && seen.insert(link.target).inserted {
                let project = WorkRow.project(of: link.target)
                out.append(NodeFacts(row: WorkRow(elsewhere: link.target, objective: link.objective, project: desk.projectName(project)), elsewhere: true))
            }
        }
        return out
    }

    /// 点一下打开。比较栏开着，或者按住 ⌘ 点，是加进比较。
    private func choose(_ ref: String) {
        if desk.comparing || NSEvent.modifierFlags.contains(.command) { desk.pick(ref) } else { desk.openWork(ref) }
    }

    /// 这个项目里出现过的模型（"未知"排最后）。
    private static func modelNames(_ all: [NodeFacts]) -> [String] {
        let s = Set(all.flatMap(\.filterKeys))
        return s.filter { $0 != NodeFacts.unknown }.sorted() + (s.contains(NodeFacts.unknown) ? [NodeFacts.unknown] : [])
    }

    private func modelFilter(_ names: [String]) -> some View {
        let clear = desk.workModels.isEmpty ? [] : [MenuRow(title: tr("清除筛选", "Clear filter")) { desk.workModels = [] }]
        return BoxMenu(title: tr("模型", "Models"), rows: { names.map { model in
            let on = desk.workModels.contains(model)
            return MenuRow(title: model, checked: on) { if on { desk.workModels.remove(model) } else { desk.workModels.insert(model) } }
        } + clear }) { active in
            let count = desk.workModels.count
            HStack(spacing: 8) {
                Text(count == 0 ? tr("模型", "Models") : tr("模型（\(count)）", "Models (\(count))"))
                Image(systemName: "chevron.down").font(.system(size: 9, weight: .bold))
            }
            .font(Theme.Font.small).foregroundStyle(active ? Theme.ink : Theme.ink2)
        }.fixedSize()
    }
}

// MARK: - 搜索

/// 找到的 Work，大小都有，不管结束没有；小 Work 写明属于哪件大 Work。
private struct WorkSearch: View {
    @ObservedObject var desk: DeskModel
    let project: String
    let query: String
    let choose: (String) -> Void
    @State private var found: Panel<WorkList> = .loading
    @State private var cursor: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            PanelBody(panel: found) { list in
                Text(tr("找到 \(list.total) 件", "\(list.total) found")).font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.vertical, 6)
                ForEach(list.items) { row in
                    HStack(spacing: 12) {
                        if desk.comparing { Square(filled: desk.workPicked.contains(row.ref), tone: Theme.ink) }
                        WorkLine(row: row, trailing: trailing(row)) { choose(row.ref) }
                    }
                }
            }
            PageButtons(cursor: cursor, next: found.value?.nextCursor) { cursor = $0 }.padding(.top, 12)
        }
        .onChange(of: query) { cursor = nil }
        .task(id: [query, cursor ?? "", desk.refreshedAt?.description ?? ""]) {
            try? await Task.sleep(for: .milliseconds(200))           // 打字时不必每个字都查
            guard !Task.isCancelled else { return }
            let reads = desk.reads, query = query, project = project, cursor = cursor
            let result = await Task.detached { reads.findWork(query, projectRef: project, cursor: cursor) }.value
            if !Task.isCancelled { found = .done(result) }
        }
    }

    private func trailing(_ row: WorkRow) -> String {
        row.parent.map { tr("属于 \($0) · ", "Part of \($0) · ") + row.stateName } ?? row.stateName
    }
}

// MARK: - 节点的事实

@MainActor struct NodeFacts {
    static var unknown: String { tr("未知", "Unknown") }
    let row: WorkRow
    /// 在别的项目里，只在这张图上当来源。
    var elsewhere = false
    var usage: WorkUsageCard? { row.summary?.usage }
    /// 我指向谁；没读到 = nil。
    var relations: [WorkRelation]? { row.summary?.relations }
    /// 谁指向我；没读到 = nil。
    var reversed: [WorkRelation]? { row.summary?.reversed }
    var collaboratorCount: Int { (reversed ?? []).filter { $0.kind == "belongs_to" && $0.target != row.ref }.count }
    /// 筛选用：承办 + 审核涉及的全部模型；一个都没有 = {未知}。
    var filterKeys: Set<String> {
        let m = (usage?.models ?? []).map { $0 ?? Self.unknown }
        return m.isEmpty ? [Self.unknown] : Set(m)
    }
    func isDim(_ models: Set<String>) -> Bool { !models.isEmpty && models.isDisjoint(with: filterKeys) }
}

// MARK: - 节点

private struct GraphNode: View {
    @ObservedObject var desk: DeskModel
    let facts: NodeFacts
    let picked: Bool
    let dim: Bool
    let choose: () -> Void
    @State private var hover = false

    var body: some View {
        let w = facts.row
        let open = desk.drawer == .work(w.ref)
        let tone = w.tone(mine: w.reviewer == "boss")
        let who = w.state == .submitted && !w.reviewer.isEmpty ? desk.seatName(w.reviewer) : workAssigneeName(w, desk: desk)
        ZStack(alignment: .topTrailing) {
            Button(action: choose) {
                VStack(alignment: .leading, spacing: 0) {
                    HStack(spacing: 8) {
                        Text(w.ref).font(Theme.Font.mark.weight(.semibold))
                        if w.recurrence != nil { Image(systemName: "repeat").font(.system(size: 9, weight: .semibold)).accessibilityLabel(Text(tr("重复", "Repeats"))) }
                        Spacer(minLength: 0)
                        if tone == .active { Rectangle().fill(Theme.accentOn).frame(width: 9, height: 9).accessibilityHidden(true) }
                        Text(w.stateName).font(Theme.Font.small.weight(.semibold)).foregroundStyle(tone == .done || tone == .planned ? tone.side : tone.words)
                        if desk.comparing { Square(filled: picked, tone: Theme.ink) }
                    }
                    .foregroundStyle(tone.side)
                    Text(w.objective).font(tone == .active || tone == .mine ? Theme.Font.head : tone == .done || tone == .planned ? Theme.Font.f(14, 500) : Theme.Font.f14Bold).foregroundStyle(tone == .done || tone == .planned ? tone.side : tone.words).lineLimit(tone == .active || tone == .mine ? 3 : 2).fixedSize(horizontal: false, vertical: true).padding(.top, 6)
                    Spacer(minLength: 0)
                    HStack(spacing: 7) {
                        Text(who).truncationMode(.middle)
                        Spacer(minLength: 0)
                        if let left = w.stepsLeft { Text(left).foregroundStyle(tone.words).layoutPriority(1) }
                        else if facts.collaboratorCount > 0 { Text(tr("协作 \(facts.collaboratorCount)", "Team \(facts.collaboratorCount)")) }
                    }
                    .font(Theme.Font.small).foregroundStyle(tone.side).lineLimit(1)
                }
                .padding(12)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                .tile(tone)
                .overlay { if hover { Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair) } }
                .overlay { if open { Rectangle().strokeBorder(tone == .mine ? Theme.ink : Theme.red, lineWidth: 3) } else if picked, desk.comparing { Rectangle().strokeBorder(Theme.ink, lineWidth: 2.5) } }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain).onHover { hover = $0 }.focusRing()
            .accessibilityLabel(Text([w.ref, w.objective, w.stateName, w.stepsLeft].compactMap(\.self).joined(separator: " · "))).accessibilityAddTraits(picked && desk.comparing ? .isSelected : [])
        }
        .opacity(dim ? 0.26 : 1)
    }
}

/// 别的项目的一件：灰底、没有框，写明在哪个项目。
private struct ElsewhereNode: View {
    let row: WorkRow
    let open: Bool
    let choose: () -> Void
    @State private var hover = false

    var body: some View {
        Button(action: choose) {
            VStack(alignment: .leading, spacing: 4) {
                Text(row.ref).font(Theme.Font.mark.weight(.semibold))
                Text(row.objective).font(Theme.Font.f14Bold).lineLimit(2).underline(hover).fixedSize(horizontal: false, vertical: true)
                Text(row.stateName).font(Theme.Font.small).lineLimit(1)
            }
            .foregroundStyle(Theme.ink2).padding(.horizontal, 11).padding(.vertical, 9)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .background(Theme.paper2, ignoresSafeAreaEdges: [])
            .overlay { if open { Rectangle().strokeBorder(Theme.red, lineWidth: 3) } }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).onHover { hover = $0 }.focusRing()
        .accessibilityLabel(Text([row.ref, row.objective, row.stateName].joined(separator: " · ")))
    }
}

// MARK: - 项目页签
/// 最外层的项目：只有字，选中的压一道细线。
private struct ProjectTab: View {
    let title: String, on: Bool
    let choose: () -> Void
    @State private var hover = false
    var body: some View {
        Button(action: choose) {
            Text(title).font(Theme.Font.rowTitle).tracking(-0.17).lineLimit(1).foregroundStyle(on || hover ? Theme.ink : Theme.ink3)
                .padding(.bottom, 4).overlay(alignment: .bottom) { if on { Rectangle().fill(Theme.ink).frame(height: 1.5) } }
                .frame(height: Theme.control).contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing().onHover { hover = $0 }.accessibilityAddTraits(on ? .isSelected : [])
    }
}

/// 有东西等你审，这个按钮才有颜色。
private struct ReviewButton: View {
    let title: String, waiting: Bool, open: Bool
    let action: () -> Void
    var body: some View {
        if waiting && !open {
            Button(action: action) {
                Text(title).font(Theme.Font.button).padding(.horizontal, 16).frame(minHeight: Theme.control).tile(.mine).contentShape(Rectangle())
            }
            .buttonStyle(.plain).focusRing()
        } else { BoxButton(title: title, primary: open, action: action) }
    }
}


private struct SubProjectTabs: View {
    @ObservedObject var desk: DeskModel
    let current: String
    var body: some View {
        let all = desk.projects.value ?? [], path = all.path(to: current)
        VStack(alignment: .leading, spacing: 10) {
            // 有子项目的，下面多一行；再往下还有，就再多一行。
            ForEach(Array(path.enumerated()), id: \.element.id) { i, p in
                let below = all.under(p.ref)
                if !below.isEmpty {
                    FlowLayout(spacing: 20, rowSpacing: 6) {
                        LevelTab(title: tr("本项目", "This project"), project: p, on: p.ref == current) { desk.workTab = p.ref }
                        ForEach(below) { q in LevelTab(title: q.displayName, project: q, on: i + 1 < path.count && path[i + 1].ref == q.ref) { desk.workTab = q.ref } }
                    }
                }
            }
        }
    }
}

/// 子项目那一行里的一个。有多少在做放在悬停里：这个数连小 Work 也算，和图上的件数不是一回事。
private struct LevelTab: View {
    let title: String
    let project: ProjectDetail
    let on: Bool
    let choose: () -> Void
    @State private var hover = false

    var body: some View {
        Button(action: choose) {
            HStack(spacing: 6) {
                if (project.activeWorkCount ?? 0) > 0 { StateSquare(tone: .active).scaleEffect(0.8) }
                Text(title).font(on ? Theme.Font.f14Bold : Theme.Font.f14).foregroundStyle(on || hover ? Theme.ink : Theme.ink2)
            }
            .padding(.bottom, 4).overlay(alignment: .bottom) { if on { Rectangle().fill(Theme.ink).frame(height: 1.5) } }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing().onHover { hover = $0 }.accessibilityAddTraits(on ? .isSelected : [])
        .help(([project.ref] + project.workLines).joined(separator: " · "))
    }
}

/// 简单的换行排布：一行放不下就折到下一行。
struct FlowLayout: Layout {
    var spacing: CGFloat = 8
    var rowSpacing: CGFloat? = nil
    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        arrange(width: proposal.width ?? .infinity, subviews).size
    }
    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        let a = arrange(width: bounds.width, subviews)
        for (i, f) in a.frames.enumerated() { subviews[i].place(at: CGPoint(x: bounds.minX + f.minX, y: bounds.minY + f.minY), proposal: ProposedViewSize(f.size)) }
    }
    private func arrange(width: CGFloat, _ subviews: Subviews) -> (frames: [CGRect], size: CGSize) {
        var x: CGFloat = 0, y: CGFloat = 0, rowH: CGFloat = 0, maxW: CGFloat = 0
        var frames: [CGRect] = []
        for v in subviews {
            let s = v.sizeThatFits(.unspecified)
            if x > 0, x + s.width > width { x = 0; y += rowH + (rowSpacing ?? spacing); rowH = 0 }
            frames.append(CGRect(x: x, y: y, width: s.width, height: s.height))
            x += s.width + spacing; rowH = max(rowH, s.height); maxW = max(maxW, x - spacing)
        }
        return (frames, CGSize(width: maxW, height: y + rowH))
    }
}

@MainActor
func workAssigneeName(_ work: WorkRow, desk: DeskModel) -> String {
    work.temporaryWorker ? tr("临时工", "Temporary") : desk.seatName(work.assignee)
}

/// One Work on one line: what it is, then who or when. Opens the Work.
struct WorkLine: View {
    let row: WorkRow
    let trailing: String
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 12) {
                WorkMark(row)
                Text(row.ref).font(Theme.Font.mono)
                Text(row.objective).font(Theme.Font.f14).lineLimit(1)
                Spacer(minLength: 0)
                Text(trailing).font(Theme.Font.small).foregroundStyle(row.trouble == nil ? Theme.ink3 : Theme.bad).fixedSize()
            }
            .padding(.vertical, 9).contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing().help(row.objective)
        .overlay(alignment: .bottom) { Rule() }
    }
}
