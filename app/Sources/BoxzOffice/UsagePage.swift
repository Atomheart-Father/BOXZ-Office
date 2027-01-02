import SwiftUI
import OfficeClient

/// 每个会话用了多少 token。还连着的逐个列出，已下线的合成一行，点开再看。
struct UsagePage: View {
    @ObservedObject var desk: DeskModel

    var body: some View {
        PageScaffold {
            PageTitle(title: Page.usage.title) { stats }.pageHead(bottom: 28)
            PanelBody(panel: desk.threads) { page in
                VStack(alignment: .leading, spacing: 0) {
                    if page.threads.isEmpty { Text(tr("暂无用量记录", "No usage recorded")).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 40) }
                    else {
                        shares(groupedByHost(page.threads, harness: \.harness)).padding(.top, -28)
                        ThreadTable(desk: desk, threads: Self.ranked(page.threads)).padding(.top, 30)
                    }
                }
            }
            ReadAt(desk: desk).padding(.top, 40)
        }
    }

    /// 按已记录的输入＋输出排序，未知排最后。
    static func ranked(_ all: [ThreadUsage]) -> [ThreadUsage] {
        all.enumerated().sorted { l, r in
            switch (l.element.cell.inOut, r.element.cell.inOut) {
            case (let a?, let b?): return a != b ? a > b : l.offset < r.offset
            case (_?, nil): return true
            case (nil, _?): return false
            default: return l.offset < r.offset
            }
        }.map(\.element)
    }

    /// 一整块按占比切开：谁用得多，谁的那块就大。数写在自己的块里。
    private func shares(_ all: [HostGroup<ThreadUsage>]) -> some View {
        let share = { (g: HostGroup<ThreadUsage>) in CGFloat(g.items.compactMap(\.cell.inOut).reduce(0, +)) }
        let groups = all.sorted { share($0) > share($1) }
        return GeometryReader { box in
            let cells = Self.cut(groups.map { max(1, share($0)) }, in: CGRect(origin: .zero, size: box.size))
            ForEach(Array(groups.enumerated()), id: \.element.name) { i, g in
                ShareCell(name: g.name, value: Sum.inOut(g.items), count: Self.countText(g.items), step: i, size: cells[i].size)
                    .frame(width: max(0, cells[i].width - 2), height: max(0, cells[i].height - 2), alignment: .topLeading)
                    .offset(x: cells[i].minX, y: cells[i].minY)
            }
        }
        .frame(height: 248)
    }

    /// 从大到小，每次沿长边切下最大的一份。
    private static func cut(_ sizes: [CGFloat], in whole: CGRect) -> [CGRect] {
        var rest = whole, left = sizes.reduce(0, +), out: [CGRect] = []
        for (i, s) in sizes.enumerated() {
            if i == sizes.count - 1 { out.append(rest); break }
            let across = rest.width * 0.8 >= rest.height, part = s / left
            let (a, b) = rest.divided(atDistance: (across ? rest.width : rest.height) * part, from: across ? .minXEdge : .minYEdge)
            out.append(a); rest = b; left -= s
        }
        return out
    }

    /// "n 个会话"只数带 binding_id 的行；没有绑定的用量记录单独写，不算会话。
    static func countText(_ items: [ThreadUsage]) -> String {
        if items.allSatisfy(\.isTemporary) { return tr("合计", "Total") }
        let n = items.filter(\.isThread).count, u = items.count - n
        let t = tr("\(n) 个会话", "\(n) \(pl(n, "session"))")
        return u == 0 ? t : (n == 0 ? tr("\(u) 条未关联会话", "\(u) unlinked \(pl(u, "record"))") : t + tr(" · \(u) 条未关联会话", " · \(u) unlinked"))
    }

    @ViewBuilder private var stats: some View {
        HStack(alignment: .bottom, spacing: Theme.statGap) {
            Stat(value: desk.threads.text { Sum.inOut($0.threads) }, label: tr("token（入+出）", "token (in+out)"))
            Stat(value: desk.threads.text { "\($0.threadCount)" }, label: tr("会话", "sessions"))
        }
    }
}

private struct ShareCell: View {
    let name: String, value: String, count: String, step: Int, size: CGSize
    @Environment(\.colorScheme) private var scheme
    var body: some View {
        let big = size.width > 240 && size.height > 180, tiny = size.width < 130 || size.height < 58
        let light = Theme.stepIsDark(step, scheme)
        VStack(alignment: .leading, spacing: 2) {
            Text(name).font(tiny ? Theme.Font.sub.weight(.semibold) : Theme.Font.head).lineLimit(tiny ? 2 : 1).minimumScaleFactor(0.9)
            if !tiny, size.height > 100 { Text(count).font(Theme.Font.small).lineLimit(1) }
            Spacer(minLength: 0)
            Text(value).font(big ? Theme.Font.f(52, 700, 80) : tiny ? Theme.Font.f(15, 700, 80) : size.height > 110 ? Theme.Font.f(28, 700, 82) : Theme.Font.f(20, 700, 82)).tracking(big ? -1.6 : -0.5).lineLimit(1).minimumScaleFactor(0.6)
                .padding(.vertical, big ? -6 : -3)
        }
        .padding(tiny ? 8 : size.height > 100 ? 14 : 10).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .foregroundStyle(Theme.ink).environment(\.colorScheme, light ? .dark : .light)
        .background(Theme.step(step)).accessibilityElement(children: .combine)
    }
}

// MARK: - 数字

enum TokenFmt {
    /// 1,234 → 1.2K；1,234,567 → 1.23M；11,762,310,000 → 11.76B。
    static func short(_ n: Int) -> String {
        switch n {
        case ..<1_000: "\(n)"
        case ..<1_000_000: String(format: "%.1fK", Double(n) / 1_000)
        case ..<1_000_000_000: String(format: "%.2fM", Double(n) / 1_000_000)
        default: String(format: "%.2fB", Double(n) / 1_000_000_000)
        }
    }
}

/// 合计（入 + 出）：每一行都有数才是确切数；有一行说"未知"，合计就是"未知"——不自己算"≥ 已知部分"。
enum Sum {
    static func inOut(_ ts: [ThreadUsage]) -> String {
        if ts.isEmpty { return "—" }
        var sum = 0
        for t in ts { guard let x = t.cell.inOut else { return tr("未知", "Unknown") }; sum += x }
        return TokenFmt.short(sum)
    }
}

private struct ThreadTable: View {
    @ObservedObject var desk: DeskModel
    let threads: [ThreadUsage]
    @State private var showsOffline = false
    @State private var showsSpare = false
    @State private var top = UUID()
    private static let wNum: CGFloat = 104, wHost: CGFloat = 150, headHeight: CGFloat = 34

    var body: some View {
        let hosts = desk.hosts.value?.threads
        let (online, offline) = HostThread.splitUsage(threads, online: hosts)
        // 有岗位的逐个列；没岗位的收成一行
        let seated = online.filter { hosts == nil || $0.isTemporary || HostThread.currentAddress(for: $0, in: hosts ?? []) != nil }
        let spare = online.filter { t in !seated.contains { $0.id == t.id } }
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 0) {
                head(tr("会话", "SESSION"), nil, .leading)
                head(tr("宿主", "HOST"), Self.wHost, .leading)
                head(tr("入", "IN"), Self.wNum, .trailing).help(tr("包含缓存读取", "Includes cache reads"))
                head(tr("出", "OUT"), Self.wNum, .trailing)
                head(tr("入+出", "IN+OUT"), Self.wNum, .trailing)
                head(tr("缓存读取", "CACHE READ"), Self.wNum, .trailing)
            }
            .padding(.horizontal, 10).frame(height: Self.headHeight).tableHead().staysInView().zIndex(1)
            LazyVStack(spacing: 0) { ForEach(seated) { row($0, hosts: hosts ?? []) } }
            group(tr("未分配的会话（\(spare.count)）", "Unassigned sessions (\(spare.count))"), spare, hosts: hosts ?? [], open: $showsSpare)
            group(tr("已下线的会话（\(offline.count)）", "Offline sessions (\(offline.count))"), offline, hosts: [], open: $showsOffline)
        }
        .opened(as: top)
    }

    /// 收成一行的一组：合计写在标题里，滑下去时标题停在表头下面。
    @ViewBuilder private func group(_ title: String, _ threads: [ThreadUsage], hosts: [HostThread], open: Binding<Bool>) -> some View {
        if !threads.isEmpty {
            FoldGroup(open: open.wrappedValue, under: Self.headHeight, ruled: false) { open.wrappedValue.toggle() } head: { fold in
                line(threads.map(\.cell)) {
                    FoldRow(open: open.wrappedValue, toggle: fold) { Text(title).font(Theme.Font.body) }
                } host: { Text("") }
                .contentShape(Rectangle()).onTapGesture(perform: fold)
            } rows: {
                LazyVStack(spacing: 0) { ForEach(threads) { row($0, hosts: hosts) } }
            }
        }
    }

    private func row(_ t: ThreadUsage, hosts: [HostThread]) -> some View {
        let person = desk.holders[t.actor]?.joined(separator: " · ") ?? PersonLabel.abbreviate(t.actor)
        let name = t.isTemporary ? hostName(t.harness) : HostThread.currentAddress(for: t, in: hosts)
            ?? (t.isThread ? person : tr("来源未知", "Unknown source") + " · " + person)
        let seats = name.split(separator: "·").map { $0.trimmingCharacters(in: .whitespaces) }
        let rank = seats.compactMap(desk.rank).last
        return line([t.cell]) {
            HStack(spacing: 10) {
                Text(name).font(rank == nil ? Theme.Font.body : Theme.Font.bodyBold).lineLimit(1).help(t.actor)
                if let rank { Text(rank).font(Theme.Font.small).foregroundStyle(Theme.ink2) }
                if seats.contains(where: desk.isWorking) { StateSquare(tone: .active).help(tr("手上有进行中的 Work", "Has active Work")) }
            }
        }
            host: {
                HStack(spacing: 7) {
                    Text(t.isTemporary ? "—" : hostName(t.harness)).font(Theme.Font.small).foregroundStyle(Theme.ink2).lineLimit(1)
                }
            }
    }

    /// 一行：名字、宿主、四个数。合并的行把各格相加，有一格未知就写未知。
    private func line(_ cells: [UsageCell], @ViewBuilder name: () -> some View, @ViewBuilder host: () -> some View) -> some View {
        let sum = { (pick: (UsageCell) -> Int?) -> Int? in
            let known = cells.compactMap(pick)
            return known.count == cells.count ? known.reduce(0, +) : nil
        }
        let total = sum(\.inOut)
        return HStack(spacing: 0) {
            name().frame(maxWidth: .infinity, alignment: .leading).padding(.trailing, 12)
            host().frame(width: Self.wHost, alignment: .leading)
            num(sum(\.tokensIn)); num(sum(\.tokensOut))
            Text(total.map(TokenFmt.short) ?? tr("未知", "Unknown")).font(Theme.Font.bodyBold).monospacedDigit()
                .foregroundStyle(total == nil ? Theme.ink2 : Theme.ink).frame(width: Self.wNum, alignment: .trailing)
            num(sum(\.tokensCache))
        }
        .padding(.horizontal, 10).frame(minHeight: 52)
        .overlay(alignment: .bottom) { Rule() }
    }

    private func head(_ s: String, _ w: CGFloat?, _ a: Alignment) -> some View {
        Text(s).font(Theme.Font.badge).tracking(Theme.Track.badge).foregroundStyle(Theme.ink3)
            .frame(width: w, alignment: a).frame(maxWidth: w == nil ? .infinity : nil, alignment: a)
    }
    private func num(_ n: Int?) -> some View {
        Text(n.map(TokenFmt.short) ?? tr("未知", "Unknown")).font(Theme.Font.body).monospacedDigit()
            .foregroundStyle(n == nil ? Theme.ink3 : Theme.ink2).frame(width: Self.wNum, alignment: .trailing)
    }
}
