import AppKit
import CoreImage
import ScreenCaptureKit
import Vision

// The phone screen without a cable (`macthumb mcp --screen airplay`): the iPhone mirrors itself to
// this Mac's AirPlay receiver, and this captures that window with ScreenCaptureKit. Reading the
// screen's text, for the guard rails and ui_tree, is Vision OCR on the latest frame.
final class AirPlayScreen: NSObject, SCStreamOutput, SCStreamDelegate {
    enum State: String {
        // searching: no AirPlay window titled with the phone's name yet. crowded: more than one, so
        // macthumb cannot tell which is the phone. denied: Screen Recording is not allowed for macthumb.
        case searching, showing, crowded, denied
    }

    static let receivers: Set<String> = ["com.apple.AirPlayUIAgent", "com.apple.controlcenter"]
    // Height over width of Face ID iPhones (2532/1170 to 2622/1206); the mirrored screen is the
    // centered rectangle of this shape inside the window, whatever bars the receiver adds. iPhones
    // with a Home button (16:9) are not supported.
    static let phoneAspect: CGFloat = 2.165

    let phoneName: String

    var onFrame: ((CGImage, CGSize) -> Void)?
    var onChange: ((State) -> Void)?
    private(set) var state = State.searching {
        didSet { if state != oldValue { onChange?(state) } }
    }
    private(set) var latest: (image: CGImage, size: CGSize, at: Date)?
    private var stream: SCStream?
    private var windowSize = CGSize.zero
    private let context = CIContext()
    private let queue = DispatchQueue(label: "macthumb.airplay")
    private var loggedWindows = false
    private var content = CGRect.zero
    private var window = CGSize.zero

    init(phoneName: String) {
        self.phoneName = phoneName
    }

    func start() {
        if !CGPreflightScreenCaptureAccess() { CGRequestScreenCaptureAccess() }
        search()
    }

    // Looks for the receiver's window every two seconds until mirroring starts.
    private func search() {
        guard stream == nil else { return }
        SCShareableContent.getExcludingDesktopWindows(true, onScreenWindowsOnly: true) { [weak self] content, error in
            DispatchQueue.main.async {
                guard let self else { return }
                if error != nil || content == nil {
                    self.state = CGPreflightScreenCaptureAccess() ? .searching : .denied
                } else {
                    let receivers = (content?.windows ?? []).filter(Self.isReceiver)
                    switch Self.pick(receivers.map(\.title), phoneName: self.phoneName) {
                    case .one(let index):
                        self.capture(receivers[index])
                        return
                    case .many:
                        self.state = .crowded
                    case .none:
                        self.state = .searching
                        self.logWindowsOnce(content?.windows ?? [])
                    }
                }
                DispatchQueue.main.asyncAfter(deadline: .now() + 2) { self.search() }
            }
        }
    }

    private static func isReceiver(_ window: SCWindow) -> Bool {
        guard let owner = window.owningApplication?.bundleIdentifier, receivers.contains(owner) else { return false }
        return window.frame.width >= 100 && window.frame.height >= 100 && window.windowLayer == 0
    }

    enum Pick: Equatable {
        case none, one(Int), many
    }

    // With AirPlay open to others on the network, any device could put up a window, so only a
    // title exactly equal to the phone's name counts, and two such windows count as none to trust.
    static func pick(_ titles: [String?], phoneName: String) -> Pick {
        let name = phoneName.trimmingCharacters(in: .whitespaces)
        let matches = titles.indices.filter { titles[$0]?.trimmingCharacters(in: .whitespaces) == name }
        switch matches.count {
        case 0: return .none
        case 1: return .one(matches[0])
        default: return .many
        }
    }

    private func logWindowsOnce(_ windows: [SCWindow]) {
        guard !loggedWindows else { return }
        loggedWindows = true
        let list = windows.prefix(40).map { "\($0.owningApplication?.bundleIdentifier ?? "?") '\($0.title ?? "")' layer=\($0.windowLayer) \(Int($0.frame.width))x\(Int($0.frame.height))" }
        NSLog("macthumb: no AirPlay window yet; on-screen windows: %@", list.joined(separator: ", "))
    }

    private func capture(_ window: SCWindow) {
        self.window = window.frame.size
        content = Self.screenRect(in: window.frame.size)
        windowSize = content.size
        let configuration = SCStreamConfiguration()
        let scale = NSScreen.main?.backingScaleFactor ?? 2
        configuration.width = Int(window.frame.width * scale)
        configuration.height = Int(window.frame.height * scale)
        configuration.minimumFrameInterval = CMTime(value: 1, timescale: 30)
        configuration.showsCursor = false
        configuration.pixelFormat = kCVPixelFormatType_32BGRA
        let stream = SCStream(filter: SCContentFilter(desktopIndependentWindow: window), configuration: configuration, delegate: self)
        do {
            try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        } catch {
            NSLog("macthumb: could not watch the AirPlay window: %@", error.localizedDescription)
            return
        }
        self.stream = stream
        stream.startCapture { [weak self] error in
            DispatchQueue.main.async {
                guard let self else { return }
                if let error {
                    NSLog("macthumb: AirPlay capture did not start: %@", error.localizedDescription)
                    self.stream = nil
                    DispatchQueue.main.asyncAfter(deadline: .now() + 2) { self.search() }
                } else {
                    self.state = .showing
                }
            }
        }
    }

    static func screenRect(in window: CGSize) -> CGRect {
        let ratio = window.height / window.width
        if abs(ratio - phoneAspect) / phoneAspect < 0.02 { return CGRect(origin: .zero, size: window) }
        if ratio > phoneAspect {
            let height = window.width * phoneAspect
            return CGRect(x: 0, y: (window.height - height) / 2, width: window.width, height: height)
        }
        let width = window.height / phoneAspect
        return CGRect(x: (window.width - width) / 2, y: 0, width: width, height: window.height)
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, sampleBuffer.isValid, let pixels = sampleBuffer.imageBuffer else { return }
        let scale = CGFloat(CVPixelBufferGetWidth(pixels)) / max(window.width, 1)
        // Core Image counts y from the bottom; the content rectangle is centered, so it is the same.
        let crop = CGRect(x: content.minX * scale, y: content.minY * scale, width: content.width * scale, height: content.height * scale)
        guard let image = context.createCGImage(CIImage(cvPixelBuffer: pixels), from: crop) else { return }
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.latest = (image, self.windowSize, Date())
            self.onFrame?(image, self.windowSize)
        }
    }

    // The window closes when the phone stops mirroring; look for the next one.
    func stream(_ stream: SCStream, didStopWithError error: Error) {
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.stream = nil
            self.latest = nil
            self.state = .searching
            self.search()
        }
    }

    // The latest frame as JPEG, sized in window points, with how old it is.
    func jpeg() -> (data: Data, size: CGSize, ageMs: Int)? {
        guard let latest,
              let out = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(latest.size.width), pixelsHigh: Int(latest.size.height),
                                         bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                         colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0) else { return nil }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: out)
        NSGraphicsContext.current?.cgContext.draw(latest.image, in: CGRect(origin: .zero, size: latest.size))
        NSGraphicsContext.restoreGraphicsState()
        guard let data = out.representation(using: .jpeg, properties: [.compressionFactor: 0.82]) else { return nil }
        return (data, latest.size, Int(Date().timeIntervalSince(latest.at) * 1000))
    }

    // Text on the latest frame, Korean and English, each with its center in window points.
    func readText(done: @escaping ([[String: Any]]?) -> Void) {
        guard let latest else { return done(nil) }
        recognizeText(latest.image, size: latest.size, done: done)
    }

    func stop() {
        stream?.stopCapture()
        stream = nil
    }
}
