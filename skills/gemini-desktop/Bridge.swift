import AppKit
import ApplicationServices
import Darwin
import Foundation
import Security

private let bundleID = "com.google.GeminiMacOS"
private typealias Element = AXUIElement
private typealias JSON = [String: Any]

private enum Failure: String, Error {
    case invalid_request, busy, ax_denied, ax_unavailable, not_running, ambiguous_app, wrong_app
    case unsafe_window, unsafe_composer, focus_changed, marker_conflict, conversation_not_found
    case conversation_changed, new_chat_failed, new_chat_unconfirmed, draft_unconfirmed
    case submission_uncertain, reply_timeout, read_not_ready, internal_error, ui_alert
}

private enum Output {
    static let lock = NSLock()

    static func finish(_ object: JSON) -> Never {
        lock.lock()
        var data = (try? JSONSerialization.data(withJSONObject: object)) ??
            Data(#"{"ok":false,"error":"internal_error","submitted":true}"#.utf8)
        data.append(10)
        FileHandle.standardOutput.write(data)
        Darwin._exit(0)
    }

    static func fail(_ failure: Failure, submitted: Bool) -> Never {
        finish(["ok": false, "error": failure.rawValue, "submitted": submitted])
    }

    static func timeout(after seconds: Int, submitted: Bool) {
        DispatchQueue.global().asyncAfter(deadline: .now() + .seconds(seconds)) {
            fail(submitted ? .reply_timeout : .read_not_ready, submitted: submitted)
        }
    }
}

private struct Request {
    enum Operation: String { case health, ask, `continue`, read }
    let op: Operation
    let markers: [String]
    let draft: String

    init() throws {
        let data = FileHandle.standardInput.readDataToEndOfFile()
        guard let object = try? JSONSerialization.jsonObject(with: data) as? JSON,
              let name = object["op"] as? String, let operation = Operation(rawValue: name)
        else { throw Failure.invalid_request }
        op = operation
        if op == .health {
            markers = []
            draft = ""
            return
        }
        guard let list = object["markers"] as? [String], (1...4).contains(list.count),
              op != .ask || list.count == 1, op != .continue || list.count == 2,
              Set(list.map { $0.lowercased() }).count == list.count,
              list.allSatisfy({ $0.utf8.count == 36 && $0.hasPrefix("GDM-") && $0.dropFirst(4).allSatisfy(\.isHexDigit) }),
              let current = list.last else { throw Failure.invalid_request }
        markers = list
        if op == .read {
            draft = ""
            return
        }
        guard let prompt = object["prompt"] as? String, !prompt.contains("\0"),
              !prompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              prompt.range(of: "GDM-[0-9a-fA-F]{32}", options: .regularExpression) == nil
        else { throw Failure.invalid_request }
        draft = current + "\n请只回答正文，不要复述首行标记。\n\n" + prompt
    }
}

private func pause(_ seconds: Double) {
    RunLoop.current.run(until: Date().addingTimeInterval(seconds))
}

private func attribute(_ element: Element, _ key: String) throws -> CFTypeRef? {
    var value: CFTypeRef?
    switch AXUIElementCopyAttributeValue(element, key as CFString, &value) {
    case .success: return value
    case .noValue, .attributeUnsupported: return nil
    default: throw Failure.ax_unavailable
    }
}

private func text(_ element: Element, _ key: String) throws -> String {
    try attribute(element, key) as? String ?? ""
}

private func belongs(_ element: Element, to window: Element) throws -> Bool {
    var pid: pid_t = 0
    var ownerPID: pid_t = 0
    guard AXUIElementGetPid(element, &pid) == .success, AXUIElementGetPid(window, &ownerPID) == .success,
          pid == ownerPID, let owner = try attribute(element, "AXWindow") else { return false }
    return CFEqual(owner, window)
}

private func writable(_ element: Element) throws -> Bool {
    var flag: DarwinBoolean = false
    guard AXUIElementIsAttributeSettable(element, "AXValue" as CFString, &flag) == .success
    else { throw Failure.ax_unavailable }
    return flag.boolValue
}

private func pressable(_ element: Element) throws -> Bool {
    guard try attribute(element, "AXEnabled") as? Bool == true else { return false }
    var names: CFArray?
    guard AXUIElementCopyActionNames(element, &names) == .success else { throw Failure.ax_unavailable }
    return (names as? [String])?.contains("AXPress") == true
}

private func sameWindows(_ a: [Element], _ b: [Element]) -> Bool {
    a.count == b.count && a.allSatisfy { w in b.contains { CFEqual(w, $0) } }
}

private enum UIAlert {
    private static let surfaces: Set<String> = [
        "AXSheet", "AXAlert", "AXDialog", "AXSystemDialog", "AXAlertDialog", "AXModalWindow",
        "AXApplicationAlert", "AXApplicationAlertDialog"
    ]

    static func checkSurface(_ e: Element, role: String) throws {
        if surfaces.contains(role) { throw Failure.ui_alert }
        guard role == "AXWindow" || role == "AXGroup" else { return }
        if surfaces.contains(try text(e, "AXSubrole")) { throw Failure.ui_alert }
        if try attribute(e, "AXModal") as? Bool == true { throw Failure.ui_alert }
        if role == "AXWindow", let sheets = try attribute(e, "AXSheets") as? [Element], !sheets.isEmpty {
            throw Failure.ui_alert
        }
    }

    private static let phrases = [
        #"(?:请先?|需要)?(?:完成|输入|通过|进行)?(?:验证码(?:验证)?|人机验证|安全验证|身份验证|真人验证)(?:以继续|后继续)?"#,
        #"请?(?:验证|确认|证明)[您你](?:是真人|不是机器人|是人类|的身份)(?:后再继续|以继续)?"#,
        #"[您你]?(?:需要|必须|请先?)?(?:重新|再次)?登录(?:后继续|以继续|后重试)?"#,
        #"(?:[您你]的)?(?:登录状态|登录|会话)已?(?:失效|过期)"#,
        #"(?:我们的系统|我们|系统)?(?:检测到|发现)?(?:来自.{1,40}的)?(?:异常流量|异常活动|异常请求|可疑活动)"#,
        #"[您你]?(?:已|已经)?(?:达到|超出|超过|用完|耗尽)了?.{0,40}(?:上限|配额|限额|额度|次数限制|速率限制)"#,
        #"(?:[您你]的?)?(?:今日|今天|当前|免费|每日)?(?:请求|使用|访问|调用|服务|速率)?(?:次数|配额|额度|限额|频率|上限)已?(?:用尽|耗尽|用完|超限|超出|达到上限|达上限|过高)"#,
        #"(?:请求|操作|访问)(?:过多|太多|过于频繁|太频繁|频繁)|(?:服务|请求|系统)?(?:已|被|触发)?限流"#,
        #"(?:系统|服务器|服务|gemini)\s*(?:当前|暂时|暂时性)?(?:繁忙|不可用|过载)"#,
        #"(?:(?:发生|出现)了?(?:一个)?)?(?:未知|系统|网络|服务器|内部|连接|服务|意外)?错误"#,
        #"出错了?|出问题了?|出了(?:一)?点问题|出现了问题|(?:请求|发送|加载|连接|生成(?:回答|回复)?|回答生成|回复生成)失败"#,
        #"请?(?:稍后|稍等片刻后|明天)?(?:再试(?:一次)?|重试|重新尝试)|(?:无法|未能)生成(?:回答|回复)"#,
        #"(?:please )?(?:(?:complete|enter|solve) (?:the |a )?)?(?:re)?captcha(?: verification| challenge)?(?: required| to continue)?"#,
        #"(?:please )?(?:verify|confirm|prove)(?: that)? (?:you(?:'re| are) (?:human|a human|not a robot)|it's you|your identity)(?: to continue)?|i'm not a robot"#,
        #"(?:please |you (?:need to|must) )?(?:sign|log) in(?: again)?(?: to continue)?"#,
        #"(?:your )?(?:session|login) (?:has )?expired|(?:sign[ -]in|login|authentication|verification) required|you(?:'ve| have) been signed out"#,
        #"(?:(?:our systems?|we) (?:have |has )?detected )?(?:unusual|suspicious|abnormal) (?:traffic|activity)(?: (?:detected|from (?:your|this) (?:computer )?network|on your account))?"#,
        #"(?:you(?:'ve| have)? )?(?:reached|hit|exceeded) (?:your |the |a )?.{0,42}\b(?:limit|quota)(?: for .{1,60})?"#,
        #"(?:your )?(?:daily |usage |request |rate[ -])?(?:limit|quota)(?: has been| is)? (?:reached|exceeded|exhausted)|resource exhausted"#,
        #"(?:(?:http |error )?429[: ]+)?too many requests|(?:you are |you're |request )?(?:being )?rate[ -]limited"#,
        #"(?:the )?(?:server|service|gemini|system) (?:is )?(?:temporarily |currently )?(?:unavailable|busy|overloaded|at capacity)(?: right now)?"#,
        #"something went wrong|(?:an? |(?:there was|we encountered) an? )?(?:unexpected |internal |network |server |internal server )?error(?: (?:occurred|has occurred)|:? \d{3})?"#,
        #"(?:request|connection|response generation) failed|(?:gemini |i |we )?(?:couldn't|could not|can't|cannot|failed to|unable to) generate (?:a |an |the )?(?:response|answer)"#,
        #"(?:please )?(?:retry|try (?:your request )?again)(?: later| tomorrow| in (?:a moment|(?:a few|\d+) (?:seconds?|minutes?|hours?)))?"#
    ]
    private static let pattern = "^(?:" + phrases.joined(separator: "|") + #")(?:\s*[（(]\d+[）)])?$"#
    private static let punctuation = CharacterSet(charactersIn: "。！；，!,;").union(.newlines)

    static func matches(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 1024 else { return false }
        let label = value.lowercased().replacingOccurrences(of: "’", with: "'")
            .replacingOccurrences(of: #"\.(?=\s|$)"#, with: "。", options: .regularExpression)
        var clauses = label.components(separatedBy: punctuation)
            .map { $0.split(whereSeparator: \.isWhitespace).joined(separator: " ") }.filter { !$0.isEmpty }
        if let first = clauses.first, ["sorry", "oops", "抱歉", "很抱歉"].contains(first) { clauses.removeFirst() }
        return !clauses.isEmpty && clauses.allSatisfy { $0.range(of: pattern, options: .regularExpression) != nil }
    }
}

private struct Snapshot {
    static let sends: Set<String> = ["提交", "发送", "发送消息", "发送提示", "send", "submit", "send message", "send prompt"]
    static let copies: Set<String> = ["复制回答", "复制回复", "copy response", "copy answer"]
    static let regenerates: Set<String> = ["重新生成", "重新生成回答", "重新生成回复", "regenerate", "regenerate response", "regenerate answer"]
    static let removal = ["移除", "删除附件", "删除文件", "删除图片", "取消上传", "remove", "delete attachment", "delete file", "cancel upload"]

    let window: Element
    let markers: [String]
    var rows = [Element]()
    var headingRows = [Int]()
    var sequence = [Int]()
    var mentions = Set<Int>()
    var fields = [Element]()
    var send = [Element]()
    var copy = Set<Int>()
    var regen = Set<Int>()
    var parts = [String]()
    var busy = false
    var blocked = false
    var chat = false
    private var visited = 0
    private var answerActionAlert = false
    private var answerText: String? = ""

    init(_ window: Element, markers: [String], collect: Bool) throws {
        self.window = window
        self.markers = markers
        try scan(window, row: -1, depth: 0, collect: collect)
        if answerActionAlert || answerText.map(UIAlert.matches) == true { throw Failure.ui_alert }
        answerText = nil
    }

    private func followsPrompt(_ row: Int) -> Bool {
        guard let prompt = headingRows.last, prompt >= 0 else { return false }
        return row == prompt + 1
    }

    private mutating func notice(_ value: String, row: Int, action: Bool) throws {
        if row < 0 {
            if UIAlert.matches(value) { throw Failure.ui_alert }
        } else if followsPrompt(row) {
            if action {
                if UIAlert.matches(value) { answerActionAlert = true }
            } else if let current = answerText {
                answerText = current.utf8.count + value.utf8.count < 1024 ? current + "\n" + value : nil
            }
        }
    }

    private mutating func heading(_ e: Element, row: Int) throws {
        let labels = try ["AXTitle", "AXValue", "AXDescription"].map { try text(e, $0) }
        if row < 0 {
            if labels.contains(where: UIAlert.matches) { throw Failure.ui_alert }
        } else {
            answerActionAlert = false
            answerText = ""
        }
        let hits = markers.indices.filter { i in labels.contains { $0.contains(markers[i]) } }
        mentions.formUnion(hits)
        let firstLines = labels.map { $0.prefix { !$0.isNewline } }
        headingRows.append(row)
        if hits.count == 1, let i = hits.first, firstLines.contains(Substring(markers[i])) {
            sequence.append(i)
        } else {
            sequence.append(-1)
        }
    }

    private mutating func button(_ e: Element, row: Int, allowAction: Bool) throws {
        let names = Set(try ["AXTitle", "AXDescription", "AXHelp", "AXValue"].map {
            try text(e, $0).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        })
        for name in names { try notice(name, row: row, action: true) }
        if names.contains(where: { $0.hasPrefix("停止") || $0.hasPrefix("stop") }) { busy = true }
        if names.contains(where: { label in Self.removal.contains { label.hasPrefix($0) } }) { blocked = true }
        if !names.isDisjoint(with: ["发起新对话", "新建对话", "新对话", "new chat", "start a new chat"]) { chat = true }
        let submits = !names.isDisjoint(with: Self.sends)
        let copies = !names.isDisjoint(with: Self.copies)
        let regenerates = !names.isDisjoint(with: Self.regenerates)
        guard submits || copies || regenerates, try pressable(e) else { return }
        // Virtualized old actions can have no AXWindow. Only the submit control is pressed.
        if submits {
            guard allowAction, try belongs(e, to: window) else { throw Failure.unsafe_window }
            if row >= 0 || copies || regenerates { blocked = true }
            send.append(e)
        }
        if copies && regenerates { blocked = true }
        if copies { copy.insert(row) }
        if regenerates { regen.insert(row) }
    }

    private mutating func scan(_ e: Element, row parent: Int, depth: Int, collect: Bool,
                               toolbar: Bool = false, inspectText: Bool = true) throws {
        visited += 1
        guard depth <= 48, visited <= 30000 else { throw Failure.ax_unavailable }
        let role = try text(e, "AXRole")
        guard !role.isEmpty else { throw Failure.ax_unavailable }
        try UIAlert.checkSurface(e, role: role)
        if depth == 0, role != "AXWindow" { throw Failure.unsafe_window }
        if ["AXOutline", "AXMenu", "AXMenuBar"].contains(role) { return }
        var inspectChildren = inspectText && !["AXButton", "AXMenuButton", "AXLink"].contains(role)
        var row = parent
        if role == "AXRow" && row < 0 {
            row = rows.count
            rows.append(e)
        }
        switch role {
        case "AXAttachment": blocked = true
        case "AXLink" where row < 0 && inspectText:
            for key in ["AXTitle", "AXDescription", "AXValue"] {
                try notice(text(e, key), row: row, action: true)
            }
        case "AXProgressIndicator": if row < 0 { blocked = true }
        case "AXHeading": try heading(e, row: row)
        case "AXButton", "AXMenuButton": try button(e, row: row, allowAction: role == "AXButton" && !toolbar)
        case "AXTextArea", "AXTextField", "AXStaticText", "AXComboBox":
            if role != "AXStaticText", try writable(e) {
                inspectChildren = false
                let subrole = try text(e, "AXSubrole")
                if row >= 0 || toolbar || role == "AXComboBox" || subrole == "AXSearchField" { blocked = true }
                fields.append(e)
            } else {
                let capture = collect && row == markers.count * 2 - 1 && sequence == Array(markers.indices)
                let inspect = inspectText && (row < 0 || followsPrompt(row))
                if capture || inspect {
                    let value = try text(e, "AXValue")
                    if capture, !value.isEmpty { parts.append(value) }
                    if inspect {
                        var label = value
                        if label.isEmpty { label = try text(e, "AXTitle") }
                        if label.isEmpty { label = try text(e, "AXDescription") }
                        try notice(label, row: row, action: false)
                    }
                }
            }
        default: break
        }
        guard let children = try attribute(e, "AXChildren") else { return }
        guard let elements = children as? [Element] else { throw Failure.ax_unavailable }
        let includeText = collect && !["AXButton", "AXMenuButton", "AXToolbar"].contains(role)
        for child in elements {
            try scan(child, row: row, depth: depth + 1, collect: includeText,
                     toolbar: toolbar || role == "AXToolbar", inspectText: inspectChildren)
        }
    }

    func matches(_ turns: Int) -> Bool {
        sequence == Array(0..<turns) && headingRows == (0..<turns).map { 2 * $0 } && validRows
    }

    var validRows: Bool {
        let end = 2 * sequence.count
        if end == 0 { return rows.isEmpty }
        return (end...end+2).contains(rows.count) && copy.allSatisfy { $0 < end } && regen.allSatisfy { $0 < end }
    }

    var idle: Bool {
        guard !busy, !blocked, fields.count == 1 else { return false }
        if rows.isEmpty { return sequence.isEmpty && copy.isEmpty && regen.isEmpty }
        let last = 2 * sequence.count - 1
        return validRows && headingRows == sequence.indices.map { 2 * $0 }
            && copy.contains(last) && regen.contains(last)
    }

    func usableComposer() throws -> Bool {
        guard idle, try attribute(window, "AXMinimized") as? Bool == false,
              let field = fields.first, try belongs(field, to: window), try writable(field),
              try attribute(field, "AXEnabled") as? Bool != false else { return false }
        return true
    }

    func inputEquals(_ expected: String) throws -> Bool {
        guard fields.count == 1, let value = try attribute(fields[0], "AXValue") as? String else { return false }
        return value.utf8.elementsEqual(expected.utf8)
    }

    func sameChat(as other: Snapshot) -> Bool {
        CFEqual(window, other.window) && sequence == other.sequence && headingRows == other.headingRows
            && rows.count == other.rows.count && mentions == other.mentions
    }
}

private final class Bridge {
    let request: Request
    let app: NSRunningApplication
    let root: Element
    let initialFocus: pid_t
    var focusChanged = false
    var submitted = false
    var originals = [Snapshot]()
    var originalWindows: [Element] { originals.map(\.window) }

    static func apps() -> [NSRunningApplication] {
        NSRunningApplication.runningApplications(withBundleIdentifier: bundleID)
    }

    static func front() -> pid_t { NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1 }

    init(_ request: Request) throws {
        guard AXIsProcessTrusted() else { throw Failure.ax_denied }
        let running = Self.apps()
        guard let app = running.first else { throw Failure.not_running }
        guard running.count == 1 else { throw Failure.ambiguous_app }
        let guest = [kSecGuestAttributePid as String: NSNumber(value: app.processIdentifier)] as CFDictionary
        let rule = "anchor apple generic and identifier \"\(bundleID)\" and certificate leaf[subject.OU] = \"EQHXZ8M8AV\""
        var code: SecCode?
        var requirement: SecRequirement?
        guard SecCodeCopyGuestWithAttributes(nil, guest, [], &code) == errSecSuccess, let code,
              SecRequirementCreateWithString(rule as CFString, [], &requirement) == errSecSuccess, let requirement,
              SecCodeCheckValidity(code, [], requirement) == errSecSuccess else { throw Failure.wrong_app }
        self.app = app
        self.request = request
        initialFocus = Self.front()
        root = AXUIElementCreateApplication(app.processIdentifier)
        guard AXUIElementSetMessagingTimeout(root, 1) == .success else { throw Failure.ax_unavailable }
    }

    func windows() throws -> [Element] {
        let running = Self.apps()
        guard !app.isTerminated, running.count == 1, running.first?.processIdentifier == app.processIdentifier,
              let windows = try attribute(root, "AXWindows") as? [Element] else { throw Failure.unsafe_window }
        for window in windows {
            var pid: pid_t = 0
            guard AXUIElementGetPid(window, &pid) == .success, pid == app.processIdentifier else { throw Failure.wrong_app }
            try UIAlert.checkSurface(window, role: text(window, "AXRole"))
        }
        return windows
    }

    func observeFocus() {
        if Self.front() != initialFocus { focusChanged = true }
    }

    func requireBackground() throws {
        observeFocus()
        let front = Self.front()
        // newchat may activate Gemini even with activates=false.
        guard initialFocus > 0, front == initialFocus || (request.op == .ask && front == app.processIdentifier)
        else { throw Failure.focus_changed }
    }

    func snapshots(collect: Bool = false, last target: Element? = nil) throws -> [Snapshot] {
        var list = try windows()
        if let target, let index = list.firstIndex(where: { CFEqual($0, target) }) {
            let pinned = list.remove(at: index)
            list.append(pinned)
        }
        let views = try list.map { try Snapshot($0, markers: request.markers, collect: collect) }
        guard sameWindows(list, try windows()) else { throw Failure.unsafe_window }
        if let target, !list.contains(where: { CFEqual($0, target) }) { throw Failure.unsafe_window }
        observeFocus()
        return views
    }

    func checkOriginals(_ views: [Snapshot]) throws {
        guard sameWindows(views.map(\.window), originalWindows) else { throw Failure.unsafe_window }
        for view in views {
            guard view.mentions.isEmpty else { throw Failure.marker_conflict }
            if !view.chat && view.rows.isEmpty && (try? attribute(view.window, "AXMain") as? Bool) != true { continue }
            guard view.chat, view.idle, view.send.isEmpty, try view.inputEquals("") else { throw Failure.unsafe_composer }
            guard originals.contains(where: { view.sameChat(as: $0) }) else { throw Failure.conversation_changed }
        }
    }

    func openNewChat() throws {
        originals = try snapshots()
        try checkOriginals(originals)
        guard let location = app.bundleURL, Bundle(url: location)?.bundleIdentifier == bundleID,
              let link = URL(string: "googlegemini://newchat") else { throw Failure.wrong_app }
        let config = NSWorkspace.OpenConfiguration()
        config.activates = false
        config.createsNewApplicationInstance = false
        config.promptsUserIfNeeded = false
        let opened = DispatchSemaphore(value: 0)
        let pid = app.processIdentifier
        pause(0.35)
        try checkOriginals(snapshots())
        try requireBackground()
        NSWorkspace.shared.open([link], withApplicationAt: location, configuration: config) { target, error in
            if error == nil, target?.processIdentifier == pid, target?.bundleIdentifier == bundleID { opened.signal() }
        }
        let deadline = DispatchTime.now() + .seconds(8)
        while opened.wait(timeout: .now()) != .success {
            guard DispatchTime.now() < deadline else { throw Failure.new_chat_failed }
            pause(0.1)
            _ = try snapshots()
            try requireBackground()
        }
        while DispatchTime.now() < deadline {
            pause(0.35)
            let current = try snapshots()
            try requireBackground()
            if let candidate = try? select(current), candidate.idle, candidate.matches(0),
               try candidate.inputEquals("") { return }
        }
        throw Failure.new_chat_unconfirmed
    }

    func select(_ views: [Snapshot]) throws -> Snapshot {
        if request.op == .ask {
            let active = try views.filter { try attribute($0.window, "AXMain") as? Bool == true }
            guard active.count == 1, let new = active.first, new.chat, new.matches(0),
                  new.mentions.isEmpty else { throw Failure.new_chat_unconfirmed }
            let others = views.filter { !CFEqual($0.window, new.window) }
            guard sameWindows(others.map(\.window), originalWindows.filter { !CFEqual($0, new.window) })
            else { throw Failure.unsafe_window }
            return new
        }
        let candidates = views.filter { !$0.mentions.isEmpty }
        guard let target = candidates.first else { throw Failure.conversation_not_found }
        guard candidates.count == 1 else { throw Failure.marker_conflict }
        return target
    }

    func composer(draft: String, previous: Snapshot? = nil) throws -> Snapshot {
        let view = try select(snapshots(last: previous?.window))
        guard view.matches(request.markers.count - 1), !view.mentions.contains(request.markers.count - 1)
        else { throw Failure.conversation_changed }
        guard view.send.count == (draft.isEmpty ? 0 : 1), try view.usableComposer(),
              let field = view.fields.first else { throw Failure.unsafe_composer }
        if let previous {
            guard view.sameChat(as: previous), CFEqual(field, previous.fields[0]) else { throw Failure.conversation_changed }
            if let button = previous.send.first {
                guard let current = view.send.first, CFEqual(button, current) else { throw Failure.draft_unconfirmed }
            }
        }
        if let button = view.send.first {
            guard try belongs(button, to: view.window), try pressable(button) else { throw Failure.draft_unconfirmed }
        }
        try requireBackground()
        guard try view.inputEquals(draft) else { throw Failure.draft_unconfirmed }
        return view
    }

    func submit() throws -> Element {
        try requireBackground()
        if request.op == .ask { try openNewChat() }
        let candidate = try composer(draft: "")
        pause(0.45)
        let blank = try composer(draft: "", previous: candidate)
        guard AXUIElementSetAttributeValue(blank.fields[0], "AXValue" as CFString, request.draft as CFString) == .success
        else { throw Failure.draft_unconfirmed }
        pause(0.8)
        let filled = try composer(draft: request.draft, previous: blank)
        let final = try composer(draft: request.draft, previous: filled)
        submitted = true
        Output.timeout(after: 105, submitted: true)
        guard AXUIElementPerformAction(final.send[0], "AXPress" as CFString) == .success
        else { throw Failure.submission_uncertain }
        return final.window
    }

    func reply(in window: Element?) throws -> JSON {
        var pinned = window
        var stopSeen = false
        var previous: String?
        if submitted { pause(0.45) }
        while true {
            let views = try snapshots(collect: true, last: pinned)
            let candidates = views.filter { !$0.mentions.isEmpty }
            guard candidates.count <= 1 else { throw Failure.marker_conflict }
            if let pinned, !views.contains(where: { CFEqual($0.window, pinned) }) { throw Failure.unsafe_window }
            if let target = candidates.first {
                if let pinned, !CFEqual(target.window, pinned) { throw Failure.conversation_changed }
                pinned = target.window
            }
            var current: String?
            if let pinned, let view = views.first(where: { CFEqual($0.window, pinned) }) {
                if view.busy { stopSeen = true }
                if view.matches(request.markers.count), view.idle, view.send.isEmpty, try view.inputEquals("") {
                    let answer = view.parts.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
                    if !answer.isEmpty {
                        if let previous, previous.utf8.elementsEqual(answer.utf8) {
                            observeFocus()
                            return ["ok": true, "answer": answer, "stop_seen": stopSeen, "focus_changed": focusChanged]
                        }
                        current = answer
                    }
                }
            }
            previous = current
            pause(0.5)
        }
    }

    func run() throws -> JSON {
        if request.op == .read {
            Output.timeout(after: 4, submitted: false)
            return try reply(in: nil)
        }
        let fd = open(#filePath, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw Failure.busy }
        defer { close(fd) }
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw Failure.busy }
        let window = try submit()
        return try reply(in: window)
    }
}

private var bridge: Bridge?
do {
    let request = try Request()
    if request.op == .health {
        var status: JSON = ["ok": true, "ax": AXIsProcessTrusted(), "running": !Bridge.apps().isEmpty, "ready": false]
        do {
            let probe = try Bridge(request)
            probe.originals = try probe.snapshots()
            try probe.checkOriginals(probe.originals)
            guard try probe.originals.contains(where: { try $0.chat && $0.usableComposer() })
            else { throw Failure.unsafe_window }
            status["ready"] = true
        } catch { status["reason"] = (error as? Failure)?.rawValue ?? "internal_error" }
        Output.finish(status)
    }
    let executor = try Bridge(request)
    bridge = executor
    Output.finish(try executor.run())
} catch {
    Output.fail(error as? Failure ?? .internal_error, submitted: bridge?.submitted ?? false)
}
