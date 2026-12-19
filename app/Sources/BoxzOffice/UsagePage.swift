import SwiftUI
import OfficeClient

/// 每个会话用了多少 token。还连着的逐个列出，已下线的合成一行，点开再看。
struct UsagePage: View {
    @ObservedObject var desk: DeskModel

    var body: some View {
        PageScaffold {
            PageTitle(title: Page.usage.title) { stats }
            PanelBody(panel: desk.threads) { page in
                VStack(alignment: .leading, spacing: 0) {
                    if page.threads.isEmpty { Text(tr("还没有用量", "No usage yet")).font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.top, 40) }
                    else {
                        hostStrip(groupedByHost(page.threads, harness: \.harness)).padding(.top, 34)
                        ThreadTable(desk: desk, threads: Self.ranked(page.threads)).padding(.top, 30)
                        Text(tr("输入包含已记录的缓存读取。旧记录可能缺少缓存写入等分项。",
                                "Input includes recorded cache reads. Older records may lack components such as cache writes."))
                            .font(Theme.Font.sub).foregroundStyle(Theme.ink3).padding(.top, 12)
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

    /// 每个宿主一格：会话数 + token 合计。
    private func hostStrip(_ groups: [HostGroup<ThreadUsage>]) -> some View {
        LazyVGrid(columns: [GridItem(.adaptive(minimum: 200, maximum: 280), spacing: 12, alignment: .topLeading)], alignment: .leading, spacing: 12) {
            ForEach(groups, id: \.name) { g in
                VStack(alignment: .leading, spacing: 6) {
                    Text(g.name).font(Theme.Font.small.weight(.bold))
                    Text(Sum.inOut(g.items)).font(Theme.Font.rowTitle).monospacedDigit()
                    Text(Self.countText(g.items)).font(Theme.Font.sub).foregroundStyle(Theme.ink3)
                }
                .padding(12).frame(maxWidth: .infinity, alignment: .leading)
                .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair))
            }
        }
    }

    /// "n 个会话"只数带 binding_id 的行；没有绑定的用量记录单独写，不算会话。
    static func countText(_ items: [ThreadUsage]) -> String {
        if items.allSatisfy(\.isTemporary) { return tr("合计", "Total") }
        let n = items.filter(\.isThread).count, u = items.count - n
        let t = tr("\(n) 个会话", "\(n) \(pl(n, "session"))")
        return u == 0 ? t : (n == 0 ? tr("\(u) 条找不到会话", "\(u) unbound \(pl(u, "record"))") : t + tr(" · \(u) 条找不到会话", " · \(u) unbound"))
    }

    @ViewBuilder private var stats: some View {
        HStack(alignment: .bottom, spacing: Theme.statGap) {
            Stat(value: desk.threads.text { Sum.inOut($0.threads) }, label: tr("token（入+出）", "token (in+out)"))
            Stat(value: desk.threads.text { "\($0.threadCount)" }, label: tr("会话", "sessions"))
        }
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
    private static let wNum: CGFloat = 104, wHost: CGFloat = 150

    var body: some View {
        let hosts = desk.hosts.value?.threads
        let (online, offline) = HostThread.splitUsage(threads, online: hosts)
        LazyVStack(spacing: 0) {
            HStack(spacing: 0) {
                head(tr("会话", "SESSION"), nil, .leading)
                head(tr("宿主", "HOST"), Self.wHost, .leading)
                head(tr("入", "IN"), Self.wNum, .trailing)
                head(tr("出", "OUT"), Self.wNum, .trailing)
                head(tr("入+出", "IN+OUT"), Self.wNum, .trailing)
                head(tr("缓存读取", "CACHE READ"), Self.wNum, .trailing)
            }
            .padding(.horizontal, 10).frame(height: 34)
            .overlay(alignment: .bottom) { Rectangle().fill(Theme.ink).frame(height: Theme.Line.hair) }
            ForEach(online) { row($0, hosts: hosts ?? []) }
            if !offline.isEmpty {
                Button { showsOffline.toggle() } label: {
                    line(offline.map(\.cell)) {
                        HStack(spacing: 8) {
                            Image(systemName: showsOffline ? "chevron.down" : "chevron.right").font(Theme.Font.small)
                            Text(tr("已下线的会话（\(offline.count)）", "Offline sessions (\(offline.count))")).font(Theme.Font.body)
                        }
                    } host: { Text("") }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain).focusRing()
                if showsOffline { ForEach(offline) { row($0, hosts: []) } }
            }
        }
    }

    private func row(_ t: ThreadUsage, hosts: [HostThread]) -> some View {
        let person = desk.holders[t.actor]?.joined(separator: " · ") ?? PersonLabel.abbreviate(t.actor)
        let name = t.isTemporary ? hostName(t.harness) : HostThread.currentAddress(for: t, in: hosts)
            ?? (t.isThread ? person : tr("来源未知", "Unknown source") + " · " + person)
        return line([t.cell]) { Text(name).font(Theme.Font.body).lineLimit(1).help(t.actor) }
            host: { Text(t.isTemporary ? "—" : hostName(t.harness)).font(Theme.Font.small).foregroundStyle(Theme.ink2).lineLimit(1) }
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
