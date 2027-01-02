import AppKit
import SwiftUI
import OfficeClient

/// 这台 Mac 上的 Skill 和 MCP：一行一个，一列一个工具；平时只有名字，点开在原地看简介，再点“详情”到右侧。
struct ResourcesPage: View {
    @ObservedObject var desk: DeskModel
    @ObservedObject var model: ResourcesModel
    @ObservedObject var shared: SharedToolsModel

    /// 各列多宽，跟着窗口走。搜索框、件数、分组标题和每一行都用它，所以上下对得齐。
    @State private var grid = ListGrid(room: 1000)

    init(desk: DeskModel) {
        self.desk = desk
        model = desk.resources
        shared = desk.sharedTools
    }

    var body: some View {
        PageScaffold {
            PageTitle(title: Page.resources.title) {
                HStack(alignment: .bottom, spacing: Theme.statGap) {
                    KindTab(value: onCount("skill"), label: tr("已启用 Skill", "Skills enabled"), on: model.kind == "skill") { model.kind = "skill" }
                    KindTab(value: onCount("mcp"), label: tr("已启用 MCP", "MCP servers enabled"), on: model.kind == "mcp") { model.kind = "mcp" }
                    KindTab(value: shared.list.text { "\($0.items.filter(\.enabled).count)" }, label: tr("已启用共享工具", "Shared tools enabled"), on: showsShared) { model.kind = "shared" }
                }
            }
            VStack(alignment: .leading, spacing: 0) {
                top
                if model.kind == "mcp" { ScanResult(model: model) }
                if showsShared { SharedToolTable(desk: desk, model: shared, query: model.query, grid: grid) }
                else { PanelBody(panel: model.inventory) { list in table(list) } }
            }
            .frame(minWidth: 0, maxWidth: .infinity, alignment: .topLeading)
            .onGeometryChange(for: CGFloat.self) { $0.size.width } action: { grid = ListGrid(room: $0) }
        }
        .onAppear {
            model.settle()
            model.load()
            shared.load()
        }
        .onChange(of: model.kind) { if showsShared { shared.load() } }
    }

    private var top: some View {
        HStack(alignment: .bottom, spacing: 0) {
            VStack(alignment: .leading, spacing: 8) {
                // 点完开关或刷新后的结果。放在搜索框上面的空处，两行也只往上长，下面的列表不往下跳。
                Text(outcome).font(Theme.Font.small).foregroundStyle(failed ? Theme.bad : Theme.ink).lineLimit(2).textSelection(.enabled).help(outcome)
                    .fixedSize(horizontal: false, vertical: true).frame(maxWidth: .infinity, alignment: .leading).frame(height: 18, alignment: .bottomLeading)
                SearchField(prompt: tr("搜索名称或用途", "Name or purpose"), text: $model.query, width: grid.name - 3)
            }
            .frame(width: grid.name, alignment: .leading)
            Spacer(minLength: 0)
            if !showsShared, let list = model.inventory.value {
                let rows = ResourceEntry.rows(list.items(ofKind: model.kind))
                Coverage(rows: rows, width: grid.tool(resourceHosts(rows).count))
            }
        }
        .padding(.top, 14).padding(.bottom, showsShared ? 14 : 0)
    }

    private var showsShared: Bool { model.kind == "shared" }
    private var failed: Bool { showsShared ? shared.error != nil : model.error != nil }
    private var outcome: String {
        if showsShared { return shared.error ?? shared.notice ?? "" }
        return model.scanning ? tr("正在检查本机 MCP…", "Checking local MCP servers…") : model.error ?? model.notice ?? ""
    }

    private func onCount(_ kind: String) -> String {
        model.inventory.text { list in "\(ResourceEntry.rows(list.items(ofKind: kind)).filter { $0.item.spread != .off }.count)" }
    }

    // MARK: 列表

    @ViewBuilder private func table(_ list: NativeResourceInventory) -> some View {
        let all = ResourceEntry.rows(list.items(ofKind: model.kind))
        let rows = all.filter { $0.item.matches(model.query) }
        let searching = !model.query.trimmingCharacters(in: .whitespaces).isEmpty
        let tools = resourceHosts(all)
        let sections = ResourceSections(rows, since: list.usedSince, now: Date().timeIntervalSince1970, held: model.held), confined = confinedSkills(list.items)
        if rows.isEmpty {
            Text(searching ? tr("无匹配结果", "No matches")
                 : model.kind == "mcp" ? (model.scanReport == nil ? tr("点右上角的“刷新”，查找本机 MCP", "Click Refresh at the top right to look for local MCP servers")
                                          : tr("未发现本机 MCP", "No local MCP servers found"))
                 : tr("未发现 Skill", "No Skills found"))
                .font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.vertical, 20)
        } else {
            // 工具名写在展开的组的标题里；一组都没展开，就写在第一组。
            let anyOpen = searching || sections.shows(.on) && model.onOpen || sections.shows(.unused) && model.unusedOpen || sections.shows(.off) && model.offOpen
            VStack(alignment: .leading, spacing: 0) {
                if sections.shows(.on) {
                    fold(model.kind == "skill" ? tr("在用", "In use") : tr("已启用", "Enabled"), .on, count: sections.count[.on] ?? 0, sections.on, tools, confined, open: $model.onOpen, searching: searching, named: !anyOpen)
                }
                if sections.shows(.unused) {
                    fold(sections.known ? tr("近 14 天未使用", "Not used in the last 14 days") : tr("暂无使用记录", "No recorded use"), .unused, count: sections.count[.unused] ?? 0,
                         sections.unused, tools, confined, open: $model.unusedOpen, searching: searching, named: !anyOpen && !sections.shows(.on))
                }
                if sections.shows(.off) {
                    fold(tr("已停用", "Disabled"), .off, count: sections.count[.off] ?? 0, sections.off, tools, confined, open: $model.offOpen, searching: searching, named: !anyOpen && !sections.shows(.on) && !sections.shows(.unused))
                }
            }
        }
    }

    /// 一组一个标题，往下滑时留在顶栏下面，随时能收起；工具名写在标题里，滑到哪里都看得见是哪一列。
    private func fold(_ title: String, _ part: ResourceSections.Part, count: Int, _ rows: [ResourceEntry], _ tools: [String],
                      _ confined: Set<String>, open: Binding<Bool>, searching: Bool, named: Bool) -> some View {
        let shown = searching || open.wrappedValue
        return FoldGroup(open: shown, ruled: false) { if !searching { model.settle(); open.wrappedValue.toggle() } } head: { fold in
            HStack(spacing: 0) {
                FoldRow(open: shown, toggle: fold) {
                    HStack(alignment: .firstTextBaseline, spacing: 7) {
                        Text("\(count)").font(Theme.Font.loadSmall).tracking(-0.4)
                        Text(title).font(Theme.Font.head).lineLimit(1)
                    }
                    .foregroundStyle(part == .on ? Theme.ink : Theme.ink2)
                    Spacer(minLength: 0)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                if shown || named {
                    ForEach(tools, id: \.self) { tool in
                        Text(shortHost(tool)).lineLimit(1).minimumScaleFactor(0.8).frame(width: grid.tool(tools.count), alignment: .leading)
                    }
                    Color.clear.frame(width: ListGrid.toggle, height: 1)
                }
            }
            .font(Theme.Font.small).foregroundStyle(Theme.ink2).frame(height: 46)
            .overlay(alignment: .bottom) { if shown && part != .on { Rule(color: Theme.wire).offset(y: Theme.Line.hair) } }
        } rows: {
            LazyVStack(alignment: .leading, spacing: 0) {
                // 同一个 Skill 开关后会换段。段名编进编号里，不然懒加载的列表会接着显示它换段前的样子。
                ForEach(rows, id: \.[section: title]) { entry in
                    ResourceLine(entry: entry, part: part, tools: tools, confined: entry.versions.contains { confined.contains($0.id) },
                                 byPurpose: searching && !entry.item.name.localizedCaseInsensitiveContains(model.query.trimmingCharacters(in: .whitespaces)), grid: grid, model: model) {
                        // 在列表里点过的归位；没点过的留住，在抽屉里开关后关上抽屉，它还在原处。
                        let clicked = model.held[entry.id] != nil
                        model.settle()
                        if !clicked { model.hold(entry, part) }
                        desk.drawer = .resource(entry.id, name: entry.item.name)
                    }
                }
                Color.clear.frame(height: 22)
            }
        }
    }
}

/// 名字、最近使用、六个工具、开关。工具那几列分剩下的宽度。
struct ListGrid: Equatable {
    let room: CGFloat
    static let used: CGFloat = 128, toggle: CGFloat = 76, lead: CGFloat = 16
    /// 左边那块：名字和最近使用。
    var name: CGFloat { max(412, (room * 0.37).rounded()) }
    func tool(_ count: Int) -> CGFloat { count == 0 ? 0 : max(64, ((room - name - Self.toggle - Self.lead) / CGFloat(count)).rounded(.down)) }
}

/// 页首的大数字就是切换：选中的压一道细线。
private struct KindTab: View {
    let value: String, label: String, on: Bool
    let choose: () -> Void
    @State private var hover = false
    var body: some View {
        Button(action: choose) {
            VStack(alignment: .leading, spacing: 6) {
                Text(value).font(Theme.Font.stat).tracking(Theme.Track.stat).foregroundStyle(on || hover ? Theme.ink : Theme.ink3)
                Text(label).font(Theme.Font.small.weight(on ? .bold : .medium)).foregroundStyle(on || hover ? Theme.ink : Theme.ink3)
                    .padding(.bottom, 5).overlay(alignment: .bottom) { if on { Rectangle().fill(Theme.ink).frame(height: 1.5) } }
            }
            .fixedSize().contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing().onHover { hover = $0 }.accessibilityLabel(label + " " + value).accessibilityAddTraits(on ? .isSelected : [])
    }
}

/// 排成列的工具：装着，而且至少有一格说得出开还是关。整列没内容的不排。
func resourceHosts(_ rows: [ResourceEntry]) -> [String] {
    let seen = Set(rows.flatMap { $0.item.shownHosts.filter { $0.enabled != nil }.map(\.host) })
    return toolOrder.filter(seen.contains)
}

private extension ResourceEntry {
    subscript(section name: String) -> String { name + "/" + id }
}

/// 工具专属的 Skill：有的工具里没有它，邮局也补不过去（比如 Claude 账号同步来的）。
func confinedSkills(_ items: [NativeResource]) -> Set<String> {
    let rows = ResourceEntry.rows(items.filter { $0.kind == "skill" }), tools = Set(resourceHosts(rows))
    return Set(rows.filter { row in
        let has = tools.intersection(row.item.shownHosts.map(\.host))
        return !has.isEmpty && has.count < tools.count
    }.flatMap { $0.versions.map(\.id) })
}

let toolOrder = ["claude", "codex", "opencode", "pi", "dsh", "agy"]

extension NativeResource {
    /// 装着的工具，和列表的列一个顺序。
    var shownHosts: [NativeResourceHost] {
        toolOrder.compactMap { name in hosts.first { $0.host == name && $0.installed != false } }
    }
}

/// 工具名太长放不进列头，只在这里用短名。
private func shortHost(_ host: String) -> String {
    switch host { case "dsh": "DeepSeek"; case "agy": "Antigravity"; default: hostName(host) }
}

/// 每个工具里开着几个；下面的线是占全部的多少。站在各自那一列上。
private struct Coverage: View {
    let rows: [ResourceEntry]
    let width: CGFloat
    var body: some View {
        HStack(alignment: .bottom, spacing: 0) {
            ForEach(resourceHosts(rows), id: \.self) { tool in
                let on = rows.filter { $0.host(tool)?.enabled == true }.count, words = tr("\(hostName(tool)) 已启用 \(on) 个", "\(on) enabled in \(hostName(tool))")
                VStack(alignment: .leading, spacing: 6) {
                    Text("\(on)").font(Theme.Font.loadSmall).tracking(-0.4).foregroundStyle(on == 0 ? Theme.ink3 : Theme.ink)
                    ZStack(alignment: .leading) {
                        Rectangle().fill(Theme.wait)
                        Rectangle().fill(Theme.ink).frame(width: (width - 6) * CGFloat(on) / CGFloat(max(1, rows.count)))
                    }
                    .frame(width: width - 6, height: 4)
                }
                .frame(width: width, alignment: .leading).help(words).accessibilityElement(children: .ignore).accessibilityLabel(words)
            }
            Color.clear.frame(width: ListGrid.toggle, height: 1)
        }
    }
}

/// 越近用过颜色越深：今天和昨天是黑，一周内是灰，更早是浅。
func useTone(_ at: Double?, now: Date = Date()) -> Tone {
    guard let at else { return .done }
    let calendar = Calendar.current
    let days = calendar.dateComponents([.day], from: calendar.startOfDay(for: Date(timeIntervalSince1970: at)), to: calendar.startOfDay(for: now)).day ?? 0
    return days <= 1 ? .active : days <= 7 ? .waiting : .done
}

func usedToday(_ at: Double?) -> Bool { at.map { Calendar.current.isDateInToday(Date(timeIntervalSince1970: $0)) } ?? false }

/// 一行两块：左边是名字，越近用过底色越深；右边是六个工具，底色不变，方块看着总是一个样。
struct ListRow<Name: View, Side: View, More: View>: View {
    let tone: Tone
    /// 细行：没用过的和停用的，不铺底色。
    var slim = false
    let open: Bool
    let grid: ListGrid
    let toggle: () -> Void
    @ViewBuilder let name: Name
    @ViewBuilder let side: Side
    @ViewBuilder let more: More
    @State private var hover = false

    var body: some View {
        let height: CGFloat = slim ? 36 : 48
        VStack(spacing: 0) {
            HStack(spacing: 0) {
                Button(action: toggle) {
                    HStack(spacing: 8) {
                        name
                    }
                    .padding(.leading, ListGrid.lead).frame(width: grid.name - 3, height: height, alignment: .leading)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain).focusRing().accessibilityValue(open ? tr("已展开", "Expanded") : tr("已收起", "Collapsed"))
                .modifier(Ground(tone: slim ? nil : tone, plain: open ? Theme.sheet : .clear))
                .padding(.trailing, slim ? 0 : 3)
                HStack(spacing: 0) { side }
                    .padding(.leading, slim ? ListGrid.lead + 3 : ListGrid.lead).frame(maxWidth: .infinity, minHeight: height, maxHeight: height, alignment: .leading)
                    .background(slim && !open ? .clear : Theme.sheet, ignoresSafeAreaEdges: [])
                    .contentShape(Rectangle()).onTapGesture(perform: toggle)
            }
            if open {
                more.padding(.horizontal, ListGrid.lead).padding(.top, slim ? 4 : 14).padding(.bottom, 18).frame(maxWidth: .infinity, alignment: .leading)
                    .background(Theme.sheet, ignoresSafeAreaEdges: [])
            }
        }
        .background(slim && hover && !open ? Theme.paper2 : .clear, ignoresSafeAreaEdges: [])
        .overlay(alignment: .top) { if slim { Rule() } }
        .overlay { if !slim && hover && !open { Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair).allowsHitTesting(false) } }
        .padding(.bottom, slim ? 0 : 3)
        .onHover { hover = $0 }
    }
}

private struct Ground: ViewModifier {
    let tone: Tone?, plain: Color
    func body(content: Content) -> some View {
        if let tone { content.tile(tone) } else { content.background(plain, ignoresSafeAreaEdges: []) }
    }
}

/// 展开后的话：一行不超过好读的宽度，右下角是“详情”。
struct MoreWords<Words: View>: View {
    let open: () -> Void
    @ViewBuilder let words: Words
    var body: some View {
        HStack(alignment: .bottom, spacing: 40) {
            VStack(alignment: .leading, spacing: 8) { words }.frame(maxWidth: 720, alignment: .leading)
            Spacer(minLength: 0)
            LineButton(tr("详情", "Details"), action: open).font(Theme.Font.small)
        }
    }
}

private struct ResourceLine: View {
    let entry: ResourceEntry
    let part: ResourceSections.Part
    let tools: [String]
    let confined: Bool
    /// 搜到的字在用途里，不在名字里：直接展开，看得见为什么搜到它。
    let byPurpose: Bool
    let grid: ListGrid
    @ObservedObject var model: ResourcesModel
    let details: () -> Void

    var body: some View {
        let item = entry.item, slim = part != .on, isOpen = byPurpose || model.opened == entry.id, tone: Tone = item.needsLook ? .mine : useTone(item.used?.at)
        ListRow(tone: tone, slim: slim && !item.needsLook, open: isOpen, grid: grid) {
            model.opened = model.opened == entry.id ? nil : entry.id
        } name: {
            Text(item.name).font(slim ? Theme.Font.f(14, isOpen ? 700 : 550) : Theme.Font.rowTitle).tracking(slim ? 0 : -0.17)
                .foregroundStyle(part == .off ? tone.side : tone.words).lineLimit(1).truncationMode(.middle).layoutPriority(1)
            if let tag = entry.projectTag(model.projectName) { Text(tag).font(Theme.Font.small).foregroundStyle(tone.side).lineLimit(1) }
            Spacer(minLength: 0)
            if item.needsLook { Text(tr("待处理", "Needs attention")).font(Theme.Font.small.weight(.bold)).fixedSize().padding(.trailing, 14) }
            else if let used = item.used, !slim { UsedMark(at: used.at, count: used.count) }
        } side: {
            HostRail(hosts: tools.map(entry.host), quiet: slim, width: grid.tool(tools.count)).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
                .overlay(alignment: .trailing) { ResourceSwitch(item: item, model: model, quiet: slim) { model.hold(entry, part) }.fixedSize().padding(.trailing, 14) }
        } more: {
            MoreWords(open: details) {
                if let trouble = item.trouble(model.folderName) { Text(trouble).font(Theme.Font.f14Bold).fixedSize(horizontal: false, vertical: true) }
                Text(item.description ?? tr("没有简介", "No description")).font(Theme.Font.f14).lineSpacing(4).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                if !facts.isEmpty { Text(facts.joined(separator: "   ")).font(Theme.Font.small).foregroundStyle(Theme.ink2) }
            }
        }
    }

    private var facts: [String] {
        [confined ? tr("工具专属", "Tool-specific") : nil, entry.versions.count > 1 ? tr("\(entry.versions.count) 个版本", "\(entry.versions.count) versions") : nil].compactMap { $0 }
    }
}

/// 最近一次是哪天、一共几次；今天用过的带橙色方块。
struct UsedMark: View {
    let at: Double?
    var count: Int? = nil
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(at.map { lastOpened($0) } ?? tr("还没用过", "Not used yet")).lineLimit(1)
            if usedToday(at) { Rectangle().fill(Theme.accentOn).frame(width: 10, height: 10) }
            Spacer(minLength: 0)
            if let count { Text(tr("\(count) 次", "\(count)×")).foregroundStyle(Theme.ink2).lineLimit(1) }
        }
        .font(Theme.Font.small).frame(width: ListGrid.used - 14).padding(.trailing, 14)
    }
}

/// 一行里的六个工具：挨着的都开着就连成一条线，断在哪里，哪里就没有。
private struct HostRail: View {
    let hosts: [NativeResourceHost?]
    let quiet: Bool
    let width: CGFloat
    var body: some View {
        HStack(spacing: 0) {
            ForEach(Array(hosts.enumerated()), id: \.offset) { i, host in
                HostMark(host: host, quiet: quiet).frame(width: width, alignment: .leading).background(alignment: .leading) {
                    Rectangle().fill(on(i) && on(i + 1) ? (quiet ? Theme.rule : Theme.wire) : .clear).frame(width: width, height: Theme.Line.outline)
                }
            }
        }
    }
    private func on(_ i: Int) -> Bool { hosts.indices.contains(i) && hosts[i]?.installed != false && hosts[i]?.enabled == true }
}

/// 实心 = 开，空心 = 关，虚线 = 这个工具不说开没开，空白 = 这个工具里没有它。
struct HostMark: View {
    let host: NativeResourceHost?
    var quiet = false
    var body: some View {
        if let host, host.installed != false {
            Square(filled: host.enabled == true, dashed: host.isUnknown, tone: host.isUnknown ? Theme.ink3 : quiet ? Theme.wire : nil)
                .help(hostName(host.host) + tr("：", ": ") + hostWord(host) + (host.reason == "config_mismatch" ? tr("，与邮局登记不同", ", differs from Office") : "")).accessibilityLabel(hostName(host.host) + " " + hostWord(host))
        } else {
            Color.clear.frame(width: Theme.marker, height: Theme.marker)
        }
    }
}

func hostWord(_ host: NativeResourceHost) -> String {
    switch host.enabled {
    case true?: tr("开", "On")
    case false?: tr("关", "Off")
    case nil: host.isUnknown ? tr("状态未知", "Unknown") : tr("不支持", "Not supported")
    }
}

extension NativeResourceHost {
    /// 工具不支持的就是没有，不算未知。
    var isUnknown: Bool { enabled == nil && reason != "unsupported" }
}

/// 开 / 关两格。全部工具里都有 = 开，都没有 = 关；只有一部分时写“部分”，两格都空着，点哪格就全部变成哪格。
struct ResourceSwitch: View {
    let item: NativeResource
    @ObservedObject var model: ResourcesModel
    var host = "shared"
    var quiet = false
    var before: () -> Void = {}

    var body: some View {
        if (host == "shared" ? item.action(on: true) : item.action(on: true, host: host)) != nil {
            OnOff(title: item.name, on: model.clicks.wanted(item.groupKey, host: host) ?? current, quiet: quiet) { before(); model.set(item, on: $0, host: host) }.disabled(model.scanning)
        } else if host == "shared" {
            Text(reason).font(Theme.Font.small).foregroundStyle(Theme.ink3)
        }
    }

    private var current: Bool? {
        host == "shared" ? item.state : item.hosts.first { $0.host == host }?.enabled
    }

    private var reason: String {
        if item.hostSpecific == true || item.capability == "host_specific" { return tr("仅限原工具", "Original tool only") }
        return tr("仅供查看", "View only")
    }
}

/// 方的拨动开关：拨到右边涂实是开，左边空着是关；只开了一部分时停在中间，点左半边全关、右半边全开。
struct OnOff: View {
    let title: String
    let on: Bool?
    var quiet = false
    let set: (Bool) -> Void
    @Environment(\.isEnabled) private var enabled

    var body: some View {
        HStack(spacing: 8) {
            if on == nil && !quiet { Text(tr("部分", "Partial")).font(Theme.Font.small).foregroundStyle(Theme.ink2).fixedSize() }
            if let on {
                Button { set(!on) } label: { track }.buttonStyle(.plain).focusRing()
                    .accessibilityLabel(title).accessibilityValue(on ? tr("开", "On") : tr("关", "Off")).help(on ? tr("开", "On") : tr("关", "Off"))
            } else {
                track.overlay { HStack(spacing: 0) { half(false, tr("全部关闭", "Turn all off")); half(true, tr("全部打开", "Turn all on")) } }
                    .accessibilityElement(children: .contain).accessibilityLabel(title).accessibilityValue(tr("部分", "Partial"))
            }
        }
        .opacity(enabled ? 1 : 0.45)
    }

    private var track: some View {
        let solid = on == true
        return Rectangle().fill(solid ? (quiet ? Theme.wire : Theme.ink) : .clear)
            .overlay(Rectangle().strokeBorder(solid ? .clear : Theme.wire, lineWidth: Theme.Line.hair))
            .overlay(alignment: on == nil ? .center : solid ? .trailing : .leading) { Rectangle().fill(solid ? Theme.paper : Theme.wire).frame(width: 9, height: 9).padding(.horizontal, 3) }
            .frame(width: 28, height: 15).padding(.vertical, 7).padding(.leading, 6).contentShape(Rectangle()).animation(.easeOut(duration: 0.12), value: on)
    }

    private func half(_ value: Bool, _ words: String) -> some View {
        Button { set(value) } label: { Color.clear.contentShape(Rectangle()) }.buttonStyle(.plain).accessibilityLabel(words).help(words)
    }
}

/// 一行里的小动作：带下划线的字，不抢列表的注意力。
struct LineButton: View {
    let title: String
    let action: () -> Void
    init(_ title: String, action: @escaping () -> Void) { (self.title, self.action) = (title, action) }
    var body: some View {
        Button(action: action) { Text(title).underline().foregroundStyle(Theme.ink2).contentShape(Rectangle()) }
            .buttonStyle(.plain).focusRing().fixedSize()
    }
}

/// “今天 / 昨天 / 3 天前”。
func lastOpened(_ at: Double, now: Date = Date()) -> String {
    let calendar = Calendar.current, then = Date(timeIntervalSince1970: at)
    let days = calendar.dateComponents([.day], from: calendar.startOfDay(for: then), to: calendar.startOfDay(for: now)).day ?? 0
    switch days {
    case ..<1: return tr("今天", "Today")
    case 1: return tr("昨天", "Yesterday")
    default: return tr("\(days) 天前", "\(days) days ago")
    }
}

/// “今天 09:12”。
func moment(_ at: Double) -> String {
    let time = Calendar.current.dateComponents([.hour, .minute], from: Date(timeIntervalSince1970: at))
    return lastOpened(at) + String(format: " %02d:%02d", time.hour ?? 0, time.minute ?? 0)
}

// MARK: - 扫描结果

/// 只有扫到却没登记的才列出来：同名冲突，或不能给别的工具用的。
private struct ScanResult: View {
    @ObservedObject var model: ResourcesModel
    var body: some View {
        let left = Set((model.scanReport?.skipped ?? []).compactMap { item in reason(item.reason).map { "\(item.name)（\($0)）" } }).sorted()
        let conflicts = model.scanReport?.conflicts ?? []
        if !left.isEmpty || !conflicts.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                ForEach(conflicts) { item in
                    Text(tr("名称冲突，未登记：", "Name conflict, not registered: ") + (item.name.isEmpty ? tr("未命名", "Unnamed") : item.name) + "  "
                         + item.sources.map { "\(hostName($0.host)) \(($0.source as NSString).abbreviatingWithTildeInPath)" }.joined(separator: tr("、", ", ")))
                        .foregroundStyle(Theme.bad)
                }
                if !left.isEmpty { Text(tr("未登记：", "Not registered: ") + left.joined(separator: tr("、", ", "))) }
            }
            .font(Theme.Font.small).foregroundStyle(Theme.ink3).textSelection(.enabled).fixedSize(horizontal: false, vertical: true).padding(.vertical, 4)
        }
    }

    /// 邮局自己的条目和工具插件自带的不用说明。
    private func reason(_ code: String) -> String? {
        switch code {
        case "credentials": tr("可能含密钥", "may contain keys")
        case "external": tr("外部地址", "external address")
        case "host-relative-launch": tr("仅原工具可启动", "can only be started by its original tool")
        case "invalid": tr("格式无法识别", "unrecognised format")
        default: nil
        }
    }
}
