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

    static let config: UInt8 = 0x81
    static let frame: UInt8 = 0x82
    static let tile: UInt8 = 0x83
    static let still: UInt8 = 0x84
    static let dirty: UInt8 = 0x85
    static let hostPong: UInt8 = 0x86
    static let bye: UInt8 = 0x87
    static let hostPing: UInt8 = 0x88
}

final class ClientConnection {
    let connection: NWConnection
    private let queue: DispatchQueue
    private let infoLock = NSLock()
    private var open = true
    private var closing = false
    private var closedNotified = false
    private var pendingBytes = 0
    private var pendingFrames = 0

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

    var onMessage: ((UInt8, Data) -> Void)?
    var onClosed: ((String) -> Void)?

    private static let maximumPayload = 4 * 1024 * 1024

    init(connection: NWConnection) {
        self.connection = connection
        self.queue = DispatchQueue(label: "com.andresmarpz.sidetab.client")
        if case let .hostPort(host, port) = connection.endpoint {
            let hostText = "\(host)"
            _peer = "\(hostText):\(port.rawValue)"
            _isLoopback = ClientConnection.isLoopbackHost(hostText)
        }
    }

    func start() {
        connection.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                self.readPeer()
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
        queue.sync { (pendingFrames, pendingBytes) }
    }

    func send(type: UInt8, payload: Data, countAsFrame: Bool = false) {
        let message = ClientConnection.frame(type: type, payload: payload)
        queue.async {
            guard self.open, !self.closing else { return }
            self.pendingBytes += message.count
            if countAsFrame { self.pendingFrames += 1 }
            self.connection.send(content: message, completion: .contentProcessed { [weak self] error in
                guard let self else { return }
                self.pendingBytes -= message.count
                if countAsFrame { self.pendingFrames -= 1 }
                if let error {
                    self.notifyClosed("send failed: \(error.localizedDescription)")
                }
            })
        }
    }

    func sendFrame(_ payload: Data, dirty dirtyPayload: Data? = nil) {
        let dirtyMessage = dirtyPayload.map { ClientConnection.frame(type: Wire.dirty, payload: $0) }
        let frameMessage = ClientConnection.frame(type: Wire.frame, payload: payload)
        let total = (dirtyMessage?.count ?? 0) + frameMessage.count
        queue.async {
            guard self.open, !self.closing else { return }
            self.pendingBytes += total
            self.pendingFrames += 1
            if let dirtyMessage {
                self.connection.send(content: dirtyMessage, completion: .contentProcessed { [weak self] error in
                    guard let self else { return }
                    self.pendingBytes -= dirtyMessage.count
                    if let error {
                        self.notifyClosed("send failed: \(error.localizedDescription)")
                    }
                })
            }
            self.connection.send(content: frameMessage, completion: .contentProcessed { [weak self] error in
                guard let self else { return }
                self.pendingBytes -= frameMessage.count
                self.pendingFrames -= 1
                if let error {
                    self.notifyClosed("send failed: \(error.localizedDescription)")
                }
            })
        }
    }

    func sendTiles(_ payloads: [Data], dirty dirtyPayload: Data? = nil) {
        guard !payloads.isEmpty else { return }
        let dirtyMessage = dirtyPayload.map { ClientConnection.frame(type: Wire.dirty, payload: $0) }
        let messages = payloads.map { ClientConnection.frame(type: Wire.tile, payload: $0) }
        let total = (dirtyMessage?.count ?? 0) + messages.reduce(0) { $0 + $1.count }
        queue.async {
            guard self.open, !self.closing else { return }
            self.pendingBytes += total
            self.pendingFrames += 1
            if let dirtyMessage {
                self.connection.send(content: dirtyMessage, completion: .contentProcessed { [weak self] error in
                    guard let self else { return }
                    self.pendingBytes -= dirtyMessage.count
                    if let error {
                        self.notifyClosed("send failed: \(error.localizedDescription)")
                    }
                })
            }
            for (index, message) in messages.enumerated() {
                let last = index == messages.count - 1
                self.connection.send(content: message, completion: .contentProcessed { [weak self] error in
                    guard let self else { return }
                    self.pendingBytes -= message.count
                    if last { self.pendingFrames -= 1 }
                    if let error {
                        self.notifyClosed("send failed: \(error.localizedDescription)")
                    }
                })
            }
        }
    }

    func close(reason: String?) {
        let message = reason.map { ClientConnection.frame(type: Wire.bye, payload: ClientConnection.byePayload($0)) }
        queue.async {
            guard self.open, !self.closing else { return }
            self.closing = true
            guard let message else {
                self.cancelNow()
                return
            }
            self.pendingBytes += message.count
            self.connection.send(content: message, completion: .contentProcessed { [weak self] _ in
                guard let self else { return }
                self.pendingBytes -= message.count
                self.cancelNow()
            })
            self.queue.asyncAfter(deadline: .now() + 1.0) { [weak self] in self?.cancelNow() }
        }
    }

    private func cancelNow() {
        guard open else { return }
        open = false
        closing = true
        connection.cancel()
    }

    private func notifyClosed(_ reason: String) {
        guard !closedNotified else { return }
        closedNotified = true
        open = false
        closing = true
        let handler = onClosed
        onMessage = nil
        onClosed = nil
        connection.stateUpdateHandler = nil
        connection.cancel()
        handler?(reason)
    }

    private func readPeer() {
        guard case let .hostPort(host, port)? = connection.currentPath?.remoteEndpoint else { return }
        let hostText = "\(host)"
        let loopback = connection.currentPath?.usesInterfaceType(.loopback) == true
            || ClientConnection.isLoopbackHost(hostText)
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
            guard length >= 0, length <= ClientConnection.maximumPayload else {
                self.close(reason: "message too large")
                return
            }
            guard length > 0 else {
                self.onMessage?(type, Data())
                self.receiveHeader()
                return
            }
            self.receiveExactly(length, accumulated: Data()) { [weak self] payload in
                guard let self, self.open, !self.closing else { return }
                guard let payload else { return }
                self.onMessage?(type, payload)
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

    private static func frame(type: UInt8, payload: Data) -> Data {
        var message = Data(capacity: payload.count + 5)
        message.append(type)
        var bigEndian = UInt32(payload.count).bigEndian
        withUnsafeBytes(of: &bigEndian) { message.append(contentsOf: $0) }
        message.append(payload)
        return message
    }

    private static func byePayload(_ reason: String) -> Data {
        (try? JSONSerialization.data(withJSONObject: ["reason": reason])) ?? Data()
    }
}

final class Server {
    var onReady: ((UInt16) -> Void)?
    var onError: ((String) -> Void)?
    var onNewClient: ((ClientConnection) -> Void)?
    var onClientClosed: ((ClientConnection, String) -> Void)?
    var onMessage: ((ClientConnection, UInt8, Data) -> Void)?

    private let serviceName: String
    private let requestedPort: UInt16
    private let advertise: Bool
    private let queue = DispatchQueue(label: "com.andresmarpz.sidetab.server")
    private var listener: NWListener?
    private var current: ClientConnection?
    private(set) var port: UInt16 = 0

    init(serviceName: String, port: UInt16, advertise: Bool) {
        self.serviceName = serviceName
        self.requestedPort = port
        self.advertise = advertise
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
                    listener.service = NWListener.Service(name: self.serviceName, type: "_sidetab._tcp")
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

    func stop() {
        queue.sync {
            listener?.stateUpdateHandler = nil
            listener?.newConnectionHandler = nil
            listener?.cancel()
            listener = nil
            let client = current
            current = nil
            client?.close(reason: nil)
        }
    }

    private func accept(_ connection: NWConnection) {
        let client = ClientConnection(connection: connection)
        let previous = current
        current = client
        client.onMessage = { [weak self, weak client] type, payload in
            guard let client else { return }
            if type == Wire.ping {
                client.send(type: Wire.hostPong, payload: payload)
                return
            }
            if type == Wire.pong {
                client.recordPong(payload, receivedMicros: DispatchTime.now().uptimeNanoseconds / 1000)
                return
            }
            DispatchQueue.main.async { self?.onMessage?(client, type, payload) }
        }
        client.onClosed = { [weak self, weak client] reason in
            guard let self, let client else { return }
            self.queue.async {
                if self.current === client { self.current = nil }
            }
            DispatchQueue.main.async { self.onClientClosed?(client, reason) }
        }
        DispatchQueue.main.async { [weak self] in self?.onNewClient?(client) }
        if let previous, previous !== client {
            previous.close(reason: "replaced")
        }
        client.start()
    }
}
