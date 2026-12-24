import AppKit
import SwiftUI
import OfficeClient

/// 项目详情里的文件夹：在哪，改换、移除、再添一个。
struct ProjectFolders: View {
    @ObservedObject var desk: DeskModel
    let project: String
    let folders: [ProjectFolder]
    @StateObject private var model = ProjectFoldersModel()

    var body: some View {
        Sec(title: tr("项目文件夹", "Project folders"), note: "\(folders.count)")
        VStack(alignment: .leading, spacing: 0) {
            ForEach(folders) { folder in
                HStack(spacing: 12) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text((folder.path as NSString).abbreviatingWithTildeInPath).font(Theme.Font.f14).lineLimit(1).truncationMode(.middle)
                            .textSelection(.enabled).help(folder.ref + "\n" + folder.path)
                        if folder.missing { Text(tr("找不到文件夹", "Folder not found")).font(Theme.Font.small).foregroundStyle(Theme.bad) }
                    }
                    Spacer(minLength: 8)
                    LineButton(tr("修改", "Change")) { change(folder) }
                    if folders.count > 1 { LineButton(tr("移除", "Remove")) { remove(folder) } }
                }
                .font(Theme.Font.small).frame(minHeight: 38)
            }
            LineButton(tr("添加文件夹", "Add folder")) { add() }.font(Theme.Font.small).frame(minHeight: 34)
            if let line = model.error ?? model.notice {
                Text(line).font(Theme.Font.small).foregroundStyle(model.error != nil ? Theme.bad : Theme.ink2)
                    .fixedSize(horizontal: false, vertical: true).textSelection(.enabled).padding(.top, 6)
            }
        }
        .disabled(model.busy)
    }

    private func pick(_ prompt: String) -> String? {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.prompt = prompt
        return panel.runModal() == .OK ? panel.url?.path : nil
    }

    private func change(_ folder: ProjectFolder) {
        guard let path = pick(tr("选择", "Choose")) else { return }
        let write = { set(folder.ref, path, expected: folder.path) }
        guard folder.shared else { return write() }
        desk.confirmation = Confirmation(title: tr("修改共用文件夹？", "Change the shared folder?"),
                                         message: tr("此更改将影响使用该文件夹的所有项目。", "This change affects every project that uses the folder."),
                                         button: tr("继续修改", "Change anyway")) { _ in write() }
    }

    private func remove(_ folder: ProjectFolder) {
        desk.confirmation = Confirmation(title: tr("移除此项目文件夹？", "Remove this project folder?"),
                                         message: folder.path + "\n" + tr("仅从该项目中移除，不影响文件夹及其中的文件。", "It is removed from this project only. The folder and its files are not affected."),
                                         button: tr("移除", "Remove")) { _ in set(folder.ref, "", remove: true) }
    }

    private func add() {
        guard let path = pick(tr("添加", "Add")) else { return }
        // 名字不能含空白（Core 的 check_ref 规则）；默认把文件夹名里的空白换成连字符，弹窗里还能改。
        let name = URL(fileURLWithPath: path).lastPathComponent.split(whereSeparator: \.isWhitespace).joined(separator: "-")
        // 新名字不带 expected_path：撞名由 Core 拒绝，不会悄悄改掉别的项目的文件夹。
        desk.confirmation = Confirmation(title: tr("添加项目文件夹", "Add a project folder"), message: path, button: tr("添加", "Add"),
                                         field: (tr("名称", "Name"), name)) { set($0, path) }
    }

    private func set(_ ref: String, _ path: String, expected: String? = nil, remove: Bool = false) {
        model.set(ref, path: path, expectedPath: expected, remove: remove, project: project, desk: desk)
    }
}

@MainActor final class ProjectFoldersModel: ObservableObject {
    @Published private(set) var busy = false
    @Published private(set) var error: String?
    @Published private(set) var notice: String?
    private var unknown: (ref: String, path: String, expectedPath: String?, project: String?, key: String)?

    func set(_ name: String, path: String, expectedPath: String?, remove: Bool, project: String, desk: DeskModel) {
        let ref = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !busy else { return }
        guard !ref.isEmpty else { error = tr("请填写名称", "Enter a name"); return }
        busy = true
        (error, notice) = (nil, nil)
        let writes = desk.writes
        let key = workspaceActKey(reusing: unknown, ref: ref, path: path, expectedPath: expectedPath, project: project)
        Task {
            let result = await Task.detached {
                writes.setWorkspace(ref: ref, path: path, projectRef: project,
                                    reason: remove ? tr("从 App 移除项目文件夹", "Remove the project folder from the App")
                                        : tr("从 App 选择项目文件夹", "Choose the project folder from the App"),
                                    expectedPath: expectedPath, remove: remove, actKey: key)
            }.value
            unknown = nil
            switch result {
            case .done(let done):
                notice = done.state == "pending" ? tr("申请已提交，等待批准。", "Request submitted; waiting for approval.")
                    : remove ? tr("已移除，文件未受影响。", "Removed. Its files were not affected.")
                    : tr("项目文件夹已更新。", "Project folder updated.")
                await desk.refresh()
            case .refused(_, let message, _, _), .notConnected(let message): error = message
            case .unknown(let message):
                unknown = (ref, path, expectedPath, project, key)
                error = message + tr("；请用相同名称和文件夹重试。", "; retry with the same name and folder.")
            }
            busy = false
        }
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
