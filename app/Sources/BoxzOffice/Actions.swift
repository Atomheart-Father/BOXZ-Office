import Foundation
import OfficeClient

enum InboxTab: Equatable { case letters, requests }

extension WorkRow {
    var repeatKey: String { "repeat:" + ref }
    var cancelKey: String { "cancel:" + ref }
    var cancelIntent: Intent { .cancelWork(workRef: ref, version: version, round: round) }
}

extension DeskModel {
    var actions: [String: ActionState] {
        get { book.actions }
        set { book.actions = newValue }
    }

    func beginAction(_ key: String, _ intent: Intent, subject: String = "", text: String = "") {
        book.begin(key, intent, subject: subject, text: text, newKey: DeskModel.newActKey)
    }
    private static func newActKey() -> String { "boxz-" + UUID().uuidString.lowercased() }

    /// 同一个入口下的几笔，新建可以连着建几件。
    func keys(under prefix: String) -> [String] {
        Set(actions.keys).union(book.held.keys)
            .filter { $0 == prefix || $0.hasPrefix(prefix + ":") }.sorted()
    }

    /// 没有照你点的办成的审批（别处先决定了、被拒、结果未知），而它的申请已经不在这一页名单里。
    func lostDecisions(without listed: [PendingRequest]) -> [String] {
        let shown = Set(listed.map { "decide:" + $0.ref })
        return actions.filter { key, action in
            guard key.hasPrefix("decide:"), !shown.contains(key) else { return false }
            return switch action.phase {
            case .editing, .sending: false
            case .done(let receipt): receipt.facts["already_decided"] == "true"
            default: true
            }
        }.keys.sorted()
    }

    /// 点过了，页上读到的还是点之前的。
    func settling(_ key: String, workVersion: Int) -> Bool {
        if book.isHeld(key) { return true }
        guard let action = actions[key] else { return false }
        if case .done(let receipt) = action.phase, let committed = receipt.version {
            return workVersion < committed
        }
        return true
    }

    /// 点过一次，等页上读到新的再给按钮。
    func canSchedule(_ work: WorkDetail) -> Bool {
        work.availableActions?.contains("update:schedule") == true && !settling(work.row.repeatKey, workVersion: work.row.version)
    }

    func reopen(_ key: String) {
        if let held = book.held[key] { beginAction(key, held.intent) }
    }

    /// 点一下就发、没有表单的操作。同一入口还有结果未知的旧操作时只显示它，不发新的。
    func submit(_ key: String, _ intent: Intent) {
        beginAction(key, intent)
        guard let action = actions[key], action.phase == .editing, action.intent == intent else { return }
        confirmAction(key)
    }

    func cancelAction(_ key: String) { book.cancel(key) }
    /// 取消一件 Work：先开确认框，写明是哪一件。
    func askCancel(_ work: WorkRow) {
        beginAction(work.cancelKey, work.cancelIntent, subject: work.ref + " · " + work.objective)
    }
    func reeditAction(_ key: String) { book.reedit(key, newKey: DeskModel.newActKey) }

    /// 版本冲突之后：重新读取，再清掉这一笔，让这一行带着新版本重新出现——由人重新点，不自动重发。
    func reloadAfterConflict(_ key: String) {
        Task {
            await refresh()
            switch book.actions[key]?.intent {
            case .review(let ref, _, _), .startWork(let ref, _, _):
                guard workDetails[ref]?.value != nil else { return }
            case .setUp(let operation):
                if let ref = operation.work, workDetails[ref]?.value == nil { return }
            default: break
            }
            book.actions[key] = nil
        }
    }

    /// 发送（或对"未知"重试：键、内容都不变）。
    func confirmAction(_ key: String) { Task { await performAction(key) } }

    private func performAction(_ key: String) async {
        guard book.canSend(key), var a = book.actions[key] else { return }
        guard let journal, let identity = journalIdentity, let actor = journalActor,
              whoami.value == actor, socket.identity() == identity else {
            let detail = tr("身份或未决记录不可用，请刷新", "Identity or unresolved records unavailable; refresh")
            a.phase = a.mayHaveCommitted ? .unknown(detail: detail) : .notConnected(detail: detail)
            book.actions[key] = a; return
        }
        if case .unbind(_, let label, _) = a.intent, !a.mayHaveCommitted { a.text = tr("下线 \(label)", "Take \(label) offline") }
        a.phase = .sending
        book.actions[key] = a
        let reads = self.reads, endpoint = self.socket
        let writes = OfficeWrites(socket: endpoint.bound(to: identity)), snapshot = a
        let result = await Task.detached { () -> Result<ActionJournal.Attempt, Error> in
            Result {
                try journal.attempt(key, action: snapshot) {
                    guard case .ok(let context) = reads.context(), context.actor == actor, endpoint.identity() == identity else {
                        return .notConnected(detail: tr("无法核验原身份", "Cannot verify original identity"))
                    }
                    switch snapshot.intent {
                    case .decide(let ref, let version, let d):
                        return writes.decide(requestRef: ref, decision: d, reason: snapshot.text, expectedVersion: version, actKey: snapshot.actKey)
                    case .adminApproval(let enabled):
                        return writes.adminApproval(enabled: enabled, actKey: snapshot.actKey)
                    case .batchWindow(let seconds, let expected):
                        return writes.setBatchWindow(seconds: seconds, expected: expected, actKey: snapshot.actKey)
                    case .assistantProfile(let host, let model, let effort):
                        return writes.setAssistant(host: host, model: model, effort: effort, actKey: snapshot.actKey)
                    case .archive(let id):
                        return writes.archive(letterID: id, actKey: snapshot.actKey)
                    case .takeover(let id):
                        return writes.takeoverDelivery(letterID: id, actKey: snapshot.actKey)
                    case .answerStop(let id, let pause):
                        return writes.answerStop(letterID: id, pause: pause, reason: snapshot.text, actKey: snapshot.actKey)
                    case .archiveCompleted:
                        return writes.archiveCompleted(actKey: snapshot.actKey)
                    case .positionDuties(let position, let expected):
                        return writes.setPositionDuties(position, duties: snapshot.text.components(separatedBy: .newlines),
                                                        expected: expected, actKey: snapshot.actKey)
                    case .reply(let to, let replyTo):
                        return writes.letter(to: to, subject: snapshot.subject, body: snapshot.text, replyTo: replyTo,
                                             actKey: snapshot.actKey, need: snapshot.need, kind: snapshot.kind)
                    case .compose(let to):
                        return writes.letter(to: to, subject: snapshot.subject, body: snapshot.text,
                                             actKey: snapshot.actKey, need: snapshot.kind == .request ? snapshot.need : nil, kind: snapshot.kind)
                    case .startWork(let work, let version, _):
                        return writes.startWork(work, expectedVersion: version, actKey: snapshot.actKey)
                    case .cancelWork(let work, let version, _):
                        return writes.cancelWork(work, reason: snapshot.text, expectedVersion: version, actKey: snapshot.actKey)
                    case .setUp(let operation):
                        return writes.setUp(operation, actKey: snapshot.actKey)
                    case .review(let w, let s, let d):
                        return writes.review(workRef: w, subRef: s, decision: d, reason: snapshot.text, actKey: snapshot.actKey)
                    case .unbind(let id, _, let generation):
                        return writes.unbind(bindingID: id, reason: snapshot.text, actKey: snapshot.actKey, generation: generation)
                    case .pauseMail(let id, let paused):
                        return writes.pauseMail(paused, bindingID: id, reason: snapshot.intent.title, actKey: snapshot.actKey)
                    }
                }
            }
        }.value
        guard journalIdentity == identity, journalActor == actor else { return }
        let again: Bool
        switch result {
        case .failure:
            a.phase = a.mayHaveCommitted ? .unknown(detail: tr("未决记录保存失败", "Cannot save unresolved action")) : .notConnected(detail: tr("未决记录保存失败", "Cannot save unresolved action"))
            book.adopt(key, a); journalError = tr("未决记录保存失败，未发送", "Cannot save unresolved action; not sent"); return
        case .success(.busy):
            if let existing = try? journal.load()[key] { book.adopt(key, existing); return }
            let detail = tr("另一窗口正在处理此操作", "Another window is handling this action")
            a.phase = a.mayHaveCommitted ? .unknown(detail: detail) : .notConnected(detail: detail)
            book.adopt(key, a); return
        case .success(.existing(let existing)):
            book.adopt(key, existing)
            journalError = tr("另一窗口已有未决操作，请核对原意图", "Another window has an unresolved action; review the original intent")
            return
        case .success(.completed(let out, let persisted)):
            again = book.apply(out, to: key)
            journalError = persisted ? nil : tr("未决记录更新失败，请检查本机文件", "Could not update unresolved actions; check local storage")
        }
        if case .unbind = snapshot.intent { if offlineFinished && !offlineRunning { await refresh() } }
        else if again { await refresh() }
    }

    // MARK: 宿主页：下线（单个 / 一组）。老板自己的绑定在 `OfficeReads.hosts(boss:)` 里已经去掉，传进来的都能下线。

    func askOffline(title: String, bindings: [HostBinding]) {
        guard !bindings.isEmpty else { return }
        var seen = Set<String>()
        let once = bindings.filter { seen.insert($0.bindingID).inserted }        // 个人身份最后：它一下线，它担任的岗位邮局就跟着空出来了。
        offlineDraft = OfflineDraft(title: title, bindings: once.filter { $0.position != nil } + once.filter { $0.position == nil })
    }

    private var offlinePhases: [ActionPhase?] { (offlineDraft?.bindings ?? []).map { book.actions["unbind:" + $0.bindingID]?.phase } }
    /// 确认过了（至少有一笔进了账本）。
    var offlineStarted: Bool { offlinePhases.contains { $0 != nil } }
    /// 每一笔都有了结果（没有还在编辑 / 发送中的）。
    var offlineFinished: Bool { offlineStarted && !offlinePhases.contains { $0 == nil || $0 == .sending || $0 == .editing } }
    var hasSendingOffline: Bool { offlineRunning || offlinePhases.contains { $0 == .sending } }

    /// 确认后逐个发：每个绑定一个键、一个意图；结果各自三态显示。
    func confirmOffline() {
        guard let d = offlineDraft, !offlineStarted, !offlineRunning, d.bindings.allSatisfy({ $0.generation != nil }) else { return }
        offlineRunning = true
        for b in d.bindings {
            beginAction("unbind:" + b.bindingID, .unbind(bindingID: b.bindingID, label: b.actor, generation: b.generation))
        }
        Task {
            for b in d.bindings { await performAction("unbind:" + b.bindingID) }
            offlineRunning = false
            await refresh()
        }
    }

    func closeOffline() {
        guard !offlineRunning else { return }
        for b in offlineDraft?.bindings ?? [] { cancelAction("unbind:" + b.bindingID) }
        offlineDraft = nil
    }
}

extension Intent {
    /// 成功后的一句话：照后端返回的事实说，不夸大（accept 中间版 Work 回到进行中，不是完成）。
    func doneText(_ d: WriteDone) -> String {
        switch self {
        case .adminApproval(let enabled):
            return enabled ? tr("管理员审批已启用", "Admin approval enabled") : tr("管理员审批已停用", "Admin approval disabled")
        case .batchWindow(let seconds, _):
            let saved = d.facts["batch_window_seconds"].flatMap(Int.init) ?? seconds
            return tr("已保存 · \(saved) 秒", "Saved · \(saved) seconds")
        case .assistantProfile:
            return tr("已保存临时工设置", "Temporary worker settings saved")
        case .decide:
            let v = d.version.map { tr(" · 版本 \($0)", " · version \($0)") } ?? ""
            if d.facts["already_decided"] == "true" {
                switch d.state {
                case "done": return tr("申请已批准，无需再次处理", "Already approved") + v
                case "refused": return tr("申请已被拒绝", "Already rejected") + v
                default: return tr("申请已结清", "Request already closed") + v
                }
            }
            switch d.state {
            case "done": return tr("已批准", "Approved") + v
            case "refused": return tr("已拒绝", "Rejected") + v
            case "pending": return tr("批准已记录。该申请仍有其他事项待批", "Your approval is recorded. Other items in this request are still pending") + v
            default: return tr("邮局已受理", "Accepted by Office") + v + (d.state.map { " · \($0)" } ?? "")
            }
        case .reply, .compose:
            return tr("已发出", "Sent") + (d.facts["letter_id"].map { " · \($0)" } ?? "")
        case .archive:
            return tr("已归档", "Archived")
        case .takeover:
            return tr("已接手，后续由你负责", "Taken over; you are now responsible")
        case .answerStop(_, let pause):
            return pause ? tr("已暂停该会话承办的 Work，不再发送相关提醒", "The session's Work is paused. No further alerts will be sent")
                         : tr("已通知该会话继续", "The session has been asked to continue")
        case .archiveCompleted:
            guard let count = d.facts["archived_count"].flatMap(Int.init) else { return tr("归档已完成", "Archiving completed") }
            return tr("已归档 \(count) 封", "Archived \(count) \(pl(count, "letter"))")
        case .positionDuties:
            return tr("职责已保存", "Duties saved")
        case .unbind:
            switch d.state {
            case "done": return tr("已下线", "Offline")
            case "pending": return tr("已提交，等待批准", "Submitted, awaiting approval")
            default: return tr("邮局已受理", "Accepted by Office") + (d.state.map { " · \($0)" } ?? "")
            }
        case .pauseMail(_, let paused):
            return paused ? tr("已暂停收信", "Mail paused") : tr("已恢复收信", "Mail resumed")
        case .startWork(_, _, let round):
            return round == true ? tr("这一轮已开始", "Round started") : tr("已开始 Work", "Work started")
        case .cancelWork(_, _, let round):
            return round.map { tr("已取消第 \($0) 轮", "Round \($0) cancelled") } ?? tr("已取消 Work", "Work cancelled")
        case .setUp(let operation):
            return operation.doneText(d.facts["work_ref"])
        case .review(_, _, let dec):
            let v = d.version.map { tr(" · 版本 \($0)", " · version \($0)") } ?? ""
            if dec == .return { return tr("已退回，Work 恢复为进行中", "Returned; Work is Active again") + v }
            return (d.state == "Done" ? tr("已通过，Work 已完成", "Accepted; Work is Done") : tr("本次提交已通过，Work 恢复为进行中", "Submission accepted; Work is Active again")) + v
        }
    }
}
