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
            SettingRow(label: "Telegram", sub: summary) {
                HStack(spacing: 12) {
                    if now?.on == true, now?.paired == false {
                        BoxButton(title: tr("扫码连接", "Scan to connect")) { connecting = true }
                    }
                    Segmented(options: [("on", tr("开启", "On")), ("paused", tr("暂停", "Paused")), ("off", tr("关闭", "Off"))],
                              selection: Binding(get: { now.map(Self.choice) ?? "" }, set: choose),
                              disabled: now == nil ? ["on", "paused", "off"] : now?.paired == true ? [] : ["paused"])
                }
            }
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
            if !s.error.isEmpty { return tr("无法连接 @\(s.bot)：\(s.error)", "Cannot reach @\(s.bot): \(s.error)") }
            return s.paired ? tr("已连接 @\(s.bot)", "Connected to @\(s.bot)") : tr("等待在手机上点击“开始”", "Waiting for Start to be pressed on your phone")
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
        Text(tr("1. 在 Telegram 中搜索 @BotFather，发送 /newbot，并按提示为机器人命名。\n2. 将收到的密钥粘贴到下方。",
                "1. In Telegram, open @BotFather, send /newbot and follow the prompts to name your bot.\n2. Paste the key you receive below."))
            .font(Theme.Font.f14).lineSpacing(4).fixedSize(horizontal: false, vertical: true)
        SecureField(tr("机器人密钥", "Bot key"), text: $token)
            .textFieldStyle(.plain).font(Theme.Font.mono).padding(8)
            .overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair))
            .disabled(sending).onSubmit(connect)
        if !problem.isEmpty {
            Text(problem).font(Theme.Font.small).foregroundStyle(Theme.bad).fixedSize(horizontal: false, vertical: true)
        }
        Text(tr("信件内容将经过 Telegram 服务器。关闭后，密钥会从此 Mac 删除。", "Letters pass through Telegram's servers. Turning this off deletes the key from this Mac."))
            .font(Theme.Font.small).foregroundStyle(Theme.ink3).fixedSize(horizontal: false, vertical: true)
        HStack(spacing: 8) {
            BoxButton(title: sending ? tr("正在连接…", "Connecting…") : tr("连接", "Connect"), primary: true,
                      disabled: sending || key.isEmpty, action: connect)
            BoxButton(title: tr("取消", "Cancel")) { dismiss() }
        }
    }

    @ViewBuilder private func scan(_ status: TelegramStatus) -> some View {
        Text(tr("请用手机扫描二维码，并在打开的对话中点击“开始”。该机器人仅限你的账号使用。",
                "Scan this code with your phone and press Start in the chat that opens. Only your account can use the bot."))
            .font(Theme.Font.f14).fixedSize(horizontal: false, vertical: true)
        if let code = Self.qrCode(status.link) {
            // 二维码固定黑码白底：深色界面里反色后很多相机扫不出来。
            Image(nsImage: code).interpolation(.none).resizable().frame(width: 200, height: 200)
                .padding(12).background(.white).accessibilityLabel(tr("连接二维码", "Connection QR code"))
        }
        if !status.error.isEmpty {
            Text(tr("无法连接 Telegram：\(status.error)", "Cannot reach Telegram: \(status.error)")).font(Theme.Font.small).foregroundStyle(Theme.bad)
        }
        HStack(spacing: 8) {
            if let url = URL(string: status.link) {
                BoxButton(title: tr("在此 Mac 上打开", "Open on this Mac")) { NSWorkspace.shared.open(url) }
            }
            BoxButton(title: tr("稍后连接", "Later")) { dismiss() }
        }
    }

    @ViewBuilder private func connected(_ status: TelegramStatus) -> some View {
        Text(tr("连接成功。@\(status.bot) 将把信件和待批申请发送到你的手机。", "Connected. @\(status.bot) will send letters and pending requests to your phone."))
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
