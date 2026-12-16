import SwiftUI
import AppKit
import CoreImage.CIFilterBuiltins
import OfficeClient

/// 设置页的 Telegram 一行：开启、暂停、关闭，加一句现在连着谁。
struct TelegramSetting: View {
    @ObservedObject var desk: DeskModel
    @State private var status: Panel<TelegramStatus> = .loading
    @State private var connecting = false
    @State private var problem = ""

    var body: some View {
        let now = status.value
        VStack(alignment: .leading, spacing: 0) {
            SettingRow(label: tr("手机收发", "On your phone"), sub: summary) {
                HStack(spacing: 12) {
                    if now?.on == true, now?.paired == false {
                        BoxButton(title: tr("扫码连接", "Scan to connect")) { connecting = true }
                    }
                    Segmented(options: [("on", tr("开启", "On")), ("paused", tr("暂停", "Paused")), ("off", tr("关闭", "Off"))],
                              selection: Binding(get: { now.map(Self.choice) ?? "" }, set: choose),
                              disabled: now == nil ? ["on", "paused", "off"] : now?.paired == true ? [] : ["paused"])
                }
            }
            Text(tr("给你的信和待批的申请会发到你的 Telegram，在那里可以回信、审批、写给某个岗位。内容会经过 Telegram 的服务器。暂停后先不收发，开启再补上；关闭会删掉密钥。",
                    "Your letters and requests also go to your Telegram, where you can reply, decide requests and write to a position. They pass through Telegram's servers. Pausing holds everything until you turn it on again; Off deletes the key."))
                .font(Theme.Font.small).foregroundStyle(Theme.ink3).fixedSize(horizontal: false, vertical: true).padding(.top, 8)
            if !problem.isEmpty {
                Text(problem).font(Theme.Font.small).foregroundStyle(Theme.bad).textSelection(.enabled).padding(.top, 8)
            }
        }
        .task(id: desk.refreshedAt) { await load() }
        .sheet(isPresented: $connecting, onDismiss: { Task { await load() } }) {
            TelegramConnect(desk: desk, status: now?.on == true ? now : nil)
        }
    }

    private var summary: String {
        status.text { s in
            if !s.on { return "" }
            if s.paused { return tr("已暂停 @\(s.bot)", "Paused @\(s.bot)") }
            if !s.error.isEmpty { return tr("@\(s.bot) 连不上：\(s.error)", "@\(s.bot) unreachable: \(s.error)") }
            return s.paired ? tr("已连接 @\(s.bot)", "Connected to @\(s.bot)") : tr("等你在手机上点“开始”", "Waiting for you to press Start")
        }
    }

    private static func choice(_ s: TelegramStatus) -> String { !s.on ? "off" : s.paused ? "paused" : "on" }

    private func choose(_ key: String) {
        problem = ""
        guard let now = status.value, key != Self.choice(now) else { return }
        if key == "on", !now.on {
            connecting = true
            return
        }
        let writes = desk.writes
        Task {
            let result = await Task.detached { key == "off" ? writes.setTelegram(token: "") : writes.pauseTelegram(key == "paused") }.value
            problem = telegramProblem(result) ?? ""
            await load()
        }
    }

    private func load() async {
        let reads = desk.reads
        status = .done(await Task.detached { reads.telegram() }.value)
    }
}

/// 点“开启”弹出：粘贴机器人密钥 → 手机扫码点“开始” → 连上。
private struct TelegramConnect: View {
    @ObservedObject var desk: DeskModel
    @State var status: TelegramStatus?
    @State private var token = ""
    @State private var sending = false
    @State private var problem = ""
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(tr("连接 Telegram", "Connect Telegram")).font(Theme.Font.blockTitle).tracking(Theme.Track.blockTitle)
            Rule(color: Theme.ink)
            if let status { status.paired ? AnyView(connected(status)) : AnyView(scan(status)) } else { enterKey }
        }
        .padding(24).frame(width: 480)
        .foregroundStyle(Theme.ink).background(Theme.paper)
        .task(id: status?.link) {
            // 手机上点了“开始”，这里就跟着变；弹窗一关就不再问。
            let reads = desk.reads
            while let current = status, !current.paired, !Task.isCancelled {
                try? await Task.sleep(for: .seconds(1.5))
                if let next = Panel.done(await Task.detached { reads.telegram() }.value).value { status = next.on ? next : nil }
            }
        }
    }

    @ViewBuilder private var enterKey: some View {
        Text(tr("1. 在 Telegram 里找 @BotFather，发 /newbot，照提示给机器人起名。\n2. 把它给你的密钥粘贴到这里。",
                "1. In Telegram, open @BotFather, send /newbot and name your bot.\n2. Paste the key it gives you here."))
            .font(Theme.Font.f14).lineSpacing(4).fixedSize(horizontal: false, vertical: true)
        SecureField(tr("机器人密钥", "Bot key"), text: $token)
            .textFieldStyle(.plain).font(Theme.Font.mono).padding(8)
            .overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair))
            .disabled(sending).onSubmit(connect)
        if !problem.isEmpty {
            Text(problem).font(Theme.Font.small).foregroundStyle(Theme.bad).fixedSize(horizontal: false, vertical: true)
        }
        HStack(spacing: 8) {
            BoxButton(title: sending ? tr("连接中…", "Connecting…") : tr("连接", "Connect"), primary: true,
                      disabled: sending || key.isEmpty, action: connect)
            BoxButton(title: tr("取消", "Cancel")) { dismiss() }
        }
    }

    @ViewBuilder private func scan(_ status: TelegramStatus) -> some View {
        Text(tr("用手机扫码，在打开的对话里点“开始”。只有你这个账号能用它。",
                "Scan this with your phone and press Start in the chat that opens. Only your account will be able to use it."))
            .font(Theme.Font.f14).fixedSize(horizontal: false, vertical: true)
        if let code = Self.qrCode(status.link) {
            // 二维码固定黑码白底：深色界面里反色后很多相机扫不出来。
            Image(nsImage: code).interpolation(.none).resizable().frame(width: 200, height: 200)
                .padding(12).background(.white).accessibilityLabel(tr("连接二维码", "Connection QR code"))
        }
        if !status.error.isEmpty {
            Text(tr("连不上 Telegram：\(status.error)", "Cannot reach Telegram: \(status.error)")).font(Theme.Font.small).foregroundStyle(Theme.bad)
        }
        HStack(spacing: 8) {
            if let url = URL(string: status.link) {
                BoxButton(title: tr("在这台电脑上打开", "Open on this Mac")) { NSWorkspace.shared.open(url) }
            }
            BoxButton(title: tr("稍后再连", "Later")) { dismiss() }
        }
    }

    @ViewBuilder private func connected(_ status: TelegramStatus) -> some View {
        Text(tr("连上了。@\(status.bot) 会把给你的信和待批的申请发到手机。", "Connected. @\(status.bot) will bring your letters and requests to your phone."))
            .font(Theme.Font.f14).fixedSize(horizontal: false, vertical: true)
        BoxButton(title: tr("完成", "Done"), primary: true) { dismiss() }
    }

    private var key: String { token.trimmingCharacters(in: .whitespacesAndNewlines) }

    private func connect() {
        guard !key.isEmpty, !sending else { return }
        sending = true
        problem = ""
        let writes = desk.writes, reads = desk.reads, key = key
        Task {
            let result = await Task.detached { writes.setTelegram(token: key) }.value
            problem = telegramProblem(result) ?? ""
            if problem.isEmpty {
                token = ""
                status = Panel.done(await Task.detached { reads.telegram() }.value).value
            }
            sending = false
        }
    }

    private static func qrCode(_ text: String) -> NSImage? {
        let filter = CIFilter.qrCodeGenerator()
        filter.message = Data(text.utf8)
        guard let image = filter.outputImage, let code = CIContext().createCGImage(image, from: image.extent) else { return nil }
        return NSImage(cgImage: code, size: image.extent.size)
    }
}

private func telegramProblem(_ result: WriteOutcome) -> String? {
    switch result {
    case .done: nil
    case .refused(_, let message, _, _), .notConnected(let message), .unknown(let message): message
    }
}
