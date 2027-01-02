import Foundation

/// 一件 Work 多久重复一次、由谁做、向谁汇报。
public struct RepeatSettings: Codable, Sendable, Equatable {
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
    /// 另指定的宿主、模型和思考强度；空 = 用设置里的默认。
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

    /// 「每天 09:00」「每周一 09:00」「每 2 小时」。
    public var cadence: String {
        guard let at else { return interval.map(Self.every) ?? "" }
        let when = switch at.days {
        case Array(0...6): tr("每天", "Daily")
        case Array(0...4): tr("工作日", "Weekdays")
        default: tr("每", "Every ") + Self.names(at.days)
        }
        return when + " " + at.time + (timezone == TimeZone.current.identifier ? "" : tr("（\(timezone)）", " (\(timezone))"))
    }

    public static func names(_ days: [Int]) -> String {
        let zh = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"], en = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        return days.compactMap { zh.indices.contains($0) ? tr(zh[$0], en[$0]) : nil }.joined(separator: tr("、", ", "))
    }

    /// 秒数换成最大的整单位：(2, 小时)。
    public static func split(_ seconds: Int) -> (count: Int, unit: Int) {
        let unit = [86400, 3600, 60].first { seconds % $0 == 0 } ?? 1
        return (seconds / unit, unit)
    }

    private static func every(_ seconds: Int) -> String {
        let (count, unit) = split(seconds)
        let (zh, en) = [86400: ("天", "day"), 3600: ("小时", "hour"), 60: ("分钟", "minute")][unit] ?? ("秒", "second")
        return tr("每 \(count) \(zh)", count == 1 ? "Every \(en)" : "Every \(count) \(en)s")
    }
}

/// 老板在 App 里新建一件 Work，或改它的重复。
public enum WorkSetup: Codable, Sendable, Equatable {
    case create(project: String, objective: String, assignee: String, scope: String, repeats: RepeatSettings?)
    case repeats(work: String, version: Int, assignee: String, scope: String?, settings: RepeatSettings)
    case pause(work: String, version: Int, paused: Bool)
    case skipRound(work: String, version: Int)
    /// 手上这一轮照常做完。
    case stop(work: String, version: Int)

    /// 改的是哪一件；新建的还没有。
    public var work: String? {
        switch self {
        case .create: nil
        case .repeats(let work, _, _, _, _), .pause(let work, _, _), .skipRound(let work, _), .stop(let work, _): work
        }
    }

    /// 被拒了能接着改的：填过表的那两种。
    public var hasForm: Bool {
        switch self {
        case .create, .repeats: true
        case .pause, .skipRound, .stop: false
        }
    }

    var title: String {
        switch self {
        case .create: tr("新建 Work", "New Work")
        case .repeats: tr("保存重复设置", "Save repeat")
        case .pause(_, _, let paused): paused ? tr("暂停重复", "Pause repeat") : tr("继续重复", "Resume repeat")
        case .skipRound: tr("不要这一轮", "Skip round")
        case .stop: tr("不再重复", "End repeat")
        }
    }

    public func doneText(_ work: String?) -> String {
        switch self {
        case .create: tr("已建 Work", "Work created") + (work.map { " · \($0)" } ?? "")
        case .repeats: tr("重复设置已保存", "Repeat saved")
        case .pause(_, _, let paused): paused ? tr("已暂停重复", "Repeat paused") : tr("已继续重复", "Repeat resumed")
        case .skipRound: tr("这一轮不做了", "Round skipped")
        case .stop: tr("不再重复了", "No longer repeats")
        }
    }
}

/// 会重复的 Work：下一轮几点，卡在哪。
public struct WorkRecurrence: Sendable, Equatable {
    public struct Trouble: Sendable, Equatable {
        /// overdue、failed、issue。
        public let kind: String
        public let round: Int
        public let reason: String
        public let report: String
        public var name: String {
            switch kind {
            case "overdue": tr("第 \(round) 轮逾期", "Round \(round): late")
            case "failed": tr("第 \(round) 轮没做成", "Round \(round): failed")
            default: tr("第 \(round) 轮有问题", "Round \(round): problem")
            }
        }
    }

    /// 列表里不带。
    public let settings: RepeatSettings?
    public let paused: Bool
    public let next: Date?
    public let trouble: Trouble?

    init?(_ raw: Any?) {
        guard let dict = raw as? [String: Any] else { return nil }
        settings = RepeatSettings(dict["settings"])
        paused = dict["paused"] as? Bool == true
        next = (dict["next_at"] as? String).flatMap { try? Date($0, strategy: .iso8601) }
        trouble = (dict["trouble"] as? [String: Any]).flatMap { raw in
            guard let kind = raw["kind"] as? String else { return nil }
            return Trouble(kind: kind, round: raw["round"] as? Int ?? 0, reason: raw["reason"] as? String ?? "", report: raw["report"] as? String ?? "")
        }
    }

    /// 「01-03 09:00」，按这台电脑的时区。暂停着还有下一轮的，是停到那天。
    public var nextText: String? {
        next.map {
            let p = Calendar.current.dateComponents([.month, .day, .hour, .minute], from: $0)
            return String(format: "%02d-%02d %02d:%02d", p.month ?? 0, p.day ?? 0, p.hour ?? 0, p.minute ?? 0)
        }
    }

    public var nextDay: String? { nextText.map { String($0.prefix(5)) } }
}
