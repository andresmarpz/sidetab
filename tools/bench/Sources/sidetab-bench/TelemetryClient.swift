import Foundation
import Darwin

struct TelemetryHello {
    let transport: String
    let peer: String
    let widthPx: Int
    let heightPx: Int
    let tilesX: Int
    let tilesY: Int
    let fps: Int
    let bitrateMbps: Double
    let lossless: Bool
    let idleRefresh: Bool
    let displayHz: Int
}

struct SyncSample {
    let hostSendUs: UInt64
    let tabletUs: UInt64
    let hostRecvUs: UInt64
    let rttUs: UInt64

    /// tabletUs - hostMidUs; so hostUs = tabletUs - offsetUs
    var offsetUs: Double {
        let hostMid = 0.5 * (Double(hostSendUs) + Double(hostRecvUs))
        return Double(tabletUs) - hostMid
    }
}

struct SentEvent {
    let pts: UInt64
    let scPtsUs: UInt64
    let capUs: UInt64
    let encStartUs: UInt64
    let cutDoneUs: UInt64
    let encDoneUs: UInt64
    let sendStartUs: UInt64
    let sendDoneUs: UInt64
    let bytes: Int
    let wireBytes: Int
    let dirtyBytes: Int
    let mask: Int
    let key: Bool
    let blFrames: Int
    let blBytes: Int
    /// Hybrid engine: representation in use for this frame ("n" = native, "s0".."s3" = scaled).
    let rep: String
    /// Hybrid engine: raw `scaleUs` from the sent line; 0 when absent.
    let scaleUs: UInt64
}

/// A hybrid-engine representation switch between frames.
struct SwitchEvent {
    let tsUs: UInt64
    let from: String
    let to: String
    let reason: String
}

struct PresEvent {
    let pts: UInt64
    let ackRecvUs: UInt64
    let tabPresentUs: UInt64
    let tabRecvFirstUs: UInt64
    let recvSpanUs: UInt64
    let inputWaitUs: UInt64
    let decodeUs: UInt64
    let presentHoldUs: UInt64
    let tabDrop: UInt64
    let tabInc: UInt64
    let inc: Bool
    let key: Bool
    let late: Bool
    let flags: Int
    let tilesPres: Int
    let tilesExp: Int
    let inFlight: Int

    /// PRESENTED flags bit 7: a front-buffer copy showed this frame.
    var front: Bool { flags & 0x80 != 0 }
}

struct RegionEvent {
    let pts: UInt64
    let copies: Int
    let copyPixels: Int
    let compBytes: Int
    let detected: Bool
}

struct StillEvent {
    let tsUs: UInt64
    let pts: UInt64
    let rects: Int
    let bytes: Int
    let wireBytes: Int
    let captureUs: UInt64
    let encodeUs: UInt64
    let blFrames: Int
    let blBytes: Int
}

struct SkipEvent {
    let tsUs: UInt64
    let reason: String
    let count: Int
    let blFrames: Int
    let blBytes: Int
    let pendingSets: Int
}

struct KeyframeEvent {
    let tsUs: UInt64
    let pts: UInt64
    let reason: String
    let bytes: Int
}

struct PingEvent {
    let tsUs: UInt64
    let rttMs: Double
}

struct CapEvent {
    let ptsUs: UInt64
    let dispUs: UInt64
    let cbUs: UInt64
}

struct DropEvent {
    let tsUs: UInt64
    let pts: UInt64
    let reason: String
}

final class TelemetryClient {
    private let socketPath: String
    private var fd: Int32 = -1
    private var readThread: Thread?
    private let lock = NSLock()
    private var running = false
    private var rawLines: [String] = []
    private var saveRaw = false

    private(set) var hello: TelemetryHello?
    private var syncs: [SyncSample] = []
    private var sents: [SentEvent] = []
    private var presents: [PresEvent] = []
    private var stills: [StillEvent] = []
    private var regions: [RegionEvent] = []
    private var skips: [SkipEvent] = []
    private var keyframes: [KeyframeEvent] = []
    private var pings: [PingEvent] = []
    private var drops: [DropEvent] = []
    private var switches: [SwitchEvent] = []
    private var caps: [UInt64: CapEvent] = [:]
    /// Client-side cursor draws reported by the tablet: host sample time, tablet draw time.
    private var cursorDraws: [(sampleUs: UInt64, tabDrawUs: UInt64)] = []

    init(socketPath: String, saveRaw: Bool = false) {
        self.socketPath = socketPath
        self.saveRaw = saveRaw
    }

    func connect() throws {
        let s = socket(AF_UNIX, SOCK_STREAM, 0)
        guard s >= 0 else {
            throw NSError(domain: "Telemetry", code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "socket() failed"])
        }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
        let bytes = Array(socketPath.utf8)
        guard bytes.count < maxLen else {
            close(s)
            throw NSError(domain: "Telemetry", code: 1, userInfo: [NSLocalizedDescriptionKey: "socket path too long"])
        }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: UInt8.self, capacity: maxLen) { dst in
                for i in 0..<bytes.count { dst[i] = bytes[i] }
                dst[bytes.count] = 0
            }
        }
        let res = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.connect(s, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard res == 0 else {
            let err = errno
            close(s)
            throw NSError(domain: "Telemetry", code: Int(err), userInfo: [NSLocalizedDescriptionKey: "connect(\(socketPath)) failed: \(String(cString: strerror(err)))"])
        }
        self.fd = s
        self.running = true
        let thread = Thread { [weak self] in
            self?.readLoop()
        }
        thread.name = "bench-telemetry-read"
        self.readThread = thread
        thread.start()
    }

    func sendCommand(_ cmd: String) {
        guard fd >= 0 else { return }
        let line = cmd.hasSuffix("\n") ? cmd : (cmd + "\n")
        let bytes = Array(line.utf8)
        bytes.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            _ = Darwin.write(fd, base, raw.count)
        }
    }

    func closeConnection() {
        lock.lock()
        running = false
        let currentFD = fd
        fd = -1
        lock.unlock()
        if currentFD >= 0 {
            shutdown(currentFD, SHUT_RDWR)
            close(currentFD)
        }
    }

    func resetWindowData() {
        lock.lock()
        sents.removeAll()
        presents.removeAll()
        stills.removeAll()
        skips.removeAll()
        keyframes.removeAll()
        pings.removeAll()
        drops.removeAll()
        switches.removeAll()
        caps.removeAll()
        cursorDraws.removeAll()
        lock.unlock()
    }

    func syncCount() -> Int {
        lock.lock()
        let c = syncs.count
        lock.unlock()
        return c
    }

    func writeRawTrace(to path: String) throws {
        lock.lock()
        let joined = rawLines.joined(separator: "\n") + "\n"
        lock.unlock()
        try joined.write(toFile: path, atomically: true, encoding: .utf8)
    }

    private func readLoop() {
        var buf = [UInt8](repeating: 0, count: 65536)
        var pending = Data()
        while true {
            let currentFD: Int32
            lock.lock()
            let active = running
            currentFD = fd
            lock.unlock()
            if !active || currentFD < 0 { break }

            let n = Darwin.read(currentFD, &buf, buf.count)
            if n > 0 {
                pending.append(contentsOf: buf[0..<n])
                while let nl = pending.firstIndex(of: 0x0A) {
                    let lineData = pending[pending.startIndex..<nl]
                    pending.removeSubrange(pending.startIndex...nl)
                    if !lineData.isEmpty {
                        handleLine(Data(lineData))
                    }
                }
            } else if n < 0 && errno == EINTR {
                continue
            } else {
                break
            }
        }
    }

    private func handleLine(_ data: Data) {
        if saveRaw, let str = String(data: data, encoding: .utf8) {
            lock.lock()
            rawLines.append(str)
            lock.unlock()
        }
        guard let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let t = obj["t"] as? String else { return }

        func u64(_ k: String) -> UInt64 { (obj[k] as? NSNumber)?.uint64Value ?? 0 }
        func int(_ k: String) -> Int { (obj[k] as? NSNumber)?.intValue ?? 0 }
        func dbl(_ k: String) -> Double { (obj[k] as? NSNumber)?.doubleValue ?? 0 }
        func bool(_ k: String) -> Bool { (obj[k] as? NSNumber)?.boolValue ?? false }
        func str(_ k: String) -> String { (obj[k] as? String) ?? "" }

        lock.lock()
        switch t {
        case "hello":
            hello = TelemetryHello(
                transport: str("transport"),
                peer: str("peer"),
                widthPx: int("widthPx"),
                heightPx: int("heightPx"),
                tilesX: int("tilesX"),
                tilesY: int("tilesY"),
                fps: int("fps"),
                bitrateMbps: dbl("bitrateMbps"),
                lossless: bool("lossless"),
                idleRefresh: bool("idleRefresh"),
                displayHz: int("displayHz")
            )
        case "sync":
            syncs.append(SyncSample(
                hostSendUs: u64("hostSendUs"),
                tabletUs: u64("tabletUs"),
                hostRecvUs: u64("hostRecvUs"),
                rttUs: u64("rttUs")
            ))
        case "sent":
            sents.append(SentEvent(
                pts: u64("pts"),
                scPtsUs: u64("scPtsUs"),
                capUs: u64("capUs"),
                encStartUs: u64("encStartUs"),
                cutDoneUs: u64("cutDoneUs"),
                encDoneUs: u64("encDoneUs"),
                sendStartUs: u64("sendStartUs"),
                sendDoneUs: u64("sendDoneUs"),
                bytes: int("bytes"),
                wireBytes: int("wireBytes"),
                dirtyBytes: int("dirtyBytes"),
                mask: int("mask"),
                key: bool("key"),
                blFrames: int("blFrames"),
                blBytes: int("blBytes"),
                rep: str("rep").isEmpty ? "n" : str("rep"),
                scaleUs: u64("scaleUs")
            ))
        case "pres":
            presents.append(PresEvent(
                pts: u64("pts"),
                ackRecvUs: u64("ackRecvUs"),
                tabPresentUs: u64("tabPresentUs"),
                tabRecvFirstUs: u64("tabRecvFirstUs"),
                recvSpanUs: u64("recvSpanUs"),
                inputWaitUs: u64("inputWaitUs"),
                decodeUs: u64("decodeUs"),
                presentHoldUs: u64("presentHoldUs"),
                tabDrop: u64("tabDrop"),
                tabInc: u64("tabInc"),
                inc: bool("inc"),
                key: bool("key"),
                late: bool("late"),
                flags: int("flags"),
                tilesPres: int("tilesPres"),
                tilesExp: int("tilesExp"),
                inFlight: int("inFlight")
            ))
        case "region":
            regions.append(RegionEvent(
                pts: u64("pts"),
                copies: int("copies"),
                copyPixels: int("copyPx"),
                compBytes: int("compBytes"),
                detected: obj["copies"] != nil
            ))
        case "still":
            stills.append(StillEvent(
                tsUs: u64("tsUs"),
                pts: u64("pts"),
                rects: int("rects"),
                bytes: int("bytes"),
                wireBytes: int("wireBytes"),
                captureUs: u64("captureUs"),
                encodeUs: u64("encodeUs"),
                blFrames: int("blFrames"),
                blBytes: int("blBytes")
            ))
        case "skip":
            skips.append(SkipEvent(
                tsUs: u64("tsUs"),
                reason: str("reason"),
                count: int("count"),
                blFrames: int("blFrames"),
                blBytes: int("blBytes"),
                pendingSets: int("pendingSets")
            ))
        case "keyframe":
            keyframes.append(KeyframeEvent(
                tsUs: u64("tsUs"),
                pts: u64("pts"),
                reason: str("reason"),
                bytes: int("bytes")
            ))
        case "ping":
            pings.append(PingEvent(tsUs: u64("tsUs"), rttMs: dbl("rttMs")))
        case "cap":
            let ev = CapEvent(ptsUs: u64("ptsUs"), dispUs: u64("dispUs"), cbUs: u64("cbUs"))
            caps[ev.ptsUs] = ev
        case "curp":
            cursorDraws.append((sampleUs: u64("sampleUs"), tabDrawUs: u64("tabDrawUs")))
        case "drop":
            drops.append(DropEvent(tsUs: u64("tsUs"), pts: u64("pts"), reason: str("reason")))
        case "switch":
            switches.append(SwitchEvent(tsUs: u64("tsUs"), from: str("from"), to: str("to"), reason: str("reason")))
        default:
            break
        }
        lock.unlock()
    }

    func summarize(
        windowStartUs: UInt64,
        windowEndUs: UInt64,
        motionSeconds: Double,
        sfRows: [SurfaceFlingerSampler.Row] = [],
        onsetOnsetsUs: [UInt64] = [],
        onsetStopsUs: [UInt64] = [],
        inputEventsUs: [UInt64] = []
    ) -> BenchSummary {
        lock.lock()
        let curHello = hello
        let curSyncs = syncs
        let curSents = sents
        let curPresents = presents
        let curStills = stills
        let curRegions = regions
        let curSkips = skips
        let curKeyframes = keyframes
        let curPings = pings
        let curDrops = drops
        let curSwitches = switches
        let curCaps = caps
        lock.unlock()

        // SurfaceFlinger rows: by exact desired time (builds that release with the stream pts)
        // and sorted by desired time (builds that release with a tablet-clock timestamp).
        var sfByDesired: [Int64: [Int64]] = [:]
        for r in sfRows { sfByDesired[r.desiredNs, default: []].append(r.actualNs) }
        let sfSorted = sfRows.sorted { $0.desiredNs < $1.desiredNs }
        func scanoutUs(pts: UInt64, releaseUs: UInt64) -> Double? {
            if let exact = sfByDesired[Int64(pts) * 1000], let m = exact.max() { return Double(m) / 1000.0 }
            guard !sfSorted.isEmpty else { return nil }
            let lo = Int64(releaseUs) * 1000 - 8_000_000
            let hi = Int64(releaseUs) * 1000 + 200_000
            var l = 0, h = sfSorted.count
            while l < h { let mid = (l + h) / 2; if sfSorted[mid].desiredNs < lo { l = mid + 1 } else { h = mid } }
            var best: Int64?
            var i = l
            while i < sfSorted.count, sfSorted[i].desiredNs <= hi {
                best = max(best ?? sfSorted[i].actualNs, sfSorted[i].actualNs)
                i += 1
            }
            return best.map { Double($0) / 1000.0 }
        }

        // Use min-RTT sync samples (lowest 25% of RTTs, at least 1) for clock offset.
        // If we have syncs both before and after the run, also compute linear drift!
        let validSyncs = curSyncs.filter { $0.rttUs > 0 && $0.rttUs < 500_000 }
        let sortedByRtt = validSyncs.sorted { $0.rttUs < $1.rttUs }
        let minRttUs = sortedByRtt.first?.rttUs ?? 0
        let bestSyncs = Array(sortedByRtt.prefix(max(1, min(6, sortedByRtt.count))))
        let clockOffsetUs: Double
        if bestSyncs.isEmpty {
            clockOffsetUs = 0
        } else {
            let sortedOffsets = bestSyncs.map(\.offsetUs).sorted()
            clockOffsetUs = sortedOffsets[sortedOffsets.count / 2]
        }

        // Filter sent frames captured within [windowStartUs, windowEndUs]
        let windowSents = curSents.filter { $0.capUs >= windowStartUs && $0.capUs <= windowEndUs }
        var sentByPts: [UInt64: SentEvent] = [:]
        sentByPts.reserveCapacity(windowSents.count)
        for s in windowSents { sentByPts[s.pts] = s }

        // Join presents with sent frames
        var matchedPresents: [(SentEvent, PresEvent)] = []
        var lateDrops = 0
        var incCount = 0
        var minTabDrop: UInt64?
        var maxTabDrop: UInt64?
        var minTabInc: UInt64?
        var maxTabInc: UInt64?

        for p in curPresents {
            if p.late {
                if sentByPts[p.pts] != nil { lateDrops += 1 }
                continue
            }
            guard let s = sentByPts[p.pts] else { continue }
            matchedPresents.append((s, p))
            if p.inc { incCount += 1 }
            if minTabDrop == nil { minTabDrop = p.tabDrop }
            maxTabDrop = max(maxTabDrop ?? p.tabDrop, p.tabDrop)
            if minTabInc == nil { minTabInc = p.tabInc }
            maxTabInc = max(maxTabInc ?? p.tabInc, p.tabInc)
        }

        // Sort matched by tabletPresentUs for present-interval jitter
        let sortedMatched = matchedPresents.sorted { $0.1.tabPresentUs < $1.1.tabPresentUs }

        var e2eMs: [Double] = []
        var e2eAckMs: [Double] = []
        var scToCapMs: [Double] = []
        var capToEncStartMs: [Double] = []
        var cutMs: [Double] = []
        var encodeMs: [Double] = []
        var encToSendDoneMs: [Double] = []
        var wireMs: [Double] = []
        var recvSpanMs: [Double] = []
        var inputWaitMs: [Double] = []
        var decodeMs: [Double] = []
        var presentHoldMs: [Double] = []
        var presentIntervalsMs: [Double] = []
        var blFramesArr: [Double] = []
        var blBytesArr: [Double] = []
        var frameBytesArr: [Double] = []
        var inFlightArr: [Double] = []
        var dispToCbMs: [Double] = []
        var releaseToScanoutMs: [Double] = []
        var glassMs: [Double] = []

        // Same stages split by hybrid representation ("n", "s0".."s3").
        var repE2E: [String: [Double]] = [:]
        var repScToCap: [String: [Double]] = [:]
        var repCapToEncStart: [String: [Double]] = [:]
        var repCut: [String: [Double]] = [:]
        var repEncode: [String: [Double]] = [:]
        var repEncToSendDone: [String: [Double]] = [:]
        var repWire: [String: [Double]] = [:]
        var repRecvSpan: [String: [Double]] = [:]
        var repInputWait: [String: [Double]] = [:]
        var repDecode: [String: [Double]] = [:]
        var repHold: [String: [Double]] = [:]
        var repGlass: [String: [Double]] = [:]

        var prevPresentUs: UInt64?
        var over100 = 0
        var over150 = 0
        var over50 = 0
        var over80 = 0
        var frontFrames = 0
        // Shared-buffer frames are visible when the GPU finishes the copy; the average wait to
        // the middle of the panel is half a refresh (spec 02 §7). Real footage comes with run C.
        let halfRefreshMs = 500.0 / Double(max(1, curHello?.displayHz ?? 60))

        for (s, p) in sortedMatched {
            let mappedPresentUs = Double(p.tabPresentUs) - clockOffsetUs
            let e2e = (mappedPresentUs - Double(s.capUs)) / 1000.0
            let ackE2e = (Double(Int64(p.ackRecvUs) - Int64(s.capUs)) - Double(minRttUs) * 0.5) / 1000.0
            e2eMs.append(e2e)
            repE2E[s.rep, default: []].append(e2e)
            e2eAckMs.append(ackE2e)
            if e2e > 50.0 { over50 += 1 }
            if e2e > 80.0 { over80 += 1 }
            if e2e > 100.0 { over100 += 1 }
            if e2e > 150.0 { over150 += 1 }

            let cap = curCaps[s.scPtsUs]
            if let cap, cap.dispUs > 0, cap.cbUs >= cap.dispUs, cap.cbUs - cap.dispUs < 500_000 {
                dispToCbMs.append(Double(cap.cbUs - cap.dispUs) / 1000.0)
            }
            let startUs = (cap?.dispUs ?? 0) > 0 ? Double(cap!.dispUs) : Double(s.capUs)
            if p.front {
                frontFrames += 1
                let glass = (mappedPresentUs - startUs) / 1000.0 + halfRefreshMs
                glassMs.append(glass)
                repGlass[s.rep, default: []].append(glass)
            } else if let scan = scanoutUs(pts: p.pts, releaseUs: p.tabPresentUs), scan >= Double(p.tabPresentUs) {
                releaseToScanoutMs.append((scan - Double(p.tabPresentUs)) / 1000.0)
                let glass = (scan - clockOffsetUs - startUs) / 1000.0
                glassMs.append(glass)
                repGlass[s.rep, default: []].append(glass)
            }
            if s.capUs >= s.scPtsUs && (s.capUs - s.scPtsUs) < 500_000 {
                scToCapMs.append(Double(s.capUs - s.scPtsUs) / 1000.0)
                repScToCap[s.rep, default: []].append(Double(s.capUs - s.scPtsUs) / 1000.0)
            }
            if s.encStartUs >= s.capUs {
                capToEncStartMs.append(Double(s.encStartUs - s.capUs) / 1000.0)
                repCapToEncStart[s.rep, default: []].append(Double(s.encStartUs - s.capUs) / 1000.0)
            }
            if s.cutDoneUs >= s.encStartUs {
                cutMs.append(Double(s.cutDoneUs - s.encStartUs) / 1000.0)
                repCut[s.rep, default: []].append(Double(s.cutDoneUs - s.encStartUs) / 1000.0)
            }
            if s.encDoneUs >= s.cutDoneUs {
                encodeMs.append(Double(s.encDoneUs - s.cutDoneUs) / 1000.0)
                repEncode[s.rep, default: []].append(Double(s.encDoneUs - s.cutDoneUs) / 1000.0)
            }
            if s.sendDoneUs >= s.encDoneUs {
                encToSendDoneMs.append(Double(s.sendDoneUs - s.encDoneUs) / 1000.0)
                repEncToSendDone[s.rep, default: []].append(Double(s.sendDoneUs - s.encDoneUs) / 1000.0)
            }
            if p.tabRecvFirstUs > 0 {
                let mappedRecvFirstUs = Double(p.tabRecvFirstUs) - clockOffsetUs
                wireMs.append((mappedRecvFirstUs - Double(s.sendStartUs)) / 1000.0)
                repWire[s.rep, default: []].append((mappedRecvFirstUs - Double(s.sendStartUs)) / 1000.0)
            }
            recvSpanMs.append(Double(p.recvSpanUs) / 1000.0)
            inputWaitMs.append(Double(p.inputWaitUs) / 1000.0)
            decodeMs.append(Double(p.decodeUs) / 1000.0)
            presentHoldMs.append(Double(p.presentHoldUs) / 1000.0)
            repRecvSpan[s.rep, default: []].append(Double(p.recvSpanUs) / 1000.0)
            repInputWait[s.rep, default: []].append(Double(p.inputWaitUs) / 1000.0)
            repDecode[s.rep, default: []].append(Double(p.decodeUs) / 1000.0)
            repHold[s.rep, default: []].append(Double(p.presentHoldUs) / 1000.0)
            blFramesArr.append(Double(s.blFrames))
            blBytesArr.append(Double(s.blBytes))
            frameBytesArr.append(Double(s.bytes))
            inFlightArr.append(Double(p.inFlight))

            if let prev = prevPresentUs, p.tabPresentUs > prev {
                presentIntervalsMs.append(Double(p.tabPresentUs - prev) / 1000.0)
            }
            prevPresentUs = p.tabPresentUs
        }

        let windowStills = curStills.filter { $0.tsUs >= windowStartUs && $0.tsUs <= windowEndUs }
        let stillBytes = windowStills.reduce(0) { $0 + $1.bytes }
        let stillWireBytes = windowStills.reduce(0) { $0 + $1.wireBytes }
        let stillRects = windowStills.reduce(0) { $0 + $1.rects }

        let windowSkips = curSkips.filter { $0.tsUs >= windowStartUs && $0.tsUs <= windowEndUs }
        var skipByReason: [String: Int] = [:]
        for sk in windowSkips { skipByReason[sk.reason, default: 0] += sk.count }

        let windowKeyframes = curKeyframes.filter { $0.tsUs >= windowStartUs && $0.tsUs <= windowEndUs }
        var kfByReason: [String: Int] = [:]
        for kf in windowKeyframes { kfByReason[kf.reason, default: 0] += 1 }

        let windowDrops = curDrops.filter { $0.tsUs >= windowStartUs && $0.tsUs <= windowEndUs }
        let windowPings = curPings.filter { $0.tsUs >= windowStartUs && $0.tsUs <= windowEndUs && $0.rttMs > 0 }
        let allRtts = windowPings.map(\.rttMs) + validSyncs.map { Double($0.rttUs) / 1000.0 }

        let tabDropDelta = (maxTabDrop ?? 0) >= (minTabDrop ?? 0) ? Int((maxTabDrop ?? 0) - (minTabDrop ?? 0)) : 0
        let tabIncDelta = (maxTabInc ?? 0) >= (minTabInc ?? 0) ? Int((maxTabInc ?? 0) - (minTabInc ?? 0)) : 0

        // Unpresented = frames sent (excluding last 250ms tail) that never got a PRESENTED report
        let presentedPts = Set(matchedPresents.map { $0.0.pts })
        let tailCutoff = windowEndUs > 250_000 ? (windowEndUs - 250_000) : windowEndUs
        let unpresented = windowSents.filter { $0.capUs <= tailCutoff && !presentedPts.contains($0.pts) }.count

        // Count captures, not messages: with regions one capture can be acked twice (REGION P
        // and video P+1), and settle/refresh REGIONs carry the last capture's capUs. Unique capUs
        // is the true frame rate (Neon's uFPS).
        let uniquePresented = Set(matchedPresents.map { $0.0.capUs }).count
        let uniqueSent = Set(windowSents.map { $0.capUs }).count
        let deliveredFps = motionSeconds > 0 ? Double(uniquePresented) / motionSeconds : 0
        let sentFps = motionSeconds > 0 ? Double(uniqueSent) / motionSeconds : 0
        // Every complete SCK callback in the window: captures minus sent captures is what the Mac
        // dropped (skips, coalescing, governor, no change); sent minus presented is the tablet's.
        let capturedFrames = curCaps.values.filter { $0.cbUs >= windowStartUs && $0.cbUs <= windowEndUs }.count
        let captureFps = motionSeconds > 0 ? Double(capturedFrames) / motionSeconds : 0
        let videoMbps = motionSeconds > 0 ? Double(windowSents.reduce(0) { $0 + $1.wireBytes }) * 8.0 / motionSeconds / 1_000_000.0 : 0

        // Hybrid reps: frame counts and the same stages per representation.
        func repRank(_ rep: String) -> Int {
            switch rep {
            case "n": return 0
            case "s0": return 1
            case "s1": return 2
            case "s2": return 3
            case "s3": return 4
            default: return 5
            }
        }
        var repFrameCounts: [String: Int] = [:]
        var scaleByRep: [String: [Double]] = [:]
        for s in windowSents {
            repFrameCounts[s.rep, default: 0] += 1
            if s.scaleUs > 0 { scaleByRep[s.rep, default: []].append(Double(s.scaleUs)) }
        }
        let repStats = repFrameCounts.keys.sorted { repRank($0) < repRank($1) }.map { rep in
            RepStats(
                rep: rep,
                frames: repFrameCounts[rep] ?? 0,
                scale: DistStats(scaleByRep[rep] ?? []),
                e2e: DistStats(repE2E[rep] ?? []),
                glass: DistStats(repGlass[rep] ?? []),
                scToCap: DistStats(repScToCap[rep] ?? []),
                capToEncStart: DistStats(repCapToEncStart[rep] ?? []),
                cut: DistStats(repCut[rep] ?? []),
                encode: DistStats(repEncode[rep] ?? []),
                encToSendDone: DistStats(repEncToSendDone[rep] ?? []),
                wire: DistStats(repWire[rep] ?? []),
                recvSpan: DistStats(repRecvSpan[rep] ?? []),
                inputWait: DistStats(repInputWait[rep] ?? []),
                decode: DistStats(repDecode[rep] ?? []),
                hold: DistStats(repHold[rep] ?? [])
            )
        }
        let allClassic = !repFrameCounts.isEmpty && repFrameCounts.count == 1 && repFrameCounts["n"] != nil
        let anyScale = repStats.contains { $0.scale.count > 0 }

        // Representation switches, and how often they reverse direction within 3 s.
        let windowSwitches = curSwitches.filter { $0.tsUs >= windowStartUs && $0.tsUs <= windowEndUs }
            .sorted { $0.tsUs < $1.tsUs }
        var oscillations = 0
        if windowSwitches.count >= 2 {
            for i in 1..<windowSwitches.count {
                let a = windowSwitches[i - 1]
                let b = windowSwitches[i]
                let dirA = repRank(a.to) - repRank(a.from)
                let dirB = repRank(b.to) - repRank(b.from)
                if dirA != 0, dirB != 0, (dirA > 0) != (dirB > 0), b.tsUs - a.tsUs <= 3_000_000 {
                    oscillations += 1
                }
            }
        }

        // Onset frames: the first captured frame after each motion onset, with its glass time.
        let onsets = onsetOnsetsUs.sorted()
        let matchedByCap = matchedPresents.sorted { $0.0.capUs < $1.0.capUs }
        var onsetE2EMs: [Double] = []
        var onsetGlassMs: [Double] = []
        for onset in onsets where onset >= windowStartUs && onset <= windowEndUs {
            guard let (s, p) = matchedByCap.first(where: { $0.0.capUs >= onset && $0.0.capUs - onset <= 250_000 }) else { continue }
            let mappedPresentUs = Double(p.tabPresentUs) - clockOffsetUs
            onsetE2EMs.append((mappedPresentUs - Double(s.capUs)) / 1000.0)
            let cap = curCaps[s.scPtsUs]
            if let scan = scanoutUs(pts: p.pts, releaseUs: p.tabPresentUs), scan >= Double(p.tabPresentUs) {
                let startUs = (cap?.dispUs ?? 0) > 0 ? Double(cap!.dispUs) : Double(s.capUs)
                onsetGlassMs.append((scan - clockOffsetUs - startUs) / 1000.0)
            }
        }

        // Input -> glass: each workload event (a keystroke) to the scan-out of the first frame
        // the Mac composited after it. Unlike glass, this includes the wait for the composite.
        var inputGlassMs: [Double] = []
        let byDisp: [(dispUs: UInt64, scan: Double)] = matchedByCap.compactMap { pair in
            let (s, p) = pair
            guard let cap = curCaps[s.scPtsUs], cap.dispUs > 0,
                  let scan = scanoutUs(pts: p.pts, releaseUs: p.tabPresentUs), scan >= Double(p.tabPresentUs) else { return nil }
            return (cap.dispUs, scan - clockOffsetUs)
        }.sorted { $0.dispUs < $1.dispUs }
        for event in inputEventsUs where event >= windowStartUs && event <= windowEndUs {
            guard let hit = byDisp.first(where: { $0.dispUs >= event && $0.dispUs - event <= 250_000 }) else { continue }
            inputGlassMs.append((hit.scan - Double(event)) / 1000.0)
        }

        // Time to exact: stop -> the last still before the next onset. The existing still lines
        // carry no block ids, so this is the available approximation of the exact-ceiling settle.
        let stillTimestamps = windowStills.map(\.tsUs).sorted()
        var timeToExactMs: [Double] = []
        var timeToExactNoStill = 0
        for stop in onsetStopsUs.sorted() where stop >= windowStartUs && stop <= windowEndUs {
            let nextOnset = onsets.first(where: { $0 > stop }) ?? UInt64.max
            if let lastStill = stillTimestamps.last(where: { $0 > stop && $0 <= nextOnset }) {
                timeToExactMs.append(Double(lastStill - stop) / 1000.0)
            } else {
                timeToExactNoStill += 1
            }
        }

        let windowRegions = curRegions.filter { $0.pts >= windowStartUs && $0.pts <= windowEndUs }
        let regionStats = RegionStats(
            messages: windowRegions.count,
            copyMessages: windowRegions.filter { $0.detected && $0.copies > 0 }.count,
            copies: windowRegions.reduce(0) { $0 + $1.copies },
            copyPixels: DistStats(windowRegions.filter { $0.detected }.map { Double($0.copyPixels) }),
            compBytes: DistStats(windowRegions.map { Double($0.compBytes) })
        )

        return BenchSummary(
            hello: curHello,
            syncSamples: validSyncs.count,
            minRttMs: Double(minRttUs) / 1000.0,
            clockOffsetMs: clockOffsetUs / 1000.0,
            sentFrames: windowSents.count,
            presentedFrames: matchedPresents.count,
            presentedCaptures: uniquePresented,
            unpresentedFrames: unpresented,
            capturedFrames: capturedFrames,
            captureFps: captureFps,
            sentCaptures: uniqueSent,
            sentFps: sentFps,
            deliveredFps: deliveredFps,
            videoMbps: videoMbps,
            e2e: DistStats(e2eMs),
            e2eAck: DistStats(e2eAckMs),
            over50: over50,
            over80: over80,
            over100: over100,
            over150: over150,
            presentInterval: DistStats(presentIntervalsMs),
            scToCap: DistStats(scToCapMs),
            capToEncStart: DistStats(capToEncStartMs),
            cut: DistStats(cutMs),
            encode: DistStats(encodeMs),
            encToSendDone: DistStats(encToSendDoneMs),
            wire: DistStats(wireMs),
            recvSpan: DistStats(recvSpanMs),
            inputWait: DistStats(inputWaitMs),
            decode: DistStats(decodeMs),
            presentHold: DistStats(presentHoldMs),
            blFrames: DistStats(blFramesArr),
            blBytes: DistStats(blBytesArr),
            frameBytes: DistStats(frameBytesArr),
            inFlight: DistStats(inFlightArr),
            rtt: DistStats(allRtts),
            skipTotal: windowSkips.reduce(0) { $0 + $1.count },
            skipByReason: skipByReason,
            hostDrops: windowDrops.count,
            tabletDropDelta: tabDropDelta,
            lateDrops: lateDrops,
            incompletePresented: incCount,
            tabletIncDelta: tabIncDelta,
            keyframesTotal: windowKeyframes.count,
            keyframesByReason: kfByReason,
            regions: regionStats,
            stillBatches: windowStills.count,
            stillRects: stillRects,
            stillBytes: stillBytes,
            stillWireBytes: stillWireBytes,
            dispToCb: DistStats(dispToCbMs),
            releaseToScanout: DistStats(releaseToScanoutMs),
            glass: DistStats(glassMs),
            frontFrames: frontFrames,
            reps: repStats,
            anyScale: anyScale,
            allClassic: allClassic,
            switches: windowSwitches,
            oscillations: oscillations,
            onsetE2E: DistStats(onsetE2EMs),
            onsetGlass: DistStats(onsetGlassMs),
            inputGlass: DistStats(inputGlassMs),
            timeToExact: DistStats(timeToExactMs),
            timeToExactNoStill: timeToExactNoStill,
            settledWithin250: timeToExactMs.filter { $0 <= 250 }.count
        )
    }
}

struct DistStats {
    let count: Int
    let min: Double
    let p50: Double
    let p95: Double
    let p99: Double
    let max: Double
    let mean: Double
    let stddev: Double

    init(_ values: [Double]) {
        self.count = values.count
        guard !values.isEmpty else {
            self.min = 0; self.p50 = 0; self.p95 = 0; self.p99 = 0; self.max = 0; self.mean = 0; self.stddev = 0
            return
        }
        let s = values.sorted()
        func pct(_ p: Double) -> Double {
            let idx = Swift.min(s.count - 1, Swift.max(0, Int((Double(s.count) * p / 100.0).rounded(.down))))
            return s[idx]
        }
        self.min = s.first!
        self.p50 = pct(50)
        self.p95 = pct(95)
        self.p99 = pct(99)
        self.max = s.last!
        let m = s.reduce(0, +) / Double(s.count)
        self.mean = m
        let variance = s.reduce(0.0) { $0 + ($1 - m) * ($1 - m) } / Double(s.count)
        self.stddev = sqrt(variance)
    }
}

struct RepStats {
    let rep: String
    let frames: Int
    let scale: DistStats
    let e2e: DistStats
    let glass: DistStats
    let scToCap: DistStats
    let capToEncStart: DistStats
    let cut: DistStats
    let encode: DistStats
    let encToSendDone: DistStats
    let wire: DistStats
    let recvSpan: DistStats
    let inputWait: DistStats
    let decode: DistStats
    let hold: DistStats
}

/// Lossless REGION traffic in the window, including the COPY ops of spec 04 when present.
struct RegionStats {
    let messages: Int
    let copyMessages: Int
    let copies: Int
    let copyPixels: DistStats
    let compBytes: DistStats
}

struct BenchSummary {
    let hello: TelemetryHello?
    let syncSamples: Int
    let minRttMs: Double
    let clockOffsetMs: Double
    let sentFrames: Int
    let presentedFrames: Int
    /// Distinct captures among the presented frames (the basis of `deliveredFps`).
    let presentedCaptures: Int
    let unpresentedFrames: Int
    /// SCK callbacks in the window, and the distinct captures sent (spec 06 R6 loss accounting).
    let capturedFrames: Int
    let captureFps: Double
    let sentCaptures: Int
    let sentFps: Double
    let deliveredFps: Double
    let videoMbps: Double
    let e2e: DistStats
    let e2eAck: DistStats
    let over50: Int
    let over80: Int
    let over100: Int
    let over150: Int
    let presentInterval: DistStats
    let scToCap: DistStats
    let capToEncStart: DistStats
    let cut: DistStats
    let encode: DistStats
    let encToSendDone: DistStats
    let wire: DistStats
    let recvSpan: DistStats
    let inputWait: DistStats
    let decode: DistStats
    let presentHold: DistStats
    let blFrames: DistStats
    let blBytes: DistStats
    let frameBytes: DistStats
    let inFlight: DistStats
    let rtt: DistStats
    let skipTotal: Int
    let skipByReason: [String: Int]
    let hostDrops: Int
    let tabletDropDelta: Int
    let lateDrops: Int
    let incompletePresented: Int
    let tabletIncDelta: Int
    let keyframesTotal: Int
    let keyframesByReason: [String: Int]
    let regions: RegionStats
    let stillBatches: Int
    let stillRects: Int
    let stillBytes: Int
    let stillWireBytes: Int
    let dispToCb: DistStats
    let releaseToScanout: DistStats
    let glass: DistStats
    /// Presented frames shown by a front-buffer copy; their glass time is estimated (§7).
    let frontFrames: Int
    let reps: [RepStats]
    let anyScale: Bool
    let allClassic: Bool
    let switches: [SwitchEvent]
    let oscillations: Int
    let onsetE2E: DistStats
    let onsetGlass: DistStats
    let inputGlass: DistStats
    let timeToExact: DistStats
    let timeToExactNoStill: Int
    let settledWithin250: Int

    func formatReport(workload: String, durationSec: Double) -> String {
        var lines: [String] = []
        let h = hello
        lines.append("=== Sidetab Benchmark: \(workload) (\(String(format: "%.1f", durationSec))s) ===")
        if let h {
            lines.append("Stream: \(h.transport.uppercased()) (\(h.peer)) | \(h.widthPx)x\(h.heightPx) \(h.tilesX)x\(h.tilesY) @ \(h.fps)fps | \(String(format: "%.0f", h.bitrateMbps)) Mbps | lossless=\(h.lossless) idleRefresh=\(h.idleRefresh)")
        }
        lines.append(String(format: "ClockSync: %d samples | minRTT=%.2f ms | offset=%.2f ms", syncSamples, minRttMs, clockOffsetMs))
        lines.append(String(format: "Captures: %d (%.1f fps) | sent %d captures (%.1f fps) | presented %d captures (%.1f fps)", capturedFrames, captureFps, sentCaptures, sentFps, presentedCaptures, deliveredFps))
        lines.append(String(format: "Throughput: sent=%d (%.1f fps, %.1f Mbps) | presented=%d messages, %d captures (%.1f fps) | unpresented=%d", sentFrames, sentFps, videoMbps, presentedFrames, presentedCaptures, deliveredFps, unpresentedFrames))
        lines.append(String(format: "E2E (clock-mapped): p50=%5.1f  p95=%5.1f  p99=%5.1f  max=%6.1f ms  | >50ms:%d  >80ms:%d  >100ms:%d  >150ms:%d",
                            e2e.p50, e2e.p95, e2e.p99, e2e.max, over50, over80, over100, over150))
        lines.append(String(format: "E2E (ack - rtt/2) : p50=%5.1f  p95=%5.1f  p99=%5.1f  max=%6.1f ms",
                            e2eAck.p50, e2eAck.p95, e2eAck.p99, e2eAck.max))
        if glass.count > 0 {
            let front = frontFrames > 0
            lines.append(String(format: "Glass%@ (disp->scan): p50=%5.1f  p95=%5.1f  p99=%5.1f  max=%6.1f ms  (n=%d, display time -> present fence)",
                                front ? "*" : "", glass.p50, glass.p95, glass.p99, glass.max, glass.count))
            if front {
                lines.append("note: front-mode glass is estimated (GPU fence + half a refresh) until run C films it; \(frontFrames) of \(glass.count) samples")
            }
        }
        lines.append(String(format: "Present interval  : p50=%5.1f  p95=%5.1f  p99=%5.1f  max=%6.1f ms  stddev=%.1f ms",
                            presentInterval.p50, presentInterval.p95, presentInterval.p99, presentInterval.max, presentInterval.stddev))
        lines.append("Stage breakdown (ms):        p50     p95     p99     max")
        func row(_ name: String, _ d: DistStats) {
            lines.append(String(format: "  %-24s %6.2f  %6.2f  %6.2f  %6.2f", (name as NSString).utf8String!, d.p50, d.p95, d.p99, d.max))
        }
        if dispToCb.count > 0 { row("display -> capCb", dispToCb) }
        row("scPts -> capCb", scToCap)
        row("cap -> encStart", capToEncStart)
        row("tile cut", cut)
        row("VideoToolbox encode", encode)
        row("enc -> socket write", encToSendDone)
        row("wire transit (one-way)", wire)
        row("tile recv span", recvSpan)
        row("decoder input wait", inputWait)
        row("MediaCodec decode", decode)
        row("TilePresenter hold", presentHold)
        if releaseToScanout.count > 0 { row("release -> scan-out (SF)", releaseToScanout) }
        lines.append(String(format: "Frame size: p50=%.0f KB p95=%.0f KB max=%.0f KB | Backlog: p95=%.0f fr/%.0f KB max=%.0f fr/%.0f KB | Dec inFlight: p95=%.0f max=%.0f",
                            frameBytes.p50 / 1024, frameBytes.p95 / 1024, frameBytes.max / 1024,
                            blFrames.p95, blBytes.p95 / 1024, blFrames.max, blBytes.max / 1024,
                            inFlight.p95, inFlight.max))
        lines.append(String(format: "RTT: min=%.1f p50=%.1f p95=%.1f max=%.1f ms", rtt.min, rtt.p50, rtt.p95, rtt.max))
        let skipsStr = skipByReason.sorted(by: { $0.key < $1.key }).map { "\($0.key)=\($0.value)" }.joined(separator: ", ")
        let kfStr = keyframesByReason.sorted(by: { $0.key < $1.key }).map { "\($0.key)=\($0.value)" }.joined(separator: ", ")
        lines.append("Skips: \(skipTotal) (\(skipsStr.isEmpty ? "none" : skipsStr)) | Drops: host=\(hostDrops) tabDelta=\(tabletDropDelta) late=\(lateDrops)")
        lines.append("Incomplete sets: inWindow=\(incompletePresented) tabDelta=\(tabletIncDelta) | Keyframes: \(keyframesTotal) (\(kfStr.isEmpty ? "none" : kfStr))")
        lines.append(String(format: "Stills during motion: %d batches, %d rects, %.1f KB (%.2f MB wire)", stillBatches, stillRects, Double(stillBytes) / 1024.0, Double(stillWireBytes) / 1_000_000.0))

        if regions.messages > 0 {
            let perSecond = durationSec > 0 ? Double(regions.copies) / durationSec : 0
            var text = String(
                format: "REGIONs: %d messages (%d with copies, %.1f copies/s, %d copies) | copyPx p50=%.0f | compBytes p50=%.0f p95=%.0f",
                regions.messages, regions.copyMessages, perSecond, regions.copies,
                regions.copyPixels.p50, regions.compBytes.p50, regions.compBytes.p95
            )
            if regions.copyMessages == 0 {
                text += " | no copies: detection did not fire"
            }
            lines.append(text)
        }

        if !reps.isEmpty {
            let totalRepFrames = reps.reduce(0) { $0 + $1.frames }
            if allClassic {
                lines.append("reps: n=100%")
            } else {
                let distribution = reps.map { r in
                    "\(r.rep)=" + String(format: "%.1f%%", totalRepFrames > 0 ? Double(r.frames) / Double(totalRepFrames) * 100.0 : 0)
                }.joined(separator: " ")
                lines.append("reps: \(distribution)")
                lines.append("Per-rep stages (p50/p95 ms):")
                for r in reps {
                    var head = "  rep \(r.rep) (\(r.frames) fr)"
                    if anyScale { head += String(format: " scaleUs %.0f/%.0f", r.scale.p50, r.scale.p95) }
                    head += String(format: ": e2e %.1f/%.1f  glass %.1f/%.1f  sc->cap %.1f/%.1f  cap->enc %.1f/%.1f  cut %.1f/%.1f",
                                   r.e2e.p50, r.e2e.p95, r.glass.p50, r.glass.p95,
                                   r.scToCap.p50, r.scToCap.p95, r.capToEncStart.p50, r.capToEncStart.p95,
                                   r.cut.p50, r.cut.p95)
                    lines.append(head)
                    lines.append(String(format: "      encode %.1f/%.1f  enc->send %.1f/%.1f  wire %.1f/%.1f  recvSpan %.1f/%.1f  inputWait %.1f/%.1f  decode %.1f/%.1f  hold %.1f/%.1f",
                                        r.encode.p50, r.encode.p95, r.encToSendDone.p50, r.encToSendDone.p95,
                                        r.wire.p50, r.wire.p95, r.recvSpan.p50, r.recvSpan.p95,
                                        r.inputWait.p50, r.inputWait.p95, r.decode.p50, r.decode.p95,
                                        r.hold.p50, r.hold.p95))
                }
            }
        }

        if !switches.isEmpty {
            var switchReasons: [String: Int] = [:]
            var switchPairs: [String: Int] = [:]
            for s in switches {
                switchReasons[s.reason.isEmpty ? "unknown" : s.reason, default: 0] += 1
                switchPairs["\(s.from)->\(s.to)", default: 0] += 1
            }
            let reasons = switchReasons.sorted { $0.key < $1.key }.map { "\($0.key)=\($0.value)" }.joined(separator: ", ")
            let pairs = switchPairs.sorted { $0.key < $1.key }.map { "\($0.key)=\($0.value)" }.joined(separator: ", ")
            lines.append("Switches: \(switches.count) | reasons: \(reasons) | transitions: \(pairs)")
        }
        if workload == "fullvideo" {
            let per10 = durationSec > 0 ? Double(switches.count) / (durationSec / 10.0) : 0
            lines.append(String(format: "Rung changes: %d (%.1f per 10 s) | oscillations (direction reversals within 3 s): %d", switches.count, per10, oscillations))
        }
        if workload == "typing", let n = reps.first(where: { $0.rep == "n" }) {
            let total = reps.reduce(0) { $0 + $1.frames }
            let pct = total > 0 ? Double(n.frames) / Double(total) * 100.0 : 0
            lines.append(String(format: "Frames on N: %.1f%% (%d of %d)", pct, n.frames, total))
        }
        if inputGlass.count > 0 {
            lines.append(String(format: "Input glass (event->scan): p50=%5.1f p95=%5.1f p99=%5.1f max=%6.1f ms (n=%d)",
                                inputGlass.p50, inputGlass.p95, inputGlass.p99, inputGlass.max, inputGlass.count))
        }
        if workload == "onset" {
            if onsetE2E.count > 0 {
                lines.append(String(format: "Onset frames: e2e p50=%5.1f p95=%5.1f | glass p50=%5.1f p95=%5.1f ms (n=%d, first frame after each onset)",
                                    onsetE2E.p50, onsetE2E.p95, onsetGlass.p50, onsetGlass.p95, onsetE2E.count))
            } else {
                lines.append("Onset frames: no samples")
            }
            if timeToExact.count > 0 {
                lines.append(String(format: "Time-to-exact: p50=%5.1f p95=%5.1f max=%6.1f ms | within 250 ms: %d/%d | %d stops without a still (excluded)",
                                    timeToExact.p50, timeToExact.p95, timeToExact.max,
                                    settledWithin250, timeToExact.count, timeToExactNoStill))
                lines.append("  (time-to-exact = stop -> last still line before the next onset; telemetry has no exact block tracking)")
            }
        }
        return lines.joined(separator: "\n")
    }
}

extension TelemetryClient {
    /// Pointer latency for the `cursor` workload: from each posted mouse move (host clock) to
    /// the tablet showing it. With the cursor in the video, that is the first captured frame
    /// composited after the move, to its present fence. With the client-side cursor, it is the
    /// first cursor position sampled after the move, to the tablet's draw and (when sampled) the
    /// activity window's present fence.
    func cursorReport(eventsUs: [UInt64], videoSF: [SurfaceFlingerSampler.Row], windowSF: [SurfaceFlingerSampler.Row]) -> String {
        lock.lock()
        let curSyncs = syncs
        let curPresents = presents
        let curCaps = caps
        let draws = cursorDraws
        lock.unlock()

        let valid = curSyncs.filter { $0.rttUs > 0 && $0.rttUs < 500_000 }.sorted { $0.rttUs < $1.rttUs }
        let best = Array(valid.prefix(max(1, min(6, valid.count))))
        guard !best.isEmpty, !eventsUs.isEmpty else { return "Cursor latency: no data" }
        let offsets = best.map(\.offsetUs).sorted()
        let offsetUs = offsets[offsets.count / 2]
        func hostUs(_ tabletUs: Double) -> Double { tabletUs - offsetUs }

        func firstIndex<T>(_ array: [T], atLeast value: Int64, key: (T) -> Int64) -> Int {
            var l = 0, h = array.count
            while l < h { let m = (l + h) / 2; if key(array[m]) < value { l = m + 1 } else { h = m } }
            return l
        }
        /// Present fence of the first buffer whose desired time is at or after `tabletUs`.
        func fence(_ rows: [SurfaceFlingerSampler.Row], tabletUs: UInt64, within: Int64) -> Double? {
            let start = Int64(tabletUs) * 1000
            let i = firstIndex(rows, atLeast: start) { $0.desiredNs }
            guard i < rows.count, rows[i].desiredNs - start <= within else { return nil }
            return Double(rows[i].actualNs) / 1000
        }
        func line(_ name: String, _ values: [Double]) -> String {
            guard !values.isEmpty else { return "  \(name): no samples" }
            let v = values.sorted()
            func q(_ p: Double) -> Double { v[min(v.count - 1, Int(Double(v.count - 1) * p))] }
            return String(format: "  %@ p50=%5.1f p95=%5.1f p99=%5.1f max=%5.1f ms (n=%d)", name, q(0.5), q(0.95), q(0.99), v.last!, v.count)
        }

        var out = ["Cursor latency (mouse move posted -> shown on the tablet):"]
        if !draws.isEmpty {
            let sorted = draws.sorted { $0.sampleUs < $1.sampleUs }
            let windowRows = windowSF.sorted { $0.desiredNs < $1.desiredNs }
            var toDraw: [Double] = []
            var toScan: [Double] = []
            for ev in eventsUs {
                let i = firstIndex(sorted, atLeast: Int64(ev)) { Int64($0.sampleUs) }
                guard i < sorted.count, sorted[i].sampleUs - ev < 200_000 else { continue }
                toDraw.append((hostUs(Double(sorted[i].tabDrawUs)) - Double(ev)) / 1000)
                if let f = fence(windowRows, tabletUs: sorted[i].tabDrawUs, within: 60_000_000) {
                    toScan.append((hostUs(f) - Double(ev)) / 1000)
                }
            }
            out.append("  mode: client-side cursor (\(draws.count) draws reported)")
            out.append(line("move -> tablet draw  ", toDraw))
            out.append(line("move -> scan-out (SF)", toScan))
        } else {
            // Video: captured frames sorted by display time, those that were presented.
            let presentedAt = Dictionary(curPresents.filter { !$0.late }.map { ($0.pts, $0.tabPresentUs) }, uniquingKeysWith: { a, _ in a })
            let frames = curCaps.values.filter { $0.dispUs > 0 && presentedAt[$0.ptsUs] != nil }.sorted { $0.dispUs < $1.dispUs }
            let videoRows = videoSF.sorted { $0.desiredNs < $1.desiredNs }
            var toPresent: [Double] = []
            var toScan: [Double] = []
            for ev in eventsUs {
                let i = firstIndex(frames, atLeast: Int64(ev)) { Int64($0.dispUs) }
                guard i < frames.count, frames[i].dispUs - ev < 200_000, let release = presentedAt[frames[i].ptsUs] else { continue }
                toPresent.append((hostUs(Double(release)) - Double(ev)) / 1000)
                // The compositor presents at the swap with desired = swap time, so the first
                // video buffer at or after the release is this frame's.
                // The compositor stamps a buffer just before its swap and reports the time after
                // it, so this frame's buffer is the latest one desired in [release - 8 ms, release].
                let lo = Int64(release) * 1000 - 8_000_000
                var j = firstIndex(videoRows, atLeast: lo) { $0.desiredNs }
                var match: Int64?
                while j < videoRows.count, videoRows[j].desiredNs <= Int64(release) * 1000 + 200_000 {
                    match = videoRows[j].actualNs
                    j += 1
                }
                if let f = match.map({ Double($0) / 1000 }) {
                    toScan.append((hostUs(f) - Double(ev)) / 1000)
                }
            }
            out.append("  mode: cursor in the video")
            out.append(line("move -> tablet present", toPresent))
            out.append(line("move -> scan-out (SF) ", toScan))
        }
        return out.joined(separator: "\n")
    }
}
