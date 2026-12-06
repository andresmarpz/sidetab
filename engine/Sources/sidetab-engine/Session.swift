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

    var area: Int64 { Int64(widthPx) * Int64(heightPx) }
    var tileCount: Int { tilesX * tilesY }
    var tiled: Bool { tileCount > 1 }
}

struct ScaledRung: Equatable {
    let widthPx: Int
    let heightPx: Int
    let maxFps: Int

    var megapixels: Double { Double(widthPx) * Double(heightPx) / 1_000_000 }
}

struct HybridCaps {
    let scaled: [ScaledRung]
    let adaptive: Bool
}

struct HybridPlan {
    let canvasWidth: Int
    let canvasHeight: Int
    let native: StreamMode?
    let rungs: [ScaledRung]
    let fps: Int
}

struct Hello {
    let device: String
    let widthPx: Int
    let heightPx: Int
    let densityDpi: Double
    let maxFps: Int
    let decoder: String?
    let modes: [StreamMode]
    let supportsPngStills: Bool
    let hybrid: HybridCaps?
    /// The tablet draws the pointer itself from CURSOR_SHAPE / CURSOR_POS.
    let supportsCursor: Bool
    let active: Bool

    private static let maxDimension = 16_384

    static func parse(_ data: Data) -> Hello? {
        guard let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              parseStrictInt(object["protocol"]) == 3 else { return nil }
        let active: Bool
        if let rawActive = object["active"] {
            guard let parsedActive = parseStrictBool(rawActive) else { return nil }
            active = parsedActive
        } else {
            active = true
        }
        let width = (object["widthPx"] as? NSNumber)?.intValue ?? 0
        let height = (object["heightPx"] as? NSNumber)?.intValue ?? 0
        guard width > 1, height > 1, width <= maxDimension, height <= maxDimension else { return nil }
        let device = (object["device"] as? String) ?? "tablet"
        let rawDpi = (object["densityDpi"] as? NSNumber)?.doubleValue ?? 240
        let dpi = rawDpi.isFinite && rawDpi > 1 ? rawDpi : 240
        let rawMaxFps = (object["maxFps"] as? NSNumber)?.intValue ?? 60
        let maxFps = max(1, min(rawMaxFps, 240))
        let decoder = object["decoder"] as? String
        let landscapeWidth = max(width, height)
        let landscapeHeight = min(width, height)

        var modes: [StreamMode] = []
        if let entries = object["modes"] as? [[String: Any]] {
            for entry in entries {
                let modeWidth = (entry["widthPx"] as? NSNumber)?.intValue ?? 0
                let modeHeight = (entry["heightPx"] as? NSNumber)?.intValue ?? 0
                guard modeWidth > 1, modeHeight > 1,
                      modeWidth <= maxDimension, modeHeight <= maxDimension else { continue }
                let modeFps = (entry["maxFps"] as? NSNumber)?.intValue ?? 60
                let widthPx = modeWidth & ~1
                let heightPx = modeHeight & ~1
                let requestedX = (entry["tilesX"] as? NSNumber)?.intValue ?? 1
                let requestedY = (entry["tilesY"] as? NSNumber)?.intValue ?? 1
                guard requestedX >= 1, requestedY >= 1,
                      requestedX <= 8, requestedY <= 8,
                      requestedX * requestedY <= 8,
                      widthPx % requestedX == 0,
                      heightPx % requestedY == 0,
                      (widthPx / requestedX) % 2 == 0,
                      (heightPx / requestedY) % 2 == 0 else { continue }
                modes.append(StreamMode(
                    widthPx: widthPx,
                    heightPx: heightPx,
                    maxFps: max(1, min(modeFps > 0 ? modeFps : 60, 240)),
                    tilesX: requestedX,
                    tilesY: requestedY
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

        let stills = (object["stills"] as? [String]) ?? []
        let cursor = (object["cursor"] as? [String]) ?? []
        let supportsPngStills = stills.contains("png")
        let hybrid = supportsPngStills
            ? parseHybrid(object["hybrid"], canvasWidth: landscapeWidth & ~1, canvasHeight: landscapeHeight & ~1)
            : nil

        return Hello(
            device: device,
            widthPx: landscapeWidth & ~1,
            heightPx: landscapeHeight & ~1,
            densityDpi: dpi,
            maxFps: maxFps,
            decoder: decoder,
            modes: modes,
            supportsPngStills: supportsPngStills,
            hybrid: hybrid,
            supportsCursor: cursor.contains("png"),
            active: active
        )
    }

    private static func parseHybrid(_ value: Any?, canvasWidth: Int, canvasHeight: Int) -> HybridCaps? {
        guard let object = value as? [String: Any],
              let entries = object["scaled"] as? [[String: Any]] else { return nil }
        let canvasArea = Int64(canvasWidth) * Int64(canvasHeight)
        let canvasAspect = Double(canvasWidth) / Double(canvasHeight)
        var rungs: [ScaledRung] = []
        for entry in entries {
            let width = (entry["widthPx"] as? NSNumber)?.intValue ?? 0
            let height = (entry["heightPx"] as? NSNumber)?.intValue ?? 0
            guard width > 0, height > 0,
                  width <= 4096, height <= 4096,
                  width % 8 == 0, height % 8 == 0 else { continue }
            guard Int64(width) * Int64(height) < canvasArea else { continue }
            let aspect = Double(width) / Double(height)
            guard abs(aspect - canvasAspect) <= canvasAspect * 0.01 else { continue }
            let fps = (entry["maxFps"] as? NSNumber)?.intValue ?? 60
            guard fps >= 30 else { continue }
            rungs.append(ScaledRung(widthPx: width, heightPx: height, maxFps: fps))
        }
        rungs.sort { lhs, rhs in
            if lhs.widthPx * lhs.heightPx != rhs.widthPx * rhs.heightPx {
                return lhs.widthPx * lhs.heightPx > rhs.widthPx * rhs.heightPx
            }
            return lhs.widthPx > rhs.widthPx
        }
        var unique: [ScaledRung] = []
        for rung in rungs where !unique.contains(where: { $0.widthPx == rung.widthPx && $0.heightPx == rung.heightPx }) {
            unique.append(rung)
            if unique.count == 4 { break }
        }
        guard !unique.isEmpty else { return nil }
        return HybridCaps(scaled: unique, adaptive: parseStrictBool(object["adaptive"]) ?? false)
    }

    func hybridPlan(desiredFps: Int, dynamic: Bool) -> HybridPlan? {
        guard dynamic, supportsPngStills, let hybrid else { return nil }
        let native = modes.first.flatMap { mode in
            mode.widthPx == widthPx && mode.heightPx == heightPx ? mode : nil
        }
        let eligible = hybrid.scaled.filter { $0.maxFps >= min(desiredFps, 60) }
        let rungs = hybrid.adaptive ? eligible : Array(eligible.prefix(1))
        guard let first = rungs.first else { return nil }
        let fps = min(desiredFps, native?.maxFps ?? first.maxFps)
        return HybridPlan(
            canvasWidth: widthPx,
            canvasHeight: heightPx,
            native: native,
            rungs: rungs,
            fps: fps
        )
    }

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

func hybridConfigObject(_ plan: HybridPlan) -> [String: Any] {
    [
        "native": plan.native != nil,
        "scaled": plan.rungs.map { ["widthPx": $0.widthPx, "heightPx": $0.heightPx] },
    ]
}

final class Session {
    let client: ClientConnection
    let hello: Hello

    private(set) var streamMode: StreamMode
    private(set) var streamFps: Int

    private var hostName: String
    private let serial: UInt32
    // One queue serializes virtual display teardown before a new client creates its display.
    private static let sharedQueue = DispatchQueue(label: "com.andresmarpz.sidetab.session", qos: .userInteractive)
    private let queue = Session.sharedQueue
    private let inputQueue = DispatchQueue(label: "com.andresmarpz.sidetab.input", qos: .userInteractive)
    private let stillEncodeQueue = DispatchQueue(label: "com.andresmarpz.sidetab.stills", qos: .utility, attributes: .concurrent)
    private let untiledEncodeQueue = DispatchQueue(label: "com.andresmarpz.sidetab.encode.untiled", qos: .userInteractive)
    private var tileEncodeQueues: [DispatchQueue] = []
    private var encodeCancelFlag = CancelFlag()

    private final class CancelFlag {
        private let lock = NSLock()
        private var _cancelled = false
        var cancelled: Bool {
            lock.lock(); let v = _cancelled; lock.unlock(); return v
        }
        func cancel() {
            lock.lock(); _cancelled = true; lock.unlock()
        }
    }
    private let emitEvent: ([String: Any]) -> Void
    private let onScaleChanged: (Double) -> Void
    private let onStreamChanged: (StreamMode, Int) -> Void
    private let onEnded: (Session, String) -> Void
    private let telemetry: TelemetryHub?

    private let stateLock = NSLock()
    private var _cancelling = false

    private let frameLock = NSLock()
    private var latestFrame: LatestFrame?
    private var frameDrainScheduled = false
    private var coalescedSkipped = 0

    private var settings: Settings
    private var display: VirtualDisplay?
    private var capture: Capture?
    private var cursorTracker: CursorTracker?
    private var encoder: Encoder?
    private var tileEncoders: [Encoder] = []
    private var scaledEncoders: [Encoder] = []
    private var scalers: [Scaler] = []
    private var cutter: TileCutter?
    private var timer: DispatchSourceTimer?
    private var idleTimer: DispatchSourceTimer?
    private var retryTimer: DispatchSourceTimer?
    private var stillTimer: DispatchSourceTimer?
    private var stillTracker: StillTracker?
    private var pendingDirtyBlocks: BlockMask?
    private var untiledPendingDirty: [UInt64: BlockMask] = [:]
    private var stillInFlight = false
    private var stillGeneration: UInt64 = 0
    private var hasSentVideoFrame = false
    private var loggedStillCaptureError = false

    private var started = false
    private var stopped = false
    private var pipelineGeneration: UInt64 = 0
    private var forceKeyframe = true
    private var keyframeReason = "initial"
    private var keyframeTarget: UInt8 = 0x03
    private var scaledNeedsKey = false
    private var lastKeyframeSubmittedAt: CFTimeInterval = 0
    private static let keyframeRequestCooldown: CFTimeInterval = 0.4

    private var inputDisplayID: CGDirectDisplayID = 0
    private var inputVideoHeight = 0
    private var pointerDown = false
    private var lastPointerPoint: CGPoint?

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
    private var untiledInFlight = 0
    private var untiledEncodeStarts: [UInt64: Double] = [:]
    private var untiledTimings: [UInt64: (scPtsUs: UInt64, capUs: UInt64, encStartUs: UInt64, keyReason: String?)] = [:]

    private var lastBuffer: CVPixelBuffer?
    private var lastPTS = CMTime.invalid
    private var lastCapUs: UInt64 = 0
    private var lastScPtsUs: UInt64 = 0
    private var lastSubmittedPtsMicros: UInt64 = 0
    private var frameSequence: UInt64 = 0
    private var stillSent = false
    private var idleRetries = 0
    private var deferredFramePending = false
    private var pendingDirtyMask: UInt8 = 0

    private var pendingSets: [PendingSet] = []
    /// Tiled sets sent but not yet acknowledged as shown by the tablet (PRESENTED_ACK).
    private var unackedSets: [(pts: UInt64, sentAt: Double)] = []
    /// True once the tablet has sent an ACK; older tablets never do, and are not gated.
    private var acksSeen = false
    /// Sets allowed between the socket and the tablet's screen. At 60 fps about 2.4 are in
    /// flight (wire + decode + hold ~40 ms). The tablet decodes a 4-tile set in ~17-19 ms, so
    /// a burst (Wi-Fi) leaves a decoder backlog that never drains; past this many, captures
    /// wait and the newest one goes instead. Measured: 5 kept a set standing in the queue
    /// (p50 +18 ms), 3 cost 2-5 fps, no gate let Wi-Fi back up for seconds.
    private static let maxUnackedSets = 4
    /// An unacknowledged set older than this was lost or dropped; stop waiting for it.
    private static let unackedTimeout: Double = 0.5
    private var lastFullSetAt = 0.0
    /// When each tile last went out as a keyframe, for the staggered safety refresh.
    private var tileKeyframeAt: [Double] = []
    private var lastTileRefreshAt = 0.0
    /// Each tile is re-sent as a keyframe at least this often, one tile at a time, so a lost or
    /// corrupted reference heals without a whole-picture keyframe burst on the wire.
    private static let tileRefreshInterval: Double = 10

    private struct LatestFrame {
        let capture: Capture
        let buffer: CVPixelBuffer
        let pts: CMTime
        let scPtsUs: UInt64
        let capUs: UInt64
        var dirty: [CGRect]
        var unknownDirty: Bool
    }

    private struct PendingSet {
        let ptsMicros: UInt64
        let mask: UInt8
        let keyframe: Bool
        let started: Double
        let scPtsUs: UInt64
        let capUs: UInt64
        let encStartUs: UInt64
        let cutDoneUs: UInt64
        let keyReason: String?
        let dirtyBlocks: BlockMask?
        var tiles: [Int: (data: Data, keyframe: Bool)] = [:]

        var expected: Int { mask.nonzeroBitCount }
        var complete: Bool { tiles.count >= expected }
    }

    private var tiled: Bool { streamMode.tiled }
    private var maxAllowedFrameQP: Int {
        if settings.bitrateMbps >= 40 { return 36 }
        if settings.bitrateMbps >= 20 { return 38 }
        return 40
    }

    private var isCancelling: Bool {
        stateLock.lock()
        let value = _cancelling
        stateLock.unlock()
        return value
    }

    private func markCancelling() {
        stateLock.lock()
        _cancelling = true
        stateLock.unlock()
    }

    init(
        client: ClientConnection,
        hello: Hello,
        settings: Settings,
        hostName: String,
        serial: UInt32 = 1,
        telemetry: TelemetryHub? = nil,
        emit: @escaping ([String: Any]) -> Void,
        onScaleChanged: @escaping (Double) -> Void,
        onStreamChanged: @escaping (StreamMode, Int) -> Void,
        ended: @escaping (Session, String) -> Void
    ) {
        self.client = client
        self.hello = hello
        self.settings = settings
        self.hostName = hostName
        self.serial = serial
        self.telemetry = telemetry
        self.emitEvent = emit
        self.onScaleChanged = onScaleChanged
        self.onStreamChanged = onStreamChanged
        self.onEnded = ended
        let selection = hello.selectMode(desiredFps: settings.fps, prefer: settings.prefer)
        self.streamMode = selection.mode
        self.streamFps = selection.fps
        self.activeScale = settings.scale
        client.onAck = { [weak self] pts, stats in
            guard let self else { return }
            self.queue.async { self.recordAck(pts, stats: stats) }
        }
        if let telemetry {
            client.onPresented = { data, hostRecvUs in
                guard telemetry.isActive, let report = PresentedReport.parse(data) else { return }
                if report.isCursorDraw {
                    telemetry.emitLine("{\"t\":\"curp\",\"sampleUs\":\(report.ptsMicros),\"tabDrawUs\":\(report.tabletPresentUs),\"ackRecvUs\":\(hostRecvUs)}")
                } else if report.isClockSync {
                    let rttUs = hostRecvUs >= report.ptsMicros ? (hostRecvUs - report.ptsMicros) : 0
                    telemetry.emitLine(
                        "{\"t\":\"sync\",\"hostSendUs\":\(report.ptsMicros),\"tabletUs\":\(report.tabletPresentUs),\"hostRecvUs\":\(hostRecvUs),\"rttUs\":\(rttUs)}"
                    )
                } else {
                    telemetry.emitLine(
                        "{\"t\":\"pres\",\"pts\":\(report.ptsMicros),\"ackRecvUs\":\(hostRecvUs),\"tabPresentUs\":\(report.tabletPresentUs),\"tabRecvFirstUs\":\(report.tabletRecvFirstUs),\"recvSpanUs\":\(report.recvSpanUs),\"inputWaitUs\":\(report.inputWaitUs),\"decodeUs\":\(report.decodeUs),\"presentHoldUs\":\(report.presentHoldUs),\"tabDrop\":\(report.tabletDropped),\"tabInc\":\(report.tabletIncomplete),\"inc\":\(report.isIncomplete),\"key\":\(report.isKeyframe),\"late\":\(report.isLateDrop),\"tilesPres\":\(report.tilesPresented),\"tilesExp\":\(report.tilesExpected),\"inFlight\":\(report.inFlight)}"
                    )
                }
            }
        }
    }

    func setTelemetryEnabled(_ enabled: Bool) {
        queue.async {
            guard !self.stopped else { return }
            self.client.sendTelemetryControl(mode: enabled ? 1 : 0)
            if enabled {
                self.emitTelemetryHello()
                self.sendClockSyncBurst(count: 8)
            }
        }
    }

    func handleTelemetryCommand(_ cmd: String) {
        queue.async {
            guard !self.stopped else { return }
            switch cmd {
            case "sync":
                self.sendClockSyncBurst(count: 8)
            case "hello", "info":
                self.emitTelemetryHello()
            default:
                break
            }
        }
    }

    private func emitTelemetryHello() {
        guard let telemetry, telemetry.isActive else { return }
        let transport = client.isLoopback ? "usb" : "wifi"
        let peerEscaped = client.peer.replacingOccurrences(of: "\"", with: "\\\"")
        telemetry.emitLine(
            "{\"t\":\"hello\",\"transport\":\"\(transport)\",\"peer\":\"\(peerEscaped)\",\"widthPx\":\(streamMode.widthPx),\"heightPx\":\(streamMode.heightPx),\"tilesX\":\(streamMode.tilesX),\"tilesY\":\(streamMode.tilesY),\"fps\":\(streamFps),\"bitrateMbps\":\(settings.bitrateMbps),\"lossless\":\(settings.lossless),\"idleRefresh\":\(settings.idleRefresh),\"tsUs\":\(hostUptimeMicros())}"
        )
    }

    private func sendClockSyncBurst(count: Int) {
        guard !stopped else { return }
        let generation = pipelineGeneration
        for i in 0..<count {
            let delayMs = i * 15
            queue.asyncAfter(deadline: .now() + .milliseconds(delayMs)) { [weak self] in
                guard let self, !self.stopped, self.pipelineGeneration == generation,
                      self.telemetry?.isActive == true else { return }
                self.client.sendTelemetryControl(mode: 2, hostTimeMicros: hostUptimeMicros())
            }
        }
    }

    func start() {
        queue.async { self.startPipeline() }
    }

    func updateHostName(_ name: String) {
        queue.async { self.hostName = name }
    }

    func reconfigure(_ newSettings: Settings, rebuild: Bool) {
        queue.async {
            guard !self.stopped, !self.isCancelling else { return }
            let oldSettings = self.settings
            self.settings = newSettings
            if !newSettings.idleRefresh {
                self.cancelIdleRefresh()
            }
            let heavy = newSettings.fps != oldSettings.fps
                || newSettings.prefer != oldSettings.prefer
                || newSettings.bitrateMbps != oldSettings.bitrateMbps
                || newSettings.dynamicResolution != oldSettings.dynamicResolution
            let scaleChanged = abs(newSettings.scale - self.activeScale) > 0.005
            let positionChanged = oldSettings.position != newSettings.position
            if heavy {
                self.logMessage("reconfiguring: scale \(newSettings.scale), \(newSettings.fps) fps, \(newSettings.bitrateMbps) Mbps, prefer \(newSettings.prefer)")
                self.teardownPipeline()
                self.startPipeline()
                if !self.stopped, self.started {
                    self.onStreamChanged(self.streamMode, self.streamFps)
                }
                return
            }
            if scaleChanged {
                self.selectDisplayScale(newSettings.scale)
            }
            if newSettings.lossless != oldSettings.lossless {
                self.handleLosslessToggled(enabled: newSettings.lossless)
            }
            if positionChanged || (scaleChanged && newSettings.position != "auto") {
                self.logMessage("moving display \(newSettings.position)")
                if let display = self.display {
                    DispatchQueue.main.sync { display.position(newSettings.position) }
                    self.emitDisplay(display)
                }
            } else if !scaleChanged, rebuild {
                self.logMessage("configure matches the live stream, nothing to do")
            }
        }
    }

    func handle(type: UInt8, payload: Data) {
        switch type {
        case Wire.pointer:
            guard payload.count >= 9 else { return }
            let bytes = [UInt8](payload)
            let phase = bytes[0]
            let x = readFloat(bytes, 1)
            let y = readFloat(bytes, 5)
            inputQueue.async {
                guard self.inputDisplayID != 0 else { return }
                let updated = Input.pointer(
                    displayID: self.inputDisplayID,
                    phase: phase,
                    x: x,
                    y: y,
                    isDown: self.pointerDown,
                    lastPoint: self.lastPointerPoint
                )
                self.pointerDown = updated.isDown
                self.lastPointerPoint = updated.lastPoint
                self.cursorTracker?.nudge()
            }
        case Wire.scroll:
            guard payload.count >= 8 else { return }
            let bytes = [UInt8](payload)
            let dx = readFloat(bytes, 0)
            let dy = readFloat(bytes, 4)
            inputQueue.async {
                guard self.inputDisplayID != 0 else { return }
                Input.scroll(
                    displayID: self.inputDisplayID,
                    videoHeight: self.inputVideoHeight,
                    dx: dx,
                    dy: dy
                )
            }
        case Wire.rightClick:
            guard payload.count >= 8 else { return }
            let bytes = [UInt8](payload)
            let x = readFloat(bytes, 0)
            let y = readFloat(bytes, 4)
            inputQueue.async {
                guard self.inputDisplayID != 0 else { return }
                Input.rightClick(displayID: self.inputDisplayID, x: x, y: y)
            }
        case Wire.keyframeRequest:
            let target = payload.first ?? 0x03
            queue.async {
                guard !self.stopped else { return }
                self.keyframeTarget |= target
                if target & 0x02 != 0 {
                    self.scaledNeedsKey = true
                }
                guard target & 0x01 != 0 else { return }
                // A keyframe already on its way answers this request. Full keyframe sets are
                // large; answering every request during a burst of drops feeds a storm.
                if CACurrentMediaTime() - self.lastKeyframeSubmittedAt < Self.keyframeRequestCooldown {
                    return
                }
                self.forceKeyframe = true
                self.keyframeReason = "request"
                self.sendImmediateKeyframeIfPossible()
            }
        case Wire.ping:
            client.send(type: Wire.hostPong, payload: payload)
        case Wire.pong:
            client.recordPong(payload, receivedMicros: DispatchTime.now().uptimeNanoseconds / 1000)
        default:
            break
        }
    }

    func stop(
        reason: String?,
        sendBye: Bool,
        closeClient: Bool = true,
        deactivatedReason: String? = nil,
        completion: (() -> Void)? = nil
    ) {
        markCancelling()
        inputQueue.async {
            if self.pointerDown {
                Input.releasePointer(at: self.lastPointerPoint)
                self.pointerDown = false
            }
            self.inputDisplayID = 0
            self.inputVideoHeight = 0
        }
        queue.async {
            self.stopLocked(
                reason: reason,
                sendBye: sendBye,
                closeClient: closeClient,
                deactivatedReason: deactivatedReason
            )
            completion?()
        }
    }

    private func stopLocked(
        reason: String?,
        sendBye: Bool,
        closeClient: Bool,
        deactivatedReason: String? = nil
    ) {
        guard !stopped else { return }
        stopped = true
        pipelineGeneration &+= 1
        if let deactivatedReason {
            client.send(type: Wire.deactivated, payload: ClientConnection.reasonPayload(deactivatedReason))
        }
        logMessage("stopping (\(reason ?? "no reason"), bye \(sendBye), deactivated \(deactivatedReason != nil))")
        cancelIdleRefresh()
        cancelCongestionRetry()
        stopStillTimer()
        stillGeneration &+= 1
        stillInFlight = false
        stillTracker = nil
        pendingDirtyBlocks = nil
        untiledPendingDirty.removeAll()
        hasSentVideoFrame = false
        timer?.cancel()
        timer = nil
        clearLatestFrame()
        releasePointerAndDisableInput()
        capture?.stopAndWait()
        capture = nil
        cursorTracker?.stop()
        cursorTracker = nil
        encodeCancelFlag.cancel()
        untiledEncodeQueue.sync {}
        tileEncodeQueues.forEach { $0.sync {} }
        tileEncodeQueues = []
        encoder?.invalidate()
        encoder = nil
        tileEncoders.forEach { $0.invalidate() }
        tileEncoders = []
        cutter = nil
        pendingSets.removeAll()
        unackedSets.removeAll()
        untiledInFlight = 0
        untiledEncodeStarts.removeAll()
        untiledTimings.removeAll()
        client.onPresented = nil
        lastBuffer = nil
        lastPTS = .invalid
        deferredFramePending = false
        pendingDirtyMask = 0
        if let display = display {
            self.display = nil
            DispatchQueue.main.sync { display.destroy() }
            logMessage("display destroyed")
        }
        if closeClient {
            client.close(reason: sendBye ? reason : nil)
        }
        onEnded(self, reason ?? "connection closed")
    }

    private func releasePointerAndDisableInput() {
        inputQueue.sync {
            if self.pointerDown {
                Input.releasePointer(at: self.lastPointerPoint)
                self.pointerDown = false
            }
            self.inputDisplayID = 0
            self.inputVideoHeight = 0
        }
    }

    // MARK: - Pipeline

    private func startPipeline() {
        guard !started, !stopped, !isCancelling else { return }
        started = true
        pipelineGeneration &+= 1
        let generation = pipelineGeneration

        let selection = hello.selectMode(desiredFps: settings.fps, prefer: settings.prefer)
        streamMode = selection.mode
        streamFps = selection.fps
        let streamWidth = streamMode.widthPx
        let streamHeight = streamMode.heightPx

        let display = VirtualDisplay(
            pixelWidth: hello.widthPx,
            pixelHeight: hello.heightPx,
            dpi: hello.densityDpi,
            scale: settings.scale,
            fps: streamFps,
            serial: serial
        )
        display.onModeChanged = { [weak self] in
            self?.queue.async { self?.pollDisplayMode() }
        }
        self.display = display
        var active = false
        for attempt in 1...3 {
            if isCancelling || stopped { break }
            let created = DispatchQueue.main.sync(execute: { display.create() })
            if created, display.waitForActive(timeout: 1.2, isCancelled: { [weak self] in self?.isCancelling ?? true }) {
                active = true
                break
            }
            if isCancelling || stopped {
                DispatchQueue.main.sync { display.destroy() }
                break
            }
            if created {
                logMessage("display \(display.displayID) did not activate, applying settings again")
                _ = DispatchQueue.main.sync { display.reapply() }
                if display.waitForActive(timeout: 1.5, isCancelled: { [weak self] in self?.isCancelling ?? true }) {
                    active = true
                    break
                }
            }
            logMessage("virtual display attempt \(attempt) did not activate")
            DispatchQueue.main.sync { display.destroy() }
            if isCancelling || stopped { break }
            Thread.sleep(forTimeInterval: 0.3)
        }
        if isCancelling || stopped {
            if self.display === display {
                self.display = nil
                DispatchQueue.main.sync { display.destroy() }
            }
            started = false
            return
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
        inputQueue.sync {
            self.inputDisplayID = display.displayID
            self.inputVideoHeight = streamHeight
        }
        if let info = display.currentMode() {
            activeScale = closestPreset(info.scale)
            rememberMode(info)
            if abs(info.scale - settings.scale) > 0.01 {
                let requested = settings.scale
                settings.scale = activeScale
                logMessage("display came up at \(info.pointWidth)x\(info.pointHeight) points instead of scale \(requested)")
                onScaleChanged(activeScale)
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
                    highQualityBitrateMbps: tileHighQuality,
                    maxAllowedFrameQP: maxAllowedFrameQP
                ) else {
                    encoders.forEach { $0.invalidate() }
                    fail("the H.264 encoder for tile \(index) could not be created")
                    return
                }
                encoder.onSample = { [weak self] data, keyframe, pts in
                    guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                    self.handleTileOutput(tile: index, data: data, keyframe: keyframe, ptsMicros: pts)
                }
                encoder.onDrop = { [weak self] pts in
                    guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                    self.handleTileDrop(tile: index, ptsMicros: pts)
                }
                encoder.onError = { [weak self] message in
                    guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                    self.logMessage("tile \(index) encoder: \(message)")
                }
                encoders.append(encoder)
            }
            self.tileEncoders = encoders
            self.tileEncodeQueues = (0..<cutter.tileCount).map { idx in
                DispatchQueue(label: "com.andresmarpz.sidetab.encode.tile.\(idx)", qos: .userInteractive)
            }
            self.encodeCancelFlag = CancelFlag()
        } else {
            guard let encoder = Encoder(
                width: streamWidth,
                height: streamHeight,
                fps: streamFps,
                bitrateMbps: settings.bitrateMbps,
                queue: queue,
                maxAllowedFrameQP: maxAllowedFrameQP
            ) else {
                fail("the H.264 encoder could not be created")
                return
            }
            encoder.onSample = { [weak self] data, keyframe, pts in
                guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                self.sendFrame(data, keyframe: keyframe, ptsMicros: pts)
            }
            encoder.onDrop = { [weak self] pts in
                guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                self.handleUntiledDrop(ptsMicros: pts)
            }
            encoder.onError = { [weak self] message in
                guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                self.logMessage("encoder: \(message)")
            }
            self.encoder = encoder
            self.encodeCancelFlag = CancelFlag()
        }

        guard !isCancelling, !stopped else {
            teardownPipeline()
            return
        }

        let tracker = StillTracker(
            widthPx: streamWidth,
            heightPx: streamHeight,
            isLoopback: client.isLoopback,
            now: CACurrentMediaTime()
        )
        stillTracker = tracker
        pendingDirtyBlocks = tracker.emptyMask()
        untiledPendingDirty.removeAll()
        stillInFlight = false
        stillGeneration &+= 1
        hasSentVideoFrame = false
        loggedStillCaptureError = false

        sendConfig()
        if telemetry?.isActive == true {
            emitTelemetryHello()
            client.sendTelemetryControl(mode: 1)
            sendClockSyncBurst(count: 8)
        }
        startCapture(display)
        startTimer()
        startStillTimer()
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
            fps: streamFps,
            showsCursor: !hello.supportsCursor
        )
        if hello.supportsCursor {
            cursorTracker?.stop()
            let client = self.client
            let tracker = CursorTracker(displayID: display.displayID, streamWidth: streamMode.widthPx) { type, payload in
                client.send(type: type, payload: payload)
            }
            cursorTracker = tracker
            tracker.start()
        }
        let generation = pipelineGeneration
        capture.onFrame = { [weak self, weak capture] buffer, pts, dirty, displayUs in
            guard let self, let capture else { return }
            if let telemetry = self.telemetry, telemetry.isActive {
                // Capture lag: display (composite) time -> SCK callback, joined on the pts.
                telemetry.emitLine("{\"t\":\"cap\",\"ptsUs\":\(Encoder.ptsMicros(from: pts)),\"dispUs\":\(displayUs),\"cbUs\":\(hostUptimeMicros())}")
            }
            self.enqueueLatestFrame(capture: capture, buffer: buffer, pts: pts, dirty: dirty)
        }
        capture.onError = { [weak self] message in
            self?.handleCaptureError(message, generation: generation)
        }
        self.capture = capture
        forceKeyframe = true
        capture.start()
    }

    private func enqueueLatestFrame(capture: Capture, buffer: CVPixelBuffer, pts: CMTime, dirty: [CGRect]) {
        let capUs = hostUptimeMicros()
        let scPtsUs = Encoder.ptsMicros(from: pts)
        let shouldSchedule: Bool
        frameLock.lock()
        if let existing = latestFrame, existing.capture === capture {
            coalescedSkipped += 1
            let unknown = existing.unknownDirty || dirty.isEmpty
            let merged = unknown ? [] : (existing.dirty + dirty)
            latestFrame = LatestFrame(capture: capture, buffer: buffer, pts: pts, scPtsUs: scPtsUs, capUs: capUs, dirty: merged, unknownDirty: unknown)
        } else {
            latestFrame = LatestFrame(capture: capture, buffer: buffer, pts: pts, scPtsUs: scPtsUs, capUs: capUs, dirty: dirty, unknownDirty: dirty.isEmpty)
        }
        if frameDrainScheduled {
            shouldSchedule = false
        } else {
            frameDrainScheduled = true
            shouldSchedule = true
        }
        frameLock.unlock()
        if shouldSchedule {
            queue.async { [weak self] in self?.drainLatestFrame() }
        }
    }

    private func clearLatestFrame() {
        frameLock.lock()
        latestFrame = nil
        frameDrainScheduled = false
        coalescedSkipped = 0
        frameLock.unlock()
    }

    private func drainLatestFrame() {
        frameLock.lock()
        let frame = latestFrame
        let dropped = coalescedSkipped
        latestFrame = nil
        coalescedSkipped = 0
        frameDrainScheduled = false
        frameLock.unlock()

        skippedFrames += dropped
        if dropped > 0, let telemetry, telemetry.isActive {
            let bl = client.backlog()
            telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(hostUptimeMicros()),\"reason\":\"coalesced\",\"count\":\(dropped),\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes),\"pendingSets\":\(pendingSets.count)}")
        }
        guard let frame, !stopped, self.capture === frame.capture else { return }
        if tiled {
            handleTiledFrame(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs, dirty: frame.dirty, unknownDirty: frame.unknownDirty)
        } else {
            handleFrame(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs, dirty: frame.dirty, unknownDirty: frame.unknownDirty)
        }
    }

    private func teardownPipeline() {
        pipelineGeneration &+= 1
        cancelIdleRefresh()
        cancelCongestionRetry()
        stopStillTimer()
        stillGeneration &+= 1
        stillInFlight = false
        stillTracker = nil
        pendingDirtyBlocks = nil
        untiledPendingDirty.removeAll()
        hasSentVideoFrame = false
        timer?.cancel()
        timer = nil
        clearLatestFrame()
        releasePointerAndDisableInput()
        capture?.stopAndWait()
        capture = nil
        cursorTracker?.stop()
        cursorTracker = nil
        encodeCancelFlag.cancel()
        untiledEncodeQueue.sync {}
        tileEncodeQueues.forEach { $0.sync {} }
        tileEncodeQueues = []
        encoder?.invalidate()
        encoder = nil
        tileEncoders.forEach { $0.invalidate() }
        tileEncoders = []
        scaledEncoders.forEach { $0.invalidate() }
        scaledEncoders = []
        scalers.forEach { $0.invalidate() }
        scalers = []
        cutter = nil
        pendingSets.removeAll()
        unackedSets.removeAll()
        untiledInFlight = 0
        untiledEncodeStarts.removeAll()
        untiledTimings.removeAll()
        lastBuffer = nil
        lastPTS = .invalid
        stillSent = false
        idleRetries = 0
        deferredFramePending = false
        pendingDirtyMask = 0
        frameSequence = 0
        if let display = display {
            self.display = nil
            DispatchQueue.main.sync { display.destroy() }
        }
        started = false
        forceKeyframe = true
    }

    func createScaledPath(_ plan: HybridPlan, generation: UInt64) -> Bool {
        var encoders: [Encoder] = []
        var scalers: [Scaler] = []
        for (index, rung) in plan.rungs.enumerated() {
            guard let encoder = Encoder(
                width: rung.widthPx,
                height: rung.heightPx,
                fps: plan.fps,
                bitrateMbps: settings.bitrateMbps,
                queue: queue,
                highQualityBitrateMbps: nil,
                maxAllowedFrameQP: maxAllowedFrameQP
            ), let scaler = Scaler(width: rung.widthPx, height: rung.heightPx) else {
                log("scaled path: rung \(rung.widthPx)x\(rung.heightPx) could not be created")
                break
            }
            encoder.onSample = { [weak self] data, keyframe, pts in
                guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                self.handleScaledOutput(rung: index, data: data, keyframe: keyframe, ptsMicros: pts)
            }
            encoder.onDrop = { [weak self] pts in
                guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                self.handleScaledDrop(rung: index, ptsMicros: pts)
            }
            encoder.onError = { [weak self] message in
                guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                self.logMessage("scaled rung \(index) encoder: \(message)")
            }
            encoders.append(encoder)
            scalers.append(scaler)
        }
        guard !encoders.isEmpty else { return false }
        scaledEncoders = encoders
        self.scalers = scalers
        return true
    }

    private func handleScaledOutput(rung: Int, data: Data, keyframe: Bool, ptsMicros: UInt64) {
        guard !stopped else { return }
    }

    private func handleScaledDrop(rung: Int, ptsMicros: UInt64) {
        guard !stopped else { return }
    }

    private func sendConfig() {
        let config: [String: Any] = [
            "protocol": 3,
            "codec": "h264",
            "widthPx": streamMode.widthPx,
            "heightPx": streamMode.heightPx,
            "fps": streamFps,
            "host": hostName,
            "tilesX": streamMode.tilesX,
            "tilesY": streamMode.tilesY,
            "acks": true,
        ]
        guard let payload = try? JSONSerialization.data(withJSONObject: config, options: [.sortedKeys, .withoutEscapingSlashes]) else { return }
        client.send(type: Wire.config, payload: payload)
    }

    private func nextPts(_ rawPts: CMTime) -> (cmTime: CMTime, micros: UInt64) {
        var micros = Encoder.ptsMicros(from: rawPts)
        if micros <= lastSubmittedPtsMicros {
            micros = lastSubmittedPtsMicros + 1
        }
        lastSubmittedPtsMicros = micros
        return (CMTime(value: Int64(micros), timescale: 1_000_000), micros)
    }

    private func recordDirtyBlocks(_ dirty: [CGRect], unknown: Bool, now: Double) {
        guard let tracker = stillTracker else { return }
        let mask = tracker.mask(forDirtyRects: dirty, unknown: unknown)
        tracker.markDirty(mask, now: now)
        pendingDirtyBlocks?.formUnion(mask)
    }

    private func takePendingDirtyBlocks() -> BlockMask? {
        guard let pending = pendingDirtyBlocks, !pending.isEmpty else { return nil }
        pendingDirtyBlocks = stillTracker?.emptyMask()
        return pending
    }

    private func handleFrame(_ buffer: CVPixelBuffer, pts: CMTime, scPtsUs: UInt64, capUs: UInt64, dirty: [CGRect], unknownDirty: Bool) {
        guard !stopped, let encoder else { return }
        let now = CACurrentMediaTime()
        let encStartUs = hostUptimeMicros()
        recordDirtyBlocks(dirty, unknown: unknownDirty, now: now)
        lastBuffer = buffer
        lastPTS = pts
        lastCapUs = capUs
        lastScPtsUs = scPtsUs
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > 1_500_000 || untiledInFlight >= 2 {
            skippedFrames += 1
            if let telemetry, telemetry.isActive {
                let reason = untiledInFlight >= 2 ? "inFlight" : "backlog"
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"\(reason)\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(untiledInFlight)}")
            }
            deferredFramePending = true
            scheduleCongestionRetry()
            return
        }
        cancelCongestionRetry()
        deferredFramePending = false
        let force = forceKeyframe
        let reason = force ? keyframeReason : nil
        forceKeyframe = false
        let submitted = nextPts(pts)
        lastPTS = submitted.cmTime
        if let dirtyForFrame = takePendingDirtyBlocks() {
            untiledPendingDirty[submitted.micros] = dirtyForFrame
        }
        untiledEncodeStarts[submitted.micros] = now
        if telemetry?.isActive == true {
            untiledTimings[submitted.micros] = (scPtsUs: scPtsUs, capUs: capUs, encStartUs: encStartUs, keyReason: reason)
        }
        untiledInFlight += 1

        stillSent = false
        idleRetries = 0
        frameSequence &+= 1
        scheduleIdleRefresh()

        if force { lastKeyframeSubmittedAt = now }
        let cancelFlag = encodeCancelFlag
        untiledEncodeQueue.async {
            guard !cancelFlag.cancelled else { return }
            encoder.encode(buffer, pts: submitted.cmTime, forceKeyframe: force)
        }
    }

    private func handleTiledFrame(_ buffer: CVPixelBuffer, pts: CMTime, scPtsUs: UInt64, capUs: UInt64, dirty: [CGRect], unknownDirty: Bool) {
        guard !stopped, let cutter else { return }
        let now = CACurrentMediaTime()
        let encStartUs = hostUptimeMicros()
        recordDirtyBlocks(dirty, unknown: unknownDirty, now: now)
        let dirtyMask = cutter.mask(forDirtyRects: unknownDirty ? [] : dirty)
        lastBuffer = buffer
        lastPTS = pts
        lastCapUs = capUs
        lastScPtsUs = scPtsUs
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > 1_500_000 {
            skippedFrames += 1
            if let telemetry, telemetry.isActive {
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"backlog\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(pendingSets.count)}")
            }
            pendingDirtyMask |= dirtyMask
            deferredFramePending = true
            scheduleCongestionRetry()
            return
        }
        dropStalledSets()
        if tabletBehind(now: now) {
            skippedFrames += 1
            if let telemetry, telemetry.isActive {
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"tabletBehind\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(unackedSets.count)}")
            }
            pendingDirtyMask |= dirtyMask
            deferredFramePending = true
            scheduleCongestionRetry()
            return
        }
        if pendingSets.count >= 2 {
            skippedFrames += 1
            if let telemetry, telemetry.isActive {
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"pendingSets\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(pendingSets.count)}")
            }
            pendingDirtyMask |= dirtyMask
            deferredFramePending = true
            scheduleCongestionRetry()
            return
        }
        cancelCongestionRetry()
        let force = forceKeyframe
        var reason: String? = force ? keyframeReason : nil
        var refreshMask: UInt8 = 0
        if !force, let tile = staleTile(now: now, count: cutter.tileCount) {
            refreshMask = 1 << tile
            reason = "periodic"
        }
        let mask = force ? cutter.fullMask : (dirtyMask | pendingDirtyMask | refreshMask)
        let submitted = nextPts(pts)
        lastPTS = submitted.cmTime
        stillSent = false
        idleRetries = 0
        frameSequence &+= 1
        scheduleIdleRefresh()
        let dirtyForSet = (pendingDirtyBlocks?.isEmpty == false) ? pendingDirtyBlocks : nil
        guard encodeTiles(buffer, pts: submitted.cmTime, ptsMicros: submitted.micros, keyframe: force, keyMask: refreshMask, highQuality: false, mask: mask, dirtyBlocks: dirtyForSet, scPtsUs: scPtsUs, capUs: capUs, encStartUs: encStartUs, keyReason: reason) else {
            forceKeyframe = true
            keyframeReason = "cutFailed"
            pendingDirtyMask |= mask
            deferredFramePending = true
            scheduleCongestionRetry()
            return
        }
        if dirtyForSet != nil {
            pendingDirtyBlocks = stillTracker?.emptyMask()
        }
        forceKeyframe = false
        deferredFramePending = false
        pendingDirtyMask = 0
        if force {
            markFullKeyframe(at: now)
        } else if refreshMask != 0 {
            tileKeyframeAt[refreshMask.trailingZeroBitCount] = now
            lastTileRefreshAt = now
        }
    }

    private func tabletBehind(now: Double) -> Bool {
        guard acksSeen else { return false }
        while let first = unackedSets.first, now - first.sentAt > Self.unackedTimeout {
            unackedSets.removeFirst()
        }
        return unackedSets.count >= Self.maxUnackedSets
    }

    /// The tablet showed the set with [pts] (and so everything sent before it).
    private func recordAck(_ pts: UInt64, stats: AckStats?) {
        acksSeen = true
        unackedSets.removeAll { $0.pts <= pts }
        if deferredFramePending, !forceKeyframe, retryTimer != nil, !tabletBehind(now: CACurrentMediaTime()) {
            cancelCongestionRetry()
            runCongestionRetry()
        }
    }

    private func markFullKeyframe(at time: Double) {
        lastFullSetAt = time
        for index in tileKeyframeAt.indices { tileKeyframeAt[index] = time }
    }

    /// The tile due for its safety keyframe, if any: the one refreshed longest ago, once it is
    /// [tileRefreshInterval] old, and no sooner than an interval / tile count after the last one.
    private func staleTile(now: Double, count: Int) -> Int? {
        if tileKeyframeAt.count != count {
            tileKeyframeAt = Array(repeating: lastFullSetAt, count: count)
        }
        guard count > 0, now - lastTileRefreshAt >= Self.tileRefreshInterval / Double(count),
              let oldest = tileKeyframeAt.indices.min(by: { tileKeyframeAt[$0] < tileKeyframeAt[$1] }),
              now - tileKeyframeAt[oldest] > Self.tileRefreshInterval else { return nil }
        return oldest
    }

    @discardableResult
    private func encodeTiles(
        _ buffer: CVPixelBuffer,
        pts: CMTime,
        ptsMicros: UInt64,
        keyframe: Bool,
        keyMask: UInt8 = 0,
        highQuality: Bool,
        mask: UInt8,
        dirtyBlocks: BlockMask?,
        scPtsUs: UInt64,
        capUs: UInt64,
        encStartUs: UInt64,
        keyReason: String?
    ) -> Bool {
        guard let cutter, tileEncoders.count == cutter.tileCount,
              tileEncodeQueues.count == cutter.tileCount else { return false }
        guard let copies = cutter.cut(buffer, mask: mask), copies.count == mask.nonzeroBitCount else {
            return false
        }
        let cutDoneUs = hostUptimeMicros()
        pendingSets.append(PendingSet(ptsMicros: ptsMicros, mask: mask, keyframe: keyframe, started: CACurrentMediaTime(), scPtsUs: scPtsUs, capUs: capUs, encStartUs: encStartUs, cutDoneUs: cutDoneUs, keyReason: keyReason, dirtyBlocks: dirtyBlocks))
        if keyframe { lastKeyframeSubmittedAt = CACurrentMediaTime() }
        let cancelFlag = encodeCancelFlag
        for (index, tileBuffer) in copies {
            let encoder = tileEncoders[index]
            tileEncodeQueues[index].async {
                guard !cancelFlag.cancelled else { return }
                encoder.encode(tileBuffer, pts: pts, forceKeyframe: keyframe || keyMask & (1 << index) != 0, highQuality: highQuality)
            }
        }
        return true
    }

    private func handleTileOutput(tile: Int, data: Data, keyframe: Bool, ptsMicros: UInt64) {
        guard !stopped else { return }
        guard let index = pendingSets.firstIndex(where: { $0.ptsMicros == ptsMicros }),
              pendingSets[index].mask & (1 << tile) != 0,
              pendingSets[index].tiles[tile] == nil else { return }
        pendingSets[index].tiles[tile] = (data: data, keyframe: keyframe)
        flushReadySets()
    }

    private func flushReadySets() {
        while let first = pendingSets.first, first.complete {
            pendingSets.removeFirst()
            flushSet(first)
        }
    }

    private func handleTileDrop(tile: Int, ptsMicros: UInt64) {
        guard !stopped else { return }
        guard let index = pendingSets.firstIndex(where: { $0.ptsMicros == ptsMicros }) else { return }
        discardSetsFrom(index, reason: "tile \(tile) dropped by encoder")
    }

    private func handleUntiledDrop(ptsMicros: UInt64) {
        guard !stopped else { return }
        if untiledInFlight > 0 { untiledInFlight -= 1 }
        untiledEncodeStarts.removeValue(forKey: ptsMicros)
        untiledTimings.removeValue(forKey: ptsMicros)
        if let telemetry, telemetry.isActive {
            telemetry.emitLine("{\"t\":\"drop\",\"tsUs\":\(hostUptimeMicros()),\"pts\":\(ptsMicros),\"reason\":\"untiledEncoderDrop\"}")
        }
        if let dropped = untiledPendingDirty.removeValue(forKey: ptsMicros) {
            pendingDirtyBlocks?.formUnion(dropped)
        }
        forceKeyframe = true
        keyframeReason = "drop"
        if lastBuffer != nil {
            deferredFramePending = true
            scheduleCongestionRetry()
        }
    }

    private func discardSetsFrom(_ startIndex: Int, reason: String) {
        guard startIndex < pendingSets.count else { return }
        var endIndex = startIndex + 1
        while endIndex < pendingSets.count, !pendingSets[endIndex].keyframe {
            endIndex += 1
        }
        for set in pendingSets[startIndex..<endIndex] {
            if let dropped = set.dirtyBlocks {
                pendingDirtyBlocks?.formUnion(dropped)
            }
        }
        let droppedCount = endIndex - startIndex
        if let telemetry, telemetry.isActive {
            let nowUs = hostUptimeMicros()
            let safeReason = reason.replacingOccurrences(of: "\"", with: "'")
            for set in pendingSets[startIndex..<endIndex] {
                telemetry.emitLine("{\"t\":\"drop\",\"tsUs\":\(nowUs),\"pts\":\(set.ptsMicros),\"reason\":\"\(safeReason)\"}")
            }
        }
        pendingSets.removeSubrange(startIndex..<endIndex)
        forceKeyframe = true
        keyframeReason = "drop"
        logMessage("dropped \(droppedCount) tile set(s) (\(reason))")
        flushReadySets()
        if lastBuffer != nil {
            deferredFramePending = true
            scheduleCongestionRetry()
        }
    }

    private func flushSet(_ set: PendingSet) {
        guard let cutter else { return }
        var payloads: [Data] = []
        var bytes = 0
        for index in 0..<cutter.tileCount where set.mask & (1 << index) != 0 {
            guard let tile = set.tiles[index] else { continue }
            var payload = Data(capacity: tile.data.count + 11)
            var pts = set.ptsMicros.bigEndian
            withUnsafeBytes(of: &pts) { payload.append(contentsOf: $0) }
            payload.append(tile.keyframe ? 0x01 : 0x00)
            payload.append(UInt8(index))
            payload.append(set.mask)
            payload.append(tile.data)
            payloads.append(payload)
            bytes += tile.data.count
        }
        guard !payloads.isEmpty else { return }
        var dirtyPayload: Data?
        if hello.supportsPngStills,
           let tracker = stillTracker,
           let dirtyBlocks = set.dirtyBlocks,
           let rects = tracker.consumeDirtyForSend(dirtyBlocks),
           !rects.isEmpty {
            dirtyPayload = StillTracker.dirtyPayload(ptsMicros: set.ptsMicros, rects: rects)
        }
        let encDoneUs = hostUptimeMicros()
        let dirtyBytes = dirtyPayload?.count ?? 0
        let sendCallback: ((UInt64, UInt64, Int) -> Void)?
        if let telemetry, telemetry.isActive {
            let bl = client.backlog()
            let ptsMicros = set.ptsMicros
            let scPtsUs = set.scPtsUs
            let capUs = set.capUs
            let encStartUs = set.encStartUs
            let cutDoneUs = set.cutDoneUs
            let mask = set.mask
            let key = set.keyframe
            let keyReason = set.keyReason
            let frameBytes = bytes
            if key || keyReason != nil {
                let r = keyReason ?? "unknown"
                telemetry.emitLine("{\"t\":\"keyframe\",\"tsUs\":\(encDoneUs),\"pts\":\(ptsMicros),\"reason\":\"\(r)\",\"bytes\":\(frameBytes)}")
            }
            sendCallback = { sendStartUs, sendDoneUs, wireBytes in
                telemetry.emitLine(
                    "{\"t\":\"sent\",\"pts\":\(ptsMicros),\"scPtsUs\":\(scPtsUs),\"capUs\":\(capUs),\"encStartUs\":\(encStartUs),\"cutDoneUs\":\(cutDoneUs),\"encDoneUs\":\(encDoneUs),\"sendStartUs\":\(sendStartUs),\"sendDoneUs\":\(sendDoneUs),\"bytes\":\(frameBytes),\"wireBytes\":\(wireBytes),\"dirtyBytes\":\(dirtyBytes),\"mask\":\(mask),\"key\":\(key),\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes)}"
                )
            }
        } else {
            sendCallback = nil
        }
        client.sendTiles(payloads, dirty: dirtyPayload, onSendComplete: sendCallback)
        unackedSets.append((pts: set.ptsMicros, sentAt: CACurrentMediaTime()))
        hasSentVideoFrame = true
        framesSent += 1
        bytesSent += bytes + dirtyBytes
        encodeMsTotal += (CACurrentMediaTime() - set.started) * 1000
        encodeCount += 1
    }

    private func dropStalledSets() {
        guard !pendingSets.isEmpty else { return }
        let now = CACurrentMediaTime()
        if let stalledIndex = pendingSets.firstIndex(where: { now - $0.started > 0.5 }) {
            discardSetsFrom(stalledIndex, reason: "stalled")
        }
    }

    private func sendFrame(_ data: Data, keyframe: Bool, ptsMicros: UInt64) {
        guard !stopped else { return }
        if untiledInFlight > 0 { untiledInFlight -= 1 }
        var payload = Data(capacity: data.count + 9)
        var pts = ptsMicros.bigEndian
        withUnsafeBytes(of: &pts) { payload.append(contentsOf: $0) }
        payload.append(keyframe ? 0x01 : 0x00)
        payload.append(data)
        var dirtyPayload: Data?
        if let dirtyBlocks = untiledPendingDirty.removeValue(forKey: ptsMicros),
           hello.supportsPngStills,
           let tracker = stillTracker,
           let rects = tracker.consumeDirtyForSend(dirtyBlocks),
           !rects.isEmpty {
            dirtyPayload = StillTracker.dirtyPayload(ptsMicros: ptsMicros, rects: rects)
        }
        let encDoneUs = hostUptimeMicros()
        let dirtyBytes = dirtyPayload?.count ?? 0
        let timing = untiledTimings.removeValue(forKey: ptsMicros)
        let sendCallback: ((UInt64, UInt64, Int) -> Void)?
        if let telemetry, telemetry.isActive {
            let bl = client.backlog()
            let frameBytes = data.count
            if keyframe {
                let r = timing?.keyReason ?? "unknown"
                telemetry.emitLine("{\"t\":\"keyframe\",\"tsUs\":\(encDoneUs),\"pts\":\(ptsMicros),\"reason\":\"\(r)\",\"bytes\":\(frameBytes)}")
            }
            let scPtsUs = timing?.scPtsUs ?? ptsMicros
            let capUs = timing?.capUs ?? encDoneUs
            let encStartUs = timing?.encStartUs ?? encDoneUs
            sendCallback = { sendStartUs, sendDoneUs, wireBytes in
                telemetry.emitLine(
                    "{\"t\":\"sent\",\"pts\":\(ptsMicros),\"scPtsUs\":\(scPtsUs),\"capUs\":\(capUs),\"encStartUs\":\(encStartUs),\"cutDoneUs\":\(encStartUs),\"encDoneUs\":\(encDoneUs),\"sendStartUs\":\(sendStartUs),\"sendDoneUs\":\(sendDoneUs),\"bytes\":\(frameBytes),\"wireBytes\":\(wireBytes),\"dirtyBytes\":\(dirtyBytes),\"mask\":1,\"key\":\(keyframe),\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes)}"
                )
            }
        } else {
            sendCallback = nil
        }
        client.sendFrame(payload, dirty: dirtyPayload, onSendComplete: sendCallback)
        hasSentVideoFrame = true

        framesSent += 1
        bytesSent += data.count + dirtyBytes
        if let started = untiledEncodeStarts.removeValue(forKey: ptsMicros) {
            encodeMsTotal += (CACurrentMediaTime() - started) * 1000
            encodeCount += 1
        }
    }

    private func sendImmediateKeyframeIfPossible() {
        guard !stopped, let buffer = lastBuffer, lastPTS.isValid else { return }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > 1_500_000 {
            scheduleCongestionRetry()
            return
        }
        if tiled {
            dropStalledSets()
            guard pendingSets.count < 2, let cutter else {
                scheduleCongestionRetry()
                return
            }
            let submitted = nextPts(lastPTS)
            lastPTS = submitted.cmTime
            let dirtyForSet = (pendingDirtyBlocks?.isEmpty == false) ? pendingDirtyBlocks : nil
            let nowUs = hostUptimeMicros()
            guard encodeTiles(buffer, pts: submitted.cmTime, ptsMicros: submitted.micros, keyframe: true, highQuality: false, mask: cutter.fullMask, dirtyBlocks: dirtyForSet, scPtsUs: lastScPtsUs, capUs: lastCapUs > 0 ? lastCapUs : nowUs, encStartUs: nowUs, keyReason: keyframeReason) else {
                scheduleCongestionRetry()
                return
            }
            if dirtyForSet != nil {
                pendingDirtyBlocks = stillTracker?.emptyMask()
            }
            forceKeyframe = false
            deferredFramePending = false
            pendingDirtyMask = 0
            markFullKeyframe(at: CACurrentMediaTime())
            cancelCongestionRetry()
        } else {
            guard untiledInFlight < 2, let encoder else {
                scheduleCongestionRetry()
                return
            }
            let submitted = nextPts(lastPTS)
            lastPTS = submitted.cmTime
            if let dirtyForFrame = takePendingDirtyBlocks() {
                untiledPendingDirty[submitted.micros] = dirtyForFrame
            }
            untiledEncodeStarts[submitted.micros] = CACurrentMediaTime()
            if telemetry?.isActive == true {
                let nowUs = hostUptimeMicros()
                untiledTimings[submitted.micros] = (scPtsUs: lastScPtsUs, capUs: lastCapUs > 0 ? lastCapUs : nowUs, encStartUs: nowUs, keyReason: keyframeReason)
            }
            untiledInFlight += 1
            forceKeyframe = false
            deferredFramePending = false
            cancelCongestionRetry()
            let cancelFlag = encodeCancelFlag
            untiledEncodeQueue.async {
                guard !cancelFlag.cancelled else { return }
                encoder.encode(buffer, pts: submitted.cmTime, forceKeyframe: true)
            }
        }
    }

    private func scheduleCongestionRetry() {
        guard retryTimer == nil, !stopped else { return }
        let generation = pipelineGeneration
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .milliseconds(25))
        timer.setEventHandler { [weak self] in
            guard let self else { return }
            self.retryTimer = nil
            guard !self.stopped, self.pipelineGeneration == generation else { return }
            self.runCongestionRetry()
        }
        timer.resume()
        retryTimer = timer
    }

    private func cancelCongestionRetry() {
        retryTimer?.cancel()
        retryTimer = nil
    }

    private func runCongestionRetry() {
        guard !stopped, (deferredFramePending || forceKeyframe), let buffer = lastBuffer, lastPTS.isValid else { return }
        if forceKeyframe {
            sendImmediateKeyframeIfPossible()
            return
        }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > 1_500_000 {
            scheduleCongestionRetry()
            return
        }
        if tiled {
            dropStalledSets()
            guard pendingSets.count < 2, !tabletBehind(now: CACurrentMediaTime()), let cutter else {
                scheduleCongestionRetry()
                return
            }
            let mask = pendingDirtyMask == 0 ? cutter.fullMask : pendingDirtyMask
            let submitted = nextPts(lastPTS)
            lastPTS = submitted.cmTime
            let dirtyForSet = (pendingDirtyBlocks?.isEmpty == false) ? pendingDirtyBlocks : nil
            let nowUs = hostUptimeMicros()
            guard encodeTiles(buffer, pts: submitted.cmTime, ptsMicros: submitted.micros, keyframe: false, highQuality: false, mask: mask, dirtyBlocks: dirtyForSet, scPtsUs: lastScPtsUs, capUs: lastCapUs > 0 ? lastCapUs : nowUs, encStartUs: nowUs, keyReason: nil) else {
                scheduleCongestionRetry()
                return
            }
            if dirtyForSet != nil {
                pendingDirtyBlocks = stillTracker?.emptyMask()
            }
            deferredFramePending = false
            pendingDirtyMask = 0
            stillSent = false
            idleRetries = 0
            frameSequence &+= 1
            scheduleIdleRefresh()
        } else {
            guard untiledInFlight < 2, let encoder else {
                scheduleCongestionRetry()
                return
            }
            let submitted = nextPts(lastPTS)
            lastPTS = submitted.cmTime
            if let dirtyForFrame = takePendingDirtyBlocks() {
                untiledPendingDirty[submitted.micros] = dirtyForFrame
            }
            untiledEncodeStarts[submitted.micros] = CACurrentMediaTime()
            if telemetry?.isActive == true {
                let nowUs = hostUptimeMicros()
                untiledTimings[submitted.micros] = (scPtsUs: lastScPtsUs, capUs: lastCapUs > 0 ? lastCapUs : nowUs, encStartUs: nowUs, keyReason: nil)
            }
            untiledInFlight += 1
            deferredFramePending = false
            stillSent = false
            idleRetries = 0
            frameSequence &+= 1
            scheduleIdleRefresh()
            let cancelFlag = encodeCancelFlag
            untiledEncodeQueue.async {
                guard !cancelFlag.cancelled else { return }
                encoder.encode(buffer, pts: submitted.cmTime, forceKeyframe: false)
            }
        }
    }

    // MARK: - Display modes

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
            onScaleChanged(preset)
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
                onScaleChanged(preset)
            }
            emitDisplay(display)
        }
        restartCapture()
    }

    private func restartCapture() {
        guard let display, !stopped else { return }
        cancelIdleRefresh()
        cancelCongestionRetry()
        clearLatestFrame()
        capture?.stopAndWait()
        capture = nil
        cursorTracker?.stop()
        cursorTracker = nil
        pendingSets.removeAll()
        unackedSets.removeAll()
        pendingDirtyMask = 0
        deferredFramePending = false
        lastBuffer = nil
        lastPTS = .invalid
        stillSent = false
        idleRetries = 0
        stillGeneration &+= 1
        stillInFlight = false
        untiledPendingDirty.removeAll()
        if let tracker = stillTracker {
            let all = tracker.markAllDirty(now: CACurrentMediaTime())
            pendingDirtyBlocks?.formUnion(all)
        }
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

    private func scheduleIdleRefresh(delayMs: Int = 150) {
        guard settings.idleRefresh else { return }
        idleTimer?.cancel()
        let generation = pipelineGeneration
        let timer = DispatchSource.makeTimerSource(queue: queue)
        let token = frameSequence
        timer.schedule(deadline: .now() + .milliseconds(delayMs))
        timer.setEventHandler { [weak self] in
            guard let self, !self.stopped,
                  self.pipelineGeneration == generation,
                  self.frameSequence == token else { return }
            self.sendIdleRefresh()
        }
        timer.resume()
        idleTimer = timer
    }

    private func sendIdleRefresh() {
        guard !stopped, settings.idleRefresh, !stillSent, let buffer = lastBuffer else { return }
        guard lastPTS.isValid else { return }
        if deferredFramePending {
            retryIdleRefresh()
            return
        }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > 1_500_000 {
            retryIdleRefresh()
            return
        }
        if tiled {
            dropStalledSets()
            guard let cutter else { return }
            if pendingSets.count >= 2 {
                retryIdleRefresh()
                return
            }
            let submitted = nextPts(lastPTS)
            lastPTS = submitted.cmTime
            let nowUs = hostUptimeMicros()
            guard encodeTiles(buffer, pts: submitted.cmTime, ptsMicros: submitted.micros, keyframe: true, highQuality: true, mask: cutter.fullMask, dirtyBlocks: nil, scPtsUs: lastScPtsUs, capUs: nowUs, encStartUs: nowUs, keyReason: "idleRefresh") else {
                retryIdleRefresh()
                return
            }
            stillSent = true
            forceKeyframe = false
            deferredFramePending = false
            pendingDirtyMask = 0
            markFullKeyframe(at: CACurrentMediaTime())
        } else {
            guard let encoder else { return }
            if untiledInFlight >= 2 {
                retryIdleRefresh()
                return
            }
            let submitted = nextPts(lastPTS)
            lastPTS = submitted.cmTime
            untiledEncodeStarts[submitted.micros] = CACurrentMediaTime()
            if telemetry?.isActive == true {
                let nowUs = hostUptimeMicros()
                untiledTimings[submitted.micros] = (scPtsUs: lastScPtsUs, capUs: nowUs, encStartUs: nowUs, keyReason: "idleRefresh")
            }
            untiledInFlight += 1
            stillSent = true
            forceKeyframe = false
            deferredFramePending = false
            let cancelFlag = encodeCancelFlag
            untiledEncodeQueue.async {
                guard !cancelFlag.cancelled else { return }
                encoder.encode(buffer, pts: submitted.cmTime, forceKeyframe: true, highQuality: true)
            }
        }
    }

    // MARK: - Lossless stills

    private func handleLosslessToggled(enabled: Bool) {
        if enabled {
            guard hello.supportsPngStills else { return }
            if let tracker = stillTracker, hasSentVideoFrame {
                tracker.touchAllQuietStart(now: CACurrentMediaTime())
            }
            startStillTimer()
            return
        }
        stopStillTimer()
        stillGeneration &+= 1
        stillInFlight = false
        guard let tracker = stillTracker, tracker.settledCount > 0 else { return }
        pendingDirtyBlocks?.formUnion(tracker.settledMask())
        if lastBuffer != nil {
            deferredFramePending = true
            runCongestionRetry()
        }
    }

    private func startStillTimer() {
        stopStillTimer()
        guard hello.supportsPngStills, settings.lossless else { return }
        let generation = pipelineGeneration
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .milliseconds(50), repeating: .milliseconds(50), leeway: .milliseconds(10))
        timer.setEventHandler { [weak self] in
            guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
            self.stillTick()
        }
        timer.resume()
        stillTimer = timer
    }

    private func stopStillTimer() {
        stillTimer?.cancel()
        stillTimer = nil
    }

    private func hasPendingLatestFrame() -> Bool {
        frameLock.lock()
        let pending = latestFrame != nil
        frameLock.unlock()
        return pending
    }

    private func stillTick() {
        guard !stopped, hello.supportsPngStills, settings.lossless, !stillInFlight,
              hasSentVideoFrame, !deferredFramePending,
              let tracker = stillTracker, let capture else { return }
        if activePixelWidth > 0, activePixelHeight > 0,
           (activePixelWidth < streamMode.widthPx || activePixelHeight < streamMode.heightPx) {
            return
        }
        if hasPendingLatestFrame() {
            drainLatestFrame()
            guard !stopped, !deferredFramePending else { return }
        }
        let backlog = client.backlog()
        let maxStartBacklog = client.isLoopback ? 512_000 : 256_000
        guard backlog.frames <= 1, backlog.bytes <= maxStartBacklog else { return }
        let now = CACurrentMediaTime()
        guard tracker.hasBudget(now: now) else { return }
        guard let batch = tracker.readyRects(now: now, quietSeconds: 0.2) else { return }

        let hostNow = Encoder.ptsMicros(from: CMClockGetTime(CMClockGetHostTimeClock()))
        let stillPts = max(hostNow, lastSubmittedPtsMicros + 1)
        let generation = pipelineGeneration
        let sGen = stillGeneration
        let targetWidth = streamMode.widthPx
        let targetHeight = streamMode.heightPx
        let captureStartUs = hostUptimeMicros()
        stillInFlight = true

        capture.captureStill { [weak self] image, error in
            guard let self else { return }
            let captureDoneUs = hostUptimeMicros()
            guard let image else {
                self.queue.async {
                    guard self.pipelineGeneration == generation, self.stillGeneration == sGen else { return }
                    self.stillInFlight = false
                    if let error, !self.loggedStillCaptureError {
                        self.loggedStillCaptureError = true
                        self.logMessage("still capture failed: \(error.localizedDescription)")
                    }
                }
                return
            }
            guard image.width == targetWidth, image.height == targetHeight else {
                self.queue.async {
                    guard self.pipelineGeneration == generation, self.stillGeneration == sGen else { return }
                    self.stillInFlight = false
                    if !self.loggedStillCaptureError {
                        self.loggedStillCaptureError = true
                        self.logMessage("still capture size \(image.width)x\(image.height) != stream \(targetWidth)x\(targetHeight)")
                    }
                }
                return
            }
            self.stillEncodeQueue.async {
                let encoded = StillTracker.encodePNGs(image: image, rects: batch.rects)
                let encodeDoneUs = hostUptimeMicros()
                self.queue.async {
                    self.handleStillEncoded(
                        encoded,
                        ptsMicros: stillPts,
                        snapshotEpoch: batch.snapshotEpoch,
                        generation: generation,
                        stillGeneration: sGen,
                        captureUs: captureDoneUs >= captureStartUs ? (captureDoneUs - captureStartUs) : 0,
                        encodeUs: encodeDoneUs >= captureDoneUs ? (encodeDoneUs - captureDoneUs) : 0
                    )
                }
            }
        }
    }

    private func handleStillEncoded(
        _ encoded: [(rect: BlockRect, png: Data)],
        ptsMicros: UInt64,
        snapshotEpoch: UInt64,
        generation: UInt64,
        stillGeneration sGen: UInt64,
        captureUs: UInt64 = 0,
        encodeUs: UInt64 = 0
    ) {
        guard !stopped, pipelineGeneration == generation, stillGeneration == sGen else { return }
        stillInFlight = false
        guard hello.supportsPngStills, settings.lossless, let tracker = stillTracker else { return }
        if hasPendingLatestFrame() {
            drainLatestFrame()
            guard !stopped, pipelineGeneration == generation, stillGeneration == sGen else { return }
        }
        let maxBurstBacklog = client.isLoopback ? 2_000_000 : 512_000
        var sentRects = 0
        var sentBytes = 0
        var sentWireBytes = 0
        for item in encoded {
            guard tracker.canSendRect(item.rect, snapshotEpoch: snapshotEpoch) else { continue }
            let backlog = client.backlog()
            let payload = StillTracker.stillPayload(ptsMicros: ptsMicros, rect: item.rect, png: item.png)
            let wireBytes = payload.count + WireCipher.headerLength + WireCipher.tagLength
            guard backlog.frames <= 1,
                  (backlog.bytes == 0 || backlog.bytes + wireBytes <= maxBurstBacklog) else { break }
            guard tracker.consumeBudget(bytes: wireBytes, now: CACurrentMediaTime()) else { break }
            client.send(type: Wire.still, payload: payload)
            if ptsMicros > lastSubmittedPtsMicros {
                lastSubmittedPtsMicros = ptsMicros
            }
            tracker.markSettled(item.rect)
            bytesSent += payload.count
            sentRects += 1
            sentBytes += payload.count
            sentWireBytes += wireBytes
        }
        if sentRects > 0, let telemetry, telemetry.isActive {
            let bl = client.backlog()
            telemetry.emitLine(
                "{\"t\":\"still\",\"tsUs\":\(hostUptimeMicros()),\"pts\":\(ptsMicros),\"rects\":\(sentRects),\"bytes\":\(sentBytes),\"wireBytes\":\(sentWireBytes),\"captureUs\":\(captureUs),\"encodeUs\":\(encodeUs),\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes)}"
            )
        }
    }

    private func retryIdleRefresh() {
        guard idleRetries < 10 else { return }
        idleRetries += 1
        scheduleIdleRefresh(delayMs: 50)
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
        if tiled {
            dropStalledSets()
        }

        let now = DispatchTime.now().uptimeNanoseconds / 1000
        var ping = Data()
        var bigEndian = now.bigEndian
        withUnsafeBytes(of: &bigEndian) { ping.append(contentsOf: $0) }
        client.send(type: Wire.hostPing, payload: ping)
        if let telemetry, telemetry.isActive {
            telemetry.emitLine("{\"t\":\"ping\",\"tsUs\":\(now),\"rttMs\":\(round2(client.latestRttMs))}")
            client.sendTelemetryControl(mode: 2, hostTimeMicros: hostUptimeMicros())
        }

        let encodeMs = encodeCount > 0 ? encodeMsTotal / Double(encodeCount) : 0
        emitEvent([
            "event": "stats",
            "fps": NSDecimalNumber(value: round1(Double(framesSent))),
            "mbps": NSDecimalNumber(value: round1(Double(bytesSent) * 8 / 1_000_000)),
            "encodeMs": NSDecimalNumber(value: round1(encodeMs)),
            "rttMs": NSDecimalNumber(value: round1(client.latestRttMs)),
            "skipped": skippedFrames,
        ])
        framesSent = 0
        bytesSent = 0
        skippedFrames = 0
        encodeMsTotal = 0
        encodeCount = 0
    }

    // MARK: - Errors and logging

    private func handleCaptureError(_ message: String, generation: UInt64) {
        queue.async {
            guard !self.stopped, self.pipelineGeneration == generation else { return }
            self.emitEvent(["event": "error", "message": message])
            self.stopLocked(reason: "capture failed", sendBye: true, closeClient: true)
        }
    }

    private func fail(_ message: String) {
        guard !stopped else { return }
        emitEvent(["event": "error", "message": message])
        stopLocked(reason: "stream setup failed", sendBye: true, closeClient: true)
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
