import AppKit
import OfficeClient

/// 会话在桌面上的位置：终端里的凭进程找到它的标签，桌面应用里的用应用给它的地址，再不行只知道是哪个应用。都没有就是 nil。
enum SessionPlace: Equatable {
    case terminal(NSRunningApplication, tty: String)
    case kitty(NSRunningApplication, sockets: [String], processes: [pid_t])
    case link(URL)
    case app(NSRunningApplication)
    /// 没开着的应用，点了先启动。
    case closed(URL)

    /// 有自己桌面应用的宿主。
    private static let desktop = ["claude": "com.anthropic.claudefordesktop", "codex": "com.openai.codex",
                                  "opencode": "ai.opencode.desktop", "dsh": "com.deepseek.dsh"]

    static func find(_ thread: HostThread) -> SessionPlace? {
        let open = thread.bindings.first { $0.pid != nil }
        return find(harness: thread.harness, pid: open?.pid, movedOn: open?.movedOn ?? false, link: thread.bindings.lazy.compactMap(\.link).first)
    }

    static func find(harness: String = "", pid: Int?, movedOn: Bool = false, link: String?) -> SessionPlace? {
        let (processes, tty, app) = owner(of: pid, harness)
        if let app, let tty, !movedOn {
            switch app.bundleIdentifier {
            case "com.apple.Terminal": return .terminal(app, tty: tty)
            case "net.kovidgoyal.kitty":
                let sockets = sockets(of: app.processIdentifier)          // 没开远程控制就没有
                return sockets.isEmpty ? .app(app) : .kitty(app, sockets: sockets, processes: processes)
            default: return .app(app)
            }
        }
        if let url = link.flatMap(URL.init(string:)), NSWorkspace.shared.urlForApplication(toOpen: url) != nil { return .link(url) }
        if tty == nil, let app { return .app(app) }
        // DeepSeek Harness 只有桌面应用，会话没有地址；没开着就打开它。
        guard harness == "dsh", let id = desktop[harness] else { return nil }
        return NSRunningApplication.runningApplications(withBundleIdentifier: id).first.map(SessionPlace.app)
            ?? NSWorkspace.shared.urlForApplication(withBundleIdentifier: id).map(SessionPlace.closed)
    }

    /// 在后台跑着、没有窗口的会话，多半是别的会话自己起的。
    static func hidden(_ thread: HostThread) -> Bool {
        guard let open = thread.bindings.first(where: { $0.pid != nil }), !open.movedOn else { return false }
        let (processes, tty, _) = owner(of: open.pid, thread.harness)
        return !processes.isEmpty && tty == nil && find(thread) == nil
    }

    /// 从这个进程往上找：它的终端，和它所在的应用。
    private static func owner(of pid: Int?, _ harness: String) -> (processes: [pid_t], tty: String?, app: NSRunningApplication?) {
        var processes: [pid_t] = [], tty: String?, app: NSRunningApplication?
        var next = pid.flatMap(pid_t.init(exactly:))
        while let id = next, id > 1, app == nil, let process = process(id) {
            processes.append(id)
            tty = tty ?? process.tty
            app = NSRunningApplication(processIdentifier: id).flatMap { $0.activationPolicy == .regular ? $0 : nil }
            next = process.parent
        }
        // 别家的应用在后台起了它，那个应用里没有它的窗口。
        if tty == nil, let id = app?.bundleIdentifier, id != desktop[harness], desktop.values.contains(id) { app = nil }
        return (processes, tty, app)
    }

    static var exact: String { tr("转到会话", "Go to session") }
    static var noWindow: String { tr("在后台运行，没有窗口", "In the background, no window") }
    /// 到不了的原因。
    static func missing(_ thread: HostThread) -> String {
        if hidden(thread) { return noWindow }
        return thread.bindings.contains(where: \.movedOn) ? tr("这个窗口里已经是别的会话", "Its window now has another session")
            : tr("没有找到它的窗口", "Its window was not found")
    }
    var title: String {
        switch self {
        case .app(let app): tr("打开 ", "Open ") + (app.localizedName ?? "")
        case .closed(let url): tr("打开 ", "Open ") + url.deletingPathExtension().lastPathComponent
        default: Self.exact
        }
    }

    func open() {
        switch self {
        case .link(let url): NSWorkspace.shared.open(url)
        case .closed(let url): NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration())
        case .app(let app): Self.activate(app)
        case .terminal(let app, let tty):
            // 先等应用到前面。次序反了，最小化的窗口会还原，停在最前的却是别的窗口。
            Self.activate(app) { Self.raise(tty) }
        case .kitty(let app, let sockets, let processes):
            // kitty 切到标签时自己会到前面来。它不答应就只切到应用。
            guard let kitten = app.bundleURL?.appendingPathComponent("Contents/MacOS/kitten").path else { return Self.activate(app) }
            let match = processes.map { "pid:\($0)" }.joined(separator: " or ")
            Task.detached {
                if !sockets.contains(where: { Self.run(kitten, ["@", "--to", "unix:" + $0, "focus-window", "--match", match]).ok }) { Self.activate(app) }
            }
        }
    }

    /// 同一个应用开了几份时，按应用打开会挑错，所以认准那一份。
    private static func activate(_ app: NSRunningApplication, then: (@Sendable () -> Void)? = nil) {
        if NSRunningApplication.runningApplications(withBundleIdentifier: app.bundleIdentifier ?? "").count == 1, let url = app.bundleURL {
            NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration()) { _, _ in then?() }
        } else {
            app.activate(from: .current)
            then?()
        }
    }

    /// 终端标准指令 CSI 5 t：请这个终端所在的窗口和标签到最前面来，最小化了也会还原。
    private static func raise(_ tty: String) {
        let file = Darwin.open(tty, O_WRONLY | O_NONBLOCK | O_NOCTTY)
        guard file >= 0 else { return }
        _ = write(file, "\u{1b}[5t", 4)
        close(file)
    }

    private static func sockets(of kitty: pid_t) -> [String] {
        Set(run("/usr/sbin/lsof", ["-a", "-U", "-p", String(kitty), "-Fn"]).output
            .split(separator: "\n").filter { $0.hasPrefix("n/") }.map { String($0.dropFirst()) }).sorted()
    }

    private static func run(_ path: String, _ arguments: [String]) -> (ok: Bool, output: String) {
        let task = Process(), pipe = Pipe()
        task.executableURL = URL(fileURLWithPath: path)
        task.arguments = arguments
        task.standardInput = FileHandle.nullDevice
        task.standardOutput = pipe
        task.standardError = FileHandle.nullDevice
        guard (try? task.run()) != nil else { return (false, "") }
        let output = pipe.fileHandleForReading.readDataToEndOfFile()
        task.waitUntilExit()
        return (task.terminationStatus == 0, String(decoding: output, as: UTF8.self))
    }

    private static func process(_ id: pid_t) -> (parent: pid_t, tty: String?)? {
        var info = kinfo_proc(), size = MemoryLayout<kinfo_proc>.stride
        var name = [CTL_KERN, KERN_PROC, KERN_PROC_PID, id]
        guard sysctl(&name, 4, &info, &size, nil, 0) == 0, size > 0 else { return nil }
        let device = info.kp_eproc.e_tdev
        return (info.kp_eproc.e_ppid, device == -1 ? nil : devname(device, S_IFCHR).map { "/dev/" + String(cString: $0) })
    }
}
