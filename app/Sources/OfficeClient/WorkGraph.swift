import Foundation

/// 来历图的一条线：来源 → 后续。
public struct WorkEdge: Sendable, Hashable {
    public static let kind = "based_on"
    public let from: String
    public let to: String
    public init(from: String, to: String) { (self.from, self.to) = (from, to) }
}

/// Work 的来历图：只算分层，不管怎么画。
/// - 列 = 从来源到后续的最长路径长度（没有来源的在最左列 0；列 = 各来源的最大列 + 1）。
/// - 一对只有一条线；互相用过的，留用得多的那个方向，不成环。沿别的线绕得到的，不再单画一条。
/// - 没有任何线的不在各列里，由画图的一方另外摆；两头不都在 `refs` 里的线不画。
public struct WorkGraph: Sendable, Equatable {
    public let layers: [[String]]
    public let edges: [WorkEdge]

    /// `relations`：每件 Work 指向谁，只看 `based_on`（后端已经折到大 Work 这一层，`links` = 有几处用到它）。
    public init(refs: [String], relations: [String: [WorkRelation]]) {
        let here = Set(refs)
        var next: [String: Set<String>] = [:]                                   // 来源 → 它的后续
        func leads(_ a: String, to b: String, skipping edge: WorkEdge? = nil) -> Bool {
            var seen: Set<String> = [a], stack = [a]
            while let w = stack.popLast() {
                for n in next[w] ?? [] where WorkEdge(from: w, to: n) != edge && seen.insert(n).inserted {
                    if n == b { return true }
                    stack.append(n)
                }
            }
            return false
        }
        var found: [(edge: WorkEdge, links: Int)] = []
        for w in refs {
            for r in relations[w] ?? [] where r.kind == WorkEdge.kind && here.contains(r.target) && r.target != w {
                found.append((WorkEdge(from: r.target, to: w), r.links))
            }
        }
        found.sort { a, b in
            if a.links != b.links { return a.links > b.links }
            return a.edge.from != b.edge.from ? Self.order(a.edge.from, b.edge.from) : Self.order(a.edge.to, b.edge.to)
        }
        for (edge, _) in found where !leads(edge.to, to: edge.from) { next[edge.from, default: []].insert(edge.to) }
        let all = next.flatMap { from, to in to.map { WorkEdge(from: from, to: $0) } }
        let edges = all.filter { !leads($0.from, to: $0.to, skipping: $0) }
            .sorted { $0.to != $1.to ? Self.order($0.to, $1.to) : Self.order($0.from, $1.from) }

        let connected = Set(edges.flatMap { [$0.from, $0.to] })
        let from = Dictionary(grouping: edges, by: \.to).mapValues { $0.map(\.from) }
        var depth: [String: Int] = [:]
        func layer(_ w: String) -> Int {
            if let d = depth[w] { return d }
            let d = (from[w] ?? []).map { layer($0) + 1 }.max() ?? 0
            depth[w] = d
            return d
        }
        var cols: [[String]] = []
        for w in refs.filter(connected.contains).sorted(by: Self.order) { let d = layer(w); while cols.count <= d { cols.append([]) }; cols[d].append(w) }
        // 同列内按来源的上下位置（平均序号）排，少交叉；第一列按编号
        var pos: [String: Double] = [:]
        for (i, c) in cols.enumerated() {
            var c = c
            if i > 0 {
                func key(_ w: String) -> Double {
                    let ps = (from[w] ?? []).compactMap { pos[$0] }
                    return ps.isEmpty ? .greatestFiniteMagnitude : ps.reduce(0, +) / Double(ps.count)
                }
                c.sort { let a = key($0), b = key($1); return a != b ? a < b : Self.order($0, $1) }
            }
            for (j, w) in c.enumerated() { pos[w] = Double(j) }
            cols[i] = c
        }
        self.layers = cols
        self.edges = edges
    }

    /// 编号顺序：数字按数值比（W2 在 W10 前）。
    static func order(_ a: String, _ b: String) -> Bool { a.compare(b, options: .numeric) == .orderedAscending }
}
