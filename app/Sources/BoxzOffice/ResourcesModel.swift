import Foundation
import OfficeClient

/// 一次开关：开还是关、对哪个工具（shared = 全部）、在哪个项目（nil = 全机）。结果没确认时，再点同一个动作沿用同一个 key。
struct ResourceToggle: Sendable, Equatable {
    let action: NativeResourceAction
    var host = "shared"
    var place: ResourcePlace?
    /// 只在这个项目里停用，或者让它重新跟随全局。
    var projectOnly = false
    var key = UUID().uuidString

    func complete(in item: NativeResource) -> Bool {
        if host != "shared" { return item.hosts.first { $0.host == host }?.enabled == action.enabled }
        guard item.managedControl?.enabled == action.enabled else { return false }
        // `enabled` 为假也可能是只开了一部分：关掉要等每个能写的工具都关了才算完。
        if item.kind == "skill", !action.enabled, item.hosts.contains(where: { $0.canToggle && $0.enabled == true }) { return false }
        return item.managedControl?.needsReconcile != true
    }

    /// 只在清单还允许同一动作时沿用旧的未决意图。
    func retry(for item: NativeResource) -> ResourceToggle? {
        guard !projectOnly, item.offers(action, host: host), !complete(in: item) else { return nil }
        return self
    }
}

extension NativeResource {
    fileprivate func offers(_ action: NativeResourceAction, host: String) -> Bool {
        (host == "shared" ? self.action(on: action.enabled) : self.action(on: action.enabled, host: host)) == action
    }

    func isOn(_ host: String) -> Bool { hosts.contains { $0.host == host && $0.enabled == true } }

    /// 有事要在这里处理。项目文件夹不在，在这里处理不了，只在详情里写明。
    var needsLook: Bool {
        skillSourceUnavailable == true || skillConflict == true
            || managedControl?.needsReconcile == true && managedControl?.pendingWorkspaces?.isEmpty == false
    }

    /// 需要知道的事；没有就是 nil。`folder`：把“项目/文件夹”写成人看的名字。
    func trouble(_ folder: (String) -> String) -> String? {
        if skillSourceUnavailable == true { return tr("原文件已不存在。选择“关”将移除邮局创建的链接。", "The original file no longer exists. Select Off to remove the links created by Office.") }
        if skillConflict == true { return tr("工具中已有同名条目，邮局未作更改。", "A tool already has an item with this name. Office did not change it.") }
        guard let pending = managedControl?.pendingWorkspaces, !pending.isEmpty else { return nil }
        let folders = pending.map(folder).joined(separator: tr("、", ", "))
        return needsLook ? tr("尚未写入：", "Not yet applied to: ") + folders
            : tr("找不到项目文件夹，未写入：", "Project folder not found, not applied to: ") + folders
    }
}

/// 在一个开关上点的一下。
struct ResourceClick: Equatable {
    let item: String, group: String, name: String
    let host: String
    var place: ResourcePlace?
    let on: Bool

    func sameSwitch(_ other: ResourceClick) -> Bool { group == other.group && host == other.host && place == other.place }
}

/// 点了还没做完的，按点的顺序一个个做；第一个正在做。同一个开关又点了一次，以最后一次为准。
struct ResourceClicks {
    private(set) var waiting: [ResourceClick] = []
    var first: ResourceClick? { waiting.first }

    mutating func add(_ click: ResourceClick) {
        waiting = waiting.prefix(1) + waiting.dropFirst().filter { !$0.sameSwitch(click) } + [click]
    }

    mutating func finishFirst() { waiting.removeFirst() }

    func pending(_ group: String) -> Bool { waiting.contains { $0.group == group } }

    /// 这个开关要变成什么；没有点过 = nil。“全部工具”管着每个工具；它自己之后又单独点了某个工具，就等结果。
    func wanted(_ group: String, host: String, in place: ResourcePlace? = nil) -> Bool? {
        guard let last = waiting.last(where: { $0.group == group && $0.place == place
            && ($0.host == host || $0.host == "shared" || host == "shared") }) else { return nil }
        return last.host == host || last.host == "shared" ? last.on : nil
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

    /// 只有这些项目有。Skill 开了就给所有工具用，不再只属于谁；MCP 登记在项目里，一直是它的。
    var onlyIn: [ResourcePlace] {
        guard item.kind == "mcp" || versions.count == 1 && item.spread == .off else { return [] }
        return item.onlyIn ?? []
    }

    /// 它在一个项目里的样子。`on` 为空：能停用的工具只停用了一部分。
    struct InProject: Equatable {
        var on: Bool?
        var off: [String] = []
        var canSwitch = false
    }

    /// 全局关着的，项目里开不了；只有这个项目有的，由它自己决定，装着的工具都读不到它就开不了。
    func state(in place: ResourcePlace) -> InProject {
        let own = onlyIn.first(where: place.isSame)
        guard own == nil ? item.spread != .off : own?.hosts?.isEmpty != true else { return InProject(on: false) }
        let used = own == nil ? item.hosts.filter { $0.enabled == true }.map(\.host) : own?.hosts
        let able = (place.hosts ?? []).filter { used?.contains($0) ?? true }
        let off = item.offIn?.first(where: place.isSame)?.hosts ?? []
        return InProject(on: off.isEmpty ? true : able.allSatisfy(off.contains) ? false : nil,
                         off: off, canSwitch: place.canToggle == true && !able.isEmpty)
    }

    /// 名字后面的项目标签；和全局没有不同 = nil。
    func projectTag(_ name: (String) -> String) -> String? {
        let only = Set(onlyIn.map(\.projectRef)), off = Set((item.offIn ?? []).map(\.projectRef))
        if let ref = only.first {
            return only.count == 1 ? tr("仅 \(name(ref))", "\(name(ref)) only") : tr("仅 \(only.count) 个项目", "\(only.count) projects only")
        }
        if item.kind == "skill", versions.count == 1, item.spread == .off, let folder = item.sourceWorkspace {
            let folder = URL(fileURLWithPath: folder).lastPathComponent
            return tr("仅 \(folder)", "\(folder) only")
        }
        guard let ref = off.first else { return nil }
        return off.count == 1 ? tr("在 \(name(ref)) 停用", "Off in \(name(ref))") : tr("在 \(off.count) 个项目停用", "Off in \(off.count) projects")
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
    enum Part { case on, unused, off }
    static let quiet: Double = 14 * 86_400
    var on: [ResourceEntry] = [], unused: [ResourceEntry] = [], off: [ResourceEntry] = []
    /// 每一段实际有几个。
    var count: [Part: Int] = [:]
    let known: Bool

    /// `held`：刚在列表里点过的，先留在原来那段。一点就挪走的话，下面的行跟着上移，接着点会点到别的行。
    init(_ rows: [ResourceEntry], since: Double?, now: Double, held: [String: Part] = [:]) {
        known = since.map { now - $0 >= Self.quiet } ?? false
        for row in rows {
            let trouble = row.item.needsLook, part: Part
            if row.item.spread == .off && !trouble { part = .off }
            else if row.item.kind == "skill", !trouble,
                    known ? now - (row.item.used?.at ?? 0) >= Self.quiet : row.item.used == nil { part = .unused }
            else { part = .on }
            count[part, default: 0] += 1
            switch held[row.id] ?? part {
            case .on: on.append(row)
            case .unused: unused.append(row)
            case .off: off.append(row)
            }
        }
        // 要处理的在最前，然后最近用过的在前。
        let recent = on.enumerated().sorted { a, b in
            let (x, y) = (a.element.item.used?.at ?? 0, b.element.item.used?.at ?? 0)
            return x != y ? x > y : a.offset < b.offset
        }.map(\.element)
        on = recent.filter(\.item.needsLook) + recent.filter { !$0.item.needsLook }
    }

    /// 标题跟着留在这一段里的行走，不看数：不然点开第一个，会多出一段标题，把鼠标底下的行推走。
    func shows(_ part: Part) -> Bool {
        switch part {
        case .on: !on.isEmpty
        case .unused: !unused.isEmpty
        case .off: !off.isEmpty
        }
    }
}

/// 资源页和右侧抽屉共用：读到的清单、正在写哪一个。
@MainActor final class ResourcesModel: ObservableObject {
    private unowned let desk: DeskModel
    /// 正在看哪一种：skill 或 mcp。
    @Published var kind = "skill" { didSet { settle(); if kind != oldValue { (error, notice, about) = (nil, nil, nil) } } }
    @Published var query = "" { didSet { settle() } }
    /// 在列表里点过的行，和它点的时候在哪一段。
    @Published private(set) var held: [String: ResourceSections.Part] = [:]
    /// 在列表里展开说明的那一个。
    @Published var opened: String?
    @Published var onOpen = true
    @Published var unusedOpen = false
    @Published var offOpen = false
    @Published private(set) var inventory: Panel<NativeResourceInventory> = .loading
    @Published private(set) var clicks = ResourceClicks()
    var busy: Bool { scanning || clicks.first != nil }
    @Published private(set) var scanning = false
    @Published private(set) var scanReport: MCPScanReport?
    @Published private(set) var error: String?
    @Published private(set) var notice: String?
    /// 上面两句说的是哪一行；不是某一行的事 = nil。
    @Published private(set) var about: String?
    private var unfinished: [String: ResourceToggle] = [:]
    private var reading = 0, shown = 0
    /// 上面两句是之前那次点击的结果，有新结果时换掉。连着点的几下里，出过的错一直留着。
    private var outdated = false

    init(desk: DeskModel) { self.desk = desk }

    func projectPath(_ ref: String) -> String { desk.projectPath(ref) }
    func sharing(_ place: ResourcePlace) -> [String] { (desk.projects.value ?? []).sharing(place.projectRef, folder: place.workspaceRef).map(\.name) }
    func projectName(_ ref: String) -> String {
        (desk.projects.value ?? []).first { $0.ref == ref }.map { $0.name.isEmpty ? ref : $0.name } ?? ref
    }

    /// “prj-2/app” 写成“项目名 / app”。
    func folderName(_ scope: String) -> String {
        let parts = scope.split(separator: "/", maxSplits: 1).map(String.init)
        return parts.count == 2 ? projectName(parts[0]) + " / " + parts[1] : scope
    }

    func entry(_ id: String, name: String) -> ResourceEntry? {
        let rows = ResourceEntry.rows(inventory.value?.items ?? [])
        return rows.first { $0.id == id } ?? rows.first { $0.item.name == name }
    }

    // MARK: 读

    /// 启动时先读好的一份；页面自己已经读到就不用它。
    func remember(_ result: Outcome<NativeResourceInventory>) {
        if case .ok = result, inventory.value == nil { inventory = .done(result) }
    }

    func load() {
        reading += 1
        let ticket = reading, reads = desk.reads
        Task {
            show(await Task.detached { reads.nativeResources() }.value, ticket)
        }
    }

    /// 后开始读的更新；先开始、后读完的不盖掉它。
    private func show(_ result: Outcome<NativeResourceInventory>, _ ticket: Int) {
        guard ticket > shown else { return }
        shown = ticket
        inventory = .done(result)
    }

    /// 先留在这一段，直到列表换了样子。
    func hold(_ entry: ResourceEntry, _ part: ResourceSections.Part) { held[entry.id] = held[entry.id] ?? part }
    /// 列表要换样子了，行可以归位。还没写完的不动：写完那一刻才挪，会挪在下一次点击前面。
    func settle() {
        let pending = held.filter { clicks.pending($0.key) }
        if pending.count != held.count { held = pending }
    }

    // MARK: 写

    func set(_ item: NativeResource, on: Bool, host: String = "shared") {
        click(ResourceClick(item: item.id, group: item.groupKey, name: item.name, host: host, on: on))
    }

    /// 只在这个项目里停用；再打开就重新跟随全局。
    func set(_ entry: ResourceEntry, on: Bool, in place: ResourcePlace) {
        click(ResourceClick(item: entry.item.id, group: entry.id, name: entry.item.name, host: "shared", place: place, on: on))
    }

    private func click(_ click: ResourceClick) {
        guard !scanning else { return }
        let idle = clicks.first == nil
        clicks.add(click)
        guard idle else { return }
        outdated = true
        next()
    }

    /// 做排在最前面的一个。前面的做完，它可能已经是要的样子，也可能换了编号。
    private func next() {
        while let click = clicks.first {
            let items = inventory.value?.items ?? [], entry = entry(click.group, name: click.name)
            if let item = items.first(where: { $0.id == click.item }) ?? entry?.item, let toggle = toggle(click, item, entry) {
                return write(item, toggle)
            }
            clicks.finishFirst()
        }
    }

    private func toggle(_ click: ResourceClick, _ item: NativeResource, _ entry: ResourceEntry?) -> ResourceToggle? {
        if let place = click.place {
            guard let state = entry?.state(in: place), state.canSwitch, state.on != click.on else { return nil }
            return ResourceToggle(action: NativeResourceAction(enabled: click.on, expected: !click.on), place: place, projectOnly: true)
        }
        let now = click.host == "shared" ? item.state : item.hosts.first { $0.host == click.host }?.enabled
        guard now != click.on, let action = click.host == "shared" ? item.action(on: click.on) : item.action(on: click.on, host: click.host) else { return nil }
        return ResourceToggle(action: action, host: click.host, place: item.kind == "mcp" ? item.onlyIn?.first : nil)
    }

    private func write(_ item: NativeResource, _ asked: ResourceToggle) {
        let id = item.id, action = asked.action, host = asked.host, place = asked.place
        let key = id + "/" + host
        // 项目开关每次点都是新的一笔：写的是最终状态，重复执行也一样。
        let last = asked.projectOnly ? nil : unfinished[key]
        let intent = last.flatMap { $0.action == action ? $0.retry(for: item) : nil } ?? asked
        let writes = desk.writes, reads = desk.reads
        Task {
            let outcome = await Task.detached {
                writes.setNativeResource(id, host: host, enabled: action.enabled, expected: action.expected,
                                         project: place?.projectRef, workspace: place?.workspaceRef, actKey: intent.key)
            }.value
            reading += 1
            let ticket = reading
            let result = await Task.detached { reads.nativeResources() }.value
            let after = Panel.done(result).value, items = after?.items
            // 换版本后，在用的是邮局保管的那份，编号会变；同组里正在用的就是它。
            let updated = items?.first { $0.id == id }
                ?? items?.first { $0.groupKey == item.groupKey && $0.hosts.contains { $0.linked == true } }
            let removedMissing = item.skillSourceUnavailable == true && !action.enabled && items != nil && updated == nil
            let inProject = asked.projectOnly ? place : nil
            let complete = inProject.map { ResourceEntry(items?.filter { $0.groupKey == item.groupKey } ?? [])?.state(in: $0).on == action.enabled }
                ?? (removedMissing || updated.map(intent.complete(in:)) == true)
            if inProject == nil { unfinished[key] = nil }
            if outdated { (error, notice, outdated) = (nil, nil, false) }
            if error == nil { about = item.groupKey }
            switch outcome {
            case .done(let done):
                // 在项目里开关不了的工具，“项目”旁边的 i 已经写明，这里不重复。
                let known = inProject == nil ? [] : after?.globalOnlyHosts(ofKind: item.kind) ?? []
                let left = done.warnings.filter { !(known.contains($0.key) && $0.value.hasPrefix("unsupported")) }
                let detail = left.sorted { $0.key < $1.key }.map { "\($0.key.contains("/") ? folderName($0.key) : hostName($0.key))\(tr("：", ": "))\(Self.words($0.value))" }
                    .joined(separator: tr("；", "; "))
                // 有的工具本来就只能在全局开关，有的项目文件夹不在了，那都不是写入失败。
                if done.partial, left.values.contains(where: { !$0.hasPrefix("unsupported") && !$0.hasPrefix("missing") }) {
                    notice = tr("\(item.name)：部分工具写入失败。", "\(item.name): some tools could not be updated. ") + detail
                } else if complete {
                    let place = inProject.map { tr("在 \(projectName($0.projectRef)) 中", " in \(projectName($0.projectRef))") }
                        ?? (host == "shared" ? "" : tr("在 \(hostName(host)) 中", " in \(hostName(host))"))
                    // 没有单独开关的工具，会用到为别的工具放进共用文件夹的 Skill。
                    let also = host == "shared" || !action.enabled ? [] : (updated?.shownHosts ?? []).map(\.host).filter { other in
                        other != host && updated?.isOn(other) == true && !item.isOn(other)
                    }
                    notice = tr("\(item.name) 已\(place)\(action.enabled ? "启用" : "停用")，重启工具后生效",
                                "\(item.name) is \(action.enabled ? "enabled" : "disabled")\(place). Restart the tool to apply")
                        + (also.isEmpty ? "" : tr("。\(also.map(hostName).joined(separator: "、")) 也会使用", ". Also used by \(also.map(hostName).joined(separator: ", "))"))
                        + (done.partial && !detail.isEmpty ? tr("。", ". ") + detail : "")
                }
            case .refused(_, let message, _, _), .notConnected(let message): error = message
            case .unknown(let message):
                error = message
                if !complete, updated.flatMap(intent.retry(for:)) != nil { unfinished[key] = intent }
            }
            show(result, ticket)
            clicks.finishFirst()
            next()
        }
    }

    static func words(_ raw: String) -> String {
        switch raw {
        case "unsupported": tr("不支持", "not supported")
        case "unsupported: can only be switched off globally": tr("仅支持在全局停用", "can only be disabled globally")
        case "unsupported: has no switch for one Skill": tr("不支持单独停用", "cannot disable a single Skill")
        case "unsupported: Claude Desktop takes it from the Claude account":
            tr("桌面版里的要到 Claude 账号设置里关", "in the desktop app, turn it off in your Claude account settings")
        default: raw.replacing(#/^(?:conflict|error|missing): /#, with: "")
        }
    }

    /// 顶栏“刷新”：扫一遍本机 MCP，再重读清单。
    func scan() {
        guard !busy else { return }
        (error, notice, about) = (nil, nil, nil)
        settle()
        scanning = true
        scanReport = nil
        let writes = desk.writes, key = UUID().uuidString
        Task {
            let result = await Task.detached { writes.scanLocalMCP(actKey: key) }.value
            scanning = false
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
}
