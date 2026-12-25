import SwiftUI
import AppKit
import OfficeClient
import ServiceManagement

/// 这台 Mac 上装着的邮局：版本，以及更新、卸载用的命令。路径取自后台服务的登记，和安装器用的是同一份。
struct InstalledOffice: Sendable {
    let home: URL
    let python: String
    let path: String
    /// 公开发布包才有版本号；自己从源码装的只有提交号。
    let version: String?
    let commit: String
    private let plist: URL
    private let service: String
    private let releases: URL

    var label: String { version ?? tr("本地构建 ", "Local build ") + commit.prefix(8) }

    /// 只认这个 App 自己连着的那个邮局。隔离测试的邮局没有登记服务，就没有更新和卸载。
    init?(home: URL, user: URL = FileManager.default.homeDirectoryForCurrentUser) {
        let plist = user.appendingPathComponent("Library/LaunchAgents/com.agent-postoffice.officed.plist")
        guard let service = NSDictionary(contentsOf: plist),
              let env = service["EnvironmentVariables"] as? [String: String],
              let python = (service["ProgramArguments"] as? [String])?.first,
              let path = env["PATH"], let registered = env["POSTOFFICE_HOME"],
              URL(fileURLWithPath: registered).resolvingSymlinksInPath() == home.resolvingSymlinksInPath(),
              let data = try? Data(contentsOf: home.appendingPathComponent("runtime/DEPLOY_SOURCE.json")),
              let source = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let commit = source["commit"] as? String else { return nil }
        self.home = home
        self.python = python
        self.path = path
        self.commit = commit
        version = source["version"] as? String
        self.plist = plist
        self.service = service["Label"] as? String ?? "com.agent-postoffice.officed"
        releases = user.appendingPathComponent(".local/share/boxz-office")
    }

    var app: URL { home.appendingPathComponent("BOXZ OFFICE.app") }

    /// npm 上最新的一版。只发一个读取请求，不带任何本机信息。
    static func latest() async -> String? {
        var request = URLRequest(url: URL(string: "https://registry.npmjs.org/boxz-office/latest")!, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 15)
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        guard let (data, _) = try? await URLSession.shared.data(for: request),
              let body = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return body["version"] as? String
    }

    /// 本机可能比 npm 新（刚打好、还没发），那时不能把旧版当更新。正式版排在同号的预览版后面。
    static func isNewer(_ a: String, than b: String) -> Bool {
        let key = { (version: String) in version.contains("-") ? version : version + "~" }
        return key(a).compare(key(b), options: [.numeric, .literal]) == .orderedDescending
    }

    func update(to version: String) async -> String? {
        await run(["/usr/bin/env", "npx", "--yes", "boxz-office@" + version, "--home", home.path])
    }

    func uninstall() async -> String? {
        await run([python, home.appendingPathComponent("runtime/office/tools/install_release.py").path, "--uninstall", "--home", home.path])
    }

    /// 安装器正在换文件，或者上次没换完：这时启动后台，跑的是半新半旧的一份。
    var installing: String? {
        let lock = open(releases.appendingPathComponent("install.lock").path, O_RDONLY)
        defer { if lock >= 0 { close(lock) } }
        if lock >= 0, flock(lock, LOCK_SH | LOCK_NB) != 0 { return tr("正在安装或更新邮局", "Office is being installed or updated") }
        return FileManager.default.fileExists(atPath: releases.appendingPathComponent("install.pending.json").path)
            ? tr("上次安装未完成，请重新安装", "The last installation did not finish. Install Office again") : nil
    }

    /// 让 macOS 启动后台服务；`restart` 先停掉正在运行的那一个。成功返回 nil。
    func startService(restart: Bool) async -> String? {
        if let installing { return installing }
        if SMAppService.statusForLegacyPlist(at: plist) == .requiresApproval {
            SMAppService.openSystemSettingsLoginItems()
            return tr("后台服务已在系统设置中停用，请先允许", "The service is turned off in System Settings. Allow it first")
        }
        let target = "gui/\(getuid())/\(service)"
        _ = await launchctl(["enable", target])
        let loaded = await launchctl(["print", target]) == nil
        return await launchctl(startArguments(loaded: loaded, restart: restart))
    }

    func startArguments(loaded: Bool, restart: Bool) -> [String] {
        let domain = "gui/\(getuid())"
        return loaded ? ["kickstart"] + (restart ? ["-k"] : []) + ["\(domain)/\(service)"] : ["bootstrap", domain, plist.path]
    }

    private func launchctl(_ arguments: [String]) async -> String? { await run(["/bin/launchctl"] + arguments, log: "service.log") }

    var serviceLog: String { home.appendingPathComponent("logs/officed.log").path }

    /// 成功返回 nil，失败返回最后几行输出。
    private func run(_ command: [String], log name: String = "install.log") async -> String? {
        await Task.detached {
            let process = Process(), log = home.appendingPathComponent("logs/" + name)
            process.executableURL = URL(fileURLWithPath: command[0])
            process.arguments = Array(command.dropFirst())
            process.environment = ProcessInfo.processInfo.environment.merging(["PATH": path]) { $1 }
            process.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
            process.standardInput = FileHandle.nullDevice
            FileManager.default.createFile(atPath: log.path, contents: nil)
            guard let output = try? FileHandle(forWritingTo: log) else { return tr("无法写入日志：", "Cannot write to the log: ") + log.path }
            process.standardOutput = output
            process.standardError = output
            do { try process.run() } catch { return error.localizedDescription }
            process.waitUntilExit()
            if process.terminationStatus == 0 { return nil }
            let text = (try? String(contentsOf: log, encoding: .utf8)) ?? ""
            return text.split(separator: "\n").suffix(6).joined(separator: "\n")
        }.value
    }

    /// 更新把 App 换成了新的一份：等这一份退出，再打开新的。
    @MainActor func reopenApp() {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/sh")
        process.arguments = ["-c", "while kill -0 \"$1\" 2>/dev/null; do sleep .2; done; open \"$2\"", "sh", String(ProcessInfo.processInfo.processIdentifier), app.path]
        if (try? process.run()) != nil { NSApp.terminate(nil) }
    }
}

extension DeskModel {
    /// 后台没在运行。读得到、读得慢、被拒绝都不算。
    var serviceDown: Bool { if case .done(.notConnected) = whoami { return true }; return false }

    /// 启动或重启后台，等它答话再刷新。
    func startService(_ office: InstalledOffice, restart: Bool = false) {
        guard !serviceStarting else { return }
        serviceStarting = true; serviceProblem = nil
        Task {
            let reads = self.reads
            let answers = { await Task.detached {
                switch reads.context() { case .ok, .refused: true; case .notConnected, .unknown: false }
            }.value }
            let alreadyUp = restart ? false : await answers()          // 可能刚刚自己起来了，那就不用动它
            if !alreadyUp {
                serviceProblem = await office.startService(restart: restart)
                var up = serviceProblem != nil
                for _ in 0..<60 where !up {
                    try? await Task.sleep(nanoseconds: 500_000_000)
                    up = await answers()
                }
                if !up { serviceProblem = tr("后台服务未能启动，日志：", "The service did not start. Log: ") + office.serviceLog }
            }
            await refresh()
            serviceStarting = false
        }
    }
}

/// 后台没在运行时，顶栏下面的一条：每一页都看得到，点一下就启动。
struct ServiceBand: View {
    @ObservedObject var desk: DeskModel
    var body: some View {
        if desk.serviceDown {
            let office = InstalledOffice(home: desk.socket.home), installing = office?.installing
            HStack(spacing: 16) {
                Text(installing ?? (office == nil && desk.writes.mode != .isolated
                        ? tr("邮局后台服务尚未安装", "The Office service is not installed") : tr("邮局后台服务未运行", "The Office service is not running")))
                    .font(Theme.Font.bodyBold).fixedSize()
                Spacer(minLength: 0)
                if let problem = desk.serviceProblem, installing == nil {
                    Text(problem).font(Theme.Font.small).foregroundStyle(Theme.bad).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                }
                if let office, installing == nil {
                    BoxButton(title: desk.serviceStarting ? tr("正在启动…", "Starting…") : tr("启动", "Start"), primary: !desk.serviceStarting,
                              disabled: desk.serviceStarting) { desk.startService(office) }
                }
            }
            .padding(.horizontal, Theme.pad).padding(.vertical, 10)
            .overlay(alignment: .bottom) { Rule(color: Theme.ink) }
        }
    }
}

/// 设置页最后一节：后台服务、版本、更新、卸载。
struct InstallSetting: View {
    @ObservedObject var desk: DeskModel
    let office: InstalledOffice
    @State private var latest: String?
    @State private var checked = false
    @State private var working = ""
    @State private var problem = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            SettingRow(label: tr("后台服务", "Background service"), sub: desk.serviceDown ? tr("未运行", "Not running") : desk.whoami.text { _ in tr("运行中", "Running") }) {
                BoxButton(title: desk.serviceDown ? desk.serviceStarting ? tr("正在启动…", "Starting…") : tr("启动", "Start")
                              : desk.serviceStarting ? tr("正在重启…", "Restarting…") : tr("重启", "Restart"),
                          disabled: desk.serviceStarting || !working.isEmpty) {
                    if desk.serviceDown { return desk.startService(office) }
                    desk.confirmation = Confirmation(title: tr("重启后台服务？", "Restart the service?"),
                                                     message: tr("邮局会停止几秒，正在运行的临时工会中断。", "Office stops for a few seconds, and temporary workers that are running are interrupted."),
                                                     button: tr("重启", "Restart")) { _ in desk.startService(office, restart: true) }
                }
            }
            if let problem = desk.serviceProblem, !desk.serviceDown {
                Text(problem).font(Theme.Font.small).foregroundStyle(Theme.bad).textSelection(.enabled).padding(.top, 8)
            }
            SettingRow(label: tr("版本", "Version"), sub: office.label) {
                HStack(spacing: 12) {
                    Text(state).font(Theme.Font.body).foregroundStyle(Theme.ink2)
                    if let update {
                        BoxButton(title: tr("更新", "Update"), primary: true, disabled: !working.isEmpty) {
                            desk.confirmation = Confirmation(title: tr("更新到 \(update)？", "Update to \(update)?"),
                                message: tr("更新期间邮局会短暂停止，App 将自动重新打开。信件和 Work 均会保留。更新完成后，请重新打开正在运行的 AI 工具窗口，以加载新版本。",
                                            "Office stops briefly during the update, and the App reopens automatically. Letters and Work are kept. Afterwards, reopen any running AI tool windows to load the new version."),
                                button: tr("更新", "Update")) { _ in install(update) }
                        }
                    }
                }
            }
            if let backup = desk.backup {
                SettingRow(label: tr("上次备份", "Last backup"), sub: backup.at.map(moment) ?? tr("尚未备份", "None yet")) {
                    if let folder = backup.folder {
                        BoxButton(title: tr("在访达中显示", "Show in Finder")) {
                            NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: folder)])
                        }
                    }
                }
                .help(tr("每天自动备份一次，更新前也会备份，保留最近三天。", "Taken once a day and before each update. The last three days are kept."))
                if let problem = backup.problem {
                    Text(tr("最近一次备份没有成功：", "The latest backup failed: ") + problem)
                        .font(Theme.Font.small).foregroundStyle(Theme.bad).textSelection(.enabled).padding(.vertical, 8)
                }
            }
            SettingRow(label: tr("卸载", "Uninstall"), sub: "") {
                BoxButton(title: working == "remove" ? tr("正在卸载…", "Uninstalling…") : tr("卸载邮局", "Uninstall Office"), disabled: !working.isEmpty) {
                    desk.confirmation = Confirmation(title: tr("卸载邮局？", "Uninstall Office?"),
                        message: tr("将停止后台服务，并从各 AI 工具中移除邮局。完成后 App 会关闭。信件、Work 和文件保留在 \(office.home.path)。如需重新安装，请运行 npx boxz-office。",
                                    "This stops the background service and removes Office from your AI tools. The App closes when finished. Letters, Work and files are kept in \(office.home.path). To reinstall, run npx boxz-office."),
                        button: tr("卸载", "Uninstall")) { _ in remove() }
                }
            }
            if !problem.isEmpty {
                Text(problem).font(Theme.Font.small).foregroundStyle(Theme.bad).textSelection(.enabled).padding(.top, 8)
            }
        }
        .task { latest = await InstalledOffice.latest(); checked = true }
    }

    private var update: String? {
        guard let version = office.version, let latest, InstalledOffice.isNewer(latest, than: version) else { return nil }
        return latest
    }

    private var state: String {
        if working == "update" { return tr("正在更新，约需一分钟…", "Updating. This takes about a minute…") }
        guard checked else { return tr("正在检查…", "Checking…") }
        guard let latest else { return tr("无法检查更新", "Could not check for updates") }
        if office.version == nil { return tr("最新发布 ", "Latest release ") + latest }
        return update == nil ? tr("已是最新", "Up to date") : tr("有新版本 ", "New version ") + latest
    }

    private func install(_ version: String) {
        working = "update"; problem = ""
        Task {
            if let failure = await office.update(to: version) { problem = tr("更新失败：", "Update failed: ") + failure; working = "" }
            else { office.reopenApp() }
        }
    }

    private func remove() {
        working = "remove"; problem = ""
        Task {
            if let failure = await office.uninstall() { problem = failure; working = "" }
            else { NSApp.terminate(nil) }
        }
    }
}
