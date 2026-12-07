import Foundation

/// Link-aware budget for the lossless region path (`docs/specs/05-link-budget.md` §3–§5).
/// Pure and deterministic: time comes in as integer microseconds, nothing touches a socket.
struct LinkMeterConfig {
    var initialBps: Double = 5_000_000
    var floorBps: Double = 1_000_000
    var ceilingBps: Double = 18_750_000
    var windowUs: Int64 = 250_000
    var minBusyUs: Int64 = 20_000
    var alpha: Double = 0.3
    var idleGrowthPerSec: Double = 0.10
    var goodputGain: Double = 1.5
    var goodputWindows: Int = 40
    var bloatRttMs: Double = 40
    var bloatFactor: Double = 0.85
}

/// Estimates the link rate from send completions that waited behind the app backlog, from
/// ping RTT (a kernel buffer full of our bytes shows up as RTT above the minimum), and from the
/// goodput the stream actually delivered.
final class LinkMeter {
    let config: LinkMeterConfig
    private(set) var bps: Double
    /// The last window's raw sample, before the EWMA; nil until a window has busy time.
    private(set) var sampleBps: Double?
    private(set) var minRttMs: Double?
    /// The rate over the last four windows: what the stream actually delivered.
    private(set) var goodputBps: Double = 0
    /// The most this meter may grow without a waited sample: `goodputGain` times the best goodput
    /// the stream has shown (spec 06 R4b).
    private(set) var capBps: Double

    private var windowStartUs: Int64 = 0
    private var windowBytes = 0
    private var windowBusyUs: Int64 = 0
    private var windowAllBytes = 0
    private var goodputRing: [Int] = []
    private var prevDoneUs: Int64?
    private var lastSampleUs: Int64 = 0
    private var lastTickUs: Int64 = 0
    private var lastBloatUs: Int64?
    private var rtts: [(us: Int64, ms: Double)] = []

    private static let rttHistoryUs: Int64 = 10_000_000
    private static let rttMedianUs: Int64 = 1_000_000
    private static let idleStartUs: Int64 = 2_000_000
    private static let bloatIntervalUs: Int64 = 500_000
    private static let goodputSpanWindows = 4

    /// `nowUs` is the clock at creation: windows, the idle timer and the first tick's dt start
    /// there, so a meter created at a large uptime does not jump to the ceiling.
    init(config: LinkMeterConfig = LinkMeterConfig(), nowUs: Int64 = 0) {
        self.config = config
        self.bps = config.initialBps
        self.capBps = config.initialBps
        windowStartUs = nowUs
        lastSampleUs = nowUs
        lastTickUs = nowUs
    }

    /// A send completed. `waited` is true when the message queued behind app backlog.
    func onSendDone(bytes: Int, startUs: Int64, doneUs: Int64, waited: Bool) {
        let start = prevDoneUs.map { max(startUs, $0) } ?? startUs
        let busy = doneUs - start
        prevDoneUs = doneUs
        windowAllBytes += bytes
        if waited {
            windowBytes += bytes
            if busy > 0 { windowBusyUs += busy }
        }
    }

    func onRtt(ms: Double, nowUs: Int64) {
        rtts.append((us: nowUs, ms: ms))
        rtts.removeAll { nowUs - $0.us > Self.rttHistoryUs }
        guard !rtts.isEmpty else {
            minRttMs = nil
            return
        }
        var recent = rtts.filter { nowUs - $0.us <= Self.rttMedianUs }.map(\.ms)
        recent.sort()
        guard !recent.isEmpty else { return }
        let count = recent.count
        let median = count % 2 == 1
            ? recent[count / 2]
            : (recent[count / 2 - 1] + recent[count / 2]) / 2
        let minimum = rtts.map(\.ms).min() ?? median
        minRttMs = minimum
        guard median - minimum > config.bloatRttMs else { return }
        if let last = lastBloatUs, nowUs - last < Self.bloatIntervalUs { return }
        lastBloatUs = nowUs
        bps *= config.bloatFactor
        clamp()
    }

    func tick(nowUs: Int64) {
        if nowUs - windowStartUs >= config.windowUs {
            let gaveSample = windowBusyUs >= config.minBusyUs
            if gaveSample {
                let sample = Double(windowBytes) * 1_000_000 / Double(windowBusyUs)
                bps = config.alpha * sample + (1 - config.alpha) * bps
                sampleBps = sample
                lastSampleUs = nowUs
                clamp()
            }
            pushGoodput(windowAllBytes)
            windowAllBytes = 0
            if !gaveSample {
                if bps > capBps {
                    bps = capBps
                } else if nowUs - lastSampleUs >= Self.idleStartUs {
                    let dt = nowUs - lastTickUs
                    if dt > 0 {
                        let grown = bps * (1 + config.idleGrowthPerSec * Double(dt) / 1_000_000)
                        bps = min(capBps, grown)
                    }
                }
                clamp()
            }
            windowBytes = 0
            windowBusyUs = 0
            windowStartUs = nowUs
        }
        lastTickUs = nowUs
    }

    /// Records the window's delivered bytes and moves the growth cap to `goodputGain` times the
    /// best rate the stream has shown in the ring.
    private func pushGoodput(_ bytes: Int) {
        goodputRing.append(bytes)
        if goodputRing.count > config.goodputWindows {
            goodputRing.removeFirst(goodputRing.count - config.goodputWindows)
        }
        goodputBps = goodput1s(goodputRing)
        capBps = max(config.initialBps, config.goodputGain * peakGoodput(goodputRing))
    }

    private func goodput1s(_ ring: [Int]) -> Double {
        guard !ring.isEmpty else { return 0 }
        let n = min(Self.goodputSpanWindows, ring.count)
        let total = ring.suffix(n).reduce(0, +)
        return Double(total) * 1_000_000 / (Double(n) * Double(config.windowUs))
    }

    private func peakGoodput(_ ring: [Int]) -> Double {
        var peak: Double = 0
        for i in ring.indices {
            let lo = max(0, i - Self.goodputSpanWindows + 1)
            let n = i - lo + 1
            let span = Double(ring[lo...i].reduce(0, +)) * 1_000_000 / (Double(n) * Double(config.windowUs))
            peak = max(peak, span)
        }
        return peak
    }

    private func clamp() {
        bps = min(config.ceilingBps, max(config.floorBps, bps))
    }
}

struct RegionBucket {
    let depth: Int
    private(set) var tokens: Double
    private var lastRefillUs: Int64

    init(depth: Int, nowUs: Int64 = 0) {
        self.depth = depth
        self.tokens = Double(depth)
        self.lastRefillUs = nowUs
    }

    mutating func refill(nowUs: Int64, rateBps: Double) {
        let dt = nowUs - lastRefillUs
        guard dt > 0 else { return }
        tokens = min(Double(depth), tokens + rateBps * Double(dt) / 1_000_000)
        lastRefillUs = nowUs
    }

    func canAfford(_ bytes: Int) -> Bool {
        tokens >= Double(bytes)
    }

    /// May take the tokens negative; the next refill pays the debt back first.
    mutating func spend(_ bytes: Int) {
        tokens -= Double(bytes)
    }
}

enum LinkTransport {
    case usb
    case wifi
}

/// Picks the Wi-Fi video rung (`docs/specs/05-link-budget.md` §5.5). Pure: time and samples come
/// in, nothing touches a socket. Rung 0 is the largest picture; a down step raises the index.
struct RungGovernorConfig {
    var rung0Bps: Double = 20_000_000
    var rung1Bps: Double = 12_000_000
    var skipMax: Int = 10
    var skipWindowUs: Int64 = 500_000
    var backlogWindowUs: Int64 = 500_000
    var upDwellUs: Int64 = 3_000_000
}

final class RungGovernor {
    let config: RungGovernorConfig
    private(set) var rungCount: Int
    private(set) var rung = 0
    private var skipUs: [Int64] = []
    private var aboveSinceUs: Int64?
    private var upSinceUs: Int64?

    init(rungCount: Int, config: RungGovernorConfig = RungGovernorConfig()) {
        self.config = config
        self.rungCount = max(1, rungCount)
    }

    func setRungCount(_ count: Int) {
        rungCount = max(1, count)
        if rung >= rungCount { rung = rungCount - 1 }
    }

    func targetRung(targetBps: Double) -> Int {
        if targetBps >= config.rung0Bps { return 0 }
        // A one-rung ladder has no rung 1: the last rung is the floor of every band.
        if targetBps >= config.rung1Bps { return min(1, rungCount - 1) }
        return rungCount - 1
    }

    func onSkip(nowUs: Int64) {
        skipUs.removeAll { nowUs - $0 > config.skipWindowUs }
        skipUs.append(nowUs)
    }

    /// Whether a skip is link evidence for the rung (spec 05 §5.5, spec 06 R4a). `backlog` always
    /// is. `tabletBehind` only when the oldest unacked set has waited `behindAgeUs`: a tablet busy
    /// decoding (~8.5 ms per frame at any size) acks well before that, and a smaller rung would not
    /// help it, so counting it would ratchet video down for nothing. `pendingSets` is host-side
    /// pressure and never is.
    static func skipFeeds(reason: String, oldestUnackedAgeUs: Int64, behindAgeUs: Int64 = 100_000) -> Bool {
        switch reason {
        case "backlog": return true
        case "tabletBehind": return oldestUnackedAgeUs >= behindAgeUs
        default: return false
        }
    }

    /// Returns the rung and why it changed; `why` is nil when the rung held.
    @discardableResult
    func tick(nowUs: Int64, targetBps: Double, blBytes: Int, backlogLimit: Int) -> (rung: Int, why: String?) {
        skipUs.removeAll { nowUs - $0 > config.skipWindowUs }
        if blBytes > backlogLimit {
            if aboveSinceUs == nil { aboveSinceUs = nowUs }
        } else {
            aboveSinceUs = nil
        }
        let backlogDown = aboveSinceUs.map { nowUs - $0 >= config.backlogWindowUs } ?? false
        let target = targetRung(targetBps: targetBps)
        if target > rung {
            rung = target
            reset()
            return (rung, "link")
        }
        if skipUs.count > config.skipMax {
            if rung < rungCount - 1 {
                rung += 1
                reset()
                return (rung, "skips")
            }
            reset()
            return (rung, nil)
        }
        if backlogDown {
            if rung < rungCount - 1 {
                rung += 1
                reset()
                return (rung, "backlog")
            }
            reset()
            return (rung, nil)
        }
        if target < rung, skipUs.isEmpty, aboveSinceUs == nil {
            let since = upSinceUs ?? nowUs
            upSinceUs = since
            if nowUs - since >= config.upDwellUs {
                rung = max(0, rung - 1)
                upSinceUs = nil
                return (rung, "up")
            }
        } else {
            upSinceUs = nil
        }
        return (rung, nil)
    }

    private func reset() {
        skipUs.removeAll()
        aboveSinceUs = nil
        upSinceUs = nil
    }
}

enum LinkBudget {
    static let regionMinRateBps: Double = 500_000
    static let videoMinTargetBps: Double = 6_000_000
    static let backlogMinBytes = 64 * 1024
    static let backlogSeconds = 0.040
    static let settleMaxBlocksWifi = 256
    static let settleUSBBytes = 1_048_576

    static let bucketDepthWifi = 128 * 1024
    static let maxMessageWifi = 128 * 1024
    static let settleReserve = 32 * 1024
    static let minSettleBytes = 8 * 1024
    static let initialEstBytesPerBlock: Double = 6 * 1024
    static let estAlpha = 0.25

    static func regionRate(linkBps: Double, video1sBps: Double) -> Double {
        max(regionMinRateBps, 0.85 * linkBps - video1sBps)
    }

    static func videoTargetBps(linkBps: Double, settingsBps: Int) -> Double {
        // The user's setting always caps the target, even below the 6 Mb/s floor.
        min(Double(settingsBps), max(videoMinTargetBps, 0.5 * linkBps * 8))
    }

    static func backlogLimit(linkBps: Double) -> Int {
        Int(max(Double(backlogMinBytes), linkBps * backlogSeconds))
    }

    static func settleCount(
        tokens: Double,
        reserve: Int,
        estBytesPerBlock: Double,
        transport: LinkTransport,
        maxSettleBlocks: Int = settleMaxBlocksWifi
    ) -> Int {
        let est = max(1, estBytesPerBlock)
        if transport == .usb {
            return max(1, Int(Double(settleUSBBytes) / est))
        }
        let n = Int(((tokens - Double(reserve)) / est).rounded(.down))
        return max(1, min(maxSettleBlocks, n))
    }

    /// The first `n` due blocks in row-major order (`due` is any order, duplicates are dropped).
    static func settlePick(_ due: [Int], _ n: Int) -> [Int] {
        guard n > 0 else { return [] }
        return Array(Set(due).sorted().prefix(n))
    }
}
