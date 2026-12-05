import Foundation
import AppKit
import CoreGraphics
import ApplicationServices

struct Options {
    var controlStdio = false
    var port: UInt16 = 7878
    var noBonjour = false
    var settings = Settings()
}

final class Engine {
    private let options: Options
    private let hostName: String
    private var settings: Settings

    private var control: Control?
    private var server: Server?
    private var session: Session?
    private var permissionsTimer: DispatchSourceTimer?
    private var lastPermissions: (screen: Bool, ax: Bool)?
    private var shuttingDown = false
    private var readyReported = false
    private var pendingExit: Int32?

    init(options: Options) {
        self.options = options
        self.settings = options.settings
        self.hostName = Host.current().localizedName ?? ProcessInfo.processInfo.hostName
    }

    func start() {
        log("starting sidetab-engine on port \(options.port), scale \(settings.scale), \(settings.fps) fps, \(settings.bitrateMbps) Mbps, position \(settings.position)")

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

    // MARK: - Control commands

    private func handle(command: Command) {
        switch command {
        case .configure(let scale, let fps, let bitrateMbps, let position, let prefer, let idleRefresh):
            applyConfiguration(
                scale: scale,
                fps: fps,
                bitrateMbps: bitrateMbps,
                position: position,
                prefer: prefer,
                idleRefresh: idleRefresh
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
        idleRefresh: Bool?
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
        guard settings != old else { return }
        log("configure: scale \(settings.scale), \(settings.fps) fps, \(settings.bitrateMbps) Mbps, position \(settings.position), prefer \(settings.prefer), idleRefresh \(settings.idleRefresh)")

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
        if let session, session.client !== client {
            session.stop(reason: "replaced", sendBye: false)
            self.session = nil
        }
    }

    private func handleClientClosed(_ client: ClientConnection, reason: String) {
        log("client \(client.peer) closed: \(reason)")
        if let session, session.client === client {
            session.stop(reason: reason, sendBye: false)
        }
    }

    private func handleMessage(from client: ClientConnection, type: UInt8, payload: Data) {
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

        let session = Session(
            client: client,
            hello: hello,
            settings: settings,
            hostName: hostName,
            emit: { [weak self] event in self?.emit(event) },
            ended: { [weak self] session, reason in
                DispatchQueue.main.async { self?.sessionEnded(session, reason: reason) }
            }
        )
        self.session = session
        emit([
            "event": "client",
            "state": "connected",
            "device": hello.device,
            "peer": client.peer,
            "transport": client.isLoopback ? "usb" : "wifi",
            "widthPx": hello.widthPx,
            "heightPx": hello.heightPx,
            "streamWidthPx": session.streamMode.widthPx,
            "streamHeightPx": session.streamMode.heightPx,
            "tilesX": session.streamMode.tilesX,
            "tilesY": session.streamMode.tilesY,
            "fps": session.streamFps,
        ])
        session.start()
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
        // stdin can reach EOF before the listener reports ready; give it a moment so the
        // app still sees the ready event it is waiting for.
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
        session?.teardownNow()
        session = nil
        server?.stop()
        server = nil
        control = nil
        fflush(stdout)
        exit(code)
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
    FileHandle.standardError.write(Data(line.utf8))
    logLock.unlock()
}

let options = parseOptions(CommandLine.arguments)
let application = NSApplication.shared
application.setActivationPolicy(.prohibited)
let engine = Engine(options: options)
engine.start()
application.run()
