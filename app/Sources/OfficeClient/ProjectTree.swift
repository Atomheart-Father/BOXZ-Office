import Foundation

/// 项目之间谁在谁下面，只看各项目自己写的“上级项目”。上级看不到的，当作没有上级。
public extension Array where Element == ProjectDetail {
    func project(_ ref: String?) -> ProjectDetail? { first { $0.ref == ref } }

    /// 直接在它下面的；nil = 最外层的。
    func under(_ ref: String?) -> [ProjectDetail] {
        filter { project($0.parentRef)?.ref == ref }
            .sorted { $0.ref.localizedStandardCompare($1.ref) == .orderedAscending }
    }

    /// 从最外层到它自己。
    func path(to ref: String) -> [ProjectDetail] {
        var out: [ProjectDetail] = [], next = project(ref)
        while let p = next, !out.contains(where: { $0.ref == p.ref }) { out.insert(p, at: 0); next = project(p.parentRef) }
        return out
    }

    /// 全部，每个紧跟着它下面的。
    var outline: [ProjectDetail] { sorted { a, b in
        for (x, y) in zip(path(to: a.ref), path(to: b.ref)) where x.ref != y.ref { return x.ref.localizedStandardCompare(y.ref) == .orderedAscending }
        return path(to: a.ref).count < path(to: b.ref).count
    } }

    /// 下面哪些项目就在它这个文件夹里干活：在它这里开关，它们一起变。
    func sharing(_ ref: String, folder: String) -> [ProjectDetail] {
        guard let path = project(ref)?.folders?.first(where: { $0.ref == folder })?.path else { return [] }
        return tree(ref).filter { p in p.ref != ref && p.folders?.contains { $0.path == path } == true }
    }

    /// 它和它下面的，不管几层。
    func tree(_ ref: String) -> [ProjectDetail] { filter { p in path(to: p.ref).contains { $0.ref == ref } } }
}
