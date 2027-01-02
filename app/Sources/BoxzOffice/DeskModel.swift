import AppKit
import Foundation
import OfficeClient

enum Page: String, CaseIterable, Identifiable {
    case org, host, work, resources, usage, settings
    var id: String { rawValue }
    /// 导航标签（随界面语言）。
    var title: String {
        switch self { case .org: tr("组织", "Studio"); case .host: tr("宿主", "Hosts"); case .work: tr("工作", "Work"); case .resources: tr("资源", "Resources"); case .usage: tr("用量", "Usage"); case .settings: tr("设置", "Settings") }
    }
}

enum WorkPageMode: CaseIterable {
    case current, all

    var currentOnly: Bool { self == .current }

    var title: String {
        switch self {
        case .current: tr("当前", "Current")
        case .all: tr("全部", "All")
        }
    }
}

/// 右侧抽屉里放什么。
enum Drawer: Equatable {
    case inbox
    case project(String)      // project_ref
    case work(String)         // work_ref
    case seat(String)         // 席位地址（@岗位 / 个人身份）：看它的信箱、给它写信
    case resource(String, name: String)   // 资源页的一行
    case sharedTool(String)
}

/// 宿主页"全部下线 / 下线"的确认框：先列出会下线的绑定，确认后逐个发。进行到哪一步，从每个绑定的 phase 推出来。
struct OfflineDraft: Equatable {
    var title: String
    var bindings: [HostBinding]
}

/// 当前可见的东西需要读哪些：页面 + 抽屉。一轮刷新读它们的并集；切页 / 开抽屉只读新出现的那一份。
private struct Needs {
    var mail = Set<String>()        // 要读信箱的地址（letter.read target）
    var work: String?               // 当前抽屉的 Work（work.get）
    var admin = false               // 现任管理员（office.lookup）
    var usage = false
    var isEmpty: Bool { mail.isEmpty && work == nil && !admin && !usage }
    mutating func formUnion(_ o: Needs) {
        mail.formUnion(o.mail); work = o.work ?? work; admin = admin || o.admin; usage = usage || o.usage
    }
}

@MainActor
final class DeskModel: ObservableObject {
    @Published var page: Page = .org {
        didSet {
            guard page != oldValue else { return }
            if page != .host { focusBinding = nil }
            if page == .org { wake() }
            if page == .work { queueMainWork(includeReviews: true) } else { load(needs(page)) }
        }
    }
    /// Resources 页和它的抽屉。
    lazy var resources = ResourcesModel(desk: self)
    lazy var sharedTools = SharedToolsModel(desk: self)
    /// Work 页当前项目页签（nil = 第一个项目）。
    @Published var workTab: String? {
        didSet { if page == .work && effectiveWorkTab(oldValue) != currentWorkTab { queueMainWork() } }
    }
    @Published var workPageMode: WorkPageMode = .current {
        didSet { if page == .work && oldValue.currentOnly != workPageMode.currentOnly { queueMainWork() } }
    }
    /// 界面语言（设置页切换；存本机）。
    @Published var lang: Lang {
        didSet { Lang.current = lang; UserDefaults.standard.set(lang.rawValue, forKey: Prefs.languageKey) }
    }
    /// 后端 `office.context` 可见的工作区；旧服务不返回 = 空。
    @Published var contextWorkspaces: [String] = []
    /// 语言写回失败时的内联错误；本机选择已同步回退。
    @Published var localeError: String?
    @Published var drawer: Drawer? {
        didSet {
            guard drawer != oldValue else { return }
            if case .work = drawer {} else { drawerTrail = [] }
            if drawer == .inbox, let rs = requests.value {    // 待办抽屉每次打开都落在有事要做的那一页
                inboxTab = rs.items.contains(where: \.bossCanApprove) ? .requests : .letters
            }
            if case .project = drawer {
                queueProjectWork()
                return
            }
            load(needs(drawer))
        }
    }
    /// 宿主页"全部下线 / 下线"的确认框。
    @Published var offlineDraft: OfflineDraft?
    @Published var offlineRunning = false
    /// 正在问的那一句（重启、更新、卸载、项目文件夹）。
    @Published var confirmation: Confirmation?
    /// 每个席位信箱（letter.read 带 target）。只在组织页 / 宿主页 / 席位抽屉可见时读。
    @Published var seatMail: [String: Panel<Inbox>] = [:]
    @Published var threads: Panel<ThreadUsagePage> = .loading
    @Published var adminApproval: Panel<AdminApproval> = .loading
    @Published var batchWindowSeconds: Int?
    @Published var assistantProfile: AssistantProfile?
    @Published var assistantHosts: [String] = []
    @Published var backup: OfficeBackup?
    @Published var adminHolder: Panel<String?> = .loading
    /// 宿主页要高亮 / 滚到的绑定（从组织页的"未分配"点过来）。
    @Published var focusBinding: String?
    /// Work 页：模型筛选（选中的模型，对应节点高亮，其余变淡）和勾选来比较的 Work（换视图、换项目都留着）。
    @Published var workModels: Set<String> = []
    @Published var workPicked: [String] = []
    @Published var comparing = false
    @Published var unassignedOpen = false
    @Published var whoami: Panel<String> = .loading
    /// 后台服务正在启动 / 没启动成的原因：顶上那一条和设置页共用。
    @Published var serviceStarting = false
    @Published var serviceProblem: String?
    @Published var projects: Panel<[ProjectDetail]> = .loading
    @Published var work: Panel<WorkList> = .loading
    @Published var workCollaborationSelected = false
    /// 哪件大 Work 展开着已结束的小 Work。点进一件再返回，还是展开的。
    @Published var endedSmallOpen: String?
    @Published var mainWork: Panel<WorkList> = .loading
    @Published var projectWork: Panel<WorkList> = .loading
    @Published private(set) var projectCursor: String?
    @Published var reviews: Panel<WorkList> = .loading
    @Published private(set) var reviewCursor: String?
    @Published var inbox: Panel<Inbox> = .loading
    @Published var workDetails: [String: Panel<WorkDetail>] = [:]
    @Published var refreshedAt: Date?
    @Published var requests: Panel<RequestPage> = .loading
    @Published private(set) var requestCursor: String?
    @Published var hosts: Panel<HostPage> = .loading
    @Published var inboxTab: InboxTab = .letters
    /// 决策入口的进行中状态，key = "decide:HR-2" / "reply:<信号>" / "review:<sub_ref>" / "unbind:<binding_id>"。
    @Published var book = ActionBook()

    // 刷新时算一次的派生事实（视图只读，不在每次渲染里重算）
    @Published private(set) var holders: [String: [String]] = [:]
    /// 席位名下的件数；归不到唯一席位 / 没读全都是 nil（未知）。
    /// 没挂在任何项目花名册上的活动绑定：R2 窗口减花名册（不是后端给的列表）。任何一边没读到 = 未知。

    let socket: OfficeSocket
    var journal: ActionJournal?
    var journalIdentity: String?
    var journalActor: String?
    @Published var journalError: String?
    let reads: OfficeReads
    let writes: OfficeWrites

    // MARK: 读取节奏
    // 只有一个节拍：前台时读一轮、睡 30 秒；App 不活跃 / 窗口被遮挡 / 最小化时不读、也不睡
    // （没有任何定时器在转）；回到前台立刻读一次，再恢复 30 秒。没有别的定时器。
    private var isForeground = true
    private var waiter: CheckedContinuation<Void, Never>?
    private var waitID = 0
    private var pollTask: Task<Void, Never>?
    private var subscribers = 0
    private var serial = 0
    private var localeAttempt = 0
    private var generations: [String: Int] = [:]
    private func ticket(_ key: String) -> Int { serial += 1; generations[key] = serial; return serial }
    private func current(_ key: String, _ value: Int) -> Bool { generations[key] == value }
    private var observers: [NSObjectProtocol] = []
    /// 截图时窗口可能不在前台，照样读一轮，否则截不到图。
    private let alwaysForeground: Bool
    /// 切页 / 开抽屉触发的读排成一条链（不并发重复读）；`settle()` 等它读完。
    private var loading: Task<Void, Never>?

    init(socket: OfficeSocket, alwaysForeground: Bool = false) {
        self.socket = socket
        reads = OfficeReads(socket: socket)
        writes = OfficeWrites(socket: socket)
        self.alwaysForeground = alwaysForeground
        lang = Lang(rawValue: UserDefaults.standard.string(forKey: Prefs.languageKey) ?? "") ?? .en
        Lang.current = lang
        let names: [Notification.Name] = [
            NSApplication.didBecomeActiveNotification, NSApplication.didResignActiveNotification,
            NSWindow.didChangeOcclusionStateNotification, NSWindow.didMiniaturizeNotification,
            NSWindow.didDeminiaturizeNotification, NSWindow.didBecomeKeyNotification,
        ]
        observers = names.map { name in
            NotificationCenter.default.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.foregroundMayHaveChanged() }
            }
        }
    }

    private func currentlyForeground() -> Bool {
        if alwaysForeground { return true }
        guard NSApp.isActive else { return false }
        let windows = NSApp.windows.filter { $0.canBecomeMain }
        return windows.isEmpty || windows.contains { !$0.isMiniaturized && $0.occlusionState.contains(.visible) }
    }

    private func foregroundMayHaveChanged() {
        let now = currentlyForeground()
        guard now != isForeground else { return }
        isForeground = now
        wake()          // 变前台：立刻读；变后台：把当前的 30 秒睡眠取消，转入无限等待
    }

    private func wake(_ id: Int? = nil) {
        guard id == nil || id == waitID else { return }
        let w = waiter; waiter = nil; w?.resume()
    }

    /// 睡 seconds 秒（nil = 一直等到被叫醒）；被叫醒或睡醒就返回。
    private func sleepOrWake(_ seconds: UInt64?) async {
        waitID += 1
        let id = waitID
        let sleeper = seconds.map { s in
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: s * 1_000_000_000)
                if !Task.isCancelled { self.wake(id) }
            }
        }
        await withTaskCancellationHandler {
            if !Task.isCancelled { await withCheckedContinuation { waiter = $0 } }
        } onCancel: { Task { @MainActor in self.wake(id) } }
        sleeper?.cancel()
    }

    /// `afterFirstRound`：首轮读完后跑一次（启动脚本用）。
    func run(afterFirstRound: (@MainActor (DeskModel) async -> Void)? = nil) async {
        subscribers += 1
        if pollTask == nil {
            pollTask = Task { @MainActor in
                Prefs.applyAppearance()
                isForeground = currentlyForeground()
                var hook = afterFirstRound, first = true
                while !Task.isCancelled {
                    if isForeground || first {      // 在后台打开也先读一轮，不让窗口停在“读取中”
                        await refresh()
                        if let h = hook { hook = nil; await h(self) }
                        if first { first = false; await prefetch() }
                    }
                    if !Task.isCancelled { await sleepOrWake(isForeground ? 30 : nil) }
                }
            }
        }
        defer {
            subscribers -= 1
            if subscribers == 0 { pollTask?.cancel(); pollTask = nil; wake() }
        }
        while !Task.isCancelled { try? await Task.sleep(nanoseconds: 3_600_000_000_000) }
    }

    /// 首轮之后先读好 Usage 和 Resources，第一次点开就有数。
    private func prefetch() async {
        let reads = self.reads
        async let inventory = Task.detached { reads.nativeResources() }.value
        sharedTools.load()
        await read(Needs(usage: true))
        resources.remember(await inventory)
    }

    /// 顶栏 Refresh 的唯一入口：Resources 只走本页的显式扫描/清单读取，不等其它面板；
    /// 其它页仍走原来的只读刷新，且不会触发扫描。后台轮询、切页和切项目只调 `refresh()`。
    func refreshFromToolbar() async {
        if page == .resources {
            if resources.kind == "shared" { sharedTools.load() } else { resources.scan() }
            return
        }
        await refresh()
    }

    func refresh() async {
        let generation = ticket("refresh")
        let requestGeneration = ticket("requests")
        let readReviews = page == .work
        let readStudio = page == .org
        let reviewGeneration = readReviews ? ticket("reviews") : nil
        if page == .resources && resources.kind == "shared" { sharedTools.load() }      // 服务会自己开、自己停
        let reads = self.reads
        let identity = socket.identity()
        async let w = Task.detached { reads.context() }.value
        async let p = Task.detached { reads.projectDetails() }.value
        let cursor = reviewCursor
        async let q: Outcome<WorkList>? = readReviews ? Task.detached { reads.reviewPage(cursor: cursor) }.value : nil
        async let i = Task.detached { reads.inbox(withWaitingCount: true) }.value
        let requestPage = requestCursor
        async let r = Task.detached { reads.requests(cursor: requestPage) }.value
        let context = await w
        let who = context.map(\.actor)
        async let h = Task.detached { reads.hosts(boss: who) }.value
        let (projectResult, reviewResult, inboxResult, requestResult, hostResult) = await (p, q, i, r, h)
        let projectPanel = Panel.done(projectResult)
        let workResult = (readStudio || readReviews) && projectPanel.value == nil
            ? await Task.detached { reads.workList() }.value : nil
        guard current("refresh", generation) else { return }
        if let identity, identity == socket.identity(), case .ok(let actor) = who {
            if journalIdentity != identity || journalActor != actor {
                let candidate = ActionJournal(home: socket.home, actor: actor, endpointIdentity: identity)
                do {
                    let restored = try candidate.load()
                    book = ActionBook(); book.restore(restored)
                    journal = candidate; journalIdentity = identity; journalActor = actor; journalError = nil
                } catch {
                    journal = nil; journalIdentity = nil; journalActor = nil
                    journalError = tr("未决操作无法读取，暂不能发送", "Cannot read unresolved actions; sending is unavailable")
                }
            } else if let journal {
                do { book.sync(try journal.load()) }
                catch { journalError = tr("未决操作无法读取，暂不能发送", "Cannot read unresolved actions; sending is unavailable"); self.journal = nil }
            }
        } else {
            journal = nil; journalIdentity = nil; journalActor = nil
        }
        whoami = .done(who)
        if !serviceDown && !serviceStarting { serviceProblem = nil }      // 已经好了，上次没启动成的话不再留着
        applyProjectRoster(projectPanel)
        if let workResult { work = .done(workResult) }
        if let reviewGeneration, let reviewResult, current("reviews", reviewGeneration), reviewCursor == cursor {
            reviews = .done(reviewResult)
        }
        inbox = .done(inboxResult)
        if current("requests", requestGeneration), requestCursor == requestPage { requests = .done(requestResult) }
        hosts = .done(hostResult)
        if page == .work { await fetchMainWork() }
        if case .project = drawer { await fetchProjectWork(cursor: projectCursor) }
        guard current("refresh", generation) else { return }
        adminApproval = .done(reads.adminApproval(context: context))
        if case .ok(let office) = context {
            batchWindowSeconds = office.batchWindowSeconds
            assistantProfile = office.assistantProfile
            assistantHosts = office.assistantHosts
            backup = office.backup
            contextWorkspaces = office.workspaces ?? []
            if let raw = office.locale, let remote = Lang(rawValue: raw), remote != lang { lang = remote }
        } else {
            batchWindowSeconds = nil
            assistantProfile = nil
            assistantHosts = []
            backup = nil
            contextWorkspaces = []
        }
        refreshedAt = Date()
        holders = PersonLabel.holders(projects.value ?? [])
        prune()
        var n = needs(page)
        n.formUnion(needs(drawer))
        await read(n)
    }

    private func applyProjectRoster(_ panel: Panel<[ProjectDetail]>) {
        let previous = projects.value
        let tab = currentWorkTab
        projects = panel

        func scopeChanged(_ ref: String?) -> Bool {
            let old = previous?.first { $0.ref == ref }?.workVisibility
            return (old ?? .full) != workVisibility(in: ref)
        }

        if tab != currentWorkTab || scopeChanged(tab) {
            _ = ticket("mainWork")
            mainWork = .loading
        }
        if let roster = panel.value {
            workPicked.removeAll { ref in roster.first { ref.hasPrefix($0.ref + "/") }.map { $0.workVisibility == .none } ?? true }
        }
        if case .project(let ref) = drawer, scopeChanged(ref) {
            _ = ticket("projectWork")
            projectCursor = nil
            projectWork = .loading
        }
        if case .work(let ref) = drawer, let roster = panel.value {
            let project = String(ref.prefix { $0 != "/" })
            let visible = roster.first { $0.ref == project }?.workVisibility
            let hidden = visible == nil || visible == ProjectDetail.WorkVisibility.none
            if hidden || scopeChanged(project) {
                _ = ticket("work:" + ref)
                workDetails.removeValue(forKey: ref)
                if hidden { drawer = nil }
            }
        }
    }

    /// 切换本机界面语言，并在连上活服务时把同一语言写回后端面板。
    /// 写回失败或被拒时立刻回退本机选择并显示内联错误，不把错误留到下一次刷新才弹回。
    func setLocale(_ value: Lang) {
        guard value != lang else { return }
        let previous = lang
        lang = value
        localeError = nil
        guard whoami.value != nil else { return }
        localeAttempt += 1
        let attempt = localeAttempt
        let writes = self.writes, key = "boxz-" + UUID().uuidString.lowercased()
        Task {
            let result = await Task.detached { writes.setLocale(value.rawValue, actKey: key) }.value
            guard attempt == self.localeAttempt else { return }
            switch result {
            case .done:
                localeError = nil
                await refresh()
            case .refused(_, let message, _, _), .notConnected(let message), .unknown(let message):
                lang = previous
                localeError = message.isEmpty
                    ? tr("语言未写入，已恢复本机选择。", "Could not save the language; restored the local choice.")
                    : message
            }
        }
    }

    /// 缓存只留当前集合里还有的（项目 / Work / 席位没了，对应的信箱、详情、用量也丢掉）。
    private func prune() {
        if case .seat(let address) = drawer {
            seatMail = seatMail.filter { $0.key == address }
        } else {
            seatMail.removeAll()
        }
        let openWork = needs(drawer).work
        workDetails = workDetails.filter { $0.key == openWork }
    }

    // MARK: 读什么

    private var seatAddresses: Set<String> { Set((projects.value ?? []).flatMap { ProjectSeats.entries($0).map(\.party.to) }) }

    /// 最外层的项目；项目详情未读到时仍保留 Work 已给出的项目。
    var workTabs: [String] {
        if let projects = projects.value { return projects.under(nil).map(\.ref) }
        return Set((work.value?.items ?? []).map(\.projectRef)).sorted()
    }
    private func effectiveWorkTab(_ tab: String?) -> String? {
        if let t = tab, projects.value?.project(t) != nil || workTabs.contains(t) { return t }
        return workTabs.first
    }
    var currentWorkTab: String? { effectiveWorkTab(workTab) }

    /// 组织页就地展开了哪些子项目；没展开的只写经理和合计。
    @Published var openProjects: Set<String> = []

    func projectName(_ ref: String) -> String { projects.value?.project(ref)?.displayName ?? ref }
    /// 写全它在谁下面：BOXZ Office › 宣传。
    func projectPath(_ ref: String) -> String {
        let path = projects.value?.path(to: ref) ?? []
        return path.isEmpty ? ref : path.map(\.displayName).joined(separator: " › ")
    }

    func workVisibility(in project: String?) -> ProjectDetail.WorkVisibility {
        projects.value?.first { $0.ref == project }?.workVisibility ?? .full
    }

    /// 当前项目的全部主线，协作成果留在详情。
    var mainWorkInTab: [WorkRow] { mainWork.value?.items ?? [] }
    func loadRequests(cursor: String?) async {
        requestCursor = cursor
        requests = .loading
        let generation = ticket("requests"), reads = self.reads
        let result = await Task.detached { reads.requests(cursor: cursor) }.value
        if current("requests", generation), requestCursor == cursor { requests = .done(result) }
    }

    func loadReviews(cursor: String?) async {
        let generation = ticket("reviews")
        reviewCursor = cursor
        reviews = .loading
        let reads = self.reads
        let result = await Task.detached { reads.reviewPage(cursor: cursor) }.value
        if current("reviews", generation), reviewCursor == cursor { reviews = .done(result) }
    }
    private func fetchMainWork() async {
        guard let project = currentWorkTab else { mainWork = .loading; return }
        let generation = ticket("mainWork")
        guard workVisibility(in: project) != .none else {
            mainWork = .loading
            return
        }
        let reads = self.reads, currentOnly = workPageMode.currentOnly
        let read = await Task.detached { reads.mainWork(projectRef: project, currentOnly: currentOnly) }.value
        if current("mainWork", generation), currentWorkTab == project, workPageMode.currentOnly == currentOnly {
            mainWork = .done(read)
        }
    }

    func loadMainWork() async {
        mainWork = .loading
        await fetchMainWork()
    }

    private func fetchProjectWork(cursor: String?) async {
        guard case .project(let project) = drawer else { return }
        let generation = ticket("projectWork")
        guard workVisibility(in: project) != .none else {
            projectCursor = nil
            projectWork = .loading
            return
        }
        projectCursor = cursor
        let reads = self.reads
        let read = await Task.detached { reads.projectWorkPage(projectRef: project, cursor: cursor) }.value
        if current("projectWork", generation) && drawer == .project(project) && projectCursor == cursor {
            projectCursor = read.cursor
            projectWork = .done(read.result)
        }
    }

    func loadProjectWork(cursor: String?) async {
        projectWork = .loading
        await fetchProjectWork(cursor: cursor)
    }

    /// 加进比较，已经在里面的拿掉。
    func pick(_ ref: String) {
        comparing = true
        if let i = workPicked.firstIndex(of: ref) { workPicked.remove(at: i) } else { workPicked.append(ref) }
    }

    private func queueMainWork(includeReviews: Bool = false) {
        mainWork = .loading
        let project = currentWorkTab
        let prev = loading
        loading = Task {
            await prev?.value
            guard self.page == .work else { return }
            async let review: Void = includeReviews ? self.loadReviews(cursor: self.reviewCursor) : ()
            if self.currentWorkTab == project { await self.loadMainWork() }
            await review
        }
    }

    private func queueProjectWork() {
        projectCursor = nil
        projectWork = .loading
        let prev = loading
        loading = Task { await prev?.value; await self.loadProjectWork(cursor: nil) }
    }

    private func needs(_ page: Page) -> Needs {
        var n = Needs()
        switch page {
        case .org, .host, .resources, .work: break
        case .settings: n.admin = true
        case .usage: n.usage = true
        }
        return n
    }

    private func needs(_ drawer: Drawer?) -> Needs {
        var n = Needs()
        switch drawer {
        case .seat(let a): n.mail = [a]
        case .work(let ref): n.work = ref
        case .inbox, .project, .resource, .sharedTool, nil: break
        }
        return n
    }

    private func load(_ n: Needs) {
        guard !n.isEmpty else { return }
        let prev = loading
        loading = Task { await prev?.value; await self.read(n) }
    }

    /// 等切页 / 开抽屉触发的读都落地（启动脚本截图前用）。
    func settle() async { await loading?.value }

    private func read(_ n: Needs) async {
        let reads = self.reads
        let mailTickets = Dictionary(uniqueKeysWithValues: n.mail.map { ($0, ticket("mail:" + $0)) })
        let workTicket = n.work.map { ticket("work:" + $0) }
        let adminTicket = n.admin ? ticket("admin") : 0
        let usageTicket = n.usage ? ticket("usage") : 0
        for k in n.mail where seatMail[k] == nil { seatMail[k] = .loading }
        if let k = n.work, workDetails[k] == nil { workDetails[k] = .loading }
        await withTaskGroup(of: Void.self) { group in
            // 读到一个落一个；没读到之前显示"读取中"。
            for k in n.mail { group.addTask { let o = reads.inbox(target: k); await MainActor.run { if self.current("mail:" + k, mailTickets[k]!) { self.seatMail[k] = .done(o) } } } }
            if let k = n.work, let workTicket {
                group.addTask {
                    let result = reads.workDetail(k, history: false)
                    await MainActor.run {
                        if self.drawer == .work(k), self.current("work:" + k, workTicket) {
                            self.workDetails[k] = .done(result)
                        }
                    }
                }
            }
            if n.admin { group.addTask { let o = reads.adminHolder(); await MainActor.run { if self.current("admin", adminTicket) { self.adminHolder = .done(o) } } } }
            if n.usage { group.addTask { let o = reads.threadUsage(); await MainActor.run { if self.current("usage", usageTicket) { self.threads = .done(o) } } } }
        }
    }

    // MARK: 视图用的小方法

    /// 点进这件 Work 之前依次打开过什么、停在哪个页签；“返回”一次退一步。
    private(set) var drawerTrail: [(drawer: Drawer, collaboration: Bool)] = []

    func openWork(_ ref: String, collaboration: Bool = false) {
        let target = Drawer.work(ref)
        if drawerTrail.last?.drawer == target { drawerTrail.removeLast() }      // 点回上一件，就是返回
        else if let drawer, drawer != target { drawerTrail.append((drawer, workCollaborationSelected)) }
        workCollaborationSelected = collaboration
        drawer = target
    }
    func drawerBack() {
        guard let last = drawerTrail.popLast() else { return }
        workCollaborationSelected = last.collaboration
        drawer = last.drawer
    }
    /// 一个人的抽屉先看 Work；写着“信箱”的入口直接到收件箱。从 Work 返回时还在原来的页签。
    @Published var seatShowsWork = true
    var showsLetter = ""                // 截图用：一开始就展开的那封信
    func openSeat(_ addr: String, mail: Bool = false) { seatShowsWork = !mail; drawer = .seat(addr) }

    /// 正用这个信箱收信的在线会话。
    func session(at address: String) -> HostThread? {
        hosts.value?.threads.first { $0.carries(address) }
    }

    /// 转到这个会话在桌面上的位置。页面上的信息可能是半分钟前的，它或许刚关了窗口、换了会话，所以先问一次后台。
    func goToSession(_ thread: HostThread, open: (SessionPlace?) -> Void = { $0 == nil ? NSSound.beep() : $0?.open() }) async {
        var now: HostThread? = thread
        if let boss = whoami.value {
            let reads = self.reads
            if case .ok(let page) = await Task.detached(operation: { reads.hosts(boss: .ok(boss)) }).value {
                hosts = .done(.ok(page))
                now = page.threads.first { $0.id == thread.id }
            }
        }
        open(now.flatMap(SessionPlace.find))
    }

    /// 从组织页的"未分配"跳到宿主页对应的那张卡。
    func showOnHostPage(_ bindingID: String) {
        focusBinding = bindingID
        page = .host
    }

    func deliveryPending(_ mailbox: String) -> Int? {
        hosts.value?.bindings.first { $0.mailbox == mailbox }?.deliveryPending
    }

    func deliveryAutomatic(_ mailbox: String) -> Int? {
        hosts.value?.bindings.first { $0.mailbox == mailbox }?.deliveryAutomatic
    }

    func deliveryInFlight(_ mailbox: String) -> Int? {
        hosts.value?.bindings.first { $0.mailbox == mailbox }?.deliveryInFlight
    }

    func deliveryUnresolved(_ mailbox: String) -> UnresolvedDelivery? {
        hosts.value?.bindings.first { $0.mailbox == mailbox }?.deliveryUnresolved
    }

    /// 岗位使用逻辑地址，个人信箱沿用个人身份标签。
    func seatName(_ addr: String) -> String {
        if seatAddresses.contains("@" + addr) { return "@" + addr }
        return PersonLabel.resolve(addr, holders: holders, context: .person).title
    }
}
