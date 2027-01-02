import Foundation

/// 一个模型的用量（用量卡 `by_model` 的一项，契约 R6）。model 为空 = 宿主没报模型 = "未知"。
public struct ModelUsage: Sendable, Equatable {
    public let model: String?
    public let events: Int?
    public let cell: UsageCell
}

/// 承办或审核一方的用量：与后端 usage_sum 同形（`tokens{in,out,cache}`，缺 = null = 未知），多一个可选的 `by_model`。
/// byModel == nil = 后端没按模型拆（模型就是"未知"）。
public struct RoleUsage: Sendable, Equatable {
    public let cell: UsageCell
    public let byModel: [ModelUsage]?
}

/// work.get history.usage：本件的用量卡。`covered == false` = 一条记录都没有（未覆盖，不是用了 0）。
public struct WorkUsageCard: Sendable, Equatable {
    public let covered: Bool
    public let assignee: RoleUsage?
    public let reviewer: RoleUsage?
    public let total: UsageCell?
    /// 有些用量是按接手到交付的时段推给这件 Work 的。
    public var estimated = false

    /// 节点上的 token：覆盖了才有；没覆盖 / 没给卡 = nil = 全部"未知"。
    public var spent: UsageCell? { covered ? total : nil }

    /// 这件涉及的全部模型（承办、审核里出现过的，去重，保持出现顺序）；nil 的 model 记成 nil。没拆模型 = 空。
    public var models: [String?] {
        var out: [String?] = []
        for m in (assignee?.byModel ?? []) + (reviewer?.byModel ?? []) where !out.contains(where: { $0 == m.model }) { out.append(m.model) }
        return out
    }
    /// 承办用的模型（节点第二行）。
    public var assigneeModels: [String?] {
        var out: [String?] = []
        for m in assignee?.byModel ?? [] where !out.contains(where: { $0 == m.model }) { out.append(m.model) }
        return out
    }

    static func cell(_ o: [String: Any]) -> UsageCell {
        let t = OfficeReads.tokens(o)
        return UsageCell(tokensIn: t.i, tokensOut: t.o, tokensCache: t.c)
    }
    static func role(_ raw: Any?) -> RoleUsage? {
        guard let o = raw as? [String: Any] else { return nil }
        let byModel = (o["by_model"] as? [[String: Any]])?.map {
            ModelUsage(model: ($0["model"] as? String).flatMap { $0.isEmpty ? nil : $0 }, events: $0["events"] as? Int, cell: cell($0))
        }
        return RoleUsage(cell: cell(o), byModel: byModel)
    }
    public static func parse(_ r: [String: Any]) -> WorkUsageCard? {
        guard let covered = r["covered"] as? Bool else { return nil }
        return WorkUsageCard(covered: covered, assignee: role(r["assignee"]), reviewer: role(r["reviewer"]),
                             total: (r["total"] as? [String: Any]).map(cell),
                             estimated: ((r["total"] as? [String: Any])?["estimated_events"] as? Int ?? 0) > 0)
    }
}

/// 一个模型用了多少，`works` = 是几件 Work 用的。
public struct ModelSpend: Sendable, Equatable {
    public let model: String?, cell: UsageCell, works: Int
}

/// 一件 Work 花在哪：自己承办的、审核的、它下面小 Work 的，各按模型分开，互不相加。
public struct WorkSpend: Sendable, Equatable {
    public let own: [ModelSpend], review: [ModelSpend], small: [ModelSpend]
}

extension RoleUsage {
    /// 没按模型拆的，算“模型未知”的一行。
    var models: [ModelUsage] { byModel ?? [ModelUsage(model: nil, events: nil, cell: cell)] }
}

extension WorkDetail {
    public var spend: WorkSpend {
        WorkSpend(own: Self.merged([usage?.assignee?.models ?? []]), review: Self.merged([usage?.reviewer?.models ?? []]),
                  small: Self.merged(smallUsage.map { ($0.assignee?.models ?? []) + ($0.reviewer?.models ?? []) }))
    }

    /// 有几件小 Work 没有用量记录。
    public var smallUnrecorded: Int { max(0, (collaboration?.count ?? 0) - smallUsage.filter { $0.assignee != nil || $0.reviewer != nil }.count) }

    /// 一件 Work 一组。同一个模型的并成一行，出得多的在前。有一笔没记全，这一格就是未知。
    private static func merged(_ works: [[ModelUsage]]) -> [ModelSpend] {
        func sum(_ rows: [ModelUsage], _ key: KeyPath<UsageCell, Int?>) -> Int? {
            rows.reduce(Optional(0)) { total, row in total.flatMap { t in row.cell[keyPath: key].map { t + $0 } } }
        }
        return Dictionary(grouping: works.joined(), by: \.model).map { model, rows in
            ModelSpend(model: model, cell: UsageCell(tokensIn: sum(rows, \.tokensIn), tokensOut: sum(rows, \.tokensOut), tokensCache: sum(rows, \.tokensCache)),
                       works: works.filter { $0.contains { $0.model == model } }.count)
        }.sorted { ($0.cell.tokensOut ?? -1, $1.model ?? "") > ($1.cell.tokensOut ?? -1, $0.model ?? "") }
    }

    /// 从建到交付用了多久；没做完的算到现在。还没开始、取消了的，和做完才补记的，没有这个数。
    public func elapsed(now: Date = Date()) -> Int? {
        guard let from = Self.clock.date(from: createdAt) else { return nil }
        let to: Date? = switch row.state {
        case .done: final.flatMap { Self.clock.date(from: $0.createdAt) }
        case .active, .submitted: now
        default: nil
        }
        return to.map { Int($0.timeIntervalSince(from)) }.flatMap { $0 > 0 ? $0 : nil }
    }
    private static let clock: DateFormatter = {
        let f = DateFormatter()
        (f.locale, f.dateFormat) = (Locale(identifier: "en_US_POSIX"), "yyyy-MM-dd HH:mm:ss")
        return f
    }()
}
