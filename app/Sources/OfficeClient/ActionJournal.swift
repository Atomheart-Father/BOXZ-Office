import CryptoKit
import Darwin
import Foundation

/// 本机未决写：只保存冻结意图，不保存端点令牌；结果未知时由使用者决定重试。
public struct ActionJournal {
    private struct Entry: Codable {
        var intent: Intent
        var subject: String
        var text: String
        var need: String
        var kind: LetterKind?
        var actKey: String
        init(_ a: ActionState) {
            intent = a.intent; subject = a.subject; text = a.text; need = a.need; kind = a.kind
            actKey = a.actKey
        }
        var action: ActionState {
            var a = ActionState(intent: intent, subject: subject, text: text, need: need, actKey: actKey,
                                phase: .unknown(detail: tr("上次发送结果未知", "Previous result unknown")))
            // Saved by an App that had no choice of kind: it wrote FYI, or left a reply's need blank.
            a.kind = kind ?? (["", "FYI"].contains(need.trimmingCharacters(in: .whitespacesAndNewlines).uppercased()) ? .fyi : .request)
            a.mayHaveCommitted = true
            return a
        }
    }
    /// An older App may have left an action this one no longer has: that one is let go, the others are kept.
    private struct Known: Decodable {
        let entry: Entry?
        init(from decoder: Decoder) throws { entry = try? Entry(from: decoder) }
    }
    private let directory: URL
    private let file: URL
    public init(home: URL, actor: String, endpointIdentity: String) {
        directory = home.appendingPathComponent("app/unresolved", isDirectory: true)
        let digest = SHA256.hash(data: Data((actor + "\0" + endpointIdentity).utf8)).map { String(format: "%02x", $0) }.joined()
        file = directory.appendingPathComponent(digest + ".json")
    }
    /// 打开一个只属于本人的普通文件；不存在时返回 nil（仅限不创建的打开）。
    private func openPrivate(_ path: String, _ flags: Int32) throws -> Int32? {
        let fd = open(path, flags | O_NOFOLLOW, 0o600)
        if fd < 0 {
            if errno == ENOENT, flags & O_CREAT == 0 { return nil }
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_uid == getuid(), (info.st_mode & S_IFMT) == S_IFREG,
              info.st_mode & 0o077 == 0 else { close(fd); throw POSIXError(.EACCES) }
        return fd
    }
    private func openLock(_ path: String) throws -> Int32 {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        guard let fd = try openPrivate(path, O_RDWR | O_CREAT) else { throw POSIXError(.EIO) }
        return fd
    }
    private func locked<T>(_ body: () throws -> T) throws -> T {
        let fd = try openLock(file.path + ".lock")
        defer { close(fd) }
        guard flock(fd, LOCK_EX) == 0 else { throw POSIXError(.EACCES) }
        defer { flock(fd, LOCK_UN) }
        return try body()
    }
    private func read() throws -> [String: ActionState] {
        guard let fd = try openPrivate(file.path, O_RDONLY) else { return [:] }
        let data = try FileHandle(fileDescriptor: fd, closeOnDealloc: true).readToEnd() ?? Data()
        return try JSONDecoder().decode([String: Known].self, from: data).compactMapValues(\.entry?.action)
    }
    public func load() throws -> [String: ActionState] { try locked { try read() } }

    private func sameIntent(_ a: ActionState, _ b: ActionState) -> Bool {
        a.actKey == b.actKey && a.intent == b.intent && a.subject == b.subject && a.text == b.text && a.need == b.need
    }

    /// 原子认领动作；别的窗口已有同入口未决意图时，返回其冻结内容，调用方不得发送新意图。
    public func claim(_ key: String, action: ActionState) throws -> ActionState? {
        try locked {
            var current = try read()
            if let existing = current[key] {
                guard sameIntent(existing, action) else { return existing }
                return nil
            }
            current[key] = action
            try write(current)
            return nil
        }
    }

    /// 只更新当前仍属于原键的记录；迟到结果不能删除或复活其他窗口的动作。
    public func finish(_ key: String, expected: ActionState, pending: ActionState?) throws {
        try locked {
            var current = try read()
            guard let existing = current[key], sameIntent(existing, expected) else { return }
            current[key] = pending
            try write(current)
        }
    }

    public enum Attempt {
        case busy
        case existing(ActionState)
        case completed(WriteOutcome, persisted: Bool)
    }

    /// 同入口只允许一个进程持有在途尝试；进程退出自动释放，不阻塞其他入口。
    public func attempt(_ key: String, action: ActionState, send: () -> WriteOutcome) throws -> Attempt {
        let digest = SHA256.hash(data: Data(key.utf8)).map { String(format: "%02x", $0) }.joined()
        let fd = try openLock(file.path + "." + digest + ".lock")
        defer { close(fd) }
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else {
            if errno == EWOULDBLOCK || errno == EAGAIN { return .busy }
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        defer { flock(fd, LOCK_UN) }
        if let existing = try claim(key, action: action) { return .existing(existing) }
        let outcome = send()
        var book = ActionBook()
        book.actions[key] = action
        book.apply(outcome, to: key)
        do { try finish(key, expected: action, pending: book.unresolved[key]); return .completed(outcome, persisted: true) }
        catch { return .completed(outcome, persisted: false) }
    }

    private func write(_ actions: [String: ActionState]) throws {
        let data = try JSONEncoder().encode(actions.mapValues(Entry.init))
        let temporary = directory.appendingPathComponent("." + UUID().uuidString)
        let fd = open(temporary.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        defer { close(fd); try? FileManager.default.removeItem(at: temporary) }
        try data.withUnsafeBytes { bytes in
            var sent = 0
            while sent < bytes.count {
                let n = Darwin.write(fd, bytes.baseAddress!.advanced(by: sent), bytes.count - sent)
                guard n > 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
                sent += n
            }
        }
        guard fsync(fd) == 0, rename(temporary.path, file.path) == 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
    }
}
