import SwiftUI
import OfficeClient

/// 看图的位置：缩放和平移。没动过就是整张放进窗口；太大放不下时停在编号还看得清的大小，拖着看。
@MainActor final class MapCamera: ObservableObject {
    static let largest: CGFloat = 1.2, smallest: CGFloat = 0.13
    @Published private var chosen: CGFloat?
    @Published private var origin: CGPoint = .zero        // 窗口左上角对着图上的哪一点（缩放后的尺寸）
    @Published var view: CGSize = .zero
    @Published var content: CGSize = .zero
    var pointer: CGPoint?                                 // 鼠标在图上时的位置；缩放以它为中心
    private var monitor: Any?

    var fit: CGFloat {
        guard content.width > 0, content.height > 0, view.width > 0, view.height > 0 else { return 1 }
        return max(Self.smallest, min(1, view.width / content.width, view.height / content.height))
    }
    var scale: CGFloat { max(fit, chosen ?? fit) }
    var offset: CGPoint { clamped(origin, scale) }
    var isWhole: Bool { scale <= fit * 1.001 }

    func whole() { chosen = nil; origin = .zero }

    func zoom(by factor: CGFloat) { zoom(to: scale * factor) }
    func zoom(to wanted: CGFloat) {
        let old = scale, new = min(max(wanted, fit), max(fit, Self.largest)), at = pointer ?? CGPoint(x: view.width / 2, y: view.height / 2)
        let o = offset
        origin = clamped(CGPoint(x: (o.x + at.x) / old * new - at.x, y: (o.y + at.y) / old * new - at.y), new)
        chosen = new
    }

    func move(to point: CGPoint) {
        let new = clamped(point, scale)
        if new != offset { origin = new }                 // 已经到边就不用重画
    }

    private func clamped(_ p: CGPoint, _ s: CGFloat) -> CGPoint {
        CGPoint(x: min(max(0, p.x), max(0, content.width * s - view.width)), y: min(max(0, p.y), max(0, content.height * s - view.height)))
    }

    /// 双指滚动移动图，按住 ⌘ 滚动缩放。图已经到边，或整张都在窗口里，就让页面自己滚。
    func listen() {
        guard monitor == nil else { return }
        monitor = NSEvent.addLocalMonitorForEvents(matching: .scrollWheel) { [weak self] event in
            MainActor.assumeIsolated { self?.take(event) == true } ? nil : event
        }
    }
    func stop() { monitor.map(NSEvent.removeMonitor); monitor = nil }

    private func take(_ event: NSEvent) -> Bool {
        guard pointer != nil else { return false }
        let line: CGFloat = event.hasPreciseScrollingDeltas ? 1 : 12
        if event.modifierFlags.contains(.command) {
            zoom(by: exp(event.scrollingDeltaY * line * 0.004)); return true
        }
        let before = offset
        move(to: CGPoint(x: before.x - event.scrollingDeltaX * line, y: before.y - event.scrollingDeltaY * line))
        return offset != before
    }
}

/// 一张图放下这个项目的全部主线 Work。缩小时每件是一个带编号的小块，放大后变成带标题的小卡，再放大是完整的卡片。
/// 只有这里列出的东西变了才重画，后台每次刷新不会带着它一起算。
struct WorkMap<Card: View>: View, Equatable {
    let layout: GraphLayout
    let nodes: [NodeFacts]
    let maxHeight: CGFloat
    let open: String?
    let picked: [String]
    let covered: Bool                                      // 抽屉开着：滚动归抽屉
    let models: Set<String>                                 // 只看这些模型，其余变淡
    let choose: (String) -> Void
    @ViewBuilder let card: (NodeFacts) -> Card
    @StateObject private var camera = MapCamera()
    @State private var hovered: String?
    @State private var grabbed: CGPoint?
    @State private var pinched: CGFloat?

    nonisolated static func == (a: Self, b: Self) -> Bool {
        MainActor.assumeIsolated {
            a.nodes.elementsEqual(b.nodes) { $0.row == $1.row } && a.layout.view == b.layout.view && a.maxHeight == b.maxHeight
                && a.open == b.open && a.picked == b.picked && a.covered == b.covered && a.models == b.models
        }
    }

    static var cardFrom: CGFloat { 0.72 }
    static var titleFrom: CGFloat { 0.3 }
    private static var margin: CGFloat { 0 }

    var body: some View {
        let scale = camera.scale, offset = camera.offset
        VStack(alignment: .leading, spacing: 0) {
            bar(scale).padding(.bottom, 10)
            Color.clear.overlay(alignment: .topLeading) {
              ZStack(alignment: .topLeading) {
                MapDrawing(layout: layout, nodes: scale < Self.cardFrom ? shown(scale, offset) : [], scale: scale, offset: offset,
                           focus: hovered ?? open, open: open, picked: picked, models: models)
                    .accessibilityChildren {
                        ForEach(scale < Self.cardFrom ? nodes : [], id: \.row.ref) { f in
                            Button([f.row.ref, f.row.objective, f.row.stateName, f.row.stepsLeft].compactMap(\.self).joined(separator: " · ")) { choose(f.row.ref) }
                        }
                    }
                if scale >= Self.cardFrom {
                    ForEach(shown(scale, offset), id: \.row.ref) { f in
                        let rect = layout.nodes[f.row.ref]!
                        card(f).frame(width: rect.width, height: rect.height).scaleEffect(scale)
                            .frame(width: rect.width * scale, height: rect.height * scale)
                            .offset(x: rect.minX * scale - offset.x, y: rect.minY * scale - offset.y)
                    }
                }
                if scale < Self.cardFrom, let hovered, let f = nodes.first(where: { $0.row.ref == hovered }), let rect = layout.nodes[hovered] {
                    MapTip(facts: f).fixedSize()
                        .modifier(TipPlace(anchor: CGRect(x: rect.minX * scale - offset.x, y: rect.minY * scale - offset.y, width: rect.width * scale, height: rect.height * scale), view: camera.view))
                }
              }
            }
            .frame(height: height)
            .onGeometryChange(for: CGSize.self) { $0.size } action: { camera.view = $0 }
            .clipped()
            .contentShape(Rectangle())
            .padding(Self.margin)
            .onContinuousHover { phase in
                if case .active(let p) = phase {
                    let at = CGPoint(x: p.x - Self.margin, y: p.y - Self.margin)
                    camera.pointer = at
                    let under = work(at: at)
                    if under != hovered { hovered = under }
                } else { camera.pointer = nil; hovered = nil }
            }
            .onTapGesture { p in
                if camera.scale < Self.cardFrom, let ref = work(at: CGPoint(x: p.x - Self.margin, y: p.y - Self.margin)) { choose(ref) }
            }
            .highPriorityGesture(DragGesture(minimumDistance: 5).onChanged { g in
                let start = grabbed ?? camera.offset
                grabbed = start
                camera.move(to: CGPoint(x: start.x - g.translation.width, y: start.y - g.translation.height))
            }.onEnded { _ in grabbed = nil })
            .simultaneousGesture(MagnifyGesture().onChanged { g in
                let start = pinched ?? camera.scale
                pinched = start
                camera.zoom(to: start * g.magnification)
            }.onEnded { _ in pinched = nil })
        }
        .background(alignment: .top) { Theme.field.frame(height: 38 + GraphLayout.step).padding(.horizontal, -3000).allowsHitTesting(false) }
        .onChange(of: scale) { hovered = nil }                        // 图在鼠标下面挪走了，说明跟着收起
        .onChange(of: offset) { hovered = nil }
        .onAppear { camera.content = layout.size }
        .onDisappear { camera.stop() }
        .onChange(of: covered, initial: true) { covered ? camera.stop() : camera.listen() }
        .onChange(of: layout.size, initial: true) { camera.content = layout.size }
    }

    /// 图有多高就多高，放大时跟着长，最高到窗口剩下的地方。
    private var height: CGFloat {
        guard camera.view.width > 0, layout.size.width > 0 else { return min(maxHeight, layout.size.height) }
        let scale = max(camera.scale, min(1, camera.view.width / layout.size.width))
        return min(maxHeight, max(120, ceil(layout.size.height * scale)))
    }

    private func work(at p: CGPoint) -> String? {
        let spot = CGPoint(x: (p.x + camera.offset.x) / camera.scale, y: (p.y + camera.offset.y) / camera.scale)
        return nodes.first { layout.nodes[$0.row.ref]?.contains(spot) == true }?.row.ref
    }

    private func shown(_ scale: CGFloat, _ offset: CGPoint) -> [NodeFacts] {
        let window = CGRect(x: offset.x / scale, y: offset.y / scale, width: max(1, camera.view.width) / scale, height: max(1, camera.view.height) / scale)
        return nodes.filter { layout.nodes[$0.row.ref]?.intersects(window) == true }
    }

    private func bar(_ scale: CGFloat) -> some View {
        HStack(alignment: .top, spacing: 22) {
            FlowLayout(spacing: 16, rowSpacing: 6) {                    // 窄了就换行
                if !layout.lines.isEmpty { EdgeLegend() }
                if scale < Self.cardFrom { ChipLegend(tones: Set(nodes.filter { !$0.elsewhere }.map(\.tone)), more: nodes.contains { $0.row.openSteps > 0 }, elsewhere: nodes.contains(where: \.elsewhere)) }
            }
            .padding(.top, 5).frame(maxWidth: .infinity, alignment: .leading)
            HStack(spacing: -Theme.Line.hair) {
                MapButton(title: "−", help: tr("缩小", "Zoom out"), key: "-", disabled: camera.isWhole) { zoom(1 / 1.5) }
                MapButton(title: tr("最小", "Smallest"), help: tr("缩到最小", "Zoom all the way out"), key: "0", disabled: camera.isWhole) { camera.whole() }
                MapButton(title: "+", help: tr("放大", "Zoom in"), key: "=", disabled: scale >= max(camera.fit, MapCamera.largest)) { zoom(1.5) }
            }.fixedSize()
        }
        .frame(minHeight: 28)
    }
    private func zoom(_ factor: CGFloat) { camera.pointer = nil; camera.zoom(by: factor) }
}

/// 连线和缩小后的小块一次画完：几百件也只是一张画，缩放、拖动时不用逐件重排。
/// 小块 = 编号，放得下再加标题。颜色和完整卡片一样（见 `Tone`），左边一道黑 = 做完后又加的小 Work 还没结束。
/// 鼠标停在哪件上（或打开了哪件），它自己的来源和后续就加粗，合在一起的线也分得清。
private struct MapDrawing: View {
    let layout: GraphLayout
    let nodes: [NodeFacts]
    let scale: CGFloat
    let offset: CGPoint
    let focus: String?
    let open: String?
    let picked: [String]
    let models: Set<String>
    @State private var text = MapText()

    var body: some View {
        Canvas { ctx, _ in
            lines(ctx)
            for (dim, part) in Dictionary(grouping: nodes, by: { $0.isDim(models) }) { chips(part, dim ? faded(ctx) : ctx) }
        }
        .allowsHitTesting(false)
    }

    private func faded(_ ctx: GraphicsContext) -> GraphicsContext { var c = ctx; c.opacity = 0.2; return c }
    private func at(_ p: CGPoint) -> CGPoint { CGPoint(x: p.x * scale - offset.x, y: p.y * scale - offset.y) }

    private func lines(_ ctx: GraphicsContext) {
        func style(_ width: CGFloat) -> StrokeStyle { StrokeStyle(lineWidth: width, lineJoin: .miter) }
        let color = scale < WorkMap<EmptyView>.titleFrom ? Theme.wire : Theme.ink2
        ctx.stroke(Path { p in for (a, b) in layout.lines { p.move(to: at(a)); p.addLine(to: at(b)) } }, with: .color(color), style: style(Theme.Line.hair))
        let near = layout.routes.filter { focus != nil && ($0.edge.from == focus || $0.edge.to == focus) }
        if !near.isEmpty { ctx.stroke(Path { p in for r in near { p.addLines(r.points.map(at)) } }, with: .color(Theme.ink), style: style(2)) }
        let a = max(3.5, 9 * scale)
        ctx.fill(Path { p in
            for ref in Set(layout.routes.map(\.edge.to)) {                // 同一件收几条线，箭头只画一个
                let node = layout.nodes[ref]!, e = at(CGPoint(x: node.minX, y: node.midY))
                p.move(to: e); p.addLine(to: CGPoint(x: e.x - a, y: e.y - a / 2)); p.addLine(to: CGPoint(x: e.x - a, y: e.y + a / 2)); p.closeSubpath()
            }
        }, with: .color(Theme.ink2))
    }

    /// 同一种样子的小块一笔画完框和底，再逐件写字。
    private func chips(_ nodes: [NodeFacts], _ ctx: GraphicsContext) {
        func box(_ f: NodeFacts) -> CGRect {
            let node = layout.nodes[f.row.ref]!
            func sharp(_ v: CGFloat) -> CGFloat { v.rounded() }                           // 对齐像素，细框不发虚
            let o = at(node.origin)
            return CGRect(x: sharp(o.x), y: sharp(o.y), width: sharp(max(7, node.width * scale)), height: sharp(max(6, node.height * scale)))
        }
        func frames(_ boxes: [CGRect], _ color: Color, _ style: StrokeStyle) {
            ctx.stroke(Path { $0.addRects(boxes.map { $0.insetBy(dx: style.lineWidth / 2, dy: style.lineWidth / 2) }) }, with: .color(color), style: style)
        }
        for same in Dictionary(grouping: nodes, by: { $0.elsewhere ? nil : $0.tone }).values {
            let look = same[0].elsewhere ? .elsewhere : ChipLook(same[0].tone), boxes = same.map(box)
            ctx.fill(Path { $0.addRects(boxes) }, with: .color(look.fill))
            frames(boxes, look.border, look.line)
            ctx.fill(Path { p in for (f, box) in zip(same, boxes) where f.row.openSteps > 0 { p.addRect(ChipLook.more(box)) } }, with: .color(Theme.ink))
            let color = look.text.resolve(in: ctx.environment).cgColor
            ctx.withCGContext { cg in
                for (f, box) in zip(same, boxes) { name(f, box, color, cg) }
            }
        }
        if let open, let f = nodes.first(where: { $0.row.ref == open }) { frames([box(f)], Theme.red, StrokeStyle(lineWidth: 2.5)) }
        frames(nodes.filter { picked.contains($0.row.ref) }.map { box($0).insetBy(dx: -4.5, dy: -4.5) }, Theme.ink, StrokeStyle(lineWidth: 2.5))     // 套在外面：实心块自己的框看不出
    }

    private func name(_ f: NodeFacts, _ box: CGRect, _ color: CGColor, _ cg: CGContext) {
        let label = String(f.row.ref[(f.row.ref.lastIndex(of: "/").map(f.row.ref.index(after:)) ?? f.row.ref.startIndex)...])
        if scale >= WorkMap<EmptyView>.titleFrom {
            let inner = CGRect(x: box.minX + (f.row.openSteps > 0 ? 8 : 5), y: box.minY + 3, width: box.width - (f.row.openSteps > 0 ? 13 : 10), height: box.height - 6)
            cg.setFillColor(color.copy(alpha: color.alpha * 0.75) ?? color)
            text.label(label, size: 9, at: inner.origin, centered: false, in: cg)
            cg.setFillColor(color)
            text.title(f.row.objective, size: max(9, box.height / 5.2), in: CGRect(x: inner.minX, y: inner.minY + 12, width: inner.width, height: inner.height - 12), cg)
        } else if box.width >= 19 {                                   // 太小就只剩小块，名字看悬停
            cg.setFillColor(color)
            text.label(label, size: min(10.5, max(7, min(box.width / 3, box.height * 0.85))), at: CGPoint(x: box.midX, y: box.midY), centered: true, in: cg)
        }
    }
}

private struct ChipLook {
    var fill: Color = Theme.paper, text: Color = Theme.ink2, border: Color = Theme.wire, dash: [CGFloat] = [], thick = false
    var line: StrokeStyle { StrokeStyle(lineWidth: thick ? 1.5 : Theme.Line.hair, dash: dash) }
    static func more(_ box: CGRect) -> CGRect { CGRect(x: box.minX, y: box.minY, width: 3, height: box.height) }
    static let elsewhere = ChipLook(fill: Theme.paper2, border: Theme.paper2)
    private init(fill: Color, border: Color) { (self.fill, self.border) = (fill, border) }
    /// 缩小后只剩颜色：进行中是实心，做完的退到纸里。
    init(_ tone: Tone) {
        fill = tone.fill == .clear ? Theme.paper : tone.fill
        text = tone == .active ? Theme.onGo : tone == .waiting ? Theme.ink : tone.side
        border = tone.border == .clear ? fill : tone.border
        if tone == .planned { dash = [3, 2] }
    }
}

extension NodeFacts {
    var tone: Tone { row.tone(mine: row.reviewer == "boss") }
}

private struct ChipLegend: View {
    let tones: Set<Tone>, more: Bool, elsewhere: Bool               // 图上有的才列
    private static var names: [(Tone, String)] {
        [(.active, WorkState.active.displayName), (.waiting, tr("等待中", "Waiting")), (.mine, tr("等你审", "Yours to review")), (.review, WorkState.submitted.displayName),
         (.planned, WorkState.planned.displayName), (.done, WorkState.done.displayName), (.cancelled, WorkState.cancelled.displayName)]
    }
    var body: some View {
        ForEach(Self.names.filter { tones.contains($0.0) }, id: \.1) { tone, name in
            let look = ChipLook(tone)
            HStack(spacing: 6) {
                Rectangle().fill(look.fill).frame(width: 16, height: 10)
                    .overlay(Rectangle().strokeBorder(look.border, style: look.line))
                Text(name).font(Theme.Font.small).foregroundStyle(Theme.ink2)
            }.fixedSize()
        }
        if more {
            HStack(spacing: 6) {
                Rectangle().fill(Theme.paper).frame(width: 16, height: 10).overlay(Rectangle().strokeBorder(Theme.wire, lineWidth: Theme.Line.hair))
                    .overlay(alignment: .leading) { Rectangle().fill(Theme.ink).frame(width: 3) }
                Text(tr("已交付，还剩小 Work", "Done, small Work left")).font(Theme.Font.small).foregroundStyle(Theme.ink2)
            }.fixedSize()
        }
        if elsewhere {
            HStack(spacing: 6) {
                Rectangle().fill(ChipLook.elsewhere.fill).frame(width: 16, height: 10)
                Text(tr("别的项目的", "In another project")).font(Theme.Font.small).foregroundStyle(Theme.ink2)
            }.fixedSize()
        }
    }
}

/// 鼠标停在小块上时的说明。
private struct MapTip: View {
    let facts: NodeFacts
    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Text([facts.row.ref, facts.row.stateName, facts.row.stepsLeft].compactMap(\.self).joined(separator: " · ")).font(Theme.Font.mark).foregroundStyle(Theme.ink3)
            Text(facts.row.objective).font(Theme.Font.f14Bold).lineLimit(3).frame(width: 260, alignment: .leading).fixedSize(horizontal: false, vertical: true)
        }
        .tipBox()
    }
}

/// 说明放在小块下面，放不下就放上面，左右不出图。
private struct TipPlace: ViewModifier {
    let anchor: CGRect
    let view: CGSize
    @State private var size: CGSize = .zero
    func body(content: Content) -> some View {
        let below = anchor.maxY + 8 + size.height <= view.height
        content.onGeometryChange(for: CGSize.self) { $0.size } action: { size = $0 }
            .offset(x: min(max(0, anchor.minX), max(0, view.width - size.width)), y: below ? anchor.maxY + 8 : max(0, anchor.minY - 8 - size.height))
            .opacity(size == .zero ? 0 : 1)
    }
}

private struct MapButton: View {
    let title: String
    let help: String
    let key: KeyEquivalent
    let disabled: Bool
    let action: () -> Void
    @State private var hover = false
    var body: some View {
        let hover = hover && !disabled
        Button(action: action) {
            Text(title).font(Theme.Font.small.weight(.bold)).padding(.horizontal, 10).frame(minWidth: 34, minHeight: 28)
                .foregroundStyle(hover ? Theme.paper : disabled ? Theme.ink3 : Theme.ink)
                .background(hover ? Theme.ink : .clear, ignoresSafeAreaEdges: [])
                .overlay(Rectangle().strokeBorder(Theme.ink, lineWidth: Theme.Line.hair))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain).onHover { self.hover = $0 }.disabled(disabled).focusRing()
        .keyboardShortcut(key, modifiers: .command).help(help).accessibilityLabel(help)
    }
}

private struct EdgeLegend: View {
    var body: some View {
        HStack(spacing: 9) {
            Path { p in p.move(to: CGPoint(x: 0, y: 6)); p.addLine(to: CGPoint(x: 30, y: 6)) }
                .stroke(Theme.ink2, style: StrokeStyle(lineWidth: Theme.Line.outline)).frame(width: 30, height: 12)
            Text(tr("来源 → 后续", "Source → follow-up")).font(Theme.Font.small).foregroundStyle(Theme.ink2)
        }.fixedSize()
    }
}
