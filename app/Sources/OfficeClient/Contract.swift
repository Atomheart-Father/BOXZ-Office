import Foundation

/// 一条待批申请。
public struct PendingRequest: Sendable, Equatable, Identifiable {
    /// 要批的一项内容，后台按当前语言写好；`code` 是命令、网址这类原样内容。
    public struct Fact: Sendable, Equatable { public let label: String, value: String, code: Bool }
    public let ref: String
    public let version: Int
    public let state: String
    public let kind: String
    public let applicant: String
    public let target: String?
    public let position: String?
    public let reason: String
    public let details: [String]
    public let facts: [Fact]
    public let cancelWork: Bool?
    /// 换上级或新建项目时，放到哪个项目下面；nil = 最外层。
    public internal(set) var parentProject: String? = nil
    public let paramsText: String
    public let body: String?
    public let createdAt: String?
    /// 老板现在能批的项；空 = 这条老板批不了，只读。
    public let bossCanApprove: Bool
    public var id: String { ref }

    /// 缺关键字段（编号 / 版本 / 状态 / 种类 / 申请人）= 读不懂，整条丢给调用方判"未知"，不猜默认值。
    public static func parse(_ r: [String: Any]) -> PendingRequest? {
        guard let ref = r["request_ref"] as? String, let version = r["version"] as? Int,
              let state = r["state"] as? String, let kind = r["kind"] as? String,
              let applicant = r["applicant"] as? String,
              let canDecide = r["can_decide"] as? Bool else { return nil }
        let params = r["params"] as? [String: Any] ?? [:]
        let summaryParams = params.filter { $0.key != "body" }
        let create = params["create"] as? [String: [String: Any]]
        let proposed = create?["position"]
        let newProject = create?["project"].map { [tr("新建项目 ", "New project ") + ($0["name"] as? String ?? "")] } ?? []
        let management = kind == "manager" || proposed?["manager"] as? Bool == true
            ? [params["manager"] as? Bool == false ? tr("不再管理项目", "Stops managing its project") : tr("管理项目", "Manages its project")]
            : []
        let workspaceFields = kind == "workspace"
            ? [params["remove"] as? Bool == true ? tr("移除项目文件夹", "Remove project folder") : nil,
               params["path"] as? String, params["project_ref"] as? String].compactMap { $0 }
            : []
        let projectAction = kind == "project_archive"
            ? [params["archived"] as? Bool == false ? tr("恢复项目", "Restore project") : tr("归档项目", "Archive project")]
            : []
        let details = [params["name"], params["action"], proposed?["name"], proposed?["project_ref"]]
            .compactMap { $0 as? String } + newProject + workspaceFields + projectAction + management + (params["letter_ids"] as? [String] ?? [])
        let facts = (r["facts"] as? [[String: Any]] ?? []).compactMap { fact -> Fact? in
            guard let label = fact["label"] as? String, let value = fact["value"] as? String else { return nil }
            return Fact(label: label, value: value, code: fact["code"] as? Bool ?? false)
        }
        let paramsText = summaryParams.isEmpty || !facts.isEmpty ? "" : ((try? JSONSerialization.data(withJSONObject: summaryParams, options: [.prettyPrinted, .sortedKeys, .fragmentsAllowed])).flatMap { String(data: $0, encoding: .utf8) } ?? "")
        return PendingRequest(ref: ref, version: version, state: state, kind: kind, applicant: applicant,
                              target: r["target"] as? String, position: r["position"] as? String, reason: r["reason"] as? String ?? "",
                              details: details, facts: facts, cancelWork: kind == "retire" ? (params["cancel_work"] as? Bool ?? false) : nil,
                              parentProject: params["parent_project_ref"] as? String ?? create?["project"]?["parent_project_ref"] as? String, paramsText: paramsText, body: params["body"] as? String, createdAt: r["created_at"] as? String,
                              bossCanApprove: canDecide)
    }
}

public struct RequestPage: Sendable, Equatable {
    public let items: [PendingRequest]
    public let nextCursor: String?
    /// 有下一页 = 读到的只是一部分，"共几条"只是下限。
    public var complete: Bool { nextCursor == nil }

    public static func parse(_ r: [String: Any]) -> RequestPage? {
        guard let rows = r["requests"] as? [[String: Any]] else { return nil }
        let items = rows.compactMap(PendingRequest.parse)
        guard items.count == rows.count else { return nil }
        return RequestPage(items: items, nextCursor: (r["next_cursor"] as? Int).map(String.init))
    }
}

public struct UnresolvedDelivery: Sendable, Equatable {
    public let count: Int
    public let letters: [String]
    public let hasMore: Bool
    static func parse(_ raw: Any?) -> UnresolvedDelivery? {
        guard let r = raw as? [String: Any], let count = r["count"] as? Int,
              let letters = r["letters"] as? [String], let more = r["has_more"] as? Bool else { return nil }
        return UnresolvedDelivery(count: count, letters: letters, hasMore: more)
    }
}

/// 一个活动绑定（release.status 的一项）。"有活动绑定"只表示已绑定，不说明窗口开着。
public struct HostBinding: Sendable, Equatable, Identifiable {
    public let bindingID: String
    public let actor: String
    public let hostSessionRef: String?
    public let harness: String?
    public let position: String?
    public var mailbox: String { position ?? actor }
    public let deliveryPending: Int?
    public var deliveryAutomatic: Int? = nil
    public var deliveryInFlight: Int? = nil
    public var deliveryUnresolved: UnresolvedDelivery? = nil
    public var quotaBlocked = false
    public var paused = false
    /// 用 `office-cli join` 加入的：邮局叫不醒它，它自己来收信。
    public var checksOwnMail = false
    public var generation: Int? = nil
    /// 窗口还开着，但加载的是旧版邮局。
    public var outdated = false
    /// 还开着的那个进程，凭它找到会话在哪个终端标签里。
    public var pid: Int? = nil
    /// 那个进程后来换成了别的会话，终端里已经不是它了。
    public var movedOn = false
    /// 桌面应用给这个会话的地址。
    public var link: String? = nil
    public var id: String { bindingID }
    /// 现在有信也叫不醒它。
    public var mailHeld: Bool { paused || quotaBlocked || checksOwnMail }

    public static func parse(_ r: [String: Any]) -> HostBinding? {
        guard let bid = r["binding_id"] as? String, let actor = r["actor"] as? String else { return nil }
        return HostBinding(bindingID: bid, actor: actor, hostSessionRef: r["host_session_ref"] as? String,
                           harness: r["harness"] as? String, position: r["position"] as? String,
                           deliveryPending: r["delivery_pending"] as? Int,
                           deliveryAutomatic: r["delivery_automatic"] as? Int, deliveryInFlight: r["delivery_in_flight"] as? Int,
                           deliveryUnresolved: UnresolvedDelivery.parse(r["delivery_unresolved"]), quotaBlocked: (r["quota"] as? [String: Any])?["blocked"] as? Bool ?? false,
                           paused: (r["quota"] as? [String: Any])?["paused"] as? Bool ?? false,
                           checksOwnMail: r["checks_own_mail"] as? Bool ?? false, generation: r["generation"] as? Int,
                           outdated: r["outdated"] as? Bool ?? false,
                           pid: r["pid"] as? Int, movedOn: r["moved_on"] as? Bool ?? false, link: r["link"] as? String)
    }
}

public struct HostPage: Sendable, Equatable {
    public let bindings: [HostBinding]
    public var threads: [HostThread] { HostThread.derive(bindings) }
    /// 没任岗位的会话。
    public var unassigned: [HostBinding] { threads.filter(\.positionAddresses.isEmpty).map(\.primary) }

    public static func parse(_ r: [String: Any]) -> HostPage? {
        guard let rows = r["windows"] as? [[String: Any]] else { return nil }
        let items = rows.compactMap(HostBinding.parse)
        guard items.count == rows.count else { return nil }
        return HostPage(bindings: items)
    }

    /// 去掉老板自己的绑定（actor == whoami）：它是人的身份通道，不是 agent 线程，宿主页和未分配里都不出现。
    func excluding(actor: String) -> HostPage { HostPage(bindings: bindings.filter { $0.actor != actor }) }
}

/// R4 usage.read(group_by="binding") 的一组：与 usage_sum 同一形状——`tokens:{in,out,cache}`，缺格 = null = "未知"。
/// 分组键 (binding_id, actor, harness, position)；binding_id 为空 = 来源未知（宿主没上报绑定），不算线程。
public struct ThreadUsage: Sendable, Equatable, Identifiable {
    public let bindingID: String?
    public let actor: String
    public let harness: String?
    public let position: String?
    public let events: Int?
    /// 三个 token 格，复用 Work 用量的 UsageCell。
    public let cell: UsageCell
    public var id: String { (bindingID ?? "unbound") + "|" + actor + "|" + (harness ?? "") + "|" + (position ?? "") }
    /// 只有带 binding_id 的才是线程；没有的是"没有绑定的用量记录"。
    public var isThread: Bool { bindingID != nil }
    /// 所有临时工合成的一行。
    public var isTemporary: Bool { harness == "temporary" }

    public static func parse(_ r: [String: Any]) -> ThreadUsage? {
        guard let actor = r["actor"] as? String else { return nil }
        let t = OfficeReads.tokens(r)
        return ThreadUsage(bindingID: r["binding_id"] as? String, actor: actor, harness: r["harness"] as? String,
                           position: r["position"] as? String, events: r["events"] as? Int,
                           cell: UsageCell(tokensIn: t.i, tokensOut: t.o, tokensCache: t.c))
    }
}

public struct ThreadUsagePage: Sendable, Equatable {
    public let threads: [ThreadUsage]
    public var threadCount: Int { threads.filter(\.isThread).count }
    public static func parse(_ r: [String: Any]) -> ThreadUsagePage? {
        guard let rows = r["groups"] as? [[String: Any]] else { return nil }
        let items = rows.compactMap(ThreadUsage.parse)
        guard items.count == rows.count else { return nil }
        return ThreadUsagePage(threads: items)
    }
}

/// 设置页"管理员审批"：开关的设置值（默认开）+ 当前有没有可审批的管理员。nil = 后端没说 = 未知。
public struct AdminApproval: Sendable, Equatable {
    public let switchOn: Bool?
    public let hasApprover: Bool?
    public let position: String?

    init(switchOn: Bool?, hasApprover: Bool?, position: String? = nil) {
        self.switchOn = switchOn
        self.hasApprover = hasApprover
        self.position = position
    }

    public var switchKey: String {
        guard let switchOn else { return "" }
        return switchOn && hasApprover == true ? "on" : "off"
    }

    public var studioAddress: String? {
        switch switchKey {
        case "on": position.map { "@" + $0 } ?? "@office.admin"
        case "off": "@Boss"
        default: nil
        }
    }
}

public struct OfficeContext: Sendable {
    public let actor: String
    public let adminApproval: AdminApproval?
    public let batchWindowSeconds: Int?
    public let assistantProfile: AssistantProfile?
    public let assistantHosts: [String]
    /// 后端当前语言；旧服务不返回 = nil（保持本机选择）。
    public let locale: String?
    /// 后端可见的工作区逻辑名；旧服务不返回 = nil。
    public let workspaces: [String]?
    /// 旧服务不返回 = nil。
    public let backup: OfficeBackup?
}

/// 邮局自己的备份：上次是什么时候、放在哪，最近一次没成的原因。
public struct OfficeBackup: Equatable, Sendable {
    public let at: Double?
    public let folder: String?
    public let problem: String?

    static func parse(_ raw: Any?) -> Self? {
        (raw as? [String: Any]).map { Self(at: $0["at"] as? Double, folder: $0["folder"] as? String, problem: $0["problem"] as? String) }
    }
}

public struct AssistantProfile: Equatable, Sendable {
    public let host: String
    public let model: String
    /// 思考强度；空 = 用模型自己的默认。
    public let effort: String

    static func parse(_ raw: Any?) -> Self? {
        guard let values = raw as? [String: Any], let host = values["host"] as? String,
              let model = values["model"] as? String else { return nil }
        return Self(host: host, model: model, effort: values["effort"] as? String ?? "")
    }
}

/// 手机上的 Telegram：没开 / 等手机点开始 / 连上了。密钥只往后台送，这里读不到。
public struct TelegramStatus: Equatable, Sendable {
    public let on: Bool
    public let paired: Bool
    /// 连着，但先不收也不发。
    public let paused: Bool
    public let bot: String
    /// 没连上时是带一次性配对码的链接，连上以后是机器人的对话。
    public let link: String
    /// 最近一次连不上的原因；空 = 正常。
    public let error: String

    static func parse(_ r: [String: Any]) -> Self? {
        guard let on = r["on"] as? Bool else { return nil }
        guard on else { return Self(on: false, paired: false, paused: false, bot: "", link: "", error: "") }
        guard let paired = r["paired"] as? Bool, let paused = r["paused"] as? Bool, let bot = r["bot"] as? String, let link = r["link"] as? String else { return nil }
        return Self(on: true, paired: paired, paused: paused, bot: bot, link: link, error: r["error"] as? String ?? "")
    }
}

extension OfficeReads {
    public func telegram() -> Outcome<TelegramStatus> {
        call(.telegram, [:]) { TelegramStatus.parse($0) }
    }

    public func requests(cursor: String? = nil) -> Outcome<RequestPage> {
        var args: [String: Any] = ["limit": 100]
        if let cursor, let offset = Int(cursor) { args["cursor"] = offset }
        return call(.requests, args, parse: RequestPage.parse)
    }
    /// **统一在这里去掉老板自己的绑定**；不知道谁是老板（whoami 没读到）= 整个名单跟着 whoami 的结果，不替它猜。
    public func hosts(boss: Outcome<String>) -> Outcome<HostPage> {
        boss.flatMap { b in call(.hosts, parse: HostPage.parse).map { $0.excluding(actor: b) } }
    }
    public func threadUsage() -> Outcome<ThreadUsagePage> {
        call(.usage, ["group_by": "binding"], parse: ThreadUsagePage.parse)
    }
    /// office.context 向老板返回开关设置值和"当前有没有可审批的管理员"。
    public func adminApproval(context: Outcome<OfficeContext>? = nil) -> Outcome<AdminApproval> {
        (context ?? self.context()).map { $0.adminApproval ?? AdminApproval(switchOn: nil, hasApprover: nil) }
    }
}
