import AppKit
import SwiftUI
import OfficeClient

/// 这台 Mac 上的 Skill 和 MCP：一行一个，一列一个工具；点名字在右侧看详情。
struct ResourcesPage: View {
    @ObservedObject var desk: DeskModel
    @ObservedObject var model: ResourcesModel
    @ObservedObject var shared: SharedToolsModel

    init(desk: DeskModel) {
        self.desk = desk
        model = desk.resources
        shared = desk.sharedTools
    }

    var body: some View {
        PageScaffold {
            PageTitle(title: Page.resources.title) {
                HStack(alignment: .bottom, spacing: Theme.statGap) {
                    Stat(value: onCount("skill"), label: tr("已启用 Skill", "Skills enabled"))
                    Stat(value: onCount("mcp"), label: tr("已启用 MCP", "MCP servers enabled"))
                    if let tools = shared.list.value?.items, !tools.isEmpty {
                        Stat(value: "\(tools.filter(\.enabled).count)", label: tr("已启用共享工具", "Shared tools enabled"))
                    }
                }
            }
            HStack(spacing: 12) {
                BoxSegments(title: tr("种类", "Kind"), selection: $model.kind, options: [("skill", "Skill"), ("mcp", "MCP"), ("shared", tr("共享工具", "Shared tools"))])
                SearchField(prompt: tr("搜索名称或用途", "Search by name or purpose"), text: $model.query)
                // 点完开关或刷新后的结果。放在这一行的空处，下面的列表不往下跳。
                Text(outcome).font(Theme.Font.small).foregroundStyle(failed ? Theme.bad : Theme.ink)
                    .lineLimit(2).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                if !showsShared {
                    HStack(spacing: 6) {
                        Square(); Text(tr("开", "On")).padding(.trailing, 8)
                        Square(filled: false); Text(tr("关", "Off"))
                        if hasUnknown {
                            Square(filled: false, dashed: true, tone: Theme.ink3).padding(.leading, 8); Text(tr("状态未知", "Unknown"))
                        }
                    }
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3).fixedSize().accessibilityHidden(true)
                }
            }
            .padding(.top, 20).padding(.bottom, 10)
            if model.kind == "mcp" { ScanResult(model: model) }
            if showsShared { SharedToolTable(desk: desk, model: shared, query: model.query) }
            else { PanelBody(panel: model.inventory) { list in table(list) } }
        }
        .onAppear {
            model.settle()
            model.load()
            shared.load()
        }
        .onChange(of: model.kind) { if showsShared { shared.load() } }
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

    /// 图例只解释表里真有的记号。
    private var hasUnknown: Bool {
        let rows = ResourceEntry.rows(model.inventory.value?.items(ofKind: model.kind) ?? []), tools = resourceHosts(rows)
        return rows.contains { $0.item.shownHosts.contains { $0.isUnknown && tools.contains($0.host) } }
    }

    // MARK: 列表

    @ViewBuilder private func table(_ list: NativeResourceInventory) -> some View {
        let all = ResourceEntry.rows(list.items(ofKind: model.kind))
        let rows = all.filter { $0.item.matches(model.query) }
        let searching = !model.query.trimmingCharacters(in: .whitespaces).isEmpty
        let tools = resourceHosts(all), used = all.contains { $0.item.used != nil }
        let sections = ResourceSections(rows, since: list.usedSince, now: Date().timeIntervalSince1970, held: model.held), confined = confinedSkills(list.items)
        if rows.isEmpty {
            Text(searching ? tr("无匹配结果", "No matches")
                 : model.kind == "mcp" ? (model.scanReport == nil ? tr("点右上角的“刷新”，查找本机 MCP", "Click Refresh at the top right to look for local MCP servers")
                                          : tr("未发现本机 MCP", "No local MCP servers found"))
                 : tr("未发现 Skill", "No Skills found"))
                .font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.vertical, 20)
        } else {
            LazyVStack(alignment: .leading, spacing: 0, pinnedViews: .sectionHeaders) {
                Section {
                    let unused = sections.count[.unused] ?? 0
                    if sections.shows(.on) {
                        fold(tr("已启用", "Enabled"), .on, count: (sections.count[.on] ?? 0) + unused, sections.on, tools, used, confined, open: $model.onOpen, searching: searching)
                    }
                    if sections.shows(.unused), searching || model.onOpen {
                        fold(sections.known ? tr("近 14 天未使用", "Not used in the last 14 days") : tr("暂无使用记录", "No recorded use"), .unused, count: unused,
                             sections.unused, tools, used, confined, open: $model.unusedOpen, searching: searching)
                    }
                    if sections.shows(.off) {
                        fold(tr("已停用", "Disabled"), .off, count: sections.count[.off] ?? 0, sections.off, tools, used, confined, open: $model.offOpen, searching: searching)
                    }
                } header: {
                    ResourceHeader(rows: all, tools: tools, used: used).tableHead()
                }
            }
        }
    }

    private func row(_ entry: ResourceEntry, _ part: ResourceSections.Part, _ tools: [String], _ used: Bool, _ confined: Set<String>) -> some View {
        ResourceLine(entry: entry, part: part, tools: tools, used: used, confined: entry.versions.contains { confined.contains($0.id) }, model: model) {
            // 在列表里点过的归位；没点过的留住，在抽屉里开关后关上抽屉，它还在原处。
            let clicked = model.held[entry.id] != nil
            model.settle()
            if !clicked { model.hold(entry, part) }
            desk.drawer = .resource(entry.id, name: entry.item.name)
        }
    }

    /// 没用过的那一段属于“已启用”，不另起一段。
    @ViewBuilder private func fold(_ title: String, _ part: ResourceSections.Part, count: Int, _ rows: [ResourceEntry], _ tools: [String], _ used: Bool,
                                   _ confined: Set<String>, open: Binding<Bool>, searching: Bool) -> some View {
        let shown = searching || open.wrappedValue, nested = part == .unused
        FoldRow(open: shown) { if !searching { model.settle(); open.wrappedValue.toggle() } } label: {
            Text(title).font(nested ? Theme.Font.f14Bold : Theme.Font.head)
            Text("\(count)").font(Theme.Font.count).foregroundStyle(Theme.ink3)
            Spacer(minLength: 0).frame(minHeight: 52)
        }
        .overlay(alignment: .top) { if nested { Rule() } else { Rule(color: Theme.ink) } }
        // 同一个 Skill 开关后会换段。段名编进编号里，不然懒加载的列表会接着显示它换段前的样子。
        if shown { ForEach(rows, id: \.[section: title]) { row($0, part, tools, used, confined) } }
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

private enum Column {
    static let tool: CGFloat = 74, used: CGFloat = 84, toggle: CGFloat = 164
}

/// 工具名太长放不进列头，只在这里用短名。
private func shortHost(_ host: String) -> String {
    switch host { case "dsh": "DeepSeek"; case "agy": "Antigravity"; default: hostName(host) }
}

private struct ResourceHeader: View {
    let rows: [ResourceEntry]
    let tools: [String]
    let used: Bool
    var body: some View {
        HStack(alignment: .bottom, spacing: 0) {
            Text(tr("名称", "Name")).frame(maxWidth: .infinity, alignment: .leading)
            if used { Text(tr("最近使用", "Last used")).frame(width: Column.used, alignment: .leading) }
            ForEach(tools, id: \.self) { tool in
                let on = rows.filter { $0.host(tool)?.enabled == true }.count
                VStack(spacing: 1) {
                    Text(shortHost(tool)).lineLimit(1).minimumScaleFactor(0.8)
                    Text("\(on)").monospacedDigit().foregroundStyle(Theme.ink3)
                }
                .frame(width: Column.tool).help(tr("\(hostName(tool)) 已启用 \(on) 个", "\(on) enabled in \(hostName(tool))"))
            }
            Text(tr("全部工具", "All tools")).frame(width: Column.toggle, alignment: .trailing)
        }
        .font(Theme.Font.sub.weight(.semibold)).foregroundStyle(Theme.ink2).padding(.top, 10).padding(.bottom, 8)
    }
}

private struct ResourceLine: View {
    let entry: ResourceEntry
    let part: ResourceSections.Part
    let tools: [String]
    let used: Bool
    let confined: Bool
    @ObservedObject var model: ResourcesModel
    let open: () -> Void
    @State private var hover = false

    var body: some View {
        let item = entry.item
        HStack(spacing: 0) {
            Button(action: open) {
                HStack(spacing: 0) {
                    Group {
                        if let tag = entry.projectTag(model.projectName) {
                            // 名字那一行放不下标签时，标签整个移到说明那一行，名字不截断。
                            ViewThatFits(in: .horizontal) { words(tag, below: false); words(tag, below: true) }
                        } else {
                            words(nil, below: false)
                        }
                    }
                    .padding(.trailing, 20).frame(maxWidth: .infinity, alignment: .leading)
                    if used {
                        Text(item.used.map { lastOpened($0.at) } ?? "—").font(Theme.Font.small).foregroundStyle(Theme.ink2)
                            .frame(width: Column.used, alignment: .leading)
                    }
                    ForEach(tools, id: \.self) { tool in
                        HostMark(host: entry.host(tool)).frame(width: Column.tool)
                    }
                }
                .frame(minHeight: 54).contentShape(Rectangle())
            }
            .buttonStyle(.plain).focusRing()
            ResourceSwitch(item: item, model: model) { model.hold(entry, part) }.frame(width: Column.toggle, alignment: .trailing)
        }
        .background(hover ? Theme.paper2 : .clear, ignoresSafeAreaEdges: [])
        .overlay(alignment: .top) { Rule() }
        .onHover { hover = $0 }
    }

    private func words(_ tag: String?, below: Bool) -> some View {
        let trouble = entry.item.needsLook ? entry.item.trouble(model.folderName) : nil
        let line = trouble ?? entry.item.description, count = entry.versions.count
        return VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 8) {
                Text(entry.item.name).font(Theme.Font.bodyBold).lineLimit(1)
                if confined { Chip(text: tr("工具专属", "Tool-specific")) }
                if let tag, !below { Chip(text: tag) }
                if count > 1 { Chip(text: tr("\(count) 个版本", "\(count) versions")) }
            }
            if below || line != nil {
                HStack(spacing: 8) {
                    if let tag, below { Chip(text: tag) }
                    // 说明多长都不影响上面判断放不放得下。
                    Text(line ?? "").font(Theme.Font.small).foregroundStyle(trouble == nil ? Theme.ink3 : Theme.bad).lineLimit(1)
                        .frame(minWidth: 0, idealWidth: 0, maxWidth: .infinity, alignment: .leading)
                }
            }
        }
    }
}

/// 实心 = 开，空心 = 关，虚线 = 这个工具不说开没开，空白 = 这个工具里没有它。
struct HostMark: View {
    let host: NativeResourceHost?
    var body: some View {
        if let host, host.installed != false {
            Square(filled: host.enabled == true, dashed: host.isUnknown, tone: host.isUnknown ? Theme.ink3 : nil)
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
    var before: () -> Void = {}

    var body: some View {
        if (host == "shared" ? item.action(on: true) : item.action(on: true, host: host)) != nil {
            OnOff(title: item.name, on: model.clicks.wanted(item.groupKey, host: host) ?? current) { before(); model.set(item, on: $0, host: host) }.disabled(model.scanning)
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

/// 开 / 关两格；只开了一部分时两格都不选，前面写“部分”。
struct OnOff: View {
    let title: String
    let on: Bool?
    let set: (Bool) -> Void

    var body: some View {
        HStack(spacing: 8) {
            if on == nil { Text(tr("部分", "Partial")).font(Theme.Font.small).foregroundStyle(Theme.ink2).fixedSize() }
            BoxSegments(title: title, selection: Binding<Bool?>(get: { on }, set: { if let new = $0, new != on { set(new) } }),
                        options: [(true, tr("开", "On")), (false, tr("关", "Off"))])
        }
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
