import SwiftUI
import OfficeClient

/// 记住上一次的版面：Work 和窗口都没变就不重算。
@MainActor final class MapPlan {
    private var rows: [WorkRow] = [], view: CGSize = .zero, last = GraphLayout(graph: WorkGraph(refs: [], relations: [:]), refs: [], view: .zero)

    func layout(_ rows: [WorkRow], _ view: CGSize) -> GraphLayout {
        if rows == self.rows, view == self.view { return last }
        func links(_ side: (WorkSummary) -> [WorkRelation]?) -> [String: [WorkRelation]] {
            Dictionary(uniqueKeysWithValues: rows.compactMap { row in row.summary.flatMap(side).map { (row.ref, $0) } })
        }
        let refs = rows.map(\.ref)
        last = GraphLayout(graph: WorkGraph(refs: refs, relations: links(\.relations), reversed: links(\.reversed)), refs: refs, view: view)
        (self.rows, self.view) = (rows, view)
        return last
    }
}

/// 整张来历图的版面。有关系连着的 Work 是一块：块里每列一层（左 → 右），列与列之间走直角线；隔着列的线并到块顶上的一根主干，
/// 线永远不压节点和字。所有块共用一张列格：从高到矮，每块放到能放得最高的地方，矮的填进高的旁边；没有关系的 Work 最后一件件填空。
/// 坐标按原大小算，缩放由 `WorkMap` 做。
struct GraphLayout {
    static let nodeW: CGFloat = 216, nodeH: CGFloat = 94
    static let colGap: CGFloat = 64, rowGap: CGFloat = 26, blockGap: CGFloat = 40
    private static let trunkH: CGFloat = 32, laneStart: CGFloat = 16, laneEnd: CGFloat = 16

    struct Route { let edge: WorkEdge; let points: [CGPoint] }

    private(set) var nodes: [String: CGRect] = [:]
    private(set) var routes: [Route] = []
    private(set) var lines: [WorkEdge.Kind: [(CGPoint, CGPoint)]] = [:]      // 画出来的线：叠在一起的只画一次，实线盖过虚线
    private(set) var size: CGSize = .zero
    let view: CGSize

    /// `refs` 的先后就是没有关系的那一片的先后。`view` 只用来定一排放多宽，让整张图的形状接近窗口。
    init(graph: WorkGraph, refs: [String], view: CGSize) {
        self.view = view
        var blocks = Self.components(graph).map { Block(layers: $0.layers, edges: $0.edges) }
        blocks.sort { ($0.heights.max()!, $0.heights.count) > ($1.heights.max()!, $1.heights.count) }
        let linked = Set(graph.layers.joined())
        blocks += refs.filter { !linked.contains($0) }.map { Block(layers: [[$0]], edges: []) }
        guard !blocks.isEmpty else { return }

        let pitch = Self.nodeW + Self.colGap
        let area = blocks.reduce(0) { $0 + $1.heights.reduce(0) { $0 + $1 + Self.rowGap } } * pitch
        let shape = view.height > 0 ? view.width / view.height : 2
        let columns = max(Int((view.width + Self.colGap) / pitch), blocks.map(\.heights.count).max()!, Int(((area * shape).squareRoot() / pitch).rounded(.up)), 1)
        var bottom = [CGFloat](repeating: 0, count: columns)                     // 每列已经排到哪
        for block in blocks {
            let n = block.heights.count
            let tops = (0...(columns - n)).map { c in (c, bottom[c..<(c + n)].max()!) }
            let (column, y) = tops.min { $0.1 < $1.1 }!
            let x = CGFloat(column) * pitch
            for (ref, rect) in block.nodes { nodes[ref] = rect.offsetBy(dx: x, dy: y) }
            routes += block.routes.map { r in Route(edge: r.edge, points: r.points.map { CGPoint(x: $0.x + x, y: $0.y + y) }) }
            for (i, h) in block.heights.enumerated() { bottom[column + i] = y + h + (n > 1 ? Self.blockGap : Self.rowGap) }
        }
        size = CGSize(width: nodes.values.map(\.maxX).max() ?? 0, height: nodes.values.map(\.maxY).max() ?? 0)
        lines = Self.merged(routes)
    }

    private static func merged(_ routes: [Route]) -> [WorkEdge.Kind: [(CGPoint, CGPoint)]] {
        struct Track: Hashable { let across: Bool, at: CGFloat }
        var parts: [WorkEdge.Kind: [Track: [ClosedRange<CGFloat>]]] = [:]
        for r in routes {
            for (p, q) in zip(r.points, r.points.dropFirst()) where p != q {
                let across = p.y == q.y
                parts[r.edge.kind, default: [:]][Track(across: across, at: across ? p.y : p.x), default: []]
                    .append(across ? min(p.x, q.x)...max(p.x, q.x) : min(p.y, q.y)...max(p.y, q.y))
            }
        }
        func union(_ spans: [ClosedRange<CGFloat>]) -> [ClosedRange<CGFloat>] {
            spans.sorted { $0.lowerBound < $1.lowerBound }.reduce(into: []) { out, s in
                if let last = out.last, s.lowerBound <= last.upperBound { out[out.count - 1] = last.lowerBound...max(last.upperBound, s.upperBound) } else { out.append(s) }
            }
        }
        let solid = (parts[.basedOn] ?? [:]).mapValues(union)
        let dashed = (parts[.modifies] ?? [:]).map { track, spans in
            (track, (solid[track] ?? []).reduce(union(spans)) { left, cut in
                left.flatMap { s in
                    [(s.lowerBound, min(s.upperBound, cut.lowerBound)), (max(s.lowerBound, cut.upperBound), s.upperBound)].filter { $0.0 < $0.1 && $0.1 <= s.upperBound && $0.0 >= s.lowerBound }.map { $0.0...$0.1 }
                }
            })
        }
        func points(_ tracks: [(Track, [ClosedRange<CGFloat>])]) -> [(CGPoint, CGPoint)] {
            tracks.flatMap { t, spans in spans.map { s in
                t.across ? (CGPoint(x: s.lowerBound, y: t.at), CGPoint(x: s.upperBound, y: t.at)) : (CGPoint(x: t.at, y: s.lowerBound), CGPoint(x: t.at, y: s.upperBound))
            } }
        }
        return [.basedOn: points(solid.map { ($0.key, $0.value) }), .modifies: points(dashed)]
    }

    /// 连在一起的归一块；各块保留原来的分层和上下次序。
    private static func components(_ graph: WorkGraph) -> [(layers: [[String]], edges: [WorkEdge])] {
        var parent: [String: String] = [:]
        func root(_ w: String) -> String {
            var w = w
            while let p = parent[w], p != w { w = p }
            return w
        }
        for e in graph.edges { parent[root(e.from)] = root(e.to) }
        let edges = Dictionary(grouping: graph.edges) { root($0.from) }
        var layers: [String: [[String]]] = [:]
        for (i, column) in graph.layers.enumerated() {
            for w in column {
                let r = root(w)
                while layers[r, default: []].count <= i { layers[r, default: []].append([]) }
                layers[r]![i].append(w)
            }
        }
        return layers.keys.sorted().map { (layers[$0]!, edges[$0] ?? []) }
    }

    private struct Block {
        private(set) var nodes: [String: CGRect] = [:]
        private(set) var routes: [Route] = []
        private(set) var heights: [CGFloat] = []          // 每列多高

        init(layers: [[String]], edges: [WorkEdge]) {
            let layerOf = Dictionary(uniqueKeysWithValues: layers.enumerated().flatMap { i, c in c.map { ($0, i) } })
            let drawn = edges.enumerated().filter { (layerOf[$0.element.to] ?? 0) > (layerOf[$0.element.from] ?? 0) }   // 同层 / 倒挂（环）不画

            // 隔着列的线都走顶上同一根主干：来源在自己右边上去，到了目标左边下来。只有主干要过的块才让出这一条。
            let long = drawn.map(\.element).filter { layerOf[$0.to]! > layerOf[$0.from]! + 1 }
            let top = long.isEmpty ? 0 : GraphLayout.trunkH, trunk = GraphLayout.trunkH / 4
            for (l, column) in layers.enumerated() {
                for (i, ref) in column.enumerated() {
                    nodes[ref] = CGRect(x: CGFloat(l) * (GraphLayout.nodeW + GraphLayout.colGap), y: top + CGFloat(i) * (GraphLayout.nodeH + GraphLayout.rowGap),
                                        width: GraphLayout.nodeW, height: GraphLayout.nodeH)
                }
                heights.append(top + CGFloat(column.count) * (GraphLayout.nodeH + GraphLayout.rowGap) - GraphLayout.rowGap)
            }

            // 每个空隙里的竖线：一个来源分几路就共用一根，几个来源去同一件也共用一根。
            enum Lane: Hashable { case up, from(String), to(String), down }
            let fans = Dictionary(grouping: drawn.map(\.element).filter { layerOf[$0.to]! == layerOf[$0.from]! + 1 }, by: \.from)
            func lane(_ e: WorkEdge) -> Lane { fans[e.from]!.count > 1 ? .from(e.from) : .to(e.to) }
            var spans: [[Lane: ClosedRange<CGFloat>]] = Array(repeating: [:], count: layers.count)
            func span(_ gap: Int, _ lane: Lane, _ a: CGFloat, _ b: CGFloat) {
                let old = spans[gap][lane]
                spans[gap][lane] = min(a, b, old?.lowerBound ?? a)...max(a, b, old?.upperBound ?? a)
            }
            for (_, e) in drawn {
                let a = layerOf[e.from]!, b = layerOf[e.to]!, from = nodes[e.from]!.midY, to = nodes[e.to]!.midY
                if b == a + 1 { span(a, lane(e), from, to) } else { span(a, .up, trunk, from); span(b - 1, .down, trunk, to) }
            }
            // 上下不相碰的竖线排在同一道，空隙里就只剩几道。
            let at: [[Lane: CGFloat]] = spans.map { gap in
                var ends: [CGFloat] = [], order: [Lane: Int] = [:]
                let up = gap[.up] == nil ? 0 : 1
                for (lane, s) in gap.filter({ $0.key != .up && $0.key != .down }).sorted(by: { ($0.value.lowerBound, $0.value.upperBound) < ($1.value.lowerBound, $1.value.upperBound) }) {
                    let i = ends.firstIndex { $0 + GraphLayout.rowGap < s.lowerBound } ?? ends.count
                    if i == ends.count { ends.append(s.upperBound) } else { ends[i] = s.upperBound }
                    order[lane] = up + i
                }
                order[.up] = 0; order[.down] = up + ends.count
                let room = GraphLayout.colGap - GraphLayout.laneStart - GraphLayout.laneEnd
                let step = min(9, room / CGFloat(max(1, up + ends.count)))
                return order.mapValues { GraphLayout.laneStart + CGFloat($0) * step }
            }
            for (_, e) in drawn {
                let a = layerOf[e.from]!, b = layerOf[e.to]!, from = nodes[e.from]!, to = nodes[e.to]!
                let out = CGPoint(x: from.maxX, y: from.midY), end = CGPoint(x: to.minX, y: to.midY)
                let x = from.maxX + at[a][b == a + 1 ? lane(e) : .up]!
                var pts = [out, CGPoint(x: x, y: out.y)]
                if b > a + 1 {
                    let down = to.minX - GraphLayout.colGap + at[b - 1][.down]!
                    pts += [CGPoint(x: x, y: trunk), CGPoint(x: down, y: trunk), CGPoint(x: down, y: end.y)]
                } else { pts.append(CGPoint(x: x, y: end.y)) }
                routes.append(Route(edge: e, points: pts + [end]))
            }
        }
    }
}
