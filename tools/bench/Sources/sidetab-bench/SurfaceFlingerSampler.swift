import Foundation

/// Samples `dumpsys SurfaceFlinger --latency` for the tablet's tile SurfaceViews while a workload
/// runs, so the report can include release -> scan-out (the present fence), which the wire
/// telemetry cannot see. SurfaceFlinger keeps only the last ~127 frames per layer, so it is
/// polled every `interval` seconds and rows are de-duplicated.
final class SurfaceFlingerSampler {
    struct Row: Hashable {
        /// Desired present time (ns). Either the release timestamp (tablet CLOCK_MONOTONIC) or,
        /// for builds that release with the stream pts, that pts in nanoseconds.
        let desiredNs: Int64
        /// Present fence: when the frame started scanning out (tablet CLOCK_MONOTONIC, ns).
        let actualNs: Int64
    }

    private let serial: String
    private let interval: Double
    private let lock = NSLock()
    private var rows = Set<Row>()
    private var refreshPeriodNs: Int64 = 0
    private var running = false
    private var thread: Thread?
    private var layers: [String] = []
    private let exited = DispatchSemaphore(value: 0)

    /// Layer names to sample (regex). Default: the tile/compositor SurfaceViews.
    private let pattern: String
    static let videoLayers = #"[0-9a-f]+ SurfaceView\[com\.andresmarpz\.sidetab/[^\]]+\]\(BLAST\)#[0-9]+"#
    /// The activity window, where the tablet draws the client-side cursor.
    static let windowLayer = #"(?<=\{)com\.andresmarpz\.sidetab/com\.andresmarpz\.sidetab\.MainActivity#[0-9]+"#

    init(serial: String, interval: Double = 1.2, pattern: String = SurfaceFlingerSampler.videoLayers) {
        self.serial = serial
        self.interval = interval
        self.pattern = pattern
    }

    func start() {
        running = true
        let t = Thread { [weak self] in self?.loop() }
        t.name = "bench-sf-sampler"
        t.qualityOfService = .utility
        thread = t
        t.start()
    }

    /// Stops polling after one final sample so the tail of the run is covered.
    func stop() {
        lock.lock()
        let wasRunning = running
        running = false
        lock.unlock()
        if wasRunning { exited.wait() }
        sampleOnce()
    }

    func snapshot() -> (rows: [Row], refreshPeriodNs: Int64) {
        lock.lock()
        defer { lock.unlock() }
        return (Array(rows), refreshPeriodNs)
    }

    private func loop() {
        while true {
            lock.lock()
            let active = running
            lock.unlock()
            if !active { exited.signal(); return }
            sampleOnce()
            Thread.sleep(forTimeInterval: interval)
        }
    }

    private func sampleOnce() {
        if layers.isEmpty { layers = listLayers() }
        guard !layers.isEmpty else { return }
        let script = layers.map { "dumpsys SurfaceFlinger --latency \"\($0)\"; echo @@" }.joined(separator: "; ")
        guard let out = adb(["shell", script]) else { return }
        var parsed: [Row] = []
        var period: Int64 = 0
        var empty = true
        for block in out.components(separatedBy: "@@") {
            var first = true
            for line in block.split(separator: "\n") {
                let parts = line.split(whereSeparator: { $0 == " " || $0 == "\t" || $0 == "\r" }).map(String.init)
                if first, parts.count == 1, let p = Int64(parts[0]) {
                    period = p
                    first = false
                    continue
                }
                first = false
                guard parts.count == 3,
                      let desired = Int64(parts[0]), let actual = Int64(parts[1]),
                      actual > 0, actual < Int64.max / 2, desired > 0, desired < Int64.max / 2 else { continue }
                parsed.append(Row(desiredNs: desired, actualNs: actual))
                empty = false
            }
        }
        if empty { layers = [] }
        lock.lock()
        rows.formUnion(parsed)
        if period > 0 { refreshPeriodNs = period }
        lock.unlock()
    }

    private func listLayers() -> [String] {
        guard let out = adb(["shell", "dumpsys SurfaceFlinger --list"]) else { return [] }
        var names = Set<String>()
        guard let regex = try? NSRegularExpression(pattern: pattern) else { return [] }
        let range = NSRange(out.startIndex..., in: out)
        for match in regex.matches(in: out, range: range) {
            if let r = Range(match.range, in: out) { names.insert(String(out[r])) }
        }
        return names.sorted()
    }

    private func adb(_ args: [String]) -> String? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        p.arguments = (serial.isEmpty ? ["adb"] : ["adb", "-s", serial]) + args
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = FileHandle.nullDevice
        do { try p.run() } catch { return nil }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        return String(data: data, encoding: .utf8)
    }
}
