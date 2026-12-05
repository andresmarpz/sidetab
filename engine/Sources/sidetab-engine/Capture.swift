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
    var onFrame: ((CVPixelBuffer, CMTime) -> Void)?
    var onError: ((String) -> Void)?

    private let displayID: CGDirectDisplayID
    private let width: Int
    private let height: Int
    private let fps: Int
    private let queue = DispatchQueue(label: "com.andresmarpz.sidetab.capture")
    private let sampleQueue = DispatchQueue(label: "com.andresmarpz.sidetab.capture.samples")

    private var stream: SCStream?
    private var stopped = false
    private var starting = false
    private var deadline = Date()

    init(displayID: CGDirectDisplayID, width: Int, height: Int, fps: Int) {
        self.displayID = displayID
        self.width = width
        self.height = height
        self.fps = fps
    }

    func start() {
        queue.async {
            guard !self.stopped, !self.starting else { return }
            self.starting = true
            self.deadline = Date().addingTimeInterval(3)
            self.findDisplay()
        }
    }

    /// Stops capture and blocks until ScreenCaptureKit has let go of the display.
    func stopAndWait() {
        let signal = OnceSignal()
        queue.async {
            guard !self.stopped else {
                signal.fire()
                return
            }
            self.stopped = true
            guard let stream = self.stream else {
                signal.fire()
                return
            }
            self.stream = nil
            stream.stopCapture { _ in
                // Give ScreenCaptureKit a moment to release the display before it is removed.
                DispatchQueue.global().asyncAfter(deadline: .now() + 0.3) { signal.fire() }
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + 2.5) { signal.fire() }
        }
        signal.wait(3.0)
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

    private func startStream(for display: SCDisplay) {
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let configuration = SCStreamConfiguration()
        configuration.width = width
        configuration.height = height
        configuration.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
        configuration.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        configuration.showsCursor = true
        configuration.queueDepth = 5
        configuration.scalesToFit = true
        configuration.colorSpaceName = CGColorSpace.sRGB

        do {
            let stream = SCStream(filter: filter, configuration: configuration, delegate: self)
            try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: sampleQueue)
            self.stream = stream
            stream.startCapture { [weak self] error in
                guard let self, let error else { return }
                self.queue.async { self.fail("capture start failed: \(error.localizedDescription)") }
            }
        } catch {
            fail("could not create capture stream: \(error.localizedDescription)")
        }
    }

    private func fail(_ message: String) {
        guard !stopped else { return }
        stopped = true
        stream = nil
        onError?(message)
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen else { return }
        guard let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
              let rawStatus = attachments.first?[.status] as? Int,
              SCFrameStatus(rawValue: rawStatus) == .complete,
              let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        onFrame?(pixelBuffer, CMSampleBufferGetPresentationTimeStamp(sampleBuffer))
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        queue.async { self.fail("capture stopped: \(error.localizedDescription)") }
    }
}
