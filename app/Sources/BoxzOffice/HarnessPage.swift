import SwiftUI
import AppKit
import OfficeClient

/// 每个已登记的原生会话一张卡，按宿主分组。
struct HarnessPage: View {
    @ObservedObject var desk: DeskModel

    var body: some View {
        ScrollViewReader { proxy in
            PageScaffold {
                PageTitle(title: Page.host.title) { stats }
                PanelBody(panel: desk.hosts) { page in
                    let groups = groupedByHost(page.threads, harness: \.harness)
                    VStack(alignment: .leading, spacing: 28) {
                        if groups.isEmpty {
                            Text(tr("暂无会话", "No sessions")).font(Theme.Font.body).foregroundStyle(Theme.ink3)
                        }
                        ForEach(groups, id: \.name) { g in section(g) }
                    }
                    .padding(.top, 24)
                }
                ReadAt(desk: desk).padding(.top, 40)
            }
            .onAppear { scroll(proxy) }
            .onChange(of: desk.hosts.value?.threads) { scroll(proxy) }
        }
    }

    private func scroll(_ proxy: ScrollViewProxy) {
        guard let f = desk.focusBinding,
              let thread = desk.hosts.value?.threads.first(where: { $0.bindings.contains { $0.bindingID == f } }) else { return }
        DispatchQueue.main.async { withAnimation { proxy.scrollTo(thread.id, anchor: .center) } }
    }

    // MARK: 统计
    @ViewBuilder private var stats: some View {
        Stat(value: desk.hosts.text { "\($0.threads.count)" }, label: tr("会话", "Sessions"))
    }

    // MARK: 分组

    private func section(_ g: HostGroup<HostThread>) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Rule(color: Theme.ink)
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                Text(g.name).font(Theme.Font.sectionTitle).tracking(Theme.Track.blockTitle)
                Text(tr("\(g.items.count) 个会话", "\(g.items.count) \(pl(g.items.count, "session"))")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                Spacer(minLength: 0)
                BoxButton(title: tr("全部下线", "Take all offline")) {
                    desk.askOffline(title: tr("全部下线 · ", "Take all offline · ") + g.name, bindings: g.items.flatMap(\.bindings))
                }
            }
            .padding(.top, 12).padding(.bottom, 12)
            LazyVGrid(columns: [GridItem(.adaptive(minimum: 210, maximum: 310), spacing: 12, alignment: .topLeading)], alignment: .leading, spacing: 10) {
                ForEach(g.items) { BindingCard(desk: desk, thread: $0) }
            }
        }
    }
}

/// 按宿主分组：宿主页和用量页共用（首次出现的顺序）。harness 缺 = "来源未知"。
struct HostGroup<T> { let name: String; let items: [T] }

func hostName(_ harness: String?) -> String {
    switch harness?.lowercased() {
    case "opencode": "OpenCode"
    case "codex": "Codex"
    case "claude": "Claude"
    case "pi": "Pi"
    case "dsh": "DeepSeek Harness"
    case "agy": "Antigravity CLI"
    case "temporary": tr("临时工", "Temporary workers")
    case .some(let h) where !h.isEmpty: h
    default: tr("来源未知", "Unknown source")
    }
}

func groupedByHost<T>(_ all: [T], harness: (T) -> String?) -> [HostGroup<T>] {
    var order: [String] = [], map: [String: [T]] = [:]
    for x in all { let n = hostName(harness(x)); if map[n] == nil { order.append(n) }; map[n, default: []].append(x) }
    return order.map { HostGroup(name: $0, items: map[$0] ?? []) }
}

/// 单个会话可有多个可独立收信的地址。
private struct BindingCard: View {
    @ObservedObject var desk: DeskModel
    let thread: HostThread

    var body: some View {
        let binding = thread.primary
        let focused = thread.bindings.contains { $0.bindingID == desk.focusBinding }
        let roles = thread.positionAddresses
        let personal = Set(thread.bindings.filter { $0.position == nil }.map(\.mailbox)).sorted()
        HStack(alignment: .top, spacing: 8) {
            VStack(alignment: .leading, spacing: 6) {
                if roles.isEmpty {
                    let label = tr("未分配", "Unassigned")
                    let suffix = thread.sessionRef.isEmpty ? "" : " · " + String(thread.title.suffix(6))
                    mailbox(binding.mailbox, label: label + suffix, secondary: true, sessionID: thread.title)
                } else {
                    ForEach(roles, id: \.self) { address in
                        mailbox(address, label: address)
                    }
                    ForEach(personal.filter { (desk.deliveryPending($0) ?? 0) > 0 }, id: \.self) { address in
                        mailbox(address, label: tr("个人信箱", "Personal inbox"), secondary: true)
                    }
                }
                if binding.paused {
                    Text(tr("已暂停收信", "Mail paused")).font(Theme.Font.small).foregroundStyle(Theme.bad)
                } else if binding.quotaBlocked {
                    Text(tr("额度用完", "Quota exhausted")).font(Theme.Font.small).foregroundStyle(Theme.bad)
                }
                if binding.outdated {
                    Text(outdatedText).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                }
                if case .done? = desk.actions[pauseKey]?.phase {} else { ActionBox(desk: desk, key: pauseKey) }
            }
            Spacer(minLength: 0)
            BoxMenu(title: tr("会话操作", "Session actions"), rows: actions(roles: roles, personal: personal)) { active in
                Image(systemName: "ellipsis").frame(width: 28, height: 24)
                    .foregroundStyle(active ? Theme.paper : Theme.ink)
                    .background(active ? Theme.ink : .clear, ignoresSafeAreaEdges: [])
            }
            HeldMark(desk: desk, key: "unbind:" + binding.bindingID)
        }
        .padding(12).frame(maxWidth: .infinity, alignment: .leading)
        .overlay(Rectangle().strokeBorder(focused ? Theme.ink : Theme.wire,
                                          lineWidth: focused ? 2 : Theme.Line.hair).allowsHitTesting(false))
        .id(thread.id)
    }

    private var pauseKey: String { "pause:" + thread.primary.bindingID }

    private var outdatedText: String {
        switch thread.harness {
        case "pi": tr("旧版邮局，输入 /\u{2060}reload 更新", "Old Office version, run /\u{2060}reload to update")   // keep the command on one line
        case "opencode": tr("旧版邮局，重启 OpenCode 后台服务后更新", "Old Office version, restart the OpenCode service to update")
        case "dsh": tr("旧版邮局，退出应用重开后更新", "Old Office version, quit and reopen the app to update")
        default: tr("旧版邮局，重开窗口后更新", "Old Office version, reopen the window to update")
        }
    }

    private func actions(roles: [String], personal: [String]) -> [MenuRow] {
        var rows = roles.isEmpty ? [] : personal.map { address in
            MenuRow(title: personal.count == 1 ? tr("个人信箱", "Personal inbox") : address) { desk.openSeat(address) }
        }
        if !thread.sessionRef.isEmpty {
            rows.append(MenuRow(title: tr("复制会话编号", "Copy session ID")) {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(thread.sessionRef, forType: .string)
            })
        }
        let pause = Intent.pauseMail(bindingID: thread.primary.bindingID, paused: !thread.primary.paused)
        rows.append(MenuRow(title: pause.title) { desk.submit(pauseKey, pause) })
        rows.append(MenuRow(title: tr("下线", "Take offline"), danger: true) {
            desk.askOffline(title: tr("下线 · ", "Take offline · ") + thread.title, bindings: thread.bindings)
        })
        return rows
    }

    private func mailbox(_ address: String, label: String, secondary: Bool = false, sessionID: String? = nil) -> some View {
        let delivery = deliveryText(desk.deliveryAutomatic(address), inFlight: desk.deliveryInFlight(address),
                                    unresolved: desk.deliveryUnresolved(address))
        let details = sessionID.map { $0 + "\n" + delivery } ?? delivery
        return Button { desk.openSeat(address) } label: {
            VStack(alignment: .leading, spacing: 2) {
                Text(label).font(secondary ? Theme.Font.small.weight(.semibold) : Theme.Font.rowTitle)
                    .lineLimit(1).minimumScaleFactor(0.75).truncationMode(.middle)
                Text(pendingDeliveryText(desk.deliveryPending(address)))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
            .frame(maxWidth: .infinity, alignment: .leading).contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing()
        .help(details)
    }
}
