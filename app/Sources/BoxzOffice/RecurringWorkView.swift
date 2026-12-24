import SwiftUI
import OfficeClient

struct RecurringWorkSection: View {
    @ObservedObject var desk: DeskModel
    let project: String
    @State private var form: PeriodicForm?
    private var actionKey: String { "periodic-create:" + project }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Rule(color: Theme.ink)
            RecurringWorkList(desk: desk, project: project, showingHistory: false) { form = PeriodicForm() }
            ForEach(desk.periodicKeys(actionKey), id: \.self) { key in
                PeriodicAttempt(desk: desk, key: key) { form = PeriodicForm(draft: $0) }
            }
            DisclosureGroup(tr("已暂停和已结束", "Paused and ended")) {
                RecurringWorkList(desk: desk, project: project, showingHistory: true).frame(maxWidth: .infinity, alignment: .leading)
            }.font(Theme.Font.small)
        }
        .sheet(item: $form) {
            RecurringWorkEditor(project: project, folders: desk.folders(of: project), draft: $0.draft) { operation in
                desk.submitPeriodic(actionKey + ":" + UUID().uuidString, operation)
            }
        }
    }
}

/// 打开一次表单：空白的，或带着被拒那一次填的内容。
private struct PeriodicForm: Identifiable {
    let id = UUID()
    var draft: PeriodicMutation? = nil
}

private struct RecurringWorkList: View {
    @ObservedObject var desk: DeskModel
    let project: String
    let showingHistory: Bool
    var create: (() -> Void)? = nil
    @State private var page: Panel<WorkList> = .loading
    @State private var cursor: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !showingHistory {
                HStack {
                    Text(tr("周期 Work", "Recurring Work")).font(Theme.Font.bodyBold)
                    Spacer()
                    if let create, page.value?.canSchedule == true {
                        BoxButton(title: tr("新建周期 Work", "New recurring Work"), action: create)
                    }
                }
            }
            PanelBody(panel: page) { result in
                if result.items.isEmpty {
                    Text(showingHistory ? tr("没有已暂停或已结束的周期 Work", "No paused or ended recurring Work")
                         : tr("没有运行中的周期 Work", "No active recurring Work"))
                        .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                } else {
                    VStack(alignment: .leading, spacing: 0) {
                        ForEach(result.items) { row in
                            WorkLine(row: row, trailing: row.recurrence.map { periodicStatus(row, $0) } ?? row.state.displayName) {
                                desk.openWork(row.ref)
                            }
                        }
                    }
                    .frame(maxWidth: 640, alignment: .leading)
                }
                PageButtons(cursor: cursor, next: result.nextCursor) { cursor = $0 }
            }
        }
        .task(id: "\(cursor ?? "")/\(desk.periodicRevision)") {
            let reads = desk.reads, project = project, cursor = cursor
            let filter = showingHistory ? "inactive" : "active"
            let result = await Task.detached { reads.workList(projectRef: project, cursor: cursor, limit: 30, periodic: filter) }.value
            if !Task.isCancelled { page = .done(result) }
        }
    }
}

private func periodicStatus(_ row: WorkRow, _ recurrence: WorkRecurrence) -> String {
    if row.state != .active { return row.state.displayName }
    if recurrence.paused { return tr("已暂停", "Paused") }
    if row.waiting { return row.stateName }
    if let cycle = recurrence.active {
        return recurrence.overdue ? tr("第 \(cycle) 轮逾期未交付", "Run \(cycle) overdue") : tr("第 \(cycle) 轮进行中", "Run \(cycle) in progress")
    }
    guard let next = recurrence.next else { return tr("等待调度", "Waiting to run") }
    let formatter = DateFormatter()
    formatter.timeZone = TimeZone(identifier: recurrence.settings.timezone)
    formatter.dateStyle = .short
    formatter.timeStyle = .short
    let time = formatter.string(from: next) + " · " + recurrence.settings.timezone
    return tr("下次 \(time)", "Next: \(time)")
}

private struct PeriodicAttempt: View {
    @ObservedObject var desk: DeskModel
    let key: String
    var edit: ((PeriodicMutation) -> Void)? = nil

    var body: some View {
        if let action = desk.actions[key] {
            ActionBox(desk: desk, key: key, editAgain: edit.flatMap { edit in
                guard case .periodic(let operation) = action.intent else { return nil }
                return { desk.cancelAction(key); edit(operation) }
            })
        } else {
            BoxButton(title: tr("查看未决的周期操作", "Review unresolved schedule change")) {
                desk.openPeriodicAttempt(key)
            }
        }
    }
}

struct RecurringWorkDetails: View {
    @ObservedObject var desk: DeskModel
    let detail: WorkDetail
    let recurrence: WorkRecurrence
    @State private var form: PeriodicForm?
    private var key: String { "periodic-edit:" + detail.row.ref }
    private var pauseKey: String { "periodic-pause:" + detail.row.ref }
    private var closeKey: String { "periodic-close:" + detail.row.ref }

    var body: some View {
        let row = detail.row
        Sec(title: tr("周期 Work", "Recurring Work"))
        Text(periodicStatus(row, recurrence)).font(Theme.Font.small).foregroundStyle(Theme.ink2)
        if let issue = recurrence.lastIssue { FoldingText(text: assistantTrouble(issue) ?? issue) }
        if let evidence = recurrence.issueSubmission {
            Text(tr("当前异常证据 \(evidence)", "Current issue evidence \(evidence)"))
                .font(Theme.Font.small).textSelection(.enabled)
        }
        if detail.availableActions?.contains("update:schedule") == true {
            HStack {
                if !desk.periodicActionBlocks(key, workVersion: row.version) {
                    BoxButton(title: tr("编辑设置", "Edit schedule")) { form = PeriodicForm() }
                }
                if !desk.periodicActionBlocks(pauseKey, workVersion: row.version) {
                    BoxButton(title: recurrence.paused ? tr("继续", "Resume") : tr("暂停", "Pause")) {
                        desk.submitPeriodic(pauseKey, .pause(work: row.ref, version: row.version, paused: !recurrence.paused))
                    }
                }
            }.padding(.top, 6)
            if recurrence.overdue, let cycle = recurrence.active, !desk.periodicActionBlocks(closeKey, workVersion: row.version) {
                BoxButton(title: tr("助理已停止，结束第 \(cycle) 轮", "Assistant stopped, close run \(cycle)")) {
                    desk.submitPeriodic(closeKey, .closeRun(work: row.ref, version: row.version, cycle: cycle))
                }
            }
        }
        ForEach(desk.periodicKeys(key), id: \.self) { key in
            PeriodicAttempt(desk: desk, key: key) { form = PeriodicForm(draft: $0) }
        }
        ForEach(desk.periodicKeys(pauseKey) + desk.periodicKeys(closeKey), id: \.self) { key in
            PeriodicAttempt(desk: desk, key: key)
        }
        if !recurrence.recent.isEmpty {
            DisclosureGroup(tr("最近结果", "Recent runs")) {
                ForEach(recurrence.recent) { result in
                    VStack(alignment: .leading, spacing: 4) {
                        Text(tr("第 \(result.cycle) 轮", "Run \(result.cycle)") + " · " + result.id)
                            .font(Theme.Font.mono).textSelection(.enabled)
                        if !result.note.isEmpty { FoldingText(text: result.note) }
                        ForEach(result.files) { file in
                            SubmissionFileView(reads: desk.reads, subRef: result.id, file: file)
                        }
                    }.padding(.vertical, 5)
                }
            }
        }
        VStack {}.sheet(item: $form) {
            RecurringWorkEditor(project: row.projectRef, folders: desk.folders(of: row.projectRef), row: row, draft: $0.draft) { operation in
                desk.submitPeriodic(key, operation)
            }
        }
    }
}

private struct RecurringWorkEditor: View {
    private enum Cadence: String, CaseIterable { case daily, weekdays, weekly, interval, existing }
    private enum Reporting: String, CaseIterable { case count, clock, exceptions }
    let project: String
    let folders: [ProjectFolder]
    let row: WorkRow?
    let save: (PeriodicMutation) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var objective: String
    @State private var assignee: String
    @State private var scope: String
    @State private var temporary: Bool
    @State private var temporaryHost: String
    @State private var timezone: String
    @State private var cadence: Cadence
    @State private var runTime: String
    @State private var runDay: Int
    @State private var seconds: String
    @State private var reporting: Reporting
    @State private var reportTime: String
    @State private var reportDay: Int
    @State private var count: String
    @State private var recipient: String

    /// `draft` 是刚被拒的那一次填的内容：接着改，不用从头填。
    init(project: String, folders: [ProjectFolder], row: WorkRow? = nil, draft: PeriodicMutation? = nil, save: @escaping (PeriodicMutation) -> Void) {
        self.project = project
        self.folders = folders
        self.row = row
        self.save = save
        var settings = row?.recurrence?.settings
        var objective = row?.objective ?? "", assignee = row?.assignee ?? ""
        var scope = row?.scope.count == 1 ? row?.scope.first ?? "" : ""
        switch draft {
        case .create(_, let what, let who, let place, let filled): (objective, assignee, scope, settings) = (what, who, place, filled)
        case .edit(_, _, let who, let place, let filled): (assignee, scope, settings) = (who, place ?? scope, filled)
        default: break
        }
        _objective = State(initialValue: objective)
        _assignee = State(initialValue: assignee)
        _temporary = State(initialValue: settings?.temporary == true)
        _temporaryHost = State(initialValue: settings?.temporaryHost ?? "")
        _scope = State(initialValue: scope)
        _timezone = State(initialValue: settings?.timezone ?? TimeZone.current.identifier)
        let days = settings?.at?.days ?? Array(0...6)
        let initialCadence: Cadence = if settings?.interval != nil { .interval }
            else if days.count == 1 { .weekly }
            else if days == Array(0...4) { .weekdays }
            else if days == Array(0...6) { .daily }
            else { .existing }
        _cadence = State(initialValue: initialCadence)
        _runTime = State(initialValue: settings?.at?.time ?? "09:00")
        _runDay = State(initialValue: settings?.at?.days.first ?? 0)
        _seconds = State(initialValue: String(settings?.interval ?? 3600))
        _reporting = State(initialValue: settings?.reportAt != nil ? .clock :
            (settings?.reportEvery != nil || settings == nil ? .count : .exceptions))
        _reportTime = State(initialValue: settings?.reportAt?.time ?? "16:00")
        let digestDays = settings?.reportAt?.days ?? Array(0...6)
        _reportDay = State(initialValue: digestDays.count == 1 ? digestDays[0] : digestDays == Array(0...6) ? 7 : 8)
        _count = State(initialValue: String(settings?.reportEvery ?? 5))
        _recipient = State(initialValue: settings?.recipient ?? "")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(row == nil ? tr("新建周期 Work", "New recurring Work") : tr("编辑周期 Work", "Edit recurring Work"))
                .font(Theme.Font.h3Small)
            Form {
                if row == nil {
                    TextField(tr("每轮任务内容", "Task for each run"), text: $objective, axis: .vertical)
                        .lineLimit(2...4)
                }
                picker(tr("承办", "Assignee"), $temporary,
                       [(false, tr("常驻助理", "Standing assistant")), (true, tr("临时工", "Temporary worker"))])
                if !temporary {
                    TextField(tr("岗位地址", "Position address"), text: $assignee, prompt: Text("@team.assist"))
                } else {
                    TextField(tr("宿主和模型（留空则使用默认）", "Host and model (leave blank for the default)"), text: $temporaryHost,
                              prompt: Text("codex gpt-5.5 high"))
                    if let places { picker(tr("项目文件夹", "Project folder"), $scope, places) }
                }
                picker(tr("执行频率", "Run cadence"), $cadence, cadences)
                if cadence == .interval {
                    TextField(tr("执行间隔（秒）", "Interval (seconds)"), text: $seconds)
                } else {
                    if cadence == .weekly { dayPicker(tr("执行日", "Run day"), selection: $runDay) }
                    TextField(tr("执行时间", "Run time"), text: $runTime, prompt: Text("09:00"))
                }
                picker(tr("汇报频率", "Report cadence"), $reporting,
                       [(.count, tr("按完成轮数", "By number of runs")), (.clock, tr("按指定时间", "At a set time")),
                        (.exceptions, tr("仅报异常", "Exceptions only"))])
                if reporting == .count {
                    TextField(tr("汇报间隔（轮）", "Runs per report"), text: $count)
                } else if reporting == .clock {
                    dayPicker(tr("汇报日", "Report day"), selection: $reportDay, daily: true)
                    TextField(tr("汇报时间", "Report time"), text: $reportTime, prompt: Text("16:00"))
                }
                if cadence != .interval || reporting == .clock {
                    TextField(tr("时区", "Time zone"), text: $timezone)
                }
                TextField(tr("汇报收件人（默认项目经理）", "Report recipient (defaults to the project manager)"), text: $recipient)
            }.formStyle(.grouped)
            HStack {
                Spacer()
                BoxButton(title: tr("取消", "Cancel")) { dismiss() }
                BoxButton(title: tr("保存", "Save"), primary: true, disabled: operation == nil) {
                    if let operation { save(operation); dismiss() }
                }
            }
        }.padding(22).frame(width: 550, height: 520)
    }

    private var cadences: [(value: Cadence, title: String)] {
        var all: [(value: Cadence, title: String)] = [(.daily, tr("每天", "Daily")), (.weekdays, tr("工作日", "Weekdays")),
                                                      (.weekly, tr("每周", "Weekly")), (.interval, tr("固定间隔", "Interval"))]
        if let days = row?.recurrence?.settings.at?.days, ![1, 7].contains(days.count), days != Array(0...4) {
            all.append((.existing, dayNames(days)))
        }
        return all
    }

    /// 只有一个文件夹时不用选。原来选的不在名单里（比如其中的子目录）也留着。
    private var places: [(value: String, title: String)]? {
        guard folders.count > 1 || !scope.isEmpty && !folders.contains(where: { $0.ref == scope }) else { return nil }
        var all = folders.map { (value: $0.ref, title: ($0.path as NSString).abbreviatingWithTildeInPath) }
        if !all.contains(where: { $0.value == scope }) { all.insert((scope, scope.isEmpty ? tr("请选择", "Choose") : scope), at: 0) }
        return all
    }

    private func dayPicker(_ label: String, selection: Binding<Int>, daily: Bool = false) -> some View {
        let names = Calendar.current.weekdaySymbols
        var options: [(value: Int, title: String)] = (0..<7).map { ($0, names[($0 + 1) % 7]) }
        if daily {
            if let days = row?.recurrence?.settings.reportAt?.days, ![1, 7].contains(days.count) {
                options.insert((8, dayNames(days)), at: 0)
            }
            options.insert((7, tr("每天", "Every day")), at: 0)
        }
        return picker(label, selection, options)
    }

    private func picker<V: Hashable>(_ label: String, _ selection: Binding<V>, _ options: [(value: V, title: String)]) -> some View {
        LabeledContent(label) { BoxPicker(title: label, selection: selection, options: options) }
    }

    private var operation: PeriodicMutation? {
        guard !objective.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              temporary || !assignee.trimmingCharacters(in: .whitespaces).isEmpty,
              !temporary || folders.count < 2 || !scope.isEmpty,
              TimeZone(identifier: timezone) != nil else { return nil }
        let allDays = Array(0...6), host = temporaryHost.trimmingCharacters(in: .whitespaces)
        var settings = RecurringSettings(timezone: timezone, temporary: temporary,
                                         temporaryHost: temporary && !host.isEmpty ? host : nil, recipient: recipient)
        if cadence == .interval {
            guard let number = Int(seconds), (1...31536000).contains(number) else { return nil }
            settings.interval = number
        } else {
            guard validTime(runTime) else { return nil }
            let days: [Int] = switch cadence {
            case .weekly: [runDay]
            case .weekdays: Array(0...4)
            case .existing: row?.recurrence?.settings.at?.days ?? allDays
            default: allDays
            }
            settings.at = .init(time: runTime, days: days)
        }
        if reporting == .count {
            guard let number = Int(count), number > 0 else { return nil }
            settings.reportEvery = number
        } else if reporting == .clock {
            guard validTime(reportTime) else { return nil }
            let days = reportDay == 8 ? row?.recurrence?.settings.reportAt?.days ?? allDays :
                reportDay == 7 ? allDays : [reportDay]
            settings.reportAt = .init(time: reportTime, days: days)
        }
        if let row { return .edit(work: row.ref, version: row.version, assignee: assignee, scope: temporary ? scope : nil, settings: settings) }
        return .create(project: project, objective: objective, assignee: assignee, scope: scope, settings: settings)
    }

    private func dayNames(_ days: [Int]) -> String {
        days.map { Calendar.current.shortWeekdaySymbols[($0 + 1) % 7] }.joined(separator: ", ")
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
