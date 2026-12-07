import Foundation
import CoreGraphics
import CoreMedia
import CoreVideo
import QuartzCore
import IOSurface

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

struct RegionCaps {
    let codecs: [String]
    let maxRawBytes: Int
    /// 1 when the tablet implements COPY ops (`docs/specs/04-region-copy.md` §3).
    let copy: Int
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
    /// The tablet's lossless region capabilities, when it offers them.
    let regions: RegionCaps?
    /// The present modes the tablet offers (`["front"]`), empty when it only queues buffers.
    let present: [String]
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
        let regions = supportsPngStills
            ? parseRegions(object["regions"], canvasWidth: landscapeWidth & ~1, canvasHeight: landscapeHeight & ~1)
            : nil
        let present = (object["present"] as? [String]) ?? []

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
            regions: regions,
            present: present,
            supportsCursor: cursor.contains("png"),
            active: active
        )
    }

    private static func parseRegions(_ value: Any?, canvasWidth: Int, canvasHeight: Int) -> RegionCaps? {
        guard let object = value as? [String: Any],
              let codecs = object["codecs"] as? [String], !codecs.isEmpty else { return nil }
        let known = codecs.filter { RegionCodec.named($0) != nil }
        guard !known.isEmpty else { return nil }
        let maxRaw = (object["maxRawBytes"] as? NSNumber)?.intValue ?? (canvasWidth * canvasHeight * 3)
        guard maxRaw > 0 else { return nil }
        let copy = (object["copy"] as? NSNumber)?.intValue ?? 0
        return RegionCaps(
            codecs: known,
            maxRawBytes: min(maxRaw, canvasWidth * canvasHeight * 3),
            copy: max(0, min(copy, 255))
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
    /// The virtual display's refresh rate: 120 while `highRefresh` holds (spec 03), else the
    /// stream rate. `SIDETAB_DISPLAY_HZ` and `SIDETAB_FORCE_DISPLAY_HZ` override it for experiments.
    private var displayHz = 60
    /// macOS refused the requested rate once this session: stay at the stream rate.
    private var highRefreshRefused = false
    /// Paces the captures processed on a 120 Hz display; nil at the stream rate or with an env override.
    private var rateGovernor: RateGovernor?
    private var deferredRegionFrame: (frame: LatestFrame, frameUs: Int64)?
    private var deferredRegionTimer: DispatchSourceTimer?
    private var lastRegionProcessedCapUs: UInt64 = 0
    private var decimatedFrames = 0
    private var captureRateWindowStartUs: Int64 = 0
    private var captureRateLastUs: Int64 = 0
    private var captureRateFrames = 0
    private var loggedCaptureRateWarning = false
    /// Host time of the last scaled frame handed to an encoder, for the region video pacer.
    private var lastScaledSubmitUs: Int64 = 0

    /// A debug rate from the environment (30...240), or nil.
    private static func debugRate(_ name: String) -> Int? {
        guard let text = ProcessInfo.processInfo.environment[name], let value = Int(text),
              (30...240).contains(value) else { return nil }
        return value
    }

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
    private var regionGPU: RegionGPU?
    private var regionPlanner: RegionPlanner?
    private var regionsActive = false
    private var regionsUnavailable = false
    /// The engine was started without `--no-region-copy` and SIDETAB_REGION_COPY is 1. COPY is
    /// opt-in until spec 06 R1 passes on the tablet (it fired 0 times and cost scroll latency).
    private let regionCopyAllowed: Bool
    /// CONFIG advertised `regions.copy`: the tablet offered the feature and we allow it.
    private var regionCopyNegotiated = false
    /// Copy detection only runs when both hold, so the spec 01 path stays bit-identical otherwise.
    private var regionCopyActive: Bool { regionsActive && regionCopyNegotiated }
    private var lastShift: RegionCopyDetect.Previous?
    private var regionCodec: RegionCodec = .raw
    private var needsRegionRefresh = false
    // Link-aware budget (`docs/specs/05-link-budget.md`). Wi-Fi only; off restores the old path.
    private let linkBudgetEnabled: Bool
    private var linkBudgetActive = false
    private var linkMeter: LinkMeter?
    private var regionBucket: RegionBucket?
    private var regionRateBps: Double = LinkBudget.regionMinRateBps
    private var videoTargetBps = 0
    private var lastBudgetComputeUs: Int64 = 0
    private var lastLinkTickUs: Int64 = 0
    private var lastLinkLineUs: Int64 = 0
    private var lastLinkPingUs: Int64 = 0
    private var lastRttFeedUs: Int64 = 0
    private var linkTimer: DispatchSourceTimer?
    private var videoBytesWindow: [(us: Int64, bytes: Int)] = []
    private var regionBytesSinceLine = 0
    private var overflowCount = 0
    private var overflowBytes = 0
    private var settleBlocksSinceLine = 0
    private var regionEstBytesPerBlock = LinkBudget.initialEstBytesPerBlock
    private var lastBitrateChangeUs: Int64 = 0
    private var regionRefreshRequestedAt: CFTimeInterval = 0
    private var lastRegionRefreshAt: CFTimeInterval = 0
    private var loggedRegionNativeIgnored = false
    private var regionSettleTimer: DispatchSourceTimer?
    private let regionEncodeQueue = DispatchQueue(label: "com.andresmarpz.sidetab.regions", qos: .userInteractive)
    /// The region video rung: 0 on USB and off Wi-Fi, else the link governor's (`§5.5`).
    private var regionVideoRung: Int {
        guard linkBudgetActive, let governor = rungGovernor else { return 0 }
        return min(governor.rung, max(0, scaledEncoders.count - 1))
    }
    /// Picks the region video rung on Wi-Fi. Nil on USB and with the kill switch off.
    private var rungGovernor: RungGovernor?
    /// Stage 1A never classifies a hot group as video; 1B flips this to 2048.
    private static let regionVideoBytesPerBlock: Int? = nil
    private var timer: DispatchSourceTimer?
    private var idleTimer: DispatchSourceTimer?
    private var settleTimer: DispatchSourceTimer?
    private var retryTimer: DispatchSourceTimer?
    private var stillTimer: DispatchSourceTimer?
    private var stillDrainTimer: DispatchSourceTimer?
    private var stillQueue: [StillItem] = []
    private var stillTracker: StillTracker?
    private var pendingDirtyBlocks: BlockMask?
    private var stillInFlight = false
    private var stillGeneration: UInt64 = 0
    private var hasSentVideoFrame = false
    private var loggedStillCaptureError = false

    private var started = false
    private var stopped = false
    private var pipelineGeneration: UInt64 = 0
    private var hybridPlan: HybridPlan?
    private var hasNative = false
    private var policy: MotionPolicy?
    private var contentProbe: ContentProbe?
    private let cursorLog = ActivityBucket(kind: "cur")
    private let touchLog = ActivityBucket(kind: "touch")
    private let scrollLog = ActivityBucket(kind: "touch")
    private var needsPrime = false
    private var tabletScaledRung = -1
    private var scaledLastKeyAt: Double = 0
    private var scaledInFlight = 0
    private var tileStaleMask: UInt8 = 0
    private var deferredRep: PendingSet.Kind = .native
    private var lastFrameRep: PendingSet.Kind = .native
    private var lastPolicyRep: Rep?
    private var lastPolicyRung: Int?
    private var lastDecisionUs: UInt64 = 0
    /// Each path owes its own keyframe, and only its own path answers it.
    private var nativeNeedsKey = true
    private var nativeKeyReason = "initial"
    private var scaledNeedsKey = false
    private var scaledKeyReason = "initial"
    /// The rung last handed to a scaled encoder, so a switch sends one IDR, not one per frame in flight.
    private var lastScaledSubmitRung = -1
    private var lastNativeKeyAt: CFTimeInterval = 0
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

    private var lastBuffer: CVPixelBuffer?
    private var lastNativeBuffer: CVPixelBuffer?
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
    /// Sets sent but not yet acknowledged as shown by the tablet (PRESENTED_ACK).
    private var unackedSets: [UnackedSet] = []
    /// True once the tablet has sent an ACK; older tablets never do, and are not gated.
    private var acksSeen = false
    /// Sets allowed between the socket and the tablet's screen. At 60 fps about 2.4 are in
    /// flight (wire + decode + hold ~40 ms). The tablet decodes a 4-tile set in ~17-19 ms, so
    /// a burst (Wi-Fi) leaves a decoder backlog that never drains; past this many, captures
    /// wait and the newest one goes instead. Measured: 5 kept a set standing in the queue
    /// (p50 +18 ms), 3 cost 2-5 fps, no gate let Wi-Fi back up for seconds.
    private static let maxUnackedTiles = 4
    private static let maxUnackedSingle = 3
    /// An unacknowledged set older than this was lost or dropped; stop waiting for it.
    private static let unackedTimeoutUs: Int64 = 500_000
    private var lastFullSetAt = 0.0
    /// When each tile last went out as a keyframe, for the staggered safety refresh.
    private var tileKeyframeAt: [Double] = []
    private var lastTileRefreshAt = 0.0
    /// Each tile is re-sent as a keyframe at least this often, one tile at a time, so a lost or
    /// corrupted reference heals without a whole-picture keyframe burst on the wire.
    private static let tileRefreshInterval: Double = 10
    /// A scaled frame is re-sent as an IDR at least this often while scaled frames flow.
    private static let scaledKeyframeInterval: Double = 10

    private struct LatestFrame {
        let capture: Capture
        let buffer: CVPixelBuffer
        let pts: CMTime
        let scPtsUs: UInt64
        let capUs: UInt64
        /// Composite (display) time in the same microsecond clock; 0 when SCK gave none.
        let displayUs: UInt64
        var dirty: [CGRect]
        var unknownDirty: Bool
    }

    /// A still rect encoded off the session queue, waiting for wire room in hybrid mode.
    private struct StillItem {
        let rect: BlockRect
        let png: Data
        let ptsMicros: UInt64
        let snapshotEpoch: UInt64
        let captureUs: UInt64
        let encodeUs: UInt64
    }

    private struct PendingSet {
        enum Kind: Equatable {
            case tiles
            case scaled(rung: Int)
            case native
            case region
        }

        struct RegionInfo {
            var refresh = false
            /// The capture rate this REGION was produced at: displayHz in fast mode, slowHz in slow.
            var rate = 60
            var rectCount = 0
            var copies = 0
            var copyPixels = 0
            var shift: (dx: Int, dy: Int)?
            var detectUs: UInt64 = 0
            var verifies = 0
            var segments = 0
            var copyDetected = false
            var blocksL = 0
            var blocksV = 0
            var blocksS = 0
            var rawBytes = 0
            var compBytes = 0
            var diffUs: UInt64 = 0
            var packUs: UInt64 = 0
            var compUs: UInt64 = 0
            var why = "capture"
        }

        let kind: Kind
        let ptsMicros: UInt64
        let mask: UInt8
        let keyframe: Bool
        var prime = false
        let started: Double
        let scPtsUs: UInt64
        let capUs: UInt64
        let encStartUs: UInt64
        let cutDoneUs: UInt64
        let keyReason: String?
        let dirtyBlocks: BlockMask?
        var cls = 3
        var scaleUs: UInt64 = 0
        var tiles: [Int: (data: Data, keyframe: Bool)] = [:]
        var region: RegionInfo?

        var expected: Int { kind == .tiles ? mask.nonzeroBitCount : 1 }
        var complete: Bool { tiles.count >= expected }

        var isScaled: Bool {
            if case .scaled = kind { return true }
            return false
        }

        var scaledRung: Int? {
            if case let .scaled(rung) = kind { return rung }
            return nil
        }
    }

    private struct UnackedSet {
        let pts: UInt64
        let sentAtUs: Int64
        let kind: PendingSet.Kind
        let unit: Int
        let cls: Int
        let bytes: Int
        let encodeUs: Int64
        /// Feeds the policy's cost tables: not a keyframe, not the first frame after a pause.
        let clean: Bool
    }

    /// Host time of the last video frame handed to the socket per path, for `UnackedSet.clean`.
    private var lastNativeSentUs: Int64 = 0
    private var lastScaledSentUs: Int64 = 0

    /// A frame says something about steady motion cost unless it is a keyframe or follows a
    /// pause on its own path (that decoder wakes up cold for it).
    private func cleanSample(rep: Rep, keyframe: Bool, sentAtUs: Int64) -> Bool {
        let last = rep == .native ? lastNativeSentUs : lastScaledSentUs
        let afterPause = sentAtUs - last >= PolicyConstants.restGap
        if rep == .native {
            lastNativeSentUs = sentAtUs
        } else {
            lastScaledSentUs = sentAtUs
        }
        return !keyframe && !afterPause
    }

    private var tiled: Bool { streamMode.tiled }
    /// A native path exists: always in classic, and in hybrid only when the plan has one.
    private var hasNativePath: Bool { hybridPlan == nil || hasNative }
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
        regionCopyAllowed: Bool = true,
        telemetry: TelemetryHub? = nil,
        linkBudgetEnabled: Bool = true,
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
        self.regionCopyAllowed = regionCopyAllowed && ProcessInfo.processInfo.environment["SIDETAB_REGION_COPY"] == "1"
        self.telemetry = telemetry
        self.linkBudgetEnabled = linkBudgetEnabled
        self.emitEvent = emit
        self.onScaleChanged = onScaleChanged
        self.onStreamChanged = onStreamChanged
        self.onEnded = ended
        let plan = hello.hybridPlan(desiredFps: settings.fps, dynamic: settings.dynamicResolution)
        self.hybridPlan = plan
        self.hasNative = plan?.native != nil
        if let plan {
            self.streamMode = plan.native ?? StreamMode(
                widthPx: plan.canvasWidth,
                heightPx: plan.canvasHeight,
                maxFps: plan.fps
            )
            self.streamFps = plan.fps
        } else {
            let selection = hello.selectMode(desiredFps: settings.fps, prefer: settings.prefer)
            self.streamMode = selection.mode
            self.streamFps = selection.fps
        }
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
                        "{\"t\":\"pres\",\"pts\":\(report.ptsMicros),\"ackRecvUs\":\(hostRecvUs),\"tabPresentUs\":\(report.tabletPresentUs),\"tabRecvFirstUs\":\(report.tabletRecvFirstUs),\"recvSpanUs\":\(report.recvSpanUs),\"inputWaitUs\":\(report.inputWaitUs),\"decodeUs\":\(report.decodeUs),\"presentHoldUs\":\(report.presentHoldUs),\"tabDrop\":\(report.tabletDropped),\"tabInc\":\(report.tabletIncomplete),\"inc\":\(report.isIncomplete),\"key\":\(report.isKeyframe),\"late\":\(report.isLateDrop),\"flags\":\(report.flags),\"tilesPres\":\(report.tilesPresented),\"tilesExp\":\(report.tilesExpected),\"inFlight\":\(report.inFlight)}"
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

    /// CONFIG asks for a front-buffer copy only when the tablet offered it, the setting is on and
    /// the session composes a canvas (regions or hybrid), which is where the copy pass lives.
    private var frontPresented: Bool {
        settings.frontBuffer && hello.present.contains("front") && (regionsActive || hybridPlan != nil)
    }

    private func emitTelemetryHello() {
        guard let telemetry, telemetry.isActive else { return }
        let transport = client.isLoopback ? "usb" : "wifi"
        let peerEscaped = client.peer.replacingOccurrences(of: "\"", with: "\\\"")
        let rungsText = hybridPlan.map { plan in
            scaledEncoders.indices.map { "\"\(plan.rungs[$0].widthPx)x\(plan.rungs[$0].heightPx)\"" }.joined(separator: ",")
        } ?? ""
        let budgets = policy.map { "," + $0.budgetsJSON } ?? ""
        telemetry.emitLine(
            "{\"t\":\"hello\",\"transport\":\"\(transport)\",\"peer\":\"\(peerEscaped)\",\"widthPx\":\(streamMode.widthPx),\"heightPx\":\(streamMode.heightPx),\"tilesX\":\(streamMode.tilesX),\"tilesY\":\(streamMode.tilesY),\"fps\":\(streamFps),\"displayHz\":\(displayHz),\"adaptive\":\(rateGovernor != nil),\"bitrateMbps\":\(settings.bitrateMbps),\"lossless\":\(settings.lossless),\"idleRefresh\":\(settings.idleRefresh),\"tsUs\":\(hostUptimeMicros()),\"scale\":\(settings.scale),\"prefer\":\"\(settings.prefer)\",\"dynamic\":\(settings.dynamicResolution),\"hybrid\":\(hybridPlan != nil),\"rungs\":[\(rungsText)],\"present\":\"\(frontPresented ? "front" : "queue")\"\(budgets)}"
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
            self.emitTelemetryHello()
            if !newSettings.idleRefresh {
                self.cancelIdleRefresh()
            }
            self.rateGovernor?.reset()
            let heavy = newSettings.fps != oldSettings.fps
                || newSettings.prefer != oldSettings.prefer
                || newSettings.bitrateMbps != oldSettings.bitrateMbps
                || newSettings.dynamicResolution != oldSettings.dynamicResolution
                || newSettings.regions != oldSettings.regions
                || newSettings.frontBuffer != oldSettings.frontBuffer
                || newSettings.highRefresh != oldSettings.highRefresh
                || (self.regionsActive && !newSettings.lossless)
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
            logInput(phase: phase, x: x, y: y)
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
            scrollLog.hit(telemetry, x: dx, y: dy, phase: "scroll")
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
            if let telemetry, telemetry.isActive {
                telemetry.emitLine("{\"t\":\"touch\",\"tsUs\":\(hostUptimeMicros()),\"ph\":\"right\",\"n\":1,\"x\":\(x),\"y\":\(y)}")
            }
            inputQueue.async {
                guard self.inputDisplayID != 0 else { return }
                Input.rightClick(displayID: self.inputDisplayID, x: x, y: y)
            }
        case Wire.keyframeRequest:
            let target = payload.first ?? 0x03
            queue.async {
                guard !self.stopped else { return }
                if self.regionsActive, target & 0x04 != 0 {
                    let now = CACurrentMediaTime()
                    if now - self.lastRegionRefreshAt >= Self.keyframeRequestCooldown {
                        self.lastRegionRefreshAt = now
                        self.requestRegionRefresh()
                    }
                }
                if self.regionsActive, target & 0x01 != 0, !self.loggedRegionNativeIgnored {
                    self.loggedRegionNativeIgnored = true
                    self.logMessage("KEYFRAME_REQUEST bit 0 ignored: regions own the exact picture")
                }
                if target & 0x02 != 0 {
                    self.scaledNeedsKey = true
                    self.scaledKeyReason = "request"
                    // With the scaled picture on screen and nothing new to capture, the next
                    // scaled frame may never come: answer with an IDR of the last buffer now.
                    if case .scaled = self.lastFrameRep,
                       CACurrentMediaTime() - self.scaledLastKeyAt >= Self.keyframeRequestCooldown {
                        self.retryScaledFrame(max(self.lastScaledSubmitRung, 0))
                    }
                }
                guard target & 0x01 != 0, self.hasNativePath, !self.regionsActive else { return }
                // A keyframe already on its way answers this request. Full keyframe sets are
                // large; answering every request during a burst of drops feeds a storm.
                if CACurrentMediaTime() - self.lastNativeKeyAt < Self.keyframeRequestCooldown {
                    return
                }
                self.nativeNeedsKey = true
                self.nativeKeyReason = "request"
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

    /// Touch pointer for the flight recorder: down/up always, moves bucketed.
    private func logInput(phase: UInt8, x: Float, y: Float) {
        guard let telemetry, telemetry.isActive else { return }
        // Phases on the wire: 0 down, 1 move, 2 up (protocol.md POINTER).
        if phase == 1 {
            touchLog.hit(telemetry, x: x, y: y, phase: "move")
        } else {
            let name = phase == 0 ? "down" : (phase == 2 ? "up" : "p\(phase)")
            telemetry.emitLine("{\"t\":\"touch\",\"tsUs\":\(hostUptimeMicros()),\"ph\":\"\(name)\",\"n\":1,\"x\":\(x),\"y\":\(y)}")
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
        stopRegionSettleTimer()
        stopLinkBudget()
        stillGeneration &+= 1
        stillInFlight = false
        stillTracker = nil
        pendingDirtyBlocks = nil
        clearStillQueue()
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
        regionGPU = nil
        regionPlanner = nil
        regionsActive = false
        regionCopyNegotiated = false
        lastShift = nil
        needsRegionRefresh = false
        cancelDeferredRegionFrame()
        rateGovernor = nil
        decimatedFrames = 0
        lastRegionProcessedCapUs = 0
        lastScaledSubmitUs = 0
        policy = nil
        contentProbe = nil
        hybridPlan = nil
        hasNative = false
        pendingSets.removeAll()
        unackedSets.removeAll()
        untiledInFlight = 0
        scaledInFlight = 0
        tileStaleMask = 0
        needsPrime = false
        client.onPresented = nil
        lastBuffer = nil
        lastNativeBuffer = nil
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
        startLinkBudget()

        var plan = hello.hybridPlan(desiredFps: settings.fps, dynamic: settings.dynamicResolution)
        regionsActive = false
        if let caps = hello.regions, plan != nil, !regionsUnavailable {
            if !settings.lossless {
                logMessage("regions off: lossless is disabled")
            } else if !settings.regions {
                logMessage("regions off: the desktop app turned them off")
            } else if !settings.dynamicResolution {
                logMessage("regions off: dynamic resolution is disabled and the video path needs a rung")
            } else if let codec = RegionCodec.choose(from: caps.codecs),
                      let gpu = RegionGPU(width: hello.widthPx, height: hello.heightPx) {
                regionGPU = gpu
                regionCodec = codec
                regionsActive = true
                plan = HybridPlan(
                    canvasWidth: plan!.canvasWidth,
                    canvasHeight: plan!.canvasHeight,
                    native: nil,
                    rungs: plan!.rungs,
                    fps: plan!.fps
                )
            } else {
                logMessage("regions off: no Metal region path could be created")
            }
        }
        if let candidate = plan, createScaledPath(candidate, generation: generation) {
            plan = HybridPlan(
                canvasWidth: candidate.canvasWidth,
                canvasHeight: candidate.canvasHeight,
                native: candidate.native,
                rungs: Array(candidate.rungs.prefix(scaledEncoders.count)),
                fps: candidate.fps
            )
            hybridPlan = plan
            hasNative = candidate.native != nil
            streamMode = candidate.native ?? StreamMode(
                widthPx: candidate.canvasWidth,
                heightPx: candidate.canvasHeight,
                maxFps: candidate.fps
            )
            streamFps = candidate.fps
        } else {
            if regionsActive {
                logMessage("the scaled path could not be created, regions are off")
            }
            regionsActive = false
            regionGPU = nil
            regionPlanner = nil
            if plan != nil {
                logMessage("the scaled path could not be created, using the classic stream")
            }
            plan = nil
            hybridPlan = nil
            hasNative = false
            let selection = hello.selectMode(desiredFps: settings.fps, prefer: settings.prefer)
            streamMode = selection.mode
            streamFps = selection.fps
        }
        // The governor may only pick rungs the tablet offered.
        rungGovernor?.setRungCount(max(1, scaledEncoders.count))
        let streamWidth = streamMode.widthPx
        let streamHeight = streamMode.heightPx
        regionCopyNegotiated = regionsActive && regionCopyAllowed && (hello.regions?.copy ?? 0) >= 1
        lastShift = nil

        let captureOverride = Self.debugRate("SIDETAB_CAPTURE_FPS")
        let displayOverride = Self.debugRate("SIDETAB_FORCE_DISPLAY_HZ")
            ?? Self.debugRate("SIDETAB_DISPLAY_HZ")
        displayHz = displayOverride ?? RateGovernor.displayHz(
            highRefresh: settings.highRefresh,
            regionsActive: regionsActive,
            helloMaxFps: hello.maxFps,
            settingsFps: settings.fps,
            refused: highRefreshRefused,
            streamFps: streamFps
        )
        guard let display = openDisplay(streamFps: streamFps) else { return }
        if displayHz > 60, captureOverride == nil, displayOverride == nil {
            let blocksX = (hello.widthPx + RegionWire.blockSize - 1) / RegionWire.blockSize
            let blocksY = (hello.heightPx + RegionWire.blockSize - 1) / RegionWire.blockSize
            rateGovernor = RateGovernor(config: RateGovernorConfig(
                motionBlocks: max(1, blocksX * blocksY * 7 / 100),
                captureIntervalUs: Int64(1_000_000 / displayHz)
            ))
        } else {
            rateGovernor = nil
        }
        logMessage("display \(displayHz) Hz, capture \(captureOverride ?? displayHz) fps, video \(streamFps) fps, adaptive \(rateGovernor != nil)")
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

        if hybridPlan != nil, !hasNative {
            encodeCancelFlag = CancelFlag()
        } else if tiled {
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

        if linkBudgetActive {
            applyEncoderBitrate(videoTargetBps)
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
        stillInFlight = false
        stillGeneration &+= 1
        hasSentVideoFrame = false
        loggedStillCaptureError = false
        needsPrime = hasNative || regionsActive
        tabletScaledRung = -1
        scaledLastKeyAt = 0
        scaledInFlight = 0
        tileStaleMask = 0
        nativeNeedsKey = hasNativePath
        nativeKeyReason = "initial"
        scaledNeedsKey = false
        scaledKeyReason = "initial"
        lastScaledSubmitRung = -1
        deferredRep = hybridPlan == nil ? .native : (hasNative ? (tiled ? .tiles : .native) : .scaled(rung: 0))
        lastFrameRep = deferredRep
        policy = nil
        contentProbe = nil
        lastPolicyRep = nil
        lastPolicyRung = nil
        if regionsActive {
            let blocksX = (hello.widthPx + RegionWire.blockSize - 1) / RegionWire.blockSize
            let blocksY = (hello.heightPx + RegionWire.blockSize - 1) / RegionWire.blockSize
            // 40% of the canvas: a window drag is ~25% hot (232 of 950 blocks at 2400x1600);
            // full-screen video is ~95% and drops the tablet to 33 fps when sent lossless.
            let config = RegionPlannerConfig(
                hotMin: 5,
                settleUs: client.isLoopback ? 100_000 : 200_000,
                budgetBytes: client.isLoopback ? 262_144 : 65_536,
                videoBytesPerBlock: Self.regionVideoBytesPerBlock,
                hotBlocksMax: blocksX * blocksY * 2 / 5,
                // Until the tablet can present a REGION and its video frame atomically, a capture
                // goes out on one path only (Neon round 5: fullvideo checkerboard of two frames).
                exclusive: true,
                // Fewer video-owned blocks than this in a capture go back to lossless: a spinner or
                // caret must not keep the whole screen on video (shadow-ring 2026-12-06, bug 2).
                stickyMin: 16
            )
            regionPlanner = RegionPlanner(blocksX: blocksX, blocksY: blocksY, config: config)
            policy = nil
            contentProbe = nil
        } else if let plan = hybridPlan {
            let nativeTileMp = tiled
                ? Double(streamMode.widthPx / streamMode.tilesX)
                    * Double(streamMode.heightPx / streamMode.tilesY) / 1_000_000
                : 0
            let untiledMp = hasNative && !tiled
                ? Double(plan.canvasWidth) * Double(plan.canvasHeight) / 1_000_000
                : 0
            let createdPolicy = MotionPolicy(
                fps: plan.fps,
                transport: client.isLoopback ? .usb : .wifi,
                hasNative: hasNative,
                nativeTiles: hasNative ? streamMode.tileCount : 1,
                nativeTileMp: nativeTileMp,
                nativeUntiledMp: untiledMp,
                rungMps: scaledEncoders.indices.map { plan.rungs[$0].megapixels }
            )
            policy = createdPolicy
            contentProbe = hasNative ? ContentProbe(width: streamMode.widthPx, height: streamMode.heightPx) : nil
            lastPolicyRep = hasNative ? .native : .scaled
            lastPolicyRung = hasNative ? nil : 0
        }

        sendConfig()
        if telemetry?.isActive == true {
            emitTelemetryHello()
            client.sendTelemetryControl(mode: 1)
            sendClockSyncBurst(count: 8)
        }
        startCapture(display)
        startTimer()
        startStillTimer()
        if regionsActive { startRegionSettleTimer() }
        if tiled {
            log("streaming \(streamWidth)x\(streamHeight) at \(streamFps) fps in \(streamMode.tilesX)x\(streamMode.tilesY) tiles of \(cutter?.tileWidth ?? 0)x\(cutter?.tileHeight ?? 0) (\(settings.fps) requested, \(settings.prefer)), scale \(settings.scale), \(settings.bitrateMbps) Mbps, display \(hello.widthPx)x\(hello.heightPx)")
        } else {
            log("streaming \(streamWidth)x\(streamHeight) at \(streamFps) fps (\(settings.fps) requested, \(settings.prefer)), scale \(settings.scale), \(settings.bitrateMbps) Mbps, display \(hello.widthPx)x\(hello.heightPx)")
        }
        if let plan = hybridPlan {
            let rungs = scaledEncoders.indices.map { "\(plan.rungs[$0].widthPx)x\(plan.rungs[$0].heightPx)" }
            log("hybrid: canvas \(plan.canvasWidth)x\(plan.canvasHeight), native \(hasNative ? (tiled ? "tiles" : "frame") : "none"), rungs \(rungs.joined(separator: " "))\(regionsActive ? ", regions \(regionCodec.name)\(regionCopyActive ? " copy" : "")" : "")")
        }
    }

    /// Creates the virtual display, verifies the granted refresh rate, and falls back once to the
    /// stream rate when macOS will not grant the requested one (spec 03 §5.1).
    private func openDisplay(streamFps: Int) -> VirtualDisplay? {
        var askedHz = displayHz
        var fallbackTried = false
        while true {
            guard let display = createVirtualDisplay(fps: askedHz) else { return nil }
            DispatchQueue.main.sync {
                display.selectScale(self.settings.scale)
                display.startWatchingMode()
                display.position(self.settings.position)
            }
            if askedHz > streamFps, !fallbackTried,
               let granted = display.currentMode()?.refreshRate,
               abs(granted - Double(askedHz)) > 1 {
                logMessage("virtual display refused \(askedHz) Hz (got \(round1(granted)))")
                highRefreshRefused = true
                fallbackTried = true
                askedHz = streamFps
                displayHz = streamFps
                self.display = nil
                DispatchQueue.main.sync { display.destroy() }
                continue
            }
            return display
        }
    }

    private func createVirtualDisplay(fps: Int) -> VirtualDisplay? {
        let display = VirtualDisplay(
            pixelWidth: hello.widthPx,
            pixelHeight: hello.heightPx,
            dpi: hello.densityDpi,
            scale: settings.scale,
            fps: fps,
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
            return nil
        }
        guard active else {
            fail("the virtual display did not become active")
            return nil
        }
        return display
    }

    private func startCapture(_ display: VirtualDisplay) {
        let capture = Capture(
            displayID: display.displayID,
            width: streamMode.widthPx,
            height: streamMode.heightPx,
            fps: Self.debugRate("SIDETAB_CAPTURE_FPS") ?? displayHz,
            showsCursor: !hello.supportsCursor,
            pixelFormat: regionsActive ? .bgra : .yuv420v
        )
        if hello.supportsCursor {
            cursorTracker?.stop()
            let client = self.client
            let telemetry = self.telemetry
            let cursorLog = self.cursorLog
            let tracker = CursorTracker(displayID: display.displayID, streamWidth: streamMode.widthPx) { type, payload in
                client.send(type: type, payload: payload)
                if type == Wire.cursorPosition, payload.count >= 9, telemetry?.isActive == true {
                    let bytes = [UInt8](payload)
                    cursorLog.hit(telemetry, x: readFloat(bytes, 1), y: readFloat(bytes, 5),
                                  phase: bytes[0] != 0 ? "move" : "away")
                }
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
            self.enqueueLatestFrame(capture: capture, buffer: buffer, pts: pts, dirty: dirty, displayUs: displayUs)
        }
        capture.onError = { [weak self] message in
            self?.handleCaptureError(message, generation: generation)
        }
        self.capture = capture
        nativeNeedsKey = hasNativePath
        frameLock.lock()
        captureRateWindowStartUs = 0
        captureRateLastUs = 0
        captureRateFrames = 0
        frameLock.unlock()
        if regionsActive {
            regionGPU?.invalidateReference()
            regionPlanner?.reset()
            rateGovernor?.reset()
            cancelDeferredRegionFrame()
            requestRegionRefresh()
        }
        capture.start()
    }

    private func enqueueLatestFrame(
        capture: Capture,
        buffer: CVPixelBuffer,
        pts: CMTime,
        dirty: [CGRect],
        displayUs: UInt64
    ) {
        let capUs = hostUptimeMicros()
        let scPtsUs = Encoder.ptsMicros(from: pts)
        let shouldSchedule: Bool
        frameLock.lock()
        let captureUs = Int64(capUs)
        if captureRateLastUs != 0, captureUs - captureRateLastUs > 250_000 {
            captureRateWindowStartUs = 0
            captureRateFrames = 0
        }
        captureRateLastUs = captureUs
        if captureRateWindowStartUs == 0 { captureRateWindowStartUs = captureUs }
        captureRateFrames += 1
        if let existing = latestFrame, existing.capture === capture {
            coalescedSkipped += 1
            let unknown = existing.unknownDirty || dirty.isEmpty
            let merged = unknown ? [] : (existing.dirty + dirty)
            latestFrame = LatestFrame(capture: capture, buffer: buffer, pts: pts, scPtsUs: scPtsUs, capUs: capUs, displayUs: displayUs, dirty: merged, unknownDirty: unknown)
        } else {
            latestFrame = LatestFrame(capture: capture, buffer: buffer, pts: pts, scPtsUs: scPtsUs, capUs: capUs, displayUs: displayUs, dirty: dirty, unknownDirty: dirty.isEmpty)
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

    /// SCK can deliver about 60 fps on a 120 Hz display; say so once, after 2 s of captures, so a
    /// bench can tell a 120 Hz display from a slow capture path (spec 03 §6.2). The window
    /// restarts after 250 ms without a capture, so idle time never reads as a low rate.
    private func noteCaptureRate() {
        guard displayHz > 60, !loggedCaptureRateWarning else { return }
        let nowUs = Int64(hostUptimeMicros())
        frameLock.lock()
        let startUs = captureRateWindowStartUs
        let frames = captureRateFrames
        if startUs != 0, Double(nowUs - startUs) >= 2_000_000 {
            captureRateWindowStartUs = nowUs
            captureRateFrames = 0
        }
        frameLock.unlock()
        guard startUs != 0 else { return }
        let elapsed = Double(nowUs - startUs) / 1_000_000
        guard elapsed >= 2 else { return }
        let observed = Double(frames) / elapsed
        guard observed < 100 else { return }
        loggedCaptureRateWarning = true
        logMessage("capture at \(Int(observed.rounded())) fps on a \(displayHz) Hz display")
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
        noteCaptureRate()
        if dropped > 0 {
            let nowUs = hostUptimeMicros()
            for _ in 0..<dropped {
                policy?.onSkip(now: Int64(nowUs))
            }
            if let telemetry, telemetry.isActive {
                let bl = client.backlog()
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(nowUs),\"reason\":\"coalesced\",\"count\":\(dropped),\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes),\"pendingSets\":\(pendingSets.count)}")
            }
        }
        guard let frame, !stopped, self.capture === frame.capture else { return }
        if regionsActive {
            if needsPrime {
                needsPrime = false
                primeScaled(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs)
            }
            handleRegionFrame(frame)
            return
        }
        guard hybridPlan != nil else {
            if tiled {
                handleTiledFrame(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs, dirty: frame.dirty, unknownDirty: frame.unknownDirty, cls: 3)
            } else {
                handleFrame(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs, dirty: frame.dirty, unknownDirty: frame.unknownDirty, cls: 3)
            }
            return
        }
        if needsPrime, hasNative {
            needsPrime = false
            primeScaled(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs)
            if tiled {
                handleTiledFrame(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs, dirty: frame.dirty, unknownDirty: frame.unknownDirty, cls: 3)
            } else {
                handleFrame(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs, dirty: frame.dirty, unknownDirty: frame.unknownDirty, cls: 3)
            }
            return
        }
        let decision = decide(frame.dirty, unknown: frame.unknownDirty, buffer: frame.buffer, capUs: frame.capUs, scPtsUs: frame.scPtsUs)
        switch decision.rep {
        case .native:
            if tiled {
                handleTiledFrame(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs, dirty: frame.dirty, unknownDirty: frame.unknownDirty, cls: decision.cls)
            } else {
                handleFrame(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs, dirty: frame.dirty, unknownDirty: frame.unknownDirty, cls: decision.cls)
            }
        case .scaled:
            guard !scaledEncoders.isEmpty else { return }
            let rung = min(max(decision.rung ?? 0, 0), scaledEncoders.count - 1)
            handleScaledFrame(frame.buffer, pts: frame.pts, scPtsUs: frame.scPtsUs, capUs: frame.capUs, dirty: frame.dirty, unknownDirty: frame.unknownDirty, rung: rung, cls: decision.cls)
        }
    }

    /// Policy inputs from dirty rects: tiles touched and the fraction of 64 px blocks.
    private func policyArea(_ dirty: [CGRect], unknown: Bool) -> (p: Int, a: Double) {
        let p: Int
        if unknown {
            p = max(1, streamMode.tileCount)
        } else if tiled, let cutter {
            p = cutter.mask(forDirtyRects: dirty).nonzeroBitCount
        } else {
            p = 1
        }
        var a = 1.0
        if !unknown, let tracker = stillTracker {
            let mask = tracker.mask(forDirtyRects: dirty, unknown: false)
            var count = 0
            mask.forEachSetIndex { _ in count += 1 }
            a = Double(count) / Double(tracker.blockCount)
        }
        return (p, a)
    }

    private func decide(_ dirty: [CGRect], unknown claimedUnknown: Bool, buffer: CVPixelBuffer, capUs: UInt64, scPtsUs: UInt64) -> (rep: Rep, rung: Int?, cls: Int) {
        var (p, a) = policyArea(dirty, unknown: claimedUnknown)
        var unknown = claimedUnknown
        guard let policy else { return (.scaled, 0, 3) }
        let nowUs = Int64(hostUptimeMicros())
        // A (near) whole-picture claim at an onset: check what really changed before leaving
        // native. Only at onsets, so continuous motion never pays for it.
        var check: (us: UInt64, blocks: Int)?
        if let probe = contentProbe, unknown || MotionPolicy.areaClass(a) == 3, policy.startsNative(now: nowUs) {
            let t0 = hostUptimeMicros()
            if let changed = probe.changedRects(buffer) {
                // Nothing changed at all: the smallest native update, not "unknown".
                (p, a) = changed.isEmpty ? (1, 0) : policyArea(changed, unknown: false)
                unknown = false
                check = (hostUptimeMicros() - t0, changed.count)
            } else {
                check = (hostUptimeMicros() - t0, -1)
            }
        }
        let backlog = client.backlog()
        policy.onBacklog(now: nowUs, bytes: Int64(backlog.bytes))
        let decision = policy.decide(now: nowUs, p: p, a: a, unknown: unknown)
        emitSwitch(decision)
        let cls = unknown ? 3 : MotionPolicy.areaClass(a)
        if let telemetry, telemetry.isActive {
            emitDecision(telemetry, policy: policy, decision: decision, dirty: dirty, claimedUnknown: claimedUnknown, unknown: unknown, check: check,
                         p: p, a: a, cls: cls, capUs: capUs, scPtsUs: scPtsUs, drainUs: UInt64(nowUs), backlog: backlog)
        }
        return (decision.rep, decision.rung, cls)
    }

    /// One `dec` line per policy decision: the inputs (dirty rects as SCK reported them), the
    /// decision and the predictions behind it. Before the decision is applied; the policy's
    /// predictions are read after `decide`, so they include this frame's state changes.
    private func emitDecision(
        _ telemetry: TelemetryHub,
        policy: MotionPolicy,
        decision: PolicyDecision,
        dirty: [CGRect],
        claimedUnknown: Bool,
        unknown: Bool,
        check: (us: UInt64, blocks: Int)?,
        p: Int,
        a: Double,
        cls: Int,
        capUs: UInt64,
        scPtsUs: UInt64,
        drainUs: UInt64,
        backlog: (frames: Int, bytes: Int)
    ) {
        let w = Double(streamMode.widthPx)
        let h = Double(streamMode.heightPx)
        let canvas = CGRect(x: 0, y: 0, width: w, height: h)
        var sum = 0.0
        var full = false
        var box = CGRect.null
        for rect in dirty {
            let r = rect.intersection(canvas)
            guard !r.isNull else { continue }
            sum += Double(r.width * r.height)
            box = box.union(r)
            if Double(r.width * r.height) >= 0.95 * w * h { full = true }
        }
        let area = w * h > 0 ? sum / (w * h) : 0
        let bb = (w * h > 0 && !box.isNull) ? Double(box.width * box.height) / (w * h) : 0
        let checkText = check.map { "\"chkUs\":\($0.us),\"chkBlocks\":\($0.blocks)," } ?? ""
        let boxText = box.isNull ? "null" : "[\(Int(box.minX)),\(Int(box.minY)),\(Int(box.width)),\(Int(box.height))]"
        telemetry.emitLine(
            "{\"t\":\"dec\",\"tsUs\":\(drainUs),\"capUs\":\(capUs),\"scPtsUs\":\(scPtsUs),\"nRects\":\(dirty.count),\"area\":\(round4(area)),\"bb\":\(round4(bb)),\"box\":\(boxText),\"full\":\(full),\"unk\":\(claimedUnknown),\(checkText)\"p\":\(p),\"a\":\(round4(a)),\"cls\":\(cls),\"rep\":\"\(repLabel(decision.rep, decision.rung))\",\"why\":\"\(decision.reason)\",\"blBytes\":\(backlog.bytes),\(policy.explainJSON(p: p, cls: cls, unknown: unknown))}"
        )
    }

    private func emitSwitch(_ decision: PolicyDecision) {
        // The policy goes back to native by itself after a rest gap (no frames), without a
        // decision; an onset always starts from native, so log that return first.
        let nowUs = hostUptimeMicros()
        if decision.reason == "onset", lastPolicyRep == .scaled {
            if let telemetry, telemetry.isActive {
                telemetry.emitLine(
                    "{\"t\":\"switch\",\"tsUs\":\(lastDecisionUs &+ UInt64(PolicyConstants.restGap)),\"from\":\"\(repLabel(lastPolicyRep, lastPolicyRung))\",\"to\":\"n\",\"reason\":\"rest\"}"
                )
            }
            lastPolicyRep = .native
            lastPolicyRung = nil
        }
        lastDecisionUs = nowUs
        guard decision.rep != lastPolicyRep || decision.rung != lastPolicyRung else { return }
        if let telemetry, telemetry.isActive {
            telemetry.emitLine(
                "{\"t\":\"switch\",\"tsUs\":\(nowUs),\"from\":\"\(repLabel(lastPolicyRep, lastPolicyRung))\",\"to\":\"\(repLabel(decision.rep, decision.rung))\",\"reason\":\"\(decision.reason)\"}"
            )
        }
        lastPolicyRep = decision.rep
        lastPolicyRung = decision.rung
    }

    private func repLabel(_ rep: Rep?, _ rung: Int?) -> String {
        guard let rep, rep == .scaled else { return "n" }
        return "s\(rung ?? 0)"
    }

    private func teardownPipeline() {
        pipelineGeneration &+= 1
        cancelIdleRefresh()
        cancelCongestionRetry()
        stopStillTimer()
        stopRegionSettleTimer()
        stopLinkBudget()
        stillGeneration &+= 1
        stillInFlight = false
        stillTracker = nil
        pendingDirtyBlocks = nil
        clearStillQueue()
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
        regionGPU = nil
        regionPlanner = nil
        regionsActive = false
        regionCopyNegotiated = false
        lastShift = nil
        needsRegionRefresh = false
        cancelDeferredRegionFrame()
        rateGovernor = nil
        decimatedFrames = 0
        lastRegionProcessedCapUs = 0
        lastScaledSubmitUs = 0
        policy = nil
        contentProbe = nil
        pendingSets.removeAll()
        unackedSets.removeAll()
        untiledInFlight = 0
        scaledInFlight = 0
        tileStaleMask = 0
        needsPrime = false
        lastBuffer = nil
        lastNativeBuffer = nil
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
        hybridPlan = nil
        hasNative = false
        deferredRep = .native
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
        guard let index = pendingSets.firstIndex(where: { $0.isScaled && $0.ptsMicros == ptsMicros }) else { return }
        pendingSets[index].tiles[0] = (data: data, keyframe: keyframe)
        flushReadySets()
    }

    private func handleScaledDrop(rung: Int, ptsMicros: UInt64) {
        guard !stopped else { return }
        guard let index = pendingSets.firstIndex(where: { $0.isScaled && $0.ptsMicros == ptsMicros }) else { return }
        discardSetsFrom(index, reason: "scaledEncoderDrop")
    }

    @discardableResult
    private func handleScaledFrame(
        _ buffer: CVPixelBuffer,
        pts: CMTime,
        scPtsUs: UInt64,
        capUs: UInt64,
        dirty: [CGRect],
        unknownDirty: Bool,
        rung: Int,
        cls: Int,
        explicitDirty: BlockMask? = nil,
        explicitPts: UInt64? = nil,
        forceKeyframe: Bool = false
    ) -> Bool {
        guard !stopped, hybridPlan != nil else { return false }
        // Only on a display faster than the video rate: at 60/60 capture already paces video, and
        // a pacer there would only drop frames on capture jitter.
        if regionsActive, displayHz > streamFps,
           !RateGovernor.shouldSubmitVideo(nowUs: Int64(hostUptimeMicros()), lastUs: lastScaledSubmitUs, streamFps: streamFps) {
            return false
        }
        let now = CACurrentMediaTime()
        let encStartUs = hostUptimeMicros()
        if explicitDirty == nil {
            recordDirtyBlocks(dirty, unknown: unknownDirty, now: now)
        }
        lastBuffer = buffer
        lastPTS = pts
        lastCapUs = capUs
        lastScPtsUs = scPtsUs
        let staleMask = cutter?.mask(forDirtyRects: unknownDirty ? [] : dirty) ?? 1
        tileStaleMask |= staleMask
        if deferredFramePending {
            policy?.onSkip(now: Int64(encStartUs))
        }
        let backlog = client.backlog()
        if !forceKeyframe, backlog.frames > 2 || backlog.bytes > backlogLimitBytes {
            skipScaled(reason: "backlog", backlog: backlog, encStartUs: encStartUs, rung: rung)
            return false
        }
        if tabletBehind(.scaled(rung: rung)) {
            skipScaled(reason: "tabletBehind", backlog: backlog, encStartUs: encStartUs, rung: rung)
            return false
        }
        if explicitDirty == nil, scaledInFlight >= 2 || pendingSets.count >= 2 {
            skipScaled(reason: "pendingSets", backlog: backlog, encStartUs: encStartUs, rung: rung)
            return false
        }
        let key = forceKeyframe ? (needed: true, reason: "refresh") : scaledKeyframe(now: now, rung: rung)
        let dirtyForSet = explicitDirty ?? ((pendingDirtyBlocks?.isEmpty == false) ? pendingDirtyBlocks : nil)
        guard submitScaled(
            buffer,
            pts: pts,
            rung: rung,
            scPtsUs: scPtsUs,
            capUs: capUs,
            keyframe: key.needed,
            highQuality: false,
            dirtyBlocks: dirtyForSet,
            keyReason: key.reason,
            cls: cls,
            prime: false,
            explicitPts: explicitPts
        ) else {
            scaledNeedsKey = true
            scaledKeyReason = "scaleFailed"
            if explicitDirty == nil { deferScaled(rung: rung) }
            return false
        }
        if explicitDirty == nil, dirtyForSet != nil {
            pendingDirtyBlocks = stillTracker?.emptyMask()
        }
        return true
    }

    // MARK: - Link budget

    private func startLinkBudget() {
        stopLinkBudget()
        linkBudgetActive = linkBudgetEnabled && !client.isLoopback
        guard linkBudgetActive else { return }
        let startUs = Int64(hostUptimeMicros())
        let meter = LinkMeter(nowUs: startUs)
        linkMeter = meter
        rungGovernor = RungGovernor(rungCount: max(1, scaledEncoders.count))
        regionBucket = RegionBucket(depth: LinkBudget.bucketDepthWifi, nowUs: startUs)
        regionRateBps = LinkBudget.regionRate(linkBps: meter.bps, video1sBps: 0)
        let settingsBps = Int((settings.bitrateMbps * 1_000_000).rounded())
        videoTargetBps = videoTargetBps > 0 ? min(settingsBps, videoTargetBps) : settingsBps
        let now = Int64(hostUptimeMicros())
        lastBudgetComputeUs = now
        lastLinkTickUs = now
        lastLinkLineUs = now
        lastLinkPingUs = now
        lastRttFeedUs = now
        regionEstBytesPerBlock = LinkBudget.initialEstBytesPerBlock
        lastBitrateChangeUs = 0
        videoBytesWindow.removeAll()
        regionBytesSinceLine = 0
        overflowCount = 0
        overflowBytes = 0
        settleBlocksSinceLine = 0
        client.onSendDone = { [weak self] bytes, startUs, doneUs, waited in
            guard let self else { return }
            self.queue.async {
                self.handleSendDone(bytes: bytes, startUs: startUs, doneUs: doneUs, waited: waited)
            }
        }
        let generation = pipelineGeneration
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .milliseconds(25), repeating: .milliseconds(25), leeway: .milliseconds(5))
        timer.setEventHandler { [weak self] in
            guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
            self.linkTick()
        }
        timer.resume()
        linkTimer = timer
    }

    private func stopLinkBudget() {
        linkTimer?.cancel()
        linkTimer = nil
        client.onSendDone = nil
        linkMeter = nil
        rungGovernor = nil
        regionBucket = nil
        linkBudgetActive = false
        videoBytesWindow.removeAll()
    }

    private func handleSendDone(bytes: Int, startUs: Int64, doneUs: Int64, waited: Bool) {
        linkMeter?.onSendDone(bytes: bytes, startUs: startUs, doneUs: doneUs, waited: waited)
    }

    private func linkTick() {
        guard !stopped, linkBudgetActive, let meter = linkMeter else { return }
        let nowUs = Int64(hostUptimeMicros())
        if nowUs - lastLinkPingUs >= 250_000 {
            lastLinkPingUs = nowUs
            var ping = Data()
            var bigEndian = UInt64(nowUs).bigEndian
            withUnsafeBytes(of: &bigEndian) { ping.append(contentsOf: $0) }
            client.send(type: Wire.hostPing, payload: ping)
        }
        if nowUs - lastRttFeedUs >= 250_000 {
            lastRttFeedUs = nowUs
            let rtt = client.latestRttMs
            if rtt > 0 { meter.onRtt(ms: rtt, nowUs: nowUs) }
        }
        meter.tick(nowUs: nowUs)
        regionBucket?.refill(nowUs: nowUs, rateBps: regionRateBps)
        if nowUs - lastBudgetComputeUs >= 250_000 {
            lastBudgetComputeUs = nowUs
            recomputeBudgets(nowUs: nowUs)
        }
        if regionsActive, let governor = rungGovernor {
            let backlog = client.backlog()
            let change = governor.tick(
                nowUs: nowUs,
                targetBps: Double(videoTargetBps),
                blBytes: backlog.bytes,
                backlogLimit: backlogLimitBytes
            )
            if let why = change.why {
                telemetry?.emitLine(
                    "{\"t\":\"rung\",\"tsUs\":\(nowUs),\"rung\":\(change.rung),\"why\":\"\(why)\"}"
                )
            }
        }
        if nowUs - lastLinkLineUs >= 1_000_000 {
            lastLinkLineUs = nowUs
            emitLinkLine(nowUs: nowUs)
            regionBytesSinceLine = 0
            overflowCount = 0
            overflowBytes = 0
            settleBlocksSinceLine = 0
        }
        lastLinkTickUs = nowUs
    }

    private func recomputeBudgets(nowUs: Int64) {
        guard let meter = linkMeter else { return }
        regionRateBps = LinkBudget.regionRate(linkBps: meter.bps, video1sBps: videoBytesInLastSecond(nowUs: nowUs))
        let settingsBps = Int((settings.bitrateMbps * 1_000_000).rounded())
        let target = Int(LinkBudget.videoTargetBps(linkBps: meter.bps, settingsBps: settingsBps))
        guard videoTargetBps > 0 else {
            videoTargetBps = target
            return
        }
        guard nowUs - lastBitrateChangeUs >= 1_000_000 else { return }
        if abs(target - videoTargetBps) * 100 >= videoTargetBps * 15 {
            videoTargetBps = target
            lastBitrateChangeUs = nowUs
            applyEncoderBitrate(target)
        }
    }

    private func applyEncoderBitrate(_ bps: Int) {
        encoder?.setTargetBitrate(bps)
        if !tileEncoders.isEmpty {
            let perTile = max(1, bps / tileEncoders.count)
            tileEncoders.forEach { $0.setTargetBitrate(perTile) }
        }
        scaledEncoders.forEach { $0.setTargetBitrate(bps) }
    }

    private func recordVideoSent(_ bytes: Int) {
        guard linkBudgetActive else { return }
        videoBytesWindow.append((us: Int64(hostUptimeMicros()), bytes: bytes))
    }

    private func videoBytesInLastSecond(nowUs: Int64) -> Double {
        videoBytesWindow.removeAll { nowUs - $0.us > 1_000_000 }
        return Double(videoBytesWindow.reduce(0) { $0 + $1.bytes })
    }

    private var backlogLimitBytes: Int {
        guard linkBudgetActive, let meter = linkMeter else { return 1_500_000 }
        return LinkBudget.backlogLimit(linkBps: meter.bps)
    }

    private func emitLinkLine(nowUs: Int64) {
        guard let telemetry, telemetry.isActive, let meter = linkMeter else { return }
        let sampleMbps = meter.sampleBps.map { String(format: "%.2f", $0 * 8 / 1_000_000) } ?? "null"
        let minRtt = meter.minRttMs.map { String(format: "%.1f", $0) } ?? "null"
        let goodputMbps = meter.goodputBps * 8 / 1_000_000
        let capMbps = meter.capBps * 8 / 1_000_000
        let videoMbps = videoBytesInLastSecond(nowUs: nowUs) * 8 / 1_000_000
        let regionMbps = Double(regionBytesSinceLine) * 8 / 1_000_000
        let tokens = Int((regionBucket?.tokens ?? 0).rounded())
        telemetry.emitLine(
            "{\"t\":\"link\",\"tsUs\":\(nowUs),\"linkMbps\":\(round2(meter.bps * 8 / 1_000_000)),\"sampleMbps\":\(sampleMbps),\"goodputMbps\":\(round2(goodputMbps)),\"capMbps\":\(round2(capMbps)),\"rttMs\":\(round2(client.latestRttMs)),\"minRttMs\":\(minRtt),\"videoMbps\":\(round2(videoMbps)),\"regionMbps\":\(round2(regionMbps)),\"rateMbps\":\(round2(regionRateBps * 8 / 1_000_000)),\"tokens\":\(tokens),\"encMbps\":\(round1(Double(videoTargetBps) / 1_000_000)),\"backlogLimit\":\(backlogLimitBytes),\"overflow\":\(overflowCount),\"overflowBytes\":\(overflowBytes),\"settleBlocks\":\(settleBlocksSinceLine)}"
        )
    }

    // MARK: - Regions

    private struct RegionGroup {
        let rects: [PixelRect]
        let chunks: [RegionChunk]
        let rawBytes: Int
        let compBytes: Int
    }

    private func requestRegionRefresh() {
        needsRegionRefresh = true
        regionRefreshRequestedAt = CACurrentMediaTime()
    }

    private func regionCanvasSize() -> (width: Int, height: Int) {
        (hybridPlan?.canvasWidth ?? hello.widthPx, hybridPlan?.canvasHeight ?? hello.heightPx)
    }

    /// The rate the session is processing at, for the `region` flight line.
    private var currentRegionRate: Int {
        guard let governor = rateGovernor, governor.mode == .slow else { return displayHz }
        return governor.config.slowHz
    }

    private func regionEmptyMask() -> BlockMask {
        let canvas = regionCanvasSize()
        return BlockMask(
            cols: (canvas.width + RegionWire.blockSize - 1) / RegionWire.blockSize,
            rows: (canvas.height + RegionWire.blockSize - 1) / RegionWire.blockSize,
            widthPx: canvas.width,
            heightPx: canvas.height
        )
    }

    private func regionMask(indices: [Int]) -> BlockMask {
        var mask = regionEmptyMask()
        for index in indices { mask.set(index: index) }
        return mask
    }

    private func regionCount(_ mask: BlockMask) -> Int {
        var count = 0
        mask.forEachSetIndex { _ in count += 1 }
        return count
    }

    private func regionSurface(_ buffer: CVPixelBuffer) -> IOSurface? {
        CVPixelBufferGetIOSurface(buffer)?.takeUnretainedValue()
    }

    private func compressRegionGroups(_ rectGroups: [[PixelRect]], raw: UnsafeRawBufferPointer) -> [RegionGroup]? {
        let codec = regionCodec
        return regionEncodeQueue.sync { () -> [RegionGroup]? in
            var groups: [RegionGroup] = []
            var offset = 0
            for rects in rectGroups {
                let rawBytes = rects.reduce(0) { $0 + $1.width * $1.height * 3 }
                guard offset + rawBytes <= raw.count else { return nil }
                let slice = UnsafeRawBufferPointer(rebasing: raw[offset..<(offset + rawBytes)])
                guard let chunks = try? RegionWire.compress(slice, codec: codec, chunkRawBytes: RegionWire.hostChunkRawBytes) else {
                    return nil
                }
                groups.append(RegionGroup(
                    rects: rects,
                    chunks: chunks,
                    rawBytes: rawBytes,
                    compBytes: chunks.reduce(0) { $0 + $1.comp.count }
                ))
                offset += rawBytes
            }
            return groups
        }
    }

    private func refreshRects(width: Int, height: Int) -> [PixelRect] {
        let blocksY = (height + RegionWire.blockSize - 1) / RegionWire.blockSize
        return (0..<blocksY).map { row in
            let y = row * RegionWire.blockSize
            return PixelRect(0, y, width, min(RegionWire.blockSize, height - y))
        }
    }

    /// Copy fields of the REGION being queued (`docs/specs/04-region-copy.md` §5.5).
    private struct RegionDetectInfo {
        let copies: Int
        let copyPixels: Int
        let shift: (dx: Int, dy: Int)?
        let detectUs: UInt64
        let verifies: Int
        let segments: Int
    }

    private func appendRegionSet(
        ptsMicros: UInt64,
        flags: UInt8,
        copies: [RegionCopy] = [],
        rects: [PixelRect],
        chunks: [RegionChunk],
        rawBytes: Int,
        compBytes: Int,
        blocksL: Int,
        blocksV: Int,
        blocksS: Int,
        diffUs: UInt64,
        packUs: UInt64,
        compUs: UInt64,
        capUs: UInt64,
        scPtsUs: UInt64,
        encStartUs: UInt64,
        started: Double,
        detect: RegionDetectInfo? = nil,
        why: String = "capture"
    ) {
        let payload = RegionWire.payload(
            ptsMicros: ptsMicros,
            flags: flags,
            codec: regionCodec,
            copies: copies,
            rects: rects.map(RegionRect.init),
            chunks: chunks
        )
        var set = PendingSet(
            kind: .region,
            ptsMicros: ptsMicros,
            mask: 1,
            keyframe: false,
            started: started,
            scPtsUs: scPtsUs,
            capUs: capUs,
            encStartUs: encStartUs,
            cutDoneUs: encStartUs,
            keyReason: nil,
            dirtyBlocks: nil,
            cls: 0
        )
        var info = PendingSet.RegionInfo(
            refresh: flags & 0x01 != 0,
            rate: currentRegionRate,
            rectCount: rects.count,
            blocksL: blocksL,
            blocksV: blocksV,
            blocksS: blocksS,
            rawBytes: rawBytes,
            compBytes: compBytes,
            diffUs: diffUs,
            packUs: packUs,
            compUs: compUs
        )
        if let detect {
            info.copyDetected = true
            info.copies = detect.copies
            info.copyPixels = detect.copyPixels
            info.shift = detect.shift
            info.detectUs = detect.detectUs
            info.verifies = detect.verifies
            info.segments = detect.segments
        }
        info.why = why
        set.region = info
        set.tiles[0] = (data: payload, keyframe: false)
        pendingSets.append(set)
    }

    private func updateRegionEstimate(compBytes: Int, blocks: Int) {
        guard blocks > 0 else { return }
        let sample = Double(compBytes) / Double(blocks)
        regionEstBytesPerBlock = LinkBudget.estAlpha * sample
            + (1 - LinkBudget.estAlpha) * regionEstBytesPerBlock
    }

    /// Wi-Fi refresh (`docs/specs/05-link-budget.md` §5.3): a video keyframe whose DIRTY covers
    /// every block, then settles converge the canvas to lossless within the link budget.
    @discardableResult
    private func progressiveRefresh(
        buffer: CVPixelBuffer,
        surface: IOSurface?,
        pts: CMTime,
        scPtsUs: UInt64,
        capUs: UInt64,
        encStartUs: UInt64
    ) -> Bool {
        guard let gpu = regionGPU, let planner = regionPlanner else { return false }
        let all = gpu.fullMask()
        let refreshPts = nextPts(pts).micros
        let submitted = handleScaledFrame(
            buffer,
            pts: pts,
            scPtsUs: scPtsUs,
            capUs: capUs,
            dirty: [],
            unknownDirty: true,
            rung: regionVideoRung,
            cls: 0,
            explicitDirty: all,
            explicitPts: refreshPts,
            forceKeyframe: true
        )
        guard submitted else { return false }
        planner.commit(lossless: regionEmptyMask(), video: all)
        planner.touch(all, nowUs: Int64(encStartUs))
        if let surface {
            gpu.commit(surface, rects: all.mergedRects())
        }
        needsRegionRefresh = false
        return true
    }

    /// A whole-canvas refresh REGION: one rect per block row, flags bit 0, exempt from the budget.
    private func sendRegionRefresh(
        surface: IOSurface,
        ptsMicros: UInt64,
        capUs: UInt64,
        scPtsUs: UInt64,
        encStartUs: UInt64,
        diffUs: UInt64,
        started: Double
    ) {
        guard let gpu = regionGPU, let planner = regionPlanner else { return }
        let canvas = regionCanvasSize()
        let rects = refreshRects(width: canvas.width, height: canvas.height)
        let packStart = hostUptimeMicros()
        let raw = gpu.packAndCommit(surface, rects: rects, alsoCommit: [])
        let packUs = hostUptimeMicros() - packStart
        let compStart = hostUptimeMicros()
        guard let group = compressRegionGroups([rects], raw: raw)?.first else {
            requestRegionRefresh()
            return
        }
        let compUs = hostUptimeMicros() - compStart
        let all = gpu.fullMask()
        updateRegionEstimate(compBytes: group.compBytes, blocks: regionCount(all))
        appendRegionSet(
            ptsMicros: ptsMicros,
            flags: 0x01,
            rects: rects,
            chunks: group.chunks,
            rawBytes: group.rawBytes,
            compBytes: group.compBytes,
            blocksL: regionCount(all),
            blocksV: 0,
            blocksS: 0,
            diffUs: diffUs,
            packUs: packUs,
            compUs: compUs,
            capUs: capUs,
            scPtsUs: scPtsUs,
            encStartUs: encStartUs,
            started: started,
            why: "refresh"
        )
        planner.commit(lossless: all, video: regionEmptyMask())
        needsRegionRefresh = false
        // A refresh re-sends every block, so no shift from before it can be trusted (§9.6).
        lastShift = nil
        flushReadySets()
    }

    private func handleRegionFrame(_ frame: LatestFrame) {
        guard !stopped, regionsActive else { return }
        lastBuffer = frame.buffer
        lastPTS = frame.pts
        lastCapUs = frame.capUs
        lastScPtsUs = frame.scPtsUs
        let frameUs = Int64(frame.displayUs != 0 ? frame.displayUs : frame.capUs)
        if let governor = rateGovernor {
            switch governor.admit(frameUs: frameUs, nowUs: Int64(hostUptimeMicros())) {
            case .process:
                // A stored frame is older than this one: processing it would repeat work. The
                // armed timer still fires and finds nothing.
                deferredRegionFrame = nil
            case .deferUntil(let deadlineUs):
                deferRegionFrame(frame, frameUs: frameUs, deadlineUs: deadlineUs)
                return
            }
        }
        processRegionFrame(frame, frameUs: frameUs)
    }

    /// A capture that `admit` let through. Skipping here does not count as processed: the next
    /// capture is admitted again and the change is still waiting to be sent.
    private func processRegionFrame(_ frame: LatestFrame, frameUs: Int64) {
        guard !stopped, regionsActive, let gpu = regionGPU, let planner = regionPlanner else { return }
        let started = CACurrentMediaTime()
        let encStartUs = hostUptimeMicros()
        let backlog = client.backlog()
        if tabletBehind(.region) || pendingSets.count >= 3 || backlog.bytes > backlogLimitBytes {
            skippedFrames += 1
            let reason = tabletBehind(.region) ? "tabletBehind" : (pendingSets.count >= 3 ? "pendingSets" : "backlog")
            // The rung governor must see region-path skips too, or it never steps down (R4a).
            if RungGovernor.skipFeeds(reason: reason, oldestUnackedAgeUs: oldestUnackedAgeUs()) {
                rungGovernor?.onSkip(nowUs: Int64(encStartUs))
            }
            if let telemetry, telemetry.isActive {
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"\(reason)\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(pendingSets.count)}")
            }
            return
        }
        guard let surface = regionSurface(frame.buffer) else {
            if !regionsUnavailable {
                regionsUnavailable = true
                logMessage("regions off: the capture buffer is not IOSurface-backed")
                needsRegionRefresh = false
                teardownPipeline()
                startPipeline()
            }
            return
        }

        var diffUs: UInt64 = 0
        var changed: BlockMask
        var segments: SegmentMask?
        if needsRegionRefresh {
            changed = gpu.fullMask()
        } else if regionCopyActive {
            let diffStart = hostUptimeMicros()
            let fresh = gpu.changedSegments(surface)
            diffUs = hostUptimeMicros() - diffStart
            segments = fresh
            changed = fresh.blocks(blocksY: gpu.blocksY)
        } else {
            let diffStart = hostUptimeMicros()
            changed = gpu.changedBlocks(surface)
            diffUs = hostUptimeMicros() - diffStart
        }
        if changed.isEmpty {
            finishRegionFrame(frameUs: frameUs, capUs: frame.capUs, motion: false, why: "quiet")
            return
        }

        if needsRegionRefresh {
            if linkBudgetActive {
                _ = progressiveRefresh(
                    buffer: frame.buffer,
                    surface: surface,
                    pts: frame.pts,
                    scPtsUs: frame.scPtsUs,
                    capUs: frame.capUs,
                    encStartUs: encStartUs
                )
            } else {
                let pts = nextPts(frame.pts).micros
                sendRegionRefresh(
                    surface: surface,
                    ptsMicros: pts,
                    capUs: frame.capUs,
                    scPtsUs: frame.scPtsUs,
                    encStartUs: encStartUs,
                    diffUs: diffUs,
                    started: started
                )
            }
            finishRegionFrame(frameUs: frameUs, capUs: frame.capUs, motion: false, why: "quiet")
            return
        }

        let canvas = regionCanvasSize()
        var copies: [RegionCopy] = []
        var detectInfo: RegionDetectInfo?
        if regionCopyActive, let fresh = segments, regionCount(changed) >= RegionCopyDetect.minBlocks {
            let detected = RegionCopyDetect.detect(
                surface: surface,
                segments: fresh,
                gpu: gpu,
                planner: planner,
                canvasW: canvas.width,
                canvasH: canvas.height,
                previous: lastShift
            )
            guard !detected.applyFailed else {
                // The reference did not move, so its residual is not this frame's either.
                lastShift = nil
                requestRegionRefresh()
                finishRegionFrame(frameUs: frameUs, capUs: frame.capUs, motion: false, why: "quiet")
                return
            }
            segments = detected.segments
            changed = detected.changed
            copies = detected.copies
            lastShift = detected.shift.map { RegionCopyDetect.Previous(shift: $0, ratio: detected.ratio) }
            detectInfo = RegionDetectInfo(
                copies: detected.copies.count,
                copyPixels: detected.copies.reduce(0) { $0 + $1.pixelCount },
                shift: detected.shift,
                detectUs: detected.detectUs,
                verifies: detected.verifies,
                segments: detected.segments.count
            )
        }

        let split = planner.observe(changed, nowUs: Int64(encStartUs))
        if changed.isEmpty {
            // The copy explained every changed pixel: one REGION with copies and nothing else.
            if !copies.isEmpty {
                let pts = nextPts(frame.pts).micros
                appendRegionSet(
                    ptsMicros: pts,
                    flags: 0x02,
                    copies: copies,
                    rects: [],
                    chunks: [],
                    rawBytes: 0,
                    compBytes: 0,
                    blocksL: 0,
                    blocksV: 0,
                    blocksS: 0,
                    diffUs: diffUs,
                    packUs: 0,
                    compUs: 0,
                    capUs: frame.capUs,
                    scPtsUs: frame.scPtsUs,
                    encStartUs: encStartUs,
                    started: started,
                    detect: detectInfo
                )
            }
            flushReadySets()
            finishRegionFrame(
                frameUs: frameUs,
                capUs: frame.capUs,
                motion: !copies.isEmpty,
                why: copies.isEmpty ? "quiet" : "copy"
            )
            return
        }

        let rowRects = RegionCopyDetect.rects(
            segments: regionCopyActive ? segments : nil,
            split: split,
            canvasW: canvas.width,
            canvasH: canvas.height
        )
        let hotRects = rowRects.hot
        let coldRects = rowRects.cold
        let stickyRects = rowRects.sticky
        let packedRects = hotRects + coldRects

        let packStart = hostUptimeMicros()
        let raw = gpu.packAndCommit(surface, rects: packedRects, alsoCommit: stickyRects)
        let packUs = hostUptimeMicros() - packStart

        var rectGroups: [[PixelRect]] = []
        if !hotRects.isEmpty { rectGroups.append(hotRects) }
        if !coldRects.isEmpty { rectGroups.append(coldRects) }
        var groups: [RegionGroup] = []
        var compUs: UInt64 = 0
        if !rectGroups.isEmpty {
            let compStart = hostUptimeMicros()
            guard let compressed = compressRegionGroups(rectGroups, raw: raw) else {
                requestRegionRefresh()
                finishRegionFrame(frameUs: frameUs, capUs: frame.capUs, motion: false, why: "quiet")
                return
            }
            compUs = hostUptimeMicros() - compStart
            groups = compressed
        }
        var groupIndex = 0
        var hotGroup: RegionGroup?
        var coldGroup: RegionGroup?
        if !hotRects.isEmpty {
            hotGroup = groups[groupIndex]
            groupIndex += 1
        }
        if !coldRects.isEmpty { coldGroup = groups[groupIndex] }

        var decision = planner.decide(
            sticky: split.sticky,
            hotNew: split.hotNew,
            hotNewBytes: hotGroup?.compBytes ?? 0,
            cold: split.cold,
            coldBytes: coldGroup?.compBytes ?? 0
        )
        // One capture, one path, copies included (spec 04 §5.4, spec 01 §4.4): when any of this
        // capture goes video, no REGION goes out, so the copied blocks join the video too. Their
        // reference already holds the current content, which is what the video shows.
        var copiesToVideo = false
        if !copies.isEmpty, !decision.video.isEmpty {
            decision.video.formUnion(copyDestinationBlocks(copies))
            copies = []
            copiesToVideo = true
        }
        let regionPts = nextPts(frame.pts).micros
        let flags: UInt8 = copies.isEmpty ? 0 : 0x02
        var queued = false

        if !decision.lossless.isEmpty {
            var firstHot: Int?
            split.hotNew.forEachSetIndex { if firstHot == nil { firstHot = $0 } }
            let includeHot = firstHot.map { decision.lossless.contains(index: $0) } ?? false
            var rects: [PixelRect] = []
            var chunks: [RegionChunk] = []
            var rawBytes = 0
            var compBytes = 0
            if includeHot, let hotGroup {
                rects += hotGroup.rects
                chunks += hotGroup.chunks
                rawBytes += hotGroup.rawBytes
                compBytes += hotGroup.compBytes
            }
            if let coldGroup {
                rects += coldGroup.rects
                chunks += coldGroup.chunks
                rawBytes += coldGroup.rawBytes
                compBytes += coldGroup.compBytes
            }
            if linkBudgetActive, let bucket = regionBucket, !rects.isEmpty,
               !bucket.canAfford(compBytes) || compBytes > LinkBudget.maxMessageWifi {
                // Lossless must never cause a backlog: overflow the whole capture to video.
                decision.video.formUnion(decision.lossless)
                decision.lossless = regionEmptyMask()
                overflowCount += 1
                overflowBytes += compBytes
                rects = []
                // Spec 04 §5.4: no REGION goes out, so the copied blocks join the video too.
                if !copies.isEmpty {
                    decision.video.formUnion(copyDestinationBlocks(copies))
                    copies = []
                    copiesToVideo = true
                }
            }
            if !rects.isEmpty {
                appendRegionSet(
                    ptsMicros: regionPts,
                    flags: flags,
                    copies: copies,
                    rects: rects,
                    chunks: chunks,
                    rawBytes: rawBytes,
                    compBytes: compBytes,
                    blocksL: regionCount(decision.lossless),
                    blocksV: regionCount(decision.video),
                    blocksS: 0,
                    diffUs: diffUs,
                    packUs: packUs,
                    compUs: compUs,
                    capUs: frame.capUs,
                    scPtsUs: frame.scPtsUs,
                    encStartUs: encStartUs,
                    started: started,
                    detect: detectInfo
                )
                queued = true
                if linkBudgetActive { regionBucket?.spend(compBytes) }
            }
        }
        if !queued, !copies.isEmpty {
            // The lossless set went to video, but the copy has already moved the reference: it must
            // reach the tablet or the two pictures drift apart.
            appendRegionSet(
                ptsMicros: regionPts,
                flags: flags,
                copies: copies,
                rects: [],
                chunks: [],
                rawBytes: 0,
                compBytes: 0,
                blocksL: 0,
                blocksV: regionCount(decision.video),
                blocksS: 0,
                diffUs: diffUs,
                packUs: packUs,
                compUs: compUs,
                capUs: frame.capUs,
                scPtsUs: frame.scPtsUs,
                encStartUs: encStartUs,
                started: started,
                detect: detectInfo
            )
        }

        var videoSubmitted = false
        if !decision.video.isEmpty {
            videoSubmitted = handleScaledFrame(
                frame.buffer,
                pts: frame.pts,
                scPtsUs: frame.scPtsUs,
                capUs: frame.capUs,
                dirty: frame.dirty,
                unknownDirty: frame.unknownDirty,
                rung: regionVideoRung,
                cls: 0,
                explicitDirty: decision.video,
                explicitPts: regionPts + 1
            )
            if !videoSubmitted { gpu.invalidate(blocks: decision.video) }
        }
        if copiesToVideo, !videoSubmitted {
            // The copy moved the reference and neither it nor the video reached the tablet:
            // invalidate() above makes the next capture re-send those blocks.
            lastShift = nil
        }
        let videoOwned: BlockMask
        if videoSubmitted {
            videoOwned = decision.video
        } else if regionCopyActive, !decision.video.isEmpty {
            // The tablet has neither the pixels nor the video for these blocks, so its still is
            // stale there: keep them video-owned (sticky) until a settle REGION re-sends them whole,
            // or a copy would read a stale source (§4.5).
            videoOwned = decision.video
        } else {
            videoOwned = regionEmptyMask()
        }
        planner.commit(lossless: decision.lossless, video: videoOwned)
        flushReadySets()
        let motion = regionMotion(
            split: split,
            decision: decision,
            changed: changed,
            copied: (detectInfo?.copies ?? 0) > 0
        )
        finishRegionFrame(frameUs: frameUs, capUs: frame.capUs, motion: motion.motion, why: motion.why)
    }

    /// Motion for the rate governor (spec 03 §4): hot or sticky blocks, classified video, a
    /// large change, or a COPY. Typing, caret blink and small UI changes are not motion.
    private func regionMotion(
        split: (sticky: BlockMask, hotNew: BlockMask, cold: BlockMask),
        decision: (lossless: BlockMask, video: BlockMask),
        changed: BlockMask,
        copied: Bool
    ) -> (motion: Bool, why: String) {
        RateGovernor.isMotion(
            hotNew: regionCount(split.hotNew),
            sticky: regionCount(split.sticky),
            video: regionCount(decision.video),
            changed: regionCount(changed),
            copied: copied,
            motionBlocks: rateGovernor?.config.motionBlocks ?? Int.max
        )
    }

    private func finishRegionFrame(frameUs: Int64, capUs: UInt64, motion: Bool, why: String) {
        lastRegionProcessedCapUs = capUs
        guard let governor = rateGovernor,
              let changed = governor.didProcess(frameUs: frameUs, motion: motion) else { return }
        guard let telemetry, telemetry.isActive else { return }
        let reason = changed == .slow ? why : "quiet"
        telemetry.emitLine("{\"t\":\"rate\",\"tsUs\":\(hostUptimeMicros()),\"mode\":\"\(changed.rawValue)\",\"why\":\"\(reason)\",\"decimated\":\(decimatedFrames)}")
    }

    /// Defers this capture to `deadlineUs`, which falls past the next capture's arrival: a steady
    /// stream drops it, and only the last change before the screen goes quiet is processed late.
    private func deferRegionFrame(_ frame: LatestFrame, frameUs: Int64, deadlineUs: Int64) {
        decimatedFrames += 1
        deferredRegionFrame = (frame, frameUs)
        let delayUs = max(0, deadlineUs - Int64(hostUptimeMicros()))
        let timer = deferredRegionTimer ?? DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .microseconds(Int(delayUs)))
        if deferredRegionTimer == nil {
            let generation = pipelineGeneration
            timer.setEventHandler { [weak self] in
                guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
                self.fireDeferredRegionFrame()
            }
            timer.resume()
            deferredRegionTimer = timer
        }
    }

    private func cancelDeferredRegionFrame() {
        deferredRegionFrame = nil
        deferredRegionTimer?.cancel()
        deferredRegionTimer = nil
    }

    private func fireDeferredRegionFrame() {
        guard let pending = deferredRegionFrame else { return }
        deferredRegionFrame = nil
        guard pending.frame.capUs > lastRegionProcessedCapUs else { return }
        processRegionFrame(pending.frame, frameUs: pending.frameUs)
    }

    /// Every block a copy's destination touches.
    private func copyDestinationBlocks(_ copies: [RegionCopy]) -> BlockMask {
        var mask = regionEmptyMask()
        let block = RegionWire.blockSize
        for copy in copies where copy.w > 0 && copy.h > 0 {
            let c0 = copy.dx / block, c1 = min(mask.cols - 1, (copy.dx + copy.w - 1) / block)
            let r0 = copy.dy / block, r1 = min(mask.rows - 1, (copy.dy + copy.h - 1) / block)
            guard c0 <= c1, r0 <= r1 else { continue }
            for row in r0...r1 {
                for col in c0...c1 { mask.set(index: row * mask.cols + col) }
            }
        }
        return mask
    }

    private func startRegionSettleTimer() {
        stopRegionSettleTimer()
        guard regionsActive, !stopped else { return }
        let generation = pipelineGeneration
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .milliseconds(25), repeating: .milliseconds(25), leeway: .milliseconds(5))
        timer.setEventHandler { [weak self] in
            guard let self, !self.stopped, self.pipelineGeneration == generation else { return }
            self.regionSettleTick()
        }
        timer.resume()
        regionSettleTimer = timer
    }

    private func stopRegionSettleTimer() {
        regionSettleTimer?.cancel()
        regionSettleTimer = nil
    }

    private func regionSettleTick() {
        guard !stopped, regionsActive, let gpu = regionGPU, let planner = regionPlanner,
              let buffer = lastBuffer, let surface = regionSurface(buffer) else { return }
        let started = CACurrentMediaTime()
        let nowUs = Int64(hostUptimeMicros())
        if needsRegionRefresh {
            guard CACurrentMediaTime() - regionRefreshRequestedAt >= 0.05 else { return }
            if linkBudgetActive {
                _ = progressiveRefresh(
                    buffer: buffer,
                    surface: surface,
                    pts: CMTime(value: nowUs, timescale: 1_000_000),
                    scPtsUs: lastScPtsUs,
                    capUs: lastCapUs,
                    encStartUs: hostUptimeMicros()
                )
                return
            }
            let pts = nextPts(CMTime(value: nowUs, timescale: 1_000_000)).micros
            sendRegionRefresh(
                surface: surface,
                ptsMicros: pts,
                capUs: lastCapUs,
                scPtsUs: lastScPtsUs,
                encStartUs: hostUptimeMicros(),
                diffUs: 0,
                started: started
            )
            return
        }
        if tabletBehind(.region) || pendingSets.count >= 3 { return }
        let due = planner.settleDue(nowUs: nowUs)
        guard !due.isEmpty else { return }
        if linkBudgetActive, let bucket = regionBucket,
           bucket.tokens < Double(LinkBudget.settleReserve + LinkBudget.minSettleBytes) {
            return
        }
        var dueIndices: [Int] = []
        due.forEachSetIndex { dueIndices.append($0) }
        let n: Int
        if !linkBudgetEnabled {
            n = dueIndices.count
        } else if linkBudgetActive, let bucket = regionBucket {
            n = LinkBudget.settleCount(
                tokens: bucket.tokens,
                reserve: LinkBudget.settleReserve,
                estBytesPerBlock: regionEstBytesPerBlock,
                transport: .wifi
            )
        } else {
            n = LinkBudget.settleCount(
                tokens: 0,
                reserve: 0,
                estBytesPerBlock: regionEstBytesPerBlock,
                transport: .usb
            )
        }
        var picked = LinkBudget.settlePick(dueIndices, n)
        guard !picked.isEmpty else { return }
        var pickedMask = regionMask(indices: picked)
        var rects = pickedMask.mergedRects().map { PixelRect($0) }
        let packStart = hostUptimeMicros()
        let raw = gpu.packAndCommit(surface, rects: rects, alsoCommit: [])
        var packUs = hostUptimeMicros() - packStart
        let compStart = hostUptimeMicros()
        guard var group = compressRegionGroups([rects], raw: raw)?.first else {
            requestRegionRefresh()
            return
        }
        var compUs = hostUptimeMicros() - compStart
        if linkBudgetActive, group.compBytes > LinkBudget.maxMessageWifi, picked.count > 1 {
            picked = Array(picked.prefix(max(1, picked.count / 2)))
            pickedMask = regionMask(indices: picked)
            rects = pickedMask.mergedRects().map { PixelRect($0) }
            let repackStart = hostUptimeMicros()
            let repackedRaw = gpu.packAndCommit(surface, rects: rects, alsoCommit: [])
            packUs += hostUptimeMicros() - repackStart
            let recompStart = hostUptimeMicros()
            guard let smaller = compressRegionGroups([rects], raw: repackedRaw)?.first else {
                requestRegionRefresh()
                return
            }
            compUs += hostUptimeMicros() - recompStart
            group = smaller
        }
        let pts = nextPts(CMTime(value: Int64(hostUptimeMicros()), timescale: 1_000_000)).micros
        appendRegionSet(
            ptsMicros: pts,
            flags: 0,
            rects: rects,
            chunks: group.chunks,
            rawBytes: group.rawBytes,
            compBytes: group.compBytes,
            blocksL: picked.count,
            blocksV: 0,
            blocksS: picked.count,
            diffUs: 0,
            packUs: packUs,
            compUs: compUs,
            capUs: lastCapUs,
            scPtsUs: lastScPtsUs,
            encStartUs: hostUptimeMicros(),
            started: started,
            why: "settle"
        )
        if linkBudgetActive { regionBucket?.spend(group.compBytes) }
        settleBlocksSinceLine += picked.count
        updateRegionEstimate(compBytes: group.compBytes, blocks: picked.count)
        planner.commit(lossless: pickedMask, video: regionEmptyMask())
        flushReadySets()
    }

    private func flushRegion(_ set: PendingSet) {
        guard !stopped, let payload = set.tiles[0]?.data, let info = set.region else { return }
        let ptsMicros = set.ptsMicros
        let scPtsUs = set.scPtsUs
        let capUs = set.capUs
        let encStartUs = set.encStartUs
        let encDoneUs = encStartUs &+ info.packUs &+ info.compUs
        let sendCallback: ((UInt64, UInt64, Int) -> Void)?
        if let telemetry, telemetry.isActive {
            let bl = client.backlog()
            var copyFields = ""
            if info.copyDetected {
                let shift = info.shift.map { "[\($0.dx),\($0.dy)]" } ?? "null"
                copyFields = ",\"copies\":\(info.copies),\"copyPx\":\(info.copyPixels),\"shift\":\(shift),\"detectUs\":\(info.detectUs),\"verifies\":\(info.verifies),\"segs\":\(info.segments)"
            }
            telemetry.emitLine(
                "{\"t\":\"region\",\"pts\":\(ptsMicros),\"capUs\":\(capUs),\"rate\":\(info.rate),\"refresh\":\(info.refresh),\"rects\":\(info.rectCount),\"blocksL\":\(info.blocksL),\"blocksV\":\(info.blocksV),\"blocksS\":\(info.blocksS),\"rawBytes\":\(info.rawBytes),\"compBytes\":\(info.compBytes),\"diffUs\":\(info.diffUs),\"packUs\":\(info.packUs),\"compUs\":\(info.compUs),\"codec\":\"\(regionCodec.name)\",\"why\":\"\(info.why)\"\(copyFields)}"
            )
            sendCallback = { sendStartUs, sendDoneUs, wireBytes in
                telemetry.emitLine(
                    "{\"t\":\"sent\",\"pts\":\(ptsMicros),\"scPtsUs\":\(scPtsUs),\"capUs\":\(capUs),\"encStartUs\":\(encStartUs),\"cutDoneUs\":\(encStartUs),\"encDoneUs\":\(encDoneUs),\"sendStartUs\":\(sendStartUs),\"sendDoneUs\":\(sendDoneUs),\"bytes\":\(info.compBytes),\"wireBytes\":\(wireBytes),\"dirtyBytes\":0,\"mask\":1,\"key\":false,\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes),\"rep\":\"r\",\"scaleUs\":0}"
                )
            }
        } else {
            sendCallback = nil
        }
        client.send(type: Wire.region, payload: payload, countAsFrame: true, onSendComplete: sendCallback)
        regionBytesSinceLine += info.compBytes
        let sentAtUs = Int64(hostUptimeMicros())
        unackedSets.append(UnackedSet(
            pts: set.ptsMicros,
            sentAtUs: sentAtUs,
            kind: .region,
            unit: 1,
            cls: set.cls,
            bytes: info.compBytes,
            encodeUs: Int64(info.packUs &+ info.compUs),
            clean: false
        ))
        framesSent += 1
        bytesSent += info.compBytes
        encodeMsTotal += (CACurrentMediaTime() - set.started) * 1000
        encodeCount += 1
    }

    /// Submits one scaled frame on the ordered send queue and encodes it off the session queue.
    @discardableResult
    private func submitScaled(
        _ buffer: CVPixelBuffer,
        pts: CMTime,
        rung: Int,
        scPtsUs: UInt64,
        capUs: UInt64,
        keyframe: Bool,
        highQuality: Bool,
        dirtyBlocks: BlockMask?,
        keyReason: String?,
        cls: Int,
        prime: Bool,
        explicitPts: UInt64? = nil
    ) -> Bool {
        guard hybridPlan != nil, rung >= 0, rung < scalers.count, rung < scaledEncoders.count else { return false }
        let submitted: (cmTime: CMTime, micros: UInt64)
        if let explicitPts {
            submitted = (CMTime(value: Int64(explicitPts), timescale: 1_000_000), explicitPts)
            lastSubmittedPtsMicros = max(lastSubmittedPtsMicros, explicitPts)
        } else {
            submitted = nextPts(pts)
        }
        lastPTS = submitted.cmTime
        let now = CACurrentMediaTime()
        pendingSets.append(PendingSet(
            kind: .scaled(rung: rung),
            ptsMicros: submitted.micros,
            mask: 1,
            keyframe: keyframe,
            prime: prime,
            started: now,
            scPtsUs: scPtsUs,
            capUs: capUs,
            encStartUs: hostUptimeMicros(),
            cutDoneUs: 0,
            keyReason: keyReason,
            dirtyBlocks: dirtyBlocks,
            cls: cls
        ))
        scaledInFlight += 1
        lastScaledSubmitRung = rung
        lastScaledSubmitUs = Int64(hostUptimeMicros())
        lastFrameRep = .scaled(rung: rung)
        if !prime {
            lastNativeBuffer = nil
        }
        if keyframe {
            scaledNeedsKey = false
            markScaledKeyframe(at: now)
        }
        if !prime {
            deferredRep = .scaled(rung: rung)
        }
        stillSent = false
        idleRetries = 0
        frameSequence &+= 1
        scheduleIdleRefresh()
        deferredFramePending = false
        if nativeNeedsKey {
            // A native keyframe is still owed; keep the retry alive to send it.
            scheduleCongestionRetry()
        } else {
            cancelCongestionRetry()
        }
        let scaler = scalers[rung]
        let encoder = scaledEncoders[rung]
        let cancelFlag = encodeCancelFlag
        untiledEncodeQueue.async { [weak self] in
            guard !cancelFlag.cancelled else { return }
            let scaleStartUs = hostUptimeMicros()
            guard let scaled = scaler.scale(buffer) else {
                self?.queue.async { self?.handleScaledScaleFailure(ptsMicros: submitted.micros) }
                return
            }
            let scaleUs = hostUptimeMicros() - scaleStartUs
            self?.queue.async { self?.updateScaledSet(ptsMicros: submitted.micros, scaleUs: scaleUs) }
            encoder.encode(scaled, pts: submitted.cmTime, forceKeyframe: keyframe, highQuality: highQuality)
        }
        return true
    }

    private func primeScaled(_ buffer: CVPixelBuffer, pts: CMTime, scPtsUs: UInt64, capUs: UInt64) {
        guard hasNative || regionsActive, !scalers.isEmpty, !scaledEncoders.isEmpty else { return }
        submitScaled(
            buffer,
            pts: pts,
            rung: 0,
            scPtsUs: scPtsUs,
            capUs: capUs,
            keyframe: true,
            highQuality: false,
            dirtyBlocks: nil,
            keyReason: "prime",
            cls: 3,
            prime: true
        )
    }

    private func updateScaledSet(ptsMicros: UInt64, scaleUs: UInt64) {
        guard let index = pendingSets.firstIndex(where: { $0.isScaled && $0.ptsMicros == ptsMicros }) else { return }
        pendingSets[index].scaleUs = scaleUs
    }

    private func handleScaledScaleFailure(ptsMicros: UInt64) {
        guard !stopped else { return }
        if let index = pendingSets.firstIndex(where: { $0.isScaled && $0.ptsMicros == ptsMicros }) {
            if let dropped = pendingSets[index].dirtyBlocks {
                pendingDirtyBlocks?.formUnion(dropped)
            }
            let rung = pendingSets[index].scaledRung
            adjustInFlight(pendingSets[index].kind, delta: -1)
            pendingSets.remove(at: index)
            scaledNeedsKey = true
            scaledKeyReason = "scaleFailed"
            if let rung {
                deferScaled(rung: rung)
            } else {
                deferredFramePending = true
                scheduleCongestionRetry()
            }
        } else {
            adjustInFlight(.scaled(rung: 0), delta: -1)
            scaledNeedsKey = true
            scaledKeyReason = "scaleFailed"
            if lastBuffer != nil {
                deferredFramePending = true
                scheduleCongestionRetry()
            }
        }
        logMessage("scaled frame \(ptsMicros) could not be scaled")
    }

    private func deferScaled(rung: Int) {
        deferredFramePending = true
        deferredRep = .scaled(rung: rung)
        scheduleCongestionRetry()
    }

    /// Age of the oldest unacked set; 0 when none.
    private func oldestUnackedAgeUs() -> Int64 {
        guard let first = unackedSets.first else { return 0 }
        return max(0, Int64(hostUptimeMicros()) - first.sentAtUs)
    }

    private func skipScaled(reason: String, backlog: (frames: Int, bytes: Int), encStartUs: UInt64, rung: Int) {
        skippedFrames += 1
        if regionsActive, RungGovernor.skipFeeds(reason: reason, oldestUnackedAgeUs: oldestUnackedAgeUs()) {
            rungGovernor?.onSkip(nowUs: Int64(encStartUs))
        }
        deferScaled(rung: rung)
        guard let telemetry, telemetry.isActive else { return }
        telemetry.emitLine(
            "{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"\(reason)\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(pendingSets.count)}"
        )
    }

    private func scaledKeyframe(now: Double, rung: Int) -> (needed: Bool, reason: String?) {
        if scaledNeedsKey {
            return (true, scaledKeyReason)
        }
        if rung != lastScaledSubmitRung {
            return (true, lastScaledSubmitRung < 0 ? "initial" : "rung")
        }
        if now - scaledLastKeyAt > Self.scaledKeyframeInterval {
            return (true, "periodic")
        }
        return (false, nil)
    }

    private func markScaledKeyframe(at time: Double) {
        scaledLastKeyAt = time
    }

    private func adjustInFlight(_ kind: PendingSet.Kind, delta: Int) {
        switch kind {
        case .native:
            untiledInFlight = max(0, untiledInFlight + delta)
        case .scaled:
            scaledInFlight = max(0, scaledInFlight + delta)
        case .tiles, .region:
            break
        }
    }

    private func flushScaled(_ set: PendingSet, rung: Int) {
        guard !stopped, let plan = hybridPlan, plan.rungs.indices.contains(rung) else { return }
        adjustInFlight(set.kind, delta: -1)
        guard let tile = set.tiles[0] else { return }
        let rungInfo = plan.rungs[rung]
        var payload = Data(capacity: tile.data.count + 14)
        var pts = set.ptsMicros.bigEndian
        withUnsafeBytes(of: &pts) { payload.append(contentsOf: $0) }
        var flags: UInt8 = tile.keyframe ? 0x01 : 0x00
        if set.prime { flags |= 0x02 }
        payload.append(flags)
        payload.append(UInt8(rung))
        var width = UInt16(rungInfo.widthPx).bigEndian
        withUnsafeBytes(of: &width) { payload.append(contentsOf: $0) }
        var height = UInt16(rungInfo.heightPx).bigEndian
        withUnsafeBytes(of: &height) { payload.append(contentsOf: $0) }
        payload.append(tile.data)
        var dirtyPayload: Data?
        if regionsActive, let dirtyBlocks = set.dirtyBlocks, !dirtyBlocks.isEmpty {
            // The video frame's V blocks leave the region layer: DIRTY clears them on the tablet.
            let rects = dirtyBlocks.mergedRects()
            if !rects.isEmpty {
                dirtyPayload = StillTracker.dirtyPayload(ptsMicros: set.ptsMicros, rects: rects)
            }
        } else if !set.prime,
           hello.supportsPngStills,
           let tracker = stillTracker,
           let dirtyBlocks = set.dirtyBlocks,
           let rects = tracker.consumeDirtyForSend(dirtyBlocks),
           !rects.isEmpty {
            dirtyPayload = StillTracker.dirtyPayload(ptsMicros: set.ptsMicros, rects: rects)
        }
        let encDoneUs = hostUptimeMicros()
        let dirtyBytes = dirtyPayload?.count ?? 0
        let encodeUs = Int64(max(0, (CACurrentMediaTime() - set.started) * 1_000_000))
        let sendCallback: ((UInt64, UInt64, Int) -> Void)?
        if let telemetry, telemetry.isActive {
            let bl = client.backlog()
            let ptsMicros = set.ptsMicros
            let scPtsUs = set.scPtsUs
            let capUs = set.capUs
            let encStartUs = set.encStartUs
            let frameBytes = tile.data.count
            let key = tile.keyframe
            let scaleUs = set.scaleUs
            if key || set.keyReason != nil {
                let reason = set.keyReason ?? "scaled"
                telemetry.emitLine("{\"t\":\"keyframe\",\"tsUs\":\(encDoneUs),\"pts\":\(ptsMicros),\"reason\":\"\(reason)\",\"bytes\":\(frameBytes)}")
            }
            sendCallback = { sendStartUs, sendDoneUs, wireBytes in
                telemetry.emitLine(
                    "{\"t\":\"sent\",\"pts\":\(ptsMicros),\"scPtsUs\":\(scPtsUs),\"capUs\":\(capUs),\"encStartUs\":\(encStartUs),\"cutDoneUs\":\(encStartUs),\"encDoneUs\":\(encDoneUs),\"sendStartUs\":\(sendStartUs),\"sendDoneUs\":\(sendDoneUs),\"bytes\":\(frameBytes),\"wireBytes\":\(wireBytes),\"dirtyBytes\":\(dirtyBytes),\"mask\":1,\"key\":\(key),\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes),\"rep\":\"s\(rung)\",\"scaleUs\":\(scaleUs)}"
                )
            }
        } else {
            sendCallback = nil
        }
        client.sendFrame(payload, type: Wire.scaledFrame, dirty: dirtyPayload, onSendComplete: sendCallback)
        recordVideoSent(tile.data.count + dirtyBytes)
        tabletScaledRung = rung
        if tile.keyframe { markScaledKeyframe(at: CACurrentMediaTime()) }
        policy?.onEncoded(rep: .scaled, unit: rung, encodeUs: encodeUs, bytes: Int64(tile.data.count))
        if !set.prime {
            let sentAtUs = Int64(hostUptimeMicros())
            unackedSets.append(UnackedSet(
                pts: set.ptsMicros,
                sentAtUs: sentAtUs,
                kind: set.kind,
                unit: rung,
                cls: set.cls,
                bytes: tile.data.count,
                encodeUs: encodeUs,
                clean: cleanSample(rep: .scaled, keyframe: tile.keyframe, sentAtUs: sentAtUs)
            ))
        }
        hasSentVideoFrame = true
        framesSent += 1
        bytesSent += tile.data.count + dirtyBytes
        encodeMsTotal += (CACurrentMediaTime() - set.started) * 1000
        encodeCount += 1
    }

    private func sendConfig() {
        // A CONFIG starts a new still space, so no still encoded against the old one may follow it.
        clearStillQueue()
        var config: [String: Any] = [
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
        if let plan = hybridPlan {
            config["hybrid"] = hybridConfigObject(plan)
        }
        if regionsActive {
            config["tilesX"] = 1
            config["tilesY"] = 1
            var regions: [String: Any] = ["codec": regionCodec.name]
            if regionCopyActive { regions["copy"] = true }
            config["regions"] = regions
        }
        if frontPresented {
            config["present"] = "front"
        }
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

    private func handleFrame(
        _ buffer: CVPixelBuffer,
        pts: CMTime,
        scPtsUs: UInt64,
        capUs: UInt64,
        dirty: [CGRect],
        unknownDirty: Bool,
        cls: Int
    ) {
        guard !stopped, let encoder else { return }
        let now = CACurrentMediaTime()
        let encStartUs = hostUptimeMicros()
        recordDirtyBlocks(dirty, unknown: unknownDirty, now: now)
        lastBuffer = buffer
        lastPTS = pts
        lastCapUs = capUs
        lastScPtsUs = scPtsUs
        if deferredFramePending {
            policy?.onSkip(now: Int64(encStartUs))
        }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > backlogLimitBytes || untiledInFlight >= 2 {
            skippedFrames += 1
            if let telemetry, telemetry.isActive {
                let reason = untiledInFlight >= 2 ? "inFlight" : "backlog"
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"\(reason)\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(untiledInFlight)}")
            }
            deferredFramePending = true
            deferredRep = .native
            scheduleCongestionRetry()
            return
        }
        if tabletBehind(.native) {
            skippedFrames += 1
            if let telemetry, telemetry.isActive {
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"tabletBehind\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(unackedSets.count)}")
            }
            deferredFramePending = true
            deferredRep = .native
            scheduleCongestionRetry()
            return
        }
        cancelCongestionRetry()
        deferredFramePending = false
        let force = nativeNeedsKey
        let reason = force ? nativeKeyReason : nil
        nativeNeedsKey = false
        let submitted = nextPts(pts)
        lastPTS = submitted.cmTime
        let dirtyForFrame = takePendingDirtyBlocks()
        pendingSets.append(PendingSet(
            kind: .native,
            ptsMicros: submitted.micros,
            mask: 1,
            keyframe: force,
            started: now,
            scPtsUs: scPtsUs,
            capUs: capUs,
            encStartUs: encStartUs,
            cutDoneUs: 0,
            keyReason: reason,
            dirtyBlocks: dirtyForFrame,
            cls: cls
        ))
        untiledInFlight += 1
        lastFrameRep = .native
        deferredRep = .native

        stillSent = false
        idleRetries = 0
        frameSequence &+= 1
        scheduleIdleRefresh()

        if force { lastNativeKeyAt = now }
        let cancelFlag = encodeCancelFlag
        untiledEncodeQueue.async {
            guard !cancelFlag.cancelled else { return }
            encoder.encode(buffer, pts: submitted.cmTime, forceKeyframe: force)
        }
    }

    private func handleTiledFrame(
        _ buffer: CVPixelBuffer,
        pts: CMTime,
        scPtsUs: UInt64,
        capUs: UInt64,
        dirty: [CGRect],
        unknownDirty: Bool,
        cls: Int
    ) {
        guard !stopped, let cutter else { return }
        let now = CACurrentMediaTime()
        let encStartUs = hostUptimeMicros()
        let dirtyMask = cutter.mask(forDirtyRects: unknownDirty ? [] : dirty)
        lastBuffer = buffer
        lastPTS = pts
        lastCapUs = capUs
        lastScPtsUs = scPtsUs
        if deferredFramePending {
            policy?.onSkip(now: Int64(encStartUs))
        }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > backlogLimitBytes {
            recordDirtyBlocks(dirty, unknown: unknownDirty, now: now)
            skippedFrames += 1
            if let telemetry, telemetry.isActive {
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"backlog\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(pendingSets.count)}")
            }
            pendingDirtyMask |= dirtyMask
            deferredFramePending = true
            deferredRep = .tiles
            scheduleCongestionRetry()
            return
        }
        dropStalledSets()
        if tabletBehind(.tiles) {
            recordDirtyBlocks(dirty, unknown: unknownDirty, now: now)
            skippedFrames += 1
            if let telemetry, telemetry.isActive {
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"tabletBehind\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(unackedSets.count)}")
            }
            pendingDirtyMask |= dirtyMask
            deferredFramePending = true
            deferredRep = .tiles
            scheduleCongestionRetry()
            return
        }
        if pendingSets.count >= 2 {
            recordDirtyBlocks(dirty, unknown: unknownDirty, now: now)
            skippedFrames += 1
            if let telemetry, telemetry.isActive {
                telemetry.emitLine("{\"t\":\"skip\",\"tsUs\":\(encStartUs),\"reason\":\"pendingSets\",\"count\":1,\"blFrames\":\(backlog.frames),\"blBytes\":\(backlog.bytes),\"pendingSets\":\(pendingSets.count)}")
            }
            pendingDirtyMask |= dirtyMask
            deferredFramePending = true
            deferredRep = .tiles
            scheduleCongestionRetry()
            return
        }
        cancelCongestionRetry()
        let force = nativeNeedsKey
        var reason: String? = force ? nativeKeyReason : nil
        var refreshMask: UInt8 = 0
        if !force, let tile = staleTile(now: now, count: cutter.tileCount) {
            refreshMask = 1 << tile
            reason = "periodic"
        }
        let staleMask = hybridPlan != nil ? tileStaleMask : 0
        let requiredMask = force ? cutter.fullMask : (pendingDirtyMask | refreshMask | staleMask)
        let candidateMask = force ? cutter.fullMask : (dirtyMask | requiredMask)
        guard let cutResult = cutter.cut(buffer, mask: candidateMask, previous: lastNativeBuffer, requiredMask: requiredMask) else {
            recordDirtyBlocks(dirty, unknown: unknownDirty, now: now)
            nativeNeedsKey = true
            nativeKeyReason = "cutFailed"
            pendingDirtyMask |= candidateMask
            deferredFramePending = true
            deferredRep = .tiles
            scheduleCongestionRetry()
            return
        }
        let cutDoneUs = hostUptimeMicros()
        let mask = cutResult.mask
        if mask == 0 {
            return
        }
        if mask == cutter.fullMask {
            recordDirtyBlocks(dirty, unknown: unknownDirty, now: now)
        } else {
            let changedRects = (0..<cutter.tileCount)
                .filter { mask & (1 << $0) != 0 }
                .map { cutter.rect(forTile: $0) }
            if unknownDirty || dirty.isEmpty {
                recordDirtyBlocks(changedRects, unknown: false, now: now)
            } else {
                var clipped: [CGRect] = []
                for d in dirty {
                    for tileRect in changedRects {
                        let inter = d.intersection(tileRect)
                        if !inter.isNull && !inter.isEmpty {
                            clipped.append(inter)
                        }
                    }
                }
                recordDirtyBlocks(clipped.isEmpty ? changedRects : clipped, unknown: false, now: now)
            }
        }
        var keyMask = refreshMask
        if hybridPlan != nil {
            ensureTileKeyframeTimes(count: cutter.tileCount)
            for index in 0..<cutter.tileCount where mask & (1 << index) != 0 {
                if force || now - tileKeyframeAt[index] > Self.tileRefreshInterval {
                    keyMask |= 1 << index
                }
            }
        }
        let submitted = nextPts(pts)
        lastPTS = submitted.cmTime
        stillSent = false
        idleRetries = 0
        frameSequence &+= 1
        scheduleIdleRefresh()
        let dirtyForSet = (pendingDirtyBlocks?.isEmpty == false) ? pendingDirtyBlocks : nil
        guard encodeTiles(buffer, pts: submitted.cmTime, ptsMicros: submitted.micros, keyframe: force, keyMask: keyMask, highQuality: false, mask: mask, dirtyBlocks: dirtyForSet, scPtsUs: scPtsUs, capUs: capUs, encStartUs: encStartUs, keyReason: reason, cls: cls, precut: (cutResult.copies, cutDoneUs)) else {
            nativeNeedsKey = true
            nativeKeyReason = "cutFailed"
            pendingDirtyMask |= mask
            deferredFramePending = true
            deferredRep = .tiles
            scheduleCongestionRetry()
            return
        }
        lastNativeBuffer = buffer
        if dirtyForSet != nil {
            pendingDirtyBlocks = stillTracker?.emptyMask()
        }
        nativeNeedsKey = false
        deferredFramePending = false
        pendingDirtyMask = 0
        lastFrameRep = .tiles
        deferredRep = .tiles
        if hybridPlan != nil {
            tileStaleMask = 0
        }
        if force {
            markFullKeyframe(at: now)
        } else {
            if hybridPlan != nil, keyMask != 0 {
                ensureTileKeyframeTimes(count: cutter.tileCount)
                for index in 0..<cutter.tileCount where keyMask & (1 << index) != 0 {
                    tileKeyframeAt[index] = now
                }
            }
            if refreshMask != 0 {
                tileKeyframeAt[refreshMask.trailingZeroBitCount] = now
                lastTileRefreshAt = now
            }
        }
    }

    private func ensureTileKeyframeTimes(count: Int) {
        if tileKeyframeAt.count != count {
            tileKeyframeAt = Array(repeating: lastFullSetAt, count: count)
        }
    }

    private func tabletBehind(_ kind: PendingSet.Kind) -> Bool {
        guard acksSeen else { return false }
        let nowUs = Int64(hostUptimeMicros())
        while let first = unackedSets.first, nowUs - first.sentAtUs > Self.unackedTimeoutUs {
            unackedSets.removeFirst()
        }
        return unackedSets.count >= (kind == .tiles ? Self.maxUnackedTiles : Self.maxUnackedSingle)
    }

    /// The tablet showed the set with [pts] (and so everything sent before it).
    private func recordAck(_ pts: UInt64, stats: AckStats?) {
        acksSeen = true
        if hybridPlan != nil, let policy, let stats,
           let entry = unackedSets.first(where: { $0.pts == pts }) {
            let nowUs = Int64(hostUptimeMicros())
            let rep: Rep = entry.kind == .tiles || entry.kind == .native ? .native : .scaled
            policy.onAck(
                now: nowUs,
                rep: rep,
                unit: entry.unit,
                cls: entry.cls,
                tabletUs: Int64(stats.tabletUs),
                turnaroundUs: max(0, nowUs - entry.sentAtUs),
                bytes: Int64(entry.bytes),
                clean: entry.clean,
                decodeUs: Int64(stats.decodeUs)
            )
        }
        unackedSets.removeAll { $0.pts <= pts }
        if deferredFramePending, !nativeNeedsKey, retryTimer != nil, !tabletBehind(deferredRep) {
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
        keyReason: String?,
        cls: Int = 3,
        precut: (copies: [(index: Int, buffer: CVPixelBuffer)], cutDoneUs: UInt64)? = nil
    ) -> Bool {
        guard let cutter, tileEncoders.count == cutter.tileCount,
              tileEncodeQueues.count == cutter.tileCount else { return false }
        let copies: [(index: Int, buffer: CVPixelBuffer)]
        let cutDoneUs: UInt64
        if let precut {
            copies = precut.copies
            cutDoneUs = precut.cutDoneUs
        } else {
            guard let cutResult = cutter.cut(buffer, mask: mask),
                  cutResult.copies.count == mask.nonzeroBitCount else {
                return false
            }
            copies = cutResult.copies
            cutDoneUs = hostUptimeMicros()
        }
        guard copies.count == mask.nonzeroBitCount else { return false }
        pendingSets.append(PendingSet(kind: .tiles, ptsMicros: ptsMicros, mask: mask, keyframe: keyframe, started: CACurrentMediaTime(), scPtsUs: scPtsUs, capUs: capUs, encStartUs: encStartUs, cutDoneUs: cutDoneUs, keyReason: keyReason, dirtyBlocks: dirtyBlocks, cls: cls))
        if keyframe { lastNativeKeyAt = CACurrentMediaTime() }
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
            switch first.kind {
            case .tiles:
                flushSet(first)
            case .scaled(let rung):
                flushScaled(first, rung: rung)
            case .native:
                flushNative(first)
            case .region:
                flushRegion(first)
            }
        }
    }

    private func handleTileDrop(tile: Int, ptsMicros: UInt64) {
        guard !stopped else { return }
        guard let index = pendingSets.firstIndex(where: { $0.ptsMicros == ptsMicros }) else { return }
        discardSetsFrom(index, reason: "tile \(tile) dropped by encoder")
    }

    private func handleUntiledDrop(ptsMicros: UInt64) {
        guard !stopped else { return }
        guard let index = pendingSets.firstIndex(where: { $0.kind == .native && $0.ptsMicros == ptsMicros }) else {
            nativeNeedsKey = true
            nativeKeyReason = "drop"
            if lastBuffer != nil {
                deferredFramePending = true
                deferredRep = .native
                scheduleCongestionRetry()
            }
            return
        }
        discardSetsFrom(index, reason: "untiledEncoderDrop")
    }

    private func discardSetsFrom(_ startIndex: Int, reason: String) {
        guard startIndex < pendingSets.count else { return }
        var endIndex = startIndex + 1
        while endIndex < pendingSets.count, !pendingSets[endIndex].keyframe {
            endIndex += 1
        }
        var droppedNative = false
        var droppedScaled = false
        var droppedCopies = false
        for set in pendingSets[startIndex..<endIndex] {
            if let dropped = set.dirtyBlocks {
                pendingDirtyBlocks?.formUnion(dropped)
            }
            adjustInFlight(set.kind, delta: -1)
            switch set.kind {
            case .scaled: droppedScaled = true
            case .tiles, .native, .region:
                droppedNative = true
                if (set.region?.copies ?? 0) > 0 { droppedCopies = true }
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
        if droppedNative {
            nativeNeedsKey = true
            nativeKeyReason = "drop"
            lastNativeBuffer = nil
        }
        if droppedScaled {
            scaledNeedsKey = true
            scaledKeyReason = "drop"
        }
        if droppedCopies {
            // A dropped REGION with copies means the reference moved and the tablet did not.
            requestRegionRefresh()
        }
        logMessage("dropped \(droppedCount) set(s) (\(reason))")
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
        let hybridFields = hybridPlan != nil ? ",\"rep\":\"n\",\"scaleUs\":0" : ""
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
                    "{\"t\":\"sent\",\"pts\":\(ptsMicros),\"scPtsUs\":\(scPtsUs),\"capUs\":\(capUs),\"encStartUs\":\(encStartUs),\"cutDoneUs\":\(cutDoneUs),\"encDoneUs\":\(encDoneUs),\"sendStartUs\":\(sendStartUs),\"sendDoneUs\":\(sendDoneUs),\"bytes\":\(frameBytes),\"wireBytes\":\(wireBytes),\"dirtyBytes\":\(dirtyBytes),\"mask\":\(mask),\"key\":\(key),\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes)\(hybridFields)}"
                )
            }
        } else {
            sendCallback = nil
        }
        client.sendTiles(payloads, dirty: dirtyPayload, onSendComplete: sendCallback)
        recordVideoSent(bytes + dirtyBytes)
        let encodeUs = Int64(max(0, (CACurrentMediaTime() - set.started) * 1_000_000))
        let sentAtUs = Int64(hostUptimeMicros())
        unackedSets.append(UnackedSet(
            pts: set.ptsMicros,
            sentAtUs: sentAtUs,
            kind: .tiles,
            unit: set.mask.nonzeroBitCount,
            cls: set.cls,
            bytes: bytes,
            encodeUs: encodeUs,
            clean: cleanSample(rep: .native, keyframe: set.tiles.values.contains { $0.keyframe }, sentAtUs: sentAtUs)
        ))
        policy?.onEncoded(rep: .native, unit: set.mask.nonzeroBitCount, encodeUs: encodeUs, bytes: Int64(bytes))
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
        guard let index = pendingSets.firstIndex(where: { $0.kind == .native && $0.ptsMicros == ptsMicros }) else { return }
        pendingSets[index].tiles[0] = (data: data, keyframe: keyframe)
        flushReadySets()
    }

    private func flushNative(_ set: PendingSet) {
        guard !stopped, let tile = set.tiles[0] else { return }
        adjustInFlight(set.kind, delta: -1)
        var payload = Data(capacity: tile.data.count + 9)
        var pts = set.ptsMicros.bigEndian
        withUnsafeBytes(of: &pts) { payload.append(contentsOf: $0) }
        payload.append(tile.keyframe ? 0x01 : 0x00)
        payload.append(tile.data)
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
        let encodeUs = Int64(max(0, (CACurrentMediaTime() - set.started) * 1_000_000))
        let sendCallback: ((UInt64, UInt64, Int) -> Void)?
        if let telemetry, telemetry.isActive {
            let bl = client.backlog()
            let frameBytes = tile.data.count
            let key = tile.keyframe
            if key {
                let r = set.keyReason ?? "unknown"
                telemetry.emitLine("{\"t\":\"keyframe\",\"tsUs\":\(encDoneUs),\"pts\":\(set.ptsMicros),\"reason\":\"\(r)\",\"bytes\":\(frameBytes)}")
            }
            let hybridFields = hybridPlan != nil ? ",\"rep\":\"n\",\"scaleUs\":0" : ""
            sendCallback = { sendStartUs, sendDoneUs, wireBytes in
                telemetry.emitLine(
                    "{\"t\":\"sent\",\"pts\":\(set.ptsMicros),\"scPtsUs\":\(set.scPtsUs),\"capUs\":\(set.capUs),\"encStartUs\":\(set.encStartUs),\"cutDoneUs\":\(set.encStartUs),\"encDoneUs\":\(encDoneUs),\"sendStartUs\":\(sendStartUs),\"sendDoneUs\":\(sendDoneUs),\"bytes\":\(frameBytes),\"wireBytes\":\(wireBytes),\"dirtyBytes\":\(dirtyBytes),\"mask\":1,\"key\":\(key),\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes)\(hybridFields)}"
                )
            }
        } else {
            sendCallback = nil
        }
        client.sendFrame(payload, dirty: dirtyPayload, onSendComplete: sendCallback)
        recordVideoSent(tile.data.count + dirtyBytes)
        let sentAtUs = Int64(hostUptimeMicros())
        unackedSets.append(UnackedSet(
            pts: set.ptsMicros,
            sentAtUs: sentAtUs,
            kind: .native,
            unit: 1,
            cls: set.cls,
            bytes: tile.data.count,
            encodeUs: encodeUs,
            clean: cleanSample(rep: .native, keyframe: tile.keyframe, sentAtUs: sentAtUs)
        ))
        policy?.onEncoded(rep: .native, unit: 1, encodeUs: encodeUs, bytes: Int64(tile.data.count))
        hasSentVideoFrame = true

        framesSent += 1
        bytesSent += tile.data.count + dirtyBytes
        encodeMsTotal += (CACurrentMediaTime() - set.started) * 1000
        encodeCount += 1
    }

    private func sendImmediateKeyframeIfPossible() {
        guard !stopped, hasNativePath, let buffer = lastBuffer, lastPTS.isValid else { return }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > backlogLimitBytes {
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
            guard encodeTiles(buffer, pts: submitted.cmTime, ptsMicros: submitted.micros, keyframe: true, highQuality: false, mask: cutter.fullMask, dirtyBlocks: dirtyForSet, scPtsUs: lastScPtsUs, capUs: lastCapUs > 0 ? lastCapUs : nowUs, encStartUs: nowUs, keyReason: nativeKeyReason) else {
                scheduleCongestionRetry()
                return
            }
            if dirtyForSet != nil {
                pendingDirtyBlocks = stillTracker?.emptyMask()
            }
            nativeNeedsKey = false
            deferredFramePending = false
            pendingDirtyMask = 0
            lastFrameRep = .tiles
            lastNativeBuffer = buffer
            if hybridPlan != nil {
                tileStaleMask = 0
            }
            markFullKeyframe(at: CACurrentMediaTime())
            cancelCongestionRetry()
        } else {
            guard untiledInFlight < 2, let encoder else {
                scheduleCongestionRetry()
                return
            }
            let submitted = nextPts(lastPTS)
            lastPTS = submitted.cmTime
            let dirtyForFrame = takePendingDirtyBlocks()
            let now = CACurrentMediaTime()
            let nowUs = hostUptimeMicros()
            pendingSets.append(PendingSet(
                kind: .native,
                ptsMicros: submitted.micros,
                mask: 1,
                keyframe: true,
                started: now,
                scPtsUs: lastScPtsUs,
                capUs: lastCapUs > 0 ? lastCapUs : nowUs,
                encStartUs: nowUs,
                cutDoneUs: 0,
                keyReason: nativeKeyReason,
                dirtyBlocks: dirtyForFrame
            ))
            untiledInFlight += 1
            lastFrameRep = .native
            nativeNeedsKey = false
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
        guard !stopped, (deferredFramePending || nativeNeedsKey), let buffer = lastBuffer, lastPTS.isValid else { return }
        if nativeNeedsKey {
            sendImmediateKeyframeIfPossible()
            return
        }
        if hybridPlan != nil, case let .scaled(rung) = deferredRep {
            retryScaledFrame(rung)
            return
        }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > backlogLimitBytes {
            scheduleCongestionRetry()
            return
        }
        if tiled {
            dropStalledSets()
            guard pendingSets.count < 2, !tabletBehind(.tiles), let cutter else {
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
            lastFrameRep = .tiles
            stillSent = false
            idleRetries = 0
            frameSequence &+= 1
            scheduleIdleRefresh()
        } else {
            guard untiledInFlight < 2, !tabletBehind(.native), let encoder else {
                scheduleCongestionRetry()
                return
            }
            let submitted = nextPts(lastPTS)
            lastPTS = submitted.cmTime
            let dirtyForFrame = takePendingDirtyBlocks()
            let now = CACurrentMediaTime()
            let nowUs = hostUptimeMicros()
            pendingSets.append(PendingSet(
                kind: .native,
                ptsMicros: submitted.micros,
                mask: 1,
                keyframe: false,
                started: now,
                scPtsUs: lastScPtsUs,
                capUs: lastCapUs > 0 ? lastCapUs : nowUs,
                encStartUs: nowUs,
                cutDoneUs: 0,
                keyReason: nil,
                dirtyBlocks: dirtyForFrame
            ))
            untiledInFlight += 1
            lastFrameRep = .native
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

    private func retryScaledFrame(_ rung: Int) {
        guard !stopped, hybridPlan != nil, let buffer = lastBuffer, lastPTS.isValid,
              rung >= 0, rung < scalers.count, rung < scaledEncoders.count else { return }
        let now = CACurrentMediaTime()
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > backlogLimitBytes
            || scaledInFlight >= 2 || pendingSets.count >= 2
            || tabletBehind(.scaled(rung: rung)) {
            scheduleCongestionRetry()
            return
        }
        let key = scaledKeyframe(now: now, rung: rung)
        let dirtyForSet = (pendingDirtyBlocks?.isEmpty == false) ? pendingDirtyBlocks : nil
        guard submitScaled(
            buffer,
            pts: lastPTS,
            rung: rung,
            scPtsUs: lastScPtsUs,
            capUs: lastCapUs > 0 ? lastCapUs : hostUptimeMicros(),
            keyframe: key.needed,
            highQuality: false,
            dirtyBlocks: dirtyForSet,
            keyReason: key.reason,
            cls: 3,
            prime: false
        ) else {
            scheduleCongestionRetry()
            return
        }
        if dirtyForSet != nil {
            pendingDirtyBlocks = stillTracker?.emptyMask()
        }
        deferredFramePending = false
        pendingDirtyMask = 0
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
        lastNativeBuffer = nil
        lastPTS = .invalid
        stillSent = false
        idleRetries = 0
        stillGeneration &+= 1
        stillInFlight = false
        clearStillQueue()
        untiledInFlight = 0
        scaledInFlight = 0
        tileStaleMask = 0
        needsPrime = hasNative || regionsActive
        if regionsActive {
            regionGPU?.invalidateReference()
            regionPlanner?.reset()
            requestRegionRefresh()
        }
        if hybridPlan != nil {
            scaledNeedsKey = true
            scaledKeyReason = "restart"
        }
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
        // Regions replace stills, settle sets and idle refresh (spec §7).
        if regionsActive { return }
        // The settle set belongs to the hybrid stream, not to the idle refresh (§7.4).
        scheduleSettle()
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
        // Regions replace idle refresh (spec §7).
        if regionsActive { return }
        // The screen has been quiet for a moment: this is the picture the next change starts from.
        if !stopped, let buffer = lastBuffer {
            contentProbe?.refresh(buffer)
        }
        guard !stopped, settings.idleRefresh, !stillSent, let buffer = lastBuffer else { return }
        guard lastPTS.isValid else { return }
        if deferredFramePending {
            retryIdleRefresh()
            return
        }
        let backlog = client.backlog()
        if backlog.frames > 2 || backlog.bytes > backlogLimitBytes {
            retryIdleRefresh()
            return
        }
        if hybridPlan != nil, !hasNative {
            sendScaledIdleRefresh(buffer)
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
            nativeNeedsKey = false
            deferredFramePending = false
            pendingDirtyMask = 0
            lastFrameRep = .tiles
            lastNativeBuffer = buffer
            if hybridPlan != nil {
                tileStaleMask = 0
            }
            markFullKeyframe(at: CACurrentMediaTime())
        } else {
            guard let encoder else { return }
            if untiledInFlight >= 2 {
                retryIdleRefresh()
                return
            }
            let submitted = nextPts(lastPTS)
            lastPTS = submitted.cmTime
            let now = CACurrentMediaTime()
            let nowUs = hostUptimeMicros()
            pendingSets.append(PendingSet(
                kind: .native,
                ptsMicros: submitted.micros,
                mask: 1,
                keyframe: true,
                started: now,
                scPtsUs: lastScPtsUs,
                capUs: nowUs,
                encStartUs: nowUs,
                cutDoneUs: 0,
                keyReason: "idleRefresh",
                dirtyBlocks: nil
            ))
            untiledInFlight += 1
            lastFrameRep = .native
            stillSent = true
            nativeNeedsKey = false
            deferredFramePending = false
            let cancelFlag = encodeCancelFlag
            untiledEncodeQueue.async {
                guard !cancelFlag.cancelled else { return }
                encoder.encode(buffer, pts: submitted.cmTime, forceKeyframe: true, highQuality: true)
            }
        }
    }

    private func sendScaledIdleRefresh(_ buffer: CVPixelBuffer) {
        guard let rung = scaledRungForIdle(), scaledInFlight < 2, pendingSets.count < 2 else {
            retryIdleRefresh()
            return
        }
        let dirtyForSet = (pendingDirtyBlocks?.isEmpty == false) ? pendingDirtyBlocks : nil
        guard submitScaled(
            buffer,
            pts: lastPTS,
            rung: rung,
            scPtsUs: lastScPtsUs,
            capUs: lastCapUs > 0 ? lastCapUs : hostUptimeMicros(),
            keyframe: true,
            highQuality: true,
            dirtyBlocks: dirtyForSet,
            keyReason: "idleRefresh",
            cls: 3,
            prime: false
        ) else {
            retryIdleRefresh()
            return
        }
        if dirtyForSet != nil {
            pendingDirtyBlocks = stillTracker?.emptyMask()
        }
        stillSent = true
        deferredFramePending = false
    }

    private func scaledRungForIdle() -> Int? {
        guard !scaledEncoders.isEmpty else { return nil }
        if tabletScaledRung >= 0, tabletScaledRung < scaledEncoders.count {
            return tabletScaledRung
        }
        return 0
    }

    // MARK: - Settle set

    private func scheduleSettle() {
        // Regions have their own settle tick (spec §7).
        if regionsActive { return }
        settleTimer?.cancel()
        guard hybridPlan != nil, hasNative, tiled, client.isLoopback else {
            settleTimer = nil
            return
        }
        let generation = pipelineGeneration
        let token = frameSequence
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .milliseconds(100))
        timer.setEventHandler { [weak self] in
            guard let self else { return }
            self.settleTimer = nil
            guard !self.stopped, self.pipelineGeneration == generation,
                  self.frameSequence == token else { return }
            self.sendSettleSet()
        }
        timer.resume()
        settleTimer = timer
    }

    private func sendSettleSet() {
        // Regions have their own settle tick (spec §7).
        if regionsActive { return }
        guard !stopped, hybridPlan != nil, hasNative, tiled, client.isLoopback,
              tileStaleMask != 0, let buffer = lastBuffer, lastPTS.isValid,
              let cutter, case .scaled = lastFrameRep else { return }
        // An owed native keyframe is paid by the congestion retry's full keyframe set instead.
        guard !nativeNeedsKey, !tabletBehind(.tiles), pendingSets.count < 2, !deferredFramePending else { return }
        let mask = tileStaleMask
        ensureTileKeyframeTimes(count: cutter.tileCount)
        let now = CACurrentMediaTime()
        var keyMask: UInt8 = 0
        for index in 0..<cutter.tileCount where mask & (1 << index) != 0 {
            if now - tileKeyframeAt[index] > Self.tileRefreshInterval {
                keyMask |= 1 << index
            }
        }
        let submitted = nextPts(lastPTS)
        lastPTS = submitted.cmTime
        let nowUs = hostUptimeMicros()
        guard encodeTiles(buffer, pts: submitted.cmTime, ptsMicros: submitted.micros, keyframe: false, keyMask: keyMask, highQuality: false, mask: mask, dirtyBlocks: nil, scPtsUs: lastScPtsUs, capUs: lastCapUs > 0 ? lastCapUs : nowUs, encStartUs: nowUs, keyReason: keyMask != 0 ? "settle" : nil, cls: 3) else { return }
        tileStaleMask = 0
        lastFrameRep = .tiles
        for index in 0..<cutter.tileCount where keyMask & (1 << index) != 0 {
            tileKeyframeAt[index] = now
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
        clearStillQueue()
        guard let tracker = stillTracker, tracker.settledCount > 0 else { return }
        pendingDirtyBlocks?.formUnion(tracker.settledMask())
        if lastBuffer != nil {
            deferredFramePending = true
            runCongestionRetry()
        }
    }

    private func startStillTimer() {
        // Regions replace stills and their timers (spec §7).
        if regionsActive { return }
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
              hasSentVideoFrame, stillQueue.isEmpty,
              let tracker = stillTracker, let capture else { return }
        let hybrid = hybridPlan != nil
        if !hybrid, deferredFramePending {
            return
        }
        let canvasWidth = hybridPlan?.canvasWidth ?? streamMode.widthPx
        let canvasHeight = hybridPlan?.canvasHeight ?? streamMode.heightPx
        if activePixelWidth > 0, activePixelHeight > 0,
           (activePixelWidth < canvasWidth || activePixelHeight < canvasHeight) {
            return
        }
        if hasPendingLatestFrame() {
            drainLatestFrame()
            guard !stopped, hybrid || !deferredFramePending else { return }
        }
        let backlog = client.backlog()
        let maxStartBacklog = client.isLoopback ? 512_000 : 256_000
        guard backlog.frames <= 1, backlog.bytes <= maxStartBacklog else { return }
        let now = CACurrentMediaTime()
        guard tracker.hasBudget(now: now) else { return }
        guard let batch = tracker.readyRects(
            now: now,
            quietSeconds: hybrid ? 0.15 : 0.2,
            maxBlockRows: hybrid ? stillMaxBlockRows : StillTracker.maxStillBlockRows
        ) else { return }
        let rects = hybrid ? orderByFocus(batch.rects) : batch.rects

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
                let encoded = StillTracker.encodePNGs(image: image, rects: rects)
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
        if hybridPlan != nil {
            for item in encoded {
                stillQueue.append(StillItem(
                    rect: item.rect,
                    png: item.png,
                    ptsMicros: ptsMicros,
                    snapshotEpoch: snapshotEpoch,
                    captureUs: captureUs,
                    encodeUs: encodeUs
                ))
            }
            startStillDrainTimer()
            return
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

    /// The row cap keeps each still rect small enough to slip between video frames.
    private var stillMaxBlockRows: Int {
        client.isLoopback ? StillTracker.maxStillBlockRows : StillTracker.maxStillBlockRowsWifi
    }

    /// Wire backlog a still may join after sending: 384 KiB on USB (~11 ms), 128 KiB on Wi-Fi (~12 ms).
    private var stillInflightBytes: Int {
        client.isLoopback ? Self.stillInflightBytesUSB : Self.stillInflightBytesWifi
    }

    private static let stillInflightBytesUSB = 393_216
    private static let stillInflightBytesWifi = 131_072
    private static let stillDrainInterval: DispatchTimeInterval = .milliseconds(4)

    private func startStillDrainTimer() {
        // Regions never queue stills (spec §7).
        if regionsActive { return }
        guard stillDrainTimer == nil, !stillQueue.isEmpty, !stopped else { return }
        let generation = pipelineGeneration
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(
            deadline: .now() + Self.stillDrainInterval,
            repeating: Self.stillDrainInterval,
            leeway: .microseconds(500)
        )
        timer.setEventHandler { [weak self] in
            self?.drainStillQueue(generation: generation)
        }
        timer.resume()
        stillDrainTimer = timer
    }

    private func stopStillDrainTimer() {
        stillDrainTimer?.cancel()
        stillDrainTimer = nil
    }

    private func clearStillQueue() {
        stillQueue.removeAll()
        stopStillDrainTimer()
    }

    /// Sends queued stills while the wire has room, dropping rects the screen has changed since.
    private func drainStillQueue(generation: UInt64) {
        guard !stopped, pipelineGeneration == generation, hybridPlan != nil,
              let tracker = stillTracker else {
            clearStillQueue()
            return
        }
        let limit = stillInflightBytes
        var sentRects = 0
        var sentBytes = 0
        var sentWireBytes = 0
        var sentPts: UInt64 = 0
        var captureUs: UInt64 = 0
        var encodeUs: UInt64 = 0
        while let item = stillQueue.first {
            guard tracker.canSendRect(item.rect, snapshotEpoch: item.snapshotEpoch) else {
                stillQueue.removeFirst()
                continue
            }
            let payload = StillTracker.stillPayload(ptsMicros: item.ptsMicros, rect: item.rect, png: item.png)
            let wireBytes = payload.count + WireCipher.headerLength + WireCipher.tagLength
            let backlog = client.backlog()
            // A rect larger than the limit still goes out on an idle wire, so it cannot stall the queue.
            guard backlog.frames <= 1,
                  (backlog.bytes == 0 || backlog.bytes + wireBytes <= limit),
                  tracker.consumeBudget(bytes: wireBytes, now: CACurrentMediaTime()) else { break }
            client.send(type: Wire.still, payload: payload)
            if item.ptsMicros > lastSubmittedPtsMicros {
                lastSubmittedPtsMicros = item.ptsMicros
            }
            tracker.markSettled(item.rect)
            stillQueue.removeFirst()
            sentRects += 1
            sentBytes += payload.count
            sentWireBytes += wireBytes
            sentPts = item.ptsMicros
            captureUs = item.captureUs
            encodeUs = item.encodeUs
        }
        if sentRects > 0, let telemetry, telemetry.isActive {
            let bl = client.backlog()
            telemetry.emitLine(
                "{\"t\":\"still\",\"tsUs\":\(hostUptimeMicros()),\"pts\":\(sentPts),\"rects\":\(sentRects),\"bytes\":\(sentBytes),\"wireBytes\":\(sentWireBytes),\"captureUs\":\(captureUs),\"encodeUs\":\(encodeUs),\"blFrames\":\(bl.frames),\"blBytes\":\(bl.bytes)}"
            )
        }
        if stillQueue.isEmpty {
            stopStillDrainTimer()
        }
    }

    /// Ready rects nearest the pointer first, so text near the user's focus sharpens first.
    private func orderByFocus(_ rects: [BlockRect]) -> [BlockRect] {
        let focus = focusPoint()
        return rects.enumerated().sorted { lhs, rhs in
            let left = squaredDistance(lhs.element, from: focus)
            let right = squaredDistance(rhs.element, from: focus)
            return left == right ? lhs.offset < rhs.offset : left < right
        }.map(\.element)
    }

    private func squaredDistance(_ rect: BlockRect, from point: CGPoint) -> Double {
        let dx = Double(rect.x) + Double(rect.width) / 2 - Double(point.x)
        let dy = Double(rect.y) + Double(rect.height) / 2 - Double(point.y)
        return dx * dx + dy * dy
    }

    /// The last pointer position in canvas pixels: injected input, else the cursor tracker, else the top middle.
    private func focusPoint() -> CGPoint {
        let canvasWidth = Double(hybridPlan?.canvasWidth ?? streamMode.widthPx)
        let canvasHeight = Double(hybridPlan?.canvasHeight ?? streamMode.heightPx)
        let injected: (point: CGPoint, displayID: CGDirectDisplayID)? = inputQueue.sync {
            guard let point = self.lastPointerPoint, self.inputDisplayID != 0 else { return nil }
            return (point, self.inputDisplayID)
        }
        if let injected {
            let bounds = CGDisplayBounds(injected.displayID)
            if bounds.width > 0, bounds.height > 0 {
                let normalizedX = (injected.point.x - bounds.minX) / bounds.width
                let normalizedY = (injected.point.y - bounds.minY) / bounds.height
                return CGPoint(
                    x: min(max(Double(normalizedX), 0), 1) * canvasWidth,
                    y: min(max(Double(normalizedY), 0), 1) * canvasHeight
                )
            }
        }
        if let normalized = cursorTracker?.lastNormalizedPoint {
            return CGPoint(
                x: Double(normalized.x) * canvasWidth,
                y: Double(normalized.y) * canvasHeight
            )
        }
        return CGPoint(x: canvasWidth / 2, y: 0)
    }

    private func retryIdleRefresh() {
        guard idleRetries < 10 else { return }
        idleRetries += 1
        scheduleIdleRefresh(delayMs: 50)
    }

    private func cancelIdleRefresh() {
        idleTimer?.cancel()
        idleTimer = nil
        settleTimer?.cancel()
        settleTimer = nil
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
        if !linkBudgetActive {
            var ping = Data()
            var bigEndian = now.bigEndian
            withUnsafeBytes(of: &bigEndian) { ping.append(contentsOf: $0) }
            client.send(type: Wire.hostPing, payload: ping)
        }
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

private func round4(_ value: Double) -> Double {
    (value * 10_000).rounded() / 10_000
}

private func round2(_ value: Double) -> Double {
    (value * 100).rounded() / 100
}
