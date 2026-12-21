import Foundation

public struct RecurringSettings: Codable, Sendable, Equatable {
    public struct Clock: Codable, Sendable, Equatable {
        public var time: String
        public var days: [Int]

        public init(time: String, days: [Int]) {
            self.time = time
            self.days = days
        }

        fileprivate init?(_ raw: Any?) {
            guard let dict = raw as? [String: Any], let time = dict["time"] as? String,
                  let days = dict["days"] as? [Int] else { return nil }
            self.init(time: time, days: days)
        }

        fileprivate var fields: [String: Any] { ["time": time, "days": days] }
    }

    public var interval: Int?
    public var at: Clock?
    public var timezone: String
    public var reportEvery: Int?
    public var reportAt: Clock?
    public var temporary: Bool
    /// 经理给这件周期 Work 另指定的宿主、模型和思考强度；空 = 用设置里的默认。
    public var temporaryHost: String?
    public var recipient: String

    /// 承办人那一栏要写的临时工；常驻助理 = nil。
    var worker: String? { temporary ? ["temporary", temporaryHost].compactMap { $0 }.joined(separator: " ") : nil }

    public init(interval: Int? = nil, at: Clock? = nil, timezone: String = TimeZone.current.identifier,
                reportEvery: Int? = nil, reportAt: Clock? = nil, temporary: Bool = false, temporaryHost: String? = nil, recipient: String = "") {
        self.interval = interval
        self.at = at
        self.timezone = timezone
        self.reportEvery = reportEvery
        self.reportAt = reportAt
        self.temporary = temporary
        self.temporaryHost = temporaryHost
        self.recipient = recipient
    }

    fileprivate init?(_ raw: Any?) {
        guard let dict = raw as? [String: Any], let timezone = dict["timezone"] as? String else { return nil }
        self.init(interval: dict["interval"] as? Int, at: Clock(dict["at"]), timezone: timezone,
                  reportEvery: dict["report_every"] as? Int, reportAt: Clock(dict["report_at"]),
                  temporary: dict["temporary"] as? Bool == true, temporaryHost: dict["worker"] as? String,
                  recipient: dict["recipient"] as? String ?? "")
    }

    var fields: [String: Any] {
        var result: [String: Any] = ["timezone": timezone, "recipient": recipient]
        result["interval"] = interval
        result["at"] = at?.fields
        result["report_every"] = reportEvery
        result["report_at"] = reportAt?.fields
        return result
    }
}

public enum PeriodicMutation: Codable, Sendable, Equatable {
    case create(project: String, objective: String, assignee: String, scope: String, settings: RecurringSettings)
    case edit(work: String, version: Int, assignee: String, scope: String?, settings: RecurringSettings)
    case pause(work: String, version: Int, paused: Bool)
    case closeRun(work: String, version: Int, cycle: Int)
}

public struct WorkRecurrence: Sendable, Equatable {
    public struct Result: Sendable, Equatable, Identifiable {
        public let id: String
        public let note: String
        public let cycle: Int
        public let files: [SubmissionFile]
    }

    public let settings: RecurringSettings
    public let paused: Bool
    public let next: Date?
    public let active: Int?
    public let overdue: Bool
    public let lastIssue: String?
    public let issueSubmission: String?
    public let recent: [Result]

    init?(_ raw: Any?) {
        guard let dict = raw as? [String: Any], let settings = RecurringSettings(dict["settings"]) else { return nil }
        self.settings = settings
        paused = dict["paused"] as? Bool == true
        next = (dict["next_at"] as? Double).map(Date.init(timeIntervalSince1970:))
        active = dict["active"] as? Int
        overdue = dict["overdue"] as? Bool == true
        lastIssue = dict["last_issue"] as? String
        issueSubmission = dict["issue_sub_ref"] as? String
        recent = (dict["recent"] as? [[String: Any]] ?? []).compactMap {
            guard let id = $0["sub_ref"] as? String, let cycle = $0["cycle"] as? Int else { return nil }
            let files = ($0["files"] as? [[String: Any]] ?? []).compactMap { file -> SubmissionFile? in
                guard let ref = file["ref"] as? String else { return nil }
                return SubmissionFile(ref: ref, op: file["op"] as? String ?? "write", version: file["exact_version"] as? String)
            }
            return Result(id: id, note: $0["note"] as? String ?? "", cycle: cycle, files: files)
        }
    }
}
