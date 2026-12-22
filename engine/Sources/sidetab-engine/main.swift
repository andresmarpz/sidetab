import Foundation
import AppKit
import CoreGraphics
import ApplicationServices
import CryptoKit

struct Options {
    var controlStdio = false
    var port: UInt16 = 7878
    var noBonjour = false
    var serial: UInt32 = 1
    var dataDir: String?
    var treatLoopbackAsWifi = false
    var qrTTLSeconds: TimeInterval = 120
    var checkVectorsPath: String?
    var checkPolicyVectorsPath: String?
    var benchPolicySessions: Int?
    var checkRegionVectorsPath: String?
    var checkRegionGPU = false
    var checkRegionCopy = false
    var checkStillImage = false
    var noRegions = false
    var noRegionCopy = false
    var checkFrontBuffer = false
    var forceFront = false
    /// Wi-Fi link budget (`docs/specs/05-link-budget.md` §5.5). Off restores the old behaviour.
    var linkBudget = ProcessInfo.processInfo.environment["SIDETAB_LINK_BUDGET"] != "0"
    var noHighRefresh = false
    var settings = Settings()
}

private enum ClientState {
    case awaitingHandshake
    case untrusted
    case awaitingHello
    case standby
    case active
}

private enum ReportedState {
    case none
    case standby
    case connected
}

private final class ClientRecord {
    let connection: ClientConnection
    var state: ClientState = .awaitingHandshake
    var reportedState: ReportedState = .none
    var id: String?
    var name: String = "tablet"
    var publicKeyBase64: String?
    var secrets: HandshakeSecrets?
    var revealed = false
    var hello: Hello?

    init(connection: ClientConnection) {
        self.connection = connection
    }
}

struct HandshakeSecrets {
    let clientStatic: Data
    let clientEphemeral: Data
    let commit: Data
    let hostNonce: Data
    let transcript: Data
    let prk: SymmetricKey
}

private final class PendingPairing {
    let record: ClientRecord
    let method: PairMethod
    let id: String
    let name: String
    let publicKeyBase64: String
    let code: String?
    var clientAccepted: Bool?
    var hostAccepted: Bool?
    var timer: DispatchSourceTimer?

    init(record: ClientRecord, method: PairMethod, id: String, name: String, publicKeyBase64: String, code: String?) {
        self.record = record
        self.method = method
        self.id = id
        self.name = name
        self.publicKeyBase64 = publicKeyBase64
        self.code = code
    }
}

final class Engine {
    private static let pairingTimeoutSeconds: TimeInterval = 60

    private let options: Options
    private var hostName: String
    private var settings: Settings

    private var identity: Identity!
    private var trustStore: TrustStore!
    private var control: Control?
    private var server: Server?
    private var telemetry: TelemetryHub?
    private var clients: [ObjectIdentifier: ClientRecord] = [:]
    private var pendingPairing: PendingPairing?
    private let limiter = HandshakeLimiter()
    private var activeQRToken: ActiveQRToken?
    private var lastOutdatedEvent: [String: TimeInterval] = [:]
    private var lastLimitedLog: [String: TimeInterval] = [:]
    private var session: Session?
    private var permissionsTimer: DispatchSourceTimer?
    private var sigtermSource: DispatchSourceSignal?
    private var sigintSource: DispatchSourceSignal?
    private var lastPermissions: (screen: Bool, ax: Bool)?
    private var lastAirDropEveryone: Bool?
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
        installSignalHandlers()

        if options.controlStdio {
            let control = Control()
            control.onCommand = { [weak self] command in self?.handle(command: command) }
            control.onEOF = { [weak self] in self?.shutdown(code: 0) }
            self.control = control
            control.start()
        }

        guard let dataDirURL = resolveDataDir() else {
            let message = "--data-dir is required with --control-stdio"
            emit(["event": "error", "message": message])
            log(message)
            fflush(stdout)
            exit(1)
        }

        do {
            self.identity = try Identity.loadOrCreate(in: dataDirURL)
            self.trustStore = try TrustStore(dataDir: dataDirURL)
            if let savedName = trustStore.loadHostName() {
                self.hostName = savedName
            }
        } catch {
            let message = "could not initialize data dir \(dataDirURL.path): \(error.localizedDescription)"
            emit(["event": "error", "message": message])
            log(message)
            fflush(stdout)
            exit(1)
        }

        log("starting sidetab-engine v3 (id \(identity.id)) on port \(options.port), serial \(options.serial), data-dir \(dataDirURL.path), scale \(settings.scale), \(settings.fps) fps, \(settings.bitrateMbps) Mbps, position \(settings.position), lossless \(settings.lossless)")

        emitIdentity()
        emitTrusted()

        var screenRecording = CGPreflightScreenCaptureAccess()
        if !screenRecording {
            log("screen recording permission missing, requesting it")
            screenRecording = CGRequestScreenCaptureAccess()
        }
        emitPermissions(force: true)
        emitAirDrop()
        startPermissionsTimer()

        let telemetry = TelemetryHub(dataDir: dataDirURL)
        telemetry.onActiveChanged = { [weak self] active in
            self?.session?.setTelemetryEnabled(active)
        }
        telemetry.onCommand = { [weak self] cmd in
            if cmd == "hello" || cmd == "info" {
                Engine.emitFrontmostApp(telemetry, NSWorkspace.shared.frontmostApplication)
            }
            self?.session?.handleTelemetryCommand(cmd)
        }
        self.telemetry = telemetry
        telemetry.start()
        // Frontmost app for the flight recorder (no permission needed).
        NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil,
            queue: .main
        ) { [weak telemetry] note in
            guard let telemetry, telemetry.isActive else { return }
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            Engine.emitFrontmostApp(telemetry, app)
        }

        let server = Server(
            hostId: identity.id,
            serviceName: hostName,
            port: options.port,
            advertise: !options.noBonjour,
            treatLoopbackAsWifi: options.treatLoopbackAsWifi
        )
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
        server.onClientHello = { [weak self] client, payload in self?.handleClientHello(from: client, payload: payload) }
        server.onClientClosed = { [weak self] client, reason in self?.handleClientClosed(client, reason: reason) }
        server.onMessage = { [weak self] client, type, payload in
            self?.handleMessage(from: client, type: type, payload: payload)
        }
        self.server = server
        server.start()
    }

    private func resolveDataDir() -> URL? {
        if let raw = options.dataDir, !raw.isEmpty {
            let expanded = NSString(string: raw).expandingTildeInPath
            return URL(fileURLWithPath: expanded, isDirectory: true)
        }
        if options.controlStdio {
            return nil
        }
        if let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first {
            return appSupport.appendingPathComponent("Sidetab", isDirectory: true)
        }
        return URL(fileURLWithPath: NSString(string: "~/Library/Application Support/Sidetab").expandingTildeInPath, isDirectory: true)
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
        case .configure(let scale, let fps, let bitrateMbps, let position, let prefer, let idleRefresh, let lossless, let dynamicResolution, let regions, let frontBuffer, let highRefresh):
            applyConfiguration(
                scale: scale,
                fps: fps,
                bitrateMbps: bitrateMbps,
                position: position,
                prefer: prefer,
                idleRefresh: idleRefresh,
                lossless: lossless,
                dynamicResolution: dynamicResolution,
                regions: regions,
                frontBuffer: frontBuffer,
                highRefresh: highRefresh
            )
        case .disconnect(let id):
            handleDisconnect(id: id)
        case .pair(let id, let accept):
            handlePairCommand(id: id, accept: accept)
        case .pairQR:
            handlePairQRCommand()
        case .cancelPairQR:
            invalidateQRToken(emitExpiredReason: nil)
        case .forget(let id):
            handleForget(id: id)
        case .rename(let name):
            handleRename(name: name)
        case .mark(let text):
            telemetry?.emitMark(text)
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
        lossless: Bool?,
        dynamicResolution: Bool?,
        regions: Bool?,
        frontBuffer: Bool?,
        highRefresh: Bool?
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
        if let dynamicResolution {
            settings.dynamicResolution = dynamicResolution
        }
        if let regions {
            settings.regions = options.noRegions ? false : regions
        }
        if let frontBuffer {
            settings.frontBuffer = options.forceFront || frontBuffer
        }
        if let highRefresh {
            settings.highRefresh = options.noHighRefresh ? false : highRefresh
        }
        guard settings != old else { return }
        log("configure: scale \(settings.scale), \(settings.fps) fps, \(settings.bitrateMbps) Mbps, position \(settings.position), prefer \(settings.prefer), idleRefresh \(settings.idleRefresh), lossless \(settings.lossless), dynamicResolution \(settings.dynamicResolution), regions \(settings.regions), frontBuffer \(settings.frontBuffer), highRefresh \(settings.highRefresh)")

        let rebuild = settings.scale != old.scale
            || settings.fps != old.fps
            || settings.bitrateMbps != old.bitrateMbps
            || settings.prefer != old.prefer
            || settings.dynamicResolution != old.dynamicResolution
            || settings.regions != old.regions
            || settings.frontBuffer != old.frontBuffer
            || settings.highRefresh != old.highRefresh
        if let session {
            session.reconfigure(settings, rebuild: rebuild)
        }
    }

    private func handleDisconnect(id: String?) {
        log("disconnect requested (id: \(id ?? "active"))")
        if let id {
            let matches = clients.values.filter { $0.id == id }
            for record in matches {
                disconnectClient(record, reason: "disconnected by host")
            }
            return
        }
        guard let currentSession = session,
              let record = clients[ObjectIdentifier(currentSession.client)] else { return }
        disconnectClient(record, reason: "disconnected by host")
    }

    private func handleForget(id: String) {
        log("forget requested for \(id)")
        do {
            if try trustStore.remove(id: id) {
                emitTrusted()
            }
        } catch {
            log("failed to save trusted.json after forget: \(error.localizedDescription)")
        }
        let matches = clients.values.filter { $0.id == id }
        for record in matches {
            if let pending = pendingPairing, pending.record === record {
                cancelPendingPairing(pending, reason: "unpaired")
            }
            disconnectClient(record, reason: "unpaired")
        }
    }

    private func handleRename(name: String) {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, trimmed != hostName else { return }
        hostName = trimmed
        do {
            try trustStore.saveHostName(trimmed)
        } catch {
            log("failed to save host name: \(error.localizedDescription)")
        }
        log("renamed host to \(trimmed)")
        server?.updateAdvertisement(serviceName: trimmed)
        session?.updateHostName(trimmed)
        emitIdentity()
    }

    private func disconnectClient(_ record: ClientRecord, reason: String) {
        clients.removeValue(forKey: ObjectIdentifier(record.connection))
        if let pending = pendingPairing, pending.record === record {
            cancelPendingPairing(pending, reason: reason, notifyPeer: false)
        }
        if let currentSession = session, currentSession.client === record.connection {
            self.session = nil
            currentSession.stop(reason: reason, sendBye: true, closeClient: true)
        } else {
            record.connection.close(reason: reason)
        }
        emitClientDisconnectedIfNeeded(record, reason: reason)
    }

    // MARK: - Clients and Handshake

    private func handleNewClient(_ client: ClientConnection) {
        log("client connected from \(client.peer)")
        clients[ObjectIdentifier(client)] = ClientRecord(connection: client)
    }

    private func handleClientHello(from client: ClientConnection, payload: Data) {
        guard let record = clients[ObjectIdentifier(client)],
              record.state == .awaitingHandshake else { return }
        switch ClientHello.parse(payload) {
        case .invalid:
            log("invalid CLIENT_HELLO from \(client.peer)")
            client.close(reason: "invalid handshake")
        case .outdated(let proto, let name):
            do {
                let reply = try HandshakeResult.versionMismatchHello(identity: identity, hostName: hostName)
                client.rejectHandshake(payload: reply)
            } catch {
                log("could not build version mismatch reply: \(error.localizedDescription)")
                client.close(reason: nil)
                return
            }
            emitOutdated(name: name, protocol: proto, peer: client.peer)
        case .ok(let clientHello):
            let known = trustStore.isTrusted(id: clientHello.id, publicKeyBase64: clientHello.publicKeyBase64)
            if !known, !limiter.allow(peer: client.peer) {
                logLimited(peer: client.peer)
                client.close(reason: "too many pairing attempts")
                return
            }
            let handshake: HandshakeResult
            do {
                handshake = try HandshakeResult.respond(
                    to: clientHello,
                    identity: identity,
                    hostName: hostName
                )
            } catch {
                log("handshake failed for \(client.peer): \(error.localizedDescription)")
                client.close(reason: "handshake failed")
                return
            }
            record.id = clientHello.id
            record.name = clientHello.name
            record.publicKeyBase64 = clientHello.publicKeyBase64
            record.secrets = HandshakeSecrets(
                clientStatic: clientHello.publicKeyData,
                clientEphemeral: clientHello.ephemeralRaw,
                commit: clientHello.commit,
                hostNonce: handshake.hostNonce,
                transcript: handshake.transcript,
                prk: handshake.prk
            )
            record.state = known ? .awaitingHello : .untrusted
            log("handshake complete with \(clientHello.name) (\(clientHello.id)) from \(client.peer), known=\(known), transport=\(client.isLoopback ? "usb" : "wifi")")
            let hostConfirm = Data((known ? #"{"known":true}"# : #"{"known":false}"#).utf8)
            client.completeHandshake(
                hostHelloPayload: handshake.hostHelloPayload,
                cipher: handshake.cipher,
                hostConfirmPayload: hostConfirm
            )
        }
    }

    private func emitOutdated(name: String, protocol proto: Int, peer: String) {
        let key = HandshakeLimiter.sourceKey(peer: peer)
        let now = ProcessInfo.processInfo.systemUptime
        if let last = lastOutdatedEvent[key], now - last < 10 { return }
        lastOutdatedEvent = lastOutdatedEvent.filter { now - $0.value < 10 }
        lastOutdatedEvent[key] = now
        emit(["event": "outdatedClient", "name": name, "protocol": proto])
        log("outdated client \(name) (protocol \(proto))")
    }

    private func logLimited(peer: String) {
        let key = HandshakeLimiter.sourceKey(peer: peer)
        let now = ProcessInfo.processInfo.systemUptime
        if let last = lastLimitedLog[key], now - last < 1 { return }
        lastLimitedLog = lastLimitedLog.filter { now - $0.value < 1 }
        lastLimitedLog[key] = now
        log("limited unknown handshake from \(key)")
    }

    private func handleClientClosed(_ client: ClientConnection, reason: String) {
        log("client \(client.peer) closed: \(reason)")
        guard let record = clients.removeValue(forKey: ObjectIdentifier(client)) else { return }
        if let pending = pendingPairing, pending.record === record {
            cancelPendingPairing(pending, reason: "disconnected", notifyPeer: false)
        }
        if let currentSession = session, currentSession.client === client {
            self.session = nil
            currentSession.stop(reason: reason, sendBye: false, closeClient: false)
        }
        emitClientDisconnectedIfNeeded(record, reason: reason)
    }

    private func handleMessage(from client: ClientConnection, type: UInt8, payload: Data) {
        guard let record = clients[ObjectIdentifier(client)] else { return }
        switch record.state {
        case .awaitingHandshake:
            return
        case .untrusted:
            if type == Wire.pairRequest {
                handlePairRequest(for: record, payload: payload)
            } else if type == Wire.pairConfirm {
                if pendingPairing?.record === record {
                    handlePairConfirm(for: record, payload: payload)
                } else {
                    client.close(reason: "not paired")
                }
            } else {
                if let pending = pendingPairing, pending.record === record {
                    cancelPendingPairing(pending, reason: "not paired", notifyPeer: false)
                }
                log("unpaired client \(record.id ?? client.peer) sent 0x\(String(type, radix: 16)), rejecting")
                client.close(reason: "not paired")
            }
        case .awaitingHello:
            if type == Wire.pairRequest {
                handlePairRequest(for: record, payload: payload)
            } else if type == Wire.pairConfirm {
                if pendingPairing?.record === record {
                    handlePairConfirm(for: record, payload: payload)
                }
            } else if type == Wire.hello {
                if let pending = pendingPairing, pending.record === record {
                    cancelPendingPairing(pending, reason: "pairing cancelled", notifyPeer: false)
                    client.close(reason: "pairing in progress")
                    return
                }
                handleHello(for: record, payload: payload)
            } else {
                log("expected HELLO from \(record.id ?? client.peer), got 0x\(String(type, radix: 16))")
                client.close(reason: "hello required")
            }
        case .standby:
            if type == Wire.activate {
                handleActivate(for: record, payload: payload)
            } else if type == Wire.hello {
                handleHello(for: record, payload: payload)
            }
        case .active:
            if type == Wire.activate {
                handleActivate(for: record, payload: payload)
            } else if type == Wire.hello {
                handleHello(for: record, payload: payload)
            } else if let currentSession = session, currentSession.client === client {
                currentSession.handle(type: type, payload: payload)
            }
        }
    }

    // MARK: - Pairing

    private func handlePairRequest(for record: ClientRecord, payload: Data) {
        guard let request = revealedPairRequest(record, payload: payload) else { return }
        switch request.method {
        case .code:
            handleCodePairRequest(record, request: request)
        case .usb:
            handleUSBPairRequest(record, request: request)
        case .qr:
            handleQRPairRequest(record, request: request)
        }
    }

    private func revealedPairRequest(_ record: ClientRecord, payload: Data) -> PairRequestPayload? {
        guard !record.revealed,
              let secrets = record.secrets,
              let request = PairRequestPayload.parse(payload) else {
            log("invalid PAIR_REQUEST from \(record.connection.peer)")
            record.connection.close(reason: nil)
            return nil
        }
        let commit = HandshakeResult.commit(
            clientStatic: secrets.clientStatic,
            clientEphemeral: secrets.clientEphemeral,
            nonce: request.nonce
        )
        guard constantTimeEquals(commit, secrets.commit) else {
            log("invalid PAIR_REQUEST from \(record.connection.peer)")
            record.connection.close(reason: nil)
            return nil
        }
        record.revealed = true
        return request
    }

    private func handleCodePairRequest(_ record: ClientRecord, request: PairRequestPayload) {
        guard let id = record.id,
              let publicKeyBase64 = record.publicKeyBase64,
              let secrets = record.secrets else { return }
        guard claimPairingSlot(for: record) else { return }
        let code = HandshakeResult.pairCode(
            prk: secrets.prk,
            clientNonce: request.nonce,
            hostNonce: secrets.hostNonce
        )
        let pending = PendingPairing(
            record: record,
            method: .code,
            id: id,
            name: record.name,
            publicKeyBase64: publicKeyBase64,
            code: code
        )
        armPairingTimer(pending)
        pendingPairing = pending
        let transport = record.connection.isLoopback ? "usb" : "wifi"
        log("pairing requested by \(record.name) (\(id)) over \(transport)")
        emit([
            "event": "pairRequest",
            "id": id,
            "name": record.name,
            "code": code,
            "transport": transport,
        ])
    }

    private func handleUSBPairRequest(_ record: ClientRecord, request: PairRequestPayload) {
        guard let id = record.id, let publicKeyBase64 = record.publicKeyBase64 else { return }
        guard record.connection.isLoopback else {
            let reason = "usb pairing is only allowed over usb"
            log("refusing usb pairing from \(id): not loopback")
            sendPairResult(to: record.connection, accept: false, reason: reason)
            record.connection.close(reason: reason)
            return
        }
        guard claimPairingSlot(for: record) else { return }
        let pending = PendingPairing(
            record: record,
            method: .usb,
            id: id,
            name: record.name,
            publicKeyBase64: publicKeyBase64,
            code: nil
        )
        pending.clientAccepted = true
        armPairingTimer(pending)
        pendingPairing = pending
        log("usb pairing requested by \(record.name) (\(id))")
        emitUSBPairRequest(id: id, name: record.name)
    }

    private func handleQRPairRequest(_ record: ClientRecord, request: PairRequestPayload) {
        guard let id = record.id,
              let publicKeyBase64 = record.publicKeyBase64,
              let secrets = record.secrets,
              let proof = request.tokenProof else {
            record.connection.close(reason: nil)
            return
        }
        let reason = "qr code expired or invalid"
        let now = ProcessInfo.processInfo.systemUptime
        guard let token = activeQRToken, !token.isExpired(now: now) else {
            if let token = activeQRToken, token.isExpired(now: now) {
                invalidateQRToken(emitExpiredReason: "timed out")
            }
            log("QR pairing from \(id) refused: no active token")
            sendPairResult(to: record.connection, accept: false, reason: reason)
            record.connection.close(reason: reason)
            return
        }
        guard HandshakeResult.verifyQRProof(token: token.tokenBytes, transcript: secrets.transcript, proof: proof) else {
            token.failedAttempts += 1
            if token.failedAttempts >= ActiveQRToken.maxFailedAttempts {
                invalidateQRToken(emitExpiredReason: "too many failed attempts")
            }
            log("QR pairing from \(id) refused: bad proof")
            sendPairResult(to: record.connection, accept: false, reason: reason)
            record.connection.close(reason: reason)
            return
        }

        invalidateQRToken(emitExpiredReason: nil)
        if let pending = pendingPairing, pending.id == id, pending.record !== record {
            cancelPendingPairing(pending, reason: "replaced")
        }
        replaceDuplicateConnections(keeping: record)
        do {
            _ = try trustStore.addOrUpdate(id: id, name: record.name, publicKeyBase64: publicKeyBase64)
            emitTrusted()
        } catch {
            log("failed to persist QR paired client \(id): \(error.localizedDescription)")
            sendPairResult(to: record.connection, accept: false, reason: "storage error")
            record.connection.close(reason: "storage error")
            return
        }
        record.state = .awaitingHello
        record.secrets = nil
        log("paired \(record.name) (\(id)): qr")
        emitPairDone(id: id, name: record.name, accept: true, reason: "qr", method: .qr)
        sendPairResult(to: record.connection, accept: true, reason: "qr")
    }

    private func claimPairingSlot(for record: ClientRecord) -> Bool {
        guard let id = record.id else { return false }
        guard let existing = pendingPairing else { return true }
        guard existing.id == id else {
            log("rejecting pairing from \(id): busy pairing with \(existing.id)")
            record.connection.close(reason: "busy pairing")
            return false
        }
        cancelPendingPairing(existing, reason: "replaced", notifyPeer: existing.record !== record)
        return true
    }

    private func armPairingTimer(_ pending: PendingPairing) {
        let timer = DispatchSource.makeTimerSource(queue: .main)
        timer.schedule(deadline: .now() + Engine.pairingTimeoutSeconds)
        timer.setEventHandler { [weak self, weak pending] in
            guard let self, let pending else { return }
            self.finishPairing(pending, accept: false, reason: "timed out")
        }
        timer.resume()
        pending.timer = timer
    }

    private func handlePairConfirm(for record: ClientRecord, payload: Data) {
        guard let pending = pendingPairing, pending.record === record else { return }
        guard let object = (try? JSONSerialization.jsonObject(with: payload)) as? [String: Any],
              let accept = parseStrictBool(object["accept"]) else {
            finishPairing(pending, accept: false, reason: "invalid confirmation")
            return
        }
        if pending.method == .usb {
            if !accept {
                finishPairing(pending, accept: false, reason: "declined by tablet")
            }
            return
        }
        if !accept {
            finishPairing(pending, accept: false, reason: "declined by tablet")
            return
        }
        pending.clientAccepted = true
        if pending.hostAccepted == true {
            finishPairing(pending, accept: true, reason: "accepted")
        }
    }

    private func handlePairCommand(id: String, accept: Bool) {
        guard let pending = pendingPairing, pending.id == id else {
            log("ignoring pair command for \(id): no matching pending request")
            return
        }
        if pending.method == .usb || !accept {
            finishPairing(pending, accept: accept, reason: accept ? "accepted" : "declined by host")
            return
        }
        pending.hostAccepted = true
        if pending.clientAccepted == true {
            finishPairing(pending, accept: true, reason: "accepted")
        }
    }

    private func finishPairing(_ pending: PendingPairing, accept: Bool, reason: String) {
        guard pendingPairing === pending else { return }
        pending.timer?.cancel()
        pending.timer = nil
        pendingPairing = nil
        let method = pending.method

        if accept {
            replaceDuplicateConnections(keeping: pending.record)
            do {
                _ = try trustStore.addOrUpdate(
                    id: pending.id,
                    name: pending.name,
                    publicKeyBase64: pending.publicKeyBase64
                )
                emitTrusted()
            } catch {
                log("failed to persist paired client \(pending.id): \(error.localizedDescription)")
                emitPairDone(id: pending.id, name: pending.name, accept: false, reason: "storage error", method: method)
                sendPairResult(to: pending.record.connection, accept: false, reason: "storage error")
                pending.record.connection.close(reason: "storage error")
                return
            }
            pending.record.state = .awaitingHello
            pending.record.secrets = nil
            log("paired \(pending.name) (\(pending.id)): \(reason)")
            emitPairDone(id: pending.id, name: pending.name, accept: true, reason: reason, method: method)
            sendPairResult(to: pending.record.connection, accept: true, reason: reason)
            return
        }

        log("pairing failed for \(pending.name) (\(pending.id)): \(reason)")
        emitPairDone(id: pending.id, name: pending.name, accept: false, reason: reason, method: method)
        sendPairResult(to: pending.record.connection, accept: false, reason: reason)
        pending.record.connection.close(reason: reason)
    }

    private func cancelPendingPairing(_ pending: PendingPairing, reason: String, notifyPeer: Bool = true) {
        guard pendingPairing === pending else { return }
        pending.timer?.cancel()
        pending.timer = nil
        pendingPairing = nil
        emitPairDone(id: pending.id, name: pending.name, accept: false, reason: reason, method: pending.method)
        if notifyPeer {
            sendPairResult(to: pending.record.connection, accept: false, reason: reason)
            pending.record.connection.close(reason: reason)
        }
    }

    private func sendPairResult(to client: ClientConnection, accept: Bool, reason: String) {
        let body: [String: Any] = ["accept": accept, "reason": reason]
        guard let data = try? JSONSerialization.data(
            withJSONObject: body,
            options: [.sortedKeys, .withoutEscapingSlashes]
        ) else { return }
        client.send(type: Wire.pairResult, payload: data)
    }

    // MARK: - QR token

    private func handlePairQRCommand() {
        invalidateQRToken(emitExpiredReason: nil)
        guard let port = server?.port, port > 0 else {
            emit(["event": "pairQR", "error": "Server is still starting. Try again in a moment."])
            return
        }
        let addresses = NetworkAddresses.lanAddresses(includeLoopback: options.treatLoopbackAsWifi)
        guard !addresses.isEmpty else {
            emit(["event": "pairQR", "error": "No local network address found. Connect to Wi-Fi or Ethernet and try again."])
            return
        }
        let tokenBytes: Data
        do {
            tokenBytes = try HandshakeResult.randomBytes(count: 16)
        } catch {
            log("could not generate QR token: \(error.localizedDescription)")
            emit(["event": "pairQR", "error": "Could not create a pairing code."])
            return
        }
        let ttl = options.qrTTLSeconds
        let token = ActiveQRToken(tokenBytes: tokenBytes, ttl: ttl)
        let timer = DispatchSource.makeTimerSource(queue: .main)
        timer.schedule(deadline: .now() + ttl)
        timer.setEventHandler { [weak self] in
            self?.invalidateQRToken(emitExpiredReason: "timed out")
        }
        timer.resume()
        token.timer = timer
        activeQRToken = token

        let uri = PairURI.build(
            hostId: identity.id,
            name: hostName,
            addresses: addresses,
            port: port,
            tokenBytes: tokenBytes
        )
        log("generated QR pairing token (ttl \(Int(ttl))s, \(addresses.count) address(es))")
        emit([
            "event": "pairQR",
            "uri": uri,
            "addresses": addresses,
            "port": Int(port),
            "ttlSec": Int(ttl),
        ])
    }

    private func invalidateQRToken(emitExpiredReason: String?) {
        activeQRToken?.timer?.cancel()
        activeQRToken?.timer = nil
        activeQRToken = nil
        if let reason = emitExpiredReason {
            emit(["event": "pairQR", "expired": true, "reason": reason])
        }
    }

    // MARK: - Sessions, Standby, Activation

    private func handleHello(for record: ClientRecord, payload: Data) {
        guard let hello = Hello.parse(payload) else {
            log("invalid HELLO from \(record.id ?? record.connection.peer)")
            record.connection.close(reason: "invalid hello")
            return
        }
        guard let id = record.id,
              let pubKey = record.publicKeyBase64,
              trustStore.isTrusted(id: id, publicKeyBase64: pubKey) else {
            record.connection.close(reason: "not paired")
            return
        }

        replaceDuplicateConnections(keeping: record)

        let displayName = hello.device.isEmpty ? record.name : hello.device
        record.name = displayName
        if (try? trustStore.touch(id: id, name: displayName)) == true {
            emitTrusted()
        }
        record.hello = hello

        if hello.active {
            activateClient(record)
        } else {
            if let currentSession = session, currentSession.client === record.connection {
                deactivateActiveClient(deactivatedReason: nil)
            } else {
                record.state = .standby
                emitClientStandby(record)
            }
        }
    }

    private func handleActivate(for record: ClientRecord, payload: Data) {
        guard let object = (try? JSONSerialization.jsonObject(with: payload)) as? [String: Any],
              let active = parseStrictBool(object["active"]) else {
            log("invalid ACTIVATE payload from \(record.id ?? record.connection.peer)")
            return
        }
        guard record.hello != nil else {
            record.connection.close(reason: "hello required")
            return
        }
        if active {
            if record.state == .active, session?.client === record.connection {
                return
            }
            log("activating client \(record.name) (\(record.id ?? "?"))")
            activateClient(record)
        } else {
            if record.state == .active, session?.client === record.connection {
                log("deactivating client \(record.name) (\(record.id ?? "?"))")
                deactivateActiveClient(deactivatedReason: nil)
            }
        }
    }

    private func activateClient(_ record: ClientRecord) {
        guard let hello = record.hello else { return }
        // Without Screen Recording, starting a stream only makes macOS prompt again and the
        // tablet reconnect in a loop. Park the tablet with a reason instead; it stays in
        // standby (no auto-retry) until the user taps this computer again.
        guard CGPreflightScreenCaptureAccess() else {
            log("not activating \(record.name): screen recording permission missing")
            if let currentSession = session, currentSession.client === record.connection {
                deactivateActiveClient(deactivatedReason: nil)
            }
            record.state = .standby
            emitClientStandby(record)
            record.connection.send(
                type: Wire.deactivated,
                payload: ClientConnection.reasonPayload("Allow Screen Recording for Sidetab on \(hostName), then tap it again")
            )
            emitPermissions(force: true)
            return
        }
        if let currentSession = session {
            if currentSession.client === record.connection {
                self.session = nil
                currentSession.stop(reason: nil, sendBye: false, closeClient: false)
            } else {
                deactivateActiveClient(deactivatedReason: "another tablet took over")
            }
        }

        let client = record.connection
        let createdSession = Session(
            client: client,
            hello: hello,
            settings: settings,
            hostName: hostName,
            serial: options.serial,
            regionCopyAllowed: !options.noRegionCopy,
            telemetry: telemetry,
            linkBudgetEnabled: options.linkBudget,
            emit: { [weak self] event in self?.emit(event) },
            onScaleChanged: { [weak self] scale in
                DispatchQueue.main.async { self?.settings.scale = scale }
            },
            onStreamChanged: { [weak self, weak client] mode, fps in
                DispatchQueue.main.async {
                    guard let self, let client,
                          self.session?.client === client,
                          let currentRecord = self.clients[ObjectIdentifier(client)] else { return }
                    self.emitClientConnected(record: currentRecord, hello: hello, mode: mode, fps: fps)
                }
            },
            ended: { [weak self] session, reason in
                DispatchQueue.main.async { self?.sessionEnded(session, reason: reason) }
            }
        )
        self.session = createdSession
        record.state = .active
        emitClientConnected(record: record, hello: hello, mode: createdSession.streamMode, fps: createdSession.streamFps)
        createdSession.start()
    }

    private func deactivateActiveClient(deactivatedReason: String?) {
        guard let currentSession = session else { return }
        self.session = nil
        if let record = clients[ObjectIdentifier(currentSession.client)] {
            record.state = .standby
            emitClientStandby(record)
        }
        currentSession.stop(
            reason: nil,
            sendBye: false,
            closeClient: false,
            deactivatedReason: deactivatedReason
        )
    }

    private func replaceDuplicateConnections(keeping record: ClientRecord) {
        guard let id = record.id else { return }
        let duplicates = clients.values.filter { $0 !== record && $0.id == id }
        for other in duplicates {
            log("replacing previous connection from \(id) (\(other.connection.peer))")
            clients.removeValue(forKey: ObjectIdentifier(other.connection))
            if let pending = pendingPairing, pending.record === other {
                cancelPendingPairing(pending, reason: "replaced")
            }
            if let currentSession = session, currentSession.client === other.connection {
                self.session = nil
                currentSession.stop(reason: "replaced", sendBye: false, closeClient: false)
            }
            other.connection.close(reason: "replaced")
            emitClientDisconnectedIfNeeded(other, reason: "replaced")
        }
    }

    private func sessionEnded(_ session: Session, reason: String) {
        guard self.session === session else { return }
        self.session = nil
        if let record = clients.removeValue(forKey: ObjectIdentifier(session.client)) {
            emitClientDisconnectedIfNeeded(record, reason: reason)
        }
    }

    // MARK: - Events

    private func emitIdentity() {
        emit([
            "event": "identity",
            "id": identity.id,
            "name": hostName,
        ])
    }

    private func emitTrusted() {
        emit([
            "event": "trusted",
            "clients": trustStore.eventClients(),
        ])
    }

    private func emitPairDone(id: String, name: String, accept: Bool, reason: String, method: PairMethod) {
        emit([
            "event": "pairDone",
            "id": id,
            "name": name,
            "accept": accept,
            "reason": reason,
            "method": method.rawValue,
        ])
    }

    private func emitUSBPairRequest(id: String, name: String) {
        emit([
            "event": "usbPairRequest",
            "id": id,
            "name": name,
        ])
    }

    private func emitClientConnected(record: ClientRecord, hello: Hello, mode: StreamMode, fps: Int) {
        record.reportedState = .connected
        var event: [String: Any] = [
            "event": "client",
            "state": "connected",
            "device": hello.device,
            "peer": record.connection.peer,
            "transport": record.connection.isLoopback ? "usb" : "wifi",
            "widthPx": hello.widthPx,
            "heightPx": hello.heightPx,
            "streamWidthPx": mode.widthPx,
            "streamHeightPx": mode.heightPx,
            "tilesX": mode.tilesX,
            "tilesY": mode.tilesY,
            "fps": fps,
        ]
        if let id = record.id {
            event["id"] = id
        }
        emit(event)
    }

    private func emitClientStandby(_ record: ClientRecord) {
        record.reportedState = .standby
        var event: [String: Any] = [
            "event": "client",
            "state": "standby",
            "device": record.hello?.device ?? record.name,
            "peer": record.connection.peer,
            "transport": record.connection.isLoopback ? "usb" : "wifi",
        ]
        if let id = record.id {
            event["id"] = id
        }
        if let hello = record.hello {
            event["widthPx"] = hello.widthPx
            event["heightPx"] = hello.heightPx
        }
        emit(event)
    }

    private func emitClientDisconnectedIfNeeded(_ record: ClientRecord, reason: String) {
        guard record.reportedState != .none else { return }
        record.reportedState = .none
        var event: [String: Any] = [
            "event": "client",
            "state": "disconnected",
            "reason": reason,
        ]
        if let id = record.id {
            event["id"] = id
        }
        emit(event)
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
        timer.setEventHandler { [weak self] in
            self?.emitPermissions(force: false)
            self?.emitAirDrop()
        }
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

    /// AirDrop discoverable by "Everyone" keeps the Mac's AWDL radio hopping off channel, which
    /// stalls Wi-Fi streams (benchmarks.md: 41 instead of 56 fps, E2E p95 147 instead of 93 ms).
    /// Reported on change so the app can suggest "Contacts Only" while a tablet is on Wi-Fi.
    private func emitAirDrop() {
        let domain = "com.apple.sharingd" as CFString
        CFPreferencesAppSynchronize(domain)
        let mode = CFPreferencesCopyAppValue("DiscoverableMode" as CFString, domain) as? String
        let everyone = mode == "Everyone"
        guard everyone != lastAirDropEveryone else { return }
        lastAirDropEveryone = everyone
        emit(["event": "airdrop", "everyone": everyone])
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
        if let pending = pendingPairing {
            // §5.1.4 "Cancelling": tell the tablet too (PAIR_RESULT + BYE), best effort before the server stops.
            cancelPendingPairing(pending, reason: "pairing cancelled")
        }
        pendingPairing = nil
        invalidateQRToken(emitExpiredReason: nil)
        clients.removeAll()
        telemetry?.stop()
        telemetry = nil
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

func parseOptions(_ arguments: [String]) -> Options {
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
        case "--data-dir":
            if let value = nextValue() { options.dataDir = value }
        case "--treat-loopback-as-wifi":
            options.treatLoopbackAsWifi = true
        case "--qr-ttl-seconds":
            guard let value = nextValue(), let seconds = Int(value), (1...600).contains(seconds) else {
                fputs("--qr-ttl-seconds must be between 1 and 600\n", stderr)
                exit(2)
            }
            options.qrTTLSeconds = TimeInterval(seconds)
        case "--check-vectors":
            if let value = nextValue() { options.checkVectorsPath = value }
        case "--check-policy-vectors":
            if let value = nextValue() { options.checkPolicyVectorsPath = value }
        case "--bench-policy":
            guard let value = nextValue(), let sessions = Int(value), sessions > 0 else {
                fputs("--bench-policy needs a number of sessions\n", stderr)
                exit(2)
            }
            options.benchPolicySessions = sessions
        case "--check-region-vectors":
            if let value = nextValue() { options.checkRegionVectorsPath = value }
        case "--check-region-gpu":
            options.checkRegionGPU = true
        case "--check-region-copy":
            options.checkRegionCopy = true
        case "--check-front-buffer":
            options.checkFrontBuffer = true
        case "--check-still-image":
            options.checkStillImage = true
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
        case "--no-dynamic-resolution":
            options.settings.dynamicResolution = false
        case "--no-regions":
            options.noRegions = true
            options.settings.regions = false
        case "--no-region-copy":
            options.noRegionCopy = true
        case "--front-buffer":
            options.forceFront = true
            options.settings.frontBuffer = true
        case "--no-link-budget":
            options.linkBudget = false
        case "--high-refresh":
            options.settings.highRefresh = true
        case "--no-high-refresh":
            options.noHighRefresh = true
            options.settings.highRefresh = false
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

extension Engine {
    static func emitFrontmostApp(_ telemetry: TelemetryHub, _ app: NSRunningApplication?) {
        guard telemetry.isActive else { return }
        let name = TelemetryHub.quote(app?.localizedName ?? "")
        let bundle = TelemetryHub.quote(app?.bundleIdentifier ?? "")
        telemetry.emitLine("{\"t\":\"app\",\"tsUs\":\(hostUptimeMicros()),\"name\":\(name),\"bundle\":\(bundle)}")
    }
}

func log(_ message: String) {
    logLock.lock()
    let line = "[\(logFormatter.string(from: Date()))] \(message)\n"
    try? FileHandle.standardError.write(contentsOf: Data(line.utf8))
    logLock.unlock()
}

signal(SIGPIPE, SIG_IGN)
let latencyActivity = ProcessInfo.processInfo.beginActivity(
    options: [.userInitiated, .latencyCritical],
    reason: "Sidetab real-time display streaming"
)
_ = latencyActivity
let options = parseOptions(CommandLine.arguments)
if let path = options.checkVectorsPath {
    exit(VectorCheck.run(path: path))
}
if let path = options.checkPolicyVectorsPath {
    exit(MotionPolicyVectors.run(path: path))
}
if let sessions = options.benchPolicySessions {
    exit(MotionPolicyBench.run(sessions: sessions))
}
if let path = options.checkRegionVectorsPath {
    exit(RegionVectorCheck.run(path: path))
}
if options.checkRegionGPU {
    exit(RegionGPUCheck.run())
}
if options.checkRegionCopy {
    exit(RegionCopyCheck.run())
}
if options.checkFrontBuffer {
    exit(FrontBufferCheck.run())
}
if options.checkStillImage {
    exit(StillImageCheck.run())
}
let application = NSApplication.shared
application.setActivationPolicy(.prohibited)
let engine = Engine(options: options)
engine.start()
application.run()
