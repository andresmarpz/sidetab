import Foundation
import Network

enum Wire {
    static let hello: UInt8 = 0x01
    static let pointer: UInt8 = 0x02
    static let scroll: UInt8 = 0x03
    static let rightClick: UInt8 = 0x04
    static let keyframeRequest: UInt8 = 0x05
    static let ping: UInt8 = 0x06
    static let pong: UInt8 = 0x07
    static let activate: UInt8 = 0x08
    static let presented: UInt8 = 0x09
    static let presentedAck: UInt8 = 0x0A
    static let clientHello: UInt8 = 0x10
    static let pairRequest: UInt8 = 0x11
    static let pairConfirm: UInt8 = 0x12

    static let config: UInt8 = 0x81
    static let frame: UInt8 = 0x82
    static let tile: UInt8 = 0x83
    static let still: UInt8 = 0x84
    static let dirty: UInt8 = 0x85
    static let hostPong: UInt8 = 0x86
    static let bye: UInt8 = 0x87
    static let hostPing: UInt8 = 0x88
    static let deactivated: UInt8 = 0x89
    static let telemetry: UInt8 = 0x8A
    static let cursorShape: UInt8 = 0x8B
    static let cursorPosition: UInt8 = 0x8C
    static let scaledFrame: UInt8 = 0x8D
    static let region: UInt8 = 0x8E
    static let hostHello: UInt8 = 0x90
    static let pairResult: UInt8 = 0x91
    static let hostConfirm: UInt8 = 0x92
}

struct AckStats {
    let tabletUs: UInt32
    let decodeUs: UInt32
}

final class ClientConnection {
    let connection: NWConnection
    private let queue: DispatchQueue
    private let treatLoopbackAsWifi: Bool
    private let infoLock = NSLock()
    private let backlogLock = NSLock()
    private var open = true
    private var closing = false
    private var closedNotified = false
    private var _pendingBytes = 0
    private var _pendingFrames = 0
    private var cipher: WireCipher?
    private var handshakeTimer: DispatchSourceTimer?

    private var _peer = "unknown"
    private var _isLoopback = false
    private var _latestRttMs = 0.0

    var peer: String {
        infoLock.lock()
        let value = _peer
        infoLock.unlock()
        return value
    }

    var isLoopback: Bool {
        infoLock.lock()
        let value = _isLoopback
        infoLock.unlock()
        return value
    }

    var latestRttMs: Double {
        infoLock.lock()
        let value = _latestRttMs
        infoLock.unlock()
        return value
    }

    var onClientHello: ((Data) -> Void)?
    var onMessage: ((UInt8, Data) -> Void)?
    var onPresented: ((Data, UInt64) -> Void)?
    /// PRESENTED_ACK: the tablet showed the set with this pts. Called on the connection queue.
    var onAck: ((UInt64, AckStats?) -> Void)?
    /// A send completed: tracked wire bytes, send start, completion, and whether the message
    /// queued behind app backlog before it was submitted (`docs/specs/05-link-budget.md` §3).
    /// Called on the connection queue.
    var onSendDone: ((Int, Int64, Int64, Bool) -> Void)?
    var onClosed: ((String) -> Void)?

    private static let maximumHandshakePayload = 64 * 1024
    private static let maximumPayload = 4 * 1024 * 1024

    init(connection: NWConnection, treatLoopbackAsWifi: Bool = false) {
        self.connection = connection
        self.treatLoopbackAsWifi = treatLoopbackAsWifi
        self.queue = DispatchQueue(
            label: "com.andresmarpz.sidetab.client.\(ObjectIdentifier(connection).hashValue)",
            qos: .userInteractive
        )
        if case let .hostPort(host, port) = connection.endpoint {
            let hostText = "\(host)"
            _peer = "\(hostText):\(port.rawValue)"
            _isLoopback = treatLoopbackAsWifi ? false : ClientConnection.isLoopbackHost(hostText)
        }
    }

    func start() {
        connection.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                self.readPeer()
                self.startHandshakeTimer()
                self.receiveHeader()
            case .failed(let error):
                self.notifyClosed("connection failed: \(error.localizedDescription)")
            case .cancelled:
                self.notifyClosed("connection closed")
            default:
                break
            }
        }
        connection.start(queue: queue)
    }

    func completeHandshake(hostHelloPayload: Data, cipher: WireCipher, hostConfirmPayload: Data) {
        queue.async {
            guard self.open, !self.closing, self.cipher == nil else { return }
            self.cancelHandshakeTimer()
            let message = ClientConnection.unencryptedFrame(type: Wire.hostHello, payload: hostHelloPayload)
            self.addBacklog(bytes: message.count, frames: 0)
            self.connection.send(content: message, completion: .contentProcessed { [weak self] error in
                guard let self else { return }
                self.removeBacklog(bytes: message.count, frames: 0)
                if let error {
                    self.notifyClosed("send failed: \(error.localizedDescription)")
                }
            })
            let confirm: Data
            do {
                confirm = try cipher.encrypt(type: Wire.hostConfirm, payload: hostConfirmPayload)
            } catch {
                self.cancelNow()
                return
            }
            self.cipher = cipher
            self.addBacklog(bytes: confirm.count, frames: 0)
            self.connection.send(content: confirm, completion: .contentProcessed { [weak self] error in
                guard let self else { return }
                self.removeBacklog(bytes: confirm.count, frames: 0)
                if let error {
                    self.notifyClosed("send failed: \(error.localizedDescription)")
                }
            })
            self.receiveHeader()
        }
    }

    func recordPong(_ payload: Data, receivedMicros: UInt64) {
        guard payload.count >= 8 else { return }
        let bytes = [UInt8](payload)
        var sent: UInt64 = 0
        for index in 0..<8 { sent = (sent << 8) | UInt64(bytes[index]) }
        guard sent > 0, receivedMicros > sent, receivedMicros - sent < 5_000_000 else { return }
        let rtt = Double(receivedMicros - sent) / 1000
        infoLock.lock()
        _latestRttMs = rtt
        infoLock.unlock()
    }

    func backlog() -> (frames: Int, bytes: Int) {
        backlogLock.lock()
        let value = (_pendingFrames, _pendingBytes)
        backlogLock.unlock()
        return value
    }

    func send(
        type: UInt8,
        payload: Data,
        countAsFrame: Bool = false,
        onSendComplete: ((UInt64, UInt64, Int) -> Void)? = nil
    ) {
        let trackedBytes = payload.count + WireCipher.headerLength + WireCipher.tagLength
        let trackedFrames = countAsFrame ? 1 : 0
        backlogLock.lock()
        let waited = _pendingBytes > 0
        backlogLock.unlock()
        let sendDone = onSendDone
        let wantsReport = onSendComplete != nil || sendDone != nil
        addBacklog(bytes: trackedBytes, frames: trackedFrames)
        queue.async {
            let startUs = wantsReport ? hostUptimeMicros() : 0
            self.sendEncryptedOnQueue(
                type: type,
                payload: payload,
                trackedBytes: trackedBytes,
                trackedFrames: trackedFrames,
                onProcessed: wantsReport ? { doneUs in
                    sendDone?(trackedBytes, Int64(startUs), Int64(doneUs), waited)
                    onSendComplete?(startUs, doneUs, trackedBytes)
                } : nil
            )
        }
    }

    func sendTelemetryControl(mode: UInt8, hostTimeMicros: UInt64? = nil) {
        var payload = Data(capacity: hostTimeMicros != nil ? 9 : 1)
        payload.append(mode)
        if let ts = hostTimeMicros {
            var be = ts.bigEndian
            withUnsafeBytes(of: &be) { payload.append(contentsOf: $0) }
        }
        send(type: Wire.telemetry, payload: payload)
    }

    func sendFrame(
        _ payload: Data,
        type: UInt8 = Wire.frame,
        dirty dirtyPayload: Data? = nil,
        onSendComplete: ((UInt64, UInt64, Int) -> Void)? = nil
    ) {
        let dirtyTracked = dirtyPayload.map { $0.count + WireCipher.headerLength + WireCipher.tagLength } ?? 0
        let frameTracked = payload.count + WireCipher.headerLength + WireCipher.tagLength
        let totalTracked = dirtyTracked + frameTracked
        backlogLock.lock()
        let waited = _pendingBytes > 0
        backlogLock.unlock()
        let sendDone = onSendDone
        let wantsReport = onSendComplete != nil || sendDone != nil
        addBacklog(bytes: totalTracked, frames: 1)
        queue.async {
            guard self.open, !self.closing, let cipher = self.cipher else {
                self.removeBacklog(bytes: totalTracked, frames: 1)
                return
            }
            let startUs = wantsReport ? hostUptimeMicros() : 0
            var combined = Data(capacity: totalTracked)
            do {
                if let dirtyPayload {
                    combined.append(try cipher.encrypt(type: Wire.dirty, payload: dirtyPayload))
                }
                combined.append(try cipher.encrypt(type: type, payload: payload))
            } catch {
                self.removeBacklog(bytes: totalTracked, frames: 1)
                self.notifyClosed("encryption failed: \(error.localizedDescription)")
                return
            }
            self.connection.send(content: combined, completion: .contentProcessed { [weak self] error in
                guard let self else { return }
                self.removeBacklog(bytes: totalTracked, frames: 1)
                if let error {
                    self.notifyClosed("send failed: \(error.localizedDescription)")
                } else {
                    let doneUs = hostUptimeMicros()
                    sendDone?(totalTracked, Int64(startUs), Int64(doneUs), waited)
                    onSendComplete?(startUs, doneUs, totalTracked)
                }
            })
        }
    }

    func sendTiles(
        _ payloads: [Data],
        dirty dirtyPayload: Data? = nil,
        onSendComplete: ((UInt64, UInt64, Int) -> Void)? = nil
    ) {
        guard !payloads.isEmpty else { return }
        let dirtyTracked = dirtyPayload.map { $0.count + WireCipher.headerLength + WireCipher.tagLength } ?? 0
        let tileTracked = payloads.map { $0.count + WireCipher.headerLength + WireCipher.tagLength }
        let totalTracked = dirtyTracked + tileTracked.reduce(0, +)
        backlogLock.lock()
        let waited = _pendingBytes > 0
        backlogLock.unlock()
        let sendDone = onSendDone
        let wantsReport = onSendComplete != nil || sendDone != nil
        addBacklog(bytes: totalTracked, frames: 1)
        queue.async {
            guard self.open, !self.closing, let cipher = self.cipher else {
                self.removeBacklog(bytes: totalTracked, frames: 1)
                return
            }
            let startUs = wantsReport ? hostUptimeMicros() : 0
            var combined = Data(capacity: totalTracked)
            do {
                if let dirtyPayload {
                    combined.append(try cipher.encrypt(type: Wire.dirty, payload: dirtyPayload))
                }
                for payload in payloads {
                    combined.append(try cipher.encrypt(type: Wire.tile, payload: payload))
                }
            } catch {
                self.removeBacklog(bytes: totalTracked, frames: 1)
                self.notifyClosed("encryption failed: \(error.localizedDescription)")
                return
            }
            self.connection.send(content: combined, completion: .contentProcessed { [weak self] error in
                guard let self else { return }
                self.removeBacklog(bytes: totalTracked, frames: 1)
                if let error {
                    self.notifyClosed("send failed: \(error.localizedDescription)")
                } else {
                    let doneUs = hostUptimeMicros()
                    sendDone?(totalTracked, Int64(startUs), Int64(doneUs), waited)
                    onSendComplete?(startUs, doneUs, totalTracked)
                }
            })
        }
    }

    func close(reason: String?) {
        queue.async {
            guard self.open, !self.closing else { return }
            self.closing = true
            self.cancelHandshakeTimer()
            guard let reason else {
                self.cancelNow()
                return
            }
            let message: Data
            if let cipher = self.cipher {
                do {
                    message = try cipher.encrypt(type: Wire.bye, payload: ClientConnection.reasonPayload(reason))
                } catch {
                    self.cancelNow()
                    return
                }
            } else {
                message = ClientConnection.unencryptedFrame(
                    type: Wire.bye,
                    payload: ClientConnection.cleartextReasonPayload(reason)
                )
            }
            self.finishAndClose(message: message)
        }
    }

    /// Sends a cleartext HOST_HELLO instead of HOST_HELLO, then closes. Used for a version mismatch.
    func rejectHandshake(payload: Data) {
        queue.async {
            guard self.open, !self.closing else { return }
            self.closing = true
            self.cancelHandshakeTimer()
            self.finishAndClose(message: ClientConnection.unencryptedFrame(type: Wire.hostHello, payload: payload))
        }
    }

    private func finishAndClose(message: Data) {
        addBacklog(bytes: message.count, frames: 0)
        connection.send(
            content: message,
            contentContext: .finalMessage,
            isComplete: true,
            completion: .contentProcessed { [weak self] _ in
                guard let self else { return }
                self.removeBacklog(bytes: message.count, frames: 0)
                self.queue.asyncAfter(deadline: .now() + .milliseconds(50)) { [weak self] in
                    self?.cancelNow()
                }
            }
        )
        queue.asyncAfter(deadline: .now() + 1.0) { [weak self] in self?.cancelNow() }
    }

    @discardableResult
    private func sendEncryptedOnQueue(
        type: UInt8,
        payload: Data,
        trackedBytes: Int,
        trackedFrames: Int,
        onProcessed: ((UInt64) -> Void)? = nil
    ) -> Bool {
        guard open, !closing, let cipher else {
            removeBacklog(bytes: trackedBytes, frames: trackedFrames)
            return false
        }
        let encrypted: Data
        do {
            encrypted = try cipher.encrypt(type: type, payload: payload)
        } catch {
            removeBacklog(bytes: trackedBytes, frames: trackedFrames)
            notifyClosed("encryption failed: \(error.localizedDescription)")
            return false
        }
        connection.send(content: encrypted, completion: .contentProcessed { [weak self] error in
            guard let self else { return }
            self.removeBacklog(bytes: trackedBytes, frames: trackedFrames)
            if let error {
                self.notifyClosed("send failed: \(error.localizedDescription)")
            } else {
                onProcessed?(hostUptimeMicros())
            }
        })
        return true
    }

    private func addBacklog(bytes: Int, frames: Int) {
        backlogLock.lock()
        _pendingBytes += bytes
        _pendingFrames += frames
        backlogLock.unlock()
    }

    private func removeBacklog(bytes: Int, frames: Int) {
        backlogLock.lock()
        _pendingBytes = max(0, _pendingBytes - bytes)
        _pendingFrames = max(0, _pendingFrames - frames)
        backlogLock.unlock()
    }

    private func startHandshakeTimer() {
        cancelHandshakeTimer()
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 15)
        timer.setEventHandler { [weak self] in
            guard let self, self.open, !self.closing, self.cipher == nil else { return }
            self.close(reason: "handshake timed out")
        }
        timer.resume()
        handshakeTimer = timer
    }

    private func cancelHandshakeTimer() {
        handshakeTimer?.cancel()
        handshakeTimer = nil
    }

    private func cancelNow() {
        guard open else { return }
        open = false
        closing = true
        cancelHandshakeTimer()
        connection.cancel()
    }

    private func notifyClosed(_ reason: String) {
        guard !closedNotified else { return }
        closedNotified = true
        open = false
        closing = true
        cancelHandshakeTimer()
        let handler = onClosed
        onClientHello = nil
        onMessage = nil
        onPresented = nil
        onAck = nil
        onClosed = nil
        connection.stateUpdateHandler = nil
        connection.cancel()
        handler?(reason)
    }

    private func readPeer() {
        guard case let .hostPort(host, port)? = connection.currentPath?.remoteEndpoint else { return }
        let hostText = "\(host)"
        let rawLoopback = connection.currentPath?.usesInterfaceType(.loopback) == true
            || ClientConnection.isLoopbackHost(hostText)
        let loopback = treatLoopbackAsWifi ? false : rawLoopback
        infoLock.lock()
        _peer = "\(hostText):\(port.rawValue)"
        _isLoopback = loopback
        infoLock.unlock()
    }

    private static func isLoopbackHost(_ host: String) -> Bool {
        let bare = host.split(separator: "%", maxSplits: 1).first.map(String.init) ?? host
        return bare == "127.0.0.1"
            || bare == "::1"
            || bare == "localhost"
            || bare.hasPrefix("127.")
            || bare.lowercased().hasPrefix("::ffff:127.")
    }

    private func receiveHeader() {
        receiveExactly(5, accumulated: Data()) { [weak self] header in
            guard let self, self.open, !self.closing else { return }
            guard let header, header.count == 5 else { return }
            let type = header[header.startIndex]
            let length = (Int(header[header.startIndex + 1]) << 24)
                | (Int(header[header.startIndex + 2]) << 16)
                | (Int(header[header.startIndex + 3]) << 8)
                | Int(header[header.startIndex + 4])

            guard let cipher = self.cipher else {
                guard type == Wire.clientHello else {
                    self.close(reason: "handshake required")
                    return
                }
                guard length > 0, length <= ClientConnection.maximumHandshakePayload else {
                    // §4 step 1: an out-of-range CLIENT_HELLO length closes with no reply.
                    self.close(reason: nil)
                    return
                }
                self.receiveExactly(length, accumulated: Data()) { [weak self] payload in
                    guard let self, self.open, !self.closing else { return }
                    guard let payload else { return }
                    self.cancelHandshakeTimer()
                    // Pause reading until completeHandshake installs the cipher and sends HOST_HELLO.
                    self.onClientHello?(payload)
                }
                return
            }

            guard length >= WireCipher.tagLength,
                  length <= ClientConnection.maximumPayload + WireCipher.tagLength else {
                self.notifyClosed("invalid encrypted frame length")
                return
            }
            self.receiveExactly(length, accumulated: Data()) { [weak self] body in
                guard let self, self.open, !self.closing else { return }
                guard let body else { return }
                let plaintext: Data
                do {
                    plaintext = try cipher.decrypt(header: header, body: body)
                } catch {
                    self.notifyClosed("authentication failed")
                    return
                }
                if type == Wire.ping {
                    let tracked = plaintext.count + WireCipher.headerLength + WireCipher.tagLength
                    self.addBacklog(bytes: tracked, frames: 0)
                    guard self.sendEncryptedOnQueue(
                        type: Wire.hostPong,
                        payload: plaintext,
                        trackedBytes: tracked,
                        trackedFrames: 0
                    ) else {
                        return
                    }
                    self.receiveHeader()
                    return
                }
                if type == Wire.pong {
                    self.recordPong(plaintext, receivedMicros: DispatchTime.now().uptimeNanoseconds / 1000)
                    self.receiveHeader()
                    return
                }
                if type == Wire.presented {
                    self.onPresented?(plaintext, hostUptimeMicros())
                    self.receiveHeader()
                    return
                }
                if type == Wire.presentedAck {
                    if plaintext.count >= 8 {
                        let bytes = [UInt8](plaintext)
                        let pts = (0..<8).reduce(UInt64(0)) { ($0 << 8) | UInt64(bytes[$1]) }
                        var stats: AckStats?
                        if bytes.count >= 16 {
                            stats = AckStats(
                                tabletUs: (0..<4).reduce(UInt32(0)) { ($0 << 8) | UInt32(bytes[8 + $1]) },
                                decodeUs: (0..<4).reduce(UInt32(0)) { ($0 << 8) | UInt32(bytes[12 + $1]) }
                            )
                        }
                        self.onAck?(pts, stats)
                    }
                    self.receiveHeader()
                    return
                }
                self.onMessage?(type, plaintext)
                self.receiveHeader()
            }
        }
    }

    private func receiveExactly(_ count: Int, accumulated: Data, completion: @escaping (Data?) -> Void) {
        if accumulated.count >= count {
            completion(Data(accumulated.prefix(count)))
            return
        }
        let missing = count - accumulated.count
        connection.receive(minimumIncompleteLength: 1, maximumLength: missing) { [weak self] data, _, isComplete, error in
            guard let self, self.open, !self.closing else { return }
            var buffer = accumulated
            if let data, !data.isEmpty { buffer.append(data) }
            if buffer.count >= count {
                completion(Data(buffer.prefix(count)))
                return
            }
            if error != nil || isComplete {
                completion(nil)
                self.notifyClosed("connection closed")
                return
            }
            self.receiveExactly(count, accumulated: buffer, completion: completion)
        }
    }

    static func unencryptedFrame(type: UInt8, payload: Data) -> Data {
        var message = Data(capacity: payload.count + 5)
        message.append(type)
        var bigEndian = UInt32(payload.count).bigEndian
        withUnsafeBytes(of: &bigEndian) { message.append(contentsOf: $0) }
        message.append(payload)
        return message
    }

    static func reasonPayload(_ reason: String) -> Data {
        (try? JSONSerialization.data(
            withJSONObject: ["reason": reason],
            options: [.sortedKeys, .withoutEscapingSlashes]
        )) ?? Data()
    }

    static func cleartextReasonPayload(_ reason: String) -> Data {
        (try? JSONSerialization.data(
            withJSONObject: ["protocol": V3.protocolVersion, "reason": reason],
            options: [.sortedKeys, .withoutEscapingSlashes]
        )) ?? Data()
    }
}

final class Server {
    var onReady: ((UInt16) -> Void)?
    var onError: ((String) -> Void)?
    var onNewClient: ((ClientConnection) -> Void)?
    var onClientHello: ((ClientConnection, Data) -> Void)?
    var onClientClosed: ((ClientConnection, String) -> Void)?
    var onMessage: ((ClientConnection, UInt8, Data) -> Void)?

    private let hostId: String
    private var serviceName: String
    private let requestedPort: UInt16
    private let advertise: Bool
    private let treatLoopbackAsWifi: Bool
    private let queue = DispatchQueue(label: "com.andresmarpz.sidetab.server")
    private var listener: NWListener?
    private var clients: [ObjectIdentifier: ClientConnection] = [:]
    private(set) var port: UInt16 = 0

    init(
        hostId: String,
        serviceName: String,
        port: UInt16,
        advertise: Bool,
        treatLoopbackAsWifi: Bool = false
    ) {
        self.hostId = hostId
        self.serviceName = serviceName
        self.requestedPort = port
        self.advertise = advertise
        self.treatLoopbackAsWifi = treatLoopbackAsWifi
        self.port = port
    }

    func start() {
        queue.async { [weak self] in
            guard let self else { return }
            guard let endpointPort = NWEndpoint.Port(rawValue: self.requestedPort) else {
                DispatchQueue.main.async { self.onError?("invalid port \(self.requestedPort)") }
                return
            }
            let parameters = NWParameters.tcp
            parameters.allowLocalEndpointReuse = true
            if let tcp = parameters.defaultProtocolStack.transportProtocol as? NWProtocolTCP.Options {
                tcp.noDelay = true
            }
            do {
                let listener = try NWListener(using: parameters, on: endpointPort)
                if self.advertise {
                    listener.service = self.makeService()
                }
                listener.stateUpdateHandler = { [weak self, weak listener] state in
                    guard let self else { return }
                    switch state {
                    case .ready:
                        self.port = listener?.port?.rawValue ?? self.requestedPort
                        let ready = self.port
                        DispatchQueue.main.async { self.onReady?(ready) }
                    case .failed(let error):
                        DispatchQueue.main.async { self.onError?("listener failed: \(error.localizedDescription)") }
                    default:
                        break
                    }
                }
                listener.newConnectionHandler = { [weak self] connection in
                    self?.accept(connection)
                }
                self.listener = listener
                listener.start(queue: self.queue)
            } catch {
                DispatchQueue.main.async { self.onError?("could not start listener: \(error.localizedDescription)") }
            }
        }
    }

    func updateAdvertisement(serviceName: String) {
        queue.async { [weak self] in
            guard let self else { return }
            self.serviceName = serviceName
            if self.advertise, let listener = self.listener {
                listener.service = self.makeService()
            }
        }
    }

    func stop() {
        queue.sync {
            listener?.stateUpdateHandler = nil
            listener?.newConnectionHandler = nil
            listener?.cancel()
            listener = nil
            let all = Array(clients.values)
            clients.removeAll()
            for client in all {
                client.close(reason: nil)
            }
        }
    }

    private func makeService() -> NWListener.Service {
        var txt = NWTXTRecord()
        txt["id"] = hostId
        txt["name"] = serviceName
        txt["os"] = "macos"
        txt["proto"] = "3"
        return NWListener.Service(name: serviceName, type: "_sidetab._tcp", txtRecord: txt)
    }

    private func accept(_ connection: NWConnection) {
        let client = ClientConnection(connection: connection, treatLoopbackAsWifi: treatLoopbackAsWifi)
        let key = ObjectIdentifier(client)
        clients[key] = client
        client.onClientHello = { [weak self, weak client] payload in
            guard let client else { return }
            DispatchQueue.main.async { self?.onClientHello?(client, payload) }
        }
        client.onMessage = { [weak self, weak client] type, payload in
            guard let client else { return }
            DispatchQueue.main.async { self?.onMessage?(client, type, payload) }
        }
        client.onClosed = { [weak self, weak client] reason in
            guard let self, let client else { return }
            self.queue.async {
                self.clients.removeValue(forKey: ObjectIdentifier(client))
            }
            DispatchQueue.main.async { self.onClientClosed?(client, reason) }
        }
        DispatchQueue.main.async { [weak self] in self?.onNewClient?(client) }
        client.start()
    }
}
