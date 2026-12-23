import Foundation
import OfficeClient

/// 一次开关：开还是关、在哪个范围、对哪个工具（shared = 全部）。结果没确认时，再点同一个动作沿用同一个 key。
struct ResourceToggle: Sendable, Equatable {
    let action: NativeResourceAction
    var host = "shared"
    let project: String?
    let workspace: String?
    var key = UUID().uuidString

    func complete(in item: NativeResource) -> Bool {
        if host != "shared" { return item.hosts.first { $0.host == host }?.enabled == action.enabled }
        guard item.managedControl?.enabled == action.enabled else { return false }
        // `enabled` 为假也可能是只开了一部分：关掉要等每个能写的工具都关了才算完。
        if item.kind == "skill", !action.enabled, item.hosts.contains(where: { $0.canToggle && $0.enabled == true }) { return false }
        return item.managedControl?.needsReconcile != true
    }

    /// 只在同一范围、清单还允许同一动作时沿用旧的未决意图。
    func retry(for item: NativeResource, project: String?, workspace: String?) -> ResourceToggle? {
        guard self.project == project, self.workspace == workspace,
              item.offers(action, host: host), !complete(in: item) else { return nil }
        return self
    }
}

extension NativeResource {
    fileprivate func offers(_ action: NativeResourceAction, host: String) -> Bool {
        (host == "shared" ? self.action(on: action.enabled) : self.action(on: action.enabled, host: host)) == action
    }

    /// 需要看一眼的事；没有就是 nil。
    var trouble: String? {
        if skillSourceUnavailable == true { return tr("原文件已不存在。选择“关”将移除邮局创建的链接。", "The original file no longer exists. Select Off to remove the links created by Office.") }
        if skillConflict == true { return tr("工具中已有同名条目，邮局未作更改。", "A tool already has an item with this name. Office did not change it.") }
        guard let pending = managedControl?.pendingWorkspaces, !pending.isEmpty else { return nil }
        return tr("尚未写入：", "Not yet applied to: ") + pending.joined(separator: tr("、", ", "))
    }
}

/// 列表里的一行：同名的几份合成一行，显示正在用的那份。
struct ResourceEntry: Identifiable {
    let versions: [NativeResource]
    let item: NativeResource
    var id: String { item.groupKey }

    init?(_ versions: [NativeResource]) {
        guard let item = versions.first(where: { $0.hosts.contains { $0.enabled == true || $0.linked == true } }) ?? versions.first else { return nil }
        self.versions = versions
        self.item = item
    }

    /// 某个工具这一格。几个版本同时在用时，只要它用着其中一份就是开。
    func host(_ tool: String) -> NativeResourceHost? {
        versions.lazy.flatMap(\.hosts).first { $0.host == tool && $0.enabled == true } ?? item.hosts.first { $0.host == tool }
    }

    static func rows(_ items: [NativeResource]) -> [ResourceEntry] {
        var order: [String] = [], groups: [String: [NativeResource]] = [:]
        for item in items {
            if groups[item.groupKey] == nil { order.append(item.groupKey) }
            groups[item.groupKey, default: []].append(item)
        }
        return order.compactMap { ResourceEntry(groups[$0] ?? []) }
    }
}

/// 列表怎么分段：只看开着还是关着。能在哪几个工具里用是另一回事，写在行上。记录还不满 14 天时，只说谁还没有记录，不说谁没用过。
struct ResourceSections {
    static let quiet: Double = 14 * 86_400
    var on: [ResourceEntry] = [], unused: [ResourceEntry] = [], off: [ResourceEntry] = []
    let known: Bool

    init(_ rows: [ResourceEntry], since: Double?, now: Double) {
        known = since.map { now - $0 >= Self.quiet } ?? false
        for row in rows {
            if row.item.spread == .off && row.item.trouble == nil { off.append(row) }
            else if row.item.kind == "skill", row.item.trouble == nil,
                    known ? now - (row.item.used?.at ?? 0) >= Self.quiet : row.item.used == nil { unused.append(row) }
            else { on.append(row) }
        }
        on = on.filter { $0.item.trouble != nil } + on.filter { $0.item.trouble == nil }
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

/// 资源页和右侧抽屉共用：看哪个范围、读到的清单、正在写哪一个。
@MainActor final class ResourcesModel: ObservableObject {
    private unowned let desk: DeskModel
    /// 正在看哪一种：skill 或 mcp。
    @Published var kind = "skill"
    @Published var query = ""
    @Published var onOpen = true
    @Published var unusedOpen = false
    @Published var offOpen = false
    /// nil = 全局。
    @Published private(set) var project: String?
    @Published private var chosenWorkspace: String?
    @Published private(set) var inventory: Panel<NativeResourceInventory> = .loading
    @Published private(set) var busy = false
    @Published private(set) var scanning = false
    @Published private(set) var scanReport: MCPScanReport?
    @Published private(set) var error: String?
    @Published private(set) var notice: String?
    /// 上面两句说的是哪一行；不是某一行的事 = nil。
    @Published private(set) var about: String?
    /// 各范围上次读到的清单：再打开先显示它，新的读到就换掉。
    private var known: [[String?]: NativeResourceInventory] = [:]
    /// 工具专属的 Skill，两页都按全局清单算。
    @Published private(set) var confined: Set<String> = []
    private var unfinished: [String: ResourceToggle] = [:]
    private var unknownWorkspace: (ref: String, path: String, expectedPath: String?, project: String?, key: String)?
    private var reading = 0

    init(desk: DeskModel) { self.desk = desk }

    var workspace: String? { chosenWorkspace ?? inventory.value?.workspaceRef }
    var workspacePath: String? { workspace.flatMap { inventory.value?.workspacePaths?[$0] } }
    var projectName: String? { project.map { ref in (desk.projects.value ?? []).first { $0.ref == ref }?.name ?? ref } }
    /// 这个范围只能看：几个项目共用一个文件夹，或者项目还没有工作区。
    var readOnly: Bool {
        guard project != nil, let list = inventory.value else { return inventory.value?.sharedWorkspace == true }
        return list.sharedWorkspace || list.workspaceRef == nil
    }

    func entry(_ id: String, name: String) -> ResourceEntry? {
        let rows = ResourceEntry.rows(inventory.value?.items ?? [])
        return rows.first { $0.id == id } ?? rows.first { $0.item.name == name }
    }

    // MARK: 读

    func remember(_ result: Outcome<NativeResourceInventory>) {
        guard case .ok(let list) = result else { return }
        keep(list, project: nil, workspace: nil)
        if project == nil, inventory.value == nil { inventory = .done(result) }
    }

    func select(_ ref: String?) {
        guard ref != project else { return }
        project = ref
        choose(workspace: nil)
    }

    func choose(workspace: String?) {
        chosenWorkspace = workspace
        unfinished = [:]
        (error, notice, about, scanReport) = (nil, nil, nil, nil)
        inventory = known[[project, workspace]].map { .done(.ok($0)) } ?? .loading
        load()
    }

    func load() {
        reading += 1
        let ticket = reading, reads = desk.reads, project = project, workspace = chosenWorkspace
        Task {
            let result = await Task.detached { reads.nativeResources(project: project, workspace: workspace) }.value
            if ticket == reading { show(result) }
        }
    }

    private func show(_ result: Outcome<NativeResourceInventory>) {
        if case .ok(let list) = result { keep(list, project: project, workspace: chosenWorkspace) }
        inventory = .done(result)
    }

    private func keep(_ list: NativeResourceInventory, project: String?, workspace: String?) {
        known[[project, workspace]] = list
        if project == nil { confined = confinedSkills(list.items) }
    }

    // MARK: 写

    func set(_ item: NativeResource, on: Bool, host: String = "shared") {
        guard !busy, let action = host == "shared" ? item.action(on: on) : item.action(on: on, host: host) else { return }
        let id = item.id, key = id + "/" + host, workspace = workspace, project = project, chosen = chosenWorkspace
        let intent = unfinished[key].flatMap { $0.action == action ? $0.retry(for: item, project: project, workspace: workspace) : nil }
            ?? ResourceToggle(action: action, host: host, project: project, workspace: workspace)
        busy = true
        (error, notice, about) = (nil, nil, item.groupKey)
        let writes = desk.writes, reads = desk.reads
        Task {
            let outcome = await Task.detached {
                writes.setNativeResource(id, host: host, enabled: action.enabled, expected: action.expected,
                                         project: project, workspace: workspace, actKey: intent.key)
            }.value
            reading += 1
            let ticket = reading
            let result = await Task.detached { reads.nativeResources(project: project, workspace: workspace) }.value
            busy = false
            // 等结果时换了范围：写的那一处已经不在眼前，不把它的结果写到别处。
            guard ticket == reading, self.project == project, chosenWorkspace == chosen else { return }
            let items = Panel.done(result).value?.items
            // 换版本后，在用的是邮局保管的那份，编号会变；同组里正在用的就是它。
            let updated = items?.first { $0.id == id }
                ?? items?.first { $0.groupKey == item.groupKey && $0.hosts.contains { $0.linked == true } }
            let removedMissing = item.skillSourceUnavailable == true && !action.enabled && items != nil && updated == nil
            let complete = removedMissing || updated.map(intent.complete(in:)) == true
            unfinished[key] = nil
            switch outcome {
            case .done(let done):
                let detail = done.warnings.sorted { $0.key < $1.key }.map { "\(hostName($0.key))\(tr("：", ": "))\(Self.words($0.value))" }.joined(separator: tr("；", "; "))
                // 有的工具本来就只能在全局开关，那不是写入失败。
                if done.partial, done.warnings.values.contains(where: { !$0.hasPrefix("unsupported") }) {
                    notice = tr("\(item.name)：部分工具写入失败。", "\(item.name): some tools could not be updated. ") + detail
                } else if complete {
                    let place = host == "shared" ? "" : tr("在 \(hostName(host)) 中", " in \(hostName(host))")
                    notice = tr("\(item.name) 已\(place)\(action.enabled ? "启用" : "停用")，重启工具后生效",
                                "\(item.name) is \(action.enabled ? "enabled" : "disabled")\(place). Restart the tool to apply")
                        + (done.partial ? tr("。", ". ") + detail : "")
                }
            case .refused(_, let message, _, _), .notConnected(let message): error = message
            case .unknown(let message):
                error = message
                if !complete, updated.flatMap({ intent.retry(for: $0, project: project, workspace: workspace) }) != nil { unfinished[key] = intent }
            }
            show(result)
        }
    }

    private static func words(_ raw: String) -> String {
        switch raw {
        case "unsupported": tr("不支持", "not supported")
        case "unsupported: can only be switched off globally": tr("仅支持在全局停用", "can only be disabled globally")
        default: raw.replacing(#/^(?:conflict|error): /#, with: "")
        }
    }

    /// 顶栏“刷新”：重读清单，能写的范围顺便扫一遍本机 MCP。
    func scan() {
        guard !busy else { return }
        (error, notice, about) = (nil, nil, nil)
        guard !readOnly else { return load() }
        busy = true
        scanning = true
        scanReport = nil
        let writes = desk.writes, project = project, workspace = workspace, key = UUID().uuidString
        Task {
            let result = await Task.detached { writes.scanLocalMCP(project: project, workspace: workspace, actKey: key) }.value
            busy = false
            scanning = false
            guard self.project == project else { return }
            switch result {
            case .done(let done):
                scanReport = done.scanReport
                let added = done.mcpScanSummary?.registered ?? 0
                notice = added == 0 ? tr("没有新的 MCP", "No new MCP servers") : tr("新增 \(added) 个 MCP", "\(added) new MCP \(pl(added, "server"))")
            case .refused(_, let message, _, _), .notConnected(let message), .unknown(let message): error = message
            }
            load()
        }
    }

    func setWorkspace(_ name: String, path: String, expectedPath: String?, remove: Bool = false) {
        let ref = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !ref.isEmpty else { error = tr("请填写工作区名称", "Enter a workspace name"); return }
        busy = true
        (error, notice, about) = (nil, nil, nil)
        let writes = desk.writes, project = project
        let key = workspaceActKey(reusing: unknownWorkspace, ref: ref, path: path, expectedPath: expectedPath, project: project)
        Task {
            let result = await Task.detached {
                writes.setWorkspace(ref: ref, path: path, projectRef: project,
                                    reason: remove ? tr("从 App 移除工作区", "Remove the workspace from the App")
                                        : tr("从 App 选择工作区目录", "Choose workspace directory from the App"),
                                    expectedPath: expectedPath, remove: remove, actKey: key)
            }.value
            busy = false
            unknownWorkspace = nil
            switch result {
            case .done(let done):
                if project != nil, project == self.project, done.state != "pending" { choose(workspace: remove ? nil : ref) } else { load() }
                notice = done.state == "pending" ? tr("工作区申请已提交，等待批准。", "Workspace request submitted; waiting for approval.")
                    : remove ? tr("工作区“\(ref)”已移除，文件未受影响。", "Workspace “\(ref)” was removed. Its files were not affected.")
                    : tr("工作区文件夹已更新。", "Workspace folder updated.")
            case .refused(_, let message, _, _), .notConnected(let message): error = message
            case .unknown(let message):
                unknownWorkspace = (ref, path, expectedPath, project, key)
                error = message + tr("；请用相同名称和目录重试。", "; retry with the same name and folder.")
            }
        }
    }
}
