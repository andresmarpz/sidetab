/// Dynamic hybrid motion policy (spec section 5), a literal port of `tools/hybrid_policy.py`.
/// Times are integer microseconds on the host monotonic clock; predictions use Double and
/// every comparison rounds to microseconds first.
enum Transport: String {
    case usb
    case wifi
}

enum Rep: String {
    case native = "n"
    case scaled = "s"
}

struct PolicyDecision {
    let rep: Rep
    let rung: Int?
    let reason: String
}

private func rnd(_ x: Double) -> Int64 {
    Int64((x + 0.5).rounded(.down))
}

enum PolicyConstants {
    static let alpha = 0.2
    static let restGap: Int64 = 250_000
    static let onsetDwell: Int64 = 500_000
    static let onsetMinFrames = 20
    static let onsetMinArea = 0.50
    static let minDwellScaled: Int64 = 3_000_000
    static let holdUpNative: Int64 = 1_000_000
    static let minDwellRung: Int64 = 3_000_000
    static let holdUpRung: Int64 = 2_000_000
    static let downGap: Int64 = 250_000
    static let probeFrames = 30
    static let probeSkip = 5
    static let probeMaxArea = 0.5
    static let skipWindow: Int64 = 1_000_000
    static let skipMax = 3
    static let backlogBad: Int64 = 262_144
    static let backlogBadUs: Int64 = 200_000
    static let areaF = [0.45, 0.65, 0.85, 1.0]
    static let switchCost: Int64 = 80_000
    static let switchHorizonFrames: Int64 = 8
    static let switchWarmup = 3

    /// The frame-derived and transport-dependent values, filled in per instance.
    struct Frame {
        let fps: Int
        let transport: Transport
        let frame: Int64
        let tabMax: Int64
        let tabUp: Int64
        let encMax: Int64
        let latMax: Int64
        let nativeTabMax: Int64
        let nativeEncMax: Int64
        let nativeLatMax: Int64
        let probeInterval: Int64
        let wirePrior: Double
        let usPerByte: Double

        init(fps: Int, transport: Transport) {
            let frame = 1_000_000.0 / Double(fps)
            self.fps = fps
            self.transport = transport
            self.frame = rnd(frame)
            self.tabMax = rnd(0.80 * frame)
            self.tabUp = rnd(0.65 * frame)
            self.encMax = rnd(0.80 * frame)
            self.latMax = transport == .usb ? 30_000 : 42_000
            self.nativeTabMax = rnd(2.0 * frame)
            self.nativeEncMax = rnd(1.2 * frame)
            self.nativeLatMax = transport == .usb ? 75_000 : 95_000
            self.probeInterval = transport == .usb ? 10_000_000 : 30_000_000
            self.wirePrior = transport == .usb ? 1_500.0 : 5_000.0
            self.usPerByte = transport == .usb ? 0.028 : 0.091
        }
    }
}

final class MotionPolicy {
    private struct Cell {
        var value: Double
        var samples: Int
    }

    private struct CellKey: Hashable {
        let unit: Int
        let cls: Int?
    }

    private let c: PolicyConstants.Frame
    private let hasNative: Bool
    private let nativeTiles: Int
    private let nativeTileMp: Double
    private let nativeUntiledMp: Double
    private let rungMps: [Double]
    private let n: Int
    private let tiled: Bool

    private var rep: Rep
    private var k = 0
    private var started = false
    private var lastFrameAt: Int64?
    private var onsetSince: Int64?
    private var onsetFrames = 0
    private var scaledSince: Int64?
    private var upNativeSince: Int64?
    private var upRungSince: Int64?
    private var rungChangedAt: Int64?
    private var lastProbeAt: Int64?
    private var probeLeft = 0
    private var probeAcks = 0
    private var probeSamplesBad = false
    private var warmupLeft = 0

    private var skips: [Int64] = []
    private var backlogBadSince: Int64?
    private var wireBase: Double

    private var tabN: [CellKey: Cell] = [:]
    private var tabS: [CellKey: Cell] = [:]
    /// The tablet's slowest single stage, max(decode, tablet - decode): it pipelines decode and
    /// composite, so this (not the whole tablet time) is what must fit the frame budget.
    private var stgN: [CellKey: Cell] = [:]
    private var stgS: [CellKey: Cell] = [:]
    private var encN: [CellKey: Cell] = [:]
    private var encS: [CellKey: Cell] = [:]
    private var bytesN: [CellKey: Cell] = [:]
    private var bytesS: [CellKey: Cell] = [:]

    init(
        fps: Int,
        transport: Transport,
        hasNative: Bool,
        nativeTiles: Int,
        nativeTileMp: Double,
        nativeUntiledMp: Double,
        rungMps: [Double]
    ) {
        let constants = PolicyConstants.Frame(fps: fps, transport: transport)
        self.c = constants
        self.hasNative = hasNative
        self.nativeTiles = nativeTiles
        self.nativeTileMp = nativeTileMp
        self.nativeUntiledMp = nativeUntiledMp
        self.rungMps = rungMps
        self.n = rungMps.count
        self.tiled = hasNative && nativeTiles > 1
        self.rep = hasNative ? .native : .scaled
        self.wireBase = constants.wirePrior
    }

    static func areaClass(_ a: Double) -> Int {
        if a < 0.10 { return 0 }
        if a < 0.25 { return 1 }
        if a < 0.50 { return 2 }
        return 3
    }

    // MARK: - EWMA tables

    private func record(_ table: inout [CellKey: Cell], key: CellKey, _ x: Double) {
        if var cell = table[key] {
            cell.value = cell.value + PolicyConstants.alpha * (x - cell.value)
            cell.samples += 1
            table[key] = cell
        } else {
            table[key] = Cell(value: x, samples: 1)
        }
    }

    private func tabPrior(_ rep: Rep, unit: Int, cls c: Int) -> Double {
        let f = PolicyConstants.areaF[c]
        if rep == .native {
            if tiled { return 10_000.0 * Double(unit) * f }
            return 6_500.0 * nativeUntiledMp * f
        }
        return 6_500.0 * rungMps[unit] * f
    }

    private func encPrior(_ rep: Rep, unit: Int) -> Double {
        if rep == .native {
            if tiled { return 4_000.0 * Double(unit) }
            return 7_300.0 * nativeUntiledMp
        }
        return 7_300.0 * rungMps[unit] + 1_500.0
    }

    private func bytesPrior(_ rep: Rep, unit: Int, cls c: Int) -> Double {
        let f = PolicyConstants.areaF[c]
        if rep == .native {
            if tiled { return 10_000.0 * Double(unit) * f }
            return 25_000.0 * nativeUntiledMp * f
        }
        return 25_000.0 * rungMps[unit] * f
    }

    /// A scaled cell: its own value, else the nearest measured rung, else the prior.
    private func scaled(_ table: [CellKey: Cell], unit: Int, cls: Int?, prior: Double) -> Double {
        let key = CellKey(unit: unit, cls: cls)
        if let cell = table[key], cell.samples >= 3 {
            return cell.value
        }
        var donor: Int?
        var donorDistance: Double?
        for j in 0..<n where j != unit {
            let jcell = table[CellKey(unit: j, cls: cls)]
            guard let jcell, jcell.samples >= 3 else { continue }
            let distance = abs(rungMps[j] - rungMps[unit])
            if let best = donorDistance, distance >= best { continue }
            donor = j
            donorDistance = distance
        }
        guard let donor, let cell = table[CellKey(unit: donor, cls: cls)] else {
            return prior
        }
        return cell.value * rungMps[unit] / rungMps[donor]
    }

    private func predTab(_ rep: Rep, unit: Int, cls c: Int) -> Double {
        if rep == .native {
            if let cell = tabN[CellKey(unit: unit, cls: c)], cell.samples >= 3 {
                return cell.value
            }
            return tabPrior(.native, unit: unit, cls: c)
        }
        return scaled(tabS, unit: unit, cls: c, prior: tabPrior(.scaled, unit: unit, cls: c))
    }

    /// The slowest tablet stage; the whole tablet time is its prior.
    private func predStg(_ rep: Rep, unit: Int, cls c: Int) -> Double {
        if rep == .native {
            if let cell = stgN[CellKey(unit: unit, cls: c)], cell.samples >= 3 {
                return cell.value
            }
            return tabPrior(.native, unit: unit, cls: c)
        }
        return scaled(stgS, unit: unit, cls: c, prior: tabPrior(.scaled, unit: unit, cls: c))
    }

    private func predEnc(_ rep: Rep, unit: Int) -> Double {
        if rep == .native {
            if let cell = encN[CellKey(unit: unit, cls: nil)], cell.samples >= 3 {
                return cell.value
            }
            return encPrior(.native, unit: unit)
        }
        return scaled(encS, unit: unit, cls: nil, prior: encPrior(.scaled, unit: unit))
    }

    private func predBytes(_ rep: Rep, unit: Int, cls c: Int) -> Double {
        if rep == .native {
            if let cell = bytesN[CellKey(unit: unit, cls: c)], cell.samples >= 3 {
                return cell.value
            }
            return bytesPrior(.native, unit: unit, cls: c)
        }
        return scaled(bytesS, unit: unit, cls: c, prior: bytesPrior(.scaled, unit: unit, cls: c))
    }

    private func predLat(_ rep: Rep, unit: Int, cls c: Int) -> Double {
        predEnc(rep, unit: unit) + wireBase
            + predBytes(rep, unit: unit, cls: c) * self.c.usPerByte
            + predTab(rep, unit: unit, cls: c)
    }

    private func allowed(_ rep: Rep, unit: Int, cls c: Int) -> Bool {
        rnd(predStg(rep, unit: unit, cls: c)) <= self.c.tabMax
            && rnd(predEnc(rep, unit: unit)) <= self.c.encMax
            && rnd(predLat(rep, unit: unit, cls: c)) <= self.c.latMax
    }

    private func allowedUp(_ rep: Rep, unit: Int, cls c: Int) -> Bool {
        rnd(predStg(rep, unit: unit, cls: c)) <= self.c.tabUp
            && rnd(predEnc(rep, unit: unit)) <= self.c.encMax
            && rnd(predLat(rep, unit: unit, cls: c)) <= self.c.latMax - 3_000
    }

    private func nativeSustainable(p: Int, cls c: Int) -> Bool {
        rnd(predStg(.native, unit: p, cls: c)) <= self.c.nativeTabMax
            && rnd(predEnc(.native, unit: p)) <= self.c.nativeEncMax
            && rnd(predLat(.native, unit: p, cls: c)) <= self.c.nativeLatMax
    }

    private func switchWorth(p: Int, cls c: Int, rung k: Int, pressure: Bool) -> Bool {
        if pressure { return true }
        let saving = rnd(predLat(.native, unit: p, cls: c)) - rnd(predLat(.scaled, unit: k, cls: c))
        return saving * PolicyConstants.switchHorizonFrames >= PolicyConstants.switchCost
    }

    private func enterScaled(now: Int64, rung: Int) {
        rep = .scaled
        k = rung
        scaledSince = now
        rungChangedAt = now
        onsetSince = nil
        onsetFrames = 0
        upNativeSince = nil
        upRungSince = nil
        warmupLeft = PolicyConstants.switchWarmup
        clearPressure()
    }

    private func enterNative() {
        rep = .native
        scaledSince = nil
        onsetSince = nil
        onsetFrames = 0
        upNativeSince = nil
        upRungSince = nil
        warmupLeft = PolicyConstants.switchWarmup
        clearPressure()
    }

    // MARK: - Pressure

    private func pressure(_ now: Int64) -> Bool {
        skips = skips.filter { now - $0 < PolicyConstants.skipWindow }
        if skips.count >= PolicyConstants.skipMax {
            return true
        }
        if let since = backlogBadSince, now - since >= PolicyConstants.backlogBadUs {
            return true
        }
        return false
    }

    private func clearPressure() {
        skips = []
        backlogBadSince = nil
    }

    // MARK: - Events

    func decide(now: Int64, p: Int, a: Double, unknown: Bool) -> PolicyDecision {
        let c = unknown ? 3 : MotionPolicy.areaClass(a)
        var p = p
        if unknown {
            p = nativeTiles
        }
        if lastProbeAt == nil {
            lastProbeAt = now
        }

        if hasNative, let last = lastFrameAt, now - last >= PolicyConstants.restGap {
            if rep != .native {
                enterNative()
            } else {
                onsetSince = nil
                onsetFrames = 0
            }
            upNativeSince = nil
            probeLeft = 0
        }
        lastFrameAt = now

        if !hasNative && !started {
            started = true
            enterScaled(now: now, rung: 0)
            return PolicyDecision(rep: .scaled, rung: 0, reason: "onset")
        }

        if probeLeft > 0 {
            probeLeft -= 1
            if probeSamplesBad {
                probeLeft = 0
                rep = .scaled
                warmupLeft = PolicyConstants.switchWarmup
                return PolicyDecision(rep: .scaled, rung: k, reason: "probeFailed")
            }
            if probeLeft == 0 {
                if nativeSustainable(p: p, cls: c) {
                    enterNative()
                    return PolicyDecision(rep: .native, rung: nil, reason: "probeOk")
                }
                rep = .scaled
                warmupLeft = PolicyConstants.switchWarmup
                return PolicyDecision(rep: .scaled, rung: k, reason: "probeEnd")
            }
            return PolicyDecision(rep: .native, rung: nil, reason: "probe")
        }

        if rep == .native {
            let pressure = pressure(now)
            let heavy = unknown || a >= PolicyConstants.onsetMinArea
            let overloaded = pressure || !nativeSustainable(p: p, cls: c)
            if !heavy || !overloaded {
                onsetSince = nil
                onsetFrames = 0
                return PolicyDecision(rep: .native, rung: nil, reason: "fits")
            }
            var rung = n - 1
            for r in 0..<n where allowed(.scaled, unit: r, cls: c) {
                rung = r
                break
            }
            if !switchWorth(p: p, cls: c, rung: rung, pressure: pressure) {
                onsetSince = nil
                onsetFrames = 0
                return PolicyDecision(rep: .native, rung: nil, reason: "near")
            }
            if onsetSince == nil {
                onsetSince = now
                onsetFrames = 1
            } else {
                onsetFrames += 1
            }
            if now - (onsetSince ?? now) < PolicyConstants.onsetDwell
                || onsetFrames < PolicyConstants.onsetMinFrames {
                return PolicyDecision(rep: .native, rung: nil, reason: "dwell")
            }
            enterScaled(now: now, rung: rung)
            return PolicyDecision(rep: .scaled, rung: k, reason: "onset")
        }

        let pressure = pressure(now)
        let measured: Double
        if let cell = stgS[CellKey(unit: k, cls: c)], cell.samples >= 3 {
            measured = cell.value
        } else {
            measured = predStg(.scaled, unit: k, cls: c)
        }
        if (pressure || rnd(measured) > self.c.tabMax
            || rnd(predEnc(.scaled, unit: k)) > self.c.encMax)
            && k < n - 1
            && now - (rungChangedAt ?? 0) >= PolicyConstants.downGap {
            k += 1
            rungChangedAt = now
            upNativeSince = nil
            upRungSince = nil
            warmupLeft = PolicyConstants.switchWarmup
            clearPressure()
            return PolicyDecision(rep: .scaled, rung: k, reason: "down")
        }

        let canLeaveScaled = scaledSince.map { now - $0 >= PolicyConstants.minDwellScaled } ?? true
        if hasNative && canLeaveScaled && !unknown && a < PolicyConstants.onsetMinArea {
            if upNativeSince == nil {
                upNativeSince = now
            }
            if now - (upNativeSince ?? now) >= PolicyConstants.holdUpNative {
                enterNative()
                return PolicyDecision(rep: .native, rung: nil, reason: "motionEnded")
            }
        } else {
            upNativeSince = nil
        }

        if k > 0 && allowedUp(.scaled, unit: k - 1, cls: c)
            && now - (rungChangedAt ?? 0) >= PolicyConstants.minDwellRung {
            if upRungSince == nil {
                upRungSince = now
            }
            if now - (upRungSince ?? now) >= PolicyConstants.holdUpRung {
                k -= 1
                rungChangedAt = now
                upRungSince = nil
                warmupLeft = PolicyConstants.switchWarmup
                clearPressure()
                return PolicyDecision(rep: .scaled, rung: k, reason: "up")
            }
        } else {
            upRungSince = nil
        }

        if hasNative && canLeaveScaled && !unknown && a < PolicyConstants.probeMaxArea
            && now - (lastProbeAt ?? 0) >= self.c.probeInterval
            && Double(rnd(predStg(.native, unit: p, cls: c))) <= 1.3 * Double(self.c.nativeTabMax) {
            lastProbeAt = now
            probeLeft = PolicyConstants.probeFrames
            probeAcks = 0
            probeSamplesBad = false
            warmupLeft = PolicyConstants.switchWarmup
            return PolicyDecision(rep: .native, rung: nil, reason: "probe")
        }
        return PolicyDecision(rep: .scaled, rung: k, reason: "hold")
    }

    /// Whether the next decision starts from native (native now, or a rest gap will return
    /// it there). Read-only; for callers that refine inputs only at an onset.
    func startsNative(now: Int64) -> Bool {
        guard hasNative, probeLeft == 0 else { return false }
        if rep == .native { return true }
        if let last = lastFrameAt, now - last >= PolicyConstants.restGap { return true }
        return false
    }

    /// Flight-recorder view of the predictions behind a decision; reads state, changes nothing.
    /// `[tab, enc, lat, stage]` in µs for native at `p` tiles and for every rung, at class `cls`.
    func explainJSON(p: Int, cls: Int, unknown: Bool) -> String {
        let pu = unknown ? nativeTiles : p
        func triple(_ rep: Rep, _ unit: Int) -> String {
            "[\(rnd(predTab(rep, unit: unit, cls: cls))),\(rnd(predEnc(rep, unit: unit))),\(rnd(predLat(rep, unit: unit, cls: cls))),\(rnd(predStg(rep, unit: unit, cls: cls)))]"
        }
        let native = hasNative ? triple(.native, pu) : "null"
        let rungs = (0..<n).map { triple(.scaled, $0) }.joined(separator: ",")
        let skipsNow = skips.count
        return "\"pN\":\(native),\"pS\":[\(rungs)],\"wire\":\(rnd(wireBase)),\"skips\":\(skipsNow),\"blBad\":\(backlogBadSince != nil)"
    }

    /// The fixed budgets, for the recorder's pipeline line.
    var budgetsJSON: String {
        "\"tabMax\":\(c.tabMax),\"tabUp\":\(c.tabUp),\"encMax\":\(c.encMax),\"latMax\":\(c.latMax)"
    }

    func onEncoded(rep: Rep, unit: Int, encodeUs: Int64, bytes _: Int64) {
        let key = CellKey(unit: unit, cls: nil)
        if rep == .native {
            record(&encN, key: key, Double(encodeUs))
        } else {
            record(&encS, key: key, Double(encodeUs))
        }
    }

    /// `clean` is false for a keyframe or a frame sent after a pause of at least `restGap`:
    /// it says nothing about steady motion cost, so it doesn't feed the tables. `decodeUs`
    /// (nil when unknown) splits the tablet time into its two pipelined stages.
    func onAck(now: Int64, rep: Rep, unit: Int, cls: Int, tabletUs: Int64, turnaroundUs: Int64, bytes: Int64, clean: Bool = true, decodeUs: Int64? = nil) {
        let stage = decodeUs.map { max($0, tabletUs - $0) } ?? tabletUs
        let isCurrent = rep == self.rep || (probeLeft > 0 && rep == .native)
        if clean && isCurrent {
            if warmupLeft > 0 {
                warmupLeft -= 1
            } else {
                let key = CellKey(unit: unit, cls: cls)
                if rep == .native {
                    record(&tabN, key: key, Double(tabletUs))
                    record(&stgN, key: key, Double(stage))
                    record(&bytesN, key: key, Double(bytes))
                } else {
                    record(&tabS, key: key, Double(tabletUs))
                    record(&stgS, key: key, Double(stage))
                    record(&bytesS, key: key, Double(bytes))
                }
                let wireUs = max(0, turnaroundUs - tabletUs)
                let target = Double(wireUs) - Double(bytes) * self.c.usPerByte
                wireBase = max(0.0, wireBase + PolicyConstants.alpha * (target - wireBase))
            }
        }
        if probeLeft > 0 && rep == .native {
            probeAcks += 1
            if probeAcks > PolicyConstants.probeSkip
                && (stage > self.c.nativeTabMax || turnaroundUs > self.c.nativeLatMax) {
                probeSamplesBad = true
            }
        }
    }

    func onSkip(now: Int64) {
        skips.append(now)
    }

    func onBacklog(now: Int64, bytes: Int64) {
        if bytes > PolicyConstants.backlogBad {
            if backlogBadSince == nil {
                backlogBadSince = now
            }
        } else {
            backlogBadSince = nil
        }
    }
}
