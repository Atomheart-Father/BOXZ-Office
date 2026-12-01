import SwiftUI
import OfficeClient

struct ResourceToggle: Sendable, Equatable {
    let action: NativeResourceAction
    let project: String?
    let workspace: String?
    let key: String

    init(action: NativeResourceAction, project: String?, workspace: String?, key: String = UUID().uuidString) {
        self.action = action
        self.project = project
        self.workspace = workspace
        self.key = key
    }

    func complete(in item: NativeResource) -> Bool {
        guard item.managedControl?.enabled == action.enabled, !item.hasHostConflict else { return false }
        // `apply` is the same-direction reconciliation: the intent does not
        // change, so completion also requires every installed host to match it.
        return action.kind != .apply || item.managedControl?.needsReconcile != true
    }

    /// 只在最新清单仍是同一作用域、同一动作时复用旧的未决意图。
    func retry(for item: NativeResource, project: String?, workspace: String?) -> ResourceToggle? {
        guard self.project == project, self.workspace == workspace,
              item.action == action, !complete(in: item) else { return nil }
        return self
    }
}

struct ResourcesPage: View {
    @ObservedObject var desk: DeskModel
    @State private var project: String?
    @State private var workspace: String?
    @State private var inventory: Panel<NativeResourceInventory> = .loading
    @State private var inventoryRefresh = 0
    @State private var editing = false
    @State private var error: String?
    @State private var unfinished: [String: ResourceToggle] = [:]
    @State private var skillsOpen = false
    @State private var mcpOpen = true
    @State private var scanning = false
    @State private var scanSummary: MCPScanSummary?
    @State private var scanReport: MCPScanReport?
    @State private var scanNotice: String?
    /// 写入成功后给当前作用域一次重载说明；不把“是否重载”伪装成可观测状态。
    @State private var reloadNotice: String?

    init(desk: DeskModel) {
        self.desk = desk
        _project = State(initialValue: desk.resourcesProject)
    }

    var body: some View {
        PageScaffold {
            PageTitle(title: Page.resources.title) { EmptyView() }
            FlowLayout(spacing: 8) {
                BoxButton(title: tr("全局", "Global"), primary: project == nil) { select(nil) }
                ForEach(desk.projects.value ?? []) { item in
                    BoxButton(title: item.name.isEmpty ? item.ref : item.name, primary: project == item.ref) {
                        select(item.ref)
                    }
                }
            }
            .padding(.vertical, 20)
            .disabled(editing)
            if let result = inventory.value, result.workspaceRefs.count > 1 {
                Picker(tr("工作区", "Workspace"), selection: Binding(get: {
                    workspace ?? result.workspaceRef ?? ""
                }, set: { selected in
                    workspace = selected
                    unfinished.removeAll()
                    reload()
                })) {
                    ForEach(result.workspaceRefs, id: \.self) { Text($0).tag($0) }
                }
                .fixedSize()
                .disabled(editing)
                .padding(.bottom, 12)
            }
            scanScope
            Text(tr("已应用表示宿主配置已写入。",
                    "Applied means the host configuration has been written."))
                .font(Theme.Font.small).foregroundStyle(Theme.ink3)
            if let reloadNotice {
                Text(reloadNotice).font(Theme.Font.small).foregroundStyle(Theme.ink2)
            }
            if project == nil {
                Text(tr("托管 MCP 在全局启用后，项目默认可用。重新启用会保留项目单独禁用的选择。",
                        "Projects inherit enabled managed MCP servers. Re-enabling a server keeps project opt-outs."))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3)
            } else {
                Text(tr("项目继承全局 MCP 设置；这里的开关只作用于所选工作区。",
                        "The project inherits the global MCP setting; switches here only affect the selected workspace."))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
            if let error {
                Text(error).font(Theme.Font.small).foregroundStyle(Theme.bad).textSelection(.enabled).padding(.top, 8)
            }
            scanFeedback
            PanelBody(panel: inventory) { result in
                VStack(alignment: .leading, spacing: 0) {
                    if result.sharedWorkspace {
                        Text(tr("这个工作区由多个项目共用，项目开关只读。", "This workspace is shared by multiple projects. Its project controls are read-only."))
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3).padding(.bottom, 12)
                    } else if project != nil && result.workspaceRef == nil {
                        Text(tr("这个项目没有已映射的本机工作区。", "This project has no mapped local workspace."))
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                    let readOnly = result.sharedWorkspace || (project != nil && result.workspaceRef == nil)
                    resourceList("Skills", items: result.items(ofKind: "skill"),
                                 workspace: result.workspaceRef, expanded: $skillsOpen, readOnly: readOnly)
                    resourceList("MCP", items: result.items(ofKind: "mcp"),
                                 workspace: result.workspaceRef, expanded: $mcpOpen, readOnly: readOnly)
                }.padding(.top, 18)
            }
        }
        .task(id: inventoryRefresh) {
            let reads = desk.reads, project = project, workspace = workspace
            let result = await Task.detached { reads.nativeResources(project: project, workspace: workspace) }.value
            if !Task.isCancelled { inventory = .done(result) }
        }
        .onChange(of: desk.resourceRefresh) { _, _ in scanMCP() }
        .onChange(of: desk.resourcesProject) { ref in
            guard ref != project else { return }
            project = ref
            workspace = nil
            unfinished.removeAll()
            reload()
        }
    }

    /// 扫描范围写在按钮下面，避免把「全局」和「当前项目工作区」混成一个动作。
    @ViewBuilder private var scanScope: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 8) {
                Text(scanScopeText).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                if scanning {
                    ProgressView().controlSize(.small)
                }
            }
            if let scanBlockedReason {
                Text(scanBlockedReason).font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
        }
        .padding(.bottom, 6)
    }

    @ViewBuilder private var scanFeedback: some View {
        if scanning {
            Text(tr("正在扫描本机 MCP…", "Scanning for local MCP…"))
                .font(Theme.Font.small).foregroundStyle(Theme.ink2).padding(.top, 8)
        } else if let summary = scanSummary {
            VStack(alignment: .leading, spacing: 6) {
                if summary.registered == 0 && summary.matched == 0 && summary.conflicts == 0 && summary.skipped == 0 {
                    Text(tr("扫描完成，未发现可共享的本机 MCP。", "Scan complete; no shareable local MCP servers were found."))
                        .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                } else {
                    FlowLayout(spacing: 8) {
                        Text(tr("扫描完成", "Scan complete")).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                        Chip(text: tr("已登记 \(summary.registered)", "Registered \(summary.registered)"))
                        Chip(text: tr("已存在 \(summary.matched)", "Matched \(summary.matched)"))
                        Chip(text: tr("冲突 \(summary.conflicts)", "Conflicts \(summary.conflicts)"),
                             style: summary.conflicts > 0 ? .dashed : .plain)
                        Chip(text: tr("跳过 \(summary.skipped)", "Skipped \(summary.skipped)"),
                             style: summary.skipped > 0 ? .dashed : .plain)
                    }
                    if summary.conflicts > 0 || summary.skipped > 0 {
                        Text(tr("冲突或跳过的条目未登记，原设置保持不变。修改宿主配置中的同名条目后，点右上角刷新重试。",
                                "Conflicting or skipped entries were not added; existing settings are unchanged. Edit the same-name entry in the host configuration, then choose Refresh in the top bar."))
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                }
                if let report = scanReport, !report.conflicts.isEmpty {
                    scanConflictList(report.conflicts)
                }
            }
            .padding(.top, 8)
        } else if let scanNotice {
            Text(scanNotice).font(Theme.Font.small).foregroundStyle(Theme.ink2).padding(.top, 8)
        }
    }

    /// 只展示扫描已经返回的服务名和原生来源；没有来源就不补路径，也不另开分配页。
    private func scanConflictList(_ items: [MCPScanItem]) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(tr("冲突条目", "Conflicting entries"))
                .font(Theme.Font.small.weight(.semibold)).foregroundStyle(Theme.ink2)
            ForEach(Array(items.prefix(6))) { item in
                VStack(alignment: .leading, spacing: 2) {
                    Text(item.name.isEmpty ? tr("未命名", "Unnamed") : item.name)
                        .font(Theme.Font.small)
                    ForEach(item.sources) { source in
                        HStack(alignment: .firstTextBaseline, spacing: 8) {
                            if !source.host.isEmpty {
                                Text(source.host).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                            }
                            if !source.source.isEmpty {
                                Text(source.source).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                                    .lineLimit(1).truncationMode(.middle)
                            }
                        }
                    }
                }.textSelection(.enabled)
            }
            if items.count > 6 {
                Text(tr("…另有 \(items.count - 6) 项", "…and \(items.count - 6) more"))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
        }
    }

    private var projectName: String? {
        guard let project else { return nil }
        return (desk.projects.value ?? []).first { $0.ref == project }?.name ?? project
    }

    private var selectedWorkspace: String? {
        workspace ?? inventory.value?.workspaceRef
    }

    private var scanScopeText: String {
        guard let projectName else {
            return tr("扫描范围：全局配置与所有已登记工作区",
                      "Scan scope: global configuration and all registered workspaces")
        }
        if let selectedWorkspace {
            return tr("扫描范围：\(projectName) · \(selectedWorkspace) 工作区",
                      "Scan scope: \(projectName) · \(selectedWorkspace) workspace")
        }
        guard inventory.value != nil else {
            return tr("扫描范围：\(projectName)（读取工作区…）", "Scan scope: \(projectName) (loading workspace…)")
        }
        return tr("扫描范围：\(projectName)（无已映射工作区）", "Scan scope: \(projectName) (no mapped workspace)")
    }

    private var scanBlockedReason: String? {
        guard project != nil else { return nil }
        guard let inventory = inventory.value else { return nil }
        if inventory.workspaceRef == nil {
            return tr("这个项目没有已映射的本机工作区，无法扫描。",
                      "This project has no mapped local workspace, so it cannot be scanned.")
        }
        if inventory.sharedWorkspace {
            return tr("这个工作区由多个项目共用，不能登记扫描结果。",
                      "This workspace is shared by multiple projects, so scan results cannot be registered here.")
        }
        return nil
    }

    private var canScan: Bool {
        guard !editing else { return false }
        guard project != nil else { return true }
        guard let inventory = inventory.value else { return false }
        return inventory.workspaceRef != nil && !inventory.sharedWorkspace
    }

    private var emptyMCPText: String {
        scanSummary == nil
            ? tr("尚未发现本机 MCP。点击右上角「刷新」检查宿主配置。",
                 "No local MCP servers discovered yet. Choose Refresh in the top bar to check host settings.")
            : tr("没有可共享的本机 MCP。", "No shareable local MCP servers.")
    }

    private func scanMCP() {
        guard !scanning else { return }
        // 顶栏刷新就是用户重新检查配置的动作；旧的写入提示不再代表当前状态。
        reloadNotice = nil
        guard !desk.isFixture, canScan else {
            // 顶栏 Refresh 在不可扫描的范围（只读/共享工作区、无映射、夹具）里仍重读现有清单。
            refreshInventory()
            return
        }
        editing = true
        scanning = true
        error = nil
        scanSummary = nil
        scanReport = nil
        scanNotice = nil
        mcpOpen = true
        let writes = desk.writes, project = project, workspace = selectedWorkspace
        let key = UUID().uuidString
        Task {
            let result = await Task.detached {
                writes.scanLocalMCP(project: project, workspace: workspace, actKey: key)
            }.value
            switch result {
            case .done(let done):
                scanSummary = done.mcpScanSummary
                scanReport = done.scanReport
                if scanSummary == nil {
                    scanNotice = tr("扫描完成，清单已刷新。", "Scan complete; the list has been refreshed.")
                }
            case .refused(_, let message, _, _), .notConnected(let message), .unknown(let message, _):
                error = message
            }
            editing = false
            scanning = false
            refreshInventory()
        }
    }

    private func select(_ ref: String?) {
        guard ref != project else { return }
        project = ref
        workspace = nil
        unfinished.removeAll()
        reload()
    }

    private func reload() {
        error = nil
        scanSummary = nil
        scanReport = nil
        scanNotice = nil
        reloadNotice = nil
        inventory = .loading
        inventoryRefresh += 1
    }

    private func refreshInventory() {
        inventory = .loading
        inventoryRefresh += 1
    }

    private func resourceList(_ title: String, items: [NativeResource], workspace: String?,
                              expanded: Binding<Bool>, readOnly: Bool) -> some View {
        DisclosureGroup(isExpanded: expanded) {
            if expanded.wrappedValue {
                if items.isEmpty {
                    Text(title == "MCP" ? emptyMCPText : tr("未发现 Skill", "No skills found"))
                        .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                } else {
                    resourceRows(items, workspace: workspace, readOnly: readOnly)
                }
            }
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Text(title).font(Theme.Font.sectionTitle)
                Text(items.count.formatted()).font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
            .padding(.vertical, 8)
        }
        .padding(.bottom, 16)
    }

    private func resourceRows(_ items: [NativeResource], workspace: String?, readOnly: Bool) -> some View {
        LazyVStack(alignment: .leading, spacing: 0) {
            ForEach(items) { item in
                Rule(color: Theme.ink)
                HStack(spacing: 12) {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(item.name).font(Theme.Font.body.weight(.semibold)).textSelection(.enabled)
                        Text(resourceStatus(item, readOnly: readOnly)).font(Theme.Font.sub).foregroundStyle(Theme.ink3)
                    }
                    Spacer(minLength: 8)
                    let retry = unfinished[item.id].flatMap {
                        $0.retry(for: item, project: project, workspace: workspace)
                    }
                    if let action = retry?.action ?? item.action, !desk.isFixture {
                        BoxButton(title: actionTitle(action, item: item), primary: action.enabled) {
                            set(item.id, intent: retry ?? ResourceToggle(action: action, project: project, workspace: workspace))
                        }
                        .disabled(editing)
                    } else if item.managedControl?.blockedByGlobal == true {
                        Text(tr("全局已禁用", "Disabled globally")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    } else {
                        Text(tr("只读", "Read-only")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                }.frame(minHeight: 44)
            }
        }
    }

    private func actionTitle(_ action: NativeResourceAction, item: NativeResource) -> String {
        switch action.kind {
        case .apply: action.enabled ? tr("应用", "Apply") : tr("同步停用", "Apply off")
        case .enable: tr("启用", "Enable")
        case .disable: item.skillInherited == true || item.skillSourceUnavailable == true || item.skillConflict == true
            ? tr("移除链接", "Remove links") : tr("禁用", "Disable")
        }
    }

    /// 只写清单能证明的事实：登记、已应用/待应用/冲突。
    /// absent host 的 managed_match 也是 false；只读范围不把它误报成冲突。
    private func resourceStatus(_ item: NativeResource, readOnly: Bool) -> String {
        if item.kind == "skill" {
            var parts: [String] = []
            if let source = item.sourceWorkspace {
                let folder = URL(fileURLWithPath: source).lastPathComponent
                parts.append(tr("来源：\(folder)", "Source: \(folder)"))
            }
            if item.skillSourceUnavailable == true { parts.append(tr("原件不可用", "Source unavailable")) }
            if item.skillInherited == true { parts.append(tr("继承全局", "Inherited from global")) }
            if item.skillConflict == true { parts.append(tr("同名冲突", "Name conflict")) }
            if item.hosts.contains(where: { $0.linked == true }) {
                parts.append(tr("当前范围已链接", "Linked in this scope"))
            }
            for (state, label) in [(true as Bool?, tr("可用", "Available")),
                                    (false as Bool?, tr("未启用", "Off")),
                                    (nil, tr("状态未知", "Unknown"))] {
                let hosts = item.hosts.filter { $0.enabled == state }.map { hostName($0.host) }
                if !hosts.isEmpty { parts.append("\(label) \(hosts.joined(separator: ", "))") }
            }
            return parts.joined(separator: " · ")
        }
        if item.managedControl?.hostRelativeLaunch == true {
            return tr("启动路径依赖原宿主 · 在宿主中管理", "Launch path depends on the original host · Manage there")
        }
        var parts = [tr("已登记", "Registered")]
        if !readOnly, item.hasHostConflict {
            parts.append(tr("冲突", "Conflict"))
        } else if item.managedControl?.needsReconcile == true {
            parts.append(tr("待应用", "Not applied"))
        } else if item.hasMatchedHost || item.managedControl?.canToggle == true {
            // 可写且不需要同步，说明清单已经接受了当前意图；不再只凭缺省字段猜。
            parts.append(tr("已应用", "Applied"))
        }
        if item.isAGYGlobalOnly {
            // AGY 的项目配置不覆盖继承的全局条目；这一行只能从全局开关处理。
            parts.append(tr("AGY 仅支持全局禁用", "AGY can only be disabled globally"))
        }
        return parts.joined(separator: " · ")
    }

    private func set(_ id: String, intent: ResourceToggle) {
        guard !editing else { return }
        // 点击时再看一眼最新清单：作用域、权限或动作已经变了，就不复用旧意图。
        guard let current = inventory.value?.items.first(where: { $0.id == id }),
              current.action == intent.action,
              intent.project == project, intent.workspace == selectedWorkspace else { return }
        editing = true
        error = nil
        let workspaceSelection = workspace
        let workspace = intent.workspace
        let project = project, writes = desk.writes, reads = desk.reads
        let scope = reloadScopeLabel(project: project, workspace: workspace)
        let notice = tr("已写入 \(scope) 配置；运行中的宿主需在下次启动或重载后生效。",
                        "Wrote the \(scope) configuration; a running host takes effect on its next launch or reload.")
        Task {
            let (message, unknown) = await Task.detached { () -> (String?, Bool) in
                switch writes.setNativeResource(id, host: "shared", enabled: intent.action.enabled,
                                                expected: intent.action.expected,
                                                project: project, workspace: workspace, actKey: intent.key) {
                case .done:
                    return (nil, false)
                case .refused(_, let message, _, _), .notConnected(let message):
                    return (message, false)
                case .unknown(let message, _):
                    return (message, true)
                }
            }.value
            // 默认工作区也有请求 ref，切换只看界面实际选项是否改变。
            guard self.project == project, self.workspace == workspaceSelection else {
                editing = false
                return
            }
            let result = await Task.detached { reads.nativeResources(project: project, workspace: workspace) }.value
            guard self.project == project, self.workspace == workspaceSelection else {
                editing = false
                return
            }
            let panel = Panel.done(result)
            let updated = panel.value?.items.first { $0.id == id }
            let removedMissing = current.skillSourceUnavailable == true && !intent.action.enabled
                && panel.value != nil && updated == nil
            let complete = removedMissing || updated.map(intent.complete(in:)) == true
            let retry = unknown && !complete && updated.map {
                intent.retry(for: $0, project: project, workspace: workspace) != nil
            } == true
            unfinished[id] = retry ? intent : nil
            if !unknown && complete { reloadNotice = notice }
            error = message
            inventory = panel
            editing = false
        }
    }

    private func reloadScopeLabel(project: String?, workspace: String?) -> String {
        guard let project else { return tr("全局", "global") }
        let name = (desk.projects.value ?? []).first { $0.ref == project }?.name ?? project
        return workspace.map { tr("\(name) · \($0) 项目", "\(name) · \($0) project") }
            ?? tr("\(name) 项目", "\(name) project")
    }
}
