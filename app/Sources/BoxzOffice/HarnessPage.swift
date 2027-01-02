import SwiftUI
import AppKit
import OfficeClient

/// 每个已登记的原生会话一张卡，按宿主分组。
struct HarnessPage: View {
    @ObservedObject var desk: DeskModel
    @State private var spareOpen: Set<String> = []

    var body: some View {
        ScrollViewReader { proxy in
            PageScaffold {
                PageTitle(title: Page.host.title) { stats }
                PanelBody(panel: desk.hosts) { page in
                    let groups = groupedByHost(page.threads, harness: \.harness)
                    VStack(alignment: .leading, spacing: 0) {
                        if groups.isEmpty {
                            Text(tr("暂无会话", "No sessions")).font(Theme.Font.body).foregroundStyle(Theme.ink3)
                        }
                        ForEach(Array(groups.enumerated()), id: \.element.name) { i, g in section(g, i) }
                    }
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

    private func section(_ g: HostGroup<HostThread>, _ order: Int) -> some View {
        HStack(alignment: .top, spacing: 24) {
            VStack(alignment: .leading, spacing: 4) {
                Text(g.name).font(Theme.Font.sectionTitle).tracking(Theme.Track.blockTitle).lineLimit(2)
                HStack(spacing: 14) {
                    Text(tr("\(g.items.count) 个会话", "\(g.items.count) \(pl(g.items.count, "session"))")).foregroundStyle(Theme.ink2)
                    LineButton(tr("全部下线", "Take all offline")) {
                        desk.askOffline(title: tr("全部下线 · ", "Take all offline · ") + g.name, bindings: g.items.flatMap(\.bindings))
                    }
                }
                .font(Theme.Font.small)
            }
            .padding(.top, 8).frame(width: 236, alignment: .leading)
            sessions(g, on: order % 2 == 1 ? Theme.field : Theme.paper)
        }
        .padding(.vertical, 24).frame(maxWidth: .infinity, alignment: .leading)
        .band(order % 2 == 1 ? Theme.field : Theme.paper)
    }

    /// 管事的会话先摆，一个一块；干活的一个一行；没有岗位的收成一行，点开再看。
    private func sessions(_ g: HostGroup<HostThread>, on ground: Color) -> some View {
        let lead = g.items.filter { $0.positionAddresses.contains { desk.rank($0) != nil } }
        let staff = g.items.filter { !$0.positionAddresses.isEmpty && !$0.positionAddresses.contains { desk.rank($0) != nil } }
        let spare = g.items.filter { $0.positionAddresses.isEmpty }
        let focused = spare.contains { $0.bindings.contains { $0.bindingID == desk.focusBinding } }
        let open = spareOpen.contains(g.name) || focused
        return VStack(alignment: .leading, spacing: 8) {
            if !lead.isEmpty { grid(lead, .lead) }
            if !staff.isEmpty { grid(staff, .staff) }
            if !spare.isEmpty {
                FoldGroup(open: open, paper: ground) { if open { spareOpen.remove(g.name); if focused { desk.focusBinding = nil } } else { spareOpen.insert(g.name) } } head: { fold in
                    FoldRow(open: open, toggle: fold) {
                        Text(tr("未分配的会话", "Unassigned sessions")).font(Theme.Font.small.weight(.semibold))
                        Text("\(spare.count)").font(Theme.Font.count)
                        Spacer(minLength: 0)
                    }
                    .foregroundStyle(Theme.ink2)
                } rows: { grid(spare, .spare).padding(.top, 8) }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func grid(_ items: [HostThread], _ kind: BindingCard.Kind) -> some View {
        LazyVGrid(columns: [GridItem(.adaptive(minimum: 330), spacing: 8, alignment: .topLeading)], alignment: .leading, spacing: kind == .staff ? 0 : 8) {
            ForEach(items) { BindingCard(desk: desk, thread: $0, kind: kind) }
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
    case .some(let h) where !h.isEmpty: h.replacingOccurrences(of: "-", with: " ").capitalized
    default: tr("来源未知", "Unknown source")
    }
}

func groupedByHost<T>(_ all: [T], harness: (T) -> String?) -> [HostGroup<T>] {
    var order: [String] = [], map: [String: [T]] = [:]
    for x in all { let n = hostName(harness(x)); if map[n] == nil { order.append(n) }; map[n, default: []].append(x) }
    return order.map { HostGroup(name: $0, items: map[$0] ?? []) }
}

/// 会话的“…”菜单：组织页、宿主页和这个人的抽屉用同一份。没有在线的会话就置灰。`shown` 是已经摆在旁边的信箱，不用再列。
struct SessionMenu: View {
    @ObservedObject var desk: DeskModel
    let thread: HostThread?
    let shown: [String]

    var body: some View {
        BoxMenu(title: tr("会话操作", "Session actions"), rows: { thread.map(rows) ?? [] }) { active in
            Image(systemName: "ellipsis").frame(width: 28, height: 24)
                .foregroundStyle(active ? Theme.paper : Theme.ink)
                .background(active ? Theme.ink : .clear, ignoresSafeAreaEdges: [])
        }
        .disabled(thread == nil).help(thread == nil ? tr("没有在线的会话", "No session online") : "")
        if let thread { HeldMark(desk: desk, key: "unbind:" + thread.primary.bindingID) }
    }

    func rows(_ thread: HostThread) -> [MenuRow] {
        let personal = Set(thread.bindings.filter { $0.position == nil }.map(\.mailbox)).sorted()
        let place = SessionPlace.find(thread)
        // Nothing tells Office where one that joined by command runs, so there is no window to go to and no waking to pause.
        let ownMail = thread.primary.checksOwnMail
        var rows = ownMail ? [] : [MenuRow(title: place?.title ?? SessionPlace.exact, disabled: place == nil,
                            help: place != nil ? "" : SessionPlace.missing(thread)) { Task { await desk.goToSession(thread) } }]
        rows += (thread.positionAddresses + personal).filter { !shown.contains($0) }.map { address in
            MenuRow(title: personal == [address] ? tr("个人信箱", "Personal inbox") : address) { desk.openSeat(address, mail: personal.contains(address)) }
        }
        if !thread.sessionRef.isEmpty {
            rows.append(MenuRow(title: tr("复制会话编号", "Copy session ID")) {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(thread.sessionRef, forType: .string)
            })
        }
        if !ownMail {
            // Out of quota is the same stop with another reason, so it resumes the same way.
            let held = thread.primary.paused || thread.primary.quotaBlocked
            let pause = Intent.pauseMail(bindingID: thread.primary.bindingID, paused: !held)
            rows.append(MenuRow(title: pause.title) { desk.submit(thread.pauseKey, pause) })
        }
        rows.append(MenuRow(title: tr("下线", "Take offline"), danger: true) {
            desk.askOffline(title: tr("下线 · ", "Take offline · ") + thread.title, bindings: thread.bindings)
        })
        return rows
    }
}

/// 收信停着没有，以及刚才那一下暂停 / 恢复的结果。
struct SessionPause: View {
    @ObservedObject var desk: DeskModel
    let thread: HostThread
    var body: some View {
        MailNote(binding: thread.primary)
        PauseOutcome(desk: desk, thread: thread)
    }
}

/// 暂停或恢复还没成的时候说一声；成了，收信状态自己会变。
struct PauseOutcome: View {
    @ObservedObject var desk: DeskModel
    let thread: HostThread
    var body: some View {
        if case .done? = desk.actions[thread.pauseKey]?.phase {} else { ActionBox(desk: desk, key: thread.pauseKey) }
    }
}

private extension HostThread {
    var pauseKey: String { "pause:" + primary.bindingID }
}

/// 单个会话可有多个可独立收信的地址。
private struct BindingCard: View {
    enum Kind { case lead, staff, spare }
    @ObservedObject var desk: DeskModel
    let thread: HostThread
    let kind: Kind

    var body: some View {
        let binding = thread.primary
        let focused = thread.bindings.contains { $0.bindingID == desk.focusBinding }
        let roles = thread.positionAddresses
        let personal = Set(thread.bindings.filter { $0.position == nil }.map(\.mailbox)).sorted()
        HStack(alignment: .top, spacing: 12) {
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
                        mailbox(address, label: tr("个人信箱", "Personal inbox"), secondary: true, mail: true)
                    }
                }
                if binding.outdated {
                    Text(outdatedText).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                }
                if SessionPlace.hidden(thread) {
                    Text(SessionPlace.noWindow).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                }
                SessionPause(desk: desk, thread: thread)
            }
            Spacer(minLength: 0)
            SessionMenu(desk: desk, thread: thread, shown: roles.isEmpty ? personal : roles)
        }
        .padding(.vertical, kind == .lead ? 12 : 9).padding(.horizontal, 14).frame(maxWidth: .infinity, minHeight: kind == .lead ? 82 : 42, alignment: .topLeading)
        .modifier(Ground(tone: kind == .lead ? (roles.contains(where: desk.isWorking) ? .active : .done) : nil))
        .contentShape(Rectangle()).onTapGesture { desk.openSeat(roles.first ?? binding.mailbox) }
        .overlay(Rectangle().strokeBorder(focused ? Theme.ink : .clear, lineWidth: 2).allowsHitTesting(false))
        .id(thread.id)
    }

    private struct Ground: ViewModifier {
        let tone: Tone?
        @ViewBuilder func body(content: Content) -> some View { if let tone { content.tile(tone) } else { content } }
    }

    private var outdatedText: String {
        switch thread.harness {
        case "pi": tr("邮局版本过旧，请运行 /\u{2060}reload 更新", "Outdated Office version. Run /\u{2060}reload to update")   // keep the command on one line
        case "opencode": tr("邮局版本过旧，请重启 OpenCode 后台服务", "Outdated Office version. Restart the OpenCode service to update")
        case "dsh": tr("邮局版本过旧，请退出并重新打开应用", "Outdated Office version. Quit and reopen the app to update")
        default: tr("邮局版本过旧，请重新打开窗口", "Outdated Office version. Reopen the window to update")
        }
    }

    private func mailbox(_ address: String, label: String, secondary: Bool = false, mail: Bool = false, sessionID: String? = nil) -> some View {
        let delivery = deliveryText(desk.deliveryAutomatic(address), inFlight: desk.deliveryInFlight(address),
                                    unresolved: desk.deliveryUnresolved(address))
        let details = sessionID.map { $0 + "\n" + delivery } ?? delivery
        return Button { desk.openSeat(address, mail: mail) } label: {
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 8) {
                    Text(label).font(secondary ? Theme.Font.small.weight(.semibold) : kind == .lead ? Theme.Font.rowTitle : Theme.Font.button)
                        .lineLimit(1).minimumScaleFactor(0.75).truncationMode(.middle)
                    if !secondary, let rank = desk.rank(address) { Text(rank).font(Theme.Font.small).foregroundStyle(Theme.ink2).fixedSize() }
                    if !secondary, desk.isWorking(address) { Rectangle().fill(kind == .lead ? Theme.accentOn : Theme.accentFlat).frame(width: 10, height: 10).accessibilityHidden(true) }
                }
                let pending = desk.deliveryPending(address)
                if pending != 0 { Text(pendingDeliveryText(pending)).font(Theme.Font.small).foregroundStyle(Theme.ink2) }
            }
            .frame(maxWidth: .infinity, alignment: .leading).contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing()
        .help(details)
    }
}

extension DeskModel {
    /// 这个岗位手上有进行中的 Work。
    func isWorking(_ address: String) -> Bool {
        (projects.value ?? []).contains { p in ProjectSeats.entries(p).contains { $0.party.to == address && ($0.party.activeWorkCount ?? 0) > 0 } }
    }
    /// 管事的：某个项目的经理，或邮局管理员。别的岗位是 nil。
    func rank(_ address: String) -> String? {
        if address == adminApproval.value?.studioAddress { return tr("管理员", "Admin") }
        return (projects.value ?? []).contains { $0.managers.contains { $0.to == address } } ? tr("经理", "Manager") : nil
    }
}
