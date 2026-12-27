import Foundation

public struct HostThread: Sendable, Equatable, Identifiable {
    public let harness: String
    public let sessionRef: String
    public let bindings: [HostBinding]
    public var primary: HostBinding { bindings[0] }
    public var id: String { primary.bindingID }

    /// release.status 返回的是绑定。同一宿主会话可同时持有个人邮箱和多个岗位。
    public static func derive(_ bindings: [HostBinding]) -> [HostThread] {
        var groups: [String: [HostBinding]] = [:]
        var order: [String] = []
        for binding in bindings {
            guard let ref = binding.hostSessionRef, !ref.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { continue }
            if groups[ref] == nil { order.append(ref) }
            groups[ref, default: []].append(binding)
        }
        let grouped = order.flatMap { ref -> [HostThread] in
            let rows = groups[ref, default: []]
            let known = rows.compactMap { row in normalizedHost(row.harness).map { ($0, row) } }
            var hosts = Set(known.map { $0.0 })
            let singleHost = hosts.count == 1
            return known.compactMap { host, _ in
                guard hosts.remove(host) != nil else { return nil }
                let hosted = known.filter { $0.0 == host }.map { $0.1 }
                let primary = hosted.first(where: { $0.position == nil }) ?? hosted[0]
                // 缺宿主的岗位绑定只有在同一个原生会话能唯一归组时才随卡显示。
                let aliases = singleHost ? rows.filter { $0.harness == nil } : []
                return HostThread(harness: host, sessionRef: ref, bindings: [primary] + hosted.filter { $0 != primary } + aliases)
            }
        }
        let covered = Set(grouped.flatMap { $0.bindings.map(\.bindingID) })
        return grouped + bindings.filter { !covered.contains($0.bindingID) }.map {
            HostThread(harness: $0.harness ?? "", sessionRef: $0.hostSessionRef ?? "", bindings: [$0])
        }
    }

    /// 宿主 ID 以后端绑定为准，不在 App 维护固定名单；同一原生会话按真实宿主拆卡。
    private static func normalizedHost(_ value: String?) -> String? {
        guard let name = value?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
              !name.isEmpty else { return nil }
        return name
    }

    public func carries(_ address: String) -> Bool {
        bindings.contains { $0.mailbox == address }
    }

    public var positionAddresses: [String] {
        Set(bindings.compactMap(\.position)).sorted()
    }

    /// The tool a session asking to join runs in. One that joins by command is named after its tool: minimax-code-3f2a9c1d.
    public static func harness(of applicant: String) -> String {
        let own = applicant.replacingOccurrences(of: "-[0-9a-f]{8}$", with: "", options: .regularExpression)
        return own != applicant ? own : String(applicant.prefix { $0 != "-" })
    }

    public static func currentAddress(for usage: ThreadUsage, in threads: [HostThread]) -> String? {
        guard let id = usage.bindingID,
              let thread = threads.first(where: { $0.bindings.contains { $0.bindingID == id && $0.actor == usage.actor } }),
              !thread.positionAddresses.isEmpty else { return nil }
        return thread.positionAddresses.joined(separator: " · ")
    }

    /// 用量按“还连着的”和“已下线的”分开；临时工那一行算在前面。还没读到会话名单时不猜，全部算前面。
    public static func splitUsage(_ usage: [ThreadUsage], online: [HostThread]?) -> (online: [ThreadUsage], offline: [ThreadUsage]) {
        guard let online else { return (usage, []) }
        let here = Set(online.flatMap { $0.bindings.map(\.bindingID) })
        let isOnline = { (u: ThreadUsage) in u.isTemporary || u.bindingID.map(here.contains) == true }
        return (usage.filter(isOnline), usage.filter { !isOnline($0) })
    }

    /// 这个会话收信的地址：有岗位就写岗位，没有就写个人信箱。
    public var addresses: [String] { positionAddresses.isEmpty ? [primary.mailbox] : positionAddresses }

    public var title: String {
        if !positionAddresses.isEmpty { return positionAddresses.joined(separator: " · ") }
        if harness == "pi", sessionRef.hasPrefix("/") {
            let name = URL(fileURLWithPath: sessionRef).deletingPathExtension().lastPathComponent
            if let id = name.split(separator: "_").last, UUID(uuidString: String(id)) != nil {
                return String(id)
            }
        }
        return sessionRef.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            ? tr("会话未知", "Session unknown") + " · " + primary.bindingID : sessionRef
    }
}
