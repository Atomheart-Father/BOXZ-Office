import AppKit
import SwiftUI
import OfficeClient

/// 项目详情里的项目文档：以后的活要照着做的文件。这里只有名单，加、改、移出都不动文件。上级项目的排在后面，在这里只能看。
struct ProjectDocuments: View {
    @ObservedObject var desk: DeskModel
    let project: String
    let documents: [ProjectDocument]
    let above: [ProjectDocument]
    let removed: [ProjectDocument]
    @StateObject private var model = PlainWrites()
    @State private var dropping = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Sec(title: tr("项目文档", "Project documents"), note: "\(documents.count + above.count)",
                info: tr("以后的活要照着做的文件，比如方案、规矩、设计稿。会话开始做这个项目的 Work 时会看到这张名单，自己也会加。文件留在原处，改了就是最新的。",
                         "Files that later Work must follow, such as a plan, rules or a design. Sessions see this list when they start on Work here, and add to it themselves. The files stay where they are, so an edit counts at once."))
            ForEach(documents + above) { row($0) }
            LineButton(tr("添加文件", "Add files")) { add(pick(several: true)) }.font(Theme.Font.small).frame(minHeight: 34)
                .help(tr("也可以把文件拖到这里", "You can also drop files here"))
            if let line = model.error ?? model.notice {
                Text(line).font(Theme.Font.small).foregroundStyle(model.error != nil ? Theme.bad : Theme.ink2)
                    .fixedSize(horizontal: false, vertical: true).textSelection(.enabled).padding(.top, 6)
            }
            if !removed.isEmpty {
                DisclosureGroup(tr("最近移出 \(removed.count)", "Recently removed \(removed.count)")) {
                    ForEach(removed) { gone($0) }
                }
                .font(Theme.Font.small).foregroundStyle(Theme.ink2).padding(.top, 4)
            }
        }
        .contentShape(Rectangle())
        .overlay { if dropping { Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair).padding(.horizontal, -8).padding(.top, 34) } }
        .dropDestination(for: URL.self) { urls, _ in add(urls.filter(\.isFileURL).map(\.path)); return true } isTargeted: { dropping = $0 }
        .disabled(model.busy)
    }

    private func row(_ doc: ProjectDocument) -> some View {
        HStack(alignment: .top, spacing: 12) {
            Button { open(doc) } label: {
                VStack(alignment: .leading, spacing: 2) {
                    Text(doc.name).font(Theme.Font.f14).lineLimit(1).truncationMode(.middle)
                    if let from = doc.project { Text(tr("来自 \(desk.projectName(from))", "From \(desk.projectName(from))")).font(Theme.Font.small).foregroundStyle(Theme.ink3) }
                    if let about = doc.about { Text(about).font(Theme.Font.small).foregroundStyle(Theme.ink2).lineLimit(2) }
                    if doc.missing { Text(tr("找不到文件", "File not found")).font(Theme.Font.small).foregroundStyle(Theme.bad) }
                }
                .frame(maxWidth: .infinity, alignment: .leading).multilineTextAlignment(.leading).contentShape(Rectangle())
            }
            .buttonStyle(.plain).focusRing().help(hint(doc, tr("加于", "added")))
            BoxMenu(title: tr("更多", "More") + " " + doc.name, rows: { menu(doc) }) { active in
                Image(systemName: "ellipsis").font(.system(size: 13, weight: .bold)).frame(width: 30, height: 26)
                    .foregroundStyle(active ? Theme.paper : Theme.ink2).background(active ? Theme.ink : .clear, ignoresSafeAreaEdges: [])
            }
        }
        .padding(.vertical, 6)
    }

    private func gone(_ doc: ProjectDocument) -> some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(doc.name).lineLimit(1).truncationMode(.middle)
                Text(doc.by + "  " + shortTime(doc.at)).font(Theme.Font.meta).foregroundStyle(Theme.ink3).lineLimit(1).truncationMode(.middle)
            }
            .help(hint(doc, tr("移出于", "removed")))
            Spacer(minLength: 8)
            if doc.missing { Text(tr("找不到文件", "File not found")).foregroundStyle(Theme.ink3) }
            else { LineButton(tr("加回", "Put back")) { put(doc.name, file: doc.file, about: doc.about) } }
        }
        .frame(minHeight: 38).padding(.leading, FoldRow<EmptyView>.indent)
    }

    private func hint(_ doc: ProjectDocument, _ what: String) -> String { "\(doc.file)\n\(doc.by) \(what) \(shortTime(doc.at))" }

    private func menu(_ doc: ProjectDocument) -> [MenuRow] {
        let look = [MenuRow(title: tr("打开", "Open"), disabled: doc.missing) { open(doc) },
                    MenuRow(title: tr("在访达中显示", "Show in Finder"), disabled: doc.missing) {
                        NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: doc.file)])
                    }]
        return doc.project == nil ? look + edits(doc) : look
    }

    private func edits(_ doc: ProjectDocument) -> [MenuRow] {
        [MenuRow(title: tr("重命名", "Rename")) {
             ask(tr("重命名", "Rename"), doc.file, tr("名字", "Name"), doc.name) { if $0 != doc.name { put($0, renamedFrom: doc.name) } }
         },
         MenuRow(title: tr("改说明", "Edit what it governs")) {
             ask(tr("它管什么", "What it governs"), tr("一句话：它管什么，做哪些事之前要看。会话据此决定要不要读。", "In one sentence: what it governs and when to read it. Sessions decide by this whether to open it."),
                 tr("例：给合作方的退款表按它出", "e.g. Refund tables for partners follow it"), doc.about ?? "") { put(doc.name, about: $0) }
         },
         MenuRow(title: tr("换成别的文件", "Use another file")) { if let path = pick(several: false).first { put(doc.name, file: path) } },
         MenuRow(title: tr("移出名单", "Take off the list"), danger: true) { model.send(desk) { $0.setDocument(doc.name, in: project, remove: true, actKey: $1) } }]
    }

    private func open(_ doc: ProjectDocument) {
        if doc.missing { model.fail(tr("文件不在原处了：", "The file is no longer at ") + doc.file) }
        else if !NSWorkspace.shared.open(URL(fileURLWithPath: doc.file)) { model.fail(tr("没有能打开它的应用：", "No app can open ") + doc.file) }
    }

    private func ask(_ title: String, _ message: String, _ label: String, _ text: String, then: @escaping @MainActor (String) -> Void) {
        desk.confirmation = Confirmation(title: title, message: message, button: tr("保存", "Save"), field: (label, text)) { said in
            let said = said.trimmingCharacters(in: .whitespacesAndNewlines)
            if !said.isEmpty { then(said) }
        }
    }

    private func pick(several: Bool) -> [String] {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = several
        panel.canChooseDirectories = false
        panel.prompt = several ? tr("添加", "Add") : tr("选择", "Choose")
        return panel.runModal() == .OK ? panel.urls.map(\.path) : []
    }

    private func add(_ paths: [String]) {
        let fresh = documentNames(for: paths, listed: documents)
        guard !fresh.isEmpty else {
            if !paths.isEmpty { model.say(tr("已经在名单上了。", "Already on the list.")) }
            return
        }
        model.send(desk, fresh.map { new in { $0.setDocument(new.name, in: project, file: new.path, actKey: $1) } })
    }

    private func put(_ name: String, file: String? = nil, about: String? = nil, renamedFrom: String? = nil) {
        model.send(desk) { $0.setDocument(name, in: project, file: file, about: about, renamedFrom: renamedFrom, actKey: $1) }
    }
}

/// 从文件名起名。已在名单上的文件跳过；重名的带上所在文件夹，再重就编号，免得悄悄换掉别的那份。
func documentNames(for paths: [String], listed: [ProjectDocument]) -> [(name: String, path: String)] {
    var taken = Set(listed.map(\.name)), files = Set(listed.map(\.file)), made: [(String, String)] = []
    for path in paths where files.insert(path).inserted {
        let url = URL(fileURLWithPath: path), limit = 60
        let stem = url.deletingPathExtension().lastPathComponent, folder = url.deletingLastPathComponent().lastPathComponent
        let numbered = (2...).lazy.map { "\(stem.prefix(limit - 5)) \($0)" }
        let name = [String(stem.prefix(limit)), String("\(stem) (\(folder))".prefix(limit))].first { !taken.contains($0) }
            ?? numbered.first { !taken.contains($0) }!
        taken.insert(name)
        made.append((name, path))
    }
    return made
}

@MainActor final class PlainWrites: ObservableObject {
    typealias Write = @Sendable (OfficeWrites, String) -> WriteOutcome
    @Published private(set) var busy = false
    @Published private(set) var error: String?
    @Published private(set) var notice: String?

    func say(_ line: String) { (error, notice) = (nil, line) }
    func fail(_ line: String) { (error, notice) = (line, nil) }

    func send(_ desk: DeskModel, _ write: @escaping Write) { send(desk, [write]) }

    /// 一份一份地写，停在第一份没成的；写完重读名单，成了的自己就会出现。
    func send(_ desk: DeskModel, _ writes: [Write]) {
        guard !busy else { return }
        busy = true
        (error, notice) = (nil, nil)
        let office = desk.writes
        Task {
            for (done, write) in writes.enumerated() {
                let result = await Task.detached { write(office, UUID().uuidString) }.value
                let skipped = writes.count > 1 ? tr("已添加 \(done) 份，其余未添加。", "\(done) added, the rest not. ") : ""
                switch result {
                case .done: continue
                case .refused(_, let message, _, _), .notConnected(let message): fail(skipped + message)
                case .unknown(let message): fail(skipped + message + tr("；请先看改成了没有，再重试。", "; check whether it went through before you try again."))
                }
                break
            }
            await desk.refresh()
            busy = false
        }
    }
}
