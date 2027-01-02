import SwiftUI
import AppKit

/// 设计 token 集中在这一个文件。数值逐项取自 B 的 docs/DESIGN_SYSTEM.md（work/b-docs，03deab5）：§1 颜色、§2 字号、§3 间距与线。
/// 字体：Instrument Sans（设计稿 woff2 → TTF，B 的 §2.2）打在 .app 里，由 Fonts.swift 注册；中文回退 PingFang SC。
enum Theme {
    // MARK: 颜色（亮 paper / 暗 night，跟随系统）
    static let paper = dyn(0xECEBE7, 0x131312)
    static let paper2 = dyn(0xE2E1DC, 0x1D1D1B)
    static let ink = dyn(0x141414, 0xEDECE7)
    static let ink2 = dyn(0x46453F, 0xBDBBB4)
    static let ink3 = dyn(0x62605A, 0x8F8D86)         // 纸、页首、亮纸、表头上都够 4.5:1；灰块和深色块上用 ink2
    static let wire = dyn(0x9A9891, 0x56554F)
    static let rule = dyn(0x141414, 0xEDECE7, alpha: 0.14, darkAlpha: 0.13)
    static let red = dyn(0xC94E22, 0xE06A3C)          // 唯一强调色：只表示"有信在等你 / 等你审"；亮色下只做底或描边，不做小字
    static let onRed = dyn(0xFFFFFF, 0x131312)
    static let bad = dyn(0xB3261E, 0xFF8A7A)
    static let keyOn = dyn(0x141414, 0xEDECE7)        // 黑色实心块：选中态、重音
    static let onKey = dyn(0xECEBE7, 0x131312)        // 实心块上的字
    static let scrim = dyn(0x141414, 0x000000, alpha: 0.42, darkAlpha: 0.6)

    // MARK: 底色分三层：页首、纸、纸上的块。在做的用唯一一个颜色；红色只表示“等你处理”
    /// 点缀色：只点在“进行中”的数字和小方块上。黑块上用 on，纸上用 flat
    static let accentFlat = dyn(0xC94E22, 0xE06A3C), accentOn = dyn(0xE06A3C, 0xE06A3C)
    private static func two(_ c: (UInt32, UInt32)) -> Color { dyn(c.0, c.1) }
    static let field = dyn(0xDEDCD7, 0x1C1C1A)        // 页首：比纸深一层
    static let go = dyn(0x141414, 0x373630)           // 进行中：黑块
    static let wait = dyn(0xCECCC6, 0x2A2926)         // 等待中：灰块
    static let onGo = dyn(0xF6F5F0, 0xEDECE7)
    static let mine = dyn(0xC94E22, 0xB8461F)         // 等你处理
    static let onMine = Color.white                   // 橙块上的字一律纯白，米白不够 4.5:1
    static let sheet = dyn(0xF8F7F3, 0x242422)        // 比底色亮一层的纸

    /// 占比块：最大的是黑，越小越浅。
    static func step(_ i: Int) -> Color { two(greys[min(i, greys.count - 1)]) }
    private static let greys: [(UInt32, UInt32)] = [(0x141414, 0x5A584F), (0x45443F, 0x4A4942), (0x6B6962, 0x3F3E38), (0x96948C, 0x363530), (0xB1AFA7, 0x2F2E2A), (0xC6C4BC, 0x292825), (0xD5D3CC, 0x242321)]
    static func stepIsDark(_ i: Int, _ scheme: ColorScheme) -> Bool { scheme == .dark || i < 3 }

    // MARK: 字号（pt = px）。Instrument Sans 可变字体，宽度轴只在数字上用（B §2.1）
    enum Font {
        static func f(_ size: CGFloat, _ weight: CGFloat = 400, _ width: CGFloat = 100) -> SwiftUI.Font {
            Fonts.instrument(size, weight: weight, width: width)
        }
        static let viewTitle = f(68, 700)
        static let load = f(30, 700, 82).monospacedDigit()   // 岗位手上几件
        static let loadSmall = f(21, 700, 84).monospacedDigit()
        static let sectionNum = f(76, 700, 75)
        static let blockTitle = f(22, 700)
        static let sectionTitle = f(28, 700)
        static let small = f(13, 500)
        static let tab = f(15, 600)
        static let rowTitle = f(17, 650)
        static let body = f(15)
        static let bodyBold = f(15, 700)
        static let button = f(15, 650)
        static let stat = f(34, 700, 85).monospacedDigit()
        static let brand = f(19, 700)
        static let f14 = f(14)
        static let f14Bold = f(14, 700)
        static let h3 = f(26, 700)
        static let h3Small = f(20, 700)
        static let head = f(16, 700)
        static let count = f(13, 700).monospacedDigit()
        static let sub = f(11.5, 500)
        static let badge = f(12.5, 600)
        static let letterRow = f(16, 600)              // 信：列表里的主题
        static let docTitle = f(21, 700)               // 打开的信和 Work：大标题 / 标签、发件人和时间 / 状态
        static let meta = f(13, 450)
        static let status = f(13.5, 600)
        static let mark = SwiftUI.Font.system(size: 11, weight: .bold, design: .monospaced)
        static let mono = SwiftUI.Font.system(size: 12.5, design: .monospaced)
    }

    /// 字距（pt，= 源稿 em 值 × 字号）
    enum Track {
        static let viewTitle: CGFloat = -2.38
        static let sectionNum: CGFloat = -3.04
        static let blockTitle: CGFloat = -0.44
        static let stat: CGFloat = -0.68
        static let brand: CGFloat = -0.19
        static let badge: CGFloat = 0.24
    }

    // MARK: 间距（B §3：App 里只出现这些数）
    static let pad: CGFloat = 32                      // page：页面左右留白
    static let maxContent: CGFloat = 1480
    static let barHeight: CGFloat = 64
    static let control: CGFloat = 44
    static let drawerWidth: CGFloat = 440
    static let drawerPadLeading: CGFloat = 24
    static let drawerPad: CGFloat = 16
    static let drawerContent: CGFloat = drawerWidth - drawerPadLeading * 2
    static let blockTop: CGFloat = 36
    static let blockBottom: CGFloat = 72
    static let statGap: CGFloat = 32
    static let marker: CGFloat = 11                   // 状态灯 / 状态方块

    // MARK: 线（1px = 1pt；圆角 0、无阴影）
    enum Line {
        static let hair: CGFloat = 1                  // 分隔、描边徽标
        static let outline: CGFloat = 1.5             // 锁定 / 空心描边、连线
    }

    private static func dyn(_ light: UInt32, _ dark: UInt32, alpha: CGFloat = 1, darkAlpha: CGFloat? = nil) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            let isDark = appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
            let v = isDark ? dark : light
            return NSColor(red: CGFloat((v >> 16) & 0xFF) / 255, green: CGFloat((v >> 8) & 0xFF) / 255,
                           blue: CGFloat(v & 0xFF) / 255, alpha: isDark ? (darkAlpha ?? alpha) : alpha)
        })
    }
}
