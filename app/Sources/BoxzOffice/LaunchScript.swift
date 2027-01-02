import AppKit
import OfficeClient

/// 启动参数：整个 App 唯一读环境变量的地方，只读一次。给隔离测试 / 截图 / 实测读取次数用，OfficeClient 不碰环境。
///   BOXZ_OFFICE_HOME   指向别的 home（缺省 = 正式 ~/office11）
///   BOXZ_READ_LOG      每次读 op 追加一行到这个文件
///   BOXZ_SNAPSHOT      <路径>[@宽x高]：首轮读完摆好视图后，把窗口自己存成 PNG（默认 1440x900）
///   BOXZ_PAGE          org | host | work | resources | usage | settings；可带参数 work:<项目> / resources:<项目或 global>[+mcp][+open][+q=<搜索词>] / org:unassigned / host:<绑定>
///   BOXZ_DRAWER        inbox[:<信号>] | requests | project:<ref> | work:<ref> | seat:<地址>[+<信号>] | resource:<名字>
///   BOXZ_OPEN_ACTION   decide:<申请>:approve|refuse | reply:<信号> | archive:<信号> | compose:<地址> | stop:<信号>:continue|pause | review:<work>:accept|return | offline-host:<宿主名> | scan-mcp（仅取证：走顶栏 Refresh 同一入口）
/// 外观 / 语言不在这里：走 UserDefaults 的命令行参数域，`--args -appearance dark -uiLanguage en`。
struct LaunchScript {
    let socket: OfficeSocket
    private let env = Self.launchEnv()

    init() {
        let e = Self.launchEnv()
        let log = e["BOXZ_READ_LOG"].map { URL(fileURLWithPath: $0) }
        let install = Bundle.main.bundleURL.deletingLastPathComponent()
        let installedHome = FileManager.default.fileExists(atPath: install.appendingPathComponent("runtime/office/officed.py").path)
            ? install.path : nil
        socket = (e["BOXZ_OFFICE_HOME"] ?? e["POSTOFFICE_HOME"] ?? installedHome).map {
            OfficeSocket(home: URL(fileURLWithPath: $0), readLog: log)
        } ?? OfficeSocket(readLog: log)
    }

    /// 空串当没设（脚本里常写 `--env BOXZ_DRAWER=""`）。
    private static func launchEnv() -> [String: String] { ProcessInfo.processInfo.environment.filter { !$0.value.isEmpty } }

    var capturing: Bool { env["BOXZ_SNAPSHOT"] != nil }

    /// 首轮读完后跑一次；没设任何取证参数就是 nil。
    var afterFirstRound: (@MainActor (DeskModel) async -> Void)? {
        guard env["BOXZ_SNAPSHOT"] != nil || env["BOXZ_PAGE"] != nil || env["BOXZ_DRAWER"] != nil || env["BOXZ_OPEN_ACTION"] != nil else { return nil }
        return { desk in
            let snap = env["BOXZ_SNAPSHOT"].map(Self.splitSnapshot)
            if let size = snap?.size, let w = NSApp.windows.first(where: { $0.isVisible }) { w.setContentSize(size) }
            if let spec = env["BOXZ_PAGE"] { Self.openPage(spec, desk) }
            if desk.page == .resources {      // 清单由这一页自己读，先等它到
                for _ in 0..<100 where desk.resources.inventory.value == nil { try? await Task.sleep(nanoseconds: 100_000_000) }
            }
            if let d = env["BOXZ_DRAWER"] { Self.openDrawer(d, desk) }
            await desk.settle()
            if let a = env["BOXZ_OPEN_ACTION"] {
                // 扫描要等 Resources 页真正订阅上；页面打开和顶栏刷新仍是两个独立动作。
                if a == "scan-mcp" {
                    try? await Task.sleep(nanoseconds: 600_000_000)
                }
                await Self.openAction(a, desk)
            }
            guard let snap else { return }
            // 扫描要等一次 daemon 往返和清单刷新。
            let action = env["BOXZ_OPEN_ACTION"] ?? ""
            let actionDelay: UInt64 = action == "scan-mcp" ? 2_500_000_000 : 400_000_000
            try? await Task.sleep(nanoseconds: actionDelay)
            Self.writePNG(to: snap.path)
        }
    }

    private static func splitSnapshot(_ s: String) -> (path: String, size: CGSize) {
        let parts = s.components(separatedBy: "@")
        let wh = parts.count == 2 ? parts[1].split(separator: "x").compactMap { Double($0) } : []
        return (parts[0], wh.count == 2 ? CGSize(width: wh[0], height: wh[1]) : CGSize(width: 1440, height: 900))
    }

    @MainActor private static func openPage(_ spec: String, _ desk: DeskModel) {
        let p = spec.split(separator: ":", maxSplits: 1).map(String.init)
        guard let page = Page(rawValue: p[0]) else { return }
        desk.page = page
        guard p.count == 2 else { return }
        switch page {
        case .work:       // work:<项目>[+all][+model=<模型>][+pick=<ref>,<ref>]
            let parts = p[1].components(separatedBy: "+")
            desk.workTab = parts[0]
            for x in parts.dropFirst() {
                if x == "all" { desk.workPageMode = .all }
                if x.hasPrefix("model=") { desk.workModels = [String(x.dropFirst(6))] }
                if x.hasPrefix("pick=") { (desk.workPicked, desk.comparing) = (x.dropFirst(5).split(separator: ",").map(String.init), true) }
            }
        case .resources:
            let parts = p[1].components(separatedBy: "+")
            for kind in ["mcp", "shared"] where parts.contains(kind) { desk.resources.kind = kind }
            if parts.contains("open") { (desk.resources.unusedOpen, desk.resources.offOpen) = (true, true) }
            if let q = parts.first(where: { $0.hasPrefix("q=") }) { desk.resources.query = String(q.dropFirst(2)) }
        case .org: if p[1] == "unassigned" { desk.unassignedOpen = true } else { desk.openProjects = Set(p[1].components(separatedBy: "+")) }
        case .host: desk.focusBinding = p[1]
        default: break
        }
    }

    @MainActor private static func openDrawer(_ spec: String, _ desk: DeskModel) {
        let p = spec.split(separator: ":", maxSplits: 1).map(String.init)
        switch (p[0], p.count == 2 ? p[1] : "") {
        case ("inbox", let id): desk.drawer = .inbox; desk.inboxTab = .letters; desk.showsLetter = id
        case ("requests", _): desk.drawer = .inbox; desk.inboxTab = .requests
        case ("project", let r): desk.drawer = .project(r)
        case ("work", let r):
            let parts = r.split(separator: "+", maxSplits: 1)
            if let ref = parts.first { desk.openWork(String(ref), collaboration: parts.last == "collaboration") }
        case ("seat", let a):
            let parts = a.components(separatedBy: "+")
            desk.showsLetter = parts.count > 1 ? parts[1] : ""
            desk.openSeat(parts[0], mail: parts.count > 1)
        case ("resource", let name): desk.drawer = desk.resources.entry("", name: name).map { .resource($0.id, name: name) }
        case ("shared", let name): desk.drawer = .sharedTool(name)
        default: break
        }
    }

    /// 打开动作框；填好的文字只为截图好看。
    @MainActor private static func openAction(_ spec: String, _ desk: DeskModel) async {
        if spec == "scan-mcp" {             // 无冒号，先于下面的分段动作处理。
            await desk.refreshFromToolbar()
            return
        }
        let p = spec.split(separator: ":", omittingEmptySubsequences: false).map(String.init)
        guard p.count >= 2 else { return }
        switch p[0] {
        case "decide":
            guard p.count >= 3, let r = desk.requests.value?.items.first(where: { $0.ref == p[1] }) else { return }
            let refuse = p[2] == "refuse"
            desk.beginAction("decide:" + r.ref, .decide(ref: r.ref, version: r.version, decision: refuse ? .refuse : .approve),
                             text: refuse ? tr("这一项先不批", "Not approving this one for now") : "")
        case "reply":
            guard let l = desk.inbox.value?.letters.first(where: { $0.id == p[1] }) else { return }
            desk.beginAction("reply:" + l.id, .reply(to: l.from, replyTo: l.id), subject: "Re: " + l.subject, text: tr("收到，同意。", "Got it, approved."))
        case "archive":
            guard let letter = desk.inbox.value?.letters.first(where: { $0.id == p[1] }) else { return }
            desk.beginAction("archive:" + letter.id, .archive(letterID: letter.id), subject: letter.subject)
        case "stop":
            guard p.count >= 3, let letter = desk.inbox.value?.letters.first(where: { $0.id == p[1] && $0.stopped != nil }) else { return }
            let pause = p[2] == "pause"
            if pause, letter.stopped?.works.isEmpty != false { return }      // 界面上这时没有“暂停”按钮
            desk.beginAction((pause ? "pause-work:" : "carry-on:") + letter.id, .answerStop(letterID: letter.id, pause: pause), subject: letter.subject)
        case "compose":
            desk.beginAction("compose:" + p[1], .compose(to: p[1]), subject: tr("演示项目的进度", "Demo project progress"), text: tr("请告诉我现在的进度。", "Please tell me the current progress."))
        case "review":
            guard p.count >= 3, let sub = desk.workDetails[p[1]]?.value?.current?.ref else { return }
            let ret = p[2] == "return"
            desk.beginAction("review:" + sub, .review(workRef: p[1], subRef: sub, decision: ret ? .return : .accept), text: ret ? tr("需要补一页说明", "Needs one more page of explanation") : "")
        case "offline-host":              // 走真路径：和宿主页"全部下线"同一份清单
            let items = groupedByHost(desk.hosts.value?.threads ?? [], harness: \.harness).first { $0.name.lowercased() == p[1].lowercased() }?.items.flatMap(\.bindings) ?? []
            desk.askOffline(title: tr("全部下线 · ", "Take all offline · ") + p[1], bindings: items)
        default: return
        }
    }

    /// 窗口自己的内容存成 PNG（不需要屏幕录制权限）。界面从不显示令牌，所以图里也不会有。
    @MainActor private static func writePNG(to path: String) {
        guard let view = NSApp.windows.first(where: { $0.isVisible })?.contentView,
              let rep = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return }
        view.cacheDisplay(in: view.bounds, to: rep)
        try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: path))
    }
}
