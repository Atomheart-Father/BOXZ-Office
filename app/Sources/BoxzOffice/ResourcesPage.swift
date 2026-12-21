import AppKit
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
        guard item.managedControl?.enabled == action.enabled else { return false }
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

/// Reuse an act key only after the previous result was unknown; every other
/// submit gets a fresh key so a refused or finished request can be submitted again.
func workspaceActKey(reusing prior: (ref: String, path: String, expectedPath: String?, project: String?, key: String)?,
                     ref: String, path: String, expectedPath: String?, project: String?) -> String {
    if let prior, prior.ref == ref, prior.path == path, prior.expectedPath == expectedPath,
       prior.project == project { return prior.key }
    return UUID().uuidString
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
    @State private var query = ""
    @State private var skillsOpen = false
    @State private var mcpOpen = true
    @State private var scanning = false
    @State private var scanSummary: MCPScanSummary?
    @State private var scanReport: MCPScanReport?
    @State private var scanNotice: String?
    /// 写入成功后给当前作用域一次重载说明；不把“是否重载”伪装成可观测状态。
    @State private var reloadNotice: String?
    @State private var pendingWorkspacePath: String?
    @State private var newWorkspaceName = ""
    @State private var addingWorkspace = false
    @State private var pendingSharedRef: String?
    @State private var pendingSharedPath: String?
    @State private var pendingSharedExpected: String?
    @State private var confirmingSharedChange = false
    @State private var pendingRemoval: String?
    @State private var unknownWorkspace: (ref: String, path: String, expectedPath: String?, project: String?, key: String)?
    @State private var selectedVersions: [String: String] = [:]

    init(desk: DeskModel) {
        self.desk = desk
        _project = State(initialValue: desk.resourcesProject)
        if let known = desk.resourceInventories[[desk.resourcesProject, nil]] { _inventory = State(initialValue: .done(.ok(known))) }
    }

    var body: some View {
        PageScaffold {
            PageTitle(title: Page.resources.title) { EmptyView() }
            FlowLayout(spacing: 8) {
                BoxButton(title: tr("全局", "Global"), primary: project == nil) { select(nil) }
                ForEach(desk.projects.value ?? []) { item in
                    BoxButton(title: item.displayName, primary: project == item.ref) {
                        select(item.ref)
                    }
                }
            }
            .padding(.vertical, 20)
            .disabled(editing)
            if let result = inventory.value, result.workspaceRefs.count > 1 {
                HStack(spacing: 12) {
                    Text(tr("工作区", "Workspace")).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                    BoxPicker(title: tr("工作区", "Workspace"), selection: Binding(get: {
                        workspace ?? result.workspaceRef ?? ""
                    }, set: { selected in
                        workspace = selected
                        unfinished.removeAll()
                        reload()
                    }), options: result.workspaceRefs.map { ($0, $0) })
                }
                .disabled(editing)
                .padding(.bottom, 12)
            }
            scanScope
            workspaceScope
            // 结果和出错都占这一行的位置：点完开关，下面的列表不往下跳。
            Text(error ?? reloadNotice ?? tr("已应用表示宿主配置已写入。", "Applied means the host configuration has been written."))
                .font(Theme.Font.small).foregroundStyle(error != nil ? Theme.bad : reloadNotice != nil ? Theme.ink2 : Theme.ink3)
                .textSelection(.enabled)
            if project == nil {
                Text(tr("托管 MCP 在全局启用后，项目默认可用。重新启用会保留项目单独禁用的选择。",
                        "Projects inherit enabled managed MCP servers. Re-enabling a server keeps project opt-outs."))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3)
            } else {
                Text(tr("项目继承全局 MCP 设置；这里的开关只作用于所选工作区。",
                        "The project inherits the global MCP setting; switches here only affect the selected workspace."))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
            scanFeedback
            PanelBody(panel: inventory) { result in
                VStack(alignment: .leading, spacing: 0) {
                    let readOnly = result.sharedWorkspace || (project != nil && result.workspaceRef == nil)
                    if !result.items.isEmpty {
                        SearchField(prompt: tr("按名称搜索", "Search by name"), text: $query).padding(.bottom, 12)
                    }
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
            if !Task.isCancelled { show(result, project: project, workspace: workspace) }
        }
        // Header refresh is a pure re-read: no host config write and no extra
        // scan button. Explicit MCP registration stays a separate explicit action.
        .onChange(of: desk.resourceRefresh) { _, _ in scanMCP() }
        .onChange(of: desk.resourcesProject) { ref in
            guard ref != project else { return }
            project = ref
            workspace = nil
            unfinished.removeAll()
            unknownWorkspace = nil
            reload()
        }
        .alert(tr("新增工作区", "Add workspace"), isPresented: $addingWorkspace) {
            TextField(tr("工作区逻辑名", "Workspace name"), text: $newWorkspaceName)
            Button(tr("取消", "Cancel"), role: .cancel) { pendingWorkspacePath = nil }
            Button(tr("添加", "Add")) {
                // Never send expected_path for a new name: a collision is refused by Core
                // instead of silently overwriting another project's mapping.
                if let path = pendingWorkspacePath {
                    submitWorkspace(ref: newWorkspaceName, path: path, expectedPath: nil)
                }
                pendingWorkspacePath = nil
            }
        } message: {
            Text(pendingWorkspacePath ?? "")
        }
        .confirmationDialog(tr("修改共享目录？", "Change the shared folder?"),
                            isPresented: $confirmingSharedChange, titleVisibility: .visible) {
            Button(tr("取消", "Cancel"), role: .cancel) { clearPendingSharedChange() }
            Button(tr("继续修改", "Change anyway"), role: .destructive) {
                if let ref = pendingSharedRef, let path = pendingSharedPath {
                    submitWorkspace(ref: ref, path: path, expectedPath: pendingSharedExpected)
                }
                clearPendingSharedChange()
            }
        } message: {
            Text(tr("修改该共享目录会同时影响共用它的项目。",
                    "Changing this shared folder also affects every project using it."))
        }
        .confirmationDialog(tr("移除工作区“\(pendingRemoval ?? "")”？", "Remove workspace “\(pendingRemoval ?? "")”?"),
                            isPresented: Binding(get: { pendingRemoval != nil }, set: { if !$0 { pendingRemoval = nil } }),
                            titleVisibility: .visible, presenting: pendingRemoval) { ref in
            Button(tr("取消", "Cancel"), role: .cancel) {}
            Button(tr("移除", "Remove"), role: .destructive) {
                submitWorkspace(ref: ref, path: "", expectedPath: nil, remove: true)
            }
        } message: { _ in
            Text(tr("只从这个项目里移除，文件夹和里面的文件都不动。",
                    "This only takes it out of the project. The folder and its files stay."))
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
                    if summary.conflicts > 0 {
                        Text(tr("冲突的条目未登记，原设置保持不变。修改宿主配置中的同名条目后，点右上角刷新重试。",
                                "Conflicting entries were not added; existing settings are unchanged. Edit the same-name entry in the host configuration, then choose Refresh in the top bar."))
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                    let skipped = scanReport?.skipped.compactMap { item in skipReason(item.reason).map { "\(item.name)（\($0)）" } } ?? []
                    if !skipped.isEmpty {
                        let names = Array(Set(skipped)).sorted().joined(separator: tr("、", ", "))
                        Text(tr("没有登记，留在原处：", "Left where they are: ") + names)
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3).fixedSize(horizontal: false, vertical: true)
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

    /// 邮局自己的条目和工具插件自带的不用说明。
    private func skipReason(_ code: String) -> String? {
        switch code {
        case "credentials": tr("带密钥或私有参数", "keys or private arguments")
        case "external": tr("外网地址", "external address")
        case "host-relative-launch": tr("只有原来的工具能启动", "only its own tool can start it")
        case "invalid": tr("写法不认识", "unrecognised format")
        default: nil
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

    @ViewBuilder private var workspaceScope: some View {
        let mappedPath = selectedWorkspace.flatMap { inventory.value?.workspacePaths?[$0] }
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(tr("本机目录", "Local folder")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
            if let project {
                Text(mappedPath ?? tr("还没选文件夹", "No folder yet"))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink2)
                    .lineLimit(1).truncationMode(.middle).textSelection(.enabled)
                    .help(project)
            } else if desk.contextWorkspaces.isEmpty {
                Text(tr("全局：新增工作区后可被项目引用", "Global: add a workspace, then reference it from a project"))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink2)
            } else {
                Text(tr("已登记工作区：\(desk.contextWorkspaces.joined(separator: "、"))",
                        "Registered workspaces: \(desk.contextWorkspaces.joined(separator: ", "))"))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink2)
                    .lineLimit(1).truncationMode(.middle)
            }
            Spacer(minLength: 8)
            if let workspace = selectedWorkspace {
                BoxButton(title: tr("修改目录", "Change folder"), disabled: editing) {
                    chooseWorkspaceFolder(change: workspace, expectedPath: mappedPath)
                }
                if project != nil {
                    BoxButton(title: tr("移除", "Remove"), disabled: editing) { pendingRemoval = workspace }
                }
            }
            BoxButton(title: tr("新增工作区", "Add workspace"), disabled: editing) {
                chooseWorkspaceFolder(change: nil, expectedPath: nil)
            }
        }
        .padding(.bottom, 8)
        ForEach((inventory.value?.missingWorkspaces ?? [:]).sorted { $0.key < $1.key }, id: \.key) { ref, path in
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(tr("文件夹不在了：\(ref)", "Folder not found: \(ref)")).font(Theme.Font.small).foregroundStyle(Theme.bad)
                Text(path).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                    .lineLimit(1).truncationMode(.middle).textSelection(.enabled)
                Spacer(minLength: 8)
                BoxButton(title: tr("修改目录", "Change folder"), disabled: editing) {
                    chooseWorkspaceFolder(change: ref, expectedPath: path)
                }
                BoxButton(title: tr("移除", "Remove"), disabled: editing) { pendingRemoval = ref }
            }
            .padding(.bottom, 8)
        }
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
        return tr("扫描范围：\(projectName)（还没有工作区）", "Scan scope: \(projectName) (no workspace yet)")
    }

    private var scanBlockedReason: String? {
        guard project != nil else { return nil }
        guard let inventory = inventory.value else { return nil }
        if inventory.workspaceRef == nil {
            return tr("这个项目还没有工作区，先在这里新增一个。",
                      "This project has no workspace yet. Add one here first.")
        }
        if inventory.sharedWorkspace {
            return tr("这个文件夹被几个项目共用，或放着全局设置，这里只能看，不能改。",
                      "Several projects share this folder, or it holds global settings, so it is read-only here.")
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

    private func clearPendingSharedChange() {
        pendingSharedRef = nil
        pendingSharedPath = nil
        pendingSharedExpected = nil
    }

    private func chooseWorkspaceFolder(change: String?, expectedPath: String?) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        panel.prompt = change == nil ? tr("新增", "Add") : tr("选择", "Choose")
        guard panel.runModal() == .OK, let url = panel.url else { return }
        if let change {
            if inventory.value?.sharedWorkspace == true {
                pendingSharedRef = change
                pendingSharedPath = url.path
                pendingSharedExpected = expectedPath
                confirmingSharedChange = true
            } else {
                submitWorkspace(ref: change, path: url.path, expectedPath: expectedPath)
            }
        } else {
            pendingWorkspacePath = url.path
            // 逻辑名不能含空白（Core 的 check_ref 规则）；默认把目录名里的空白换成连字符，仍可在弹窗里改。
            newWorkspaceName = url.lastPathComponent.split(whereSeparator: \.isWhitespace).joined(separator: "-")
            addingWorkspace = true
        }
    }

    private func submitWorkspace(ref: String, path: String, expectedPath: String?, remove: Bool = false) {
        let ref = ref.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !ref.isEmpty else {
            error = tr("请填写工作区逻辑名", "Enter a workspace name")
            return
        }
        editing = true
        error = nil
        reloadNotice = nil
        let writes = desk.writes, project = project
        let actKey = workspaceActKey(reusing: unknownWorkspace, ref: ref, path: path,
                                     expectedPath: expectedPath, project: project)
        Task {
            let result = await Task.detached {
                writes.setWorkspace(ref: ref, path: path, projectRef: project,
                                    reason: remove ? tr("从 App 移除工作区", "Remove the workspace from the App")
                                        : tr("从 App 选择工作区目录", "Choose workspace directory from the App"),
                                    expectedPath: expectedPath, remove: remove, actKey: actKey)
            }.value
            switch result {
            case .done(let done):
                unknownWorkspace = nil
                if project != nil, project == self.project, done.state != "pending" { workspace = remove ? nil : ref }
                reload()
                reloadNotice = done.state == "pending"
                    ? tr("工作区申请已提交，等待批准。", "Workspace request submitted; waiting for approval.")
                    : remove ? tr("工作区“\(ref)”已移除，文件没有动。", "Workspace “\(ref)” removed; its files are untouched.")
                    : tr("工作区文件夹已更新。", "Workspace folder updated.")
            case .refused(_, let message, _, _), .notConnected(let message):
                unknownWorkspace = nil
                error = message
            case .unknown(let message):
                unknownWorkspace = (ref, path, expectedPath, project, actKey)
                error = message + tr("；请用相同名称和目录重试。", "; retry with the same name and folder.")
            }
            editing = false
        }
    }

    private func scanMCP() {
        guard !scanning else { return }
        // 顶栏刷新就是用户重新检查配置的动作；旧的写入提示不再代表当前状态。
        reloadNotice = nil
        guard canScan else {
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
            case .refused(_, let message, _, _), .notConnected(let message), .unknown(let message):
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
        inventory = desk.resourceInventories[[project, workspace]].map { .done(.ok($0)) } ?? .loading
        inventoryRefresh += 1
    }

    private func show(_ result: Outcome<NativeResourceInventory>, project: String?, workspace: String?) {
        if case .ok(let read) = result { desk.resourceInventories[[project, workspace]] = read }
        inventory = .done(result)
    }

    private func refreshInventory() {
        inventory = desk.resourceInventories[[project, workspace]].map { .done(.ok($0)) } ?? .loading
        inventoryRefresh += 1
    }

    private func resourceList(_ title: String, items: [NativeResource], workspace: String?,
                              expanded: Binding<Bool>, readOnly: Bool) -> some View {
        let searching = !query.trimmingCharacters(in: .whitespaces).isEmpty
        let shown = items.filter { $0.matches(query) }
        let open = Binding(get: { searching || expanded.wrappedValue }, set: { if !searching { expanded.wrappedValue = $0 } })
        return DisclosureGroup(isExpanded: open) {
            if open.wrappedValue {
                if searching && shown.isEmpty {
                    Text(tr("没有匹配的", "No matches")).font(Theme.Font.small).foregroundStyle(Theme.ink3).frame(maxWidth: .infinity, alignment: .leading)
                } else if items.isEmpty {
                    Text(title == "MCP" ? emptyMCPText : tr("未发现 Skill", "No skills found"))
                        .font(Theme.Font.small).foregroundStyle(Theme.ink3).frame(maxWidth: .infinity, alignment: .leading)
                } else {
                    resourceRows(shown, workspace: workspace, readOnly: readOnly)
                }
            }
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Text(title).font(Theme.Font.sectionTitle)
                Text(Set(shown.map(\.groupKey)).count.formatted()).font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
            .padding(.vertical, 8)
        }
        .padding(.bottom, 16)
    }

    private func resourceRows(_ items: [NativeResource], workspace: String?, readOnly: Bool) -> some View {
        // Backend may keep different-content versions as separate safe identities;
        // the page still presents one row per name and an explicit version picker.
        var order: [String] = []
        var groups: [String: [NativeResource]] = [:]
        for item in items {
            if groups[item.groupKey] == nil { order.append(item.groupKey) }
            groups[item.groupKey, default: []].append(item)
        }
        return LazyVStack(alignment: .leading, spacing: 0) {
            ForEach(order, id: \.self) { key in
                let candidates = groups[key] ?? []
                if let item = Self.chosen(candidates, selected: selectedVersions[key]) {
                    Rule(color: Theme.ink)
                    HStack(spacing: 12) {
                        VStack(alignment: .leading, spacing: 3) {
                            HStack(spacing: 8) {
                                Text(item.name).font(Theme.Font.body.weight(.semibold)).textSelection(.enabled)
                                if candidates.count > 1 { versionPicker(candidates, selected: item.id, key: key) }
                            }
                            Text(resourceStatus(item, readOnly: readOnly)).font(Theme.Font.sub).foregroundStyle(Theme.ink3)
                            ResourceDetails(item: item)
                        }
                        Spacer(minLength: 8)
                        let retry = unfinished[item.id].flatMap {
                            $0.retry(for: item, project: project, workspace: workspace)
                        }
                        if let action = retry?.action ?? item.action {
                            BoxButton(title: actionTitle(action, item: item, versions: candidates.count), primary: action.enabled) {
                                set(item.id, intent: retry ?? ResourceToggle(action: action, project: project, workspace: workspace))
                            }
                            .disabled(editing)
                        } else if item.managedControl?.blockedByGlobal == true {
                            Text(tr("全局已禁用", "Disabled globally")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                        } else if item.hostSpecific == true || item.capability == "host_specific" {
                            Text(tr("宿主专用", "Host-specific")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                        } else {
                            Text(tr("只读", "Read-only")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                        }
                    }.padding(.vertical, 8).frame(minHeight: 44)
                }
            }
        }
    }

    /// 没选过（或选的版本已不在）就显示正在用的那份。
    static func chosen(_ candidates: [NativeResource], selected: String?) -> NativeResource? {
        candidates.first { $0.id == selected }
            ?? candidates.first { $0.hosts.contains { $0.enabled == true || $0.linked == true } }
            ?? candidates.first
    }

    private func versionPicker(_ candidates: [NativeResource], selected: String, key: String) -> some View {
        BoxPicker(title: tr("版本", "Version"),
                  selection: Binding(get: { selected }, set: { selectedVersions[key] = $0 }),
                  options: candidates.map { ($0.id, versionLabel($0)) })
    }

    /// 同名不同份：写清来自哪个项目或哪个目录，再带内容指纹。
    private func versionLabel(_ item: NativeResource) -> String {
        let own = item.versions?.first { $0.id == item.id }
        let folder = item.sourceWorkspace.map { URL(fileURLWithPath: $0).lastPathComponent }
            ?? own?.sources?.first.map {
                $0.contains("/shared-resources/skill-versions/") ? tr("邮局保管", "Kept by Office") :
                (URL(fileURLWithPath: $0).deletingLastPathComponent().path as NSString).abbreviatingWithTildeInPath
            }
        return [folder, (own?.contentSha ?? item.id).prefix(8).description].compactMap { $0 }.joined(separator: " · ")
    }

    private func actionTitle(_ action: NativeResourceAction, item: NativeResource, versions: Int) -> String {
        switch action.kind {
        case .apply: action.enabled ? tr("应用", "Apply") : tr("同步停用", "Apply off")
        case .enable: versions > 1 && item.hosts.contains { $0.linked != nil } ? tr("使用此版本", "Use this version") : tr("启用", "Enable")
        case .disable: item.skillInherited == true || item.skillSourceUnavailable == true || item.skillConflict == true
            ? tr("移除链接", "Remove links") : tr("禁用", "Disable")
        }
    }

    /// 只写清单能证明的事实：登记、已应用/待应用，以及哪些宿主不受这个开关控制。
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
                let hosts = item.hosts.filter { $0.enabled == state && ($0.enabled != nil || $0.host != "dsh") }.map { hostName($0.host) }
                if !hosts.isEmpty { parts.append("\(label) \(hosts.joined(separator: ", "))") }
            }
            // DeepSeek Harness 从不回报 Skill 开没开，这不是读取出错。
            if item.hosts.contains(where: { $0.host == "dsh" && $0.enabled == nil }) {
                parts.append(tr("\(hostName("dsh")) 不回报状态", "\(hostName("dsh")) does not report its state"))
            }
            return parts.joined(separator: " · ")
        }
        if item.managedControl?.hostRelativeLaunch == true || item.hostSpecific == true || item.capability == "host_specific" {
            return tr("启动路径或能力依赖原宿主 · 宿主专用", "Launch path or capability depends on the original host · Host-specific")
        }
        var parts = [tr("已登记", "Registered")]
        if let applicable = item.applicableHosts, !applicable.isEmpty {
            let names = applicable.map(hostName).joined(separator: ", ")
            parts.append(tr("适用 \(names)", "Applicable \(names)"))
        }
        var pending = item.managedControl?.pendingWorkspaces ?? []
        if item.managedControl?.pendingGlobal == true { pending.insert(tr("全局", "Global"), at: 0) }
        if !pending.isEmpty {
            let names = pending.joined(separator: ", ")
            parts.append(tr("待同步：\(names)", "Pending sync: \(names)"))
        } else if item.managedControl?.needsReconcile == true {
            parts.append(tr("待应用", "Not applied"))
        } else if item.hasMatchedHost || item.managedControl?.canToggle == true {
            // 可写且不需要同步，说明清单已经接受了当前意图；不再只凭缺省字段猜。
            parts.append(item.managedControl?.enabled == false ? tr("已关闭", "Off") : tr("已应用", "Applied"))
        }
        if !readOnly, item.action != nil, !item.unavailableHosts.isEmpty {
            let names = item.unavailableHosts.map(hostName).joined(separator: ", ")
            parts.append(tr("不受此开关控制：\(names)", "Not switched here: \(names)"))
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
        reloadNotice = nil
        let workspaceSelection = workspace
        let workspace = intent.workspace
        let project = project, writes = desk.writes, reads = desk.reads
        let scope = reloadScopeLabel(project: project, workspace: workspace)
        let notice = tr("已写入 \(scope) 配置；运行中的宿主需在下次启动或重载后生效。",
                        "Wrote the \(scope) configuration; a running host takes effect on its next launch or reload.")
        Task {
            let (message, unknown, partial) = await Task.detached { () -> (String?, Bool, String?) in
                switch writes.setNativeResource(id, host: "shared", enabled: intent.action.enabled,
                                                expected: intent.action.expected,
                                                project: project, workspace: workspace, actKey: intent.key) {
                case .done(let done):
                    let detail = done.warnings.sorted { $0.key < $1.key }
                        .map { "\(hostName($0.key)): \(switchResultText($0.value))" }.joined(separator: "\n")
                    return (nil, false, done.partial ? (detail.isEmpty ? tr("部分宿主未完成", "Some hosts were not updated")
                        : tr("已更新。未更新的：\n", "Updated. Not updated:\n") + detail) : nil)
                case .refused(_, let message, _, _), .notConnected(let message):
                    return (message, false, nil)
                case .unknown(let message):
                    return (message, true, nil)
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
            // 换版本后，在用的是邮局保管的那份，编号会变；同组里正在用的就是它。
            let updated = panel.value?.items.first { $0.id == id }
                ?? panel.value?.items.first { $0.groupKey == current.groupKey && $0.hosts.contains { $0.linked == true } }
            let removedMissing = current.skillSourceUnavailable == true && !intent.action.enabled
                && panel.value != nil && updated == nil
            let complete = removedMissing || updated.map(intent.complete(in:)) == true
            let retry = unknown && !complete && updated.map {
                intent.retry(for: $0, project: project, workspace: workspace) != nil
            } == true
            unfinished[id] = retry ? intent : nil
            if let partial { reloadNotice = partial }
            else if !unknown && complete { reloadNotice = notice }
            error = message
            show(result, project: project, workspace: workspaceSelection)
            editing = false
        }
    }

    private nonisolated func switchResultText(_ raw: String) -> String {
        switch raw {
        case "unsupported": tr("不支持", "Not supported")
        case "unsupported: can only be switched off globally": tr("只能在全局关", "Can only be switched off globally")
        default: raw.replacing(#/^(?:conflict|error): /#, with: "")
        }
    }

    private func reloadScopeLabel(project: String?, workspace: String?) -> String {
        guard let project else { return tr("全局", "global") }
        let name = (desk.projects.value ?? []).first { $0.ref == project }?.name ?? project
        return workspace.map { tr("\(name) · \($0) 项目", "\(name) · \($0) project") }
            ?? tr("\(name) 项目", "\(name) project")
    }
}

/// Read-only detail under one resource: source expansion, versions and the
/// actual per-host result. It never adds a second switch.
private struct ResourceDetails: View {
    let item: NativeResource
    @State private var open = false

    private var sources: [String] {
        let versionSources = (item.versions ?? []).flatMap { $0.sources ?? [] }
        return Array(Set((item.sources ?? []) + versionSources)).sorted()
    }

    var body: some View {
        if !sources.isEmpty || (item.versions?.count ?? 0) > 1 || item.kind == "mcp" {
            DisclosureGroup(isExpanded: $open) {
                VStack(alignment: .leading, spacing: 3) {
                    ForEach(sources, id: \.self) { source in
                        Text(source).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                            .lineLimit(1).truncationMode(.middle).textSelection(.enabled)
                    }
                    if let versions = item.versions, versions.count > 1 {
                        Text(tr("同名，内容不同。换版本后，原来那份由邮局保管，随时可以换回。",
                                "Same name, different content. The version you replace is kept by Office and can be chosen again."))
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                    ForEach(item.hosts) { host in
                        Text(hostLine(host)).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                    if let unknown = item.unknownHosts, !unknown.isEmpty {
                        Text(tr("待验证：", "Unverified: ") + unknown.map { "\($0.host) \($0.reason ?? "")" }.joined(separator: ", "))
                            .font(Theme.Font.small).foregroundStyle(Theme.ink3)
                    }
                }.padding(.top, 4)
            } label: {
                Text(tr("来源与宿主结果", "Sources and host results"))
                    .font(Theme.Font.small).foregroundStyle(Theme.ink3)
            }
            .padding(.top, 2)
        }
    }

    private func hostLine(_ host: NativeResourceHost) -> String {
        var parts = [host.host]
        if let enabled = host.enabled { parts.append(enabled ? tr("已配置", "configured") : tr("未启用", "off")) }
        if host.configured == true { parts.append(tr("回读一致", "read back")) }
        if let reason = host.reason, !reason.isEmpty { parts.append(reason) }
        return parts.joined(separator: " · ")
    }
}
