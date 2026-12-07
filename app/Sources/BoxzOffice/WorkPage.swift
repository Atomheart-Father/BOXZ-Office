import SwiftUI
import OfficeClient

/// 当前项目的主线 Work 图。依据、修改画线，其余关系仍可直达详情。
struct WorkPage: View {
    @ObservedObject var desk: DeskModel
    @State private var reviewOpen = false

    private var workVisibility: ProjectDetail.WorkVisibility {
        desk.workVisibility(in: desk.currentWorkTab)
    }

    var body: some View {
        let nodes = desk.mainWorkInTab.map { NodeFacts(row: $0, desk: desk) }
        PageScaffold {
            PageTitle(title: Page.work.title, fixture: nodes.contains { $0.usage.simulated }) { stats }
            if reviewOpen { reviewList.padding(.top, 18) }
            if let tab = desk.currentWorkTab {
                ProjectTabs(desk: desk, current: tab).padding(.top, 26)
                if workVisibility == .none {
                    Text(workVisibility.note ?? "").font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 40)
                } else {
                    RecurringWorkSection(desk: desk, project: tab).id(tab + "/" + workVisibility.rawValue)
                    PanelBody(panel: desk.mainWork) { list in
                        let count = workVisibility == .limited
                            ? tr("本页 \(list.items.count) / 可见 \(list.total)", "This page \(list.items.count) / \(list.total) visible")
                            : tr("本页 \(list.items.count) / 共 \(list.total)", "This page \(list.items.count) / \(list.total) total")
                        Text(count)
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.top, 12)
                        graph(nodes, rows: list.items)
                        HStack {
                            if desk.mainWorkCursor != nil { BoxButton(title: tr("回到首页", "First page")) { Task { await desk.loadMainWork(cursor: nil) } } }
                            if list.hasMore, let next = list.nextCursor { BoxButton(title: tr("下一页", "Next page")) { Task { await desk.loadMainWork(cursor: next) } } }
                        }.padding(.top, 12)
                    }
                    if case .done = desk.mainWork, desk.mainWork.fact != nil {
                        HStack {
                            BoxButton(title: tr("重试", "Retry")) { Task { await desk.loadMainWork(cursor: desk.mainWorkCursor) } }
                            if desk.mainWorkCursor != nil { BoxButton(title: tr("回到首页", "First page")) { Task { await desk.loadMainWork(cursor: nil) } } }
                        }
                    }
                }
            } else {
                PanelBody(panel: desk.projects) { _ in
                    Text(tr("0 个项目", "No projects")).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 40)
                }
            }
            ReadAt(desk: desk, what: "Work", fact: desk.mainWork.fact).padding(.top, 40)
        }
        .safeAreaInset(edge: .bottom, spacing: 0) { if desk.workPicked.count >= 2 { CompareBar(desk: desk, refs: desk.workPicked) { desk.workPicked = [] } } }
    }

    // MARK: 顶部：数 + 待你审核

    @ViewBuilder private var stats: some View {
        HStack(alignment: .bottom, spacing: Theme.statGap) {
            let label = workVisibility == .full ? tr("本项目主线", "Project Work") : tr("可见主线", "Visible project Work")
            let count = workVisibility == .none ? tr("不可见", "Hidden") : desk.mainWork.text { "\($0.total)" }
            Stat(value: count, label: label)
            Button { reviewOpen.toggle() } label: {
                Stat(value: desk.reviews.text { "\($0.total)" }, label: tr("待你审核", "Awaiting your review"))
                    .overlay(alignment: .bottom) { Rectangle().fill(Theme.ink).frame(height: Theme.Line.outline).offset(y: 6) }
            }
            .buttonStyle(.plain).focusRing()
        }
    }

    /// 待你审核的活：点一件打开抽屉，通过 / 退回在那里（原来的审核入口）。
    private var reviewList: some View {
        VStack(alignment: .leading, spacing: 0) {
            PanelBody(panel: desk.reviews) { page in
              VStack(alignment: .leading, spacing: 0) {
              if page.items.isEmpty { Text(tr("本页没有可审核的 Work", "No reviewable Work on this page")).foregroundStyle(Theme.ink3) }
              ForEach(page.items) { w in
                Button { desk.openWork(w.ref) } label: {
                    HStack(spacing: 12) {
                        WorkMark(state: w.state)
                        Text(w.ref).font(Theme.Font.mono)
                        Text(w.objective).font(Theme.Font.f14).lineLimit(1)
                        Spacer(minLength: 0)
                        Text(workAssigneeName(w, desk: desk)).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                    .padding(.vertical, 9).contentShape(Rectangle())
                }
                .buttonStyle(.plain).focusRing()
                .overlay(alignment: .bottom) { Rule() }
              }
              HStack {
                  if desk.reviewCursor != nil { BoxButton(title: tr("回到首页", "First page")) { Task { await desk.loadReviews(cursor: nil) } } }
                  if let next = page.nextCursor, page.hasMore { BoxButton(title: tr("下一页", "Next page")) { Task { await desk.loadReviews(cursor: next) } } }
              }.padding(.top, 12)
              }
            }
            if case .done = desk.reviews, desk.reviews.fact != nil {
                HStack {
                    BoxButton(title: tr("重试", "Retry")) { Task { await desk.loadReviews(cursor: desk.reviewCursor) } }
                    if desk.reviewCursor != nil { BoxButton(title: tr("回到首页", "First page")) { Task { await desk.loadReviews(cursor: nil) } } }
                }.padding(.top, 12)
            }
        }
        .frame(maxWidth: 640, alignment: .leading)
    }

    // MARK: 图

    @ViewBuilder private func graph(_ all: [NodeFacts], rows: [WorkRow]) -> some View {
        let byRef = Dictionary(uniqueKeysWithValues: all.map { ($0.row.ref, $0) })
        let outgoing = Dictionary(uniqueKeysWithValues: all.compactMap { f in f.relations.map { (f.row.ref, $0) } })
        let incoming = Dictionary(uniqueKeysWithValues: all.compactMap { f in f.reversed.map { (f.row.ref, $0) } })
        let complete = Set(all.filter(\.relationsKnown).map(\.row.ref))
        let g = WorkGraph(refs: rows.map(\.ref), relations: outgoing, reversed: incoming, complete: complete)
        let layout = GraphLayout(graph: g)
        let placed = Set(g.layers.joined()).union(g.isolated)
        let related = all.filter { !placed.contains($0.row.ref) }
        let names = Self.modelNames(all)
        if rows.isEmpty {
            Text(workVisibility == .limited
                 ? tr("没有可见的主线 Work", "No visible project Work")
                 : tr("这个项目还没有 Work", "No Work in this project yet")).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 40)
        } else {
            if !names.isEmpty { modelFilter(names).padding(.top, 18) }
            if !g.layers.isEmpty {
                ScrollView(.horizontal) {
                    ZStack(alignment: .topLeading) {
                        Edges(layout: layout)
                        ForEach(rows) { r in
                            if let rect = layout.nodes[r.ref], let f = byRef[r.ref] {
                                node(f).offset(x: rect.minX, y: rect.minY)
                            }
                        }
                    }
                    .frame(width: layout.size.width, height: layout.size.height, alignment: .topLeading)
                    .padding(.vertical, 14).padding(.trailing, 14)
                }
                .padding(.top, 12)
                legend.padding(.top, 18)
            }
            if !related.isEmpty {
                FlowLayout(spacing: GraphLayout.rowGap) {
                    ForEach(related, id: \.row.ref) { node($0) }
                }.padding(.top, 12)
            }
            relationPanel(all, rows: rows)
            if !g.isolated.isEmpty {
                Text(tr("无关联 Work", "Unlinked Work")).font(Theme.Font.sub).foregroundStyle(Theme.ink3).padding(.top, 20)
                FlowLayout(spacing: GraphLayout.rowGap) {
                    ForEach(g.isolated, id: \.self) { ref in
                        if let f = byRef[ref] { node(f) }
                    }
                }
                .padding(.top, 8)
            }
        }
    }

    /// 当前页每件 Work 的两向关系入口：等待/参考/属于/跨页端点都可点开详情。
    @ViewBuilder private func relationPanel(_ all: [NodeFacts], rows: [WorkRow]) -> some View {
        let byRef = Dictionary(uniqueKeysWithValues: all.map { ($0.row.ref, $0) })
        let shown = rows.compactMap { byRef[$0.ref] }.filter { !$0.relationsKnown || $0.hasAnyRelation }
        if !shown.isEmpty {
            Text(tr("接续关系", "Relations")).font(Theme.Font.sub).foregroundStyle(Theme.ink3).padding(.top, 20)
            VStack(alignment: .leading, spacing: 10) {
                ForEach(shown, id: \.row.ref) { f in
                    VStack(alignment: .leading, spacing: 3) {
                        Button { desk.openWork(f.row.ref) } label: {
                            Text(f.row.ref + " · " + f.row.objective).font(Theme.Font.small.weight(.semibold)).lineLimit(1)
                        }.buttonStyle(.plain).focusRing()
                        if !f.relationsKnown {
                            Text(tr("关系数据缺失或部分不可读", "Relation data is missing or partly unreadable"))
                                .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                        }
                        ForEach(f.relations ?? [], id: \.self) { r in
                            relationButton(r.forwardLabel, r.target)
                        }
                        ForEach((f.reversed ?? []).filter { $0.kind != "belongs_to" }, id: \.self) { r in
                            relationButton(r.reverseLabel, r.target)
                        }
                        if f.collaboratorCount > 0 {
                            Button { desk.openWork(f.row.ref, collaboration: true) } label: {
                                Text(tr("协作 \(f.collaboratorCount) 件", "Collaboration · \(f.collaboratorCount)"))
                                    .font(Theme.Font.small).foregroundStyle(Theme.ink2)
                            }.buttonStyle(.plain).focusRing()
                        }
                    }
                }
            }.padding(.top, 8)
        }
    }

    private func relationButton(_ label: String, _ target: String) -> some View {
        Button { desk.openWork(target) } label: {
            HStack(spacing: 8) {
                Text(label).font(Theme.Font.small).foregroundStyle(Theme.ink3).frame(width: 66, alignment: .leading)
                Text(target).font(Theme.Font.mono).foregroundStyle(Theme.ink2)
            }.contentShape(Rectangle())
        }.buttonStyle(.plain).focusRing()
    }

    private func node(_ f: NodeFacts) -> some View {
        GraphNode(desk: desk, facts: f, picked: desk.workPicked.contains(f.row.ref), dim: dim(f)) { toggle(f.row.ref) }
            .frame(width: GraphLayout.nodeW, height: GraphLayout.nodeH)
    }

    private func dim(_ f: NodeFacts) -> Bool { !desk.workModels.isEmpty && desk.workModels.isDisjoint(with: f.filterKeys) }
    private func toggle(_ ref: String) { if let i = desk.workPicked.firstIndex(of: ref) { desk.workPicked.remove(at: i) } else { desk.workPicked.append(ref) } }

    /// 这个项目里出现过的模型（"未知"排最后）。
    private static func modelNames(_ all: [NodeFacts]) -> [String] {
        let s = Set(all.flatMap(\.filterKeys))
        return s.filter { $0 != NodeFacts.unknown }.sorted() + (s.contains(NodeFacts.unknown) ? [NodeFacts.unknown] : [])
    }

    private func modelFilter(_ names: [String]) -> some View {
        FlowLayout(spacing: 8) {
            Text(tr("模型", "Model")).font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink3).frame(minHeight: Theme.control)
            ForEach(names, id: \.self) { m in
                BoxButton(title: m, primary: desk.workModels.contains(m)) { if desk.workModels.contains(m) { desk.workModels.remove(m) } else { desk.workModels.insert(m) } }
            }
            if !desk.workModels.isEmpty { BoxButton(title: tr("清除", "Clear")) { desk.workModels = [] } }
        }
    }

    private var legend: some View {
        HStack(spacing: 26) {
            ForEach([WorkEdge.Kind.basedOn, .modifies], id: \.rawValue) { k in
                HStack(spacing: 9) {
                    Path { p in p.move(to: CGPoint(x: 0, y: 6)); p.addLine(to: CGPoint(x: 34, y: 6)) }
                        .stroke(Theme.ink2, style: StrokeStyle(lineWidth: Theme.Line.outline, dash: Edges.dash(k))).frame(width: 34, height: 12)
                    Path { p in p.move(to: CGPoint(x: 0, y: 6)); p.addLine(to: CGPoint(x: -9, y: 1)); p.addLine(to: CGPoint(x: -9, y: 11)); p.closeSubpath() }
                        .fill(Theme.ink2).frame(width: 0, height: 12).offset(x: -3)
                    Text(k == .basedOn ? tr("依据（箭头：来源 → 后续）", "Based on (source → follow-up)") : tr("修改", "Modifies")).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                }
            }
        }
    }
}

// MARK: - 节点的事实（节点和比较栏共用）

@MainActor struct NodeFacts {
    static var unknown: String { tr("未知", "Unknown") }
    let row: WorkRow
    let usage: (card: WorkUsageCard?, simulated: Bool)

    init(row: WorkRow, desk: DeskModel) {
        self.row = row
        usage = desk.usageCard(row.ref, row.summary?.usage)
    }
    /// 我指向谁；没读到 = nil。
    var relations: [WorkRelation]? { row.summary?.relations }
    /// 谁指向我；没读到 = nil。
    var reversed: [WorkRelation]? { row.summary?.reversed }
    var relationsKnown: Bool {
        guard let s = row.summary, s.relations != nil, s.reversed != nil else { return false }
        return s.relationsComplete && s.reversedComplete
    }
    var hasAnyRelation: Bool { !(relations ?? []).isEmpty || !(reversed ?? []).isEmpty }
    var collaboratorCount: Int { (reversed ?? []).filter { $0.kind == "belongs_to" && $0.target != row.ref }.count }
    var rounds: Int? { row.summary?.reviewRounds }
    var spent: UsageCell? { usage.card.flatMap { $0.covered ? $0.assignee?.cell : nil } }
    /// 承办用的模型（没拆 / 没读到 = 空 = "未知"）。
    var assigneeModels: [String] { (usage.card?.assigneeModels ?? []).map { $0 ?? Self.unknown } }
    /// 筛选用：承办 + 审核涉及的全部模型；一个都没有 = {未知}。
    var filterKeys: Set<String> {
        let m = (usage.card?.models ?? []).map { $0 ?? Self.unknown }
        return m.isEmpty ? [Self.unknown] : Set(m)
    }
    var modelText: String { assigneeModels.isEmpty ? Self.unknown : assigneeModels.joined(separator: "、") }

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
    let toggle: () -> Void
    @State private var hover = false

    var body: some View {
        let w = facts.row
        let open = desk.drawer == .work(w.ref)
        ZStack(alignment: .topTrailing) {
            Button {
                if NSEvent.modifierFlags.contains(.command) { toggle() } else { desk.openWork(w.ref) }
            } label: {
                VStack(alignment: .leading, spacing: 4) {
                    Text(w.ref).font(Theme.Font.mark.weight(.semibold)).foregroundStyle(Theme.ink3)
                    Text(w.objective).font(Theme.Font.f14Bold).lineLimit(2).fixedSize(horizontal: false, vertical: true)
                    HStack(spacing: 8) {
                        Text(w.waiting ? tr("等待中", "Waiting") : w.state.displayName)
                        if w.state == .submitted, !w.reviewer.isEmpty {
                            let reviewer = desk.seatName(w.reviewer)
                            Text(tr("审核 \(reviewer)", "Review · \(reviewer)")).lineLimit(1)
                        } else {
                            Text(workAssigneeName(w, desk: desk)).lineLimit(1)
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

// MARK: - 连线

private struct Edges: View {
    let layout: GraphLayout
    static func dash(_ k: WorkEdge.Kind) -> [CGFloat] { k == .basedOn ? [] : [6, 4] }
    var body: some View {
        ForEach(Array(layout.routes.enumerated()), id: \.offset) { _, r in
            Path { p in
                p.move(to: r.points[0]); for q in r.points.dropFirst() { p.addLine(to: q) }
            }
            .stroke(Theme.ink2, style: StrokeStyle(lineWidth: Theme.Line.hair, lineJoin: .miter, dash: Self.dash(r.edge.kind)))
            if let e = r.points.last {
                Path { p in p.move(to: e); p.addLine(to: CGPoint(x: e.x - 9, y: e.y - 4.5)); p.addLine(to: CGPoint(x: e.x - 9, y: e.y + 4.5)); p.closeSubpath() }
                    .fill(Theme.ink2)
            }
        }
    }
}

// MARK: - 并排比较

private struct CompareBar: View {
    @ObservedObject var desk: DeskModel
    let refs: [String]
    let clear: () -> Void
    private let labelW: CGFloat = 72, colW: CGFloat = 214

    var body: some View {
        let items = refs.compactMap { r in desk.mainWorkInTab.first { $0.ref == r }.map { NodeFacts(row: $0, desk: desk) } }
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
