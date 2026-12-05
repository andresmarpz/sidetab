import Foundation
import AppKit
import CoreGraphics
import ApplicationServices

struct Options {
    var controlStdio = false
    var port: UInt16 = 7878
    var noBonjour = false
    var serial: UInt32 = 1
    var settings = Settings()
}

final class Engine {
    private let options: Options
    private let hostName: String
    private var settings: Settings

    private var control: Control?
    private var server: Server?
    private var activeClient: ClientConnection?
    private var session: Session?
    private var permissionsTimer: DispatchSourceTimer?
    private var sigtermSource: DispatchSourceSignal?
    private var sigintSource: DispatchSourceSignal?
    private var lastPermissions: (screen: Bool, ax: Bool)?
    private var shuttingDown = false
    private var exited = false
    private var readyReported = false
    private var pendingExit: Int32?

    init(options: Options) {
        self.options = options
        self.settings = options.settings
        self.hostName = Host.current().localizedName ?? ProcessInfo.processInfo.hostName
    }

    func start() {
        log("starting sidetab-engine on port \(options.port), serial \(options.serial), scale \(settings.scale), \(settings.fps) fps, \(settings.bitrateMbps) Mbps, position \(settings.position), lossless \(settings.lossless)")
        installSignalHandlers()

        if options.controlStdio {
            let control = Control()
            control.onCommand = { [weak self] command in self?.handle(command: command) }
            control.onEOF = { [weak self] in self?.shutdown(code: 0) }
            self.control = control
            control.start()
        }

        var screenRecording = CGPreflightScreenCaptureAccess()
        if !screenRecording {
            log("screen recording permission missing, requesting it")
            screenRecording = CGRequestScreenCaptureAccess()
        }
        emitPermissions(force: true)
        startPermissionsTimer()

        let server = Server(serviceName: hostName, port: options.port, advertise: !options.noBonjour)
        server.onReady = { [weak self] port in
            guard let self else { return }
            self.emit(["event": "ready", "port": Int(port), "service": self.hostName])
            log("listening on port \(port), Bonjour name \(self.hostName)")
            self.readyReported = true
            if let code = self.pendingExit {
                self.pendingExit = nil
                self.finishShutdown(code: code)
            }
        }
        server.onError = { [weak self] message in
            guard let self else { return }
            self.emit(["event": "error", "message": message])
            log("server error: \(message)")
            self.pendingExit = nil
            self.finishShutdown(code: 1)
        }
        server.onNewClient = { [weak self] client in self?.handleNewClient(client) }
        server.onClientClosed = { [weak self] client, reason in self?.handleClientClosed(client, reason: reason) }
        server.onMessage = { [weak self] client, type, payload in
            self?.handleMessage(from: client, type: type, payload: payload)
        }
        self.server = server
        server.start()
    }

    private func installSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)

        let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        term.setEventHandler { [weak self] in
            log("received SIGTERM")
            self?.finishShutdown(code: 0)
        }
        term.resume()
        sigtermSource = term

        let intr = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        intr.setEventHandler { [weak self] in
            log("received SIGINT")
            self?.finishShutdown(code: 0)
        }
        intr.resume()
        sigintSource = intr
    }

    // MARK: - Control commands

    private func handle(command: Command) {
        switch command {
        case .configure(let scale, let fps, let bitrateMbps, let position, let prefer, let idleRefresh, let lossless):
            applyConfiguration(
                scale: scale,
                fps: fps,
                bitrateMbps: bitrateMbps,
                position: position,
                prefer: prefer,
                idleRefresh: idleRefresh,
                lossless: lossless
            )
        case .disconnect:
            log("disconnect requested")
            session?.stop(reason: "disconnected by host", sendBye: true)
        case .quit:
            log("quit requested")
            shutdown(code: 0)
        }
    }

    private func applyConfiguration(
        scale: Double?,
        fps: Int?,
        bitrateMbps: Double?,
        position: String?,
        prefer: String?,
        idleRefresh: Bool?,
        lossless: Bool?
    ) {
        let old = settings
        if let scale, scale >= 1, scale <= 4 {
            settings.scale = scale
        }
        if let fps, fps >= 10, fps <= 120 {
            settings.fps = fps
        }
        if let bitrateMbps, bitrateMbps >= 1, bitrateMbps <= 200 {
            settings.bitrateMbps = bitrateMbps
        }
        if let position {
            let normalized = position.lowercased()
            if ["auto", "left", "right"].contains(normalized) {
                settings.position = normalized
            }
        }
        if let prefer {
            let normalized = prefer.lowercased()
            if ["sharpness", "smoothness"].contains(normalized) {
                settings.prefer = normalized
            }
        }
        if let idleRefresh {
            settings.idleRefresh = idleRefresh
        }
        if let lossless {
            settings.lossless = lossless
        }
        guard settings != old else { return }
        log("configure: scale \(settings.scale), \(settings.fps) fps, \(settings.bitrateMbps) Mbps, position \(settings.position), prefer \(settings.prefer), idleRefresh \(settings.idleRefresh), lossless \(settings.lossless)")

        let rebuild = settings.scale != old.scale
            || settings.fps != old.fps
            || settings.bitrateMbps != old.bitrateMbps
            || settings.prefer != old.prefer
        if let session {
            session.reconfigure(settings, rebuild: rebuild)
        }
    }

    // MARK: - Clients

    private func handleNewClient(_ client: ClientConnection) {
        log("client connected from \(client.peer)")
        activeClient = client
        if let session, session.client !== client {
            self.session = nil
            // Server already sent BYE "replaced" to the previous connection.
            session.stop(reason: "replaced", sendBye: false, closeClient: false)
            emit(["event": "client", "state": "disconnected", "reason": "replaced"])
        }
    }

    private func handleClientClosed(_ client: ClientConnection, reason: String) {
        log("client \(client.peer) closed: \(reason)")
        if activeClient === client {
            activeClient = nil
        }
        if let session, session.client === client {
            session.stop(reason: reason, sendBye: false, closeClient: false)
        }
    }

    private func handleMessage(from client: ClientConnection, type: UInt8, payload: Data) {
        guard client === activeClient else { return }
        if let session, session.client === client {
            session.handle(type: type, payload: payload)
            return
        }
        guard type == Wire.hello else {
            log("first message was 0x\(String(type, radix: 16)), expected HELLO")
            client.close(reason: "hello required")
            return
        }
        guard let hello = Hello.parse(payload) else {
            log("invalid HELLO")
            client.close(reason: "invalid hello")
            return
        }

        if let previous = session {
            self.session = nil
            previous.stop(reason: "replaced", sendBye: false, closeClient: false)
            emit(["event": "client", "state": "disconnected", "reason": "replaced"])
        }

        let session = Session(
            client: client,
            hello: hello,
            settings: settings,
            hostName: hostName,
            serial: options.serial,
            emit: { [weak self] event in self?.emit(event) },
            onScaleChanged: { [weak self] scale in
                DispatchQueue.main.async { self?.settings.scale = scale }
            },
            onStreamChanged: { [weak self] mode, fps in
                DispatchQueue.main.async {
                    guard let self, self.activeClient === client else { return }
                    self.emitClientConnected(client: client, hello: hello, mode: mode, fps: fps)
                }
            },
            ended: { [weak self] session, reason in
                DispatchQueue.main.async { self?.sessionEnded(session, reason: reason) }
            }
        )
        self.session = session
        emitClientConnected(client: client, hello: hello, mode: session.streamMode, fps: session.streamFps)
        session.start()
    }

    private func emitClientConnected(client: ClientConnection, hello: Hello, mode: StreamMode, fps: Int) {
        emit([
            "event": "client",
            "state": "connected",
            "device": hello.device,
            "peer": client.peer,
            "transport": client.isLoopback ? "usb" : "wifi",
            "widthPx": hello.widthPx,
            "heightPx": hello.heightPx,
            "streamWidthPx": mode.widthPx,
            "streamHeightPx": mode.heightPx,
            "tilesX": mode.tilesX,
            "tilesY": mode.tilesY,
            "fps": fps,
        ])
    }

    private func sessionEnded(_ session: Session, reason: String) {
        guard self.session === session else { return }
        self.session = nil
        emit(["event": "client", "state": "disconnected", "reason": reason])
    }

    // MARK: - Events, permissions and shutdown

    func emit(_ event: [String: Any]) {
        if let control {
            control.emit(event)
        } else if let line = eventJSON(event) {
            log("event \(line)")
        }
    }

    private func startPermissionsTimer() {
        let timer = DispatchSource.makeTimerSource(queue: .main)
        timer.schedule(deadline: .now() + 5, repeating: 5)
        timer.setEventHandler { [weak self] in self?.emitPermissions(force: false) }
        timer.resume()
        permissionsTimer = timer
    }

    private func emitPermissions(force: Bool) {
        let screen = CGPreflightScreenCaptureAccess()
        let ax = Input.isTrusted
        let changed = lastPermissions == nil
            || lastPermissions!.screen != screen
            || lastPermissions!.ax != ax
        if force || changed || !screen || !ax {
            emit(["event": "permissions", "screenRecording": screen, "accessibility": ax])
        }
        lastPermissions = (screen, ax)
    }

    private func shutdown(code: Int32) {
        guard !shuttingDown else { return }
        if !readyReported {
            guard pendingExit == nil else { return }
            pendingExit = code
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
                guard let self, let pending = self.pendingExit else { return }
                self.pendingExit = nil
                self.finishShutdown(code: pending)
            }
            return
        }
        finishShutdown(code: code)
    }

    private func finishShutdown(code: Int32) {
        guard !shuttingDown else { return }
        shuttingDown = true
        log("shutting down")
        permissionsTimer?.cancel()
        permissionsTimer = nil
        sigtermSource?.cancel()
        sigtermSource = nil
        sigintSource?.cancel()
        sigintSource = nil
        activeClient = nil
        server?.stop()
        server = nil

        let exitNow: () -> Void = { [weak self] in
            guard let self, !self.exited else { return }
            self.exited = true
            VirtualDisplay.destroyLiveOnMain()
            self.control = nil
            fflush(stdout)
            exit(code)
        }

        if let session {
            self.session = nil
            session.stop(reason: nil, sendBye: false, closeClient: true) {
                DispatchQueue.main.async(execute: exitNow)
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5, execute: exitNow)
        } else {
            exitNow()
        }
    }
}

private func parseOptions(_ arguments: [String]) -> Options {
    var options = Options()
    var index = 1
    while index < arguments.count {
        let argument = arguments[index]
        func nextValue() -> String? {
            index += 1
            guard index < arguments.count else { return nil }
            return arguments[index]
        }
        switch argument {
        case "--control-stdio":
            options.controlStdio = true
        case "--no-bonjour":
            options.noBonjour = true
        case "--port":
            if let value = nextValue(), let port = UInt16(value) { options.port = port }
        case "--serial":
            if let value = nextValue(), let serial = UInt32(value) { options.serial = serial }
        case "--scale":
            if let value = nextValue(), let scale = Double(value), scale >= 1, scale <= 4 {
                options.settings.scale = scale
            }
        case "--fps":
            if let value = nextValue(), let fps = Int(value), fps >= 10, fps <= 120 { options.settings.fps = fps }
        case "--bitrate":
            if let value = nextValue(), let bitrate = Double(value), bitrate >= 1, bitrate <= 200 {
                options.settings.bitrateMbps = bitrate
            }
        case "--position":
            if let value = nextValue(), ["auto", "left", "right"].contains(value.lowercased()) {
                options.settings.position = value.lowercased()
            }
        case "--prefer":
            if let value = nextValue(), ["sharpness", "smoothness"].contains(value.lowercased()) {
                options.settings.prefer = value.lowercased()
            }
        case "--no-idle-refresh":
            options.settings.idleRefresh = false
        case "--no-lossless":
            options.settings.lossless = false
        default:
            break
        }
        index += 1
    }
    return options
}

private let logFormatter: DateFormatter = {
    let formatter = DateFormatter()
    formatter.dateFormat = "HH:mm:ss.SSS"
    return formatter
}()

private let logLock = NSLock()

func log(_ message: String) {
    logLock.lock()
    let line = "[\(logFormatter.string(from: Date()))] \(message)\n"
    try? FileHandle.standardError.write(contentsOf: Data(line.utf8))
    logLock.unlock()
}

signal(SIGPIPE, SIG_IGN)
let options = parseOptions(CommandLine.arguments)
let application = NSApplication.shared
application.setActivationPolicy(.prohibited)
let engine = Engine(options: options)
engine.start()
application.run()
