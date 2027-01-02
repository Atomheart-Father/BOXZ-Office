import Foundation

/// 老板面板只用这几个公开只读 op，语义与 MCP 工具一一对应（`office_tool_spec.mjs`）：
/// office_whoami → office.context、office_lookup → office.lookup、office_letter_list/read → letter.read、
/// office_work_list → work.list、office_work_get → work.get（带 history，用量卡和审核轮次在里面）。
/// 不暴露 host.*、round.* 等内部 op。
enum ReadOp: String {
    case whoami = "office.context"
    case lookup = "office.lookup"
    case position = "position.profile"
    case knowledge = "knowledge.read"   // office_position_knowledge_read
    case letter = "letter.read"
    case workList = "work.list"       // office_work_list
    case workGet = "work.get"
    case workRead = "work.read"         // office_work_get
    case requests = "request.list"
    case hosts = "release.status"
    case usage = "usage.read"
    case resourceInventory = "resource.inventory"
    case sharedTools = "shared_tool.list"
    case telegram = "telegram.status"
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
    public let reason: String?

    public init(host: String, enabled: Bool?, canToggle: Bool, source: String,
                managedMatch: Bool? = nil, installed: Bool? = nil,
                configured: Bool? = nil, reason: String? = nil) {
        self.host = host
        self.enabled = enabled
        self.canToggle = canToggle
        self.source = source
        self.managedMatch = managedMatch
        self.installed = installed
        self.configured = configured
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
    public var pendingWorkspaces: [String]? = nil
    public var hostRelativeLaunch: Bool? = nil

    public init(enabled: Bool, canToggle: Bool, blockedByGlobal: Bool? = nil,
                needsReconcile: Bool? = nil) {
        self.enabled = enabled
        self.canToggle = canToggle
        self.blockedByGlobal = blockedByGlobal
        self.needsReconcile = needsReconcile
    }
}

/// Turning a resource on or off. `expected` is what Office has on record, so asking for what is
/// already on record writes it to the tools that do not have it yet.
public struct NativeResourceAction: Sendable, Equatable {
    public let enabled: Bool
    public let expected: Bool
    public init(enabled: Bool, expected: Bool) { (self.enabled, self.expected) = (enabled, expected) }
}

public extension NativeResource {
    /// 开或关全部工具。只在一部分工具里有时，两个方向都能点。
    func action(on: Bool) -> NativeResourceAction? {
        guard let control = managedControl, control.canToggle else { return nil }
        return NativeResourceAction(enabled: on, expected: control.enabled)
    }

    /// 只开关一个工具里的。
    func action(on: Bool, host: String) -> NativeResourceAction? {
        guard let row = hosts.first(where: { $0.host == host }), row.canToggle, let enabled = row.enabled, kind == "skill" else { return nil }
        return NativeResourceAction(enabled: on, expected: enabled)
    }

    /// 全部工具现在是开、是关；只在一部分工具里有 = nil。
    var state: Bool? {
        if kind == "mcp" { return managedControl?.needsReconcile == true ? nil : managedControl?.enabled }
        switch spread { case .on: return true; case .off: return false; case .partly: return nil }
    }
}

/// 一个项目的文件夹，和里面有哪些工具：停用了某个资源的，或者能单独停用的。
public struct ResourcePlace: Decodable, Sendable, Equatable {
    public let projectRef: String
    public let workspaceRef: String
    public var hosts: [String]? = nil
    /// 能不能在这里开关：几个项目共用的文件夹只能看。
    public var canToggle: Bool? = nil

    public init(projectRef: String, workspaceRef: String, hosts: [String]? = nil, canToggle: Bool? = nil) {
        (self.projectRef, self.workspaceRef, self.hosts, self.canToggle) = (projectRef, workspaceRef, hosts, canToggle)
    }

    public func isSame(_ other: ResourcePlace) -> Bool { projectRef == other.projectRef && workspaceRef == other.workspaceRef }
}

public struct NativeResource: Decodable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let kind: String
    public let hosts: [NativeResourceHost]
    public let managedControl: ManagedResourceControl?
    public var sourceWorkspace: String? = nil
    public var skillConflict: Bool? = nil
    public var skillSourceUnavailable: Bool? = nil
    public var groupId: String? = nil
    public var versions: [NativeResourceVersion]? = nil
    public var sources: [String]? = nil
    public var contentSha: String? = nil
    public var applicableHosts: [String]? = nil
    public var hostSpecific: Bool? = nil
    public var unknownHosts: [NativeResourceUnknownHost]? = nil
    public var capability: String? = nil
    /// Skill 自己写的用途；旧服务不返回 = nil。
    public var description: String? = nil
    /// 邮局里的会话打开过它几次、最近一次什么时候；没有记录 = nil。
    public var used: SkillUse? = nil
    /// 全局开着，但在这些项目里停用了。
    public var offIn: [ResourcePlace]? = nil
    /// 只有这些项目有。
    public var onlyIn: [ResourcePlace]? = nil

    public var groupKey: String { groupId ?? id }

    /// 名字或用途里含有每个搜索词；“godot ui”也能找到 godot-ui。没填就都算。
    public func matches(_ query: String) -> Bool {
        query.split(whereSeparator: \.isWhitespace).allSatisfy {
            name.localizedCaseInsensitiveContains($0) || description?.localizedCaseInsensitiveContains($0) == true
        }
    }

    /// 总开关管得到的工具里开了几个：全开、开了一部分、全关。工具自己能切换的、靠邮局链接的都算；两样都没有时才看全部。
    /// 没有开关的工具（no_switch）只在用着邮局的链接时算：总开关撤得掉。
    public enum Spread: Sendable { case on, partly, off }
    public var spread: Spread {
        let switchable = hosts.filter { $0.canToggle || $0.linked == true || $0.linked == false && $0.reason != "no_switch" }
        let known = (switchable.isEmpty ? hosts : switchable).compactMap(\.enabled)
        if !known.contains(true) { return .off }
        return known.contains(false) ? .partly : .on
    }

    /// 已安装、但这里切换不了的宿主；其余宿主照常切换。
    public var unavailableHosts: [String] {
        hosts.filter { $0.installed == true && !$0.canToggle }.map(\.host)
    }

    /// 至少一个已安装宿主的原生条目与登记连接一致。
    public var hasMatchedHost: Bool {
        hosts.contains { $0.installed == true && $0.managedMatch == true }
    }
}

public struct SkillUse: Decodable, Sendable, Equatable {
    public let at: Double
    public let count: Int
    public let host: String?
}

public struct NativeResourceInventory: Decodable, Sendable {
    public let items: [NativeResource]
    /// 从什么时候开始有 Skill 使用记录；还没有记录 = nil。
    public var usedSince: Double? = nil
    /// 按资源种类：在用的项目，和能为它单独停用的工具。
    public var projects: [String: [ResourcePlace]]? = nil
    public var installedHosts: [String]? = nil

    /// 装着、但在哪个项目里都不能单独停用的工具。
    public func globalOnlyHosts(ofKind kind: String) -> [String] {
        let able = Set((projects?[kind] ?? []).flatMap { $0.hosts ?? [] })
        return (installedHosts ?? []).filter { !able.contains($0) }
    }

    public func items(ofKind kind: String) -> [NativeResource] {
        items.filter { $0.kind == kind }
    }
}

/// 一封仍有效的、说会话出事的提醒说的事：是哪个会话，它自己哪些 Work 没做完，哪些在等它审核（审核不能暂停）。
public struct StopAlert: Sendable, Equatable {
    public let session: String
    public let works: [String]
    public let reviews: [String]
    public init(session: String, works: [String], reviews: [String] = []) { self.session = session; self.works = works; self.reviews = reviews }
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
    /// Core 现算的“这封说会话出事的提醒还有效”：出事的会话和它没做完的 Work。只有它不为 nil 才出现“让它继续 / 暂停”。
    public let stopped: StopAlert?
    /// 邮局这封信说的是哪件 Work，和它叫什么。
    public let work: String?
    public let workObjective: String?
    /// 这一箱看到的正文版本；修订会递增。展开正文用它做身份，刷新不改则不重读。
    public let contentVersion: Int

    public init(id: String, from: String, subject: String, createdAt: String, state: String,
                letterClass: String, needsReply: Bool, accepted: Bool?, terminal: Bool?,
                system: Bool, systemKind: String?, deliveryUnresolved: Bool? = nil,
                deliveryTakeover: Bool? = nil, stopped: StopAlert? = nil, work: String? = nil, workObjective: String? = nil, contentVersion: Int = 1) {
        self.id = id; self.from = from; self.subject = subject; self.createdAt = createdAt
        self.state = state; self.letterClass = letterClass; self.needsReply = needsReply
        self.accepted = accepted; self.terminal = terminal; self.system = system
        self.systemKind = systemKind; self.deliveryUnresolved = deliveryUnresolved
        self.deliveryTakeover = deliveryTakeover; self.stopped = stopped; self.work = work; self.workObjective = workObjective; self.contentVersion = contentVersion
    }

    /// 申请类的系统信只在"待批权限"里处理，信件列表不重复显示。批准 / 拒绝的回执照常留在信件页。
    public var isRequestNotice: Bool { ["request.pending", "request.to_user"].contains(systemKind) }
    /// 交付还等着这一箱的人通过或退回。
    public var awaitsReview: Bool { systemKind == "work.review_requested" && terminal == false }
    /// 审过、撤回或取消了：信上写着“待审核”，其实已经不用管。
    public var reviewSettled: Bool { systemKind == "work.review_requested" && terminal == true }
}

extension Inbox {
    /// 在等老板的信：不含独立列在审批页的组织申请。
    public var waiting: Int { waitingCount ?? letters.filter { $0.needsReply && !$0.isRequestNotice || $0.awaitsReview }.count }
    public var waitingIsExact: Bool { waitingCount != nil || complete }

}

/// 项目明细（`office.lookup` 带 project_ref）。岗位与参与人读不全就留空，不猜。
public struct Party: Sendable, Equatable, Identifiable {
    public let to: String
    public let holder: String?
    public let roles: [String]
    /// 只认后端明确返回的空岗位；没返回 holder 不等于空缺。
    public internal(set) var isVacant = false
    /// 真在动的；在等的另数，和 Work 上写的“进行中”“等待中”一致。
    public internal(set) var activeWorkCount: Int? = nil
    public internal(set) var waitingWorkCount: Int? = nil
    public internal(set) var submittedWorkCount: Int? = nil
    /// 空缺岗位没有会话，待投递数由项目明细给出。
    public internal(set) var deliveryPending: Int? = nil
    public var id: String { to + "/" + roles.joined(separator: ",") }
}

/// 项目文档名单上的一份：以后的活要照着做的文件。邮局只记名字、说明和位置。
public struct ProjectDocument: Sendable, Equatable, Identifiable {
    public let name: String
    /// 它管什么；用户从 App 加的可以先空着。
    public let about: String?
    public let file: String
    /// 文件已经不在原处。
    public let missing: Bool
    /// 谁加的（在名单上）或谁移出的（已移出），和时间。
    public let by: String
    public let at: String
    /// 是上级项目的文档时，写明哪个项目。
    public internal(set) var project: String? = nil
    public var id: String { name }

    public init(name: String, about: String? = nil, file: String, missing: Bool = false, by: String = "", at: String = "") {
        (self.name, self.about, self.file, self.missing, self.by, self.at) = (name, about, file, missing, by, at)
    }

    static func rows(_ raw: Any?, _ what: String) -> [ProjectDocument] {
        (raw as? [[String: Any]] ?? []).compactMap { row in
            guard let name = row["name"] as? String, let file = row["file"] as? String else { return nil }
            var doc = ProjectDocument(name: name, about: row["about"] as? String, file: file, missing: row["missing"] as? Bool ?? false,
                                      by: row[what + "_by"] as? String ?? "", at: row[what + "_at"] as? String ?? "")
            doc.project = row["project_ref"] as? String
            return doc
        }
    }
}

/// 项目登记的一个文件夹。`ref` 是邮局里的名字。
public struct ProjectFolder: Sendable, Equatable, Identifiable {
    public let ref: String
    public let path: String
    /// 文件夹已经不在了。
    public let missing: Bool
    /// 别的项目也在用。
    public let shared: Bool
    public var id: String { ref }

    public init(ref: String, path: String, missing: Bool = false, shared: Bool = false) {
        (self.ref, self.path, self.missing, self.shared) = (ref, path, missing, shared)
    }
}

public struct ProjectDetail: Sendable, Equatable, Identifiable {
    public let ref: String
    public let name: String
    public let managers: [Party]
    public let positions: [Party]
    public let participants: [Party]
    public internal(set) var activeWorkCount: Int? = nil
    public internal(set) var waitingWorkCount: Int? = nil
    public internal(set) var submittedWorkCount: Int? = nil
    public internal(set) var isPrivate = false
    public internal(set) var workVisibility: WorkVisibility = .full
    /// 只有老板读得到；没返回 = nil。
    public internal(set) var folders: [ProjectFolder]? = nil
    /// 项目文档，和最近移出的。邮局版本旧、没返回 = nil。
    public internal(set) var documents: [ProjectDocument]? = nil
    public internal(set) var removedDocuments: [ProjectDocument] = []
    /// 上级项目的文档，在这里也算数。
    public internal(set) var documentsAbove: [ProjectDocument] = []
    /// 上级项目。
    public internal(set) var parentRef: String? = nil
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

    public var ended: Bool { self == .done || self == .cancelled }
}

public struct WorkRow: Sendable, Equatable, Identifiable {
    public let ref: String
    public let projectRef: String
    public let objective: String
    public let state: WorkState
    public let assignee: String
    public internal(set) var temporaryWorker = false
    /// 临时工这会儿正在做它。后台的状态还是已计划，交了才算这一轮做完。
    public internal(set) var running = false
    public let reviewer: String
    public internal(set) var waiting: Bool
    public let version: Int
    public internal(set) var summary: WorkSummary? = nil
    public internal(set) var recurrence: WorkRecurrence? = nil
    public internal(set) var scope: [String] = []
    /// 搜索结果里：它属于哪件大 Work。
    public internal(set) var parent: String? = nil
    /// 做过不止一轮的才有：现在是第几轮。
    public internal(set) var round: Int? = nil
    /// 做完以后又加的小 Work，还有几件没结束。
    public internal(set) var openSteps = 0
    /// 交给了子项目的：它在那边拆成几件、做完几件。
    public internal(set) var stepsTotal = 0, stepsDone = 0
    public var id: String { ref }
    /// 编号前半截就是它记在哪个项目。
    public static func project(of ref: String) -> String { String(ref.prefix { $0 != "/" }) }
    /// 画在编号框里的状态：有人在做就是进行中。
    public var shown: WorkState { running ? .active : state }
    /// 全 App 只用这一个说法：在等，就不写“进行中”；会重复的，写哪一轮出了事，或下一轮几点开始。
    public var stateName: String {
        if let trouble { return trouble.name }
        if waiting { return tr("等待中", "Waiting") }
        guard shown == .planned, let recurrence else { return shown.displayName }
        if recurrence.paused { return recurrence.nextDay.map { tr("停到 \($0)", "Paused to \($0)") } ?? tr("已暂停", "Paused") }
        return recurrence.nextText.map { tr("下一轮 \($0)", "Next \($0)") } ?? state.displayName
    }
    /// 做完以后又加了小 Work 的，说还剩几件。
    public var stepsLeft: String? { openSteps == 0 ? nil : tr("剩 \(openSteps) 件小 Work", "\(openSteps) small left") }
    /// 交给了子项目的，说那边做到哪了。
    public var stepsInside: String? { stepsTotal == 0 ? nil : tr("\(stepsTotal) 件做完 \(stepsDone)", "\(stepsDone) of \(stepsTotal) done") }
    /// 会重复的，交过一轮之后要的是「不要这一轮」或「不再重复」，不是取消。
    public var canCallOff: Bool { recurrence == nil || round == nil }
    /// 要人管的那一处；停下来之后不再催。
    public var trouble: WorkRecurrence.Trouble? { waiting || state == .planned && recurrence?.paused == true || retrying ? nil : recurrence?.trouble }
    /// 没做成的那轮，临时工正在重做。
    public var retrying: Bool { running && recurrence?.trouble?.kind == "failed" }
}

public extension WorkRow {
    /// 图上别的项目的那件：只知道编号和内容，状态的位置写它在哪个项目。
    init(elsewhere ref: String, objective: String, project: String) {
        self.init(ref: ref, projectRef: Self.project(of: ref), objective: objective, state: .other(project), assignee: "", reviewer: "", waiting: false, version: 0)
    }
}

public struct WorkSummary: Sendable, Equatable {
    public let relations: [WorkRelation]?
    public let reversed: [WorkRelation]?
    public let relationsComplete: Bool
    public let reversedComplete: Bool
    public let reviewCount: Int?
    public let usage: WorkUsageCard?
}

public struct WorkList: Sendable, Equatable {
    public let total: Int
    public let hasMore: Bool
    public let items: [WorkRow]
    public let nextCursor: String?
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
    /// 审核人通过这一份时写的话。
    public let review: String
}


/// 承办人写下的等待。
public struct WorkWait: Sendable, Equatable {
    public let on: String
    public let reason: String
}

public struct WorkDetail: Sendable, Equatable {
    public let row: WorkRow
    /// 承办人自己写的：在等什么，为什么。
    public let waitsFor: WorkWait?
    /// 在等的别的 Work。大 Work 还有：它下面的小 Work 最后卡在哪几件，`objective` 写那件在等什么。
    public let waits: [WorkRelation]
    public let acceptance: String
    public let createdAt: String
    public let current: SubmissionSummary?
    public let final: SubmissionSummary?
    public let latestFeedback: String?
    public var canCancel: Bool { row.version > 0 && availableActions?.contains("update:cancel") == true }
    /// 后端 work.get 的 available_actions（对当前身份）。nil = 没报（未知），不是"没有动作"。
    public let availableActions: [String]?
    public let assistantStatus: String?
    public let assistantReason: String?
    public let assistantReport: String?
    public let assistantHost: String?
    public let assistantModel: String?
    public let collaboration: [WorkRow]?
    /// 这件 Work 指向谁（work.get 的 relations[]）。nil = 后端没给（未知）；[] = 没有。
    public let relations: [WorkRelation]?
    /// 谁指向我（work.get 的 relations.reversed：归属父 / 下游 / 修正者）。target = 对端那件 Work。nil = 没给（未知）。
    public let reversed: [WorkRelation]?
    public let relationsComplete: Bool
    public let reversedComplete: Bool
    /// 已作出的审核轮次数。nil = 没给（未知），不是 0 轮。
    public let reviewCount: Int?
    /// 用量卡。nil = 后端没给（未知）。
    public let usage: WorkUsageCard?
    /// 它下面每件小 Work 各自的用量卡。
    public var smallUsage: [WorkUsageCard] = []
    /// 做过不止一轮的才有：这一轮要做什么、每一轮各是怎么回事。
    public var roundTask = ""
    public var rounds: [WorkRound] = []

    /// 审核入口只在这时出现：后端对当前身份说 available_actions 含 review、Work 在待审、且有当前提交。
    public var reviewable: SubmissionSummary? {
        availableActions?.contains("review") == true && row.state.canReview ? current : nil
    }
}

/// 一件 Work 的一轮：要做什么、交了什么、用了多少。没交就取消的没有 `sub`。
public struct WorkRound: Sendable, Equatable, Identifiable {
    public let number: Int
    public let ask: String
    public let sub: String?
    public let note: String
    public let files: [SubmissionFile]
    public let cancelled: Bool
    public let usage: WorkUsageCard?
    public var id: Int { number }

    init?(_ raw: [String: Any]) {
        guard let number = raw["round"] as? Int else { return nil }
        self.number = number
        ask = raw["ask"] as? String ?? ""
        sub = raw["sub_ref"] as? String
        note = raw["note"] as? String ?? ""
        files = OfficeReads.files(raw["files"])
        cancelled = raw["cancelled"] as? Bool ?? false
        usage = (raw["usage"] as? [String: Any]).flatMap(WorkUsageCard.parse)
    }
}

/// 和别的 Work 的关系：`kind` ∈ based_on / waits_for / related / belongs_to（后端原样）。
public struct WorkRelation: Sendable, Equatable, Hashable {
    public let target: String
    public let kind: String
    public var note = ""
    /// 后端说还在等。只对没结束的 Work 给。
    public var pending = false
    public var objective = ""
    /// 两件大 Work 之间有几处用到（它自己写的，或下面的小 Work 写的）。
    public var links = 1

    public init(target: String, kind: String, note: String = "", pending: Bool = false, objective: String = "", links: Int = 1) {
        (self.target, self.kind, self.note, self.pending, self.objective, self.links) = (target, kind, note, pending, objective, links)
    }

    public var forwardLabel: String {
        switch kind {
        case "waits_for": tr("等待", "Waiting for")
        case "belongs_to": tr("属于", "Belongs to")
        case "based_on": tr("来源", "Source")
        case "related": tr("相关", "Related")
        default: kind
        }
    }

    public var reverseLabel: String {
        switch kind {
        case "waits_for": tr("被等待", "Awaited by")
        case "belongs_to": tr("包含", "Includes")
        case "based_on": tr("后续", "Follow-up")
        case "related": tr("相关", "Related")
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

/// 岗位经验里的一条。`use` 是它在什么时候给出来。
public struct KnowledgeEntry: Sendable, Identifiable, Equatable {
    public enum Use: String, CaseIterable, Sendable { case general, plan, execute, review }
    public let id: String
    public let use: Use
    public let text: String
    /// 只在这些项目里给；路径说明它管哪里。
    public let when: [String]
    public let updatedAt: String
    /// 上次给出来的时间；没有就是还没给过。
    public let givenAt: String?

    public init?(_ row: [String: Any]) {
        guard let id = row["id"] as? String, let use = (row["use_for"] as? String).flatMap(Use.init), let text = row["text"] as? String else { return nil }
        (self.id, self.use, self.text) = (id, use, text)
        when = row["when"] as? [String] ?? []
        updatedAt = row["updated_at"] as? String ?? ""
        givenAt = row["given_at"] as? String
    }
}

public struct LetterPage: Sendable {
    public let text: String
    /// 写信的人要对方做什么；没写就是空。
    public let need: String
    public let digest: String
    public let nextCursor: Int?
}

public struct OfficeReads: Sendable {
    let socket: OfficeSocket
    public init(socket: OfficeSocket = OfficeSocket()) { self.socket = socket }

    /// 全机清单；哪个项目有不同，写在那一行上。
    public func nativeResources() -> Outcome<NativeResourceInventory> {
        call(.resourceInventory, ["describe": true], parse: Self.decoded)
    }

    /// 会话登记给大家用的工具，连同能选的维护人和项目。
    public func sharedTools() -> Outcome<SharedToolList> { call(.sharedTools, parse: Self.decoded) }

    private static func decoded<T: Decodable>(_ result: [String: Any]) -> T? {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let data = try? JSONSerialization.data(withJSONObject: result) else { return nil }
        return try? decoder.decode(T.self, from: data)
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
                                 locale: r["locale"] as? String, workspaces: workspaces, backup: OfficeBackup.parse(r["backup"]))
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
                                     activeWorkCount: Self.moving(p), waitingWorkCount: p["waiting_work_count"] as? Int,
                                     submittedWorkCount: p["submitted_work_count"] as? Int,
                                     isPrivate: isPrivate, workVisibility: visibility ?? (isPrivate ? .limited : .full),
                                     folders: (p["workspaces"] as? [[String: Any]])?.compactMap { row in
                                         guard let ref = row["ref"] as? String, let path = row["path"] as? String else { return nil }
                                         return ProjectFolder(ref: ref, path: path, missing: row["missing"] as? Bool ?? false,
                                                              shared: row["shared"] as? Bool ?? false)
                                     },
                                     documents: p["documents"].map { ProjectDocument.rows($0, "added") },
                                     removedDocuments: ProjectDocument.rows(p["documents_removed"], "removed"),
                                     documentsAbove: ProjectDocument.rows(p["documents_above"], "added"), parentRef: p["parent_project_ref"] as? String)
            }
            return projects.count == rows.count ? projects : nil
        }
    }

    /// 后端的 `active_work_count` 连在等的一起数。
    private static func moving(_ row: [String: Any]) -> Int? {
        (row["active_work_count"] as? Int).map { $0 - (row["waiting_work_count"] as? Int ?? 0) }
    }

    static func parties(_ raw: Any?) -> [Party] {
        (raw as? [[String: Any]] ?? []).map { p in
            Party(to: p["to"] as? String ?? "",
                  holder: p["holder"] as? String, roles: p["roles"] as? [String] ?? [],
                  isVacant: p["kind"] as? String == "position" && p["holder"] is NSNull,
                  activeWorkCount: moving(p), waitingWorkCount: p["waiting_work_count"] as? Int,
                  submittedWorkCount: p["submitted_work_count"] as? Int,
                  deliveryPending: p["delivery_pending"] as? Int)
        }
    }

    /// 老板可读的全部 Work（role=all），一页 200；还有更多时 `hasMore` 为真，不装作读全了。
    public func workList(role: String = "all", projectRef: String? = nil, state: String? = nil, cursor: String? = nil, limit: Int = 200, reviewable: Bool? = nil, summary: Bool = false, topLevel: Bool = false, currentOnly: Bool = false, endedOnly: Bool = false, assignee: String? = nil, query: String? = nil) -> Outcome<WorkList> {
        var params: [String: Any] = ["role": role, "limit": limit]
        if currentOnly { params["state"] = ["Planned", "Active", "Submitted"] }
        else if endedOnly { params["state"] = ["Done", "Cancelled"] }
        else { params["state"] = state }
        params["assignee"] = assignee
        params["query"] = query
        params["with_waits"] = true
        params["project_ref"] = projectRef
        params["cursor"] = cursor
        params["reviewable"] = reviewable
        if summary { params["summary"] = true }
        if topLevel { params["top_level"] = true }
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
                        reviewCount: summary["review_count"] as? Int,
                        usage: (summary["usage"] as? [String: Any]).flatMap(WorkUsageCard.parse))
                }
                return row
            }
            guard items.count == rows.count else { return nil }
            let more = r["has_more"] as? Bool ?? false
            let next = r["next_cursor"] as? String
            guard !more || (next != nil && next != cursor) else { return nil }
            return WorkList(total: r["total"] as? Int ?? items.count, hasMore: more, items: items, nextCursor: next)
        }
    }

    /// 一个游标失效时只重读一次首页，把实际读取的游标交还给调用方。
    public func projectWorkPage(projectRef: String, cursor: String?) -> (cursor: String?, result: Outcome<WorkList>) {
        func read(_ cursor: String?) -> Outcome<WorkList> { workList(projectRef: projectRef, cursor: cursor) }
        let page = read(cursor)
        if cursor != nil, case .refused("invalid_request", _, "cursor") = page {
            return (nil, read(nil))
        }
        return (cursor, page)
    }

    /// 一个项目的全部主线，一页接一页读完。读到一半名单变了，游标会失效，就从头再读一次。
    public func mainWork(projectRef: String, currentOnly: Bool) -> Outcome<WorkList> {
        func all() -> Outcome<WorkList> {
            var items: [WorkRow] = [], seen = Set<String>(), cursor: String?
            while true {
                let page = workList(projectRef: projectRef, cursor: cursor, summary: true, topLevel: true, currentOnly: currentOnly)
                guard case .ok(let list) = page else { return page }
                items += list.items.filter { seen.insert($0.ref).inserted }
                guard let next = list.nextCursor else {
                    return .ok(WorkList(total: items.count, hasMore: false, items: items, nextCursor: nil))
                }
                cursor = next
            }
        }
        let read = all()
        if case .refused("invalid_request", _, "cursor") = read { return all() }
        return read
    }

    /// 按编号或目标里的字找一个项目的 Work，大小都找，新的在前，一页 20 条。游标失效就从第一页重读。
    public func findWork(_ query: String, projectRef: String, cursor: String? = nil) -> Outcome<WorkList> {
        let page = workList(projectRef: projectRef, cursor: cursor, limit: 20, query: query)
        if cursor != nil, case .refused("invalid_request", _, "cursor") = page { return findWork(query, projectRef: projectRef) }
        return page
    }

    /// 一个地址承办的 Work：没做完的一次读全，新建的在前；已结束的一页 20 条，刚结束的在前。游标失效就从第一页重读。
    public func assignedWork(_ address: String, ended: Bool, cursor: String? = nil) -> Outcome<WorkList> {
        let page = workList(cursor: cursor, limit: ended ? 20 : 200, currentOnly: !ended, endedOnly: ended, assignee: address)
        if cursor != nil, case .refused("invalid_request", _, "cursor") = page { return assignedWork(address, ended: ended) }
        return page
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
            guard var row = Self.workRow(r) else { return nil }
            let wait = r["waiting"] as? [String: Any]
            let waits = (Self.relations(r["relations"]) ?? []).filter { $0.kind == "waits_for" && $0.pending }
                + (r["small_waits"] as? [[String: Any]] ?? []).compactMap { small in
                    (small["work"] as? String).map { WorkRelation(target: $0, kind: "belongs_to", objective: small["on"] as? String ?? "") }
                }
            if row.state == .active, !waits.isEmpty { row.waiting = true }
            let history = r["history"] as? [String: Any]
            let summary = r["summary"] as? [String: Any]
            let collaboration = (r["collaboration"] as? [[String: Any]])?.compactMap(Self.workRow)
            if row.state.ended { row.openSteps = (collaboration ?? []).filter { !$0.state.ended }.count }
            return WorkDetail(row: row, waitsFor: wait.map { WorkWait(on: $0["on"] as? String ?? $0["raw"] as? String ?? "", reason: $0["reason"] as? String ?? "") }, waits: waits,
                              acceptance: r["acceptance"] as? String ?? "",
                              createdAt: r["created_at"] as? String ?? "",
                              current: Self.submission(r["current_submission"]), final: Self.submission(r["final_submission"]),
                              latestFeedback: (r["latest_feedback"] as? [String: Any])?["reason"] as? String,
                              availableActions: r["available_actions"] as? [String],
                              assistantStatus: (r["one_shot"] as? [String: Any])?["status"] as? String,
                              assistantReason: (r["one_shot"] as? [String: Any])?["reason"] as? String,
                              assistantReport: (r["one_shot"] as? [String: Any])?["report"] as? String,
                              assistantHost: (r["one_shot"] as? [String: Any])?["host"] as? String,
                              assistantModel: (r["one_shot"] as? [String: Any]).map { run in
                                  ["model", "effort"].compactMap { run[$0] as? String }.filter { !$0.isEmpty }.joined(separator: " ")
                              },
                              collaboration: collaboration,
                              relations: Self.relations(r["relations"]), reversed: Self.relations(r["relations"], "reversed"),
                              relationsComplete: ((r["relations"] as? [String: Any])?["relations_complete"] as? Bool)
                                  ?? (Self.relations(r["relations"]) != nil),
                              reversedComplete: ((r["relations"] as? [String: Any])?["reversed_complete"] as? Bool)
                                  ?? (Self.relations(r["relations"], "reversed") != nil),
                              reviewCount: summary?["review_count"] as? Int ?? (history?["reviews"] as? [String: Any])?["count"] as? Int,
                              usage: ((summary ?? history)?["usage"] as? [String: Any]).flatMap(WorkUsageCard.parse),
                              smallUsage: (r["collaboration"] as? [[String: Any]] ?? []).compactMap { ($0["usage"] as? [String: Any]).flatMap(WorkUsageCard.parse) },
                              roundTask: r["round_task"] as? String ?? "",
                              rounds: ((summary ?? history)?["rounds"] as? [[String: Any]] ?? []).compactMap(WorkRound.init))
        }
    }

    /// work.get 的 relations 是 `{relations:[{work,relation,note}], reversed:[{work,relation}]}`；
    /// `key` 选一向："relations" = 我指向谁，"reversed" = 谁指向我。一行读不懂 = 整向未知。
    static func relations(_ raw: Any?, _ key: String = "relations") -> [WorkRelation]? {
        guard let o = raw as? [String: Any], let rows = o[key] as? [[String: Any]] else { return nil }
        let out = rows.compactMap { r -> WorkRelation? in
            guard let t = r["work"] as? String, let k = r["relation"] as? String else { return nil }
            return WorkRelation(target: t, kind: k, note: r["note"] as? String ?? "",
                                pending: r["dependency_pending"] as? Bool ?? false,
                                objective: r["objective"] as? String ?? "", links: r["links"] as? Int ?? 1)
        }
        return out.count == rows.count ? out : nil
    }

    static func workRow(_ w: [String: Any]) -> WorkRow? {
        guard let ref = w["work_ref"] as? String, let state = w["state"] as? String else { return nil }
        return WorkRow(ref: ref, projectRef: w["project_ref"] as? String ?? WorkRow.project(of: ref), objective: w["objective"] as? String ?? "",
                       state: WorkState(state), assignee: w["assignee"] as? String ?? "", temporaryWorker: w["temporary_worker"] as? Bool == true || w["one_shot"] != nil,
                       running: w["running"] as? Bool == true || (w["one_shot"] as? [String: Any])?["status"] as? String == "running",
                       reviewer: w["reviewer"] as? String ?? "",
                       waiting: (w["waiting"] as? Bool) ?? (w["waiting"] != nil && !(w["waiting"] is NSNull)),
                       version: w["version"] as? Int ?? 0, recurrence: WorkRecurrence(w["recurrence"]), scope: w["scope"] as? [String] ?? [], parent: w["parent_work_ref"] as? String,
                       round: w["round"] as? Int, openSteps: w["open_steps"] as? Int ?? 0,
                       stepsTotal: w["steps_total"] as? Int ?? 0, stepsDone: w["steps_done"] as? Int ?? 0)
    }

    static func submission(_ raw: Any?) -> SubmissionSummary? {
        guard let s = raw as? [String: Any], let ref = s["sub_ref"] as? String else { return nil }
        return SubmissionSummary(ref: ref, state: s["state"] as? String ?? "", note: s["note"] as? String ?? "",
                                 sourceVersion: s["source_version"] as? String,
                                 createdAt: s["created_at"] as? String ?? "", final: s["final"] as? Bool,
                                 files: files(s["files"]), review: s["review"] as? String ?? "")
    }
    static func files(_ raw: Any?) -> [SubmissionFile] {
        (raw as? [[String: Any]] ?? []).compactMap { f in
            (f["ref"] as? String).map { SubmissionFile(ref: $0, op: f["op"] as? String ?? "write", version: f["exact_version"] as? String) }
        }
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
        if archived { args["archived_only"] = true } else if target == nil { args["without_requests"] = true }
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
                                 stopped: (l["stopped"] as? [String: Any]).flatMap { s in
                                     (s["session"] as? String).map { StopAlert(session: $0, works: s["works"] as? [String] ?? [], reviews: s["reviews"] as? [String] ?? []) }
                                 },
                                 work: l["work_ref"] as? String, workObjective: l["work_objective"] as? String,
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
            let need = letter["need"] as? String ?? ""
            guard let page = letter["body_page"] else { return LetterPage(text: text, need: need, digest: digest, nextCursor: nil) }
            guard let paging = page as? [String: Any], let more = paging["has_more"] as? Bool else { return nil }
            let next = paging["cursor"] as? Int
            if more, !(next.map { $0 > (cursor ?? 1) } ?? false) { return nil }
            return LetterPage(text: text, need: need, digest: digest, nextCursor: more ? next : nil)
        }
    }

    public func positionProfile(_ position: String) -> Outcome<PositionProfile> {
        call(.position, ["position": position]) { r in
            guard let duties = r["duties"] as? [String], let editable = r["can_edit"] as? Bool else { return nil }
            return PositionProfile(duties: duties, reportsTo: r["reports_to"] as? String, canEdit: editable)
        }
    }

    public func positionKnowledge(_ position: String) -> Outcome<[KnowledgeEntry]> {
        call(.knowledge, ["position": position]) { r in
            guard let rows = r["entries"] as? [[String: Any]] else { return nil }
            let entries = rows.compactMap(KnowledgeEntry.init)
            return entries.count == rows.count ? entries : nil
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
                return .unknown(detail: officeMessage(frame) ?? tr("邮局报告结果未知", "Office reports the result as unknown"))
            }
            guard !code.isEmpty else { return .unknown(detail: tr("答复状态无法识别", "Unrecognised reply status")) }
            let field = (frame["detail"] as? [String: Any])?["field"] as? String
            return .refused(code: code, message: officeMessage(frame) ?? "", field: field)
        }
    }
}
