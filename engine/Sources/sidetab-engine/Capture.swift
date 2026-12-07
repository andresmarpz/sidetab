import Foundation
import CoreMedia
import CoreVideo
import ScreenCaptureKit

private final class OnceSignal {
    private let lock = NSLock()
    private let semaphore = DispatchSemaphore(value: 0)
    private var fired = false

    func fire() {
        lock.lock()
        if fired {
            lock.unlock()
            return
        }
        fired = true
        lock.unlock()
        semaphore.signal()
    }

    func wait(_ timeout: TimeInterval) {
        _ = semaphore.wait(timeout: .now() + timeout)
    }
}

/// Captures the virtual display with ScreenCaptureKit and hands complete frames to the encoder.
final class Capture: NSObject, SCStreamOutput, SCStreamDelegate {
    enum PixelFormat {
        case yuv420v
        case bgra

        var cv: OSType {
            switch self {
            case .yuv420v: return kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
            case .bgra: return kCVPixelFormatType_32BGRA
            }
        }
    }

    /// Frames come with the regions that changed, in stream pixels. An empty list means
    /// "unknown", which callers treat as a fully changed picture.
    /// Pixel buffer, SCK pts, dirty rects, and the frame's display time (host uptime
    /// microseconds, 0 when ScreenCaptureKit did not attach one).
    var onFrame: ((CVPixelBuffer, CMTime, [CGRect], UInt64) -> Void)?
    var onError: ((String) -> Void)?

    private let displayID: CGDirectDisplayID
    private let width: Int
    private let height: Int
    private let fps: Int
    /// The lossless region path captures BGRA; every other path captures 420v.
    private let pixelFormat: PixelFormat
    private let queue = DispatchQueue(label: "com.andresmarpz.sidetab.capture", qos: .userInteractive)
    private let sampleQueue = DispatchQueue(label: "com.andresmarpz.sidetab.capture.samples", qos: .userInteractive)

    private var stream: SCStream?
    private var filter: SCContentFilter?
    private var stopped = false
    private var starting = false
    private var startInFlight = false
    private var stopWaiters: [OnceSignal] = []
    private var deadline = Date()
    private var lastCursorPoint: CGPoint?
    /// False when the tablet draws the cursor itself: it is left out of video and stills.
    private let showsCursor: Bool

    init(displayID: CGDirectDisplayID, width: Int, height: Int, fps: Int, showsCursor: Bool = true, pixelFormat: PixelFormat = .yuv420v) {
        self.displayID = displayID
        self.width = width
        self.height = height
        self.fps = fps
        self.showsCursor = showsCursor
        self.pixelFormat = pixelFormat
    }

    func start() {
        queue.async {
            guard !self.stopped, !self.starting else { return }
            self.starting = true
            self.deadline = Date().addingTimeInterval(3)
            self.findDisplay()
        }
    }

    func stopAndWait() {
        let signal = OnceSignal()
        queue.async {
            if self.stopped {
                if self.startInFlight {
                    self.stopWaiters.append(signal)
                    DispatchQueue.global().asyncAfter(deadline: .now() + 2.5) { signal.fire() }
                } else {
                    signal.fire()
                }
                return
            }
            self.stopped = true
            self.filter = nil
            if self.startInFlight {
                self.stopWaiters.append(signal)
                DispatchQueue.global().asyncAfter(deadline: .now() + 2.5) { signal.fire() }
                return
            }
            guard let stream = self.stream else {
                signal.fire()
                return
            }
            self.stream = nil
            stream.stopCapture { _ in
                DispatchQueue.global().asyncAfter(deadline: .now() + 0.3) { signal.fire() }
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + 2.5) { signal.fire() }
        }
        signal.wait(3.0)
    }

    private func finishStopWaiters() {
        let waiters = stopWaiters
        stopWaiters.removeAll()
        waiters.forEach { $0.fire() }
    }

    private func findDisplay() {
        SCShareableContent.getExcludingDesktopWindows(false, onScreenWindowsOnly: true) { [weak self] content, error in
            guard let self else { return }
            self.queue.async {
                guard !self.stopped else { return }
                if let display = content?.displays.first(where: { $0.displayID == self.displayID }) {
                    self.startStream(for: display)
                    return
                }
                if Date() < self.deadline {
                    self.queue.asyncAfter(deadline: .now() + 0.15) { self.findDisplay() }
                    return
                }
                let reason = error.map { "capture unavailable: \($0.localizedDescription)" }
                    ?? "capture display \(self.displayID) not found"
                self.fail(reason)
            }
        }
    }

    func captureStill(completion: @escaping (CGImage?, Error?) -> Void) {
        queue.async {
            guard !self.stopped, let filter = self.filter else {
                completion(nil, nil)
                return
            }
            let configuration = SCStreamConfiguration()
            configuration.width = self.width
            configuration.height = self.height
            configuration.pixelFormat = kCVPixelFormatType_32BGRA
            configuration.showsCursor = self.showsCursor
            configuration.scalesToFit = true
            configuration.colorSpaceName = CGColorSpace.sRGB
            configuration.captureResolution = .best
            // Not `captureImage(contentFilter:)`: on macOS 26 that renders the display without
            // window shadows or the 1 px window rim (ignoreShadowsDisplay is already false), so
            // every still settled the blocks around a window to bare wallpaper (shadow-ring,
            // 2026-12-06). The sample-buffer path renders like the stream (ring diff 0).
            SCScreenshotManager.captureSampleBuffer(contentFilter: filter, configuration: configuration) { sample, error in
                guard let sample, let buffer = CMSampleBufferGetImageBuffer(sample) else {
                    completion(nil, error)
                    return
                }
                completion(Capture.stillImage(from: buffer), error)
            }
        }
    }

    /// An opaque sRGB CGImage holding a copy of a 32BGRA capture buffer, byte for byte.
    static func stillImage(from buffer: CVPixelBuffer) -> CGImage? {
        guard CVPixelBufferGetPixelFormatType(buffer) == kCVPixelFormatType_32BGRA else { return nil }
        let width = CVPixelBufferGetWidth(buffer)
        let height = CVPixelBufferGetHeight(buffer)
        guard width > 0, height > 0 else { return nil }
        guard CVPixelBufferLockBaseAddress(buffer, .readOnly) == kCVReturnSuccess else { return nil }
        defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddress(buffer) else { return nil }
        let sourceRow = CVPixelBufferGetBytesPerRow(buffer)
        let row = width * 4
        var bytes = Data(count: row * height)
        bytes.withUnsafeMutableBytes { target in
            guard let out = target.baseAddress else { return }
            for y in 0..<height {
                memcpy(out + y * row, base + y * sourceRow, row)
            }
        }
        guard let provider = CGDataProvider(data: bytes as CFData),
              let space = CGColorSpace(name: CGColorSpace.sRGB) else { return nil }
        return CGImage(
            width: width,
            height: height,
            bitsPerComponent: 8,
            bitsPerPixel: 32,
            bytesPerRow: row,
            space: space,
            bitmapInfo: CGBitmapInfo(rawValue: CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.noneSkipFirst.rawValue),
            provider: provider,
            decode: nil,
            shouldInterpolate: false,
            intent: .defaultIntent
        )
    }

    private func startStream(for display: SCDisplay) {
        let filter = SCContentFilter(display: display, excludingWindows: [])
        self.filter = filter
        let configuration = SCStreamConfiguration()
        configuration.width = width
        configuration.height = height
        // 10% under the frame period: at exactly 1/fps, a composite that lands a little early
        // (vsync jitter) is dropped, which cost ~3 frames a second at 60 Hz. The display's own
        // refresh still caps delivery at its rate.
        configuration.minimumFrameInterval = CMTime(value: 10, timescale: CMTimeScale(fps * 11))
        configuration.pixelFormat = pixelFormat.cv
        configuration.showsCursor = self.showsCursor
        configuration.queueDepth = 5
        configuration.scalesToFit = true
        configuration.colorSpaceName = CGColorSpace.sRGB
        configuration.captureResolution = .best

        do {
            let stream = SCStream(filter: filter, configuration: configuration, delegate: self)
            try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: sampleQueue)
            self.stream = stream
            self.startInFlight = true
            stream.startCapture { [weak self] error in
                guard let self else { return }
                self.queue.async {
                    self.startInFlight = false
                    if self.stopped {
                        self.stream = nil
                        if error == nil {
                            stream.stopCapture { _ in
                                DispatchQueue.global().asyncAfter(deadline: .now() + 0.3) {
                                    self.queue.async { self.finishStopWaiters() }
                                }
                            }
                        } else {
                            self.finishStopWaiters()
                        }
                        return
                    }
                    if let error {
                        self.fail("capture start failed: \(error.localizedDescription)")
                    }
                }
            }
        } catch {
            fail("could not create capture stream: \(error.localizedDescription)")
        }
    }

    private func fail(_ message: String) {
        guard !stopped else { return }
        stopped = true
        stream = nil
        filter = nil
        finishStopWaiters()
        onError?(message)
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen else { return }
        guard let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
              let first = attachments.first,
              let rawStatus = first[.status] as? Int,
              SCFrameStatus(rawValue: rawStatus) == .complete,
              let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        var dirty = first[.dirtyRects].map(Capture.dirtyRects) ?? []
        let pbWidth = CVPixelBufferGetWidth(pixelBuffer)
        let pbHeight = CVPixelBufferGetHeight(pixelBuffer)
        if !dirty.isEmpty, pbWidth > 0, pbHeight > 0, (pbWidth != width || pbHeight != height) {
            let sx = Double(width) / Double(pbWidth)
            let sy = Double(height) / Double(pbHeight)
            dirty = dirty.map {
                CGRect(x: $0.origin.x * sx, y: $0.origin.y * sy, width: $0.width * sx, height: $0.height * sy)
            }
        }
        let cursor = showsCursor ? cursorStreamPoint(attachments: first) : nil
        if showsCursor, !dirty.isEmpty, cursor != lastCursorPoint {
            if let previous = lastCursorPoint, !dirty.contains(where: { $0.contains(previous) }) {
                dirty.append(Capture.cursorRect(around: previous))
            }
            if let current = cursor, !dirty.contains(where: { $0.contains(current) }) {
                dirty.append(Capture.cursorRect(around: current))
            }
        }
        lastCursorPoint = cursor
        onFrame?(pixelBuffer, CMSampleBufferGetPresentationTimeStamp(sampleBuffer), dirty, Capture.displayMicros(first))
    }

    private static let timebase: mach_timebase_info_data_t = {
        var info = mach_timebase_info_data_t()
        mach_timebase_info(&info)
        return info
    }()

    /// `displayTime` is in mach absolute time units; converted to the same microsecond clock
    /// as `hostUptimeMicros()`.
    private static func displayMicros(_ attachments: [SCStreamFrameInfo: Any]) -> UInt64 {
        guard let raw = attachments[.displayTime] as? NSNumber else { return 0 }
        let ticks = raw.uint64Value
        guard ticks > 0, timebase.denom > 0 else { return 0 }
        return ticks / 1000 * UInt64(timebase.numer) / UInt64(timebase.denom)
    }

    private func cursorStreamPoint(attachments: [SCStreamFrameInfo: Any]) -> CGPoint? {
        guard let global = CGEvent(source: nil)?.location else { return nil }
        let bounds = CGDisplayBounds(displayID)
        guard bounds.width > 0, bounds.height > 0, bounds.contains(global) else { return nil }
        let nx = (global.x - bounds.minX) / bounds.width
        let ny = (global.y - bounds.minY) / bounds.height
        let contentPixels: CGRect
        if let rectDict = attachments[.contentRect] as? [String: Any],
           let rect = CGRect(dictionaryRepresentation: rectDict as CFDictionary),
           rect.width > 0, rect.height > 0 {
            let scale = (attachments[.scaleFactor] as? NSNumber)?.doubleValue ?? 1.0
            contentPixels = CGRect(
                x: rect.minX * scale,
                y: rect.minY * scale,
                width: rect.width * scale,
                height: rect.height * scale
            )
        } else {
            contentPixels = CGRect(x: 0, y: 0, width: width, height: height)
        }
        return CGPoint(
            x: contentPixels.minX + nx * contentPixels.width,
            y: contentPixels.minY + ny * contentPixels.height
        )
    }

    private static func cursorRect(around point: CGPoint) -> CGRect {
        CGRect(x: point.x - 48, y: point.y - 48, width: 96, height: 96)
    }

    private static func dirtyRects(_ value: Any) -> [CGRect] {
        let raw: [CGRect]
        if let rects = value as? [CGRect] {
            raw = rects
        } else if let values = value as? [NSValue] {
            raw = values.map(\.rectValue)
        } else if let entries = value as? [[String: Any]] {
            raw = entries.compactMap { entry in
                guard let x = entry["X"] as? NSNumber,
                      let y = entry["Y"] as? NSNumber,
                      let width = entry["Width"] as? NSNumber,
                      let height = entry["Height"] as? NSNumber else { return nil }
                return CGRect(
                    x: x.doubleValue,
                    y: y.doubleValue,
                    width: width.doubleValue,
                    height: height.doubleValue
                )
            }
        } else {
            return []
        }
        return raw.compactMap { rect in
            let normalized = rect.standardized
            guard !normalized.isNull, !normalized.isEmpty,
                  normalized.origin.x.isFinite, normalized.origin.y.isFinite,
                  normalized.width.isFinite, normalized.height.isFinite else { return nil }
            return normalized
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        queue.async { self.fail("capture stopped: \(error.localizedDescription)") }
    }
}
