import AppKit
import SwiftUI
import OfficeClient

/// 这台 Mac 上的 Skill 和 MCP：一行一个，一列一个工具；点名字在右侧看详情。
struct ResourcesPage: View {
    @ObservedObject var desk: DeskModel
    @ObservedObject var model: ResourcesModel
    @State private var newFolder: String?
    @State private var newName = ""
    @State private var sharedChange: (ref: String, path: String, expected: String?)?
    @State private var removal: String?

    init(desk: DeskModel) {
        self.desk = desk
        model = desk.resources
    }

    var body: some View {
        PageScaffold {
            PageTitle(title: Page.resources.title) {
                HStack(alignment: .bottom, spacing: Theme.statGap) {
                    Stat(value: onCount("skill"), label: tr("已启用 Skill", "Skills enabled"))
                    Stat(value: onCount("mcp"), label: tr("已启用 MCP", "MCP servers enabled"))
                }
            }
            FlowLayout(spacing: 8) {
                BoxButton(title: tr("全局", "Global"), primary: model.project == nil) { model.select(nil) }
                ForEach(desk.projects.value ?? []) { item in
                    BoxButton(title: item.displayName, primary: model.project == item.ref) { model.select(item.ref) }
                }
            }
            .padding(.top, 20)
            folderLine.padding(.top, 10)
            HStack(spacing: 12) {
                BoxSegments(title: tr("种类", "Kind"), selection: $model.kind, options: [("skill", "Skill"), ("mcp", "MCP")])
                SearchField(prompt: tr("搜索名称或用途", "Search by name or purpose"), text: $model.query)
                // 点完开关或刷新后的结果。放在这一行的空处，下面的列表不往下跳。
                Text(model.scanning ? tr("正在检查本机 MCP…", "Checking local MCP servers…") : model.error ?? model.notice ?? "")
                    .font(Theme.Font.small).foregroundStyle(model.error != nil ? Theme.bad : Theme.ink)
                    .lineLimit(2).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                HStack(spacing: 6) {
                    Square(); Text(tr("开", "On")).padding(.trailing, 8)
                    Square(filled: false); Text(tr("关", "Off"))
                    if hasUnknown {
                        Square(filled: false, dashed: true, tone: Theme.ink3).padding(.leading, 8); Text(tr("状态未知", "Unknown"))
                    }
                }
                .font(Theme.Font.small).foregroundStyle(Theme.ink3).fixedSize().accessibilityHidden(true)
            }
            .padding(.top, 16).padding(.bottom, 20)
            if model.kind == "mcp" { ScanResult(model: model) }
            PanelBody(panel: model.inventory) { list in table(list) }
        }
        .onAppear { model.load() }
        .alert(tr("新增工作区", "Add workspace"), isPresented: Binding(get: { newFolder != nil }, set: { if !$0 { newFolder = nil } }), presenting: newFolder) { path in
            TextField(tr("工作区名称", "Workspace name"), text: $newName)
            Button(tr("取消", "Cancel"), role: .cancel) {}
            // 新名字不带 expected_path：撞名由 Core 拒绝，不会悄悄改掉别的项目的文件夹。
            Button(tr("添加", "Add")) { model.setWorkspace(newName, path: path, expectedPath: nil) }
        } message: { Text($0) }
        .confirmationDialog(tr("修改共享文件夹？", "Change the shared folder?"),
                            isPresented: Binding(get: { sharedChange != nil }, set: { if !$0 { sharedChange = nil } }), titleVisibility: .visible) {
            Button(tr("取消", "Cancel"), role: .cancel) {}
            Button(tr("继续修改", "Change anyway"), role: .destructive) {
                if let change = sharedChange { model.setWorkspace(change.ref, path: change.path, expectedPath: change.expected) }
            }
        } message: {
            Text(tr("此更改将影响使用该文件夹的所有项目。", "This change affects every project that uses the folder."))
        }
        .confirmationDialog(tr("移除工作区“\(removal ?? "")”？", "Remove workspace “\(removal ?? "")”?"),
                            isPresented: Binding(get: { removal != nil }, set: { if !$0 { removal = nil } }), titleVisibility: .visible, presenting: removal) { ref in
            Button(tr("取消", "Cancel"), role: .cancel) {}
            Button(tr("移除", "Remove"), role: .destructive) { model.setWorkspace(ref, path: "", expectedPath: nil, remove: true) }
        } message: { _ in
            Text(tr("仅从该项目中移除，不影响文件夹及其中的文件。", "The workspace is removed from this project only. The folder and its files are not affected."))
        }
    }

    private func onCount(_ kind: String) -> String {
        model.inventory.text { list in "\(ResourceEntry.rows(list.items(ofKind: kind)).filter { $0.item.spread != .off }.count)" }
    }

    // MARK: 文件夹

    /// 一行说清这个范围是哪里；要改文件夹也在这一行。
    @ViewBuilder private var folderLine: some View {
        let list = model.inventory.value
        HStack(spacing: 14) {
            if let list, list.workspaceRefs.count > 1 {
                BoxPicker(title: tr("工作区", "Workspace"), selection: Binding(get: { model.workspace ?? "" }, set: { model.choose(workspace: $0) }),
                          options: list.workspaceRefs.map { ($0, $0) })
            }
            if model.project != nil { Text(folderText).lineLimit(1).truncationMode(.middle).textSelection(.enabled) }
            if model.project != nil, let ref = model.workspace {
                LineButton(tr("修改文件夹", "Change folder")) { pickFolder(for: ref, expected: model.workspacePath) }
                LineButton(tr("移除", "Remove")) { removal = ref }
            }
            LineButton(tr("新增工作区", "Add workspace")) { pickFolder(for: nil, expected: nil) }
            Spacer(minLength: 0)
        }
        .font(Theme.Font.small).foregroundStyle(Theme.ink3).disabled(model.busy)
        ForEach((list?.missingWorkspaces ?? [:]).sorted { $0.key < $1.key }, id: \.key) { ref, path in
            HStack(spacing: 14) {
                Text(tr("找不到文件夹：\(ref)", "Folder not found: \(ref)")).foregroundStyle(Theme.bad)
                Text(path).lineLimit(1).truncationMode(.middle).textSelection(.enabled)
                LineButton(tr("修改文件夹", "Change folder")) { pickFolder(for: ref, expected: path) }
                LineButton(tr("移除", "Remove")) { removal = ref }
                Spacer(minLength: 0)
            }
            .font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.top, 6).disabled(model.busy)
        }
    }

    /// 图例只解释表里真有的记号。
    private var hasUnknown: Bool {
        let rows = ResourceEntry.rows(model.inventory.value?.items(ofKind: model.kind) ?? []), tools = resourceHosts(rows)
        return rows.contains { $0.item.shownHosts.contains { $0.enabled == nil && tools.contains($0.host) } }
    }

    private var folderText: String {
        guard let list = model.inventory.value else { return tr("读取中", "Loading") }
        guard list.workspaceRef != nil else { return tr("尚无工作区", "No workspace") }
        let path = ((model.workspacePath ?? "") as NSString).abbreviatingWithTildeInPath
        return list.sharedWorkspace ? path + tr("  共用文件夹，仅供查看", "  Shared folder, view only") : path
    }

    private func pickFolder(for ref: String?, expected: String?) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.prompt = ref == nil ? tr("新增", "Add") : tr("选择", "Choose")
        guard panel.runModal() == .OK, let url = panel.url else { return }
        if let ref {
            if model.inventory.value?.sharedWorkspace == true { sharedChange = (ref, url.path, expected) }
            else { model.setWorkspace(ref, path: url.path, expectedPath: expected) }
        } else {
            // 工作区名字不能含空白（Core 的 check_ref 规则）；默认把文件夹名里的空白换成连字符，弹窗里还能改。
            newName = url.lastPathComponent.split(whereSeparator: \.isWhitespace).joined(separator: "-")
            newFolder = url.path
        }
    }

    // MARK: 列表

    @ViewBuilder private func table(_ list: NativeResourceInventory) -> some View {
        let all = ResourceEntry.rows(list.items(ofKind: model.kind))
        let rows = all.filter { $0.item.matches(model.query) }
        let searching = !model.query.trimmingCharacters(in: .whitespaces).isEmpty
        let tools = resourceHosts(all), used = all.contains { $0.item.used != nil }
        let sections = ResourceSections(rows, since: list.usedSince, now: Date().timeIntervalSince1970), confined = model.confined
        if rows.isEmpty {
            Text(searching ? tr("无匹配结果", "No matches")
                 : model.kind == "mcp" ? tr("未发现本机 MCP", "No local MCP servers found")
                 : tr("未发现 Skill", "No Skills found"))
                .font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.vertical, 20)
        } else {
            LazyVStack(alignment: .leading, spacing: 0) {
                ResourceHeader(rows: all, tools: tools, used: used)
                let enabled = sections.on.count + sections.unused.count
                fold(tr("已启用", "Enabled"), count: enabled, sections.on, tools, used, confined, open: $model.onOpen, searching: searching)
                if searching || model.onOpen {
                    fold(sections.known ? tr("近 14 天未使用", "Not used in the last 14 days") : tr("暂无使用记录", "No recorded use"), nested: true,
                         sections.unused, tools, used, confined, open: $model.unusedOpen, searching: searching)
                }
                fold(tr("已停用", "Disabled"), sections.off, tools, used, confined, open: $model.offOpen, searching: searching)
            }
        }
    }

    private func row(_ entry: ResourceEntry, _ tools: [String], _ used: Bool, _ confined: Set<String>) -> some View {
        ResourceLine(entry: entry, tools: tools, used: used, confined: entry.versions.contains { confined.contains($0.id) }, model: model) {
            desk.drawer = .resource(entry.id, name: entry.item.name)
        }
    }

    /// `nested`：属于上面那一段的一部分，不另起一段。
    @ViewBuilder private func fold(_ title: String, count: Int? = nil, nested: Bool = false, _ rows: [ResourceEntry], _ tools: [String], _ used: Bool,
                                   _ confined: Set<String>, open: Binding<Bool>, searching: Bool) -> some View {
        let count = count ?? rows.count
        if count > 0 {
            let shown = searching || open.wrappedValue
            FoldRow(open: shown) { if !searching { open.wrappedValue.toggle() } } label: {
                Text(title).font(nested ? Theme.Font.f14Bold : Theme.Font.head)
                Text("\(count)").font(Theme.Font.count).foregroundStyle(Theme.ink3)
                Spacer(minLength: 0).frame(minHeight: 52)
            }
            .overlay(alignment: .top) { if nested { Rule() } else { Rule(color: Theme.ink) } }
            // 同一个 Skill 开关后会换段。段名编进编号里，不然懒加载的列表会接着显示它换段前的样子。
            if shown { ForEach(rows, id: \.[section: title]) { row($0, tools, used, confined) } }
        }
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
/// 只能拿全局清单算：项目清单只列这个项目里已经有它的工具，不说邮局还能补给谁。
func confinedSkills(_ global: [NativeResource]) -> Set<String> {
    let rows = ResourceEntry.rows(global.filter { $0.kind == "skill" }), tools = Set(resourceHosts(rows))
    return Set(rows.filter { row in
        let has = tools.intersection(row.item.shownHosts.map(\.host))
        return !has.isEmpty && has.count < tools.count
    }.flatMap { $0.versions.map(\.id) })
}

private let toolOrder = ["claude", "codex", "opencode", "pi", "dsh", "agy"]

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
        .font(Theme.Font.sub.weight(.semibold)).foregroundStyle(Theme.ink2).padding(.bottom, 8)
    }
}

private struct ResourceLine: View {
    let entry: ResourceEntry
    let tools: [String]
    let used: Bool
    let confined: Bool
    @ObservedObject var model: ResourcesModel
    let open: () -> Void
    @State private var hover = false

    var body: some View {
        let item = entry.item, trouble = item.trouble
        HStack(spacing: 0) {
            Button(action: open) {
                HStack(spacing: 0) {
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: 8) {
                            Text(item.name).font(Theme.Font.bodyBold).lineLimit(1)
                            if confined { Chip(text: tr("工具专属", "Tool-specific")) }
                            if entry.versions.count > 1 { Chip(text: tr("\(entry.versions.count) 个版本", "\(entry.versions.count) versions")) }
                        }
                        if let line = trouble ?? item.description {
                            Text(line).font(Theme.Font.small).foregroundStyle(trouble == nil ? Theme.ink3 : Theme.bad).lineLimit(1)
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
            ResourceSwitch(item: item, model: model).frame(width: Column.toggle, alignment: .trailing)
        }
        .background(hover ? Theme.paper2 : .clear, ignoresSafeAreaEdges: [])
        .overlay(alignment: .top) { Rule() }
        .onHover { hover = $0 }
    }
}

/// 实心 = 开，空心 = 关，虚线 = 这个工具不说开没开，空白 = 这个工具里没有它。
struct HostMark: View {
    let host: NativeResourceHost?
    var body: some View {
        if let host, host.installed != false {
            Square(filled: host.enabled == true, dashed: host.enabled == nil, tone: host.enabled == nil ? Theme.ink3 : nil)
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
    case nil: tr("状态未知", "Unknown")
    }
}

/// 开 / 关两格。全部工具里都有 = 开，都没有 = 关；只有一部分时写“部分”，两格都空着，点哪格就全部变成哪格。
struct ResourceSwitch: View {
    let item: NativeResource
    @ObservedObject var model: ResourcesModel
    var host = "shared"

    var body: some View {
        if (host == "shared" ? item.action(on: true) : item.action(on: true, host: host)) != nil {
            HStack(spacing: 8) {
                if current == nil { Text(tr("部分", "Partial")).font(Theme.Font.small).foregroundStyle(Theme.ink2).fixedSize() }
                BoxSegments(title: item.name, selection: Binding<Bool?>(get: { current }, set: { if let on = $0, on != current { model.set(item, on: on, host: host) } }),
                            options: [(true, tr("开", "On")), (false, tr("关", "Off"))])
                    .disabled(model.busy)
            }
        } else if host == "shared" {
            Text(reason).font(Theme.Font.small).foregroundStyle(Theme.ink3)
        }
    }

    private var current: Bool? {
        host == "shared" ? item.state : item.hosts.first { $0.host == host }?.enabled
    }

    private var reason: String {
        if item.managedControl?.blockedByGlobal == true { return tr("全局已停用", "Disabled globally") }
        if item.hostSpecific == true || item.capability == "host_specific" { return tr("仅限原工具", "Original tool only") }
        return tr("仅供查看", "View only")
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
            .font(Theme.Font.small).foregroundStyle(Theme.ink3).textSelection(.enabled).fixedSize(horizontal: false, vertical: true).padding(.bottom, 14)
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
