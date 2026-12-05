import Foundation
import CoreGraphics
import CoreMedia
import CoreVideo
import QuartzCore

struct StreamMode: Equatable {
    let widthPx: Int
    let heightPx: Int
    let maxFps: Int
    let tilesX: Int
    let tilesY: Int

    init(widthPx: Int, heightPx: Int, maxFps: Int, tilesX: Int = 1, tilesY: Int = 1) {
        self.widthPx = widthPx
        self.heightPx = heightPx
        self.maxFps = maxFps
        self.tilesX = tilesX
        self.tilesY = tilesY
    }

    var area: Int { widthPx * heightPx }
    var tileCount: Int { tilesX * tilesY }
    var tiled: Bool { tileCount > 1 }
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
                let widthPx = modeWidth & ~1
                let heightPx = modeHeight & ~1
                let requestedX = max(1, (entry["tilesX"] as? NSNumber)?.intValue ?? 1)
                let requestedY = max(1, (entry["tilesY"] as? NSNumber)?.intValue ?? 1)
                let gridFits = requestedX * requestedY <= 8
                    && widthPx % requestedX == 0
                    && heightPx % requestedY == 0
                    && (widthPx / requestedX) % 2 == 0
                    && (heightPx / requestedY) % 2 == 0
                modes.append(StreamMode(
                    widthPx: widthPx,
                    heightPx: heightPx,
                    maxFps: modeFps > 0 ? modeFps : 60,
                    tilesX: gridFits ? requestedX : 1,
                    tilesY: gridFits ? requestedY : 1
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
    private var tileEncoders: [Encoder] = []
    private var cutter: TileCutter?
    private var timer: DispatchSourceTimer?
    private var idleTimer: DispatchSourceTimer?

    private var started = false
    private var stopped = false
    private var forceKeyframe = true
    private var pointerDown = false

    /// The preset scale of the display's current mode and its point size.
    private var activeScale: Double
    private var activePointWidth = 0
    private var activePointHeight = 0
    private var activePixelWidth = 0
    private var activePixelHeight = 0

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

    private var pendingSets: [UInt64: PendingSet] = [:]
    private var lastFullSetAt = 0.0

    private struct PendingSet {
        let mask: UInt8
        let started: Double
        var tiles: [Int: (data: Data, keyframe: Bool)] = [:]

        var expected: Int { mask.nonzeroBitCount }
    }

    private var tiled: Bool { streamMode.tiled }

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
        self.activeScale = settings.scale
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
            let heavy = newSettings.fps != oldSettings.fps
                || newSettings.prefer != oldSettings.prefer
                || newSettings.bitrateMbps != oldSettings.bitrateMbps
            let scaleChanged = abs(newSettings.scale - self.activeScale) > 0.005
            if heavy {
                self.logMessage("reconfiguring: scale \(newSettings.scale), \(newSettings.fps) fps, \(newSettings.bitrateMbps) Mbps, prefer \(newSettings.prefer)")
                self.teardownPipeline()
                self.startPipeline()
            } else if scaleChanged {
                self.selectDisplayScale(newSettings.scale)
            } else if oldSettings.position != newSettings.position {
                self.logMessage("moving display \(newSettings.position)")
                if let display = self.display {
                    DispatchQueue.main.sync { display.position(newSettings.position) }
                }
            } else if rebuild {
                // The app echoed a change we already made: nothing to do.
                self.logMessage("configure matches the live stream, nothing to do")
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
            self.tileEncoders.forEach { $0.invalidate() }
            self.tileEncoders = []
            self.cutter = nil
            self.pendingSets.removeAll()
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
        display.onModeChanged = { [weak self] in
            self?.queue.async { self?.pollDisplayMode() }
        }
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
        DispatchQueue.main.sync {
            display.selectScale(self.settings.scale)
            display.startWatchingMode()
            display.position(self.settings.position)
        }
        if let info = display.currentMode() {
            activeScale = closestPreset(info.scale)
            rememberMode(info)
            if abs(info.scale - settings.scale) > 0.01 {
                logMessage("display came up at \(info.pointWidth)x\(info.pointHeight) points instead of scale \(settings.scale)")
                emitEvent(["event": "scale", "scale": activeScale])
            }
        }
        emitDisplay(display)

        if tiled {
            guard let cutter = TileCutter(
                width: streamWidth,
                height: streamHeight,
                tilesX: streamMode.tilesX,
                tilesY: streamMode.tilesY
            ) else {
                fail("the tile buffers could not be created")
                return
            }
            self.cutter = cutter
            let tileBitrate = settings.bitrateMbps / Double(cutter.tileCount)
            let tileHighQuality = min(max(tileBitrate * 4, 15), 50)
            var encoders: [Encoder] = []
            for index in 0..<cutter.tileCount {
                guard let encoder = Encoder(
                    width: cutter.tileWidth,
                    height: cutter.tileHeight,
                    fps: streamFps,
                    bitrateMbps: tileBitrate,
                    queue: queue,
                    highQualityBitrateMbps: tileHighQuality
                ) else {
                    fail("the H.264 encoder for tile \(index) could not be created")
                    return
                }
                encoder.onSample = { [weak self] data, keyframe, pts in
                    self?.handleTileOutput(tile: index, data: data, keyframe: keyframe, ptsMicros: pts)
                }
                encoder.onError = { [weak self] message in
                    self?.logMessage("tile \(index) encoder: \(message)")
                }
                encoders.append(encoder)
            }
            self.tileEncoders = encoders
        } else {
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
        }

        sendConfig()
        startCapture(display)
        startTimer()
        if tiled {
            log("streaming \(streamWidth)x\(streamHeight) at \(streamFps) fps in \(streamMode.tilesX)x\(streamMode.tilesY) tiles of \(cutter?.tileWidth ?? 0)x\(cutter?.tileHeight ?? 0) (\(settings.fps) requested, \(settings.prefer)), scale \(settings.scale), \(settings.bitrateMbps) Mbps, display \(hello.widthPx)x\(hello.heightPx)")
        } else {
            log("streaming \(streamWidth)x\(streamHeight) at \(streamFps) fps (\(settings.fps) requested, \(settings.prefer)), scale \(settings.scale), \(settings.bitrateMbps) Mbps, display \(hello.widthPx)x\(hello.heightPx)")
        }
    }

    private func startCapture(_ display: VirtualDisplay) {
        let capture = Capture(
            displayID: display.displayID,
            width: streamMode.widthPx,
            height: streamMode.heightPx,
            fps: streamFps
        )
        capture.onFrame = { [weak self, weak capture] buffer, pts, dirty in
            guard let self, let capture else { return }
            self.queue.async {
                guard self.capture === capture, !self.stopped else { return }
                if self.tiled {
                    self.handleTiledFrame(buffer, pts: pts, dirty: dirty)
                } else {
                    self.handleFrame(buffer, pts: pts)
                }
            }
        }
        capture.onError = { [weak self] message in
            self?.handleCaptureError(message)
        }
        self.capture = capture
        forceKeyframe = true
        capture.start()
    }

    private func teardownPipeline() {
        cancelIdleRefresh()
        timer?.cancel()
        timer = nil
        capture?.stopAndWait()
        capture = nil
        encoder?.invalidate()
        encoder = nil
        tileEncoders.forEach { $0.invalidate() }
        tileEncoders = []
        cutter = nil
        pendingSets.removeAll()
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
            "tilesX": streamMode.tilesX,
            "tilesY": streamMode.tilesY,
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

    private func handleTiledFrame(_ buffer: CVPixelBuffer, pts: CMTime, dirty: [CGRect]) {
        guard !stopped, let cutter else { return }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > 1_500_000 {
            // The frame never reaches an encoder, so every tile's reference chain is intact
            // and no keyframe is needed.
            skippedFrames += 1
            return
        }
        dropStalledSets()
        if pendingSets.count >= 2 {
            skippedFrames += 1
            return
        }
        let now = CACurrentMediaTime()
        var force = forceKeyframe
        // A full keyframe every so often covers a change ScreenCaptureKit forgot to report.
        if !force, now - lastFullSetAt > 10 {
            force = true
        }
        let mask = force ? cutter.fullMask : cutter.mask(forDirtyRects: dirty)
        forceKeyframe = false
        lastBuffer = buffer
        lastPTS = pts
        stillSent = false
        frameSequence &+= 1
        scheduleIdleRefresh()
        guard encodeTiles(buffer, pts: pts, keyframe: force, highQuality: false, mask: mask) else {
            forceKeyframe = true
            return
        }
        if force {
            lastFullSetAt = now
        }
    }

    /// Cuts the frame, then hands every tile to its own encoder. All the encodes are in
    /// flight at the same time; the set goes out once the last tile comes back.
    @discardableResult
    private func encodeTiles(
        _ buffer: CVPixelBuffer,
        pts: CMTime,
        keyframe: Bool,
        highQuality: Bool,
        mask: UInt8
    ) -> Bool {
        guard let cutter, tileEncoders.count == cutter.tileCount else { return false }
        guard let copies = cutter.cut(buffer, mask: mask), copies.count == mask.nonzeroBitCount else {
            return false
        }
        var micros = CMTimeConvertScale(pts, timescale: 1_000_000, method: .roundHalfAwayFromZero).value
        if micros < 0 { micros = 0 }
        let key = UInt64(micros)
        pendingSets[key] = PendingSet(mask: mask, started: CACurrentMediaTime())
        // Each session can block until it accepts the frame; submitting the tiles together
        // overlaps those waits instead of adding them up.
        DispatchQueue.concurrentPerform(iterations: copies.count) { position in
            let (index, tileBuffer) = copies[position]
            tileEncoders[index].encode(tileBuffer, pts: pts, forceKeyframe: keyframe, highQuality: highQuality)
        }
        return true
    }

    private func handleTileOutput(tile: Int, data: Data, keyframe: Bool, ptsMicros: UInt64) {
        guard !stopped else { return }
        guard var set = pendingSets[ptsMicros], set.tiles[tile] == nil else { return }
        set.tiles[tile] = (data: data, keyframe: keyframe)
        if set.tiles.count >= set.expected {
            pendingSets.removeValue(forKey: ptsMicros)
            flushSet(set, ptsMicros: ptsMicros)
        } else {
            pendingSets[ptsMicros] = set
        }
    }

    private func flushSet(_ set: PendingSet, ptsMicros: UInt64) {
        guard let cutter else { return }
        var payloads: [Data] = []
        var bytes = 0
        for index in 0..<cutter.tileCount where set.mask & (1 << index) != 0 {
            guard let tile = set.tiles[index] else { continue }
            var payload = Data(capacity: tile.data.count + 11)
            var pts = ptsMicros.bigEndian
            withUnsafeBytes(of: &pts) { payload.append(contentsOf: $0) }
            payload.append(tile.keyframe ? 0x01 : 0x00)
            payload.append(UInt8(index))
            payload.append(set.mask)
            payload.append(tile.data)
            payloads.append(payload)
            bytes += tile.data.count
        }
        guard !payloads.isEmpty else { return }
        client.sendTiles(payloads)
        framesSent += 1
        bytesSent += bytes
        encodeMsTotal += (CACurrentMediaTime() - set.started) * 1000
        encodeCount += 1
    }

    /// Without a timeout a lost encoder callback would block every later set.
    private func dropStalledSets() {
        guard !pendingSets.isEmpty else { return }
        let now = CACurrentMediaTime()
        let stalled = pendingSets.keys.filter { key in
            guard let set = pendingSets[key] else { return false }
            return now - set.started > 0.5
        }
        guard !stalled.isEmpty else { return }
        for key in stalled { pendingSets.removeValue(forKey: key) }
        forceKeyframe = true
        logMessage("dropped \(stalled.count) stalled tile set(s)")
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

    // MARK: - Display modes

    /// Follows size changes the user makes in System Settings -> Displays.
    private func pollDisplayMode() {
        guard !stopped, let display, let info = display.currentMode() else { return }
        let preset = closestPreset(info.scale)
        let samePreset = abs(preset - activeScale) < 0.005
        let sameSize = info.pointWidth == activePointWidth
            && info.pointHeight == activePointHeight
            && info.pixelWidth == activePixelWidth
            && info.pixelHeight == activePixelHeight
        guard !(samePreset && sameSize) else { return }

        activeScale = preset
        rememberMode(info)
        settings.scale = preset
        logMessage("display mode changed: \(info.pointWidth)x\(info.pointHeight) points, scale \(round2(info.scale)) -> \(preset), capture \(streamMode.widthPx)x\(streamMode.heightPx)")
        if !samePreset {
            emitEvent(["event": "scale", "scale": preset])
        }
        emitDisplay(display)
        restartCapture()
    }

    private func selectDisplayScale(_ scale: Double) {
        guard let display else { return }
        logMessage("selecting display mode for scale \(scale)")
        DispatchQueue.main.sync { display.selectScale(scale) }
        if let info = display.currentMode() {
            let preset = closestPreset(info.scale)
            activeScale = preset
            rememberMode(info)
            settings.scale = preset
            if abs(info.scale - scale) > 0.01 {
                logMessage("display kept scale \(round2(info.scale)) instead of \(scale)")
            }
            emitDisplay(display)
        }
        restartCapture()
    }

    /// Rebuilds capture after the display's backing size changed. The display and the
    /// stream size stay as they are; decoders get a keyframe set on the new picture.
    private func restartCapture() {
        guard let display, !stopped else { return }
        capture?.stopAndWait()
        capture = nil
        pendingSets.removeAll()
        lastBuffer = nil
        lastPTS = .invalid
        stillSent = false
        startCapture(display)
    }

    private func emitDisplay(_ display: VirtualDisplay) {
        let bounds = CGDisplayBounds(display.displayID)
        guard bounds.width > 0, bounds.height > 0 else { return }
        emitEvent([
            "event": "display",
            "displayId": Int(display.displayID),
            "widthPt": Int(bounds.width.rounded()),
            "heightPt": Int(bounds.height.rounded()),
            "x": Int(bounds.minX.rounded()),
            "y": Int(bounds.minY.rounded()),
        ])
    }

    private func rememberMode(_ info: DisplayModeInfo) {
        activePointWidth = info.pointWidth
        activePointHeight = info.pointHeight
        activePixelWidth = info.pixelWidth
        activePixelHeight = info.pixelHeight
    }

    private func closestPreset(_ scale: Double) -> Double {
        VirtualDisplay.presetScales.min { abs($0 - scale) < abs($1 - scale) } ?? scale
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
        guard !stopped, settings.idleRefresh, !stillSent, let buffer = lastBuffer else { return }
        guard lastPTS.isValid else { return }
        let backlog = client.backlog()
        guard backlog.frames <= 2, backlog.bytes <= 1_500_000 else { return }
        let cutter = tiled ? self.cutter : nil
        if tiled, cutter == nil { return }
        stillSent = true
        let pts = CMTimeAdd(lastPTS, CMTime(value: 1_000, timescale: 1_000_000))
        lastPTS = pts
        if let cutter {
            encodeTiles(buffer, pts: pts, keyframe: true, highQuality: true, mask: cutter.fullMask)
        } else {
            encoder?.encode(buffer, pts: pts, forceKeyframe: true, highQuality: true)
        }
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
        pollDisplayMode()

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

private func round2(_ value: Double) -> Double {
    (value * 100).rounded() / 100
}
