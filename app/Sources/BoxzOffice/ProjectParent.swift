import SwiftUI
import OfficeClient

/// 项目详情里的“上级项目”：在谁下面，换一个，或放到最外层。只有一个项目时没得选，不显示。
struct ProjectParent: View {
    @ObservedObject var desk: DeskModel
    let project: ProjectDetail
    @StateObject private var model = PlainWrites()

    var body: some View {
        let all = desk.projects.value ?? [], below = Set(all.tree(project.ref).map(\.ref))
        let rows = all.filter { !below.contains($0.ref) }
        if !rows.isEmpty {
            let parent = all.project(project.parentRef)
            Labelled(label: tr("上级项目", "Parent project")) {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 12) {
                        Text(parent?.displayName ?? tr("无", "None")).font(Theme.Font.f14)
                        BoxMenu(title: tr("修改上级项目", "Change the parent project"), rows: {
                            (parent == nil ? [] : [MenuRow(title: tr("放到最外层", "Move to the top level")) { move(nil) }])
                                + rows.map { to in MenuRow(title: desk.projectPath(to.ref), checked: to.ref == parent?.ref) { if to.ref != parent?.ref { move(to) } } }
                        }) { _ in Text(tr("修改", "Change")).font(Theme.Font.small).underline().foregroundStyle(Theme.ink2) }.fixedSize()
                    }
                    if let line = model.error ?? model.notice {
                        Text(line).font(Theme.Font.small).foregroundStyle(model.error != nil ? Theme.bad : Theme.ink2).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                    }
                }
            }
            .disabled(model.busy)
        }
    }

    private func move(_ to: ProjectDetail?) {
        let name = project.displayName, ref = project.ref, target = to?.ref
        desk.confirmation = Confirmation(
            title: to.map { tr("把 \(name) 放到 \($0.displayName) 下面？", "Put \(name) under \($0.displayName)?") } ?? tr("把 \(name) 放到最外层？", "Move \(name) to the top level?"),
            message: to.map { tr("\($0.displayName) 的经理可以查看和管理它；它的经理处理不了的事，先找他们，再找你。已有的 Work 不动。",
                                 "The managers of \($0.displayName) can see and manage it. What its own manager cannot handle goes to them first, then to you. Work already there stays as it is.") }
                ?? tr("原来上级项目的经理不再管它。已有的 Work 不动。", "The managers above no longer manage it. Work already there stays as it is."),
            button: tr("确定", "Move")) { _ in
                model.send(desk) { $0.setParentProject(ref, under: target, reason: tr("从 App 修改上级项目", "Change the parent project from the App"), actKey: $1) }
            }
    }
}
