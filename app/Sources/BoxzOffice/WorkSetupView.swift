import SwiftUI
import OfficeClient

/// 打开一次表单：空白的，或带着被拒那一次填的内容。
struct WorkForm: Identifiable {
    let id = UUID()
    var draft: WorkSetup? = nil
}

/// 新建一件 Work；可以连着建几件，各有各的回执。
struct NewWork: View {
    @ObservedObject var desk: DeskModel
    let project: String
    @Binding var form: WorkForm?
    private var key: String { "new-work:" + project }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(desk.keys(under: key), id: \.self) { key in SetupAttempt(desk: desk, key: key) { form = WorkForm(draft: $0) } }
        }
        .frame(maxWidth: 640, alignment: .leading).padding(.top, desk.keys(under: key).isEmpty ? 0 : 8)
        .sheet(item: $form) {
            WorkEditor(project: project, projects: desk.projects.value ?? [], draft: $0.draft) { desk.submit(key + ":" + UUID().uuidString, .setUp($0)) }
        }
    }
}

private struct SetupAttempt: View {
    @ObservedObject var desk: DeskModel
    let key: String
    let edit: (WorkSetup) -> Void

    var body: some View {
        if let action = desk.actions[key] {
            if case .setUp(let operation) = action.intent, operation.hasForm {
                ActionBox(desk: desk, key: key, editAgain: { desk.cancelAction(key); edit(operation) })
            } else {
                ActionBox(desk: desk, key: key)
            }
        } else {
            BoxButton(title: tr("上次的结果还不知道，看看", "See the last one, result unknown")) { desk.reopen(key) }.padding(.top, 8)
        }
    }
}

/// 抽屉里的「重复」：多久一次、下一轮几点、卡在哪。还不重复的，只有表单和回执。
struct WorkRepeats: View {
    @ObservedObject var desk: DeskModel
    let detail: WorkDetail
    @Binding var form: WorkForm?
    private var row: WorkRow { detail.row }
    private var key: String { row.repeatKey }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if let repeats = row.recurrence {
                Sec(title: tr("重复", "Repeats"))
                KV(k: tr("多久一次", "How often"), v: repeats.settings?.cadence ?? "")
                if row.shown != .planned || row.trouble != nil { KV(k: tr("下一轮", "Next round"), v: repeats.nextText ?? tr("已暂停", "Paused")) }
                HStack(spacing: 8) {
                    if desk.canSchedule(detail) {
                        BoxButton(title: tr("修改", "Edit")) { form = WorkForm() }
                        BoxButton(title: repeats.paused ? tr("继续", "Resume") : tr("暂停", "Pause")) {
                            submit(.pause(work: row.ref, version: row.version, paused: !repeats.paused))
                        }
                        if row.shown == .active {
                            BoxButton(title: tr("不要这一轮", "Skip round")) { submit(.skipRound(work: row.ref, version: row.version)) }
                        }
                        BoxButton(title: tr("不再重复", "End repeat")) { submit(.stop(work: row.ref, version: row.version)) }
                    }
                }
                .padding(.top, 8)
            }
            ForEach(desk.keys(under: key), id: \.self) { key in SetupAttempt(desk: desk, key: key) { form = WorkForm(draft: $0) } }
            if !row.retrying, let trouble = row.recurrence?.trouble, !(trouble.reason + trouble.report).isEmpty {
                Sec(title: trouble.name)
                if !trouble.reason.isEmpty { Text(assistantTrouble(trouble.reason) ?? trouble.reason).font(Theme.Font.f14).lineSpacing(2).fixedSize(horizontal: false, vertical: true) }
                if !trouble.report.isEmpty { FoldingText(text: trouble.report) }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .sheet(item: $form) {
            WorkEditor(project: row.projectRef, projects: desk.projects.value ?? [], row: row, draft: $0.draft, save: submit)
        }
    }

    private func submit(_ operation: WorkSetup) { desk.submit(key, .setUp(operation)) }
}

/// Work 表单里能选的人。现在填的那个不在名单里（个人身份、已撤销的岗位）时也列出来，不然方框是空的。
enum WorkPeople {
    typealias Option = (value: String, title: String)

    static let temporary = "temporary"

    /// 承办：这个项目的岗位在前，会重复的还可以交给临时工，别的项目的在后、写上项目名，子项目的先列。还没选时头一行是“请选择”。
    static func assignees(_ projects: [ProjectDetail], project: String, current: String, repeats: Bool = false) -> [Option] {
        let own = projects.filter { $0.ref == project }, below = projects.tree(project).filter { $0.ref != project }
        let others = below + projects.filter { p in p.ref != project && !below.contains { $0.ref == p.ref } }
        let listed = own.flatMap { ProjectSeats.entries($0).map { option($0.party) } }
            + (repeats ? [(temporary, tr("临时工", "Temporary worker"))] : [])
            + others.flatMap { other in ProjectSeats.entries(other).map { option($0.party, in: other.name) } }
        return keeping(current, in: listed, projects, blank: tr("请选择", "Choose"))
    }

    /// 汇报：只能是这个项目的经理。留空由邮局选现任经理。
    static func recipients(_ projects: [ProjectDetail], project: String, current: String) -> [Option] {
        let managers = projects.first { $0.ref == project }?.managers ?? []
        let blank = tr("项目经理（默认）", "Project manager (default)")
        return keeping(current, in: (managers.count > 1 ? [("", blank)] : []) + managers.map { option($0) }, projects, blank: blank)
    }

    /// 只有一位经理时就是他，不用再选。
    static func manager(_ projects: [ProjectDetail], project: String) -> String {
        let managers = projects.first { $0.ref == project }?.managers ?? []
        return managers.count == 1 ? address(managers[0].to) : ""
    }

    /// 后台记的地址不带 @。
    static func address(_ text: String) -> String {
        let name = text.trimmingCharacters(in: .whitespaces)
        return name.hasPrefix("@") ? String(name.dropFirst()) : name
    }

    private static func option(_ party: Party, in project: String? = nil) -> Option {
        let notes = [project, party.isVacant ? tr("空缺", "vacant") : nil].compactMap { $0 }
        return (address(party.to), "@" + address(party.to) + (notes.isEmpty ? "" : " · " + notes.joined(separator: " · ")))
    }

    private static func keeping(_ current: String, in listed: [Option], _ projects: [ProjectDetail], blank: String) -> [Option] {
        if listed.contains(where: { $0.value == current }) { return listed }
        if current.isEmpty { return [("", blank)] + listed }
        if projects.contains(where: { ProjectSeats.entries($0).contains { address($0.party.to) == current } }) { return [(current, "@" + current)] + listed }
        let label = PersonLabel.resolve(current, holders: PersonLabel.holders(projects), context: .person)
        return [(current, [label.title, label.shortID].compactMap { $0 }.joined(separator: " · "))] + listed
    }
}

/// 新建一件 Work，或改一件的重复。
private struct WorkEditor: View {
    private enum Cadence: String, CaseIterable { case never, daily, weekdays, weekly, interval, existing }
    private enum Reporting: String, CaseIterable { case exceptions, count, clock }
    let project: String
    let projects: [ProjectDetail]
    /// 打开那一刻的。开着时别人改过，保存会被拒，不盖掉别人的改动。
    @State private var row: WorkRow?
    let save: (WorkSetup) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var objective: String
    @State private var assignee: String
    @State private var scope: String
    @State private var temporaryHost: String
    @State private var timezone: String
    @State private var cadence: Cadence
    @State private var runTime: String
    @State private var runDay: Int
    @State private var every: String
    @State private var unit: Int
    @State private var reporting: Reporting
    @State private var reportTime: String
    @State private var reportDay: Int
    @State private var count: String
    @State private var recipient: String

    /// `draft` 是刚被拒的那一次填的内容：接着改，不用从头填。
    init(project: String, projects: [ProjectDetail], row: WorkRow? = nil, draft: WorkSetup? = nil, save: @escaping (WorkSetup) -> Void) {
        self.project = project
        self.projects = projects
        _row = State(initialValue: row)
        self.save = save
        var settings = row?.recurrence?.settings
        var objective = row?.objective ?? "", assignee = row?.assignee ?? ""
        var scope = row?.scope.count == 1 ? row?.scope.first ?? "" : ""
        switch draft {
        case .create(_, let what, let who, let place, let filled): (objective, assignee, scope, settings) = (what, who, place, filled)
        case .repeats(_, _, let who, let place, let filled): (assignee, scope, settings) = (who, place ?? scope, filled)
        default: break
        }
        _objective = State(initialValue: objective)
        // 派给临时工的，记的承办人是设定它的那个人。
        let manager = WorkPeople.manager(projects, project: project)
        _assignee = State(initialValue: settings?.temporary == true ? WorkPeople.temporary : assignee.isEmpty ? manager : WorkPeople.address(assignee))
        _temporaryHost = State(initialValue: settings?.temporaryHost ?? "")
        _scope = State(initialValue: scope)
        _timezone = State(initialValue: settings?.timezone ?? TimeZone.current.identifier)
        let days = settings?.at?.days ?? Array(0...6)
        _cadence = State(initialValue: settings == nil ? (row == nil ? .never : .daily) : settings?.interval != nil ? .interval
                         : days.count == 1 ? .weekly : days == Array(0...4) ? .weekdays : days == Array(0...6) ? .daily : .existing)
        _runTime = State(initialValue: settings?.at?.time ?? "09:00")
        _runDay = State(initialValue: settings?.at?.days.first ?? 0)
        let (every, unit) = RepeatSettings.split(settings?.interval ?? 7200)
        _every = State(initialValue: String(every))
        _unit = State(initialValue: unit)
        _reporting = State(initialValue: settings?.reportAt != nil ? .clock : settings?.reportEvery != nil ? .count : .exceptions)
        _reportTime = State(initialValue: settings?.reportAt?.time ?? "16:00")
        let digestDays = settings?.reportAt?.days ?? Array(0...6)
        _reportDay = State(initialValue: digestDays.count == 1 ? digestDays[0] : digestDays == Array(0...6) ? 7 : 8)
        _count = State(initialValue: String(settings?.reportEvery ?? 5))
        _recipient = State(initialValue: settings.map { WorkPeople.address($0.recipient) } ?? manager)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(row == nil ? tr("新建 Work", "New Work") : tr("重复", "Repeat")).font(Theme.Font.blockTitle).tracking(Theme.Track.blockTitle)
            Rule(color: Theme.ink)
            ScrollView(showsIndicators: false) {
                VStack(alignment: .leading, spacing: 4) { fields }.padding(.vertical, 2)
            }
            .fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 8) {
                BoxButton(title: row == nil ? tr("新建", "Create") : tr("保存", "Save"), primary: true, disabled: operation == nil) {
                    if let operation { save(operation); dismiss() }
                }
                BoxButton(title: tr("取消", "Cancel")) { dismiss() }.keyboardShortcut(.cancelAction)
            }
            .padding(.top, 4)
        }
        .padding(24).frame(width: 560).background(Theme.paper, ignoresSafeAreaEdges: [])
    }

    @ViewBuilder private var fields: some View {
        if row == nil { entry(tr("要做的事", "What to do"), $objective, lines: 2...6) }
        picker(tr("谁来做", "Who does it"), $assignee, WorkPeople.assignees(projects, project: project, current: assignee, repeats: cadence != .never))
        if temporary {
            entry(tr("宿主和模型", "Host and model"), $temporaryHost, prompt: tr("不填用设置里的默认", "Leave blank for the default in Settings"))
            if let places { picker(tr("项目文件夹", "Project folder"), $scope, places) }
        }
        picker(tr("重复", "Repeat"), $cadence, cadences).onChange(of: cadence) { if cadence == .never, temporary { assignee = "" } }
        if cadence == .interval {
            Labelled(label: tr("每隔", "Every")) {
                HStack(spacing: 8) { box($every).frame(width: 90); BoxPicker(title: tr("单位", "Unit"), selection: $unit, options: units) }
            }
        } else if cadence != .never {
            if cadence == .weekly { picker(tr("星期", "Day"), $runDay, weekdays) }
            entry(tr("几点", "Time"), $runTime, prompt: "09:00")
        }
        if cadence != .never {
            picker(tr("汇报", "Reports"), $reporting,
                   [(.exceptions, tr("有问题才说", "Only problems")), (.count, tr("每几轮一次", "Every few rounds")), (.clock, tr("定时", "At a set time"))])
            if reporting == .count {
                entry(tr("每几轮", "Rounds"), $count)
            } else if reporting == .clock {
                picker(tr("汇报日", "Report day"), $reportDay, reportDays)
                entry(tr("汇报时间", "Report time"), $reportTime, prompt: "16:00")
            }
            let recipients = WorkPeople.recipients(projects, project: project, current: recipient)
            if recipients.count > 1 { picker(tr("向谁汇报", "Report to"), $recipient, recipients) }
            if cadence != .interval || reporting == .clock { entry(tr("时区", "Time zone"), $timezone) }
        }
    }

    private var temporary: Bool { assignee == WorkPeople.temporary }
    private var folders: [ProjectFolder] { projects.first { $0.ref == project }?.folders ?? [] }
    private var weekdays: [(value: Int, title: String)] { (0..<7).map { ($0, RepeatSettings.names([$0])) } }
    private var units: [(value: Int, title: String)] {
        (unit == 1 ? [(1, tr("秒", "seconds"))] : []) + [(60, tr("分钟", "minutes")), (3600, tr("小时", "hours")), (86400, tr("天", "days"))]
    }

    private var cadences: [(value: Cadence, title: String)] {
        var all: [(value: Cadence, title: String)] = [(.daily, tr("每天", "Daily")), (.weekdays, tr("工作日", "Weekdays")),
                                                      (.weekly, tr("每周", "Weekly")), (.interval, tr("固定间隔", "At an interval"))]
        if row == nil { all.insert((.never, tr("不重复", "Never")), at: 0) }
        if let days = row?.recurrence?.settings?.at?.days, ![1, 7].contains(days.count), days != Array(0...4) {
            all.append((.existing, RepeatSettings.names(days)))
        }
        return all
    }

    private var reportDays: [(value: Int, title: String)] {
        let kept = row?.recurrence?.settings?.reportAt?.days
        return [(7, tr("每天", "Every day"))] + (kept.flatMap { [1, 7].contains($0.count) ? nil : [(8, RepeatSettings.names($0))] } ?? []) + weekdays
    }

    /// 只有一个文件夹时不用选。原来选的不在名单里（比如其中的子目录）也留着。
    private var places: [(value: String, title: String)]? {
        guard folders.count > 1 || !scope.isEmpty && !folders.contains(where: { $0.ref == scope }) else { return nil }
        var all = folders.map { (value: $0.ref, title: ($0.path as NSString).abbreviatingWithTildeInPath) }
        if !all.contains(where: { $0.value == scope }) { all.insert((scope, scope.isEmpty ? tr("请选择", "Choose") : scope), at: 0) }
        return all
    }

    private func picker<V: Hashable>(_ label: String, _ selection: Binding<V>, _ options: [(value: V, title: String)]) -> some View {
        Labelled(label: label) { BoxPicker(title: label, selection: selection, options: options) }
    }
    private func entry(_ label: String, _ text: Binding<String>, prompt: String = "", lines: ClosedRange<Int> = 1...1) -> some View {
        Labelled(label: label) { box(text, prompt: prompt, lines: lines).accessibilityLabel(Text(label)) }
    }
    private func box(_ text: Binding<String>, prompt: String = "", lines: ClosedRange<Int> = 1...1) -> some View {
        TextField(prompt, text: text, axis: .vertical).lineLimit(lines).textFieldStyle(.plain).font(Theme.Font.f14)
            .padding(.horizontal, 10).padding(.vertical, 7).overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair))
    }

    private var operation: WorkSetup? {
        let what = objective.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !what.isEmpty, !assignee.isEmpty, !temporary || folders.count < 2 || !scope.isEmpty else { return nil }
        if cadence == .never { return .create(project: project, objective: what, assignee: assignee, scope: "", repeats: nil) }
        guard TimeZone(identifier: timezone) != nil else { return nil }
        let allDays = Array(0...6), host = temporaryHost.trimmingCharacters(in: .whitespaces)
        var settings = RepeatSettings(timezone: timezone, temporary: temporary,
                                      temporaryHost: temporary && !host.isEmpty ? host : nil, recipient: recipient)
        if cadence == .interval {
            guard let number = Int(every), number > 0, number <= 31536000 / unit else { return nil }
            settings.interval = number * unit
        } else {
            guard validTime(runTime) else { return nil }
            let days: [Int] = switch cadence {
            case .weekly: [runDay]
            case .weekdays: Array(0...4)
            case .existing: row?.recurrence?.settings?.at?.days ?? allDays
            default: allDays
            }
            settings.at = .init(time: runTime, days: days)
        }
        if reporting == .count {
            guard let number = Int(count), number > 0 else { return nil }
            settings.reportEvery = number
        } else if reporting == .clock {
            guard validTime(reportTime) else { return nil }
            let days = reportDay == 8 ? row?.recurrence?.settings?.reportAt?.days ?? allDays :
                reportDay == 7 ? allDays : [reportDay]
            settings.reportAt = .init(time: reportTime, days: days)
        }
        if let row { return .repeats(work: row.ref, version: row.version, assignee: assignee, scope: temporary ? scope : nil, settings: settings) }
        return .create(project: project, objective: what, assignee: assignee, scope: scope, repeats: settings)
    }

    private func validTime(_ value: String) -> Bool {
        let parts = value.split(separator: ":")
        guard parts.count == 2, let hour = Int(parts[0]), let minute = Int(parts[1]) else { return false }
        return (0..<24).contains(hour) && (0..<60).contains(minute)
    }
}

/// Why a temporary worker stopped, for the reasons Office names. Anything else is already in words.
func assistantTrouble(_ reason: String?) -> String? {
    if reason == "host_unresponsive" { return tr("宿主超时无响应", "Host stopped responding") }
    if reason == "upstream_unavailable" || reason == "upstream_changed" {
        return tr("上游固定成果无法读取", "Pinned upstream result unavailable")
    }
    if reason == "model_failed" { return tr("模型报错", "The model returned an error") }
    if reason == "quota_exhausted" { return tr("模型额度用尽", "Model quota exhausted") }
    if reason == "model_unavailable" { return tr("所选模型不可用", "Selected model unavailable") }
    if reason == "host_cleanup_pending" { return tr("等待清理会话", "Session cleanup pending") }
    if reason == "host_authentication_required" { return tr("宿主需要登录", "Sign in to the host") }
    if reason == "host_permission_denied" { return tr("宿主操作被权限拒绝", "Host action was denied") }
    if reason == "host_io_failed" { return tr("宿主本地读写失败", "Host could not read or write locally") }
    if reason == "missing_output" { return tr("交付清单有缺失文件", "A declared deliverable is missing") }
    return nil
}
