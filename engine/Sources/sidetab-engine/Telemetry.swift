import Foundation
import Darwin

final class TelemetryHub {
    private let socketPath: String
    private let queue = DispatchQueue(label: "com.andresmarpz.sidetab.telemetry", qos: .utility)
    private let lock = NSLock()
    private var _active = false

    private var listenFD: Int32 = -1
    private var acceptSource: DispatchSourceRead?
    private var clients: [Int32: DispatchSourceRead] = [:]
    private var pendingReads: [Int32: String] = [:]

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
    }

    func start() {
        queue.async { [weak self] in
            self?.startLocked()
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
            setActive(false)
        }
    }

    func emitLine(_ line: String) {
        guard isActive else { return }
        queue.async { [weak self] in
            guard let self, !self.clients.isEmpty else { return }
            let payload = line.hasSuffix("\n") ? line : (line + "\n")
            let bytes = Array(payload.utf8)
            var dead: [Int32] = []
            for fd in self.clients.keys {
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
                self.removeClientLocked(fd)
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

            let wasActive = !clients.isEmpty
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
            setActive(true)
            if !wasActive {
                DispatchQueue.main.async { [weak self] in
                    self?.onActiveChanged?(true)
                }
            } else {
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
                        DispatchQueue.main.async { [weak self] in
                            self?.onCommand?(cmd)
                        }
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
        if clients.isEmpty {
            setActive(false)
            DispatchQueue.main.async { [weak self] in
                self?.onActiveChanged?(false)
            }
        }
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
