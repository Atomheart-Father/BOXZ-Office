import SwiftUI

/// 图上的字排好一次就留着：缩放、拖动时几百件直接写出来，字号或宽度换了档才重排。
@MainActor final class MapText {
    private struct Key: Hashable { let text: String, size: CGFloat, width: CGFloat }
    private var kept: [Key: [CTLine]] = [:]
    private var fonts: [CGFloat: NSFont] = [:]

    /// 编号：一行等宽字，画在 `point` 正中或右下方。
    func label(_ text: String, size: CGFloat, at point: CGPoint, centered: Bool, in cg: CGContext) {
        let size = (size * 2).rounded() / 2, font = NSFont.monospacedSystemFont(ofSize: size, weight: .bold)
        let line = lines(Key(text: text, size: size, width: 0)) { [Self.line(text, font)] }[0]
        let x = centered ? point.x - CTLineGetTypographicBounds(line, nil, nil, nil) / 2 : point.x
        Self.draw(line, x: x, baseline: centered ? point.y + font.capHeight / 2 : point.y + font.ascender, in: cg)
    }

    /// 标题：最多两行，写不下的加省略号。
    func title(_ text: String, size: CGFloat, in box: CGRect, _ cg: CGContext) {
        let size = (size * 2).rounded() / 2, width = max(8, (box.width / 4).rounded(.down) * 4)
        let font = fonts[size] ?? Fonts.native(size, weight: 600) ?? .systemFont(ofSize: size, weight: .semibold)
        fonts[size] = font
        let height = (size * 1.22).rounded(.up), rows = min(2, max(1, Int((box.height + 3) / height)))
        let all = lines(Key(text: text, size: size, width: width * 10 + CGFloat(rows))) { Self.wrap(text, font, width, rows) }
        for (i, line) in all.enumerated() { Self.draw(line, x: box.minX, baseline: box.minY + CGFloat(i) * height + size, in: cg) }
    }

    private func lines(_ key: Key, _ make: () -> [CTLine]) -> [CTLine] {
        if let old = kept[key] { return old }
        if kept.count > 4000 { kept.removeAll() }
        let new = make()
        kept[key] = new
        return new
    }

    private static func styled(_ text: String, _ font: NSFont) -> CFAttributedString {
        NSAttributedString(string: text, attributes: [.font: font, NSAttributedString.Key(kCTForegroundColorFromContextAttributeName as String): true])
    }
    private static func line(_ text: String, _ font: NSFont) -> CTLine { CTLineCreateWithAttributedString(styled(text, font)) }

    private static func wrap(_ text: String, _ font: NSFont, _ width: CGFloat, _ rows: Int) -> [CTLine] {
        let whole = styled(text.split(whereSeparator: \.isNewline).joined(separator: " "), font), length = CFAttributedStringGetLength(whole)
        let setter = CTTypesetterCreateWithAttributedString(whole)
        var out: [CTLine] = [], start = 0
        while start < length, out.count < rows {
            let count = max(1, CTTypesetterSuggestLineBreak(setter, start, Double(width)))
            if out.count == rows - 1, start + count < length {
                let rest = CTTypesetterCreateLine(setter, CFRange(location: start, length: length - start))
                out.append(CTLineCreateTruncatedLine(rest, Double(width), .end, line("…", font)) ?? CTTypesetterCreateLine(setter, CFRange(location: start, length: count)))
            } else { out.append(CTTypesetterCreateLine(setter, CFRange(location: start, length: count))) }
            start += count
        }
        return out
    }

    private static func draw(_ line: CTLine, x: CGFloat, baseline: CGFloat, in cg: CGContext) {
        cg.textMatrix = CGAffineTransform(scaleX: 1, y: -1)
        cg.textPosition = CGPoint(x: x, y: baseline)
        CTLineDraw(line, cg)
    }
}
