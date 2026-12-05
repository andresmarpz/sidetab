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
    static let hostPong: UInt8 = 0x86
    static let bye: UInt8 = 0x87
    static let hostPing: UInt8 = 0x88
}

/// One TCP connection to a tablet, with 5-byte framing and send-backpressure accounting.
final class ClientConnection {
    let connection: NWConnection
    private let queue: DispatchQueue
    private var open = true
    private var closedNotified = false
    private var pendingBytes = 0
    private var pendingFrames = 0

    private(set) var peer = "unknown"
    private(set) var isLoopback = false

    var onMessage: ((UInt8, Data) -> Void)?
    var onClosed: ((String) -> Void)?

    private static let maximumPayload = 4 * 1024 * 1024

    init(connection: NWConnection) {
        self.connection = connection
        self.queue = DispatchQueue(label: "com.andresmarpz.sidetab.client")
        if case let .hostPort(host, port) = connection.endpoint {
            peer = "\(host):\(port.rawValue)"
            isLoopback = ClientConnection.isLoopbackHost("\(host)")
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

    func backlog() -> (frames: Int, bytes: Int) {
        queue.sync { (pendingFrames, pendingBytes) }
    }

    func send(type: UInt8, payload: Data, countAsFrame: Bool = false) {
        let message = ClientConnection.frame(type: type, payload: payload)
        queue.async {
            guard self.open else { return }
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

    /// Sends every tile of one set back to back, in the given order. The whole set
    /// counts as one frame for backpressure.
    func sendTiles(_ payloads: [Data]) {
        guard !payloads.isEmpty else { return }
        let messages = payloads.map { ClientConnection.frame(type: Wire.tile, payload: $0) }
        let total = messages.reduce(0) { $0 + $1.count }
        queue.async {
            guard self.open else { return }
            self.pendingBytes += total
            self.pendingFrames += 1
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
            guard self.open else { return }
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
            self.queue.asyncAfter(deadline: .now() + 1.0) { self.cancelNow() }
        }
    }

    private func cancelNow() {
        guard open else { return }
        open = false
        connection.cancel()
    }

    private func notifyClosed(_ reason: String) {
        guard !closedNotified else { return }
        closedNotified = true
        open = false
        connection.cancel()
        onClosed?(reason)
    }

    private func readPeer() {
        guard case let .hostPort(host, port)? = connection.currentPath?.remoteEndpoint else { return }
        let hostText = "\(host)"
        peer = "\(hostText):\(port.rawValue)"
        isLoopback = ClientConnection.isLoopbackHost(hostText)
    }

    private static func isLoopbackHost(_ host: String) -> Bool {
        host == "127.0.0.1" || host == "::1" || host == "localhost" || host.hasPrefix("127.")
    }

    private func receiveHeader() {
        receiveExactly(5, accumulated: Data()) { header in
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
            self.receiveExactly(length, accumulated: Data()) { payload in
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
        connection.receive(minimumIncompleteLength: 1, maximumLength: missing) { data, _, isComplete, error in
            guard self.open else { return }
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

/// Network.framework TCP listener with Bonjour advertisement. Serves one client at a time.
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
        guard let endpointPort = NWEndpoint.Port(rawValue: requestedPort) else {
            onError?("invalid port \(requestedPort)")
            return
        }
        let parameters = NWParameters.tcp
        parameters.allowLocalEndpointReuse = true
        if let tcp = parameters.defaultProtocolStack.transportProtocol as? NWProtocolTCP.Options {
            tcp.noDelay = true
        }
        do {
            let listener = try NWListener(using: parameters, on: endpointPort)
            if advertise {
                listener.service = NWListener.Service(name: serviceName, type: "_sidetab._tcp")
            }
            listener.stateUpdateHandler = { [weak self] state in
                guard let self else { return }
                switch state {
                case .ready:
                    self.port = listener.port?.rawValue ?? self.requestedPort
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
            listener.start(queue: queue)
        } catch {
            onError?("could not start listener: \(error.localizedDescription)")
        }
    }

    func stop() {
        listener?.cancel()
        listener = nil
        let client = current
        current = nil
        client?.close(reason: nil)
    }

    private func accept(_ connection: NWConnection) {
        let client = ClientConnection(connection: connection)
        let previous = current
        current = client
        client.onMessage = { [weak self] type, payload in
            // Answer pings on the connection queue so RTT stays low while the stream sets up.
            if type == Wire.ping {
                client.send(type: Wire.hostPong, payload: payload)
                return
            }
            DispatchQueue.main.async { self?.onMessage?(client, type, payload) }
        }
        client.onClosed = { [weak self] reason in
            DispatchQueue.main.async { self?.handleClosed(client, reason: reason) }
        }
        DispatchQueue.main.async { self.onNewClient?(client) }
        if let previous, previous !== client {
            previous.close(reason: "replaced")
        }
        client.start()
    }

    private func handleClosed(_ client: ClientConnection, reason: String) {
        if current === client { current = nil }
        onClientClosed?(client, reason)
    }
}
