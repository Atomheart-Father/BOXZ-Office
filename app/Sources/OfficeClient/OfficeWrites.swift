import Foundation

/// App 写入走公开 op，并沿用受控 socket。
/// 不碰 host.*、round.* 等内部 op。每个写必须带调用方生成的 act_key（幂等键）；同一件事重试用**同一个** act_key。
public enum RequestDecision: String, Sendable, Codable { case approve, refuse }
public enum ReviewDecision: String, Sendable, Codable { case accept, `return` }

/// 写的结果，比读多一件事：结果未知（要用同一个 act_key 重试）。
public enum WriteOutcome: Sendable, Equatable {
    case done(WriteDone)
    /// 本次尝试被拒；不能据此判断先前未决尝试。`currentVersion` 是后端报告的当前版本。
    case refused(code: String, message: String, reasonCode: String?, currentVersion: Int?)
    /// 没拿到可信答复：这一笔可能已经提交。**不是失败**——用同一个 act_key 再发，账本会给出是否已提交。
    case unknown(detail: String)
    case notConnected(detail: String)
}

public struct WriteDone: Sendable, Equatable {
    public let op: String
    public let state: String?
    public let version: Int?
    /// 后端 result 里认得的几个标量事实（编号、状态…），原样字符串，界面只挑着显示。
    public let facts: [String: String]
    /// `resource.mcp_scan` 的结构化明细；只有四个计数都在时才有值。
    public let scanReport: MCPScanReport?
    /// 部分成功与逐宿主结果；后端未给出时保持空，不猜成功。
    public let partial: Bool
    public let warnings: [String: String]

    public init(op: String, state: String?, version: Int?, facts: [String: String],
                scanReport: MCPScanReport? = nil, partial: Bool = false,
                warnings: [String: String] = [:]) {
        self.op = op
        self.state = state
        self.version = version
        self.facts = facts
        self.scanReport = scanReport
        self.partial = partial
        self.warnings = warnings
    }

    /// 本机 MCP 扫描的四个计数。缺一个就不猜：扫描可能成功，但界面不把缺失当 0。
    public var mcpScanSummary: MCPScanSummary? { scanReport?.summary ?? MCPScanSummary(facts: facts) }
}

/// 扫描定位到的一个原生来源；只保留宿主名和配置路径，不带条目内容。
public struct MCPScanSource: Sendable, Equatable, Hashable, Identifiable {
    public let host: String
    public let source: String
    public var id: String { [host, source].joined(separator: "\u{1f}") }
}

/// 一条冲突定位信息。冲突可能有多个宿主来源，按后端 `sources` 原样列出。
public struct MCPScanItem: Sendable, Equatable, Hashable, Identifiable {
    public let name: String
    public let sources: [MCPScanSource]
    public var id: String {
        [name, sources.map(\.id).joined(separator: "\u{1e}")].joined(separator: "\u{1f}")
    }
}

/// 扫描没有登记的一条，以及后端给的原因代码。
public struct MCPSkippedItem: Sendable, Equatable, Hashable {
    public let name: String
    public let reason: String
}

/// 扫描结果里 App 只消费的字段：四个计数和 UI 实际展示的冲突来源。
public struct MCPScanReport: Sendable, Equatable {
    public let summary: MCPScanSummary
    public let conflicts: [MCPScanItem]
    public let skipped: [MCPSkippedItem]

    public init?(result: [String: Any]) {
        guard let registered = result["registered"] as? Int, registered >= 0,
              let matched = result["matched"] as? Int, matched >= 0,
              let conflictCount = result["conflicts"] as? Int, conflictCount >= 0,
              let skippedCount = result["skipped"] as? Int, skippedCount >= 0 else { return nil }
        summary = MCPScanSummary(registered: registered, matched: matched,
                                 conflicts: conflictCount, skipped: skippedCount)
        self.conflicts = Self.conflictItems(result["conflict_items"])
        skipped = (result["skipped_items"] as? [[String: Any]] ?? []).compactMap { row in
            guard let name = row["name"] as? String, !name.isEmpty, let reason = row["reason"] as? String else { return nil }
            return MCPSkippedItem(name: name, reason: reason)
        }
    }

    /// W18 的冲突明细是 `sources: [{host, source}]`；旧夹具给顶层 host/source 时也认。
    private static func conflictItems(_ raw: Any?) -> [MCPScanItem] {
        guard let rows = raw as? [[String: Any]] else { return [] }
        return rows.compactMap { row in
            let name = row["name"] as? String ?? ""
            var sources = (row["sources"] as? [[String: Any]] ?? []).compactMap { source -> MCPScanSource? in
                let host = source["host"] as? String ?? ""
                let path = source["source"] as? String ?? ""
                return host.isEmpty && path.isEmpty ? nil : MCPScanSource(host: host, source: path)
            }
            if sources.isEmpty {
                let host = row["host"] as? String ?? ""
                let path = row["source"] as? String ?? ""
                if !host.isEmpty || !path.isEmpty {
                    sources = [MCPScanSource(host: host, source: path)]
                }
            }
            guard !name.isEmpty || !sources.isEmpty else { return nil }
            return MCPScanItem(name: name, sources: sources)
        }
    }
}

public struct MCPScanSummary: Sendable, Equatable {
    public let registered: Int
    public let matched: Int
    public let conflicts: Int
    public let skipped: Int

    public init(registered: Int, matched: Int, conflicts: Int, skipped: Int) {
        self.registered = registered
        self.matched = matched
        self.conflicts = conflicts
        self.skipped = skipped
    }

    public init?(facts: [String: String]) {
        func count(_ key: String) -> Int? {
            guard let raw = facts[key], let n = Int(raw), n >= 0 else { return nil }
            return n
        }
        guard let registered = count("registered"), let matched = count("matched"),
              let conflicts = count("conflicts"), let skipped = count("skipped") else { return nil }
        self.init(registered: registered, matched: matched, conflicts: conflicts, skipped: skipped)
    }
}

public struct OfficeWrites: Sendable {
    let socket: OfficeSocket
    public let mode: WriteMode
    /// Resource visibility/scan serially invoke native host CLIs and legitimately exceed the
    /// 8s read timeout. Tests can inject a small value instead of waiting a real minute.
    public let resourceTimeout: TimeInterval

    public init(socket: OfficeSocket = OfficeSocket(), mode: WriteMode? = nil,
                resourceTimeout: TimeInterval? = nil) {
        self.socket = socket
        self.mode = mode ?? WriteGate.mode(home: socket.home)
        self.resourceTimeout = resourceTimeout ?? (socket.timeout == 8 ? 60 : socket.timeout)
    }

    /// 批 / 拒申请。`expectedVersion` 必带：别人先动过就拿到版本冲突，不会盖掉。
    public func decide(requestRef: String, decision: RequestDecision, reason: String, expectedVersion: Int,
                       actKey: String) -> WriteOutcome {
        send("request.decide", ["request_ref": requestRef, "decision": decision.rawValue, "reason": reason,
                                "expected_version": expectedVersion, "act_key": actKey])
    }

    public func adminApproval(enabled: Bool, actKey: String) -> WriteOutcome {
        send("request.admin_set", ["enabled": enabled, "act_key": actKey])
    }

    public func setBatchWindow(seconds: Int, expected: Int, actKey: String) -> WriteOutcome {
        send("delivery.batch_window.set", ["seconds": seconds, "expected_seconds": expected, "act_key": actKey])
    }

    public func setNativeResource(_ id: String, host: String, enabled: Bool, expected: Bool,
                                  project: String?, workspace: String?, actKey: String) -> WriteOutcome {
        var args: [String: Any] = ["resource_id": id, "host": host, "enabled": enabled,
                                   "expected_enabled": expected, "act_key": actKey]
        args["project_ref"] = project
        args["workspace_ref"] = workspace
        return send("resource.visibility", args, timeout: resourceTimeout)
    }

    public func setSharedTool(_ name: String, _ change: SharedToolChange, actKey: String) -> WriteOutcome {
        var args: [String: Any] = ["name": name, "act_key": actKey]
        switch change {
        case .enabled(let on, let project): args["enabled"] = on; args["project_ref"] = project
        case .maintainer(let who): args["maintainer"] = who ?? ""
        case .service(let running): args["running"] = running
        case .remove: args["remove"] = true
        }
        return send("shared_tool.set", args, timeout: resourceTimeout)
    }

    /// 写后端面板语言，供所有宿主和工具文案动态读取。
    public func setLocale(_ locale: String, actKey: String) -> WriteOutcome {
        send("office.locale.set", ["locale": locale, "act_key": actKey])
    }

    /// 登记、改换或移除项目的一个文件夹；nil 的字段不发，避免把“未给”写成空值。
    public func setWorkspace(ref: String, path: String?, projectRef: String?, reason: String,
                             expectedPath: String? = nil, remove: Bool = false, actKey: String) -> WriteOutcome {
        var p: [String: Any] = ["kind": "workspace", "target": ref, "reason": reason, "act_key": actKey]
        var fields: [String: Any] = [:]
        if let path, !path.isEmpty { fields["path"] = path }
        if let projectRef, !projectRef.isEmpty { fields["project_ref"] = projectRef }
        if let expectedPath, !expectedPath.isEmpty { fields["expected_path"] = expectedPath }
        if remove { fields["remove"] = true }
        if !fields.isEmpty { p["params"] = fields }
        return send("request.create", p)
    }

    /// 把项目放到另一个项目下面；nil = 放到最外层。
    public func setParentProject(_ project: String, under parent: String?, reason: String, actKey: String) -> WriteOutcome {
        send("request.create", ["kind": "project_parent", "target": project, "reason": reason, "act_key": actKey,
                                "params": ["parent_project_ref": parent ?? NSNull()] as [String: Any]])
    }

    /// 项目文档名单加一份（同名或同一个文件就是换掉）、改名改说明，或移出。文件本身不动。
    public func setDocument(_ name: String, in project: String, file: String? = nil, about: String? = nil,
                            renamedFrom: String? = nil, remove: Bool = false, actKey: String) -> WriteOutcome {
        var p: [String: Any] = ["action": remove ? "remove" : "add", "name": name, "project_ref": project, "act_key": actKey]
        if let file { p["file"] = file }
        if let about { p["about"] = about }
        if let renamedFrom { p["renamed_from"] = renamedFrom }
        return send("document.update", p)
    }

    public func scanLocalMCP(actKey: String) -> WriteOutcome {
        send("resource.mcp_scan", ["act_key": actKey], timeout: resourceTimeout)
    }

    public func archive(letterID: String, actKey: String) -> WriteOutcome {
        send("letter.archive", ["letter_id": letterID, "act_key": actKey])
    }

    /// Boss 接手当前有效的投递监督兜底告警。channel 由 Core 的受控入口固定，App 不能自选。
    public func takeoverDelivery(letterID: String, actKey: String) -> WriteOutcome {
        send("delivery.takeover", ["letter_id": letterID, "act_key": actKey])
    }

    /// 答复说会话出事的提醒，和会话用的 `office_coord_respond` 是同一个入口。
    public func answerStop(letterID: String, pause: Bool, reason: String, actKey: String) -> WriteOutcome {
        send("coord.respond", ["item": letterID, "choice": pause ? "pause" : "continue", "reason": reason, "act_key": actKey])
    }

    public func archiveCompleted(actKey: String) -> WriteOutcome {
        send("letter.archive_completed", ["act_key": actKey])
    }

    public func setPositionDuties(_ position: String, duties: [String], expected: [String], actKey: String) -> WriteOutcome {
        send("position.duties.set", ["position": position, "duties": duties, "expected_duties": expected, "act_key": actKey])
    }

    /// 写信（letter.send）。`replyTo` 给了就是回信，指向被回的那封。
    /// `need` 是单行字符串（后端校验）：换行压成空格，空的不带。
    public func letter(to: String, subject: String, body: String, replyTo: String? = nil, actKey: String,
                       need: String? = nil, kind: LetterKind = .request) -> WriteOutcome {
        var p: [String: Any] = ["to": to, "subject": subject, "body": body, "intent": kind.rawValue, "act_key": actKey]
        if let replyTo { p["reply_to"] = replyTo }
        let n = (need ?? "").components(separatedBy: .newlines).joined(separator: " ").trimmingCharacters(in: .whitespaces)
        if !n.isEmpty { p["need"] = n }
        return send("letter.send", p)
    }

    /// 下线一个绑定：request.create(kind=unbind, target=绑定号)。老板自己提的申请后端当场批。
    public func unbind(bindingID: String, reason: String, actKey: String, generation: Int? = nil) -> WriteOutcome {
        var p: [String: Any] = ["kind": "unbind", "target": bindingID, "reason": reason, "act_key": actKey]
        if let generation { p["params"] = ["target_generation": generation] }
        return send("request.create", p)
    }

    /// 暂停或恢复一个会话收信。暂停时信照收，不叫醒。
    public func pauseMail(_ paused: Bool, bindingID: String, reason: String, actKey: String) -> WriteOutcome {
        send("request.create", ["kind": paused ? "pause" : "resume", "target": bindingID, "reason": reason, "act_key": actKey])
    }

    public func startWork(_ workRef: String, expectedVersion: Int, actKey: String) -> WriteOutcome {
        send("work.update", ["work_ref": workRef, "action": "start", "expected_version": expectedVersion, "act_key": actKey])
    }

    /// 取消一件没做完的 Work。正在做它的人会收到通知；计划中的没人在做，不打扰谁。
    public func cancelWork(_ workRef: String, reason: String, expectedVersion: Int, actKey: String) -> WriteOutcome {
        send("work.update", ["work_ref": workRef, "action": "cancel", "reason": reason, "expected_version": expectedVersion, "act_key": actKey])
    }

    public func setUp(_ operation: WorkSetup, actKey: String) -> WriteOutcome {
        switch operation {
        case .create(let project, let objective, let assignee, let scope, let repeats):
            var payload: [String: Any] = ["project_ref": project, "objective": objective,
                                           "assignee": repeats?.worker ?? assignee, "act_key": actKey]
            payload["recurrence"] = repeats?.fields
            if !scope.trimmingCharacters(in: .whitespaces).isEmpty { payload["scope"] = scope }
            return send("work.create", payload)
        case .repeats(let work, let version, let assignee, let scope, let settings):
            var payload: [String: Any] = ["work_ref": work, "expected_version": version,
                                           "action": "schedule", "recurrence": settings.fields, "act_key": actKey]
            payload["assignee"] = settings.worker ?? assignee
            if let scope, !scope.trimmingCharacters(in: .whitespaces).isEmpty { payload["scope"] = scope }
            return send("work.update", payload)
        case .pause(let work, let version, let paused):
            return send("work.update", ["work_ref": work, "expected_version": version, "action": "schedule",
                                        "recurrence": ["paused": paused], "act_key": actKey])
        case .skipRound(let work, let version):
            return send("work.update", ["work_ref": work, "expected_version": version, "action": "schedule",
                                        "recurrence": ["skip_round": true], "act_key": actKey])
        case .stop(let work, let version):
            return send("work.update", ["work_ref": work, "expected_version": version, "action": "schedule",
                                        "recurrence": ["stop": true], "act_key": actKey])
        }
    }

    public func setAssistant(host: String, model: String, effort: String?, actKey: String) -> WriteOutcome {
        send("office.assistant.set", ["host": host, "model": model, "effort": effort ?? "", "act_key": actKey])
    }

    /// 连上一个 Telegram 机器人；空密钥 = 断开。密钥不进操作记录，所以不走 ActionBook。
    public func setTelegram(token: String) -> WriteOutcome {
        send("telegram.set", ["token": token])
    }

    /// 先不收也不发，连接留着；false = 接着收发。
    public func pauseTelegram(_ paused: Bool) -> WriteOutcome {
        send("telegram.pause", ["paused": paused])
    }

    /// 审核一份提交：accept 通过，return 退回（退回必须写理由）。
    public func review(workRef: String, subRef: String, decision: ReviewDecision, reason: String,
                       actKey: String) -> WriteOutcome {
        var p: [String: Any] = ["work_ref": workRef, "sub_ref": subRef, "decision": decision.rawValue, "act_key": actKey]
        if !reason.isEmpty { p["reason"] = reason }
        return send("work.review", p)
    }

    private func send(_ op: String, _ params: [String: Any], timeout: TimeInterval? = nil) -> WriteOutcome {
        var frame = params; frame["op"] = op
        switch socket.exchange(frame, isolatedOnly: mode == .isolated, timeout: timeout) {
        case .notConnected(let d): return .notConnected(detail: d)
        case .unknown(let d): return .unknown(detail: d)
        case .refused(let c, let m, _):
            if ["unknown", "outcome_unknown", "internal"].contains(c) { return .unknown(detail: "\(c): \(m)") }
            return .refused(code: c, message: m, reasonCode: nil, currentVersion: nil)
        case .ok(let f):
            if f["ok"] as? Bool == true {
                guard let r = f["result"] as? [String: Any] else { return .unknown(detail: tr("答复缺少 result", "Reply is missing result")) }
                return .done(Self.done(op, r))
            }
            let code = f["code"] as? String ?? ""
            if ["unknown", "outcome_unknown", "internal"].contains(code) {
                return .unknown(detail: code + ": " + (officeMessage(f) ?? tr("邮局报告结果未知", "Office reports the result as unknown")))
            }
            guard !code.isEmpty else { return .unknown(detail: tr("答复状态无法识别", "Unrecognised reply status")) }
            let detail = f["detail"] as? [String: Any]
            return .refused(code: code, message: officeMessage(f) ?? "",
                            reasonCode: f["reason_code"] as? String ?? detail?["reason_code"] as? String,
                            currentVersion: f["current_version"] as? Int ?? detail?["current_version"] as? Int)
        }
    }

    static func done(_ op: String, _ r: [String: Any]) -> WriteDone {
        var facts: [String: String] = [:]
        for (k, v) in r {
            if let s = v as? String { facts[k] = s }
            else if let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() { facts[k] = n.stringValue }
            else if let b = v as? Bool { facts[k] = b ? "true" : "false" }
        }
        func strings(_ value: Any?) -> [String: String] {
            (value as? [String: Any])?.compactMapValues { $0 as? String } ?? [:]
        }
        return WriteDone(op: op, state: r["state"] as? String ?? r["decision"] as? String,
                         version: r["version"] as? Int, facts: facts,
                         scanReport: op == "resource.mcp_scan" ? MCPScanReport(result: r) : nil,
                         partial: r["partial"] as? Bool ?? false,
                         warnings: strings(r["warnings"]))
    }
}
