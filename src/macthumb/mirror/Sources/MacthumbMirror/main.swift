import AppKit

// Wire protocol with the macthumb MCP server: one JSON object per line over the
// Unix socket passed as --socket.
//   server -> app: frame {jpeg (base64), width, height in screen points}
//                  action {action, x?, y?, text?, bundle_id?}, done, refused {action}
//   app -> server: pause, resume
// When the socket closes the session is over and the app quits.

enum Mode {
    case idle, working, paused

    var color: NSColor {
        switch self {
        case .idle: return NSColor(srgbRed: 0.56, green: 0.56, blue: 0.58, alpha: 1)
        case .working: return NSColor(srgbRed: 1.0, green: 0.36, blue: 0.09, alpha: 1)
        case .paused: return NSColor(srgbRed: 1.0, green: 0.23, blue: 0.19, alpha: 1)
        }
    }
}

let korean = Locale.preferredLanguages.first?.hasPrefix("ko") ?? false

func localized(_ ko: String, _ en: String) -> String { korean ? ko : en }

func describe(_ message: [String: Any]) -> String {
    let action = message["action"] as? String ?? ""
    switch action {
    case "screenshot": return localized("화면을 보고 있어요", "Looking at the screen")
    case "ui_tree": return localized("화면 글자를 읽고 있어요", "Reading the screen")
    case "open_app":
        let app = message["bundle_id"] as? String ?? ""
        return localized("앱을 여는 중: \(app)", "Opening \(app)")
    case "home": return localized("홈 화면으로 가는 중", "Going to the home screen")
    case "tap":
        let x = Int(message["x"] as? Double ?? 0), y = Int(message["y"] as? Double ?? 0)
        return localized("(\(x), \(y)) 위치를 누르는 중", "Tapping at (\(x), \(y))")
    case "type_text": return localized("글자를 입력하는 중", "Typing")
    default: return action
    }
}

final class Link {
    private let handle: FileHandle
    private var buffer = Data()
    var onMessage: (([String: Any]) -> Void)?
    var onClose: (() -> Void)?

    init?(path: String) {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return nil }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8)
        guard bytes.count < MemoryLayout.size(ofValue: address.sun_path) else {
            close(fd)
            return nil
        }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        let connected = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard connected == 0 else {
            close(fd)
            return nil
        }
        handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    }

    func start() {
        handle.readabilityHandler = { [weak self] handle in
            let chunk = handle.availableData
            DispatchQueue.main.async { self?.receive(chunk) }
        }
    }

    private func receive(_ chunk: Data) {
        if chunk.isEmpty {
            handle.readabilityHandler = nil
            onClose?()
            return
        }
        buffer.append(chunk)
        while let newline = buffer.firstIndex(of: 0x0A) {
            let line = Data(buffer[buffer.startIndex..<newline])
            buffer.removeSubrange(buffer.startIndex...newline)
            if let message = try? JSONSerialization.jsonObject(with: line) as? [String: Any] {
                onMessage?(message)
            }
        }
    }

    func send(_ type: String) {
        guard var data = try? JSONSerialization.data(withJSONObject: ["type": type]) else { return }
        data.append(0x0A)
        try? handle.write(contentsOf: data)
    }
}

final class PhoneView: NSView {
    var screenImage: NSImage? { didSet { needsDisplay = true } }
    var screenSize = CGSize(width: 390, height: 844)
    private var taps: [(point: CGPoint, released: Date?)] = []
    private var bubble: (text: String, released: Date?)?
    private var animation: Timer?

    private let tapLife: TimeInterval = 1.2
    private let bubbleLife: TimeInterval = 3.0

    override var isFlipped: Bool { true }

    func showTap(x: Double, y: Double) {
        taps.append((CGPoint(x: x, y: y), nil))
        animate()
    }

    func showTyping(_ text: String) {
        bubble = (text.count > 80 ? String(text.prefix(80)) + "…" : text, nil)
        animate()
    }

    func release() {
        let now = Date()
        taps = taps.map { ($0.point, $0.released ?? now) }
        if let current = bubble, current.released == nil { bubble = (current.text, now) }
        animate()
    }

    private func fade(_ released: Date?, over life: TimeInterval) -> Double {
        guard let released else { return 0 }
        return Date().timeIntervalSince(released) / life
    }

    private func animate() {
        needsDisplay = true
        guard animation == nil else { return }
        animation = Timer.scheduledTimer(withTimeInterval: 1.0 / 30, repeats: true) { [weak self] _ in
            guard let self else { return }
            self.taps.removeAll { self.fade($0.released, over: self.tapLife) >= 1 }
            if let bubble = self.bubble, self.fade(bubble.released, over: self.bubbleLife) >= 1 { self.bubble = nil }
            self.needsDisplay = true
            if self.taps.isEmpty && self.bubble == nil {
                self.animation?.invalidate()
                self.animation = nil
            }
        }
    }

    private var screenRect: CGRect {
        let room = bounds.insetBy(dx: 12, dy: 12)
        let scale = min(room.width / screenSize.width, room.height / screenSize.height)
        let size = CGSize(width: screenSize.width * scale, height: screenSize.height * scale)
        return CGRect(x: bounds.midX - size.width / 2, y: bounds.midY - size.height / 2, width: size.width, height: size.height)
    }

    override func draw(_ dirtyRect: NSRect) {
        let screen = screenRect
        let scale = screen.width / screenSize.width
        let radius = 48 * scale

        NSColor.black.setFill()
        NSBezierPath(roundedRect: screen.insetBy(dx: -8, dy: -8), xRadius: radius + 8, yRadius: radius + 8).fill()

        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(roundedRect: screen, xRadius: radius, yRadius: radius).addClip()
        if let screenImage {
            screenImage.draw(in: screen, from: .zero, operation: .copy, fraction: 1, respectFlipped: true, hints: nil)
        } else {
            NSColor(white: 0.1, alpha: 1).setFill()
            screen.fill()
            let note = NSAttributedString(
                string: localized("폰 화면을 기다리는 중", "Waiting for the phone screen"),
                attributes: [.font: NSFont.systemFont(ofSize: 13), .foregroundColor: NSColor(white: 0.6, alpha: 1)]
            )
            let size = note.size()
            note.draw(at: CGPoint(x: screen.midX - size.width / 2, y: screen.midY - size.height / 2))
        }

        let accent = Mode.working.color
        for tap in taps {
            let age = fade(tap.released, over: tapLife)
            guard age < 1 else { continue }
            let center = CGPoint(x: screen.minX + tap.point.x * scale, y: screen.minY + tap.point.y * scale)
            let r = (20 + 16 * age) * scale
            let ring = NSBezierPath(ovalIn: CGRect(x: center.x - r, y: center.y - r, width: r * 2, height: r * 2))
            accent.withAlphaComponent(0.25 * (1 - age)).setFill()
            ring.fill()
            accent.withAlphaComponent(1 - age).setStroke()
            ring.lineWidth = 3
            ring.stroke()
        }

        if let bubble, fade(bubble.released, over: bubbleLife) < 1 {
            let text = NSAttributedString(
                string: bubble.text,
                attributes: [.font: NSFont.systemFont(ofSize: 14, weight: .medium), .foregroundColor: NSColor.white]
            )
            let maxWidth = screen.width - 48
            let box = text.boundingRect(with: CGSize(width: maxWidth, height: 200), options: [.usesLineFragmentOrigin])
            let pad: CGFloat = 10
            let frame = CGRect(
                x: screen.midX - (box.width + pad * 2) / 2,
                y: screen.maxY - screen.height * 0.38,
                width: box.width + pad * 2,
                height: box.height + pad * 2
            )
            NSColor(white: 0.1, alpha: 0.85).setFill()
            NSBezierPath(roundedRect: frame, xRadius: 14, yRadius: 14).fill()
            text.draw(with: frame.insetBy(dx: pad, dy: pad), options: [.usesLineFragmentOrigin])
        }
        NSGraphicsContext.restoreGraphicsState()
    }
}

final class MirrorApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let link: Link
    private let phone = PhoneView()
    private let status = NSTextField(labelWithString: "")
    private let pauseButton = NSButton()
    private var window: NSWindow!
    private var sessionOver = false
    private var lastLine = localized("에이전트를 기다리는 중", "Waiting for the agent")
    private var mode = Mode.idle { didSet { render() } }

    init(link: Link) {
        self.link = link
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        buildWindow()
        link.onMessage = { [weak self] in self?.handle($0) }
        link.onClose = { [weak self] in
            self?.sessionOver = true
            NSApp.terminate(nil)
        }
        link.start()
        render()
        window.orderFrontRegardless()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        window.makeKeyAndOrderFront(nil)
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        // A person quitting the window means "stop touching my phone".
        if !sessionOver { link.send("pause") }
        return .terminateNow
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if mode != .paused { togglePause() }
        window.orderOut(nil)
        return false
    }

    private func buildMenu() {
        let menu = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: localized("macthumb 종료", "Quit macthumb"), action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        menu.addItem(appItem)
        NSApp.mainMenu = menu
    }

    private func buildWindow() {
        status.lineBreakMode = .byTruncatingTail
        status.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        pauseButton.bezelStyle = .rounded
        pauseButton.controlSize = .large
        pauseButton.target = self
        pauseButton.action = #selector(togglePause)

        let stack = NSStackView(views: [phone, status, pauseButton])
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 10
        stack.edgeInsets = NSEdgeInsets(top: 8, left: 16, bottom: 16, right: 16)
        phone.translatesAutoresizingMaskIntoConstraints = false
        phone.setContentHuggingPriority(.defaultLow, for: .vertical)
        NSLayoutConstraint.activate([
            phone.widthAnchor.constraint(equalTo: stack.widthAnchor, constant: -32),
            status.widthAnchor.constraint(lessThanOrEqualTo: stack.widthAnchor, constant: -32),
        ])

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 340, height: 760),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "macthumb"
        window.contentView = stack
        window.contentMinSize = NSSize(width: 240, height: 480)
        window.isReleasedWhenClosed = false
        window.delegate = self
        if let visible = NSScreen.main?.visibleFrame {
            window.setFrameTopLeftPoint(NSPoint(x: visible.maxX - 360, y: visible.maxY - 20))
        }
    }

    @objc private func togglePause() {
        if mode == .paused {
            link.send("resume")
            lastLine = localized("에이전트를 기다리는 중", "Waiting for the agent")
            mode = .idle
        } else {
            link.send("pause")
            lastLine = localized("멈춤: 에이전트가 폰을 조작할 수 없어요", "Paused: the agent cannot use the phone")
            mode = .paused
        }
    }

    private func handle(_ message: [String: Any]) {
        switch message["type"] as? String {
        case "frame":
            guard let encoded = message["jpeg"] as? String,
                  let data = Data(base64Encoded: encoded),
                  let image = NSImage(data: data) else { return }
            if let width = message["width"] as? Double, let height = message["height"] as? Double {
                phone.screenSize = CGSize(width: width, height: height)
            }
            phone.screenImage = image
        case "action":
            lastLine = describe(message)
            if message["action"] as? String == "tap", let x = message["x"] as? Double, let y = message["y"] as? Double {
                phone.showTap(x: x, y: y)
            }
            if message["action"] as? String == "type_text", let text = message["text"] as? String {
                phone.showTyping(text)
            }
            if mode != .paused { mode = .working } else { render() }
        case "done":
            phone.release()
            if mode != .paused { mode = .idle }
        case "refused":
            lastLine = localized("멈춤 상태라 에이전트의 조작을 막았어요", "Paused, so the agent's action was blocked")
            render()
        default:
            break
        }
    }

    private func render() {
        let text = NSMutableAttributedString(string: "● ", attributes: [.foregroundColor: mode.color])
        text.append(NSAttributedString(string: lastLine, attributes: [.foregroundColor: NSColor.labelColor]))
        text.addAttribute(.font, value: NSFont.systemFont(ofSize: 13), range: NSRange(location: 0, length: text.length))
        status.attributedStringValue = text
        pauseButton.title = mode == .paused ? localized("재개", "Resume") : localized("멈춤", "Pause")
        NSApp.applicationIconImage = dockIcon(mode.color)
    }
}

func dockIcon(_ dot: NSColor) -> NSImage {
    NSImage(size: NSSize(width: 256, height: 256), flipped: false) { rect in
        let tile = rect.insetBy(dx: 24, dy: 24)
        NSColor(white: 0.12, alpha: 1).setFill()
        NSBezierPath(roundedRect: tile, xRadius: 46, yRadius: 46).fill()
        let body = CGRect(x: rect.midX - 42, y: rect.midY - 76, width: 84, height: 152)
        let outline = NSBezierPath(roundedRect: body, xRadius: 18, yRadius: 18)
        outline.lineWidth = 8
        NSColor.white.setStroke()
        outline.stroke()
        let badge = CGRect(x: tile.maxX - 76, y: tile.minY + 4, width: 72, height: 72)
        NSColor.white.setFill()
        NSBezierPath(ovalIn: badge).fill()
        dot.setFill()
        NSBezierPath(ovalIn: badge.insetBy(dx: 9, dy: 9)).fill()
        return true
    }
}

signal(SIGPIPE, SIG_IGN)
let arguments = CommandLine.arguments
guard let flag = arguments.firstIndex(of: "--socket"), flag + 1 < arguments.count,
      let link = Link(path: arguments[flag + 1]) else {
    FileHandle.standardError.write(Data("usage: MacthumbMirror --socket <path to the macthumb socket>\n".utf8))
    exit(2)
}
let app = NSApplication.shared
let delegate = MirrorApp(link: link)
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
