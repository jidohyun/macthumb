import AppKit
import Vision

// Text on an image of the phone screen, Korean and English, each with its center in `size` units.
func recognizeText(_ image: CGImage, size: CGSize, done: @escaping ([[String: Any]]?) -> Void) {
    let request = VNRecognizeTextRequest { request, _ in
        let lines = (request.results as? [VNRecognizedTextObservation] ?? []).compactMap { observation -> [String: Any]? in
            guard let text = observation.topCandidates(1).first?.string else { return nil }
            let box = observation.boundingBox
            return ["text": text, "x": Double(box.midX * size.width), "y": Double((1 - box.midY) * size.height)]
        }
        DispatchQueue.main.async { done(lines) }
    }
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["ko-KR", "en-US"]
    request.usesLanguageCorrection = true
    DispatchQueue.global(qos: .userInitiated).async {
        do {
            try VNImageRequestHandler(cgImage: image).perform([request])
        } catch {
            DispatchQueue.main.async { done(nil) }
        }
    }
}

// The first recognition in a process compiles the model for the Neural Engine, which took about
// 12 s on an M5 laptop; doing it at launch, while Bluetooth connects, keeps it off the first tap.
func warmUpTextRecognition(done: @escaping () -> Void) {
    let image = NSImage(size: NSSize(width: 240, height: 60))
    image.lockFocus()
    NSColor.white.setFill()
    NSRect(x: 0, y: 0, width: 240, height: 60).fill()
    ("메모 abc 123" as NSString).draw(at: NSPoint(x: 10, y: 15), withAttributes: [.font: NSFont.systemFont(ofSize: 28), .foregroundColor: NSColor.black])
    image.unlockFocus()
    guard let cgImage = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else { return done() }
    let start = Date()
    recognizeText(cgImage, size: CGSize(width: 240, height: 60)) { lines in
        let ms = Int(Date().timeIntervalSince(start) * 1000)
        NSLog("macthumb text recognition warm-up took %d ms, %@", ms, lines?.isEmpty == false ? "read the sample" : "read nothing")
        done()
    }
}
