import SwiftUI
import OfficeClient

/// Work 到哪了，用整块颜色说。红色只表示“等你处理”。
enum Tone {
    case active, waiting, review, mine, done, planned, cancelled

    var fill: Color {
        switch self {
        case .active: Theme.go
        case .waiting: Theme.wait
        case .mine: Theme.mine
        case .review: Theme.sheet
        case .done: Theme.sheet
        case .planned, .cancelled: Theme.paper
        }
    }
    var border: Color { switch self { case .review: Theme.ink; case .planned: Theme.wire; case .cancelled: Theme.rule; default: .clear } }
    /// 这块底上的字和次要的字。
    var words: Color { self == .mine ? Theme.onMine : Theme.ink }
    var side: Color { self == .mine ? Theme.onMine : Theme.ink2 }
    /// 这块底上的字用哪一套：深底用浅字，浅底用深字。
    func text(_ scheme: ColorScheme) -> ColorScheme {
        switch self {
        case .mine: .dark
        case .active: .dark
        default: scheme
        }
    }
}

private struct OnTone: ViewModifier {
    let tone: Tone
    @Environment(\.colorScheme) private var scheme
    func body(content: Content) -> some View {
        content.foregroundStyle(tone.words).environment(\.colorScheme, tone.text(scheme))
    }
}

extension View {
    /// 一块颜色：字跟着底色走。
    func tile(_ tone: Tone) -> some View {
        modifier(OnTone(tone: tone)).background(tone.fill, ignoresSafeAreaEdges: [])
            .overlay(Rectangle().strokeBorder(tone.border, style: StrokeStyle(lineWidth: Theme.Line.hair, dash: tone == .planned ? [4, 3] : [])).allowsHitTesting(false))
    }
}

/// 单独一个状态标记，放在没有铺颜色的地方。
struct StateSquare: View {
    let tone: Tone
    var body: some View {
        Rectangle().fill(tone == .done ? Theme.wire : tone == .active ? Theme.accentFlat : tone == .waiting ? Theme.wire : tone.fill)
            .overlay(Rectangle().strokeBorder(tone == .planned || tone == .cancelled ? Theme.wire : tone.border, lineWidth: Theme.Line.hair))
            .frame(width: 11, height: 11).accessibilityHidden(true)
    }
}

extension WorkRow {
    @MainActor func tone(mine: Bool) -> Tone {
        if waiting { return .waiting }
        switch shown {
        case .active: return .active
        case .submitted: return mine ? .mine : .review
        case .done: return .done
        case .cancelled: return .cancelled
        default: return .planned
        }
    }
}

extension View {
    /// 左右铺满窗口的一条底色。
    func band(_ color: Color, above: CGFloat = 0) -> some View {
        background { color.padding(.horizontal, -3000).padding(.top, -above).allowsHitTesting(false) }
    }
}

/// 页首：比纸深一层，接着顶栏。
extension View {
    func pageHead(bottom: CGFloat = 26) -> some View { padding(.bottom, bottom).frame(maxWidth: .infinity, alignment: .leading).band(Theme.field, above: 600) }
}
