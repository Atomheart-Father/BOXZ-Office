import SwiftUI
import AppKit
import OfficeClient

/// Work 页右边的比较栏。开着时在图里或搜索结果里点一件就加进来，再点一下去掉。
/// 一项一段，几件上下排，柱子都从同一条线起，长短直接看得出。
struct ComparePanel: View {
    static let least: CGFloat = 460
    @ObservedObject var desk: DeskModel
    let width: CGFloat
    @State private var details: [String: Panel<WorkDetail>] = [:]
    private struct Asked: Equatable { let refs: Set<String>; let at: Date? }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                Text(tr("比较", "Compare")).font(Theme.Font.docTitle)
                Spacer(minLength: 0)
                if !desk.workPicked.isEmpty { BoxButton(title: tr("清除", "Clear"), small: true) { desk.workPicked = [] } }
                CrossButton(help: tr("关闭比较", "Close comparison"), size: 13) { desk.comparing = false }
            }
            .padding(.horizontal, Theme.drawerPadLeading).frame(height: 60)
            .overlay(alignment: .bottom) { Rule(color: Theme.ink) }
            ScrollView(.vertical, showsIndicators: false) {
                VStack(alignment: .leading, spacing: 0) {
                    heads
                    if desk.workPicked.count < 2 {
                        Text(desk.workPicked.isEmpty ? tr("在左边点要比较的 Work，再点一下去掉。", "Click the Work to compare on the left. Click again to remove it.")
                                                     : tr("再点一件，就能看出差别。", "Click one more to see the difference."))
                            .font(Theme.Font.body).foregroundStyle(Theme.ink2).padding(.top, 20)
                    }
                    numbers
                    words
                }
                .padding(.horizontal, Theme.drawerPadLeading).padding(.bottom, 40)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .frame(width: width).background(Theme.paper)
        .task(id: Asked(refs: Set(desk.workPicked), at: desk.refreshedAt)) { await load() }
    }

    private func load() async {
        let reads = desk.reads
        await withTaskGroup(of: (String, Outcome<WorkDetail>).self) { group in
            for ref in desk.workPicked { group.addTask { (ref, reads.workDetail(ref, history: false)) } }
            for await (ref, result) in group where !Task.isCancelled { details[ref] = .done(result) }
        }
    }

    private var read: [WorkDetail] { desk.workPicked.compactMap { details[$0]?.value } }
    private var content: CGFloat { width - 2 * Theme.drawerPadLeading }

    // MARK: 哪几件

    private var heads: some View {
        columns(desk.workPicked.count, least: 220) {
            ForEach(desk.workPicked, id: \.self) { ref in
                let panel = details[ref] ?? .loading, row = panel.value?.row ?? desk.mainWorkInTab.first { $0.ref == ref }
                VStack(alignment: .leading, spacing: 7) {
                    HStack(spacing: 8) {
                        LineButton(ref) { desk.openWork(ref) }.font(Theme.Font.mark).help(tr("打开这件 Work", "Open this Work"))
                        if let row { WorkMark(state: row.shown); Text(row.stateName).font(Theme.Font.small).foregroundStyle(Theme.ink2).lineLimit(1) }
                        Spacer(minLength: 0)
                        CrossButton(help: tr("移出比较", "Remove from comparison"), size: 10) { desk.pick(ref) }
                    }
                    if let row { Text(Self.title(row)).font(Theme.Font.head).lineSpacing(3).lineLimit(4).fixedSize(horizontal: false, vertical: true).help(row.objective) }
                    if let detail = panel.value { Text(facts(detail)).font(Theme.Font.meta).foregroundStyle(Theme.ink2).lineSpacing(3).fixedSize(horizontal: false, vertical: true) }
                    else { PanelBody(panel: panel) { _ in EmptyView() } }
                }
            }
        }
        .padding(.vertical, desk.workPicked.isEmpty ? 0 : 18)
        .overlay(alignment: .bottom) { if !desk.workPicked.isEmpty { Rule() } }
    }

    /// 栏够宽就并排，不够就往下排。
    private func columns<Inside: View>(_ count: Int, least: CGFloat, @ViewBuilder inside: () -> Inside) -> some View {
        let gap: CGFloat = 28, fit = max(1, min(count, Int((content + gap) / (least + gap))))
        return LazyVGrid(columns: Array(repeating: GridItem(.flexible(), spacing: gap, alignment: .topLeading), count: fit), alignment: .leading, spacing: 22, content: inside)
    }

    private static func title(_ row: WorkRow) -> String {
        let (title, rest) = WorkDetailView.headline(row.objective)
        return title.isEmpty ? rest : title
    }

    /// 谁做的、谁审的、在等什么、第几轮、下面几件小 Work。没有的不写。
    private func facts(_ d: WorkDetail) -> String {
        let small = d.collaboration ?? [], left = small.filter { $0.state != .done && $0.state != .cancelled }.count
        let waits = d.waitsFor.map { [$0.on, $0.reason].filter { !$0.isEmpty }.map { PersonLabel.naming($0, holders: desk.holders) }.joined(separator: " · ") } ?? d.waits.map(\.target).joined(separator: tr("、", ", "))
        return [tr("承办 ", "Assignee ") + workAssigneeText(d, desk: desk),
                d.row.reviewer.isEmpty ? nil : tr("审核 ", "Reviewer ") + workReviewerText(d, desk: desk),
                d.row.round.map { tr("第 \($0) 轮", "Round \($0)") },
                small.isEmpty ? nil : tr("\(small.count) 件小 Work", "\(small.count) small Work") + (left == 0 ? "" : tr("，\(left) 件没结束", ", \(left) unfinished")),
                waits.isEmpty ? nil : tr("在等 ", "Waiting for ") + waits].compactMap { $0 }.joined(separator: "\n")
    }

    /// 段里的小标题：编号和它做什么。
    private func name(_ row: WorkRow) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(row.ref).font(Theme.Font.mark)
            Text(Self.title(row)).font(Theme.Font.small).foregroundStyle(Theme.ink2).lineLimit(1).truncationMode(.tail)
        }
        .help(row.objective)
    }

    private func part<Inside: View>(_ title: String, info: String? = nil, @ViewBuilder inside: () -> Inside) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 2) { Text(title).font(Theme.Font.head); if let info { InfoMark(text: info) } }.frame(height: 24).zIndex(1)
            inside()
        }
        .padding(.top, 22).padding(.bottom, 20)
        .overlay(alignment: .bottom) { Rule() }
    }

    // MARK: 数

    @ViewBuilder private var numbers: some View {
        let now = desk.refreshedAt ?? Date(), timed = read.filter { $0.elapsed(now: now) != nil }, longest = timed.compactMap { $0.elapsed(now: now) }.max() ?? 0
        if !timed.isEmpty {
            part(tr("历时", "Elapsed"), info: tr("从新建到交付，包括中间等着的时间。没做完的算到现在，柱子是空心的。", "From creation to delivery, waiting included. Unfinished Work counts up to now and its bar is hollow.")) {
                ForEach(timed, id: \.row.ref) { d in
                    let took = d.elapsed(now: now) ?? 0, done = d.row.state == .done
                    VStack(alignment: .leading, spacing: 6) {
                        name(d.row)
                        Bar(value: spanText(took), share: share(took, longest), room: content, valueRoom: 104, tone: Theme.ink, hollow: !done)
                            .help(shortTime(d.createdAt) + (done ? " → " + shortTime(d.final?.createdAt ?? "") : tr(" 起", " on")))
                    }
                }
            }
        }
        usage(tr("承办的用量", "Assignee usage"), \.own)
        usage(tr("审核的用量", "Reviewer usage"), \.review)
        usage(tr("小 Work 的用量", "Small Work usage"), \.small,
              info: tr("下面的小 Work 用的，没有算进承办的用量。件数是有几件用过这个模型，一件可能用了几个。", "Used by the small Work below it, not counted in the assignee's usage. The count is how many of them used that model; one may use several."))
    }

    /// 一个角色的用量：一件一组，一个模型一行，各算各的。同一栏的柱子用同一个刻度。
    @ViewBuilder private func usage(_ title: String, _ role: KeyPath<WorkSpend, [ModelSpend]>, info: String? = nil) -> some View {
        let used = read.filter { !$0.spend[keyPath: role].isEmpty }, rows = used.flatMap { $0.spend[keyPath: role] }
        let count = role == \.small, gap: CGFloat = 12, cacheW: CGFloat = 40, countW: CGFloat = count ? 42 : 0, nameW = max(128, content * 0.25) + 42 - countW
        let barW = (content - nameW - countW - cacheW - gap * (count ? 4 : 3)) / 2
        let most = (input: rows.compactMap(\.cell.tokensIn).max() ?? 0, output: rows.compactMap(\.cell.tokensOut).max() ?? 0)
        if !used.isEmpty {
            part(title, info: info) {
                HStack(spacing: gap) {
                    Text(tr("模型", "Model")).frame(width: nameW, alignment: .leading)
                    if count { Text(tr("件数", "Work")).frame(width: countW, alignment: .trailing) }
                    Text(tr("输出", "Output")).frame(width: barW, alignment: .leading)
                    Text(tr("输入", "Input")).frame(width: barW, alignment: .leading)
                    Text(tr("缓存", "Cached")).fixedSize().frame(width: cacheW, alignment: .trailing)
                }
                .font(Theme.Font.sub).foregroundStyle(Theme.ink3)
                ForEach(used, id: \.row.ref) { d in
                    VStack(alignment: .leading, spacing: 8) {
                        name(d.row)
                        ForEach(Array(d.spend[keyPath: role].enumerated()), id: \.offset) { _, one in
                            let model = one.model ?? tr("模型未知", "Model unknown")
                            HStack(spacing: gap) {
                                Text(model).lineLimit(1).truncationMode(.middle).help(model).frame(width: nameW, alignment: .leading)
                                if count { Text("\(one.works)").monospacedDigit().frame(width: countW, alignment: .trailing) }
                                Bar(value: tokens(one.cell.tokensOut), share: share(one.cell.tokensOut ?? 0, most.output), room: barW, valueRoom: 54, tone: count ? Theme.ink3 : Theme.ink)
                                Bar(value: tokens(one.cell.tokensIn), share: share(one.cell.tokensIn ?? 0, most.input), room: barW, valueRoom: 54, tone: count ? Theme.ink3 : Theme.ink)
                                Text(cached(one.cell)).monospacedDigit().foregroundStyle(Theme.ink2).frame(width: cacheW, alignment: .trailing)
                            }
                            .font(Theme.Font.small)
                            .accessibilityElement(children: .combine)
                        }
                        if count, d.smallUnrecorded > 0 {
                            Text(tr("另外 \(d.smallUnrecorded) 件没有用量记录", "\(d.smallUnrecorded) more with no usage recorded")).font(Theme.Font.meta).foregroundStyle(Theme.ink3)
                        }
                    }
                }
            }
        }
    }
    private func share(_ n: Int, _ most: Int) -> CGFloat { most > 0 ? CGFloat(n) / CGFloat(most) : 0 }
    private func tokens(_ n: Int?) -> String { n.map(TokenFmt.short) ?? tr("未知", "Unknown") }
    private func cached(_ cell: UsageCell) -> String {
        guard let all = cell.tokensIn, all > 0, let hit = cell.tokensCache else { return "—" }
        return "\(Int((Double(hit) / Double(all) * 100).rounded(.down)))%"
    }

    // MARK: 字

    @ViewBuilder private var words: some View {
        prose(tr("目标", "Goal")) { d in let (title, rest) = WorkDetailView.headline(d.row.objective); return title.isEmpty && rest.count < 120 ? "" : rest }
        prose(tr("验收", "Acceptance")) { $0.acceptance }
        prose(tr("交付", "Delivery")) { ($0.final ?? $0.current)?.note ?? $0.assistantReport ?? "" }
    }

    @ViewBuilder private func prose(_ title: String, _ text: @escaping (WorkDetail) -> String) -> some View {
        let said = read.map { ($0.row, text($0).trimmingCharacters(in: .whitespacesAndNewlines)) }.filter { !$0.1.isEmpty }
        if !said.isEmpty {
            part(title) {
                columns(said.count, least: 300) {
                    ForEach(said, id: \.0.ref) { row, text in
                        VStack(alignment: .leading, spacing: 6) { name(row); FoldingText(text: text) }
                    }
                }
            }
        }
    }
}

/// 一根横柱，数写在柱头。
private struct Bar: View {
    let value: String
    let share: CGFloat
    let room: CGFloat
    let valueRoom: CGFloat
    let tone: Color
    var hollow = false
    var body: some View {
        HStack(spacing: 7) {
            Rectangle().fill(hollow ? .clear : tone).overlay { if hollow { Rectangle().strokeBorder(tone, lineWidth: Theme.Line.outline) } }
                .frame(width: share > 0 ? max(2, (room - valueRoom) * share) : 0, height: 12)
            Text(value).font(Theme.Font.count).fixedSize()
        }
        .frame(width: room, alignment: .leading)
    }
}

private struct CrossButton: View {
    let help: String
    let size: CGFloat
    let action: () -> Void
    var body: some View {
        Button(action: action) { Image(systemName: "xmark").font(.system(size: size, weight: .bold)).padding(6).contentShape(Rectangle()) }
            .buttonStyle(.plain).foregroundStyle(Theme.ink2).focusRing().help(help).accessibilityLabel(help)
    }
}

/// 两栏中间的线，左右拖动改宽窄。
struct PanelEdge: View {
    @Binding var width: Double
    let shown: CGFloat                  // 现在实际多宽：窗口小的时候会比记下的窄
    let range: ClosedRange<CGFloat>
    @State private var from: CGFloat?
    @State private var over = false
    var body: some View {
        Rectangle().fill(Theme.ink).frame(width: Theme.Line.hair)
            .overlay { Rectangle().fill(over || from != nil ? Theme.ink : .clear).frame(width: 3).frame(width: 11).contentShape(Rectangle()) }
            .onHover { inside in over = inside; if inside { NSCursor.resizeLeftRight.push() } else { NSCursor.pop() } }
            .gesture(DragGesture(minimumDistance: 1, coordinateSpace: .global).onChanged { g in
                let start = from ?? shown
                from = start
                width = Double(clamp(start - g.translation.width))
            }.onEnded { _ in from = nil })
            .accessibilityElement().accessibilityLabel(tr("比较栏宽度", "Comparison width")).accessibilityValue("\(Int(shown))")
            .accessibilityAdjustableAction { width = Double(clamp(shown + ($0 == .increment ? 40 : -40))) }
    }
    private func clamp(_ w: CGFloat) -> CGFloat { min(max(w, range.lowerBound), range.upperBound) }
}

/// “3 天 2 小时”。
func spanText(_ seconds: Int) -> String {
    let minutes = seconds / 60, hours = minutes / 60, days = hours / 24
    if days > 0 { return tr("\(days) 天", "\(days) d") + (hours % 24 > 0 ? tr(" \(hours % 24) 小时", " \(hours % 24) h") : "") }
    if hours > 0 { return tr("\(hours) 小时", "\(hours) h") + (minutes % 60 > 0 ? tr(" \(minutes % 60) 分", " \(minutes % 60) min") : "") }
    return minutes > 0 ? tr("\(minutes) 分钟", "\(minutes) min") : tr("不到 1 分钟", "Under 1 min")
}
