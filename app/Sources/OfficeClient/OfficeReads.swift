import Foundation

/// 老板面板只用这几个公开只读 op，语义与 MCP 工具一一对应（`office_tool_spec.mjs`）：
/// office_whoami → office.context、office_lookup → office.lookup、office_letter_list/read → letter.read、
/// office_work_list → work.list、office_work_get → work.get（带 history，用量卡和审核轮次在里面）。
/// 不暴露 host.*、round.* 等内部 op。
enum ReadOp: String {
    case whoami = "office.context"
    case lookup = "office.lookup"
    case position = "position.profile"
    case letter = "letter.read"
    case workList = "work.list"       // office_work_list
    case workGet = "work.get"
    case workRead = "work.read"         // office_work_get
    case requests = "request.list"
    case hosts = "release.status"
    case usage = "usage.read"
    case resourceInventory = "resource.inventory"
}

public struct NativeResourceHost: Decodable, Sendable, Identifiable {
    public let host: String
    public var id: String { host }
    public let enabled: Bool?
    public let canToggle: Bool
    public let source: String
    public var linked: Bool? = nil
    /// 已安装的宿主的原生条目是否仍是 Office 登记的同一条连接。缺省 = 后端没报。
    public let managedMatch: Bool?
    /// 后端说这个宿主是否装了；缺省 = 没报，不拿它推断冲突。
    public let installed: Bool?
    public let configured: Bool?
    public let pendingReload: Bool?
    public let reason: String?

    public init(host: String, enabled: Bool?, canToggle: Bool, source: String,
                managedMatch: Bool? = nil, installed: Bool? = nil,
                configured: Bool? = nil, pendingReload: Bool? = nil, reason: String? = nil) {
        self.host = host
        self.enabled = enabled
        self.canToggle = canToggle
        self.source = source
        self.managedMatch = managedMatch
        self.installed = installed
        self.configured = configured
        self.pendingReload = pendingReload
        self.reason = reason
    }
}

public struct NativeResourceUnknownHost: Decodable, Sendable, Identifiable {
    public let host: String
    public let reason: String?
    public var id: String { host }
}

public struct NativeResourceVersion: Decodable, Sendable, Identifiable {
    public let id: String
    public let contentSha: String?
    public let contentBytes: Int?
    public let sources: [String]?
    public let sourceWorkspace: String?

    public init(id: String, contentSha: String? = nil, contentBytes: Int? = nil,
                sources: [String]? = nil, sourceWorkspace: String? = nil) {
        self.id = id
        self.contentSha = contentSha
        self.contentBytes = contentBytes
        self.sources = sources
        self.sourceWorkspace = sourceWorkspace
    }
}

public struct ManagedResourceControl: Decodable, Sendable {
    public let enabled: Bool
    public let canToggle: Bool
    public let blockedByGlobal: Bool?
    public let needsReconcile: Bool?
    public var pendingGlobal: Bool? = nil
    public var pendingWorkspaces: [String]? = nil
    public var hostRelativeLaunch: Bool? = nil
    /// 后端只在“这一行本来可操作、但项目开关被宿主边界限制”时给值；目前是 `agy_global_only`。
    public let projectControl: String?

    public init(enabled: Bool, canToggle: Bool, blockedByGlobal: Bool? = nil,
                needsReconcile: Bool? = nil, projectControl: String? = nil) {
        self.enabled = enabled
        self.canToggle = canToggle
        self.blockedByGlobal = blockedByGlobal
        self.needsReconcile = needsReconcile
        self.projectControl = projectControl
    }
}

/// The one Office action for a managed resource. `apply` is the same-direction
/// reconciliation of an already-registered intent; it must not turn into a
/// Disable+Enable pair just because one native host has not received it yet.
public struct NativeResourceAction: Sendable, Equatable {
    public enum Kind: Sendable, Equatable { case apply, enable, disable }
    public let kind: Kind
    public let enabled: Bool
    public let expected: Bool
}

public extension NativeResource {
    var action: NativeResourceAction? {
        guard let control = managedControl, control.canToggle else { return nil }
        if control.needsReconcile == true {
            return NativeResourceAction(kind: .apply, enabled: control.enabled,
                                        expected: control.enabled)
        }
        let target = !control.enabled
        return NativeResourceAction(kind: target ? .enable : .disable, enabled: target,
                                    expected: control.enabled)
    }
}

public struct NativeResource: Decodable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let kind: String
    public let hosts: [NativeResourceHost]
    public let managedControl: ManagedResourceControl?
    public var sourceWorkspace: String? = nil
    public var skillConflict: Bool? = nil
    public var skillInherited: Bool? = nil
    public var skillSourceUnavailable: Bool? = nil
    public var groupId: String? = nil
    public var versions: [NativeResourceVersion]? = nil
    public var versionSelectionRequired: Bool? = nil
    public var sources: [String]? = nil
    public var contentSha: String? = nil
    public var applicableHosts: [String]? = nil
    public var hostSpecific: Bool? = nil
    public var unknownHosts: [NativeResourceUnknownHost]? = nil
    public var capability: String? = nil

    public var groupKey: String { groupId ?? id }

    /// 同名异内容时必须显式选版本；默认沿用当前这一项，不静默改已有分配。
    public var requiresVersionChoice: Bool { versionSelectionRequired == true }

    /// 同名条目存在但不是 Office 登记的连接。absent host 的 managed_match 也是 false，
    /// 所以只在已安装且不可写的宿主上认冲突，避免把“还没写”误报成冲突。
    public var hasHostConflict: Bool {
        hosts.contains { $0.installed == true && $0.managedMatch == false && !$0.canToggle }
    }

    /// 至少一个已安装宿主的原生条目与登记连接一致。
    public var hasMatchedHost: Bool {
        hosts.contains { $0.installed == true && $0.managedMatch == true }
    }

    /// AGY 的项目 MCP 配置不覆盖继承的全局条目；这一行只在全局开关上可操作。
    public var isAGYGlobalOnly: Bool {
        managedControl?.projectControl == "agy_global_only"
    }
}

public struct NativeSkillScan: Decodable, Sendable {
    public let candidates: Int?
    public let compared: Int?
    public let bytes: Int?
    public let elapsedMs: Int?
}

public struct NativeResourceInventory: Decodable, Sendable {
    public let items: [NativeResource]
    public let workspaceRefs: [String]
    public let workspaceRef: String?
    public let sharedWorkspace: Bool
    /// 逻辑工作区名 → 本机绝对路径；旧服务不返回 = nil。
    public var workspacePaths: [String: String]? = nil
    public var skillScan: NativeSkillScan? = nil

    public func items(ofKind kind: String) -> [NativeResource] {
        items.filter { $0.kind == kind }
    }
}

public struct LetterRow: Sendable, Equatable, Identifiable {
    public let id: String
    public let from: String
    public let subject: String
    public let createdAt: String
    public let state: String
    public let letterClass: String
    public let needsReply: Bool
    /// nil = 后端没报（未知），不是"没受理"。
    public let accepted: Bool?
    /// 后端 `terminal`：这封信要的动作是否已经了结。nil = 没报（未知）。
    public let terminal: Bool?
    public let system: Bool
    /// R5：服务端 meta.system 的种类（request.pending / request.to_user / …）；普通信 null。后端没返回这一列 = nil。
    public let systemKind: String?
    public var deliveryUnresolved: Bool? = nil
    /// Core 现算的“当前操作者本人箱里、仍有效且未受理的投递监督兜底告警”。只有它为 true 才出现接手动作。
    public let deliveryTakeover: Bool?
    /// 这一箱看到的正文版本；修订会递增。展开正文用它做身份，刷新不改则不重读。
    public let contentVersion: Int

    public init(id: String, from: String, subject: String, createdAt: String, state: String,
                letterClass: String, needsReply: Bool, accepted: Bool?, terminal: Bool?,
                system: Bool, systemKind: String?, deliveryUnresolved: Bool? = nil,
                deliveryTakeover: Bool? = nil, contentVersion: Int = 1) {
        self.id = id; self.from = from; self.subject = subject; self.createdAt = createdAt
        self.state = state; self.letterClass = letterClass; self.needsReply = needsReply
        self.accepted = accepted; self.terminal = terminal; self.system = system
        self.systemKind = systemKind; self.deliveryUnresolved = deliveryUnresolved
        self.deliveryTakeover = deliveryTakeover; self.contentVersion = contentVersion
    }

    /// 申请类的系统信（只在"待批权限"里处理，信件列表不重复显示）：后端给了 system_kind 就只认那两类；
    /// R5 上线前后端不给 system_kind（nil）：按结构判——系统发的、要回复的信（这里本来就回不了，要去"待批权限"处理）。
    /// 不按标题猜；批准 / 拒绝的回执（不要回复）照常留在信件页。
    public var isRequestNotice: Bool {
        switch systemKind {
        case "request.pending", "request.to_user": true
        case nil: system && needsReply
        default: false
        }
    }
}

extension Inbox {
    /// 在等老板的信：不含独立列在审批页的组织申请。
    public var waiting: Int { waitingCount ?? letters.filter { $0.needsReply && !$0.isRequestNotice }.count }
    public var waitingIsExact: Bool { waitingCount != nil || complete }

}

/// 项目明细（`office.lookup` 带 project_ref）。岗位与参与人读不全就留空，不猜。
public struct Party: Sendable, Equatable, Identifiable {
    public let to: String
    public let holder: String?
    public let roles: [String]
    /// 只认后端明确返回的空岗位；没返回 holder 不等于空缺。
    public internal(set) var isVacant = false
    public internal(set) var activeWorkCount: Int? = nil
    public internal(set) var submittedWorkCount: Int? = nil
    public var id: String { to + "/" + roles.joined(separator: ",") }
}

public struct ProjectDetail: Sendable, Equatable, Identifiable {
    public let ref: String
    public let name: String
    public let managers: [Party]
    public let positions: [Party]
    public let participants: [Party]
    public internal(set) var activeWorkCount: Int? = nil
    public internal(set) var submittedWorkCount: Int? = nil
    public internal(set) var isPrivate = false
    public internal(set) var workVisibility: WorkVisibility = .full
    public var id: String { ref }

    public enum WorkVisibility: String, Sendable {
        case full, limited, none
        public var note: String? {
            switch self {
            case .full: nil
            case .limited: tr("仅可见范围", "Visible Work only")
            case .none: tr("无可见 Work", "No visible Work")
            }
        }
    }

    public var displayName: String {
        let title = name.isEmpty ? ref : name
        return isPrivate ? tr("\(title) · 私密", "\(title) · Private") : title
    }
}

/// Work 的状态由后端提供。认不得的原样留在 `.other`。
public enum WorkState: Sendable, Equatable {
    case planned, active, submitted, done, cancelled, other(String)

    init(_ raw: String) {
        switch raw { case "Planned": self = .planned; case "Active": self = .active; case "Submitted": self = .submitted; case "Done": self = .done; case "Cancelled": self = .cancelled; default: self = .other(raw) }
    }
    /// 还在流转：进行中或待审核（席位件数只数这两种）。
    public var isLive: Bool { self == .active || self == .submitted }
    /// 待审核：这时才轮得到审核入口。
    public var canReview: Bool { self == .submitted }
    /// 状态方框里的编号。
    public var number: String {
        switch self { case .planned: "00"; case .active: "01"; case .submitted: "02"; case .done: "03"; case .cancelled: "04"; case .other: "--" }
    }
    public var displayName: String {
        switch self {
        case .planned: tr("已计划", "Planned"); case .active: tr("进行中", "Active"); case .submitted: tr("待审核", "Submitted"); case .done: tr("已交付", "Done")
        case .cancelled: tr("已取消", "Cancelled"); case .other(let s): s
        }
    }
}

public struct WorkRow: Sendable, Equatable, Identifiable {
    public let ref: String
    public let projectRef: String
    public let objective: String
    public let state: WorkState
    public let assignee: String
    public internal(set) var temporaryWorker = false
    public let reviewer: String
    public let waiting: Bool
    public let version: Int
    public internal(set) var summary: WorkSummary? = nil
    public internal(set) var recurrence: WorkRecurrence? = nil
    public internal(set) var scope: [String] = []
    public var id: String { ref }
}

public struct WorkSummary: Sendable, Equatable {
    public let relations: [WorkRelation]?
    public let reversed: [WorkRelation]?
    public let relationsComplete: Bool
    public let reversedComplete: Bool
    public let reviewRounds: Int?
    public let usage: WorkUsageCard?
}

public struct WorkList: Sendable, Equatable {
    public let total: Int
    public let hasMore: Bool
    public let items: [WorkRow]
    public let nextCursor: String?
    public internal(set) var canSchedule = false
}

public struct SubmissionFile: Sendable, Equatable, Identifiable {
    public let ref: String
    public let op: String
    public let version: String?
    public var id: String { ref }
}

public struct ArtifactPage: Sendable {
    public let kind: String
    public let content: String
    public let cursor: String?
}

public struct SubmissionSummary: Sendable, Equatable {
    public let ref: String
    public let state: String
    public let note: String
    public let sourceVersion: String?
    public let createdAt: String
    public let final: Bool?
    public let files: [SubmissionFile]
}

public struct ChildWorkSummary: Sendable, Equatable, Identifiable {
    public let row: WorkRow
    public let resultPreview: String
    public let sourceVersion: String?
    public let reportedSourceVersion: String?
    public let assistantStatus: String?
    public let assistantReason: String?
    public let usage: WorkUsageCard?
    public let relations: [WorkRelation]
    public let reversed: [WorkRelation]
    public var id: String { row.ref }
}

public struct WorkDetail: Sendable, Equatable {
    public let row: WorkRow
    public let acceptance: String
    public let createdAt: String
    public let current: SubmissionSummary?
    public let final: SubmissionSummary?
    public let latestFeedback: String?
    /// 后端 work.get 的 available_actions（对当前身份）。nil = 没报（未知），不是"没有动作"。
    public let availableActions: [String]?
    public let assistantStatus: String?
    public let assistantReason: String?
    public let assistantReport: String?
    public let collaboration: [ChildWorkSummary]?
    /// 这件 Work 指向谁（work.get 的 relations[]）。nil = 后端没给（未知）；[] = 没有。
    public let relations: [WorkRelation]?
    /// 谁指向我（work.get 的 relations.reversed：归属父 / 下游 / 修正者）。target = 对端那件 Work。nil = 没给（未知）。
    public let reversed: [WorkRelation]?
    public let relationsComplete: Bool
    public let reversedComplete: Bool
    /// 已作出的审核轮次数。nil = 没给（未知），不是 0 轮。
    public let reviewRounds: Int?
    /// 用量卡。nil = 后端没给（未知）。
    public let usage: WorkUsageCard?

    /// 审核入口只在这时出现：后端对当前身份说 available_actions 含 review、Work 在待审、且有当前提交。
    public var reviewable: SubmissionSummary? {
        availableActions?.contains("review") == true && row.state.canReview ? current : nil
    }
}

/// 接续关系：`kind` ∈ based_on / modifies / waits_for / references / belongs_to（后端原样）。
public struct WorkRelation: Sendable, Equatable, Hashable {
    public let target: String
    public let kind: String

    public var forwardLabel: String {
        switch kind {
        case "waits_for": tr("等待", "Waits for")
        case "belongs_to": tr("属于", "Belongs to")
        case "based_on": tr("依据", "Based on")
        case "modifies": tr("修改", "Modifies")
        case "references": tr("参考", "References")
        default: kind
        }
    }

    public var reverseLabel: String {
        switch kind {
        case "waits_for": tr("被等待", "Awaited by")
        case "belongs_to": tr("下属", "Has child")
        case "modifies": tr("被修改", "Modified by")
        case "based_on": tr("被依据", "Basis of")
        case "references": tr("被参考", "Referenced by")
        default: kind
        }
    }
}

/// 计数的显示：没读全时真数只会更大，前面加 ≥（全站只在这里拼）。
public func bounded(_ n: Int, atLeast: Bool) -> String { (atLeast ? "≥" : "") + "\(n)" }

public struct Inbox: Sendable, Equatable {
    public let box: String
    public let count: Int
    public let letters: [LetterRow]
    public internal(set) var nextCursor: String? = nil
    public internal(set) var waitingCount: Int? = nil
    /// 后端报的总数和这次读到的行数一致才算读全；不一致，"几封在等你"只是下限。
    public var complete: Bool { count == letters.count }
}

public struct PositionProfile: Sendable {
    public let duties: [String]
    public let reportsTo: String?
    public let canEdit: Bool
}

public struct LetterPage: Sendable {
    public let text: String
    public let digest: String
    public let nextCursor: Int?
}

public struct OfficeReads: Sendable {
    let socket: OfficeSocket
    public init(socket: OfficeSocket = OfficeSocket()) { self.socket = socket }

    public func nativeResources(project: String?, workspace: String?) -> Outcome<NativeResourceInventory> {
        var args: [String: Any] = [:]
        args["project_ref"] = project
        args["workspace_ref"] = workspace
        return call(.resourceInventory, args) { result in
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            guard let data = try? JSONSerialization.data(withJSONObject: result) else { return nil }
            return try? decoder.decode(NativeResourceInventory.self, from: data)
        }
    }

    /// 老板自己的 actor（office.context）。
    public func whoami() -> Outcome<String> {
        context().map(\.actor)
    }

    public func context() -> Outcome<OfficeContext> {
        call(.whoami, ["summary": true]) { r in
            guard let actor = r["actor"] as? String else { return nil }
            let approval = (r["admin_approval"] as? [String: Any]).map {
                AdminApproval(switchOn: $0["enabled"] as? Bool, hasApprover: $0["available"] as? Bool,
                              position: $0["position"] as? String)
            }
            let workspaces: [String]? = {
                guard let raw = r["workspaces"] else { return nil }
                if let list = raw as? [String] { return list }
                if let list = raw as? [[String: Any]] {
                    return list.compactMap { $0["ref"] as? String ?? $0["workspace_ref"] as? String }
                }
                if let map = raw as? [String: Any] { return map.keys.sorted() }
                return nil
            }()
            return OfficeContext(actor: actor, adminApproval: approval,
                                 batchWindowSeconds: r["batch_window_seconds"] as? Int,
                                 assistantProfile: AssistantProfile.parse(r["assistant_profile"]),
                                 assistantHosts: r["assistant_hosts"] as? [String] ?? [],
                                 locale: r["locale"] as? String, workspaces: workspaces)
        }
    }

    /// @office.admin 的现任：office.lookup(query: "office.admin") 的 matches 里找 `to == "@office.admin"`。
    /// 外层 nil = 读不懂；内层 nil = 岗位在但没有人持有（后端 holder 为 null）。
    public func adminHolder() -> Outcome<String?> {
        call(.lookup, ["query": "office.admin"]) { r in
            guard let ms = r["matches"] as? [[String: Any]] else { return nil }
            guard let m = ms.first(where: { ($0["to"] as? String) == "@office.admin" }) else { return .some(nil) }
            return .some(m["holder"] as? String)
        }
    }

    /// 一次读取可见项目和各项目的岗位、参与人。
    public func projectDetails() -> Outcome<[ProjectDetail]> {
        call(.lookup, ["roster": true]) { r in
            guard let rows = r["projects"] as? [[String: Any]] else { return nil }
            let projects = rows.compactMap { p -> ProjectDetail? in
                guard let ref = p["project_ref"] as? String, let name = p["name"] as? String,
                      p["positions"] is [[String: Any]], p["work_participants"] is [[String: Any]] else { return nil }
                let isPrivate = p["visibility"] as? String == "private"
                let visibility = (p["work_visibility"] as? String).flatMap(ProjectDetail.WorkVisibility.init(rawValue:))
                return ProjectDetail(ref: ref, name: name, managers: Self.parties(p["managers"]),
                                     positions: Self.parties(p["positions"]),
                                     participants: Self.parties(p["work_participants"]),
                                     activeWorkCount: p["active_work_count"] as? Int,
                                     submittedWorkCount: p["submitted_work_count"] as? Int,
                                     isPrivate: isPrivate, workVisibility: visibility ?? (isPrivate ? .limited : .full))
            }
            return projects.count == rows.count ? projects : nil
        }
    }

    static func parties(_ raw: Any?) -> [Party] {
        (raw as? [[String: Any]] ?? []).map { p in
            Party(to: p["to"] as? String ?? "",
                  holder: p["holder"] as? String, roles: p["roles"] as? [String] ?? [],
                  isVacant: p["kind"] as? String == "position" && p["holder"] is NSNull,
                  activeWorkCount: p["active_work_count"] as? Int,
                  submittedWorkCount: p["submitted_work_count"] as? Int)
        }
    }

    /// 老板可读的全部 Work（role=all），一页 200；还有更多时 `hasMore` 为真，不装作读全了。
    public func workList(role: String = "all", projectRef: String? = nil, state: String? = nil, cursor: String? = nil, limit: Int = 200, reviewable: Bool? = nil, summary: Bool = false, mainOnly: Bool = false, periodic: String? = nil) -> Outcome<WorkList> {
        var params: [String: Any] = ["role": role, "limit": limit]
        params["state"] = state
        params["project_ref"] = projectRef
        params["cursor"] = cursor
        params["reviewable"] = reviewable
        params["periodic"] = periodic
        if summary { params["summary"] = true }
        if mainOnly { params["main_only"] = true }
        return call(.workList, params) { r in
            guard let rows = r["items"] as? [[String: Any]] else { return nil }
            let items = rows.compactMap { fields -> WorkRow? in
                guard var row = Self.workRow(fields) else { return nil }
                if let summary = fields["summary"] as? [String: Any] {
                    let rel = fields["relations"] as? [String: Any]
                    let outgoing = rel.flatMap { Self.relations($0) }
                    let incoming = rel.flatMap { Self.relations($0, "reversed") }
                    row.summary = WorkSummary(
                        relations: outgoing, reversed: incoming,
                        relationsComplete: (rel?["relations_complete"] as? Bool) ?? (outgoing != nil),
                        reversedComplete: (rel?["reversed_complete"] as? Bool) ?? (incoming != nil),
                        reviewRounds: summary["review_count"] as? Int,
                        usage: (summary["usage"] as? [String: Any]).flatMap(WorkUsageCard.parse))
                }
                return row
            }
            guard items.count == rows.count else { return nil }
            let more = r["has_more"] as? Bool ?? false
            let next = r["next_cursor"] as? String
            guard !more || (next != nil && next != cursor) else { return nil }
            return WorkList(total: r["total"] as? Int ?? items.count, hasMore: more, items: items, nextCursor: next,
                            canSchedule: r["can_schedule"] as? Bool == true)
        }
    }

    /// 一个游标失效时只重读一次首页，把实际读取的游标交还给调用方。
    public func projectWorkPage(projectRef: String, cursor: String?, mainOnly: Bool = false)
        -> (cursor: String?, result: Outcome<WorkList>) {
        func read(_ cursor: String?) -> Outcome<WorkList> {
            workList(projectRef: projectRef, cursor: cursor, limit: mainOnly ? 30 : 200,
                     summary: mainOnly, mainOnly: mainOnly)
        }
        let page = read(cursor)
        if cursor != nil, case .refused("invalid_request", _, "cursor") = page {
            return (nil, read(nil))
        }
        return (cursor, page)
    }

    /// 服务端筛选本人及现任岗位实际可审核的提交，再按候选页续读。
    public func reviewPage(cursor: String? = nil) -> Outcome<WorkList> {
        workList(cursor: cursor, limit: 20, reviewable: true)
    }

    public static func tokens(_ g: [String: Any]) -> (i: Int?, o: Int?, c: Int?) {
        let t = g["tokens"] as? [String: Any] ?? [:]
        return (t["in"] as? Int, t["out"] as? Int, t["cache"] as? Int)
    }

    public func workDetail(_ ref: String, history: Bool = true) -> Outcome<WorkDetail> {
        let section = history ? "history" : "summary"
        return call(.workGet, ["work_ref": ref, section: true]) { r in
            guard let row = Self.workRow(r) else { return nil }
            let history = r["history"] as? [String: Any]
            let summary = r["summary"] as? [String: Any]
            let collaboration = (r["collaboration"] as? [[String: Any]])?.compactMap { fields -> ChildWorkSummary? in
                guard let child = Self.workRow(fields) else { return nil }
                return ChildWorkSummary(row: child, resultPreview: fields["result_preview"] as? String ?? "",
                                        sourceVersion: fields["source_version"] as? String,
                                        reportedSourceVersion: fields["reported_source_version"] as? String,
                                        assistantStatus: fields["assistant_status"] as? String,
                                        assistantReason: fields["assistant_reason"] as? String,
                                        usage: (fields["usage"] as? [String: Any]).flatMap(WorkUsageCard.parse),
                                        relations: Self.relations(fields) ?? [], reversed: Self.relations(fields, "reversed") ?? [])
            }
            return WorkDetail(row: row, acceptance: r["acceptance"] as? String ?? "",
                              createdAt: r["created_at"] as? String ?? "",
                              current: Self.submission(r["current_submission"]), final: Self.submission(r["final_submission"]),
                              latestFeedback: (r["latest_feedback"] as? [String: Any])?["reason"] as? String,
                              availableActions: r["available_actions"] as? [String],
                              assistantStatus: (r["one_shot"] as? [String: Any])?["status"] as? String,
                              assistantReason: (r["one_shot"] as? [String: Any])?["reason"] as? String,
                              assistantReport: (r["one_shot"] as? [String: Any])?["report"] as? String,
                              collaboration: collaboration,
                              relations: Self.relations(r["relations"]), reversed: Self.relations(r["relations"], "reversed"),
                              relationsComplete: ((r["relations"] as? [String: Any])?["relations_complete"] as? Bool)
                                  ?? (Self.relations(r["relations"]) != nil),
                              reversedComplete: ((r["relations"] as? [String: Any])?["reversed_complete"] as? Bool)
                                  ?? (Self.relations(r["relations"], "reversed") != nil),
                              reviewRounds: summary?["review_count"] as? Int ?? (history?["reviews"] as? [String: Any])?["count"] as? Int,
                              usage: ((summary ?? history)?["usage"] as? [String: Any]).flatMap(WorkUsageCard.parse))
        }
    }

    /// work.get 的 relations 是 `{relations:[{work,relation,note}], belongs_to, reversed:[{work,relation}]}`；
    /// `key` 选一向："relations" = 我指向谁，"reversed" = 谁指向我。一行读不懂 = 整向未知。
    static func relations(_ raw: Any?, _ key: String = "relations") -> [WorkRelation]? {
        guard let o = raw as? [String: Any], let rows = o[key] as? [[String: Any]] else { return nil }
        let out = rows.compactMap { r -> WorkRelation? in
            guard let t = r["work"] as? String, let k = r["relation"] as? String else { return nil }
            return WorkRelation(target: t, kind: k)
        }
        return out.count == rows.count ? out : nil
    }

    static func workRow(_ w: [String: Any]) -> WorkRow? {
        guard let ref = w["work_ref"] as? String, let state = w["state"] as? String else { return nil }
        return WorkRow(ref: ref, projectRef: w["project_ref"] as? String ?? "", objective: w["objective"] as? String ?? "",
                       state: WorkState(state), assignee: w["assignee"] as? String ?? "", temporaryWorker: w["temporary_worker"] as? Bool == true || w["one_shot"] != nil,
                       reviewer: w["reviewer"] as? String ?? "",
                       waiting: (w["waiting"] as? Bool) ?? (w["waiting"] != nil && !(w["waiting"] is NSNull)),
                       version: w["version"] as? Int ?? 0, recurrence: WorkRecurrence(w["recurrence"]), scope: w["scope"] as? [String] ?? [])
    }

    static func submission(_ raw: Any?) -> SubmissionSummary? {
        guard let s = raw as? [String: Any], let ref = s["sub_ref"] as? String else { return nil }
        return SubmissionSummary(ref: ref, state: s["state"] as? String ?? "", note: s["note"] as? String ?? "",
                                 sourceVersion: s["source_version"] as? String,
                                 createdAt: s["created_at"] as? String ?? "", final: s["final"] as? Bool,
                                 files: (s["files"] as? [[String: Any]] ?? []).compactMap { f in
                                     guard let ref = f["ref"] as? String else { return nil }
                                     return SubmissionFile(ref: ref, op: f["op"] as? String ?? "write", version: f["exact_version"] as? String)
                                 })
    }

    public func artifactPage(subRef: String, path: String, cursor: String? = nil) -> Outcome<ArtifactPage> {
        var args: [String: Any] = ["sub_ref": subRef, "path": path]
        if let cursor { args["cursor"] = Int(cursor).map { $0 as Any } ?? cursor }
        return call(.workRead, args) { r in
            guard let kind = r["kind"] as? String else { return nil }
            return ArtifactPage(kind: kind, content: (r["content"] as? String) ?? (r["note"] as? String ?? ""),
                                cursor: (r["cursor"] as? Int).map(String.init) ?? (r["cursor"] as? String))
        }
    }

    /// 读信箱。`target` 省略 = 自己的箱；给了就是直读那个地址的箱（老板可读，后端判权）。
    public func inbox(target: String? = nil, archived: Bool = false, cursor: String? = nil,
                      withWaitingCount: Bool = false) -> Outcome<Inbox> {
        var args: [String: Any] = [:]
        args["target"] = target
        args["limit"] = 20
        args["cursor"] = cursor
        if archived { args["archived_only"] = true }
        if withWaitingCount { args["with_waiting_count"] = true }
        return call(.letter, args) { r in
            guard let box = r["box"] as? String, let rows = r["letters"] as? [[String: Any]] else { return nil }
            let letters = rows.compactMap { l -> LetterRow? in
                // 缺 needs_reply / system 就是读不懂（整页未知），不默认成 false；accepted 缺 / null = 未知，保留 nil。
                guard let id = l["letter_id"] as? String, let needs = l["needs_reply"] as? Bool, let system = l["system"] as? Bool else { return nil }
                return LetterRow(id: id, from: l["from"] as? String ?? "", subject: l["subject"] as? String ?? "",
                                 createdAt: l["created_at"] as? String ?? "", state: l["state"] as? String ?? "",
                                 letterClass: l["letter_class"] as? String ?? "",
                                 needsReply: needs,
                                 accepted: l["accepted"] as? Bool,
                                 terminal: l["terminal"] as? Bool,
                                 system: system,
                                 systemKind: l["system_kind"] as? String, deliveryUnresolved: l["delivery_unresolved"] as? Bool,
                                 deliveryTakeover: l["delivery_takeover"] as? Bool,
                                 contentVersion: l["content_version"] as? Int ?? 1)
            }
            // 有一封读不懂就是整页读不懂：宁可"未知"，也不把少了的行当成零。
            guard letters.count == rows.count else { return nil }
            return Inbox(box: box, count: r["count"] as? Int ?? letters.count,
                         letters: letters.sorted { $0.createdAt > $1.createdAt },
                         nextCursor: r["next_cursor"] as? String,
                         waitingCount: r["waiting_count"] as? Int)
        }
    }

    /// 单封正文定位到当前信箱。长信下一页直接用 Core 返回的游标。
    public func letterPage(_ id: String, target: String? = nil, cursor: Int? = nil, archived: Bool = false) -> Outcome<LetterPage> {
        var params: [String: Any] = ["letter_id": id]
        params["target"] = target
        params["cursor"] = cursor
        if archived { params["include_archived"] = true }
        return call(.letter, params) { r in
            guard let letter = r["letter"] as? [String: Any], letter["letter_id"] as? String == id,
                  let text = letter["body"] as? String, let digest = letter["body_sha256"] as? String else { return nil }
            guard let page = letter["body_page"] else { return LetterPage(text: text, digest: digest, nextCursor: nil) }
            guard let paging = page as? [String: Any], let more = paging["has_more"] as? Bool else { return nil }
            let next = paging["cursor"] as? Int
            if more, !(next.map { $0 > (cursor ?? 1) } ?? false) { return nil }
            return LetterPage(text: text, digest: digest, nextCursor: more ? next : nil)
        }
    }

    public func positionProfile(_ position: String) -> Outcome<PositionProfile> {
        call(.position, ["position": position]) { r in
            guard let duties = r["duties"] as? [String], let editable = r["can_edit"] as? Bool else { return nil }
            return PositionProfile(duties: duties, reportsTo: r["reports_to"] as? String, canEdit: editable)
        }
    }

    /// 解析失败和服务故障保留为未知，只有明确业务拒绝才显示原因。
    func call<T: Sendable>(_ op: ReadOp, _ params: [String: Any] = [:], parse: ([String: Any]) -> T?) -> Outcome<T> {
        switch socket.exchange(params.merging(["op": op.rawValue]) { _, op in op }) {
        case .notConnected(let d): return .notConnected(detail: d)
        case .unknown(let d): return .unknown(detail: d)
        case .refused(let c, let m, let field): return .refused(code: c, message: m, field: field)
        case .ok(let frame):
            if frame["ok"] as? Bool == true {
                guard let result = frame["result"] as? [String: Any], let value = parse(result) else {
                    return .unknown(detail: tr("答复缺少应有的字段", "Reply is missing expected fields"))
                }
                return .ok(value)
            }
            let code = frame["code"] as? String ?? ""
            if ["unknown", "outcome_unknown", "internal", "busy"].contains(code) {
                return .unknown(detail: officeMessage(frame) ?? tr("后端报告结果未知", "The office reports the result as unknown"))
            }
            guard !code.isEmpty else { return .unknown(detail: tr("答复既不是成功也不是拒绝", "Reply is neither success nor refusal")) }
            let field = (frame["detail"] as? [String: Any])?["field"] as? String
            return .refused(code: code, message: officeMessage(frame) ?? "", field: field)
        }
    }
}
