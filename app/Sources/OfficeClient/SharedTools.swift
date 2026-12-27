/// 会话登记给大家用的一个工具：脚本、本地服务，或现成 MCP 服务器里的一个工具。
public struct SharedTool: Decodable, Sendable, Identifiable, Equatable {
    public struct Parameter: Decodable, Sendable, Equatable {
        public let name: String, type: String, description: String
        public let `default`: String?, example: String?
        public let optional: Bool
        public let `enum`: [String]
    }
    public struct Service: Decodable, Sendable, Equatable {
        public enum State: String, Decodable, Sendable { case up, starting, down }
        public let check: String
        public let start: [String], stop: [String]
        public let state: State
        /// 占用的内存，字节；读不到就没有。
        public let memory: Int64?
        /// `ours`：邮局为会话启动的。不是的，比如开机自启的，别的程序也可能在用。
        public let inUse: Bool, canStop: Bool, ours: Bool
        /// 会话用到时自动启动的，闲置这么多分钟后停止；自己点启动的没有。
        public let idleMinutes: Int?
        /// 上次点启动没起来的原因。
        public let error: String?, errorEn: String?
    }
    public struct Used: Decodable, Sendable, Equatable {
        public let count: Int?
        public let at: Double?
        public let by: String?
        /// 最近一次没跑成的原因；之后又跑成了就没有。
        public let error: String?, errorEn: String?
    }
    public enum Keeper: String, Decodable, Sendable { case ok, vacant, gone, none }

    public let name: String, description: String
    public let enabled: Bool
    public let offIn: [String]
    public let used: Used
    public let maintainer: String?
    public let maintainerState: Keeper
    public let registeredBy: String, registeredAt: String
    public let params: [Parameter]
    /// 命令一个词一个词地给；`runUrl` 时是请求方法和网址。
    public let run: [String]
    public let runTool: String?
    public let runUrl: Bool
    public let service: Service?
    public let files: [String]
    public var id: String { name }

    public func matches(_ query: String) -> Bool {
        let text = name + " " + description + " " + (maintainer ?? "")
        return query.split(whereSeparator: \.isWhitespace).allSatisfy { text.localizedCaseInsensitiveContains($0) }
    }
}

public struct SharedToolList: Decodable, Sendable {
    public struct Project: Decodable, Sendable { public let projectRef: String, name: String }
    public let items: [SharedTool]
    public let projects: [Project]
    public let positions: [String]
}

public enum SharedToolChange: Sendable, Equatable {
    /// `project` 为空是全部项目。
    case enabled(Bool, project: String?)
    case maintainer(String?)
    case service(running: Bool)
    case remove
}
