import SwiftUI
import OfficeClient

private struct ContentHeight: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = max(value, nextValue()) }
}

/// 居中的确认框（不是抽屉）：1px ink 描边、无圆角无阴影，后面压一层 scrim。点 scrim 不关（确认类的框不能误关）。
struct ConfirmFrame<Content: View, Footer: View>: View {
    let title: String
    @ViewBuilder let content: Content
    @ViewBuilder let footer: Footer
    @State private var contentH: CGFloat = 0
    var body: some View {
        ZStack {
            Theme.scrim
            VStack(alignment: .leading, spacing: 14) {
                Text(title).font(Theme.Font.blockTitle).tracking(Theme.Track.blockTitle)
                Rule(color: Theme.ink)
                // 内容不超过 420 就贴着内容高；超过才滚动（量一次内容高度）
                ScrollView(showsIndicators: false) {
                    VStack(alignment: .leading, spacing: 0) { content }.frame(maxWidth: .infinity, alignment: .leading)
                        .background(GeometryReader { g in Color.clear.preference(key: ContentHeight.self, value: g.size.height) })
                }
                .frame(height: min(contentH, 420))
                .onPreferenceChange(ContentHeight.self) { contentH = $0 }
                HStack(spacing: 8) { footer }
            }
            .padding(24).frame(maxWidth: 560)
            .background(Theme.paper, ignoresSafeAreaEdges: [])
            .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair))
            .padding(32)
        }
    }
}

/// 做之前问一句。`field` 不是 nil 就再带一个输入框。
struct Confirmation {
    let title: String, message: String, button: String
    var field: (label: String, text: String)?
    let action: @MainActor (String) -> Void
}

struct ConfirmBox: View {
    @ObservedObject var desk: DeskModel
    let ask: Confirmation
    @State private var text: String
    init(desk: DeskModel, ask: Confirmation) {
        self.desk = desk; self.ask = ask
        _text = State(initialValue: ask.field?.text ?? "")
    }
    var body: some View {
        ConfirmFrame(title: ask.title) {
            Text(ask.message).font(Theme.Font.body).foregroundStyle(Theme.ink2).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            if let field = ask.field {
                TextField(field.label, text: $text).textFieldStyle(.plain).font(Theme.Font.body).padding(10)
                    .overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair)).padding(.top, 12)
            }
        } footer: {
            BoxButton(title: ask.button, primary: true) { desk.confirmation = nil; ask.action(text) }.keyboardShortcut(.defaultAction)
            BoxButton(title: tr("取消", "Cancel")) { desk.confirmation = nil }.keyboardShortcut(.cancelAction)
        }
    }
}

/// 宿主页"全部下线 / 下线"：先列出会下线的绑定；确认后逐个发 request.create(kind=unbind)，每一项按回执逐条显示。
struct OfflineConfirm: View {
    @ObservedObject var desk: DeskModel
    let draft: OfflineDraft

    var body: some View {
        ConfirmFrame(title: draft.title) {
            if !desk.offlineStarted {
                Text(tr("下线后，这些会话将不再接收信件，其岗位变为空缺。信件和未完成的 Work 会保留，由接任者继续处理。对话本身不会关闭。",
                        "These sessions will no longer receive mail, and their positions become vacant. Letters and open Work are kept for the next holder. The conversations themselves stay open."))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3).fixedSize(horizontal: false, vertical: true).padding(.bottom, 6)
            }
            if draft.bindings.contains(where: { $0.generation == nil }) { Text(tr("会话信息不完整，请刷新后再试", "Session details are incomplete; refresh and try again")).font(Theme.Font.small) }
            if desk.offlineStarted { tally.padding(.bottom, 8) }
            // 一个会话一行；它的个人信箱和每个岗位各有一份回执，分别列在下面。
            ForEach(HostThread.derive(draft.bindings)) { thread in
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 10) {
                        Text(thread.addresses.map(desk.seatName).joined(separator: " · ")).font(Theme.Font.bodyBold).lineLimit(1)
                        Text(hostName(thread.primary.harness)).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                    ForEach(thread.bindings) { b in
                        if let a = desk.actions["unbind:" + b.bindingID] {
                            if thread.bindings.count > 1 { Text(desk.seatName(b.mailbox)).font(Theme.Font.small).foregroundStyle(Theme.ink3) }
                            status(a, "unbind:" + b.bindingID)
                        }
                    }
                    if desk.offlineFinished, thread.bindings.contains(where: isOnline) {
                        Text(tr("仍在线", "Still online")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                }
                .padding(.vertical, 10).frame(maxWidth: .infinity, alignment: .leading)
                .overlay(alignment: .bottom) { Rule() }
            }
        } footer: {
            if !desk.offlineStarted {
                BoxButton(title: tr("确认下线", "Confirm"), primary: true, disabled: draft.bindings.contains { $0.generation == nil }) { desk.confirmOffline() }
                BoxButton(title: tr("取消", "Cancel")) { desk.closeOffline() }
            } else {
                BoxButton(title: tr("关闭", "Close"), disabled: !desk.offlineFinished && desk.hasSendingOffline) { desk.closeOffline() }
            }
        }
    }

    /// 重读后这个绑定还在活动列表里吗（以后端重读为准）。
    private func isOnline(_ b: HostBinding) -> Bool {
        desk.hosts.value?.bindings.contains { $0.bindingID == b.bindingID } == true
    }

    /// 按每项的确切回执分类。
    private var tally: some View {
        // 按会话数：全办完才算一个"已下线"，否则算它还没办完的那几份。
        let counts = OfflineSummary(phases: HostThread.derive(draft.bindings).flatMap { thread in
            let all = thread.bindings.map { desk.actions["unbind:" + $0.bindingID]?.phase }
            let open = all.filter { OfflineSummary(phases: [$0]).done == 0 }
            return open.isEmpty ? Array(all.prefix(1)) : open
        })
        let parts = [(counts.done, tr("已下线", "Offline")), (counts.pending, tr("待批准", "Pending")), (counts.accepted, tr("已受理", "Accepted")),
                     (counts.refused, tr("已拒绝", "Rejected")), (counts.unknown, tr("未知", "Unknown")), (counts.sending, tr("发送中", "Sending")),
                     (counts.unsent, tr("未发送", "Not sent"))]
        return Text(parts.filter { $0.0 > 0 }.map { "\($0.1) \($0.0)" }.joined(separator: " · "))
            .font(Theme.Font.small.weight(.semibold)).monospacedDigit()
    }

    @ViewBuilder private func status(_ a: ActionState, _ key: String) -> some View {
        HStack(spacing: 10) {
            PhaseLine(phase: a.phase, intent: a.intent)
            switch a.phase {
            case .unknown, .notConnected: BoxButton(title: tr("重试", "Retry")) { desk.confirmAction(key) }
            default: EmptyView()
            }
        }
    }
}

/// 每项只按后端确切回执分类；缺少状态不冒称已下线。
struct OfflineSummary {
    var done = 0, pending = 0, accepted = 0, refused = 0, unknown = 0, sending = 0, unsent = 0
    init(phases: [ActionPhase?]) {
        for phase in phases {
            switch phase {
            case .done(let result):
                switch result.state { case "done": done += 1; case "pending": pending += 1; default: accepted += 1 }
            case .refused, .versionChanged: refused += 1
            case .unknown: unknown += 1
            case .sending: sending += 1
            default: unsent += 1
            }
        }
    }
}
