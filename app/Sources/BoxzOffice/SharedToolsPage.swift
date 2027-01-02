import SwiftUI
import OfficeClient

/// 共享工具的清单，和还没写完的改动。
@MainActor final class SharedToolsModel: ObservableObject {
    private unowned let desk: DeskModel
    @Published private(set) var list: Panel<SharedToolList> = .loading
    @Published private(set) var error: String?
    @Published private(set) var notice: String?
    /// 上面两句说的是哪一个。
    @Published private(set) var about: String?
    /// 点了还没写完的，先按要的样子显示。
    @Published private var waiting: [(name: String, change: SharedToolChange)] = []
    /// 刚启动或停止过服务的：按钮原地换了字，双击的第二下不能算数。
    @Published private var settling: Set<String> = []
    private var reading = 0, shown = 0
    private var following: Task<Void, Never>?

    init(desk: DeskModel) { self.desk = desk }

    func tool(_ name: String) -> SharedTool? { list.value?.items.first { $0.name == name } }

    func load() {
        let ticket = nextTicket(), reads = desk.reads
        Task { show(await Task.detached { reads.sharedTools() }.value, ticket) }
    }

    private func nextTicket() -> Int { reading += 1; return reading }

    /// 后开始读的更新；先开始、后读完的不盖掉它。
    private func show(_ result: Outcome<SharedToolList>, _ ticket: Int) {
        guard ticket > shown else { return }
        shown = ticket
        list = .done(result)
        follow()
    }

    /// 有服务正在启动时，每秒看一次，到它起来或没起来为止。
    private func follow() {
        following?.cancel()
        following = nil
        guard list.value?.items.contains(where: { $0.service?.state == .starting }) == true else { return }
        following = Task { [weak self] in
            try? await Task.sleep(for: .seconds(1))
            if !Task.isCancelled { self?.load() }
        }
    }

    func isOn(_ tool: SharedTool, in project: String? = nil) -> Bool {
        for (name, change) in waiting.reversed() where name == tool.name {
            if case .enabled(let on, project) = change { return on }
        }
        return project.map { !tool.offIn.contains($0) } ?? tool.enabled
    }

    /// 上面哪个项目关了它：那里关了，下面就都用不了。
    func offAbove(_ tool: SharedTool, _ project: String) -> Bool {
        (desk.projects.value ?? []).path(to: project).dropLast().contains { !isOn(tool, in: $0.ref) }
    }

    /// 能分别开关的项目，子项目紧跟着它的上级，名字写全。
    var places: [(ref: String, title: String)] {
        let listed = (list.value?.projects ?? []).map(\.projectRef), order = (desk.projects.value ?? []).outline.map(\.ref)
        return (order.filter(listed.contains) + listed.filter { !order.contains($0) }).map { ref in
            (ref, order.contains(ref) ? desk.projectPath(ref) : list.value?.projects.first { $0.projectRef == ref }?.name ?? ref)
        }
    }

    func maintainer(_ tool: SharedTool) -> String? {
        for (name, change) in waiting.reversed() where name == tool.name {
            if case .maintainer(let who) = change { return who }
        }
        return tool.maintainer
    }

    func pending(_ tool: SharedTool, _ change: SharedToolChange) -> Bool { waiting.contains { $0.name == tool.name && $0.change == change } }

    func switching(_ tool: SharedTool) -> Bool {
        settling.contains(tool.name) || pending(tool, .service(running: true)) || pending(tool, .service(running: false))
    }

    /// 按点的顺序一个个写。写的都是最终样子，没收到答复时重读一遍清单就知道成没成。
    func change(_ tool: SharedTool, _ change: SharedToolChange) {
        waiting.append((tool.name, change))
        if waiting.count == 1 { Task { await writeAll() } }
    }

    private func writeAll() async {
        while let (name, change) = waiting.first {
            let writes = desk.writes, reads = desk.reads, key = UUID().uuidString
            let outcome = await Task.detached { writes.setSharedTool(name, change, actKey: key) }.value
            let ticket = nextTicket()
            show(await Task.detached { reads.sharedTools() }.value, ticket)
            (error, notice, about) = (nil, nil, name)
            switch outcome {
            case .done: notice = words(name, change)
            case .refused(_, let message, _, _), .notConnected(let message), .unknown(let message): error = message
            }
            if case .service = change { settle(name) }
            waiting.removeFirst()
            if change == .remove, tool(name) == nil, desk.drawer == .sharedTool(name) { desk.drawer = nil }
        }
    }

    private func settle(_ name: String) {
        settling.insert(name)
        Task {
            try? await Task.sleep(for: .milliseconds(700))
            settling.remove(name)
        }
    }

    private func words(_ name: String, _ change: SharedToolChange) -> String? {
        switch change {
        case .enabled(let on, let ref):
            let place = ref.map { ref in list.value?.projects.first { $0.projectRef == ref }?.name ?? ref }
            return place.map { on ? tr("\(name) 已在 \($0) 中启用", "\(name) is on in \($0)") : tr("\(name) 已在 \($0) 中停用", "\(name) is off in \($0)") }
                ?? (on ? tr("\(name) 已启用", "\(name) is on") : tr("\(name) 已停用", "\(name) is off"))
        case .maintainer(let who?): return tr("\(name) 现在由 @\(who) 维护，已发信告知", "@\(who) now maintains \(name) and has been told by letter")
        case .maintainer(nil): return tr("\(name) 现在没有维护人", "\(name) has no maintainer now")
        case .service(true): return nil              // 启动要一会儿，起没起来看状态那一行。
        case .service(false): return tr("\(name) 的服务已停止", "The service of \(name) is stopped")
        case .remove: return tr("\(name) 已删除", "\(name) was removed")
        }
    }
}

private enum Column {
    static let maintainer: CGFloat = 190, used: CGFloat = 110, toggle: CGFloat = 110
}

/// 资源页的第三种：一行一个工具。
struct SharedToolTable: View {
    @ObservedObject var desk: DeskModel
    @ObservedObject var model: SharedToolsModel
    let query: String

    var body: some View {
        PanelBody(panel: model.list) { list in
            let rows = list.items.filter { $0.matches(query) }
            if rows.isEmpty {
                Text(list.items.isEmpty ? tr("暂无共享工具。会话把脚本、本地服务或 MCP 工具登记给大家用后，会显示在这里。",
                                             "No shared tools yet. Scripts, local services and MCP tools that sessions register for each other appear here.")
                     : tr("无匹配结果", "No matches"))
                    .font(Theme.Font.body).foregroundStyle(Theme.ink3).padding(.vertical, 20)
            } else {
                LazyVStack(alignment: .leading, spacing: 0, pinnedViews: .sectionHeaders) {
                    Section { ForEach(rows) { SharedToolLine(desk: desk, model: model, tool: $0) } } header: {
                        HStack(alignment: .bottom, spacing: 0) {
                            Text(tr("名称", "Name")).frame(maxWidth: .infinity, alignment: .leading)
                            Text(tr("维护人", "Maintainer")).frame(width: Column.maintainer, alignment: .leading)
                            Text(tr("最近使用", "Last used")).frame(width: Column.used, alignment: .leading)
                            Text(tr("启用", "Enabled")).frame(width: Column.toggle, alignment: .trailing)
                        }
                        .font(Theme.Font.sub.weight(.semibold)).foregroundStyle(Theme.ink2).padding(.top, 10).padding(.bottom, 8).tableHead()
                    }
                }
            }
        }
    }
}

private struct SharedToolLine: View {
    @ObservedObject var desk: DeskModel
    @ObservedObject var model: SharedToolsModel
    let tool: SharedTool
    @State private var hover = false

    var body: some View {
        HStack(spacing: 0) {
            Button { desk.drawer = .sharedTool(tool.name) } label: {
                HStack(spacing: 0) {
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: 8) {
                            Text(tool.name).font(Theme.Font.bodyBold).lineLimit(1)
                            if tool.used.error != nil { Chip(text: tr("上次出错", "Last run failed")) }
                            if let offIn { Chip(text: offIn) }
                            if let service = tool.service, service.state != .down { Chip(text: serviceWords(service, short: true)) }
                        }
                        Text(tool.description).font(Theme.Font.small).foregroundStyle(Theme.ink3).lineLimit(1)
                    }
                    .padding(.trailing, 20).frame(maxWidth: .infinity, alignment: .leading)
                    Text(keeperWords(tool)).lineLimit(1).truncationMode(.middle).padding(.trailing, 12).frame(width: Column.maintainer, alignment: .leading)
                    Text(tool.used.at.map { lastOpened($0) } ?? "—").frame(width: Column.used, alignment: .leading)
                }
                .font(Theme.Font.small).foregroundStyle(Theme.ink2).frame(minHeight: 54).contentShape(Rectangle())
            }
            .buttonStyle(.plain).focusRing()
            OnOff(title: tool.name, on: model.isOn(tool)) { model.change(tool, .enabled($0, project: nil)) }
                .frame(width: Column.toggle, alignment: .trailing)
        }
        .background(hover ? Theme.paper2 : .clear, ignoresSafeAreaEdges: [])
        .overlay(alignment: .top) { Rule() }
        .onHover { hover = $0 }
    }

    /// 全局关着时哪里都不能用，不再说某个项目；归档的项目也不算。
    private var offIn: String? {
        let names = tool.offIn.compactMap { ref in model.list.value?.projects.first { $0.projectRef == ref }?.name }
        guard model.isOn(tool), !names.isEmpty else { return nil }
        return names.count == 1 ? tr("在 \(names[0]) 停用", "Off in \(names[0])") : tr("在 \(names.count) 个项目停用", "Off in \(names.count) projects")
    }
}

/// 没有人可找的，写明为什么。
private func keeperWords(_ tool: SharedTool) -> String {
    switch tool.maintainerState {
    case .ok: "@" + (tool.maintainer ?? "")
    case .vacant: "@" + (tool.maintainer ?? "") + tr("（空缺）", " (vacant)")
    case .gone: tr("无（原岗位已撤销）", "None (position retired)")
    case .none: tr("无", "None")
    }
}

/// 服务开没开着、占多少内存；详情里再写会不会自己停。
private func serviceWords(_ service: SharedTool.Service, short: Bool = false) -> String {
    switch service.state {
    case .starting: return tr("正在启动", "Starting")
    case .down: return service.start.isEmpty ? tr("未运行", "Not running") : tr("未运行，使用时自动启动", "Not running; starts when needed")
    case .up:
        var words = [tr("运行中", "Running")]
        if let bytes = service.memory {
            let megabytes = Double(bytes) / 1_048_576
            words.append(megabytes < 1000 ? String(format: "%.0f MB", megabytes) : String(format: "%.1f GB", megabytes / 1024))
        }
        if !short, let minutes = service.idleMinutes { words.append(tr("闲置 \(minutes) 分钟后停止", "stops after \(minutes) min idle")) }
        if !short, !service.canStop { words.append(tr("不是邮局启动的", "not started by Office")) }
        return words.joined(separator: " · ")
    }
}

/// 一个共享工具的详情：谁维护、哪些项目能用、怎么跑、用得怎么样。
struct SharedToolDrawer: View {
    @ObservedObject var desk: DeskModel
    @ObservedObject var model: SharedToolsModel
    let name: String

    var body: some View {
        PanelBody(panel: model.list) { list in
            if let tool = list.items.first(where: { $0.name == name }) { detail(tool, list) }
            else { Text(tr("该条目已不存在。", "This item is no longer available.")).font(Theme.Font.body).foregroundStyle(Theme.ink2) }
        }
    }

    @ViewBuilder private func detail(_ tool: SharedTool, _ list: SharedToolList) -> some View {
        Text(tool.description).font(Theme.Font.f14).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)

        Sec(title: tr("维护人", "Maintainer"))
        HStack {
            BoxPicker(title: tr("维护人", "Maintainer"), selection: Binding(get: { model.maintainer(tool) }, set: { who in
                if who != model.maintainer(tool) { model.change(tool, .maintainer(who)) }
            }), options: keepers(tool, list))
            Spacer(minLength: 8)
        }
        if tool.maintainerState == .vacant || tool.maintainerState == .gone {
            Text(tool.maintainerState == .vacant ? tr("该岗位目前空缺。", "This position is vacant.") : tr("原岗位已撤销。", "This position was retired."))
                .font(Theme.Font.small).foregroundStyle(Theme.ink2).padding(.top, 8)
        }

        Sec(title: tr("启用范围", "Available in"))
        ForEach(model.places, id: \.ref) { place in
            let above = model.offAbove(tool, place.ref)
            line(place.title, on: tool.enabled && !above && model.isOn(tool, in: place.ref)) { model.change(tool, .enabled($0, project: place.ref)) }
                .disabled(!model.isOn(tool) || above)
        }
        line(tr("全部项目", "All projects"), bold: true, on: model.isOn(tool)) { model.change(tool, .enabled($0, project: nil)) }
            .overlay(alignment: .top) { Rule() }.padding(.top, 4)

        if let service = tool.service {
            Sec(title: tr("本地服务", "Local service"))
            HStack(spacing: 10) {
                Square(filled: service.state == .up, dashed: service.state == .starting)
                Text(serviceWords(service)).font(Theme.Font.f14).fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 8)
                if service.canStop { power(tr("停止", "Stop"), tool) { stop(tool, service) } }
                else if service.state == .down, !service.start.isEmpty { power(tr("启动", "Start"), tool) { model.change(tool, .service(running: true)) } }
            }
            .frame(minHeight: 38)
            if let error = service.error { KV(k: tr("启动失败", "Did not start"), v: tr(error, service.errorEn ?? error)) }
            KV(k: tr("地址", "Address"), v: service.check)
        }

        Sec(title: tr("使用情况", "Usage"))
        KV(k: tr("最近使用", "Last used"), v: tool.used.at.map { moment($0) + (tool.used.by.map { " · " + $0 } ?? "") } ?? tr("暂无记录", "No record"))
        if let count = tool.used.count { KV(k: tr("累计使用", "Total uses"), v: tr("\(count) 次", "\(count)")) }
        if let error = tool.used.error { KV(k: tr("上次出错", "Last run failed"), v: tr(error, tool.used.errorEn ?? error)) }
        KV(k: tr("登记", "Registered"), v: tool.registeredBy + " · " + tool.registeredAt.prefix(10))

        if !tool.params.isEmpty {
            Sec(title: tr("参数", "Parameters"))
            ForEach(tool.params, id: \.name) { param in
                VStack(alignment: .leading, spacing: 2) {
                    Text("\(Text(param.name).font(Theme.Font.f14Bold))\(Text("  " + need(param)).font(Theme.Font.small).foregroundStyle(Theme.ink3))")
                    Text(param.description + (param.enum.isEmpty ? "" : tr("。可选：", ". One of: ") + param.enum.joined(separator: ", ")))
                        .font(Theme.Font.small).foregroundStyle(Theme.ink2)
                    if let example = param.example, !example.isEmpty {
                        Text(tr("例如 ", "e.g. ") + (example.hasPrefix("/") ? (example as NSString).abbreviatingWithTildeInPath : example))
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3).lineLimit(1).truncationMode(.middle).help(example)
                    }
                }
                .textSelection(.enabled).fixedSize(horizontal: false, vertical: true).padding(.vertical, 6)
            }
        }

        Sec(title: tr("运行方式", "How it runs"))
        CommandRow(label: tool.runUrl ? tr("请求", "Request") : tool.runTool == nil ? tr("命令", "Command") : tr("MCP 服务器", "MCP server"), words: tool.run)
        KV(k: tr("MCP 工具", "MCP tool"), v: tool.runTool ?? "")
        CommandRow(label: tr("启动服务", "Start service"), words: tool.service?.start ?? [])
        CommandRow(label: tr("停止服务", "Stop service"), words: tool.service?.stop ?? [])
        if !tool.files.isEmpty {
            Sec(title: tr("文件位置", "Location"))
            ForEach(tool.files, id: \.self) { FileLine(path: $0) }
        }

        BoxButton(title: tr("删除", "Remove"), disabled: model.pending(tool, .remove)) {
            desk.confirmation = Confirmation(title: tr("删除 \(tool.name)？", "Remove \(tool.name)?"),
                                             message: tr("所有会话将无法再使用它。文件不会删除，需要时可由会话重新登记。",
                                                         "No session will be able to use it. Its files stay, and a session can register it again.")
                                                 + (tool.service?.ours == true ? tr("只有它在用的服务会一起停止。", " A service only it uses is stopped too.") : ""),
                                             button: tr("删除", "Remove")) { _ in model.change(tool, .remove) }
        }
        .padding(.top, 28)
    }

    private func power(_ title: String, _ tool: SharedTool, _ action: @escaping () -> Void) -> some View {
        BoxButton(title: title, disabled: model.switching(tool), small: true, action: action)
    }

    private func stop(_ tool: SharedTool, _ service: SharedTool.Service) {
        let warnings = [service.inUse ? tr("有会话正在使用它，停止后那次运行会中断。", "A session is using it now, and that run will be cut off.") : nil,
                        service.ours || service.state != .up ? nil : tr("停止期间，别的程序也用不了它。", "Other programs cannot use it either while it is stopped.")].compactMap { $0 }
        guard !warnings.isEmpty else { return model.change(tool, .service(running: false)) }
        desk.confirmation = Confirmation(title: tr("停止 \(tool.name) 的服务？", "Stop the service of \(tool.name)?"),
                                         message: warnings.joined(separator: tr("", " ")),
                                         button: tr("停止", "Stop")) { _ in model.change(tool, .service(running: false)) }
    }

    private func line(_ title: String, bold: Bool = false, on: Bool, set: @escaping (Bool) -> Void) -> some View {
        HStack(spacing: 10) {
            Text(title).font(bold ? Theme.Font.f14Bold : Theme.Font.f14).lineLimit(1).truncationMode(.middle)
            Spacer(minLength: 8)
            OnOff(title: title, on: on, set: set)
        }
        .frame(minHeight: bold ? 44 : 38)
    }

    /// 现在的维护人不在岗位表里（个人会话，或已撤销的岗位）时，也要列出来，不然方框是空的。
    private func keepers(_ tool: SharedTool, _ list: SharedToolList) -> [(value: String?, title: String)] {
        let extra = [tool.maintainer, model.maintainer(tool)].compactMap { $0 }.filter { !list.positions.contains($0) }
        return [(nil, tr("无", "None"))] + (Set(extra).sorted() + list.positions).map { ($0, "@" + $0) }
    }

    private func need(_ param: SharedTool.Parameter) -> String {
        if let value = param.default { return tr("默认 \(value)", "default \(value)") }
        return param.optional ? tr("可不填", "optional") : tr("必填", "required")
    }
}

/// 一条命令。文件只写名字，不写长路径；完整的在悬停提示里，右键可复制。
private struct CommandRow: View {
    let label: String, words: [String]
    var body: some View {
        if !words.isEmpty {
            let full = words.map(quoted).joined(separator: " ")
            Labelled(label: label) {
                Text(words.map { whole(quoted($0.hasPrefix("/") ? ($0 as NSString).lastPathComponent : $0)) }.joined(separator: " "))
                    .font(Theme.Font.mono).lineSpacing(3).fixedSize(horizontal: false, vertical: true)
                    .contentShape(Rectangle()).help(full)
                    .contextMenu { Button(tr("复制完整命令", "Copy full command")) { NSPasteboard.general.clearContents(); NSPasteboard.general.setString(full, forType: .string) } }
            }
        }
    }

    /// 只在词和词之间换行，不在 -- 或 / 后面断开；一行放不下的词除外。
    private func whole(_ word: String) -> String {
        word.map { "-/?&".contains($0) ? "\($0)\u{2060}" : String($0) }.joined()
    }

    private func quoted(_ word: String) -> String {
        word.isEmpty || word.contains(where: \.isWhitespace) ? "'" + word.replacingOccurrences(of: "'", with: "'\\''") + "'" : word
    }
}

/// 刚才那次改动的结果。
struct SharedToolOutcome: View {
    @ObservedObject var model: SharedToolsModel
    let name: String
    var body: some View {
        if model.about == name, let line = model.error ?? model.notice { OutcomeBar(line: line, failed: model.error != nil) }
    }
}
