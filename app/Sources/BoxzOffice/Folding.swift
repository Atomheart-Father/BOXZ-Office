import SwiftUI
import OfficeClient

// 全 App 的展开和收起是同一套：收着时点哪里都能展开。展开后，名单的标题一直留在可见区域的上沿，点它收起；
// 长正文的脚下有“收起”，读到哪里都点得到。正文只用来读、选和复制，点它不会收起。

/// 打开的内容脚下的“收起”。内容比窗口长时贴在可见区域的下沿，读到哪里都点得到。外层要标上 `opened(as:)`。
struct CloseBar: View {
    let top: UUID
    var paper = Theme.paper
    let close: () -> Void
    @Environment(\.foldScroll) private var scroll
    @State private var floating = false
    @State private var startHidden = false
    private static let height: CGFloat = 40

    var body: some View {
        LineButton(tr("收起", "Show less")) {
            // 开头已经滚出去了，先回到开头再收：先收的话，滚动位置会落在变短的内容外面，懒加载的列表就空了。
            guard startHidden, let scroll else { return close() }
            scroll.scrollTo(top, anchor: .top)
            DispatchQueue.main.async(execute: close)
        }
        .font(Theme.Font.meta)
        .frame(maxWidth: .infinity, minHeight: Self.height, maxHeight: Self.height, alignment: .leading)
        .padding(.horizontal, Theme.drawerPadLeading)
        .background(paper, ignoresSafeAreaEdges: [])
        .overlay(alignment: .top) { if floating { Rule() } }
        .padding(.horizontal, -Theme.drawerPadLeading)
        .visualEffect { bar, place in bar.offset(y: Self.lift(place)) }
        .onGeometryChange(for: Bool.self) { Self.lift($0) < 0 } action: { floating = $0 }
        .onGeometryChange(for: Bool.self) { -$0.frame(in: .named(openedSpace)).minY < ($0.bounds(of: .scrollView)?.minY ?? -.infinity) } action: { startHidden = $0 }
    }

    /// 往上提多少，正好贴住可见区域的下沿。内容刚露头时不提，免得盖住开头。
    nonisolated private static func lift(_ place: GeometryProxy) -> CGFloat {
        guard let visible = place.bounds(of: .scrollView) else { return 0 }
        return lift(fromStart: place.frame(in: .named(openedSpace)).minY, toVisibleEnd: visible.maxY - place.size.height)
    }
    nonisolated static func lift(fromStart: CGFloat, toVisibleEnd: CGFloat) -> CGFloat { max(-max(0, fromStart - 120), min(0, toVisibleEnd)) }
}

private let openedSpace = "opened"

extension View {
    /// 一段能打开的内容，从标题到“收起”。
    func opened(as top: UUID) -> some View { coordinateSpace(.named(openedSpace)).id(top) }
}

private struct FoldScroll: EnvironmentKey { static let defaultValue: ScrollViewProxy? = nil }
extension EnvironmentValues {
    var foldScroll: ScrollViewProxy? { get { self[FoldScroll.self] } set { self[FoldScroll.self] = newValue } }
}

/// 一段长文字：长的先露开头几行，点开看全。只差两三行就不折。
struct FoldingText: View {
    let text: String
    @State private var folds = false
    @State private var open = false
    @State private var top = UUID()

    var body: some View {
        let folded = folds && !open
        VStack(alignment: .leading, spacing: 0) {
            ProseText(text: text, folded: folded, click: folded ? { open = true } : nil).frame(maxWidth: .infinity, alignment: .leading)
            if folded { LineButton(tr("展开全文", "Show full text")) { open = true }.font(Theme.Font.meta).padding(.top, 10) }
            if folds, open { CloseBar(top: top) { open = false } }
        }
        .opened(as: top)
        .onChange(of: text, initial: true) { folds = Self.folds(text) }
    }

    @MainActor static func folds(_ text: String, width: CGFloat = Theme.drawerContent) -> Bool {
        let view = ProseText.textView(), container = view.textContainer!
        view.textStorage?.setAttributedString(ProseMarkup.attributed(text))
        return ProseText.height(container, width: width) - ProseText.foldedHeight(container) > 72
    }
}

/// 一组能收起的名单。往下滑时标题留在可见区域的上沿，滑到哪里都能收；收起后标题还在原处，下面的往上接。
struct FoldGroup<Head: View, Rows: View>: View {
    let open: Bool
    /// 上面还留着表头的，停在表头下面。
    var under: CGFloat = 0
    var paper = Theme.paper
    /// 标题自己已经有底线的传 false，不然留在上沿时补一条，和滑过去的内容分开。
    var ruled = true
    let toggle: () -> Void
    /// 标题自己画，点它时调给它的动作。
    @ViewBuilder let head: (@escaping () -> Void) -> Head
    @ViewBuilder let rows: Rows
    @Environment(\.foldScroll) private var scroll
    @State private var top = UUID()
    @State private var startHidden = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            head(fold).background(paper, ignoresSafeAreaEdges: [])
                .overlay(alignment: .bottom) { if ruled, open, startHidden { Rule() } }
                .staysInView(under: under).zIndex(1)
            if open { rows }
        }
        .background(alignment: .top) { Color.clear.frame(height: 1).alignmentGuide(.top) { _ in under }.id(top) }
        .coordinateSpace(.named(openedSpace))
        .onGeometryChange(for: Bool.self) { ($0.bounds(of: .scrollView)?.minY ?? 0) + under > 0.5 } action: { startHidden = $0 }
    }

    /// 和 `CloseBar` 一样：开头已经滚出去了，先回到开头再收。
    private func fold() {
        guard open, startHidden, let scroll else { return toggle() }
        scroll.scrollTo(top, anchor: .top)
        DispatchQueue.main.async(execute: toggle)
    }
}

enum Stay {
    /// 标题往下挪多少：滑过去多少就挪多少，最多到这一段的末尾，跟着最后一行一起走。
    nonisolated static func offset(hidden: CGFloat, left: CGFloat) -> CGFloat { min(max(0, hidden), max(0, left)) }
}

extension View {
    /// 滑过去时留在可见区域的上沿，到这一段的末尾为止。这一段要标上 `opened(as:)` 或在 `FoldGroup` 里。
    func staysInView(under: CGFloat = 0) -> some View {
        visualEffect { head, place in
            let visible = place.bounds(of: .scrollView)?.minY ?? 0, end = place.bounds(of: .named(openedSpace))?.maxY ?? 0
            return head.offset(y: Stay.offset(hidden: visible + under, left: end - place.size.height))
        }
    }
}

/// 一段能收起的名单的标题：箭头和标题整行都能点。
struct FoldRow<Label: View>: View {
    let open: Bool
    let toggle: () -> Void
    @ViewBuilder let label: Label
    static var indent: CGFloat { 22 }
    var body: some View {
        Button(action: toggle) {
            HStack(spacing: 10) {
                Image(systemName: open ? "chevron.down" : "chevron.right").font(.system(size: 10, weight: .bold)).frame(width: 12)
                label
            }
            .frame(minHeight: 32).contentShape(Rectangle())
        }
        .buttonStyle(.plain).focusRing().accessibilityValue(open ? tr("已展开", "Expanded") : tr("已收起", "Collapsed"))
    }
}

struct OfficeDisclosure: DisclosureGroupStyle {
    func makeBody(configuration: Configuration) -> some View {
        FoldGroup(open: configuration.isExpanded) { configuration.isExpanded.toggle() } head: { fold in
            FoldRow(open: configuration.isExpanded, toggle: fold) { configuration.label; Spacer(minLength: 0) }
        } rows: { configuration.content.padding(.top, 4) }
    }
}
