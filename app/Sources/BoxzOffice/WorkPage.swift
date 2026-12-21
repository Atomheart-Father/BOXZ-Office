import SwiftUI
import OfficeClient

/// 项目主线和周期 Work 共用一个工作台，协作子件留在主件抽屉。
struct WorkPage: View {
    @ObservedObject var desk: DeskModel
    @State private var reviewOpen = false
    @State private var pageSize = CGSize(width: 1376, height: 836)
    @State private var plan = MapPlan()
    @State private var search = ""

    private var workVisibility: ProjectDetail.WorkVisibility {
        desk.workVisibility(in: desk.currentWorkTab)
    }

    var body: some View {
        let nodes = desk.mainWorkInTab.map { NodeFacts(row: $0) }
        PageScaffold(maxWidth: .infinity) {          // 图用满窗口
            header
            if reviewOpen { reviewList.padding(.top, 12) }
            if let tab = desk.currentWorkTab {
                ProjectTabs(desk: desk, current: tab).padding(.top, 18)
                if workVisibility == .none {
                    Text(workVisibility.note ?? "").font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 40)
                } else {
                    let query = search.trimmingCharacters(in: .whitespacesAndNewlines)
                    mainToolbar(nodes, searching: !query.isEmpty).padding(.top, 16).padding(.bottom, 8)
                    if !query.isEmpty {
                        WorkSearch(desk: desk, project: tab, query: query).id(tab)
                    } else { PanelBody(panel: desk.mainWork) { list in
                        if list.items.isEmpty {
                            let message = desk.workPageMode.currentOnly
                                ? tr("没有未结束的主线 Work", "No open project Work")
                                : tr("没有可见的主线 Work", "No visible project Work")
                            Text(message).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.vertical, 20)
                        } else {
                            graph(nodes)
                        }
                    } }
                    if case .done = desk.mainWork, desk.mainWork.fact != nil {
                        BoxButton(title: tr("重试", "Retry")) { Task { await desk.loadMainWork() } }
                    }
                    RecurringWorkSection(desk: desk, project: tab)
                        .id(tab + "/" + workVisibility.rawValue)
                        .padding(.top, 24)
                }
            } else {
                PanelBody(panel: desk.projects) { _ in
                    Text(tr("0 个项目", "No projects")).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 40)
                }
            }
            ReadAt(desk: desk, what: "Work", fact: desk.currentWorkTab == nil ? desk.projects.fact : workVisibility == .none ? nil : desk.mainWork.fact).padding(.top, 40)
        }
        .onGeometryChange(for: CGSize.self) { $0.size } action: { pageSize = $0 }
        .safeAreaInset(edge: .bottom, spacing: 0) { if desk.workPicked.count >= 2 { CompareBar(desk: desk, refs: desk.workPicked) { desk.workPicked = [] } } }
    }

    private var header: some View {
        HStack(alignment: .firstTextBaseline, spacing: 12) {
            Text(Page.work.title).font(Theme.Font.sectionTitle)
            Spacer()
            let count = desk.reviews.text { "\($0.total)" }
            BoxButton(title: tr("待你审核 \(count)", "Awaiting your review · \(count)"), primary: reviewOpen) {
                reviewOpen.toggle()
            }
        }
    }

    private func mainToolbar(_ nodes: [NodeFacts], searching: Bool) -> some View {
        HStack(spacing: 12) {
            BoxSegments(title: tr("主线 Work 视图", "Project Work view"), selection: $desk.workPageMode,
                        options: WorkPageMode.allCases.map { ($0, $0.title) })
                .disabled(searching)
            SearchField(prompt: tr("搜编号或内容", "Search by number or text"), text: $search)
            Spacer(minLength: 0)
            let names = Self.modelNames(nodes)
            if !searching, !names.isEmpty || !desk.workModels.isEmpty { modelFilter(names) }
            if !searching, let list = desk.mainWork.value {
                VStack(alignment: .trailing, spacing: 2) {
                    Text(tr("\(list.items.count) 件", "\(list.items.count) items"))
                    if let note = workVisibility.note { Text(note) }
                }
                .font(Theme.Font.small).foregroundStyle(Theme.ink3).fixedSize()
            }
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
        let room = CGSize(width: max(320, pageSize.width - 2 * Theme.pad - 28), height: max(320, pageSize.height - 300))
        let layout = plan.layout(all.map(\.row), room)
        let open: String? = if case .work(let ref) = desk.drawer { ref } else { nil }
        return WorkMap(layout: layout, nodes: all, maxHeight: room.height, open: open, picked: desk.workPicked, covered: desk.drawer != nil, models: desk.workModels, choose: choose) { f in
            GraphNode(desk: desk, facts: f, picked: desk.workPicked.contains(f.row.ref), dim: f.isDim(desk.workModels), choose: { choose(f.row.ref) }) { toggle(f.row.ref) }
        }
        .equatable()
        .id((desk.currentWorkTab ?? "") + (desk.workPageMode.currentOnly ? "/current" : ""))      // 换项目、换视图就重新看整张
    }

    /// 点一下打开；按住 ⌘ 点是选中来比较。
    private func choose(_ ref: String) {
        if NSEvent.modifierFlags.contains(.command) { toggle(ref) } else { desk.openWork(ref) }
    }
    private func toggle(_ ref: String) { if let i = desk.workPicked.firstIndex(of: ref) { desk.workPicked.remove(at: i) } else { desk.workPicked.append(ref) } }

    /// 这个项目里出现过的模型（"未知"排最后）。
    private static func modelNames(_ all: [NodeFacts]) -> [String] {
        let s = Set(all.flatMap(\.filterKeys))
        return s.filter { $0 != NodeFacts.unknown }.sorted() + (s.contains(NodeFacts.unknown) ? [NodeFacts.unknown] : [])
    }

    private func modelFilter(_ names: [String]) -> some View {
        let clear = desk.workModels.isEmpty ? [] : [MenuRow(title: tr("清除筛选", "Clear filter")) { desk.workModels = [] }]
        return BoxMenu(title: tr("模型", "Models"), rows: names.map { model in
            let on = desk.workModels.contains(model)
            return MenuRow(title: model, checked: on) { if on { desk.workModels.remove(model) } else { desk.workModels.insert(model) } }
        } + clear) { active in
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
    @State private var found: Panel<WorkList> = .loading
    @State private var cursor: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            PanelBody(panel: found) { list in
                Text(tr("找到 \(list.total) 件", "\(list.total) found")).font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.vertical, 6)
                ForEach(list.items) { row in WorkLine(row: row, trailing: trailing(row)) { desk.openWork(row.ref) } }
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
        let state = row.waiting ? tr("等待中", "Waiting") : row.state.displayName
        return row.parent.map { tr("属于 \($0) · ", "Part of \($0) · ") + state } ?? state
    }
}

// MARK: - 节点的事实（节点和比较栏共用）

@MainActor struct NodeFacts {
    static var unknown: String { tr("未知", "Unknown") }
    let row: WorkRow
    var usage: WorkUsageCard? { row.summary?.usage }
    /// 我指向谁；没读到 = nil。
    var relations: [WorkRelation]? { row.summary?.relations }
    /// 谁指向我；没读到 = nil。
    var reversed: [WorkRelation]? { row.summary?.reversed }
    var collaboratorCount: Int { (reversed ?? []).filter { $0.kind == "belongs_to" && $0.target != row.ref }.count }
    var rounds: Int? { row.summary?.reviewRounds }
    var spent: UsageCell? { usage.flatMap { $0.covered ? $0.assignee?.cell : nil } }
    /// 承办用的模型（没拆 / 没读到 = 空 = "未知"）。
    var assigneeModels: [String] { (usage?.assigneeModels ?? []).map { $0 ?? Self.unknown } }
    /// 筛选用：承办 + 审核涉及的全部模型；一个都没有 = {未知}。
    var filterKeys: Set<String> {
        let m = (usage?.models ?? []).map { $0 ?? Self.unknown }
        return m.isEmpty ? [Self.unknown] : Set(m)
    }
    func isDim(_ models: Set<String>) -> Bool { !models.isEmpty && models.isDisjoint(with: filterKeys) }
    var modelText: String { assigneeModels.isEmpty ? Self.unknown : assigneeModels.joined(separator: tr("、", ", ")) }

    static func n(_ v: Int?) -> String { v.map(TokenFmt.short) ?? unknown }
    var inText: String { Self.n(spent?.tokensIn) }
    var outText: String { Self.n(spent?.tokensOut) }
    var cacheText: String { Self.n(spent?.tokensCache) }
    var roundsText: String { rounds.map { tr("\($0) 轮", "\($0)") } ?? Self.unknown }
}

// MARK: - 节点

private struct GraphNode: View {
    @ObservedObject var desk: DeskModel
    let facts: NodeFacts
    let picked: Bool
    let dim: Bool
    let choose: () -> Void
    let toggle: () -> Void
    @State private var hover = false

    var body: some View {
        let w = facts.row
        let open = desk.drawer == .work(w.ref)
        ZStack(alignment: .topTrailing) {
            Button(action: choose) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(w.ref).font(Theme.Font.mark.weight(.semibold)).foregroundStyle(Theme.ink3)
                    Text(w.objective).font(Theme.Font.f14Bold).lineLimit(2).fixedSize(horizontal: false, vertical: true)
                    HStack(spacing: 8) {
                        Text(w.waiting ? tr("等待中", "Waiting") : w.state.displayName)
                        if w.state == .submitted, !w.reviewer.isEmpty {
                            let reviewer = desk.seatName(w.reviewer)
                            Text(tr("审核 \(reviewer)", "Review · \(reviewer)")).lineLimit(1)
                        } else {
                            Text(workAssigneeName(w, desk: desk)).lineLimit(1).minimumScaleFactor(0.75).truncationMode(.middle)
                        }
                        if facts.collaboratorCount > 0 {
                            Text(tr("协作 \(facts.collaboratorCount)", "Team \(facts.collaboratorCount)"))
                        }
                    }.font(Theme.Font.small).foregroundStyle(Theme.ink2).lineLimit(1)
                }
                .padding(.horizontal, 11).padding(.vertical, 9)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                .background(hover ? Theme.paper2 : Theme.paper, ignoresSafeAreaEdges: [])
                .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair))
                .overlay { if open { Rectangle().strokeBorder(Theme.red, lineWidth: 3) } else if picked { Rectangle().strokeBorder(Theme.ink, lineWidth: 2.5) } }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain).onHover { hover = $0 }.focusRing()
            .accessibilityLabel(Text(w.ref + " · " + w.objective + " · " + w.state.displayName))
            Button(action: toggle) {                                                              // 右上角：选中以便比较
                Square(filled: picked, tone: Theme.ink).padding(7).contentShape(Rectangle())
            }
            .buttonStyle(.plain).help(tr("选中，和别的节点并排比较", "Pick to compare side by side"))
        }
        .opacity(dim ? 0.26 : 1)
    }
}

// MARK: - 并排比较

private struct CompareBar: View {
    @ObservedObject var desk: DeskModel
    let refs: [String]
    let clear: () -> Void
    private let labelW: CGFloat = 72, colW: CGFloat = 214

    var body: some View {
        let items = refs.compactMap { r in desk.mainWorkInTab.first { $0.ref == r }.map { NodeFacts(row: $0) } }
        VStack(alignment: .leading, spacing: 0) {
            Rectangle().fill(Theme.ink).frame(height: Theme.Line.hair)
            HStack(alignment: .top, spacing: 0) {
                VStack(alignment: .leading, spacing: 6) {
                    Text(tr("并排比较", "Compare")).font(Theme.Font.head)
                    BoxButton(title: tr("清除", "Clear"), action: clear)
                }
                .frame(width: 112, alignment: .leading)
                ScrollView(.horizontal) {
                    HStack(alignment: .top, spacing: 0) {
                        labels
                        ForEach(items, id: \.row.ref) { f in column(f) }
                    }
                }
            }
            .padding(.horizontal, Theme.pad).padding(.vertical, 14)
        }
        .background(Theme.paper, ignoresSafeAreaEdges: [])
    }

    private var labels: some View {
        VStack(alignment: .leading, spacing: 5) {
            ForEach([tr("工作", "Work"), tr("承办", "Assignee"), tr("模型", "Model"), tr("入", "In"), tr("出", "Out"), tr("审核", "Rounds"), tr("缓存", "Cache")], id: \.self) {
                Text($0).font(Theme.Font.sub).foregroundStyle(Theme.ink3).frame(height: $0 == tr("工作", "Work") ? 34 : 17, alignment: .topLeading)
            }
        }
        .frame(width: labelW, alignment: .leading)
    }

    private func column(_ f: NodeFacts) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            VStack(alignment: .leading, spacing: 0) {
                Text(f.row.ref).font(Theme.Font.mark.weight(.semibold)).foregroundStyle(Theme.ink3)
                Text(f.row.objective).font(Theme.Font.small.weight(.bold)).lineLimit(1)
            }.frame(height: 34, alignment: .topLeading)
            cell(workAssigneeName(f.row, desk: desk)); cell(f.modelText); cell(f.inText, mono: true); cell(f.outText, mono: true)
            cell(f.roundsText); cell(f.cacheText, mono: true)
        }
        .frame(width: colW, alignment: .leading)
        .overlay(alignment: .leading) { Rectangle().fill(Theme.rule).frame(width: Theme.Line.hair) }
        .padding(.leading, 12)
    }
    private func cell(_ s: String, mono: Bool = false) -> some View {
        Text(s).font(mono ? .system(size: 12.5, weight: .semibold, design: .monospaced) : Theme.Font.small).lineLimit(1).frame(height: 17, alignment: .topLeading)
    }
}

// MARK: - 项目页签

private struct ProjectTabs: View {
    @ObservedObject var desk: DeskModel
    let current: String
    var body: some View {
        // 窗口窄了就换行，不裁切
        FlowLayout(spacing: 8) {
            ForEach(desk.workTabs, id: \.self) { ref in
                let title = desk.projects.value?.first { $0.ref == ref }?.displayName ?? ref
                BoxButton(title: title, primary: ref == current) { desk.workTab = ref }
            }
        }
    }
}

/// 简单的换行排布：一行放不下就折到下一行。
struct FlowLayout: Layout {
    var spacing: CGFloat = 8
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
            if x > 0, x + s.width > width { x = 0; y += rowH + spacing; rowH = 0 }
            frames.append(CGRect(x: x, y: y, width: s.width, height: s.height))
            x += s.width + spacing; rowH = max(rowH, s.height); maxW = max(maxW, x - spacing)
        }
        return (frames, CGSize(width: maxW, height: y + rowH))
    }
}

@MainActor
func workAssigneeName(_ work: WorkRow, desk: DeskModel) -> String {
    work.temporaryWorker ? tr("临时工", "Temporary worker") : desk.seatName(work.assignee)
}

/// One Work on one line: what it is, then who or when. Opens the Work.
struct WorkLine: View {
    let row: WorkRow
    let trailing: String
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 12) {
                WorkMark(state: row.state)
                Text(row.ref).font(Theme.Font.mono)
                Text(row.objective).font(Theme.Font.f14).lineLimit(1)
                Spacer(minLength: 0)
                Text(trailing).font(Theme.Font.small).foregroundStyle(Theme.ink3).fixedSize()
            }
            .padding(.vertical, 9).contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing().help(row.objective)
        .overlay(alignment: .bottom) { Rule() }
    }
}
