import Foundation
import Darwin

/// Telemetry fan-out: JSONL lines go to every client of the unix socket and, while the flight
/// recorder is on, to a rotating file under `~/Library/Logs/Sidetab/flight/`.
///
/// Socket commands (one per line): `record on`, `record off`, `record status`,
/// `mark <text>`; anything else is passed to `onCommand` (`sync`, `hello`).
/// The recorder state persists in `<dataDir>/flight.json`, so it survives restarts.
final class TelemetryHub {
    private let socketPath: String
    private let stateURL: URL
    private let recordDir: URL
    private let queue = DispatchQueue(label: "com.andresmarpz.sidetab.telemetry", qos: .utility)
    private let lock = NSLock()
    private var _active = false

    private var listenFD: Int32 = -1
    private var acceptSource: DispatchSourceRead?
    private var clients: [Int32: DispatchSourceRead] = [:]
    private var pendingReads: [Int32: String] = [:]

    // Flight recorder (all on `queue`).
    private var recording = false
    private var fileFD: Int32 = -1
    private var filePath = ""
    private var fileBytes = 0
    private var clockTimer: DispatchSourceTimer?
    static let fileCap = 20 * 1024 * 1024
    static let totalCap = 200 * 1024 * 1024

    var onActiveChanged: ((Bool) -> Void)?
    var onCommand: ((String) -> Void)?

    var isActive: Bool {
        lock.lock()
        let v = _active
        lock.unlock()
        return v
    }

    init(dataDir: URL) {
        self.socketPath = dataDir.appendingPathComponent("telemetry.sock").path
        self.stateURL = dataDir.appendingPathComponent("flight.json")
        self.recordDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/Sidetab/flight", isDirectory: true)
    }

    func start() {
        queue.async { [weak self] in
            guard let self else { return }
            self.startLocked()
            if let data = try? Data(contentsOf: self.stateURL),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               obj["recording"] as? Bool == true {
                self.setRecordingLocked(true, persist: false)
            }
        }
    }

    func stop() {
        queue.sync {
            for (_, src) in clients {
                src.cancel()
            }
            clients.removeAll()
            pendingReads.removeAll()
            acceptSource?.cancel()
            acceptSource = nil
            if listenFD >= 0 {
                close(listenFD)
                listenFD = -1
            }
            unlink(socketPath)
            closeFileLocked()
            clockTimer?.cancel()
            clockTimer = nil
            recording = false
            setActive(false)
        }
    }

    /// A JSON string literal (with quotes) for arbitrary text.
    static func quote(_ text: String) -> String {
        if let data = try? JSONSerialization.data(withJSONObject: text, options: [.fragmentsAllowed]),
           let s = String(data: data, encoding: .utf8) {
            return s
        }
        return "\"\""
    }

    func emitLine(_ line: String) {
        guard isActive else { return }
        queue.async { [weak self] in
            self?.writeLocked(line)
        }
    }

    func emitMark(_ text: String) {
        let wallMs = Int64(Date().timeIntervalSince1970 * 1000)
        emitLine("{\"t\":\"mark\",\"tsUs\":\(hostUptimeMicros()),\"wallMs\":\(wallMs),\"text\":\(TelemetryHub.quote(text))}")
    }

    private func writeLocked(_ line: String) {
        let payload = line.hasSuffix("\n") ? line : (line + "\n")
        let bytes = Array(payload.utf8)
        if fileFD >= 0 {
            writeFileLocked(bytes)
        }
        if clients.isEmpty { return }
        var dead: [Int32] = []
        for fd in clients.keys {
            let ok = bytes.withUnsafeBytes { raw -> Bool in
                guard let base = raw.baseAddress else { return true }
                var offset = 0
                while offset < raw.count {
                    let written = Darwin.write(fd, base.advanced(by: offset), raw.count - offset)
                    if written > 0 {
                        offset += written
                    } else if written < 0 && errno == EINTR {
                        continue
                    } else if written < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) {
                        return true
                    } else {
                        return false
                    }
                }
                return true
            }
            if !ok {
                dead.append(fd)
            }
        }
        for fd in dead {
            removeClientLocked(fd)
        }
    }

    // MARK: - Flight recorder

    private func setRecordingLocked(_ on: Bool, persist: Bool) {
        if persist {
            let obj: [String: Any] = ["recording": on]
            if let data = try? JSONSerialization.data(withJSONObject: obj) {
                try? data.write(to: stateURL, options: .atomic)
            }
        }
        guard on != recording else { return }
        recording = on
        if on {
            openFileLocked()
            let timer = DispatchSource.makeTimerSource(queue: queue)
            timer.schedule(deadline: .now() + 10, repeating: 10, leeway: .seconds(1))
            timer.setEventHandler { [weak self] in self?.writeLocked(TelemetryHub.clockLine()) }
            timer.resume()
            clockTimer = timer
        } else {
            writeLocked("{\"t\":\"rec\",\"tsUs\":\(hostUptimeMicros()),\"event\":\"off\"}")
            clockTimer?.cancel()
            clockTimer = nil
            closeFileLocked()
        }
        updateActiveLocked()
    }

    static func clockLine() -> String {
        let wallMs = Int64(Date().timeIntervalSince1970 * 1000)
        return "{\"t\":\"clock\",\"tsUs\":\(hostUptimeMicros()),\"wallMs\":\(wallMs)}"
    }

    private func openFileLocked() {
        closeFileLocked()
        try? FileManager.default.createDirectory(at: recordDir, withIntermediateDirectories: true)
        pruneLocked(reserve: TelemetryHub.fileCap)
        let formatter = DateFormatter()
        formatter.dateFormat = "yyyyMMdd-HHmmss"
        let name = "flight-\(formatter.string(from: Date())).jsonl"
        filePath = recordDir.appendingPathComponent(name).path
        fileFD = open(filePath, O_WRONLY | O_CREAT | O_APPEND, 0o600)
        fileBytes = 0
        guard fileFD >= 0 else {
            log("[telemetry] cannot open \(filePath): \(String(cString: strerror(errno)))")
            return
        }
        log("[telemetry] flight recorder writing \(filePath)")
        writeLocked("{\"t\":\"rec\",\"tsUs\":\(hostUptimeMicros()),\"event\":\"open\",\"pid\":\(getpid())}")
        writeLocked(TelemetryHub.clockLine())
        // Context the stream lines need (stream geometry, current app) comes from the engine.
        DispatchQueue.main.async { [weak self] in self?.onCommand?("hello") }
    }

    private func closeFileLocked() {
        if fileFD >= 0 {
            close(fileFD)
            fileFD = -1
        }
    }

    private func writeFileLocked(_ bytes: [UInt8]) {
        let written = bytes.withUnsafeBytes { raw -> Int in
            guard let base = raw.baseAddress else { return 0 }
            return Darwin.write(fileFD, base, raw.count)
        }
        if written > 0 {
            fileBytes += written
        }
        if fileBytes >= TelemetryHub.fileCap {
            openFileLocked()
        }
    }

    /// Deletes the oldest recordings until the folder plus `reserve` fits the total cap.
    private func pruneLocked(reserve: Int) {
        let fm = FileManager.default
        guard let urls = try? fm.contentsOfDirectory(
            at: recordDir,
            includingPropertiesForKeys: [.fileSizeKey, .contentModificationDateKey]
        ) else { return }
        var files: [(url: URL, size: Int, date: Date)] = urls.compactMap { url in
            guard url.lastPathComponent.hasPrefix("flight-"), url.pathExtension == "jsonl" else { return nil }
            let values = try? url.resourceValues(forKeys: [.fileSizeKey, .contentModificationDateKey])
            return (url, values?.fileSize ?? 0, values?.contentModificationDate ?? .distantPast)
        }
        files.sort { $0.date < $1.date }
        var total = files.reduce(0) { $0 + $1.size } + reserve
        for file in files where total > TelemetryHub.totalCap {
            try? fm.removeItem(at: file.url)
            total -= file.size
        }
    }

    private func handleCommandLocked(_ cmd: String, from fd: Int32) {
        if cmd == "record on" {
            setRecordingLocked(true, persist: true)
            replyStatusLocked(fd)
        } else if cmd == "record off" {
            setRecordingLocked(false, persist: true)
            replyStatusLocked(fd)
        } else if cmd == "record status" {
            replyStatusLocked(fd)
        } else if cmd.hasPrefix("mark") {
            let text = String(cmd.dropFirst(4)).trimmingCharacters(in: .whitespaces)
            let wallMs = Int64(Date().timeIntervalSince1970 * 1000)
            writeLocked("{\"t\":\"mark\",\"tsUs\":\(hostUptimeMicros()),\"wallMs\":\(wallMs),\"text\":\(TelemetryHub.quote(text))}")
        } else {
            DispatchQueue.main.async { [weak self] in
                self?.onCommand?(cmd)
            }
        }
    }

    private func replyStatusLocked(_ fd: Int32) {
        let line = "{\"t\":\"status\",\"recording\":\(recording),\"file\":\(TelemetryHub.quote(fileFD >= 0 ? filePath : "")),\"bytes\":\(fileBytes)}\n"
        let bytes = Array(line.utf8)
        bytes.withUnsafeBytes { raw in
            if let base = raw.baseAddress { _ = Darwin.write(fd, base, raw.count) }
        }
    }

    private func updateActiveLocked() {
        let active = recording || !clients.isEmpty
        lock.lock()
        let changed = _active != active
        _active = active
        lock.unlock()
        if changed {
            DispatchQueue.main.async { [weak self] in
                self?.onActiveChanged?(active)
            }
        }
    }

    private func startLocked() {
        unlink(socketPath)
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            log("[telemetry] socket() failed: \(String(cString: strerror(errno)))")
            return
        }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
        let pathBytes = Array(socketPath.utf8)
        guard pathBytes.count < maxLen else {
            close(fd)
            log("[telemetry] socket path too long: \(socketPath)")
            return
        }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: UInt8.self, capacity: maxLen) { dst in
                for i in 0..<pathBytes.count {
                    dst[i] = pathBytes[i]
                }
                dst[pathBytes.count] = 0
            }
        }
        let bindRes = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.bind(fd, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindRes == 0 else {
            log("[telemetry] bind(\(socketPath)) failed: \(String(cString: strerror(errno)))")
            close(fd)
            return
        }
        _ = chmod(socketPath, 0o600)
        guard listen(fd, 4) == 0 else {
            log("[telemetry] listen failed: \(String(cString: strerror(errno)))")
            close(fd)
            unlink(socketPath)
            return
        }
        _ = fcntl(fd, F_SETFL, O_NONBLOCK)
        listenFD = fd

        let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
        source.setEventHandler { [weak self] in
            self?.acceptLoopLocked()
        }
        source.setCancelHandler {
            close(fd)
        }
        acceptSource = source
        source.resume()
    }

    private func acceptLoopLocked() {
        while listenFD >= 0 {
            let clientFD = accept(listenFD, nil, nil)
            if clientFD < 0 {
                if errno == EINTR { continue }
                break
            }
            _ = fcntl(clientFD, F_SETFL, O_NONBLOCK)
            var noSigPipe: Int32 = 1
            setsockopt(clientFD, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
            var sndBuf: Int32 = 1024 * 1024
            setsockopt(clientFD, SOL_SOCKET, SO_SNDBUF, &sndBuf, socklen_t(MemoryLayout<Int32>.size))

            let readSrc = DispatchSource.makeReadSource(fileDescriptor: clientFD, queue: queue)
            readSrc.setEventHandler { [weak self] in
                self?.readClientLocked(clientFD)
            }
            readSrc.setCancelHandler {
                close(clientFD)
            }
            clients[clientFD] = readSrc
            pendingReads[clientFD] = ""
            readSrc.resume()
            let wasActive = isActive
            updateActiveLocked()
            if wasActive {
                DispatchQueue.main.async { [weak self] in
                    self?.onCommand?("hello")
                }
            }
        }
    }

    private func readClientLocked(_ fd: Int32) {
        var buf = [UInt8](repeating: 0, count: 1024)
        while true {
            let n = Darwin.read(fd, &buf, buf.count)
            if n > 0 {
                let chunk = String(decoding: buf[0..<n], as: UTF8.self)
                var text = (pendingReads[fd] ?? "") + chunk
                while let nl = text.firstIndex(of: "\n") {
                    let cmd = String(text[..<nl]).trimmingCharacters(in: .whitespacesAndNewlines)
                    text = String(text[text.index(after: nl)...])
                    if !cmd.isEmpty {
                        handleCommandLocked(cmd, from: fd)
                    }
                }
                pendingReads[fd] = text
            } else if n == 0 {
                removeClientLocked(fd)
                return
            } else if errno == EINTR {
                continue
            } else if errno == EAGAIN || errno == EWOULDBLOCK {
                return
            } else {
                removeClientLocked(fd)
                return
            }
        }
    }

    private func removeClientLocked(_ fd: Int32) {
        pendingReads.removeValue(forKey: fd)
        if let src = clients.removeValue(forKey: fd) {
            src.cancel()
        }
        updateActiveLocked()
    }

    private func setActive(_ active: Bool) {
        lock.lock()
        _active = active
        lock.unlock()
    }
}

struct PresentedReport {
    let ptsMicros: UInt64
    let tabletPresentUs: UInt64
    let tabletRecvFirstUs: UInt64
    let recvSpanUs: UInt32
    let inputWaitUs: UInt32
    let decodeUs: UInt32
    let presentHoldUs: UInt32
    let tabletDropped: UInt32
    let tabletIncomplete: UInt32
    let flags: UInt8
    let tilesPresented: UInt8
    let tilesExpected: UInt8
    let inFlight: UInt8

    var isIncomplete: Bool { (flags & 0x01) != 0 }
    var isKeyframe: Bool { (flags & 0x02) != 0 }
    var isClockSync: Bool { (flags & 0x04) != 0 }
    var isLateDrop: Bool { (flags & 0x08) != 0 }
    /// A client-side cursor draw: ptsMicros is the CURSOR_POS sample time, tabletPresentUs the draw.
    var isCursorDraw: Bool { (flags & 0x10) != 0 }

    static func parse(_ data: Data) -> PresentedReport? {
        guard data.count >= 52 else { return nil }
        let b = [UInt8](data)
        func u64(_ o: Int) -> UInt64 {
            var v: UInt64 = 0
            for i in 0..<8 { v = (v << 8) | UInt64(b[o + i]) }
            return v
        }
        func u32(_ o: Int) -> UInt32 {
            (UInt32(b[o]) << 24) | (UInt32(b[o + 1]) << 16) | (UInt32(b[o + 2]) << 8) | UInt32(b[o + 3])
        }
        return PresentedReport(
            ptsMicros: u64(0),
            tabletPresentUs: u64(8),
            tabletRecvFirstUs: u64(16),
            recvSpanUs: u32(24),
            inputWaitUs: u32(28),
            decodeUs: u32(32),
            presentHoldUs: u32(36),
            tabletDropped: u32(40),
            tabletIncomplete: u32(44),
            flags: b[48],
            tilesPresented: b[49],
            tilesExpected: b[50],
            inFlight: b[51]
        )
    }
}

@inline(__always)
func hostUptimeMicros() -> UInt64 {
    DispatchTime.now().uptimeNanoseconds / 1000
}

/// Rate-limited activity log for high-rate context events (cursor moves, touch moves): the
/// first event after a quiet `intervalUs` is written at once, later ones are counted and
/// written at most once per interval with the latest position.
final class ActivityBucket {
    private let lock = NSLock()
    private let kind: String
    private let intervalUs: UInt64
    private var count = 0
    private var lastEmitUs: UInt64 = 0

    init(kind: String, intervalUs: UInt64 = 100_000) {
        self.kind = kind
        self.intervalUs = intervalUs
    }

    func hit(_ telemetry: TelemetryHub?, x: Float, y: Float, phase: String) {
        guard let telemetry, telemetry.isActive else { return }
        let now = hostUptimeMicros()
        lock.lock()
        count += 1
        guard now &- lastEmitUs >= intervalUs else {
            lock.unlock()
            return
        }
        let n = count
        count = 0
        lastEmitUs = now
        lock.unlock()
        let xs = String(format: "%.4f", x)
        let ys = String(format: "%.4f", y)
        telemetry.emitLine("{\"t\":\"\(kind)\",\"tsUs\":\(now),\"ph\":\"\(phase)\",\"n\":\(n),\"x\":\(xs),\"y\":\(ys)}")
    }
}
