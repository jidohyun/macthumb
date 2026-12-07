import CoreGraphics
import Foundation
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
