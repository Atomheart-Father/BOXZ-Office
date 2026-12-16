import SwiftUI
import AppKit
import OfficeClient

/// 这台 Mac 上装着的邮局：版本，以及更新、卸载用的命令。路径取自后台服务的登记，和安装器用的是同一份。
struct InstalledOffice: Sendable {
    let home: URL
    let python: String
    let path: String
    /// 公开发布包才有版本号；自己从源码装的只有提交号。
    let version: String?
    let commit: String

    var label: String { version ?? tr("本地构建 ", "Local build ") + commit.prefix(8) }

    /// 只认这个 App 自己连着的那个邮局。隔离测试的邮局没有登记服务，就没有更新和卸载。
    init?(home: URL, launchAgents: URL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/LaunchAgents")) {
        guard let service = NSDictionary(contentsOf: launchAgents.appendingPathComponent("com.agent-postoffice.officed.plist")),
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

    /// 成功返回 nil，失败返回最后几行输出。
    private func run(_ command: [String]) async -> String? {
        await Task.detached {
            let process = Process(), log = home.appendingPathComponent("logs/install.log")
            process.executableURL = URL(fileURLWithPath: command[0])
            process.arguments = Array(command.dropFirst())
            process.environment = ProcessInfo.processInfo.environment.merging(["PATH": path]) { $1 }
            process.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
            process.standardInput = FileHandle.nullDevice
            FileManager.default.createFile(atPath: log.path, contents: nil)
            guard let output = try? FileHandle(forWritingTo: log) else { return tr("写不了日志：", "Cannot write the log: ") + log.path }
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

/// 设置页最后一节：版本、更新、卸载。
struct InstallSetting: View {
    let office: InstalledOffice
    @State private var latest: String?
    @State private var checked = false
    @State private var working = ""
    @State private var problem = ""
    @State private var confirmingUpdate = false
    @State private var confirmingRemoval = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            SettingRow(label: tr("版本", "Version"), sub: office.label) {
                HStack(spacing: 12) {
                    Text(state).font(Theme.Font.body).foregroundStyle(Theme.ink2)
                    if let update { BoxButton(title: tr("更新", "Update"), primary: true, disabled: !working.isEmpty) { confirmingUpdate = true }
                        .confirmationDialog(tr("更新到 \(update)？", "Update to \(update)?"), isPresented: $confirmingUpdate) {
                            Button(tr("更新", "Update")) { install(update) }
                        } message: {
                            Text(tr("邮局会停几秒，App 会自己重开。信件和 Work 都保留。之后请重开正开着的 AI 窗口，它们才会换成新版本。",
                                    "Office stops for a few seconds and the App reopens itself. Letters and Work are kept. Afterwards, reopen the AI windows you have open so they load the new version."))
                        }
                    }
                }
            }
            SettingRow(label: tr("卸载", "Uninstall"), sub: tr("信件、Work 和文件会留下", "Letters, Work and files stay")) {
                BoxButton(title: working == "remove" ? tr("卸载中…", "Removing…") : tr("卸载邮局", "Uninstall Office"), disabled: !working.isEmpty) { confirmingRemoval = true }
                    .confirmationDialog(tr("卸载邮局？", "Uninstall Office?"), isPresented: $confirmingRemoval) {
                        Button(tr("卸载", "Uninstall"), role: .destructive, action: remove)
                    } message: {
                        Text(tr("后台会停掉，各个 AI 工具恢复成没装邮局的样子，完成后 App 会关闭。信件、Work 和文件留在 \(office.home.path)。想装回来，运行 npx boxz-office。",
                                "The background service stops, your AI tools go back to how they were without Office, and the App closes when it is done. Letters, Work and files stay in \(office.home.path). To come back, run npx boxz-office."))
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
        if working == "update" { return tr("更新中，大约一分钟…", "Updating, about a minute…") }
        guard checked else { return tr("检查中…", "Checking…") }
        guard let latest else { return tr("查不到最新版本", "Could not check for updates") }
        if office.version == nil { return tr("最新发布 ", "Latest release ") + latest }
        return update == nil ? tr("已是最新", "Up to date") : tr("有新版本 ", "New version ") + latest
    }

    private func install(_ version: String) {
        working = "update"; problem = ""
        Task {
            if let failure = await office.update(to: version) { problem = tr("没有更新成：", "The update did not finish: ") + failure; working = "" }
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
