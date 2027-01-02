import SwiftUI
import AppKit
import OfficeClient

/// 信和 Work 里的长文字是会话写的，常带小标题、列表、代码和表格。认得的排好，认不得的原样显示，一个字不少。
enum ProseMarkup {
    enum Block: Equatable {
        case text(String), heading(String), item(mark: String, depth: Int, text: String), quote(String), code(String), table([[String]])
    }

    /// 每块带一个“前面空了一行”。
    static func blocks(_ text: String) -> [(block: Block, gap: Bool)] {
        let lines = text.replacing("\r\n", with: "\n").split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
        var out: [(block: Block, gap: Bool)] = [], gap = false, i = 0
        func add(_ block: Block) { out.append((block, gap)); gap = false }
        while i < lines.count {
            let line = lines[i], bare = line.trimmingCharacters(in: .whitespaces)
            i += 1
            if bare.isEmpty || bare.wholeMatch(of: #/-{3,}|\*{3,}|_{3,}/#) != nil { gap = true; continue }
            if bare.hasPrefix("```") {
                let end = lines[i...].firstIndex { $0.trimmingCharacters(in: .whitespaces).hasPrefix("```") } ?? lines.count
                add(.code(lines[i..<end].joined(separator: "\n")))
                i = min(end + 1, lines.count)
            } else if bare.hasPrefix("|"), i < lines.count, lines[i].contains("-"), lines[i].wholeMatch(of: #/[\s:|-]+/#) != nil {
                var rows = [cells(bare)]
                i += 1
                while i < lines.count, lines[i].trimmingCharacters(in: .whitespaces).hasPrefix("|") { rows.append(cells(lines[i])); i += 1 }
                add(.table(rows))
            } else if let m = bare.wholeMatch(of: #/#{1,6}\s+(.+)/#) {
                add(.heading(String(m.1)))
            } else if let m = line.wholeMatch(of: #/(\s*)(?:([-*•])\s+|(\d{1,3}(?:[.)]\s+|[、）]\s*)))(.+)/#) {
                add(.item(mark: m.2 != nil ? "•" : m.3!.trimmingCharacters(in: .whitespaces), depth: min(m.1.count / 2, 3), text: String(m.4)))
            } else if let m = bare.wholeMatch(of: #/>\s?(.*)/#) {
                add(.quote(String(m.1)))
            } else {
                add(.text(line))
            }
        }
        return out
    }

    private static func cells(_ line: String) -> [String] {
        var bare = line.trimmingCharacters(in: .whitespaces)
        if bare.hasPrefix("|") { bare.removeFirst() }
        if bare.hasSuffix("|") { bare.removeLast() }
        return bare.split(separator: "|", omittingEmptySubsequences: false).map { $0.trimmingCharacters(in: .whitespaces) }
    }

    static func attributed(_ text: String) -> NSAttributedString {
        let out = NSMutableAttributedString()
        for (block, gap) in blocks(text) {
            let close: CGFloat = if case .item = block { 6 } else { 3 }
            let before: CGFloat = out.length == 0 ? 0 : gap ? 12 : close
            // 代码和表格自己不留上边距，前面垫一行空白。
            switch block { case .code, .table: if before > 0 { out.append(NSAttributedString(string: "\n", attributes: [.font: font(6, 400), .paragraphStyle: style(before: 0, height: 10)])) }; default: break }
            switch block {
            case .text(let s): out.append(inline(s, style(before: before)))
            case .heading(let s): out.append(inline(s, style(before: out.length == 0 ? 0 : 18, height: 26), size: 17, weight: 700))
            case .quote(let s): out.append(inline(s, style(before: before, indent: 16, first: 16), color: Theme.ink2))
            case .item(let mark, let depth, let s):
                let start = CGFloat(depth) * 18, indent = start + max(18, CGFloat(mark.count) * 9 + 6)
                let p = style(before: before, indent: indent, first: start)
                out.append(NSAttributedString(string: mark + "\t", attributes: [.font: font(15, 500), .foregroundColor: NSColor(Theme.ink2), .paragraphStyle: p]))
                out.append(inline(s, p))
            case .code(let s):
                let box = NSTextBlock(), p = style(before: 0, height: 19)
                box.backgroundColor = NSColor(Theme.paper)
                box.setWidth(10, type: .absoluteValueType, for: .padding)
                box.setContentWidth(100, type: .percentageValueType)       // 不写这句，只有第一行在底色里
                p.textBlocks = [box]
                out.append(NSAttributedString(string: s, attributes: [.font: mono(12.5), .foregroundColor: NSColor(Theme.ink), .paragraphStyle: p]))
            case .table(let rows): table(rows, into: out)
            }
            out.append(NSAttributedString(string: "\n", attributes: out.length > 0 ? out.attributes(at: out.length - 1, effectiveRange: nil) : [:]))
        }
        if out.length > 0 { out.deleteCharacters(in: NSRange(location: out.length - 1, length: 1)) }
        return out
    }

    private static func table(_ rows: [[String]], into out: NSMutableAttributedString) {
        let table = NSTextTable()
        table.numberOfColumns = rows.map(\.count).max() ?? 1
        table.setContentWidth(100, type: .percentageValueType)
        for (y, row) in rows.enumerated() {
            for x in 0..<table.numberOfColumns {
                let cell = NSTextTableBlock(table: table, startingRow: y, rowSpan: 1, startingColumn: x, columnSpan: 1), p = style(before: 0, height: 20)
                cell.setWidth(6, type: .absoluteValueType, for: .padding, edge: .minY)
                cell.setWidth(6, type: .absoluteValueType, for: .padding, edge: .maxY)
                cell.setWidth(x + 1 < table.numberOfColumns ? 12 : 0, type: .absoluteValueType, for: .padding, edge: .maxX)
                cell.setWidth(1, type: .absoluteValueType, for: .border, edge: .maxY)
                cell.setBorderColor(NSColor(y == 0 ? Theme.ink : Theme.rule))
                p.textBlocks = [cell]
                out.append(inline(x < row.count ? row[x] : "", p, size: 13, weight: y == 0 ? 600 : 400))
                if y + 1 < rows.count || x + 1 < table.numberOfColumns { out.append(NSAttributedString(string: "\n", attributes: [.font: font(13, 400), .paragraphStyle: p])) }
            }
        }
    }

    /// 行内只认代码、加粗和网址。连着三个以上的星号是打码（138****0000），不是加粗。
    private static func inline(_ text: String, _ p: NSParagraphStyle, size: CGFloat = 15, weight: CGFloat = 400, color: Color = Theme.ink) -> NSAttributedString {
        let out = NSMutableAttributedString(), base: [NSAttributedString.Key: Any] = [.font: font(size, weight), .foregroundColor: NSColor(color), .paragraphStyle: p]
        func add(_ s: some StringProtocol, _ more: [NSAttributedString.Key: Any] = [:]) {
            out.append(NSAttributedString(string: String(s), attributes: base.merging(more) { $1 }))
        }
        var from = text.startIndex
        for m in text.matches(of: #/`([^`]+)`|\*{3,}|\*\*([^*]+)\*\*|\[([^\[\]]+)\]\((https?://[^)\s]+)\)|(https?://[^\s<>()（）「」，。；]+)/#) {
            add(text[from..<m.range.lowerBound])
            if let code = m.1 { add(code, [.font: mono(size - 2)]) }
            else if let bold = m.2 { add(bold, [.font: font(size, max(weight, 700))]) }
            else if let name = m.3, let url = m.4 { add(name, [.link: String(url)]) }
            else if let url = m.5 { add(url, [.link: String(url)]) }
            else { add(text[m.range]) }
            from = m.range.upperBound
        }
        add(text[from...])
        return out
    }

    private static func style(before: CGFloat, height: CGFloat = 24, indent: CGFloat = 0, first: CGFloat = 0) -> NSMutableParagraphStyle {
        let p = NSMutableParagraphStyle()
        (p.minimumLineHeight, p.maximumLineHeight) = (height, height)
        (p.paragraphSpacingBefore, p.headIndent, p.firstLineHeadIndent) = (before, indent, first)
        if indent > first { p.tabStops = [NSTextTab(textAlignment: .left, location: indent)] }
        return p
    }

    private static func font(_ size: CGFloat, _ weight: CGFloat) -> NSFont {
        Fonts.native(size, weight: weight) ?? .systemFont(ofSize: size, weight: weight >= 600 ? .bold : .regular)
    }
    private static func mono(_ size: CGFloat) -> NSFont { .monospacedSystemFont(ofSize: size, weight: .regular) }
}

/// 点一下（没拖动、没在取消选中、也不是网址）才算点；拖动照常选字。
final class ProseView: NSTextView {
    var click: (() -> Void)?

    override func mouseDown(with event: NSEvent) {
        let selected = selectedRange().length > 0, at = characterIndexForInsertion(at: convert(event.locationInWindow, from: nil))
        let link = at < (textStorage?.length ?? 0) && textStorage?.attribute(.link, at: at, effectiveRange: nil) != nil
        super.mouseDown(with: event)        // 松开鼠标才回来
        if !selected, !link, event.clickCount == 1, selectedRange().length == 0 { click?() }
    }
}

/// 排好的正文，能一次选中、复制全文。折着时只露开头几行。
struct ProseText: NSViewRepresentable {
    let text: String
    var folded = false
    var click: (() -> Void)?

    final class Coordinator { var shown: String? }
    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeNSView(context: Context) -> ProseView { Self.textView() }

    static func textView() -> ProseView {
        let storage = NSTextStorage(), layout = NSLayoutManager(), container = NSTextContainer(size: NSSize(width: 0, height: CGFloat.greatestFiniteMagnitude))
        container.lineFragmentPadding = 0
        storage.addLayoutManager(layout)
        layout.addTextContainer(container)
        let view = ProseView(frame: .zero, textContainer: container)
        (view.isEditable, view.isSelectable, view.drawsBackground, view.textContainerInset) = (false, true, false, .zero)
        view.clipsToBounds = true
        view.linkTextAttributes = [.foregroundColor: NSColor(Theme.ink), .underlineStyle: NSUnderlineStyle.single.rawValue, .cursor: NSCursor.pointingHand]
        return view
    }

    func updateNSView(_ view: ProseView, context: Context) {
        view.click = click
        guard context.coordinator.shown != text else { return }
        context.coordinator.shown = text
        view.textStorage?.setAttributedString(ProseMarkup.attributed(text))
    }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView view: ProseView, context: Context) -> CGSize? {
        guard let width = proposal.width, width.isFinite, width > 0, let container = view.textContainer else { return nil }
        let full = Self.height(container, width: width)
        return CGSize(width: width, height: folded ? Self.foldedHeight(container) : full)
    }

    static func height(_ container: NSTextContainer, width: CGFloat) -> CGFloat {
        guard let layout = container.layoutManager else { return 0 }
        container.size = NSSize(width: width, height: CGFloat.greatestFiniteMagnitude)
        layout.ensureLayout(for: container)
        return ceil(layout.usedRect(for: container).height)
    }
    /// 开头几行有多高，正好停在一行的下沿。不用 maximumNumberOfLines：碰上表格，AppKit 会一直排下去停不下来。
    static func foldedHeight(_ container: NSTextContainer, limit: CGFloat = 156) -> CGFloat {
        guard let layout = container.layoutManager else { return 0 }
        var bottom: CGFloat = 0
        layout.enumerateLineFragments(forGlyphRange: layout.glyphRange(for: container)) { _, used, _, _, stop in
            if used.maxY > limit { stop.pointee = true } else { bottom = max(bottom, used.maxY) }
        }
        return ceil(bottom)
    }
}
