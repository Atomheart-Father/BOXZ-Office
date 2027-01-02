import SwiftUI
import AppKit
import OfficeClient

/// 信箱里的一封信。收着是一行：主题最大，发件人和状态在下面，右边只有时间；点开就是一张信纸。
/// 方块挂在左边留白里：红 = 等老板处理，空心 = 对方尚未收到，虚线 = 送没送到不清楚。没有方块 = 没有要留意的事。
struct LetterLine: View {
    @ObservedObject var desk: DeskModel
    let letter: LetterRow
    let holders: [String: [String]]
    var target: String? = nil
    var canReply = true
    var archived = false
    @State private var expanded = false
    @State private var hover = false
    @State private var top = UUID()
    private var subject: String { letter.system ? PersonLabel.naming(letter.subject, holders: holders) : letter.subject }
    /// 邮局说某件 Work 的信，第一行写那件叫什么，信上原来的标题（“待审核 Work：编号”）放到下一行。
    private var work: String? {
        letter.workObjective.map { let (title, rest) = WorkDetailView.headline($0); return PersonLabel.naming(title.isEmpty ? rest : title, holders: holders) }
    }

    var body: some View {
        let status = status
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline, spacing: 16) {
                Button { expanded.toggle() } label: {
                    VStack(alignment: .leading, spacing: expanded ? 10 : 4) {
                        Text(work ?? (subject.isEmpty ? tr("无主题", "No subject") : subject))
                            .font(expanded ? Theme.Font.docTitle : Theme.Font.letterRow).tracking(expanded ? -0.3 : -0.1).lineSpacing(expanded ? 4 : 2)
                            .foregroundStyle(Theme.ink).lineLimit(expanded ? nil : 2).multilineTextAlignment(.leading)
                            .fixedSize(horizontal: false, vertical: true)
                        HStack(spacing: 10) {
                            Text(sender).foregroundStyle(expanded ? Theme.ink : hover ? Theme.ink2 : Theme.ink3).lineLimit(1).truncationMode(.middle)
                            if let text = status.text { Text(text).font(Theme.Font.status).foregroundStyle(Theme.ink2).fixedSize() }
                        }
                        .font(expanded ? Theme.Font.status : Theme.Font.meta)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading).contentShape(Rectangle())
                }
                .buttonStyle(.plain).focusRing().help(PersonLabel.resolve(letter.from, holders: holders, context: .person).fullID ?? "")
                .accessibilityHint(expanded ? tr("收起", "Collapse") : tr("展开", "Expand"))
                VStack(alignment: .trailing, spacing: expanded ? 10 : 4) {
                    Text(letter.createdAt.dropFirst(11).prefix(5)).monospacedDigit().foregroundStyle(expanded || hover ? Theme.ink2 : Theme.ink3)
                    if canReply {
                        HStack(spacing: 14) {
                            if replies, !expanded { ActionStart(desk: desk, key: "reply:" + letter.id) { LineButton(tr("回信", "Reply"), action: reply) } }
                            archive
                        }
                    }
                }
                .font(Theme.Font.meta).fixedSize()
            }
            .overlay(alignment: .topLeading) {
                if let square = status.square { square.scaleEffect(0.82).offset(x: -18, y: expanded ? 7 : 5) }
            }
            if expanded {
                LetterBody(reads: desk.reads, letterID: letter.id, holders: letter.system ? holders : nil, target: target, archived: archived)
                    .id(letter.contentVersion).padding(.top, 18)
            }
            if let work = letter.work, expanded || canReply && letter.awaitsReview {
                BoxButton(title: tr("打开 Work", "Open Work")) { desk.openWork(work) }.padding(.top, expanded ? 22 : 10)
            }
            if canReply { answers }
            if expanded { CloseBar(top: top, paper: Theme.paper2) { expanded = false }.padding(.top, 10) }
        }
        .padding(.top, expanded ? 22 : 13).padding(.bottom, expanded ? 6 : 13)
        .padding(.horizontal, 24)
        .background(expanded || hover ? Theme.paper2 : .clear, ignoresSafeAreaEdges: [])
        .overlay(alignment: .bottom) { Rule().padding(.horizontal, expanded ? 0 : 24) }
        .padding(.horizontal, -24)      // 底色铺满抽屉的宽度，字仍然对齐
        .opened(as: top)
        .onHover { hover = $0 }
        .onAppear { if desk.showsLetter == letter.id { expanded = true } }
    }

    private var sender: String {
        if work != nil { return letter.systemKind == "work.review_requested" ? letter.work ?? "" : subject }
        if letter.from == "postoffice" { return tr("邮局", "Office") }
        let label = PersonLabel.resolve(letter.from, holders: holders, context: .person)
        return holders[letter.from]?.isEmpty == false || label.fullID == nil ? label.title : label.title + " " + letter.from.suffix(4)
    }

    private var status: (text: String?, square: Square?) {
        if letter.deliveryUnresolved == true { return (tr("送达未确认", "Delivery unconfirmed"), Square(filled: false, dashed: true, tone: Theme.ink2)) }
        let asks = letter.system ? tr("待处理", "Needs action") : tr("待回复", "Needs reply")
        if canReply {
            if letter.awaitsReview { return (tr("待审核", "Awaiting review"), Square(tone: Theme.red)) }
            guard letter.needsReply else { return (letter.reviewSettled ? tr("已结清", "Settled") : nil, nil) }
            // Your own box: you are reading it. Only a trouble letter you took over needs saying.
            return (letter.accepted == true ? tr("已接手", "Taken over") : asks, Square(tone: Theme.red))
        }
        // 事情已经了结的信，对方看没看都不用管。
        guard target != nil, letter.terminal != true, !["fyi", "notify"].contains(letter.letterClass) else { return (nil, nil) }
        switch letter.accepted {
        case nil: return (tr("接收状态未知", "Receipt unknown"), Square(filled: false, dashed: true, tone: Theme.ink3))
        case false?: return (tr("尚未收到", "Not yet received"), Square(filled: false, tone: Theme.ink2))
        case true?: return (letter.needsReply ? asks : nil, nil)
        }
    }

    private var archive: some View {
        let key = "archive:" + letter.id
        return ActionStart(desk: desk, key: key) {
            LineButton(tr("归档", "Archive")) { desk.beginAction(key, .archive(letterID: letter.id), subject: subject) }
        }
    }

    private var replies: Bool { letter.needsReply && !letter.system }

    private func reply() {
        expanded = true         // 回信时看得到对方问的是什么
        desk.beginAction("reply:" + letter.id, .reply(to: letter.from, replyTo: letter.id), subject: letter.subject.hasPrefix("Re: ") ? letter.subject : "Re: " + letter.subject)
    }

    /// 要老板拿主意的提醒，按钮一直在，不用先点开。
    @ViewBuilder private var answers: some View {
        let key = "reply:" + letter.id, takeoverKey = "takeover:" + letter.id
        let carryOnKey = "carry-on:" + letter.id, pauseKey = "pause-work:" + letter.id
        let takeover = letter.stopped == nil && letter.deliveryTakeover == true
        if letter.stopped != nil || takeover || replies && expanded {
            HStack(spacing: 8) {
                if let stopped = letter.stopped {
                    // 说会话出事的提醒的两个答复，和会话用的是同一个入口；去它的窗口里直接说也行，它再干活这封信就自己了结。
                    ActionStart(desk: desk, key: carryOnKey) {
                        BoxButton(title: tr("继续执行", "Continue")) {
                            desk.beginAction(carryOnKey, .answerStop(letterID: letter.id, pause: false), subject: subject)
                        }
                    }
                    if !stopped.works.isEmpty {              // 等它审核的 Work 不能暂停
                        ActionStart(desk: desk, key: pauseKey) {
                            BoxButton(title: tr("暂停相关 Work", "Pause Work")) {
                                desk.beginAction(pauseKey, .answerStop(letterID: letter.id, pause: true), subject: subject)
                            }
                        }
                    }
                }
                if takeover {
                    ActionStart(desk: desk, key: takeoverKey) {
                        BoxButton(title: tr("接手", "Take over")) {
                            desk.beginAction(takeoverKey, .takeover(letterID: letter.id), subject: subject)
                        }
                    }
                }
                if replies, expanded { ActionStart(desk: desk, key: key) { BoxButton(title: tr("回信", "Reply"), action: reply) } }
            }
            .padding(.top, expanded ? 22 : 10)
        }
        ForEach([key, "archive:" + letter.id, takeoverKey, carryOnKey, pauseKey], id: \.self) { ActionBox(desk: desk, key: $0) }
    }
}

/// 同一天的信放在一起，日期只写一次。
struct LetterDays<Row: View>: View {
    let letters: [LetterRow]
    @ViewBuilder let row: (LetterRow) -> Row

    var body: some View {
        LazyVStack(alignment: .leading, spacing: 0) {
            ForEach(Self.days(letters), id: \.first!.id) { day in
                Text(Self.title(day[0].createdAt)).font(Theme.Font.status).foregroundStyle(Theme.ink2).padding(.top, 24).padding(.bottom, 8)
                Rule(color: Theme.wire)
                ForEach(day) { row($0) }
            }
        }
    }

    static func days(_ letters: [LetterRow]) -> [[LetterRow]] {
        letters.reduce(into: []) { days, letter in
            if let last = days.last?.first, last.createdAt.prefix(10) == letter.createdAt.prefix(10) { days[days.count - 1].append(letter) } else { days.append([letter]) }
        }
    }

    static func title(_ at: String, now: Date = Date()) -> String {
        guard let date = try? Date(String(at.prefix(10)), strategy: Date.ISO8601FormatStyle(timeZone: .current).year().month().day()) else { return at }
        let calendar = Calendar.current, days = calendar.dateComponents([.day], from: date, to: calendar.startOfDay(for: now)).day ?? 0
        if days == 0 { return tr("今天", "Today") }
        if days == 1 { return tr("昨天", "Yesterday") }
        let style = Date.FormatStyle(locale: Locale(identifier: tr("zh_CN", "en_GB"))).month(.abbreviated).day().weekday(.abbreviated)
        return date.formatted(calendar.isDate(date, equalTo: now, toGranularity: .year) ? style : style.year())
    }
}

private struct LetterBody: View {
    let reads: OfficeReads
    let letterID: String
    /// 只有邮局自己写的通知才换名字；同事写的信原样显示。
    let holders: [String: [String]]?
    let target: String?
    let archived: Bool
    @State private var page: Panel<LetterPage> = .loading
    @State private var cursors = [1]
    @State private var digest: String?
    @State private var request = 0

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Rule(color: Theme.ink)
            PanelBody(panel: page) { current in
                VStack(alignment: .leading, spacing: 18) {
                    if cursors.count == 1, !current.need.isEmpty {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(tr("请求事项", "Requested")).font(Theme.Font.meta).foregroundStyle(Theme.ink2)
                            Text(verbatim: named(current.need)).font(Theme.Font.status.monospacedDigit()).lineSpacing(5).textSelection(.enabled)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        Rule()
                    }
                    ProseText(text: named(current.text)).frame(maxWidth: .infinity, alignment: .leading)
                    if cursors.count > 1 || current.nextCursor != nil {
                        HStack(spacing: 8) {
                            if cursors.count > 1 { BoxButton(title: tr("上一页", "Previous page")) { cursors.removeLast(); load() } }
                            if let next = current.nextCursor { BoxButton(title: tr("下一页", "Next page")) { cursors.append(next); load() } }
                        }
                    }
                }
            }
            .padding(.top, 16)
            if page.value == nil, case .done = page {
                BoxButton(title: tr("重新读取", "Reload"), action: load).padding(.top, 10)
            }
        }
        .task(id: request) {
            let cursor = cursors.last
            let result = await Task.detached { reads.letterPage(letterID, target: target, cursor: cursor, archived: archived) }.value
            guard !Task.isCancelled else { return }
            if case .ok(let incoming) = result {
                if let digest, digest != incoming.digest {
                    cursors = [1]
                    self.digest = nil
                    page = .done(.unknown(detail: tr("正文已变化，请重新读取", "The letter has changed. Reload it.")))
                    return
                }
                digest = incoming.digest
            }
            page = .done(result)
        }
    }

    private func named(_ text: String) -> String { holders.map { PersonLabel.naming(text, holders: $0) } ?? text }

    private func load() {
        page = .loading
        request += 1
    }
}
