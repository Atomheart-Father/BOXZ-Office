import SwiftUI
import AppKit

/// 弹出菜单的一行；`checked` 有值时带勾。
struct MenuRow {
    let title: String
    var checked: Bool?
    var danger = false
    var disabled = false
    /// 鼠标停在这一行上显示。
    var help = ""
    let action: () -> Void
}

/// 点开一张直角纸面菜单。系统菜单改不了字体、圆角和底色，所以自己画；↑↓ 回车 Esc 和打字查找照常可用。
struct BoxMenu<Trigger: View>: View {
    let title: String                            // 读屏念的名字
    let rows: () -> [MenuRow]                    // 点开时才算
    @ViewBuilder let trigger: (_ active: Bool) -> Trigger
    @StateObject private var popup = MenuPopup()
    @State private var hover = false
    @Environment(\.isEnabled) private var enabled

    var body: some View {
        Button { popup.toggle(rows()) } label: { trigger(enabled && (hover || popup.isOpen)).contentShape(Rectangle()) }
            .buttonStyle(.plain).onHover { hover = $0 }.opacity(enabled ? 1 : 0.45)
            .background(MenuAnchor(popup: popup)).focusRing()
            .accessibilityLabel(title)
    }
}

/// 单选：方框里写当前值，点开选别的。
struct BoxPicker<Value: Hashable>: View {
    let title: String
    @Binding var selection: Value
    let options: [(value: Value, title: String)]

    var body: some View {
        let current = options.first { $0.value == selection }?.title ?? ""
        BoxMenu(title: title + " " + current, rows: { options.map { option in
            MenuRow(title: option.title, checked: option.value == selection) { selection = option.value }
        } }) { active in
            HStack(spacing: 10) {
                Text(current).font(Theme.Font.small).lineLimit(1).truncationMode(.middle)
                Image(systemName: "chevron.down").font(.system(size: 9, weight: .bold))
            }
            .padding(.horizontal, 12).frame(minHeight: 32)
            .foregroundStyle(active ? Theme.paper : Theme.ink)
            .background(active ? Theme.ink : .clear, ignoresSafeAreaEdges: [])
            .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair))
        }
        .fixedSize(horizontal: false, vertical: true)
    }
}

// MARK: - 菜单窗口

@MainActor final class MenuFocus: ObservableObject {
    let rows: [MenuRow]
    @Published var index: Int?
    private var typed = "", typedAt = Date.distantPast
    init(_ rows: [MenuRow]) { self.rows = rows; index = rows.firstIndex { $0.checked == true } }

    /// 往下 / 往上找下一个能选的行，到头绕回去。
    func move(_ step: Int) {
        guard rows.contains(where: { !$0.disabled }) else { return }
        var next = index ?? (step > 0 ? -1 : rows.count)
        repeat { next = (next + step + rows.count) % rows.count } while rows[next].disabled
        index = next
    }

    /// 打几个字，跳到有哪个词以它开头的第一行；停一秒再打就重新找。和系统菜单一样。
    func find(_ text: String, at now: Date = .now) {
        typed = now.timeIntervalSince(typedAt) < 1 ? typed + text : text
        typedAt = now
        let word = "(?<![\\p{L}\\p{N}])" + NSRegularExpression.escapedPattern(for: typed)
        let hit = rows.firstIndex { !$0.disabled && $0.title.range(of: word, options: [.regularExpression, .caseInsensitive]) != nil }
        if let hit { index = hit }
    }
}

struct MenuList: View {
    static let rowHeight: CGFloat = 34, maxHeight: CGFloat = 357, maxWidth: CGFloat = 420
    @ObservedObject var focus: MenuFocus
    let choose: (MenuRow) -> Void

    var body: some View {
        let checks = focus.rows.contains { $0.checked != nil }
        ScrollViewReader { scroll in
            ScrollView(.vertical) {
                VStack(spacing: 0) {
                    ForEach(focus.rows.indices, id: \.self) { i in row(focus.rows[i], i, checks: checks).id(i) }
                }
            }
            .scrollIndicators(.never)          // 一直显示的滚动条会占掉宽度，把名字挤成省略号；露出的半行已经说明还能往下滚
            .onAppear { if let i = focus.index { scroll.scrollTo(i) } }
            .onChange(of: focus.index) { _, i in if let i { scroll.scrollTo(i) } }
        }
        .padding(Theme.Line.hair)
        .background(Theme.paper, ignoresSafeAreaEdges: [])
        .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair).allowsHitTesting(false))
    }

    private func row(_ r: MenuRow, _ i: Int, checks: Bool) -> some View {
        let on = focus.index == i && !r.disabled
        return Button { choose(r) } label: {
            HStack(spacing: 9) {
                if checks { Image(systemName: "checkmark").font(.system(size: 10, weight: .bold)).opacity(r.checked == true ? 1 : 0) }
                Text(r.title).font(Theme.Font.f14).lineLimit(1).truncationMode(.middle)
            }
            .padding(.horizontal, 13).frame(maxWidth: .infinity, minHeight: Self.rowHeight, maxHeight: Self.rowHeight, alignment: .leading)
            .foregroundStyle(on ? Theme.paper : r.danger ? Theme.bad : Theme.ink)
            .background(on ? (r.danger ? Theme.bad : Theme.ink) : .clear, ignoresSafeAreaEdges: [])
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusEffectDisabled().disabled(r.disabled).opacity(r.disabled ? 0.45 : 1).help(r.help)
        .onHover { inside in if inside { focus.index = i } else if focus.index == i { focus.index = nil } }
        .accessibilityAddTraits(r.checked == true ? .isSelected : [])
    }

    /// 内容要多大：宽按最长一行，高最多十行半，露半行表示还能往下滚。
    @MainActor static func size(_ rows: [MenuRow], atLeast width: CGFloat) -> CGSize {
        let checks = rows.contains { $0.checked != nil }
        let text = rows.map { NSHostingView(rootView: Text($0.title).font(Theme.Font.f14).fixedSize()).fittingSize.width }.max() ?? 0
        return CGSize(width: ceil(min(max(text + 30 + (checks ? 24 : 0), width, 120), maxWidth)),
                      height: min(CGFloat(rows.count) * rowHeight, maxHeight) + 2 * Theme.Line.hair)
    }
}

private final class MenuPanel: NSPanel {
    var key: ((NSEvent) -> Bool)?
    override var canBecomeKey: Bool { true }
    override func keyDown(with event: NSEvent) { if key?(event) != true { super.keyDown(with: event) } }
}

@MainActor final class MenuPopup: NSObject, ObservableObject, NSWindowDelegate {
    @Published private(set) var isOpen = false
    weak var anchor: NSView?
    private var panel: MenuPanel?
    private var scrollMonitor: Any?
    /// 点触发键关掉菜单的那次点击，不再把它打开。
    private var closedByTrigger = Date.distantPast

    func toggle(_ rows: [MenuRow]) {
        if panel != nil { return close() }
        guard !rows.isEmpty, Date().timeIntervalSince(closedByTrigger) > 0.5, let anchor, let parent = anchor.window else { return }
        let focus = MenuFocus(rows)
        let choose: (MenuRow) -> Void = { [weak self] row in self?.close(); row.action() }
        let from = parent.convertToScreen(anchor.convert(anchor.bounds, to: nil))
        let size = MenuList.size(rows, atLeast: from.width)
        let origin = Self.origin(size, from: from, window: parent.frame, screens: NSScreen.screens.map(\.visibleFrame))
        let p = MenuPanel(contentRect: CGRect(origin: origin, size: size),
                          styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        p.hasShadow = false
        p.isReleasedWhenClosed = false
        p.appearance = parent.effectiveAppearance
        p.contentView = NSHostingView(rootView: MenuList(focus: focus, choose: choose))
        p.key = { [weak self] event in
            switch event.keyCode {
            case 125: focus.move(1)
            case 126: focus.move(-1)
            case 36, 49, 76: if let i = focus.index, !rows[i].disabled { choose(rows[i]) }
            case 53: self?.close()
            default:
                guard event.modifierFlags.isDisjoint(with: [.command, .control, .function]), let text = event.characters,
                      !text.isEmpty, !text.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains) else { return false }
                focus.find(text)
            }
            return true
        }
        p.delegate = self
        panel = p
        isOpen = true
        parent.addChildWindow(p, ordered: .above)
        p.makeKeyAndOrderFront(nil)
        scrollMonitor = NSEvent.addLocalMonitorForEvents(matching: .scrollWheel) { [weak self, weak p] event in
            MainActor.assumeIsolated { if event.window !== p { self?.close() } }
            return event
        }
    }

    /// 贴着触发键左下；右边出窗口就改贴右边，下面放不下就放上面，始终留在触发键那块屏幕里。
    nonisolated static func origin(_ size: CGSize, from: CGRect, window: CGRect, screens: [CGRect]) -> CGPoint {
        let screen = screens.first { $0.contains(CGPoint(x: from.midX, y: from.midY)) } ?? screens.first ?? window
        let x = from.minX + size.width > min(window.maxX, screen.maxX) - 8 ? from.maxX - size.width : from.minX
        let below = from.minY - 4 - size.height
        let y = below >= screen.minY ? below : from.maxY + 4
        return CGPoint(x: max(screen.minX, min(x, screen.maxX - size.width)), y: max(screen.minY, min(y, screen.maxY - size.height)))
    }

    func windowDidResignKey(_ notification: Notification) {
        if let anchor, let parent = anchor.window,
           parent.convertToScreen(anchor.convert(anchor.bounds, to: nil)).contains(NSEvent.mouseLocation) { closedByTrigger = Date() }
        close()
    }

    func close() {
        guard let p = panel else { return }
        panel = nil
        isOpen = false
        if let scrollMonitor { NSEvent.removeMonitor(scrollMonitor) }
        scrollMonitor = nil
        p.delegate = nil
        let parent = p.parent
        parent?.removeChildWindow(p)
        p.orderOut(nil)
        if NSApp.keyWindow == nil || NSApp.keyWindow === p { parent?.makeKey() }
    }
}

/// 触发键在屏幕上的位置；触发键从界面上消失时，菜单跟着关。
final class MenuAnchorView: NSView {
    let popup: MenuPopup
    init(_ popup: MenuPopup) { self.popup = popup; super.init(frame: .zero); popup.anchor = self }
    required init?(coder: NSCoder) { fatalError() }
    override func viewWillMove(toWindow window: NSWindow?) {
        super.viewWillMove(toWindow: window)
        if window == nil { popup.close() }
    }
}

private struct MenuAnchor: NSViewRepresentable {
    let popup: MenuPopup
    func makeNSView(context: Context) -> MenuAnchorView { MenuAnchorView(popup) }
    func updateNSView(_ view: MenuAnchorView, context: Context) {}
}
