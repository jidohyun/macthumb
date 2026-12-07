import AppKit
import CoreBluetooth

// Wire protocol with the macthumb MCP server: one JSON object per line over the
// Unix socket passed as --socket.
//   server -> app: frame {jpeg (base64), width, height in screen points}
//                  action {action, x?, y?, text?, bundle_id?}, done, refused {action}
//                  phone {link: "usb" | "wifi" | null when the phone cannot be reached}
//                  with --bluetooth: hid {id, reports: [[hex report, ms to wait after it]]}, connect, cancel
//                  with --airplay: capture {id}; with --bluetooth or --airplay: read {id, jpeg?}
//   app -> server: hello {pid}, pause, resume
//                  with --bluetooth: bluetooth {state}, hid-done {id, error or null},
//                  and what the person does on the phone screen: tap {x, y, width, height in points}, key {code, modifiers}
//                  with --airplay: captured {id, jpeg, width, height, age_ms} or {id, error},
//                  texts {id, items: [{text, x, y}]} or {id, error}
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
        send(["type": type])
    }

    func send(_ message: [String: Any]) {
        guard var data = try? JSONSerialization.data(withJSONObject: message) else { return }
        data.append(0x0A)
        try? handle.write(contentsOf: data)
    }
}

// Window geometry, after the Device Hub window in Xcode: a bar with the window
// buttons and the device name on top, the phone below it, nothing else.
enum Layout {
    static let bar: CGFloat = 48
    static let corner: CGFloat = 34
    static let pad: CGFloat = 10
    static let bezel: CGFloat = 0.03 // of the device width
    static let minWidth: CGFloat = 220

    private static func deviceRatio(_ screen: CGSize) -> CGFloat {
        (1 - 2 * bezel) * screen.height / screen.width + 2 * bezel
    }

    static func height(forWidth width: CGFloat, screen: CGSize) -> CGFloat {
        bar + pad + (width - 2 * pad) * deviceRatio(screen)
    }

    static func width(forHeight height: CGFloat, screen: CGSize) -> CGFloat {
        (height - bar - pad) / deviceRatio(screen) + 2 * pad
    }

    static func screenRadius(_ screenWidth: CGFloat) -> CGFloat { screenWidth * 0.14 }
}

final class PhoneView: NSView {
    var screenImage: NSImage? { didSet { needsDisplay = true } }
    var screenSize = CGSize(width: 390, height: 844)
    // Shown while paused, under any passing toast.
    var pausedNote: String? { didSet { needsDisplay = true } }
    // Covers the dimmed screen while the phone is unplugged or coming back.
    var cover: (title: String, detail: String)? { didSet { needsDisplay = true } }
    // A standing banner, e.g. how to connect Bluetooth; paused notes and toasts go over it.
    var hint: String? { didSet { needsDisplay = true } }
    // Set with --bluetooth: the person's clicks and keys on the phone screen go to the phone.
    var onTap: ((CGPoint) -> Void)?
    var onKey: ((Int, [String]) -> Void)?
    private var pressed: CGPoint?
    private var taps: [(point: CGPoint, released: Date?)] = []
    private var bubble: (text: String, released: Date?)?
    private var toast: (text: String, color: NSColor, released: Date?)?
    private var animation: Timer?

    private let tapLife: TimeInterval = 1.2
    private let bubbleLife: TimeInterval = 3.0
    private let toastLife: TimeInterval = 2.5

    override var isFlipped: Bool { true }
    override var acceptsFirstResponder: Bool { onKey != nil }

    func showTap(x: Double, y: Double) {
        taps.append((CGPoint(x: x, y: y), nil))
        animate()
    }

    private func phonePoint(_ event: NSEvent) -> CGPoint? {
        let point = convert(event.locationInWindow, from: nil)
        let screen = screenRect
        guard screen.contains(point) else { return nil }
        let scale = screen.width / screenSize.width
        return CGPoint(x: (point.x - screen.minX) / scale, y: (point.y - screen.minY) / scale)
    }

    // A click on the screen taps the phone; anywhere else it drags the window as before.
    override func mouseDown(with event: NSEvent) {
        guard onTap != nil, let point = phonePoint(event) else { return super.mouseDown(with: event) }
        pressed = point
    }

    override func mouseUp(with event: NSEvent) {
        guard let start = pressed else { return super.mouseUp(with: event) }
        pressed = nil
        guard let point = phonePoint(event), hypot(point.x - start.x, point.y - start.y) < 10 else { return }
        taps.append((point, Date()))
        animate()
        onTap?(point)
    }

    override func keyDown(with event: NSEvent) {
        guard let onKey else { return super.keyDown(with: event) }
        let names: [(NSEvent.ModifierFlags, String)] = [(.shift, "shift"), (.control, "control"), (.option, "option"), (.command, "command")]
        onKey(Int(event.keyCode), names.filter { event.modifierFlags.contains($0.0) }.map(\.1))
    }

    // Caps lock is the 한/영 key on Korean Macs; it switches the phone keyboard's language.
    override func flagsChanged(with event: NSEvent) {
        guard let onKey, event.keyCode == 57 else { return super.flagsChanged(with: event) }
        onKey(57, [])
    }

    func showTyping(_ text: String) {
        bubble = (text.count > 80 ? String(text.prefix(80)) + "…" : text, nil)
        animate()
    }

    // A toast stays until release() when untilDone, otherwise it fades on its own.
    func showToast(_ text: String, color: NSColor, untilDone: Bool) {
        toast = (text, color, untilDone ? nil : Date())
        animate()
    }

    func release() {
        let now = Date()
        taps = taps.map { ($0.point, $0.released ?? now) }
        if let current = bubble, current.released == nil { bubble = (current.text, now) }
        if let current = toast, current.released == nil { toast = (current.text, current.color, now) }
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
            if let toast = self.toast, self.fade(toast.released, over: self.toastLife) >= 1 { self.toast = nil }
            self.needsDisplay = true
            if self.taps.isEmpty && self.bubble == nil && self.toast == nil {
                self.animation?.invalidate()
                self.animation = nil
            }
        }
    }

    private var screenRect: CGRect {
        let room = bounds.insetBy(dx: bounds.width * Layout.bezel, dy: bounds.width * Layout.bezel)
        let scale = min(room.width / screenSize.width, room.height / screenSize.height)
        let size = CGSize(width: screenSize.width * scale, height: screenSize.height * scale)
        return CGRect(x: bounds.midX - size.width / 2, y: bounds.midY - size.height / 2, width: size.width, height: size.height)
    }

    override func draw(_ dirtyRect: NSRect) {
        let screen = screenRect
        let scale = screen.width / screenSize.width
        let radius = Layout.screenRadius(screen.width)
        let bezel = screen.minX - bounds.minX

        // Titanium edge, then the black bezel around the screen.
        NSColor(white: 0.36, alpha: 1).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: radius + bezel, yRadius: radius + bezel).fill()
        NSColor.black.setFill()
        let inner = bounds.insetBy(dx: 1.5, dy: 1.5)
        NSBezierPath(roundedRect: inner, xRadius: radius + bezel - 1.5, yRadius: radius + bezel - 1.5).fill()

        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(roundedRect: screen, xRadius: radius, yRadius: radius).addClip()
        if let screenImage {
            screenImage.draw(in: screen, from: .zero, operation: .copy, fraction: 1, respectFlipped: true, hints: nil)
        } else {
            NSColor(white: 0.1, alpha: 1).setFill()
            screen.fill()
            if cover == nil {
                let note = NSAttributedString(
                    string: localized("폰 화면을 기다리는 중", "Waiting for the phone screen"),
                    attributes: [.font: NSFont.systemFont(ofSize: 13), .foregroundColor: NSColor(white: 0.6, alpha: 1)]
                )
                let size = note.size()
                note.draw(at: CGPoint(x: screen.midX - size.width / 2, y: screen.midY - size.height / 2))
            }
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

        if let toast, fade(toast.released, over: toastLife) < 1 {
            // Hold for most of the life, then fade out.
            let age = fade(toast.released, over: toastLife)
            drawToast(toast.text, color: toast.color, alpha: age < 0.7 ? 1 : (1 - age) / 0.3, in: screen, scale: scale)
        } else if let pausedNote {
            drawToast(pausedNote, color: Mode.paused.color, alpha: 1, in: screen, scale: scale)
        } else if let hint {
            drawToast(hint, color: Mode.idle.color, alpha: 1, in: screen, scale: scale)
        }
        if let cover {
            drawCover(cover, in: screen)
        }
        NSGraphicsContext.restoreGraphicsState()
    }

    private func drawCover(_ cover: (title: String, detail: String), in screen: CGRect) {
        NSColor(white: 0.05, alpha: 0.6).setFill()
        screen.fill()
        let centered = NSMutableParagraphStyle()
        centered.alignment = .center
        let text = NSMutableAttributedString(string: cover.title + "\n", attributes: [
            .font: NSFont.systemFont(ofSize: 17, weight: .semibold), .foregroundColor: NSColor.white,
        ])
        text.append(NSAttributedString(string: cover.detail, attributes: [
            .font: NSFont.systemFont(ofSize: 13), .foregroundColor: NSColor(white: 1, alpha: 0.75),
        ]))
        centered.paragraphSpacing = 6
        text.addAttribute(.paragraphStyle, value: centered, range: NSRange(location: 0, length: text.length))
        let width = screen.width - 32
        let box = text.boundingRect(with: CGSize(width: width, height: screen.height), options: [.usesLineFragmentOrigin])
        text.draw(with: CGRect(x: screen.midX - width / 2, y: screen.midY - box.height / 2, width: width, height: box.height), options: [.usesLineFragmentOrigin])
    }

    // A translucent capsule under the status bar, like a system banner.
    private func drawToast(_ message: String, color: NSColor, alpha: Double, in screen: CGRect, scale: CGFloat) {
        let font = NSFont.systemFont(ofSize: 12.5, weight: .medium)
        let text = NSMutableAttributedString(string: "● ", attributes: [.foregroundColor: color.withAlphaComponent(alpha)])
        text.append(NSAttributedString(string: message, attributes: [.foregroundColor: NSColor.white.withAlphaComponent(alpha)]))
        text.addAttribute(.font, value: font, range: NSRange(location: 0, length: text.length))
        let maxWidth = screen.width - 32
        let box = text.boundingRect(with: CGSize(width: maxWidth - 28, height: 60), options: [.usesLineFragmentOrigin])
        let frame = CGRect(
            x: screen.midX - (box.width + 28) / 2,
            y: screen.minY + 58 * scale,
            width: box.width + 28,
            height: box.height + 14
        )
        NSColor(white: 0.08, alpha: 0.8 * alpha).setFill()
        NSBezierPath(roundedRect: frame, xRadius: frame.height / 2, yRadius: frame.height / 2).fill()
        text.draw(with: frame.insetBy(dx: 14, dy: 7), options: [.usesLineFragmentOrigin])
    }
}

// The pause switch: a small rounded word button that turns red while paused.
final class PauseButton: NSButton {
    var paused = false {
        didSet {
            title = paused ? localized("재개", "Resume") : localized("멈춤", "Pause")
            toolTip = paused
                ? localized("에이전트 조작 다시 허용", "Let the agent control the phone again")
                : localized("에이전트 조작 멈추기", "Stop the agent from controlling the phone")
            needsDisplay = true
        }
    }

    private var label: NSAttributedString {
        NSAttributedString(string: title, attributes: [
            .font: NSFont.systemFont(ofSize: 12, weight: paused ? .semibold : .medium),
            .foregroundColor: paused ? NSColor.white : NSColor.labelColor,
        ])
    }

    override var intrinsicContentSize: NSSize { NSSize(width: ceil(label.size().width) + 20, height: 20) }

    override func draw(_ dirtyRect: NSRect) {
        let fill = paused ? Mode.paused.color : NSColor.labelColor.withAlphaComponent(0.12)
        (isHighlighted ? fill.blended(withFraction: 0.25, of: .black) ?? fill : fill).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: bounds.height / 2, yRadius: bounds.height / 2).fill()
        let text = label, size = text.size()
        text.draw(at: NSPoint(x: bounds.midX - size.width / 2, y: bounds.midY - size.height / 2))
    }
}

final class TopBar: NSView {
    let lights: [NSButton]
    let pauseButton = PauseButton()
    let shotButton = NSButton()
    var subtitle = NSAttributedString() { didSet { needsDisplay = true } }
    private var hoveringLights = false

    override var isFlipped: Bool { true }

    override init(frame: NSRect) {
        let mask: NSWindow.StyleMask = [.titled, .closable, .miniaturizable, .resizable]
        lights = [.closeButton, .miniaturizeButton, .zoomButton].compactMap { NSWindow.standardWindowButton($0, for: mask) }
        super.init(frame: frame)
        pauseButton.isBordered = false
        pauseButton.paused = false
        shotButton.isBordered = false
        shotButton.imagePosition = .imageOnly
        shotButton.contentTintColor = .labelColor
        shotButton.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 14, weight: .medium)
        shotButton.image = NSImage(systemSymbolName: "camera", accessibilityDescription: nil)
        shotButton.setAccessibilityLabel(localized("스크린샷", "Screenshot"))
        shotButton.toolTip = localized("스크린샷을 데스크톱에 저장", "Save a screenshot to the Desktop")
        (lights + [pauseButton, shotButton]).forEach(addSubview)
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    // Asked by the standard window buttons to decide whether to show their glyphs.
    @objc func _mouseInGroup(_ button: NSButton) -> Bool { hoveringLights }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        trackingAreas.forEach(removeTrackingArea)
        guard let first = lights.first, let last = lights.last else { return }
        addTrackingArea(NSTrackingArea(rect: first.frame.union(last.frame), options: [.mouseEnteredAndExited, .activeAlways], owner: self))
    }

    override func mouseEntered(with event: NSEvent) { setHover(true) }
    override func mouseExited(with event: NSEvent) { setHover(false) }

    private func setHover(_ on: Bool) {
        hoveringLights = on
        lights.forEach { $0.needsDisplay = true }
    }

    private var capsule: CGRect {
        let width = pauseButton.intrinsicContentSize.width + 40
        return CGRect(x: bounds.maxX - 18 - width, y: bounds.midY - 14, width: width, height: 28)
    }

    override func layout() {
        super.layout()
        var x: CGFloat = 20
        for light in lights {
            light.setFrameOrigin(NSPoint(x: x, y: bounds.midY - light.frame.height / 2))
            x += 20
        }
        shotButton.frame = CGRect(x: capsule.maxX - 34, y: capsule.minY, width: 30, height: capsule.height)
        pauseButton.frame = CGRect(origin: NSPoint(x: capsule.minX + 4, y: capsule.midY - 10), size: pauseButton.intrinsicContentSize)
        updateTrackingAreas()
    }

    override func draw(_ dirtyRect: NSRect) {
        NSColor.labelColor.withAlphaComponent(0.08).setFill()
        NSBezierPath(roundedRect: capsule, xRadius: capsule.height / 2, yRadius: capsule.height / 2).fill()

        let left = (lights.last?.frame.maxX ?? 60) + 14
        let room = capsule.minX - 8 - left
        let title = NSAttributedString(string: "iPhone", attributes: [
            .font: NSFont.systemFont(ofSize: 13, weight: .semibold), .foregroundColor: NSColor.labelColor,
        ])
        title.draw(with: CGRect(x: left, y: bounds.midY - 16, width: room, height: 17), options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
        subtitle.draw(with: CGRect(x: left, y: bounds.midY + 1, width: room, height: 15), options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
    }
}

// The rounded shell that is the whole visible window; dragging it moves the window.
final class ShellView: NSView {
    let bar = TopBar()
    let phone = PhoneView()

    override var isFlipped: Bool { true }

    override init(frame: NSRect) {
        super.init(frame: frame)
        addSubview(bar)
        addSubview(phone)
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    override func mouseDown(with event: NSEvent) { window?.performDrag(with: event) }

    override func layout() {
        super.layout()
        bar.frame = CGRect(x: 0, y: 0, width: bounds.width, height: Layout.bar)
        phone.frame = CGRect(x: Layout.pad, y: Layout.bar, width: bounds.width - 2 * Layout.pad, height: bounds.height - Layout.bar - Layout.pad)
        // The shadow of a transparent window follows what was drawn, so redo it after a resize.
        DispatchQueue.main.async { [weak self] in self?.window?.invalidateShadow() }
    }

    override func draw(_ dirtyRect: NSRect) {
        let radius = Layout.corner
        let shell = NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: radius, yRadius: radius)
        NSColor.windowBackgroundColor.setFill()
        shell.fill()
        NSColor.separatorColor.setStroke()
        shell.lineWidth = 1
        shell.stroke()
    }
}

// Borderless so the window is the phone shape, but still able to take key focus.
final class MirrorWindow: NSWindow {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}

final class MirrorApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let link: Link
    private let bluetooth: BluetoothInput?
    private let airplay: AirPlayScreen?
    private let shell = ShellView()
    private var phone: PhoneView { shell.phone }
    private var window: NSWindow!
    private var frameBeforeZoom: NSRect?
    private var sessionOver = false
    // How the server reaches the phone: "usb", "wifi", or nil while it cannot.
    private var phoneLink: String? = "usb"
    private var mode = Mode.idle { didSet { render() } }

    init(link: Link, bluetooth: BluetoothInput?, airplay: AirPlayScreen?) {
        self.link = link
        self.bluetooth = bluetooth
        self.airplay = airplay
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
        link.send(["type": "hello", "pid": Int(ProcessInfo.processInfo.processIdentifier)])
        if let bluetooth {
            phone.onTap = { [weak self] point in
                guard let self else { return }
                let screen = self.phone.screenSize
                self.link.send(["type": "tap", "x": Double(point.x), "y": Double(point.y), "width": Double(screen.width), "height": Double(screen.height)])
            }
            phone.onKey = { [weak self] code, modifiers in self?.link.send(["type": "key", "code": code, "modifiers": modifiers]) }
            bluetooth.onChange = { [weak self] state in
                self?.link.send(["type": "bluetooth", "state": state.rawValue])
                self?.render()
            }
            bluetooth.start()
            window.makeFirstResponder(phone)
        }
        if let airplay {
            airplay.onFrame = { [weak self] image, size in self?.show(NSImage(cgImage: image, size: size), size: size) }
            airplay.onChange = { [weak self] _ in self?.render() }
            airplay.start()
        }
        render()
        window.orderFrontRegardless()
    }

    func applicationWillTerminate(_ notification: Notification) {
        bluetooth?.stop()
        airplay?.stop()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        window.deminiaturize(nil)
        window.makeKeyAndOrderFront(nil)
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        // A person quitting the window means "stop touching my phone".
        if !sessionOver { link.send("pause") }
        return .terminateNow
    }

    // Resizing keeps the phone's proportions, following whichever edge moved more.
    func windowWillResize(_ sender: NSWindow, to frameSize: NSSize) -> NSSize {
        let screen = phone.screenSize
        let fromHeight = Layout.width(forHeight: frameSize.height, screen: screen)
        let current = sender.frame.width
        var width = abs(frameSize.width - current) >= abs(fromHeight - current) ? frameSize.width : fromHeight
        width = max(width, Layout.minWidth)
        frameBeforeZoom = nil
        return NSSize(width: width, height: Layout.height(forWidth: width, screen: screen))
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
        let bar = shell.bar
        let actions: [Selector] = [#selector(hideWindow), #selector(minimizeWindow), #selector(toggleZoom)]
        for (light, action) in zip(bar.lights, actions) {
            light.target = self
            light.action = action
        }
        bar.pauseButton.target = self
        bar.pauseButton.action = #selector(togglePause)
        bar.shotButton.target = self
        bar.shotButton.action = #selector(saveScreenshot)
        bar.shotButton.isEnabled = false

        let width: CGFloat = 340
        window = MirrorWindow(
            contentRect: NSRect(x: 0, y: 0, width: width, height: Layout.height(forWidth: width, screen: phone.screenSize)),
            styleMask: [.borderless, .resizable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        window.title = "macthumb"
        window.isOpaque = false
        window.backgroundColor = .clear
        window.hasShadow = true
        window.contentView = shell
        window.isReleasedWhenClosed = false
        window.delegate = self
        if let visible = NSScreen.main?.visibleFrame {
            window.setFrameTopLeftPoint(NSPoint(x: visible.maxX - width - 20, y: visible.maxY - 20))
        }
    }

    // Keeps the top-left corner and width, fitting the height to the phone.
    private func fitWindow(width: CGFloat) {
        let height = Layout.height(forWidth: width, screen: phone.screenSize)
        let top = window.frame.maxY
        window.setFrame(NSRect(x: window.frame.minX, y: top - height, width: width, height: height), display: true)
    }

    @objc private func hideWindow() {
        if mode != .paused { togglePause() }
        window.orderOut(nil)
    }

    @objc private func minimizeWindow() {
        window.miniaturize(nil)
    }

    // The green button: as tall as the screen allows, and back.
    @objc private func toggleZoom() {
        if let frame = frameBeforeZoom {
            window.setFrame(frame, display: true, animate: true)
            frameBeforeZoom = nil
            return
        }
        guard let visible = window.screen?.visibleFrame else { return }
        let saved = window.frame
        let height = visible.height - 20
        let width = Layout.width(forHeight: height, screen: phone.screenSize)
        let x = min(max(saved.minX, visible.minX), visible.maxX - width)
        window.setFrame(NSRect(x: x, y: visible.maxY - 10 - height, width: width, height: height), display: true, animate: true)
        frameBeforeZoom = saved
    }

    @objc private func togglePause() {
        if mode == .paused {
            link.send("resume")
            phone.pausedNote = nil
            phone.showToast(localized("다시 에이전트가 폰을 쓸 수 있어요", "The agent can use the phone again"), color: Mode.idle.color, untilDone: false)
            mode = .idle
        } else {
            link.send("pause")
            phone.pausedNote = localized("멈춤: 에이전트가 폰을 조작할 수 없어요", "Paused: the agent cannot use the phone")
            mode = .paused
        }
    }

    @objc private func saveScreenshot() {
        guard let image = phone.screenImage,
              let cgImage = image.cgImage(forProposedRect: nil, context: nil, hints: nil),
              let png = NSBitmapImageRep(cgImage: cgImage).representation(using: .png, properties: [:]) else { return }
        let stamp = DateFormatter()
        stamp.dateFormat = "yyyy-MM-dd HH.mm.ss"
        let desktop = FileManager.default.urls(for: .desktopDirectory, in: .userDomainMask)[0]
        let file = desktop.appendingPathComponent("macthumb \(stamp.string(from: Date())).png")
        do {
            try png.write(to: file)
            phone.showToast(localized("데스크톱에 저장했어요", "Saved to the Desktop"), color: Mode.idle.color, untilDone: false)
        } catch {
            phone.showToast(localized("스크린샷을 저장하지 못했어요", "Could not save the screenshot"), color: Mode.paused.color, untilDone: false)
        }
    }

    // A phone screen frame, sized in screen points, from the server or the AirPlay window.
    private func show(_ image: NSImage, size: CGSize?) {
        if let size, size != phone.screenSize {
            phone.screenSize = size
            fitWindow(width: window.frame.width)
        }
        phone.screenImage = image
        shell.bar.shotButton.isEnabled = true
    }

    private func handle(_ message: [String: Any]) {
        switch message["type"] as? String {
        case "frame":
            guard let encoded = message["jpeg"] as? String,
                  let data = Data(base64Encoded: encoded),
                  let image = NSImage(data: data) else { return }
            let width = message["width"] as? Double, height = message["height"] as? Double
            show(image, size: width.flatMap { w in height.map { CGSize(width: w, height: $0) } })
        case "phone":
            let next = message["link"] as? String
            if next == nil {
                phone.release()
                phone.cover = phone.screenImage == nil
                    ? (localized("아이폰을 연결해 주세요", "Connect your iPhone"), localized("USB로 Mac에 꽂아 주세요", "Plug it into this Mac with USB"))
                    : (localized("아이폰 연결이 끊겼어요", "iPhone disconnected"), phoneLink == "wifi"
                        ? localized("같은 Wi-Fi에 다시 연결하거나 USB로 꽂아 주세요", "Bring it back to this Wi-Fi or plug it in with USB")
                        : localized("USB를 다시 꽂아 주세요", "Plug it back in with USB"))
            } else {
                phone.cover = nil
            }
            phoneLink = next
            if next == nil, mode == .working { mode = .idle } else { render() }
        case "action":
            if message["action"] as? String == "tap", let x = message["x"] as? Double, let y = message["y"] as? Double {
                phone.showTap(x: x, y: y)
            }
            if message["action"] as? String == "type_text", let text = message["text"] as? String {
                phone.showTyping(text)
            }
            if mode != .paused {
                phone.showToast(describe(message), color: Mode.working.color, untilDone: true)
                mode = .working
            }
        case "done":
            phone.release()
            if mode != .paused { mode = .idle }
        case "refused":
            phone.pausedNote = localized("멈춤 상태라 에이전트의 조작을 막았어요", "Paused, so the agent's action was blocked")
        case "hid":
            let id = message["id"] as? Int ?? 0
            let steps = (message["reports"] as? [[Any]] ?? []).compactMap { item -> (report: [UInt8], wait: Int)? in
                guard item.count == 2, let hex = item[0] as? String, let wait = item[1] as? Int else { return nil }
                return (stride(from: 0, to: hex.count - 1, by: 2).compactMap { offset in
                    let start = hex.index(hex.startIndex, offsetBy: offset)
                    return UInt8(hex[start...hex.index(after: start)], radix: 16)
                }, wait)
            }
            let reply: (String?) -> Void = { [weak self] error in
                self?.link.send(["type": "hid-done", "id": id, "error": error ?? NSNull()])
            }
            if let bluetooth { bluetooth.send(steps, done: reply) } else { reply("Bluetooth input is not on") }
        case "connect":
            bluetooth?.connect()
        case "cancel":
            bluetooth?.cancel()
        case "capture":
            let id = message["id"] as? Int ?? 0
            if let shot = airplay?.jpeg() {
                link.send(["type": "captured", "id": id, "jpeg": shot.data.base64EncodedString(),
                           "width": Int(shot.size.width), "height": Int(shot.size.height), "age_ms": shot.ageMs])
            } else {
                link.send(["type": "captured", "id": id, "error": "no AirPlay frame yet"])
            }
        case "read":
            let id = message["id"] as? Int ?? 0
            let reply: ([[String: Any]]?) -> Void = { [weak self] items in
                self?.link.send(items.map { ["type": "texts", "id": id, "items": $0] } ?? ["type": "texts", "id": id, "error": "no screen to read"])
            }
            if let encoded = message["jpeg"] as? String, let data = Data(base64Encoded: encoded),
               let image = NSImage(data: data)?.cgImage(forProposedRect: nil, context: nil, hints: nil) {
                recognizeText(image, size: CGSize(width: image.width, height: image.height), done: reply)
            } else if let airplay {
                airplay.readText(done: reply)
            } else {
                reply(nil)
            }
        default:
            break
        }
    }

    private func render() {
        var word: String
        var color = mode.color
        switch mode {
        case .idle: word = localized("대기 중", "Waiting")
        case .working: word = localized("작업 중", "Working")
        case .paused: word = localized("멈춤", "Paused")
        }
        if phoneLink == nil {
            word = localized("연결 끊김", "Disconnected")
            color = Mode.idle.color
        }
        if let phoneLink {
            word += ["wifi": " · Wi-Fi", "airplay": " · AirPlay"][phoneLink] ?? " · USB"
        }
        if let bluetooth, bluetooth.state == .ready { word += localized(" · 블루투스", " · Bluetooth") }
        phone.hint = airplayHint() ?? bluetooth.flatMap(bluetoothHint)
        let subtitle = NSMutableAttributedString(string: "● ", attributes: [.foregroundColor: color])
        subtitle.append(NSAttributedString(string: word, attributes: [.foregroundColor: NSColor.secondaryLabelColor]))
        subtitle.addAttribute(.font, value: NSFont.systemFont(ofSize: 11), range: NSRange(location: 0, length: subtitle.length))
        shell.bar.subtitle = subtitle

        // The word changes width, so the capsule around it is laid out again.
        shell.bar.pauseButton.paused = mode == .paused
        shell.bar.needsLayout = true
        shell.bar.needsDisplay = true
        NSApp.applicationIconImage = dockIcon(color)
    }

    private func airplayHint() -> String? {
        switch airplay?.state {
        case .searching: return localized("아이폰 제어 센터 > 화면 미러링에서 이 Mac을 골라 주세요", "On the iPhone, choose this Mac in Control Center > Screen Mirroring")
        case .denied:
            return localized("시스템 설정 > 개인정보 보호 및 보안 > 화면 및 시스템 오디오 녹음에서 macthumb을 허용해 주세요",
                             "Allow macthumb in System Settings > Privacy & Security > Screen & System Audio Recording")
        case .crowded:
            return localized("AirPlay 창이 여러 개라 어느 것이 이 아이폰인지 알 수 없어요", "More than one AirPlay window has this iPhone's name")
        case .showing, nil: return nil
        }
    }

    private func bluetoothHint(_ bluetooth: BluetoothInput) -> String? {
        switch bluetooth.state {
        case .ready: return nil
        case .connecting: return localized("블루투스로 연결하는 중", "Connecting over Bluetooth")
        case .waiting where !bluetooth.paired:
            return localized("아이폰 설정 > Bluetooth에서 이 Mac을 눌러 주세요", "On the iPhone, tap this Mac in Settings > Bluetooth")
        case .waiting:
            return localized("아이폰을 가까이 두고 잠금을 풀어 주세요", "Keep the iPhone near and unlocked")
        case .off where CBManager.authorization == .denied:
            return localized("시스템 설정 > 개인정보 보호 및 보안 > Bluetooth에서 macthumb을 허용해 주세요",
                             "Allow macthumb in System Settings > Privacy & Security > Bluetooth")
        case .off: return localized("Mac의 블루투스를 켜 주세요", "Turn on Bluetooth on this Mac")
        }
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
    FileHandle.standardError.write(Data("usage: MacthumbMirror --socket <path to the macthumb socket> [--bluetooth <iPhone address>] [--airplay [--phone-name <name>]]\n".utf8))
    exit(2)
}
let bluetooth = arguments.firstIndex(of: "--bluetooth").flatMap { $0 + 1 < arguments.count ? BluetoothInput(target: arguments[$0 + 1]) : nil }
let phoneName = arguments.firstIndex(of: "--phone-name").flatMap { $0 + 1 < arguments.count ? arguments[$0 + 1] : nil }
let airplay = arguments.contains("--airplay") ? phoneName.map { AirPlayScreen(phoneName: $0) } : nil
let app = NSApplication.shared
let delegate = MirrorApp(link: link, bluetooth: bluetooth, airplay: airplay)
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
