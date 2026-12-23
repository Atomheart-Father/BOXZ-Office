import AppKit
import SwiftUI
import OfficeClient

/// 一个 Skill 或 MCP 的详情：用途、每个工具开没开、用没用过、有几个版本、文件在哪。
struct ResourceDrawer: View {
    @ObservedObject var model: ResourcesModel
    let id: String
    let name: String

    var body: some View {
        PanelBody(panel: model.inventory) { list in
            if let entry = model.entry(id, name: name) { detail(entry, since: list.usedSince) }
            else { Text(tr("该条目已不存在。", "This item is no longer available.")).font(Theme.Font.body).foregroundStyle(Theme.ink2) }
        }
    }

    @ViewBuilder private func detail(_ entry: ResourceEntry, since: Double?) -> some View {
        let item = entry.item
        if let trouble = item.trouble { Text(trouble).font(Theme.Font.f14).foregroundStyle(Theme.bad).padding(.bottom, 10) }
        if let text = item.description { Text(text).font(Theme.Font.f14).textSelection(.enabled).fixedSize(horizontal: false, vertical: true) }
        if model.about == item.groupKey, let line = model.error ?? model.notice {
            Text(line).font(Theme.Font.small).foregroundStyle(model.error != nil ? Theme.bad : Theme.ink2).padding(.top, 12)
        }

        Sec(title: tr("各工具启用状态", "Status by tool"))
        ForEach(item.shownHosts) { host in
            HStack(spacing: 10) {
                HostMark(host: host)
                Text(hostName(host.host)).font(Theme.Font.f14)
                Spacer(minLength: 8)
                if let note = note(host, item) { Text(note).font(Theme.Font.small).foregroundStyle(Theme.ink3).lineLimit(1) }
                ResourceSwitch(item: item, model: model, host: host.host)
            }
            .frame(minHeight: 38)
        }
        HStack {
            Text(tr("全部工具", "All tools")).font(Theme.Font.f14Bold)
            Spacer(minLength: 8)
            ResourceSwitch(item: item, model: model)
        }
        .frame(minHeight: 44).overlay(alignment: .top) { Rule() }.padding(.top, 4)
        if item.kind == "skill" {
            Sec(title: tr("使用情况", "Usage"))
            KV(k: tr("最近使用", "Last used"), v: item.used.map { lastOpened($0.at) + ($0.host.map { " · " + hostName($0) } ?? "") } ?? tr("暂无记录", "No record"))
            if let since {
                let from = Date(timeIntervalSince1970: since).formatted(.iso8601.year().month().day()), count = item.used?.count ?? 0
                KV(k: tr("累计使用", "Total uses"), v: tr("\(count) 次（自 \(from) 起）", "\(count) (since \(from))"))
            }
            if let length = item.description?.count {
                KV(k: tr("描述长度", "Description"), v: tr("\(length) 个字符", "\(length) characters"))
            }
        }

        if entry.versions.count > 1 {
            Sec(title: tr("版本", "Versions"), note: "\(entry.versions.count)")
            ForEach(entry.versions) { version in
                HStack(spacing: 10) {
                    Text(label(version)).font(Theme.Font.f14).lineLimit(2).textSelection(.enabled)
                    Spacer(minLength: 8)
                    if version.id == item.id && item.spread != .off { Text(tr("当前版本", "Current")).font(Theme.Font.small).foregroundStyle(Theme.ink3) }
                    else if version.managedControl?.enabled == false, version.action(on: true) != nil {
                        BoxSegments(title: label(version), selection: Binding<Int>(get: { 0 }, set: { _ in model.set(version, on: true) }),
                                    options: [(1, tr("切换", "Switch"))]).disabled(model.busy)
                    }
                }
                .frame(minHeight: 40)
            }
        }

        let paths = ((item.sources ?? []) + (item.versions ?? []).flatMap { $0.sources ?? [] }
                        + item.hosts.filter { item.kind == "mcp" ? $0.enabled == true || $0.managedMatch == true : $0.enabled != nil }.map(\.source))
            .map { $0.hasSuffix("/SKILL.md") ? String($0.dropLast(9)) : $0 }
        let files = Set(paths).filter { !$0.isEmpty }.sorted()
        if !files.isEmpty {
            Sec(title: item.kind == "mcp" ? tr("配置位置", "Configured in") : tr("文件位置", "Location"))
            ForEach(files, id: \.self) { path in
                HStack(spacing: 10) {
                    Text((path as NSString).abbreviatingWithTildeInPath).font(Theme.Font.small).foregroundStyle(Theme.ink2)
                        .lineLimit(1).truncationMode(.middle).textSelection(.enabled).help(path)
                    Spacer(minLength: 8)
                    LineButton(tr("在访达中显示", "Show in Finder")) { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
                        .font(Theme.Font.small)
                }
                .frame(minHeight: 28)
            }
        }
    }

    /// 不能在这里开关的，原来放开关的位置写原因。
    private func note(_ host: NativeResourceHost, _ item: NativeResource) -> String? {
        if let code = host.reason, !code.isEmpty { return reason(code) }
        if host.enabled == nil { return hostWord(host) }
        guard item.kind == "skill", item.action(on: true, host: host.host) == nil else { return nil }
        if item.action(on: true) == nil { return tr("工具内置", "Built in") }
        return host.host == "dsh" && item.hosts.contains(where: \.canToggle) ? tr("不支持单独开关", "No individual switch") : nil
    }

    private func reason(_ code: String) -> String {
        switch code {
        case "unsupported": tr("不支持", "Not supported")
        case "global_only": tr("仅支持全局开关", "Global only")
        case "config_mismatch": tr("与邮局登记不同", "Differs from Office")
        case "external manager state unverified": tr("状态未知", "Unknown")
        default: code
        }
    }

    /// 同名不同份：写清来自哪个项目或哪个目录，再带内容指纹。
    private func label(_ item: NativeResource) -> String {
        let own = item.versions?.first { $0.id == item.id }
        let folder = item.sourceWorkspace.map { URL(fileURLWithPath: $0).lastPathComponent }
            ?? own?.sources?.first.map {
                $0.contains("/shared-resources/skill-versions/") ? tr("邮局保留", "Kept by Office") :
                (URL(fileURLWithPath: $0).deletingLastPathComponent().path as NSString).abbreviatingWithTildeInPath
            }
        return [folder, (own?.contentSha ?? item.id).prefix(8).description].compactMap { $0 }.joined(separator: "  ")
    }
}
