import Foundation
import CoreGraphics
import CoreMedia
import CoreVideo
import QuartzCore

struct StreamMode: Equatable {
    let widthPx: Int
    let heightPx: Int
    let maxFps: Int

    var area: Int { widthPx * heightPx }
}

struct Hello {
    let device: String
    let widthPx: Int
    let heightPx: Int
    let densityDpi: Double
    let maxFps: Int
    let decoder: String?
    let modes: [StreamMode]

    static func parse(_ data: Data) -> Hello? {
        guard let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              (object["protocol"] as? NSNumber)?.intValue == 1 else { return nil }
        let width = (object["widthPx"] as? NSNumber)?.intValue ?? 0
        let height = (object["heightPx"] as? NSNumber)?.intValue ?? 0
        guard width > 1, height > 1 else { return nil }
        let device = (object["device"] as? String) ?? "tablet"
        let dpi = (object["densityDpi"] as? NSNumber)?.doubleValue ?? 240
        let maxFps = (object["maxFps"] as? NSNumber)?.intValue ?? 60
        let decoder = object["decoder"] as? String
        let landscapeWidth = max(width, height)
        let landscapeHeight = min(width, height)

        var modes: [StreamMode] = []
        if let entries = object["modes"] as? [[String: Any]] {
            for entry in entries {
                let modeWidth = (entry["widthPx"] as? NSNumber)?.intValue ?? 0
                let modeHeight = (entry["heightPx"] as? NSNumber)?.intValue ?? 0
                guard modeWidth > 1, modeHeight > 1 else { continue }
                let modeFps = (entry["maxFps"] as? NSNumber)?.intValue ?? 60
                modes.append(StreamMode(
                    widthPx: modeWidth & ~1,
                    heightPx: modeHeight & ~1,
                    maxFps: modeFps > 0 ? modeFps : 60
                ))
            }
        }
        if modes.isEmpty {
            modes = [StreamMode(
                widthPx: (landscapeWidth & ~1),
                heightPx: (landscapeHeight & ~1),
                maxFps: 60
            )]
        }
        modes.sort { lhs, rhs in
            if lhs.area != rhs.area { return lhs.area > rhs.area }
            return lhs.widthPx > rhs.widthPx
        }

        return Hello(
            device: device,
            widthPx: landscapeWidth & ~1,
            heightPx: landscapeHeight & ~1,
            densityDpi: dpi > 1 ? dpi : 240,
            maxFps: maxFps,
            decoder: decoder,
            modes: modes
        )
    }

    /// The protocol's stream mode selection: sharpness keeps the largest mode,
    /// smoothness keeps the requested frame rate when any mode can do it.
    func selectMode(desiredFps: Int, prefer: String) -> (mode: StreamMode, fps: Int) {
        if prefer == "smoothness" {
            if let mode = modes.first(where: { $0.maxFps >= desiredFps }) {
                return (mode, min(desiredFps, mode.maxFps))
            }
            let highest = modes.map(\.maxFps).max() ?? 60
            let candidates = modes.filter { $0.maxFps == highest }
            let mode = candidates.max { $0.area < $1.area } ?? modes[0]
            return (mode, mode.maxFps)
        }
        let mode = modes[0]
        return (mode, min(desiredFps, mode.maxFps))
    }
}

/// The per-client pipeline: display, capture, encoder, stats, ping and input.
final class Session {
    let client: ClientConnection
    let hello: Hello

    private(set) var streamMode: StreamMode
    private(set) var streamFps: Int

    private let hostName: String
    // One queue for every session: a new client's display is created only after the old one is gone.
    private static let sharedQueue = DispatchQueue(label: "com.andresmarpz.sidetab.session")
    private let queue = Session.sharedQueue
    private let emitEvent: ([String: Any]) -> Void
    private let onEnded: (Session, String) -> Void

    private var settings: Settings
    private var display: VirtualDisplay?
    private var capture: Capture?
    private var encoder: Encoder?
    private var timer: DispatchSourceTimer?
    private var idleTimer: DispatchSourceTimer?

    private var started = false
    private var stopped = false
    private var forceKeyframe = true
    private var pointerDown = false

    private var framesSent = 0
    private var bytesSent = 0
    private var skippedFrames = 0
    private var encodeMsTotal = 0.0
    private var encodeCount = 0
    private var lastEncodeStart = 0.0
    private var rttMs = 0.0

    private var lastBuffer: CVPixelBuffer?
    private var lastPTS = CMTime.invalid
    private var frameSequence: UInt64 = 0
    private var stillSent = false

    init(
        client: ClientConnection,
        hello: Hello,
        settings: Settings,
        hostName: String,
        emit: @escaping ([String: Any]) -> Void,
        ended: @escaping (Session, String) -> Void
    ) {
        self.client = client
        self.hello = hello
        self.settings = settings
        self.hostName = hostName
        self.emitEvent = emit
        self.onEnded = ended
        let selection = hello.selectMode(desiredFps: settings.fps, prefer: settings.prefer)
        self.streamMode = selection.mode
        self.streamFps = selection.fps
    }

    func start() {
        queue.async { self.startPipeline() }
    }

    func reconfigure(_ newSettings: Settings, rebuild: Bool) {
        queue.async {
            guard !self.stopped else { return }
            let oldSettings = self.settings
            self.settings = newSettings
            if !newSettings.idleRefresh {
                self.idleTimer?.cancel()
                self.idleTimer = nil
            }
            if rebuild {
                self.logMessage("reconfiguring: scale \(newSettings.scale), \(newSettings.fps) fps, \(newSettings.bitrateMbps) Mbps, prefer \(newSettings.prefer)")
                self.teardownPipeline()
                self.startPipeline()
            } else if oldSettings.position != newSettings.position {
                self.logMessage("moving display \(newSettings.position)")
                if let display = self.display {
                    DispatchQueue.main.sync { display.position(newSettings.position) }
                }
            }
        }
    }

    func handle(type: UInt8, payload: Data) {
        queue.async { self.handleMessage(type: type, payload: payload) }
    }

    func stop(reason: String?, sendBye: Bool) {
        queue.async {
            guard !self.stopped else { return }
            self.stopped = true
            self.logMessage("stopping (\(reason ?? "no reason"), bye \(sendBye))")
            self.cancelIdleRefresh()
            self.timer?.cancel()
            self.timer = nil
            self.capture?.stopAndWait()
            self.capture = nil
            self.encoder?.invalidate()
            self.encoder = nil
            self.lastBuffer = nil
            self.lastPTS = .invalid
            if let display = self.display {
                self.display = nil
                DispatchQueue.main.sync { display.destroy() }
                self.logMessage("display destroyed")
            }
            self.client.close(reason: sendBye ? reason : nil)
            self.onEnded(self, reason ?? "connection closed")
        }
    }

    /// Synchronous teardown for process exit. Runs on the main queue.
    func teardownNow() {
        display?.destroy()
        display = nil
        client.close(reason: nil)
    }

    // MARK: - Pipeline

    private func startPipeline() {
        guard !started, !stopped else { return }
        started = true

        let selection = hello.selectMode(desiredFps: settings.fps, prefer: settings.prefer)
        streamMode = selection.mode
        streamFps = selection.fps
        let streamWidth = streamMode.widthPx
        let streamHeight = streamMode.heightPx

        // The display is the physical screen at the requested HiDPI scale; capture scales it
        // down to the stream mode the tablet's decoder accepted.
        let display = VirtualDisplay(
            pixelWidth: hello.widthPx,
            pixelHeight: hello.heightPx,
            dpi: hello.densityDpi,
            scale: settings.scale,
            fps: streamFps
        )
        self.display = display
        var active = false
        for attempt in 1...3 {
            let created = DispatchQueue.main.sync(execute: { display.create() })
            if created, display.waitForActive(timeout: 1.2) {
                active = true
                break
            }
            // macOS occasionally drops the first apply call after another display was
            // removed; applying the same settings again brings it up.
            if created {
                logMessage("display \(display.displayID) did not activate, applying settings again")
                _ = DispatchQueue.main.sync { display.reapply() }
                if display.waitForActive(timeout: 1.5) {
                    active = true
                    break
                }
            }
            logMessage("virtual display attempt \(attempt) did not activate")
            DispatchQueue.main.sync { display.destroy() }
            Thread.sleep(forTimeInterval: 0.3)
        }
        guard active else {
            fail("the virtual display did not become active")
            return
        }
        DispatchQueue.main.sync { display.position(settings.position) }

        let bounds = CGDisplayBounds(display.displayID)
        if bounds.width > 0, bounds.height > 0 {
            emitEvent([
                "event": "display",
                "displayId": Int(display.displayID),
                "widthPt": Int(bounds.width.rounded()),
                "heightPt": Int(bounds.height.rounded()),
                "x": Int(bounds.minX.rounded()),
                "y": Int(bounds.minY.rounded()),
            ])
        }

        guard let encoder = Encoder(
            width: streamWidth,
            height: streamHeight,
            fps: streamFps,
            bitrateMbps: settings.bitrateMbps,
            queue: queue
        ) else {
            fail("the H.264 encoder could not be created")
            return
        }
        encoder.onSample = { [weak self] data, keyframe, pts in
            self?.sendFrame(data, keyframe: keyframe, ptsMicros: pts)
        }
        encoder.onError = { [weak self] message in
            self?.logMessage("encoder: \(message)")
        }
        self.encoder = encoder

        sendConfig()

        let capture = Capture(
            displayID: display.displayID,
            width: streamWidth,
            height: streamHeight,
            fps: streamFps
        )
        capture.onFrame = { [weak self, weak capture] buffer, pts in
            guard let self, let capture else { return }
            self.queue.async {
                guard self.capture === capture, !self.stopped else { return }
                self.handleFrame(buffer, pts: pts)
            }
        }
        capture.onError = { [weak self] message in
            self?.handleCaptureError(message)
        }
        self.capture = capture
        forceKeyframe = true
        capture.start()
        startTimer()
        log("streaming \(streamWidth)x\(streamHeight) at \(streamFps) fps (\(settings.fps) requested, \(settings.prefer)), scale \(settings.scale), \(settings.bitrateMbps) Mbps, display \(hello.widthPx)x\(hello.heightPx)")
    }

    private func teardownPipeline() {
        cancelIdleRefresh()
        timer?.cancel()
        timer = nil
        capture?.stopAndWait()
        capture = nil
        encoder?.invalidate()
        encoder = nil
        lastBuffer = nil
        lastPTS = .invalid
        stillSent = false
        frameSequence = 0
        if let display = display {
            self.display = nil
            DispatchQueue.main.sync { display.destroy() }
        }
        started = false
        forceKeyframe = true
        pointerDown = false
    }

    private func sendConfig() {
        let config: [String: Any] = [
            "protocol": 1,
            "codec": "h264",
            "widthPx": streamMode.widthPx,
            "heightPx": streamMode.heightPx,
            "fps": streamFps,
            "host": hostName,
        ]
        guard let payload = try? JSONSerialization.data(withJSONObject: config) else { return }
        client.send(type: Wire.config, payload: payload)
    }

    private func handleFrame(_ buffer: CVPixelBuffer, pts: CMTime) {
        guard !stopped, let encoder else { return }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > 1_500_000 {
            skippedFrames += 1
            forceKeyframe = true
            return
        }
        let force = forceKeyframe
        forceKeyframe = false
        lastEncodeStart = CACurrentMediaTime()

        lastBuffer = buffer
        lastPTS = pts
        stillSent = false
        frameSequence &+= 1
        scheduleIdleRefresh()

        encoder.encode(buffer, pts: pts, forceKeyframe: force)
    }

    private func sendFrame(_ data: Data, keyframe: Bool, ptsMicros: UInt64) {
        guard !stopped else { return }
        var payload = Data(capacity: data.count + 9)
        var pts = ptsMicros.bigEndian
        withUnsafeBytes(of: &pts) { payload.append(contentsOf: $0) }
        payload.append(keyframe ? 0x01 : 0x00)
        payload.append(data)
        client.send(type: Wire.frame, payload: payload, countAsFrame: true)

        framesSent += 1
        bytesSent += data.count
        if lastEncodeStart > 0 {
            encodeMsTotal += (CACurrentMediaTime() - lastEncodeStart) * 1000
            encodeCount += 1
        }
    }

    // MARK: - Idle refresh

    private func scheduleIdleRefresh() {
        guard settings.idleRefresh else { return }
        idleTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: queue)
        let token = frameSequence
        timer.schedule(deadline: .now() + .milliseconds(150))
        timer.setEventHandler { [weak self] in
            guard let self, !self.stopped, self.frameSequence == token else { return }
            self.sendIdleRefresh()
        }
        timer.resume()
        idleTimer = timer
    }

    private func sendIdleRefresh() {
        guard !stopped, settings.idleRefresh, !stillSent, let encoder, let buffer = lastBuffer else { return }
        guard lastPTS.isValid else { return }
        let backlog = client.backlog()
        guard backlog.frames <= 2, backlog.bytes <= 1_500_000 else { return }
        stillSent = true
        let pts = CMTimeAdd(lastPTS, CMTime(value: 1_000, timescale: 1_000_000))
        lastPTS = pts
        encoder.encode(buffer, pts: pts, forceKeyframe: true, highQuality: true)
    }

    private func cancelIdleRefresh() {
        idleTimer?.cancel()
        idleTimer = nil
    }

    private func startTimer() {
        timer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 1, repeating: 1)
        timer.setEventHandler { [weak self] in self?.tick() }
        timer.resume()
        self.timer = timer
    }

    private func tick() {
        guard !stopped else { return }
        let now = DispatchTime.now().uptimeNanoseconds / 1000
        var ping = Data()
        var bigEndian = now.bigEndian
        withUnsafeBytes(of: &bigEndian) { ping.append(contentsOf: $0) }
        client.send(type: Wire.hostPing, payload: ping)

        let encodeMs = encodeCount > 0 ? encodeMsTotal / Double(encodeCount) : 0
        emitEvent([
            "event": "stats",
            "fps": NSDecimalNumber(value: round1(Double(framesSent))),
            "mbps": NSDecimalNumber(value: round1(Double(bytesSent) * 8 / 1_000_000)),
            "encodeMs": NSDecimalNumber(value: round1(encodeMs)),
            "rttMs": NSDecimalNumber(value: round1(rttMs)),
            "skipped": skippedFrames,
        ])
        framesSent = 0
        bytesSent = 0
        skippedFrames = 0
        encodeMsTotal = 0
        encodeCount = 0
    }

    // MARK: - Messages

    private func handleMessage(type: UInt8, payload: Data) {
        guard !stopped else { return }
        switch type {
        case Wire.pointer:
            guard payload.count >= 9 else { return }
            let bytes = [UInt8](payload)
            guard let displayID = display?.displayID, displayID != 0 else { return }
            pointerDown = Input.pointer(
                displayID: displayID,
                phase: bytes[0],
                x: readFloat(bytes, 1),
                y: readFloat(bytes, 5),
                isDown: pointerDown
            )
        case Wire.scroll:
            guard payload.count >= 8 else { return }
            let bytes = [UInt8](payload)
            guard let displayID = display?.displayID, displayID != 0 else { return }
            Input.scroll(
                displayID: displayID,
                videoHeight: streamMode.heightPx,
                dx: readFloat(bytes, 0),
                dy: readFloat(bytes, 4)
            )
        case Wire.rightClick:
            guard payload.count >= 8 else { return }
            let bytes = [UInt8](payload)
            guard let displayID = display?.displayID, displayID != 0 else { return }
            Input.rightClick(
                displayID: displayID,
                x: readFloat(bytes, 0),
                y: readFloat(bytes, 4)
            )
        case Wire.keyframeRequest:
            forceKeyframe = true
        case Wire.ping:
            client.send(type: Wire.hostPong, payload: payload)
        case Wire.pong:
            guard payload.count >= 8 else { return }
            let bytes = [UInt8](payload)
            var sent: UInt64 = 0
            for index in 0..<8 { sent = (sent << 8) | UInt64(bytes[index]) }
            let now = DispatchTime.now().uptimeNanoseconds / 1000
            if sent > 0, now > sent, now - sent < 5_000_000 {
                rttMs = Double(now - sent) / 1000
            }
        default:
            break
        }
    }

    // MARK: - Errors and logging

    private func handleCaptureError(_ message: String) {
        queue.async {
            guard !self.stopped else { return }
            self.emitEvent(["event": "error", "message": message])
            self.stop(reason: "capture failed", sendBye: true)
        }
    }

    private func fail(_ message: String) {
        emitEvent(["event": "error", "message": message])
        stop(reason: "stream setup failed", sendBye: true)
    }

    private func logMessage(_ message: String) {
        log("[session] \(message)")
    }
}

private func readFloat(_ bytes: [UInt8], _ offset: Int) -> Float {
    let bits = UInt32(bytes[offset]) << 24
        | UInt32(bytes[offset + 1]) << 16
        | UInt32(bytes[offset + 2]) << 8
        | UInt32(bytes[offset + 3])
    return Float(bitPattern: bits)
}

private func round1(_ value: Double) -> Double {
    (value * 10).rounded() / 10
}
