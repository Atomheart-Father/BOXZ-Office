import SwiftUI
import AppKit
import OfficeClient

/// 一个读口的显示状态。"还没读"和"读了是零"是两件事，所以单独有 `.loading`。
enum Panel<T: Sendable>: Sendable {
    case loading
    case done(Outcome<T>)

    var value: T? { if case .done(.ok(let v)) = self { return v }; return nil }

    /// 成功就按 `ok` 写；没成就写一个词（读取中 / 被拒绝 / 未知 / 未连接）——全站"读不到不画成 0"的唯一出口。
    func text(_ ok: (T) -> String) -> String {
        switch self {
        case .loading: tr("读取中", "Loading")
        case .done(.ok(let v)): ok(v)
        case .done(.refused): tr("被拒绝", "Refused")
        case .done(.unknown): tr("未知", "Unknown")
        case .done(.notConnected): tr("未连接", "Not connected")
        }
    }
    /// 读口没成时的那个词；成功 = nil。`—` 只留给"读到了，没有"。
    var fact: String? { value == nil ? text { _ in "" } : nil }
}

// MARK: - 基础件（直角、1px 线、无阴影；状态永远配文字）

struct Rule: View {
    var color: Color = Theme.rule
    var body: some View { Rectangle().fill(color).frame(height: Theme.Line.hair) }
}

/// 11×11 方块：实心 = 有 / 空心 = 无 / 虚线空心 = 未知。
struct Square: View {
    var filled = true
    var dashed = false
    var tone: Color? = nil
    var body: some View {
        let color = tone ?? Theme.ink
        Rectangle().fill(filled ? color : .clear)
            .overlay(Rectangle().strokeBorder(color, style: StrokeStyle(lineWidth: Theme.Line.outline, dash: dashed ? [2, 2] : [])))
            .frame(width: Theme.marker, height: Theme.marker)
    }
}

/// 状态灯：老板 = 圆；未知 = 虚线空心（后端没有这个事实，不画成"空闲"或"离线"）。
struct Lamp: View {
    enum Kind { case human, unknown }
    var kind: Kind = .unknown
    var body: some View {
        switch kind {
        case .human: Circle().fill(Theme.ink).frame(width: Theme.marker, height: Theme.marker)
        case .unknown: Square(filled: false, dashed: true, tone: Theme.ink3)
        }
    }
}

/// 方角小标签（设计稿 .chip）：描边 / 红底（有信在等你）。
struct Chip: View {
    enum Style { case plain, mid, red, dashed }
    let text: String
    var style: Style = .plain
    var body: some View {
        Text(text).font(Theme.Font.badge).tracking(Theme.Track.badge)
            .padding(.horizontal, 7).padding(.vertical, 1)
            .foregroundStyle(fg)
            .background(style == .red ? Theme.red : .clear, ignoresSafeAreaEdges: [])
            .overlay(Rectangle().strokeBorder(border, style: StrokeStyle(lineWidth: Theme.Line.hair, dash: style == .dashed ? [3, 2] : [])))
            .fixedSize()
    }
    private var fg: Color {
        switch style { case .red: Theme.onRed; case .mid: Theme.ink; default: Theme.ink2 }
    }
    private var border: Color {
        switch style { case .red: .clear; case .mid: Theme.ink3; case .dashed: Theme.wire; default: Theme.rule }
    }
}

/// 计数块：红 = 有人在等你；描边 = 中性计数。
struct CountBlock: View {
    let n: Int
    var lowerBound = false          // 没读全：真数只会更大
    var body: some View {
        Text(bounded(n, atLeast: lowerBound)).font(Theme.Font.count)
            .foregroundStyle(n > 0 ? Theme.onRed : Theme.ink)
            .padding(.horizontal, 6).frame(minWidth: 24).frame(height: 24)
            .background(n > 0 ? Theme.red : .clear, ignoresSafeAreaEdges: [])
            .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: n > 0 ? 0 : Theme.Line.hair))
    }
}

/// 信到了叫不醒这个会话时，说明为什么。
struct MailNote: View {
    let binding: HostBinding
    var body: some View {
        if binding.checksOwnMail {
            Text(tr("自己收信", "Checks its own mail")).font(Theme.Font.small).foregroundStyle(Theme.ink3)
                .help(tr("邮局叫不醒它，它自己等信。信一直没收，就跟它说一声。", "Office cannot wake it, so it waits for its own mail. If a letter stays unread, ask it to check."))
        } else if binding.paused || binding.quotaBlocked {
            Text(binding.paused ? tr("已暂停收信", "Mail paused") : tr("已暂停收信（额度用完）", "Mail paused (out of quota)"))
                .font(Theme.Font.small).foregroundStyle(Theme.ink2)
        }
    }
}

func pendingDeliveryText(_ count: Int?) -> String {
    count.map { tr("待投递 \($0)", "Pending delivery: \($0)") }
        ?? tr("待投递 未知", "Pending delivery: unknown")
}

func deliveryText(_ count: Int?, inFlight: Int?, unresolved: UnresolvedDelivery?) -> String {
    let pending = count.map { tr("待自动投递 \($0)", "Queued for delivery: \($0)") } ?? tr("待自动投递 未知", "Queued for delivery: unknown")
    let handoff = inFlight.map { tr(" · 交接中 \($0)", " · In handoff: \($0)") } ?? tr(" · 交接中 未知", " · In handoff: unknown")
    guard let unresolved else { return pending + handoff + tr(" · 未决 未知", " · Unresolved: unknown") }
    guard unresolved.count > 0 else { return pending + handoff + tr(" · 未决 0", " · Unresolved: 0") }
    let refs = unresolved.letters.joined(separator: ", ") + (unresolved.hasMore ? " …" : "")
    return pending + handoff + tr(" · 未决 \(unresolved.count)（\(refs)）", " · Unresolved: \(unresolved.count) (\(refs))")
}

/// 读口非成功时的整块显示：拒绝带后端那句话，未知/未连接各说各的。成功才走 `content`。
struct PanelBody<T: Sendable, Content: View>: View {
    let panel: Panel<T>
    @ViewBuilder let content: (T) -> Content
    var body: some View {
        switch panel {
        case .loading: Text(tr("读取中", "Loading")).font(Theme.Font.body).foregroundStyle(Theme.ink3)
        case .done(.ok(let v)): content(v)
        case .done(.refused(let code, let message, _)): Text("\(code)  \(message)").font(Theme.Font.body).foregroundStyle(Theme.bad)
        case .done(.unknown(let d)): Text(tr("未知  \(d)", "Unknown  \(d)")).font(Theme.Font.body).foregroundStyle(Theme.ink2)
        case .done(.notConnected(let d)): Text(tr("未连接", "Not connected")).font(Theme.Font.body).foregroundStyle(Theme.ink2).help(d)
        }
    }
}

/// 方框按钮（设计稿 .close-x / .btn）：44 高、1px ink 描边，悬停反色。
struct BoxButton: View {
    let title: String
    var primary = false
    var disabled = false
    /// 放在一行里的，和旁边的开关一样高。
    var small = false
    let action: () -> Void
    @State private var hover = false
    var body: some View {
        let hover = hover && !disabled
        Button(action: action) {
            Text(title).font(small ? Theme.Font.small.weight(.bold) : Theme.Font.button).padding(.horizontal, small ? 14 : 16)
                .frame(minWidth: 44, minHeight: small ? 30 : Theme.control)
                .foregroundStyle(primary || hover ? Theme.paper : Theme.ink)
                .background(primary || hover ? Theme.ink : .clear, ignoresSafeAreaEdges: [])
                .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair))
        }
        .buttonStyle(.plain).onHover { self.hover = $0 }.disabled(disabled).opacity(disabled ? 0.45 : 1).focusRing()
    }
}

/// 几选一：连在一起的小方框，选中的填实。
struct BoxSegments<Value: Hashable>: View {
    let title: String
    @Binding var selection: Value
    let options: [(value: Value, title: String)]
    @Environment(\.isEnabled) private var enabled
    @State private var hovered: Value?

    var body: some View {
        HStack(spacing: -Theme.Line.hair) {
            ForEach(options, id: \.value) { option in
                let on = option.value == selection, hover = enabled && hovered == option.value
                Button { selection = option.value } label: {
                    Text(option.title).font(Theme.Font.small.weight(.bold)).lineLimit(1).padding(.horizontal, 14).frame(minHeight: 30)
                        .foregroundStyle(on || hover ? Theme.ink : Theme.ink2)
                        .background(on ? Theme.sheet : hover ? Theme.paper2 : .clear, ignoresSafeAreaEdges: [])
                        .overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair))
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain).focusRing().onHover { inside in
                    if inside { hovered = option.value } else if hovered == option.value { hovered = nil }
                }
                .accessibilityAddTraits(on ? .isSelected : [])
            }
        }
        .fixedSize().opacity(enabled ? 1 : 0.45)
        .accessibilityElement(children: .contain).accessibilityLabel(title)
    }
}

struct SearchField: View {
    let prompt: String
    @Binding var text: String
    var width: CGFloat = 250
    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "magnifyingglass").font(.system(size: 11, weight: .bold)).foregroundStyle(Theme.ink3)
            TextField(prompt, text: $text).textFieldStyle(.plain).font(Theme.Font.f14).onExitCommand { text = "" }
            if !text.isEmpty {
                Button { text = "" } label: { Image(systemName: "xmark").font(.system(size: 10, weight: .bold)).contentShape(Rectangle()) }
                    .buttonStyle(.plain).foregroundStyle(Theme.ink2).focusRing().help(tr("清除", "Clear")).accessibilityLabel(tr("清除", "Clear"))
            }
        }
        .padding(.horizontal, 10).frame(minWidth: 150, idealWidth: width, maxWidth: width).frame(height: 30)
        .overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair))
    }
}

struct WorkRefButton: View {
    let ref: String
    let project: String
    let action: () -> Void

    var body: some View {
        BoxButton(title: Self.short(ref, in: project), action: action).accessibilityLabel(ref)
    }

    /// 同一个项目里只写 W12；别的项目的写全。
    static func short(_ ref: String, in project: String) -> String {
        ref.hasPrefix(project + "/") ? String(ref.dropFirst(project.count + 1)) : ref
    }
}

/// 统计块：34px 数字 + 13px ink-3 说明；读不到时数字位置是文字"未知"，不画成 0。
struct Stat: View {
    let value: String
    let label: String
    var tone: Tone? = nil
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(value).font(Theme.Font.stat).tracking(Theme.Track.stat).foregroundStyle(value == "0" ? Theme.ink3 : Theme.ink)
            HStack(spacing: 6) {
                if let tone { StateSquare(tone: tone) }
                Text(label).font(Theme.Font.small).foregroundStyle(Theme.ink2)
            }
        }
        .fixedSize()
    }
}

/// Work 状态标记：和图上同一套颜色和方块。
struct WorkMark: View {
    let tone: Tone
    init(_ row: WorkRow) { tone = row.tone(mine: row.reviewer == "boss") }
    var body: some View { StateSquare(tone: tone).frame(width: 15, height: 17, alignment: .leading) }
}

// MARK: - 页面外壳（五页共用）

/// 纵向滚动 + 统一边距 + 最大宽度。
struct PageScaffold<Content: View>: View {
    var maxWidth = Theme.maxContent
    @ViewBuilder let content: Content
    var body: some View {
        ScrollViewReader { scroll in
            ScrollView(.vertical, showsIndicators: false) {
                VStack(alignment: .leading, spacing: 0) { content }
                    .padding(.horizontal, Theme.pad).padding(.top, Theme.blockTop).padding(.bottom, Theme.blockBottom)
                    .frame(maxWidth: maxWidth, alignment: .leading)
                    .frame(maxWidth: .infinity)
            }
            .environment(\.foldScroll, scroll)
        }
    }
}

extension View {
    /// 列表的表头：往下滑时留在顶栏下面，不透出后面的行。线压在第一行的上沿，不叠成两条。
    func tableHead() -> some View {
        background(Theme.paper, ignoresSafeAreaEdges: [])
            .overlay(alignment: .bottom) { Rule(color: Theme.ink).offset(y: Theme.Line.hair) }
    }
}

/// 页标题行：大标题 + （夹具数据时）"模拟数据"标 + 右侧统计。
struct PageTitle<Stats: View>: View {
    let title: String
    @ViewBuilder let stats: Stats
    var body: some View {
        HStack(alignment: .bottom) {
            Text(title).font(Theme.Font.viewTitle).tracking(Theme.Track.viewTitle).padding(.vertical, -6)
            Spacer()
            stats.padding(.bottom, 4)
        }
        .pageHead()
    }
}

/// 页脚："读取于 hh:mm:ss"；前面可带"这一页的读口没成"的一个词。
struct ReadAt: View {
    @ObservedObject var desk: DeskModel
    var what: String? = nil
    var fact: String? = nil
    var body: some View {
        HStack(spacing: 12) {
            if let fact { Text(what ?? ""); Text(fact) }
            if let t = desk.refreshedAt { Text(tr("更新于 ", "Updated ") + t.formatted(date: .omitted, time: .standard)) }
        }
        .font(Theme.Font.small).foregroundStyle(Theme.ink3)
    }
}

/// 键盘焦点环（DESIGN_SYSTEM §3）：2px ink，外偏 2。系统默认的蓝色焦点环关掉，自己画。
/// 键盘焦点环只在用户真的用键盘（Tab / 方向键等）之后才画；鼠标点击或刚启动时的默认焦点不画。
@MainActor final class KeyNav: ObservableObject {
    static let shared = KeyNav()
    @Published var keyboard = false
    private init() {
        NSEvent.addLocalMonitorForEvents(matching: [.keyDown, .leftMouseDown, .rightMouseDown]) { [weak self] e in
            let kb = e.type == .keyDown
            MainActor.assumeIsolated { if self?.keyboard != kb { self?.keyboard = kb } }
            return e
        }
    }
}

struct FocusRing: ViewModifier {
    @FocusState private var focused: Bool
    @ObservedObject private var nav = KeyNav.shared
    func body(content: Content) -> some View {
        content.focusable().focusEffectDisabled().focused($focused)
            .overlay { if focused && nav.keyboard { Rectangle().strokeBorder(Theme.ink, lineWidth: 2).padding(-4).allowsHitTesting(false) } }
    }
}
extension View { func focusRing() -> some View { modifier(FocusRing()) } }

/// 人的名字（M4）：标题 = 岗位名 / "项目经理" / "个人身份"，次级行 = 固定缩写 id；`full` 时（抽屉）再给完整 id，可选中复制。
struct PersonName: View {
    let id: String
    let holders: [String: [String]]
    var context: PersonLabel.Context = .person
    var full = false
    var body: some View {
        let l = PersonLabel.resolve(id, holders: holders, context: context)
        VStack(alignment: .leading, spacing: 2) {
            Text(l.title).font(Theme.Font.bodyBold).lineLimit(2)
            if let s = l.shortID, !full { Text(s).font(Theme.Font.mono).foregroundStyle(Theme.ink3).lineLimit(1) }   // 次级行，固定缩写，不被系统截断
            if full, let f = l.fullID { Text(f).font(Theme.Font.mono).foregroundStyle(Theme.ink3).textSelection(.enabled) }
        }
    }
}
