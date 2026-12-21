import SwiftUI
import AppKit
import OfficeClient

/// 本机偏好（只存在本机 UserDefaults，不碰后端）。
enum Prefs {
    static let appearanceKey = "appearance"     // system | light | dark
    static let languageKey = "uiLanguage"       // zh | en

    @MainActor static func applyAppearance() {
        switch UserDefaults.standard.string(forKey: appearanceKey) {
        case "light": NSApp.appearance = NSAppearance(named: .aqua)
        case "dark": NSApp.appearance = NSAppearance(named: .darkAqua)
        default: NSApp.appearance = nil
        }
    }
}

/// Settings：管理员审批、界面语言和主题。
/// 版式取自设计稿 H-设置：每节一条 1px ink 顶线，节标题 28px，行 1px 线、最小 56 高。
struct SettingsPage: View {
    @ObservedObject var desk: DeskModel
    @AppStorage(Prefs.appearanceKey) private var appearance = "system"
    @State private var batchDraft: (expected: Int, text: String)?
    @State private var assistantDraft: String?
    @State private var assistantHostDraft: String?
    @State private var assistantEffortDraft: String?
    private let batchAction = "batch-window"
    private let assistantAction = "assistant-profile"

    var body: some View {
        PageScaffold {
                PageTitle(title: Page.settings.title) { EmptyView() }
                section(tr("管理员审批", "Admin approval")) {
                    row(tr("现任管理员", "Current admin"), sub: nil) { Text(adminHolderText).font(Theme.Font.body).foregroundStyle(Theme.ink2) }
                    row(tr("审批开关", "Approval switch"), sub: nil) {
                        HStack(spacing: 12) {
                            Segmented(options: [("on", tr("在岗", "On duty")), ("off", tr("停用", "Off"))],
                                      selection: Binding(get: { desk.adminApproval.value?.switchKey ?? "" }, set: { key in
                                          guard key != desk.adminApproval.value?.switchKey else { return }
                                          desk.beginAction("admin-approval", .adminApproval(enabled: key == "on"))
                                      }),
                                      disabled: approvalButtonsDisabled)
                        }
                    }
                    ActionBox(desk: desk, key: "admin-approval")
                    if desk.adminApproval.value?.hasApprover == false {
                        row(tr("管理员会话", "Admin session"), sub: nil) {
                            Text(tr("请先让一个会话担任管理员", "Assign an admin session first"))
                                .font(Theme.Font.body).foregroundStyle(Theme.ink2)
                        }
                    }
                }
                section(tr("投递", "Delivery")) {
                    row(tr("攒信时间", "Batch window"), sub: nil) {
                        if let current = desk.batchWindowSeconds {
                            batchWindowField(current)
                        } else {
                            Text(tr("当前不可用", "Unavailable")).font(Theme.Font.body).foregroundStyle(Theme.ink3)
                        }
                    }
                    if desk.batchWindowSeconds != nil {
                        Text(tr("新信先攒这么久，再一起送。填 0 就马上送。", "New letters wait this long, then arrive together. Set to 0 to send at once."))
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.top, 8)
                    }
                    ActionBox(desk: desk, key: batchAction)
                }
                .onChange(of: batchDraft?.text) { _, text in if text != nil { desk.cancelAction(batchAction) } }
                .onChange(of: desk.batchWindowSeconds) { batchDraft = nil }
                if let profile = desk.assistantProfile {
                    section(tr("临时工", "Temporary worker")) {
                        assistantSettings(profile)
                        ActionBox(desk: desk, key: assistantAction)
                    }
                    .onChange(of: [assistantHostDraft, assistantDraft, assistantEffortDraft]) { desk.cancelAction(assistantAction) }
                }
                section("Telegram") { TelegramSetting(desk: desk) }
                section(tr("界面", "Interface")) {
                    row(tr("语言", "Language"), sub: nil) {
                        Segmented(options: [("zh", "中文"), ("en", "English")],
                                  selection: Binding(get: { desk.lang.rawValue }, set: { desk.setLocale(Lang(rawValue: $0) ?? .zh) }))
                    }
                    if let localeError = desk.localeError {
                        Text(localeError)
                            .font(Theme.Font.small).foregroundStyle(Theme.bad)
                            .textSelection(.enabled).padding(.bottom, 8)
                    }
                    row(tr("主题", "Theme"), sub: nil) {
                        Segmented(options: [("system", tr("跟随系统", "System")), ("light", tr("浅色", "Light")), ("dark", tr("深色", "Dark"))], selection: $appearance)
                    }
                }
                .onChange(of: appearance) { _ in Prefs.applyAppearance() }
                if let office = InstalledOffice(home: desk.socket.home) {
                    section(tr("安装", "Installation")) { InstallSetting(office: office) }
                }
        }
    }

    @ViewBuilder private func assistantSettings(_ profile: AssistantProfile) -> some View {
        let host = assistantHostDraft ?? profile.host
        let model = host.isEmpty ? "" : (assistantDraft ?? profile.model).trimmingCharacters(in: .whitespacesAndNewlines)
        let effort = host.isEmpty ? "" : assistantEffortDraft ?? profile.effort
        let waiting = desk.book.unresolved[assistantAction]
        row(tr("宿主", "Host"), sub: nil) {
            let missing = host.isEmpty || desk.assistantHosts.contains(host) ? [] : [host]
            BoxPicker(title: tr("宿主", "Host"), selection: Binding(get: { host }, set: { value in
                assistantHostDraft = value
                assistantDraft = value == profile.host ? profile.model : ""
                assistantEffortDraft = value == profile.host ? profile.effort : ""
            }), options: [("", tr("关闭", "Off"))] + desk.assistantHosts.map { ($0, hostName($0)) }
                + missing.map { ($0, hostName($0) + tr("（未安装）", " (uninstalled)")) })
            .disabled(waiting != nil)
        }
        if !host.isEmpty {
            row(tr("模型", "Model"), sub: nil) {
                TextField(["pi", "opencode", "dsh"].contains(host) ? "provider/model" : tr("模型 ID", "Model ID"), text: Binding(get: { assistantDraft ?? profile.model },
                                                         set: { assistantDraft = $0 }))
                    .textFieldStyle(.plain).font(Theme.Font.mono).padding(8).frame(width: 270)
                    .overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair))
                    .disabled(waiting != nil)
            }
            row(tr("思考强度", "Thinking level"), sub: nil) {
                let levels = ["low", "medium", "high", "xhigh", "max"]
                BoxPicker(title: tr("思考强度", "Thinking level"),
                          selection: Binding(get: { effort }, set: { assistantEffortDraft = $0 }),
                          options: [("", tr("模型默认", "Model default"))]
                              + (levels + (effort.isEmpty || levels.contains(effort) ? [] : [effort])).map { ($0, $0) })
                    .disabled(waiting != nil)
            }
        }
        if !host.isEmpty {
            Text(tr("这里是默认。它没额度时，项目经理派活可以另指定一个。模型没有这档思考强度，就用最接近的。", "This is the default. If it runs out of quota, a project manager can name another one. If the model lacks this thinking level, the nearest one is used."))
                .font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.top, 8)
        }
        HStack {
            Spacer()
            if desk.book.isHeld(assistantAction), let waiting {
                BoxButton(title: tr("查看未决操作", "View unresolved save")) {
                    desk.beginAction(assistantAction, waiting.intent)
                }
            } else {
                BoxButton(title: tr("保存", "Save"), disabled: waiting != nil
                          || (host == profile.host && model == profile.model && effort == profile.effort)
                          || (!host.isEmpty && (model.isEmpty || !desk.assistantHosts.contains(host)))) {
                    desk.beginAction(assistantAction, .assistantProfile(host: host, model: model, effort: effort))
                    if desk.actions[assistantAction]?.phase == .editing { desk.confirmAction(assistantAction) }
                }
            }
        }.padding(.vertical, 10)
    }

    private func batchWindowField(_ current: Int) -> some View {
        let value = Int((batchDraft?.text ?? String(current)).trimmingCharacters(in: .whitespaces))
        let waiting = desk.book.unresolved[batchAction]
        return HStack(spacing: 10) {
            TextField("", text: Binding(
                get: { batchDraft?.text ?? String(current) },
                set: { batchDraft = (batchDraft?.expected ?? current, $0) }
            ))
            .accessibilityLabel(tr("攒信秒数", "Batch window in seconds"))
            .textFieldStyle(.plain).font(Theme.Font.mono)
            .multilineTextAlignment(.trailing)
            .padding(8).frame(width: 88)
            .overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair))
            .disabled(waiting != nil)
            Text(tr("秒", "sec")).font(Theme.Font.body).foregroundStyle(Theme.ink2)
            if desk.book.isHeld(batchAction), let waiting {
                BoxButton(title: tr("查看未决操作", "View unresolved save")) {
                    desk.beginAction(batchAction, waiting.intent)
                }
            } else {
                BoxButton(title: tr("保存", "Save"),
                          disabled: value == nil || (value ?? -1) < 0 || value == current || waiting != nil) {
                    guard let value else { return }
                    desk.beginAction(batchAction, .batchWindow(seconds: value, expected: batchDraft?.expected ?? current))
                    if desk.actions[batchAction]?.phase == .editing { desk.confirmAction(batchAction) }
                }
            }
        }
    }

    private var approvalButtonsDisabled: Set<String> {
        if desk.adminApproval.value?.switchOn == nil || desk.actions["admin-approval"] != nil {
            return ["on", "off"]
        }
        return desk.adminApproval.value?.hasApprover == true ? [] : ["on"]
    }

    /// 现任管理员：lookup 读到的 holder 过 PersonLabel；岗位在但没人持有写"空缺"，读失败写"未知 / 没连上"。
    private var adminHolderText: String {
        switch desk.adminHolder {
        case .done(.ok(let h)):
            guard let h, !h.isEmpty else { return tr("空缺", "Vacant") }
            let l = PersonLabel.resolve(h, holders: desk.holders, context: .person)
            return l.shortID.map { l.title + " · " + $0 } ?? l.title
        default: return desk.adminHolder.text { _ in "" }
        }
    }

    private func section<C: View>(_ title: String, @ViewBuilder _ content: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Rectangle().fill(Theme.ink).frame(height: Theme.Line.hair)
            Text(title).font(Theme.Font.sectionTitle).tracking(Theme.Track.blockTitle).padding(.top, 14)
            content()
        }
        .padding(.top, 42)
    }

    private func row<C: View>(_ label: String, sub: String?, @ViewBuilder _ trailing: () -> C) -> some View {
        SettingRow(label: label, sub: sub) { trailing() }
    }
}

struct SettingRow<C: View>: View {
    let label: String
    let sub: String?
    @ViewBuilder let trailing: C
    var body: some View {
        HStack(spacing: 0) {
            Text(label).font(Theme.Font.bodyBold).frame(width: 198, alignment: .leading)
            if let sub { Text(sub).font(Theme.Font.f14).foregroundStyle(Theme.ink2) }
            Spacer(minLength: 16)
            trailing
        }
        .frame(minHeight: 70)
        .overlay(alignment: .bottom) { Rule() }
    }
}

/// 分段按钮（设计稿 .seg）：44 高，选中的是 ink 实心。
struct Segmented: View {
    let options: [(String, String)]
    @Binding var selection: String
    var disabled: Set<String> = []
    var body: some View {
        HStack(spacing: 6) {
            ForEach(options, id: \.0) { key, title in
                let on = selection == key
                Button { selection = key } label: {
                    Text(title).font(Theme.Font.button).padding(.horizontal, 16).frame(minWidth: 44, minHeight: Theme.control)
                        .foregroundStyle(on ? Theme.onKey : Theme.ink)
                        .background(on ? Theme.keyOn : .clear, ignoresSafeAreaEdges: [])
                        .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair))
                }
                .buttonStyle(.plain).focusRing().disabled(disabled.contains(key)).opacity(disabled.contains(key) ? 0.45 : 1)
            }
        }
    }
}
