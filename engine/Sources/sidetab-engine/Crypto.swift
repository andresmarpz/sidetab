import Foundation
import CryptoKit
import Security
import Darwin

enum CryptoError: Error, LocalizedError {
    case invalidKeyFile(String)
    case randomGenerationFailed(OSStatus)
    case invalidFrame
    case counterExhausted
    case ioFailed(String)

    var errorDescription: String? {
        switch self {
        case .invalidKeyFile(let detail): return "invalid identity key: \(detail)"
        case .randomGenerationFailed(let status): return "random generation failed (\(status))"
        case .invalidFrame: return "invalid encrypted frame"
        case .counterExhausted: return "frame counter limit reached"
        case .ioFailed(let detail): return detail
        }
    }
}

enum AtomicFile {
    static func ensureDirectory(_ url: URL) throws {
        var isDir: ObjCBool = false
        if FileManager.default.fileExists(atPath: url.path, isDirectory: &isDir) {
            if isDir.boolValue { return }
            throw CryptoError.ioFailed("path exists and is not a directory: \(url.path)")
        }
        try FileManager.default.createDirectory(
            at: url,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: NSNumber(value: Int16(0o700))]
        )
    }

    static func write(_ data: Data, to destination: URL, mode: mode_t = 0o600) throws {
        let directory = destination.deletingLastPathComponent()
        try ensureDirectory(directory)

        let tempName = ".\(destination.lastPathComponent).tmp.\(ProcessInfo.processInfo.processIdentifier).\(UUID().uuidString)"
        let tempURL = directory.appendingPathComponent(tempName)
        let fd = open(tempURL.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, mode)
        guard fd >= 0 else {
            throw CryptoError.ioFailed("open temp file failed: \(String(cString: strerror(errno)))")
        }

        var writtenOK = false
        var fdOpen = true
        defer {
            if fdOpen {
                _ = close(fd)
            }
            if !writtenOK {
                unlink(tempURL.path)
            }
        }

        try data.withUnsafeBytes { rawBuffer in
            guard let base = rawBuffer.baseAddress else { return }
            var offset = 0
            while offset < rawBuffer.count {
                let count = Darwin.write(fd, base.advanced(by: offset), rawBuffer.count - offset)
                if count < 0 {
                    if errno == EINTR { continue }
                    throw CryptoError.ioFailed("write failed: \(String(cString: strerror(errno)))")
                }
                offset += count
            }
        }
        if fchmod(fd, mode) != 0 {
            throw CryptoError.ioFailed("fchmod failed: \(String(cString: strerror(errno)))")
        }
        if fsync(fd) != 0 {
            throw CryptoError.ioFailed("fsync failed: \(String(cString: strerror(errno)))")
        }
        fdOpen = false
        if close(fd) != 0 {
            throw CryptoError.ioFailed("close failed: \(String(cString: strerror(errno)))")
        }

        if rename(tempURL.path, destination.path) != 0 {
            throw CryptoError.ioFailed("rename failed: \(String(cString: strerror(errno)))")
        }
        writtenOK = true
    }
}

/// Long-term P-256 host identity. Stored in `identity.key` as the 32-byte raw private scalar.
struct Identity {
    let privateKey: P256.KeyAgreement.PrivateKey
    let publicKeyData: Data
    let publicKeyBase64: String
    let id: String

    static let fileName = "identity.key"

    init(privateKey: P256.KeyAgreement.PrivateKey) {
        self.privateKey = privateKey
        let x963 = privateKey.publicKey.x963Representation
        self.publicKeyData = x963
        self.publicKeyBase64 = x963.base64EncodedString()
        self.id = Identity.deviceID(forPublicKey: x963)
    }

    static func deviceID(forPublicKey publicKeyData: Data) -> String {
        let digest = SHA256.hash(data: publicKeyData)
        return digest.prefix(16).map { String(format: "%02x", $0) }.joined()
    }

    static func loadOrCreate(in dataDir: URL) throws -> Identity {
        try AtomicFile.ensureDirectory(dataDir)
        let keyURL = dataDir.appendingPathComponent(fileName)
        if FileManager.default.fileExists(atPath: keyURL.path) {
            let data = try Data(contentsOf: keyURL)
            guard data.count == 32 else {
                throw CryptoError.invalidKeyFile("expected 32 raw scalar bytes, got \(data.count)")
            }
            let privateKey = try P256.KeyAgreement.PrivateKey(rawRepresentation: data)
            _ = chmod(keyURL.path, 0o600)
            return Identity(privateKey: privateKey)
        }
        let privateKey = P256.KeyAgreement.PrivateKey()
        try AtomicFile.write(privateKey.rawRepresentation, to: keyURL, mode: 0o600)
        return Identity(privateKey: privateKey)
    }

    static func parseUncompressedPublicKey(_ data: Data) -> P256.KeyAgreement.PublicKey? {
        guard data.count == 65, data[data.startIndex] == 0x04 else { return nil }
        return try? P256.KeyAgreement.PublicKey(x963Representation: data)
    }
}

enum V3 {
    static let protocolVersion = 3
    static let commitLabel = Data("sidetab v3 commit".utf8)
    static let infoC2H = Data("sidetab v3 client to host".utf8)
    static let infoH2C = Data("sidetab v3 host to client".utf8)
    static let pairCodeLabel = Data("sidetab v3 pair code".utf8)
    static let qrProofLabel = Data("sidetab v3 qr pair".utf8)
    static let nonceLength = 32
    static let maxFrameCounter: UInt64 = 1 << 31
}

func constantTimeEquals(_ a: Data, _ b: Data) -> Bool {
    guard a.count == b.count else { return false }
    var difference: UInt8 = 0
    for index in 0..<a.count {
        difference |= a[a.startIndex + index] ^ b[b.startIndex + index]
    }
    return difference == 0
}

extension Data {
    func base64URLEncodedString() -> String {
        base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }

    init?(base64URLEncoded text: String) {
        guard !text.isEmpty else { return nil }
        var standard = ""
        for character in text {
            switch character {
            case "A"..."Z", "a"..."z", "0"..."9":
                standard.append(character)
            case "-":
                standard.append("+")
            case "_":
                standard.append("/")
            default:
                return nil
            }
        }
        guard standard.count % 4 != 1 else { return nil }
        let padding = (4 - standard.count % 4) % 4
        standard.append(String(repeating: "=", count: padding))
        guard let decoded = Data(base64Encoded: standard) else { return nil }
        self = decoded
    }
}

struct ClientHello {
    let id: String
    let name: String
    let publicKeyData: Data
    let publicKeyBase64: String
    let publicKey: P256.KeyAgreement.PublicKey
    let ephemeralRaw: Data
    let ephemeralPublicKey: P256.KeyAgreement.PublicKey
    let commit: Data
    let rawPayload: Data
}

enum ClientHelloParse {
    case ok(ClientHello)
    case outdated(protocol: Int, name: String)
    case invalid
}

extension ClientHello {
    static func parse(_ data: Data) -> ClientHelloParse {
        guard let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            return .invalid
        }
        guard let proto = strictProtocol(object["protocol"]) else { return .invalid }
        if proto != V3.protocolVersion {
            return .outdated(protocol: proto, name: outdatedName(object["name"]))
        }
        guard let id = object["id"] as? String,
              let pubB64 = object["publicKey"] as? String,
              let ephB64 = object["ephemeral"] as? String,
              let commitB64 = object["commit"] as? String,
              let pubData = Data(base64Encoded: pubB64),
              let ephData = Data(base64Encoded: ephB64),
              let commitData = Data(base64Encoded: commitB64),
              commitData.count == 32,
              let staticKey = Identity.parseUncompressedPublicKey(pubData),
              let ephemeralKey = Identity.parseUncompressedPublicKey(ephData),
              id == Identity.deviceID(forPublicKey: pubData) else {
            return .invalid
        }

        let rawName = (object["name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let name = rawName.isEmpty ? "tablet" : String(rawName.prefix(64))

        return .ok(ClientHello(
            id: id,
            name: name,
            publicKeyData: pubData,
            publicKeyBase64: pubData.base64EncodedString(),
            publicKey: staticKey,
            ephemeralRaw: ephData,
            ephemeralPublicKey: ephemeralKey,
            commit: commitData,
            rawPayload: data
        ))
    }

    private static func outdatedName(_ value: Any?) -> String {
        let raw = (value as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let cut = String(raw.prefix(64))
        return cut.isEmpty ? "a tablet" : cut
    }

    private static func strictProtocol(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else { return nil }
        guard !CFNumberIsFloatType(number) else { return nil }
        return number.intValue
    }
}

struct HandshakeDerivation {
    let transcript: Data
    let prk: SymmetricKey
    let kC2H: SymmetricKey
    let kH2C: SymmetricKey
}

struct HandshakeResult {
    let hostHelloPayload: Data
    let cipher: WireCipher
    let transcript: Data
    let prk: SymmetricKey
    let hostNonce: Data

    static func respond(
        to clientHello: ClientHello,
        identity: Identity,
        hostName: String
    ) throws -> HandshakeResult {
        let hostEphemeral = P256.KeyAgreement.PrivateKey()
        let hostNonce = try randomBytes(count: V3.nonceLength)

        let hostHelloObject: [String: Any] = [
            "protocol": V3.protocolVersion,
            "id": identity.id,
            "name": hostName,
            "os": "macos",
            "publicKey": identity.publicKeyBase64,
            "ephemeral": hostEphemeral.publicKey.x963Representation.base64EncodedString(),
            "nonce": hostNonce.base64EncodedString(),
        ]
        let hostHelloPayload = try JSONSerialization.data(
            withJSONObject: hostHelloObject,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )

        let derivation = try derive(
            clientHello: clientHello,
            hostHelloPayload: hostHelloPayload,
            hostEphemeral: hostEphemeral,
            identity: identity
        )

        return HandshakeResult(
            hostHelloPayload: hostHelloPayload,
            cipher: WireCipher(sendKey: derivation.kH2C, recvKey: derivation.kC2H),
            transcript: derivation.transcript,
            prk: derivation.prk,
            hostNonce: hostNonce
        )
    }

    static func derive(
        clientHello: ClientHello,
        hostHelloPayload: Data,
        hostEphemeral: P256.KeyAgreement.PrivateKey,
        identity: Identity
    ) throws -> HandshakeDerivation {
        let dh1 = try hostEphemeral.sharedSecretFromKeyAgreement(with: clientHello.ephemeralPublicKey)
        let dh2 = try hostEphemeral.sharedSecretFromKeyAgreement(with: clientHello.publicKey)
        let dh3 = try identity.privateKey.sharedSecretFromKeyAgreement(with: clientHello.ephemeralPublicKey)

        var ikmData = Data(capacity: 96)
        dh1.withUnsafeBytes { ikmData.append(contentsOf: $0) }
        dh2.withUnsafeBytes { ikmData.append(contentsOf: $0) }
        dh3.withUnsafeBytes { ikmData.append(contentsOf: $0) }

        var transcriptHasher = SHA256()
        var clientLength = UInt32(clientHello.rawPayload.count).bigEndian
        var hostLength = UInt32(hostHelloPayload.count).bigEndian
        withUnsafeBytes(of: &clientLength) { transcriptHasher.update(bufferPointer: $0) }
        transcriptHasher.update(data: clientHello.rawPayload)
        withUnsafeBytes(of: &hostLength) { transcriptHasher.update(bufferPointer: $0) }
        transcriptHasher.update(data: hostHelloPayload)
        let transcript = Data(transcriptHasher.finalize())

        let prk = prkBytes(HKDF<SHA256>.extract(
            inputKeyMaterial: SymmetricKey(data: ikmData),
            salt: transcript
        ))
        ikmData.resetBytes(in: 0..<ikmData.count)

        let kC2H = HKDF<SHA256>.expand(pseudoRandomKey: prk, info: V3.infoC2H, outputByteCount: 32)
        let kH2C = HKDF<SHA256>.expand(pseudoRandomKey: prk, info: V3.infoH2C, outputByteCount: 32)

        return HandshakeDerivation(
            transcript: transcript,
            prk: SymmetricKey(data: prk),
            kC2H: kC2H,
            kH2C: kH2C
        )
    }

    static func commit(clientStatic: Data, clientEphemeral: Data, nonce: Data) -> Data {
        var input = Data(capacity: V3.commitLabel.count + clientStatic.count + clientEphemeral.count + nonce.count)
        input.append(V3.commitLabel)
        input.append(clientStatic)
        input.append(clientEphemeral)
        input.append(nonce)
        return Data(SHA256.hash(data: input))
    }

    static func pairCode(prk: SymmetricKey, clientNonce: Data, hostNonce: Data) -> String {
        var info = Data(capacity: V3.pairCodeLabel.count + clientNonce.count + hostNonce.count)
        info.append(V3.pairCodeLabel)
        info.append(clientNonce)
        info.append(hostNonce)
        let okmKey = HKDF<SHA256>.expand(pseudoRandomKey: prk, info: info, outputByteCount: 8)
        let okm = okmKey.withUnsafeBytes { Data($0) }
        var value: UInt64 = 0
        for byte in okm {
            value = (value << 8) | UInt64(byte)
        }
        value %= 1_000_000
        return String(format: "%03llu %03llu", value / 1000, value % 1000)
    }

    static func qrProof(token: Data, transcript: Data) -> Data {
        var message = Data(capacity: V3.qrProofLabel.count + transcript.count)
        message.append(V3.qrProofLabel)
        message.append(transcript)
        return Data(HMAC<SHA256>.authenticationCode(for: message, using: SymmetricKey(data: token)))
    }

    static func verifyQRProof(token: Data, transcript: Data, proof: Data) -> Bool {
        guard proof.count == 32 else { return false }
        var message = Data(capacity: V3.qrProofLabel.count + transcript.count)
        message.append(V3.qrProofLabel)
        message.append(transcript)
        return HMAC<SHA256>.isValidAuthenticationCode(
            proof,
            authenticating: message,
            using: SymmetricKey(data: token)
        )
    }

    static func versionMismatchHello(identity: Identity, hostName: String) throws -> Data {
        let object: [String: Any] = [
            "protocol": V3.protocolVersion,
            "id": identity.id,
            "name": hostName,
            "os": "macos",
            "publicKey": identity.publicKeyBase64,
            "ephemeral": identity.publicKeyBase64,
            "nonce": Data(count: 16).base64EncodedString(),
            "known": false,
            "error": "update Sidetab on this tablet",
        ]
        return try JSONSerialization.data(
            withJSONObject: object,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )
    }

    static func randomBytes(count: Int) throws -> Data {
        var data = Data(count: count)
        let status = data.withUnsafeMutableBytes { raw -> OSStatus in
            guard let base = raw.baseAddress else { return errSecParam }
            return SecRandomCopyBytes(kSecRandomDefault, count, base)
        }
        guard status == errSecSuccess else {
            throw CryptoError.randomGenerationFailed(status)
        }
        return data
    }

    private static func prkBytes<H: HashFunction>(_ code: HashedAuthenticationCode<H>) -> Data {
        code.withUnsafeBytes { Data($0) }
    }
}

/// Per-connection AES-256-GCM framer. Must be accessed only from its connection's serial queue.
final class WireCipher {
    static let tagLength = 16
    static let headerLength = 5
    static let maxCounter: UInt64 = V3.maxFrameCounter

    private let sendKey: SymmetricKey
    private let recvKey: SymmetricKey
    private var sendCounter: UInt64 = 0
    private var recvCounter: UInt64 = 0

    init(sendKey: SymmetricKey, recvKey: SymmetricKey) {
        self.sendKey = sendKey
        self.recvKey = recvKey
    }

    func encrypt(type: UInt8, payload: Data) throws -> Data {
        guard sendCounter < WireCipher.maxCounter else {
            throw CryptoError.counterExhausted
        }
        let wireLength = payload.count + WireCipher.tagLength
        guard wireLength <= Int(UInt32.max) else {
            throw CryptoError.invalidFrame
        }
        let counter = sendCounter
        sendCounter &+= 1

        var header = Data(capacity: WireCipher.headerLength)
        header.append(type)
        var lenBE = UInt32(wireLength).bigEndian
        withUnsafeBytes(of: &lenBE) { header.append(contentsOf: $0) }

        let nonce = try WireCipher.makeNonce(counter: counter)
        let sealed = try AES.GCM.seal(payload, using: sendKey, nonce: nonce, authenticating: header)

        var frame = Data(capacity: WireCipher.headerLength + wireLength)
        frame.append(header)
        frame.append(sealed.ciphertext)
        frame.append(sealed.tag)
        return frame
    }

    func decrypt(header: Data, body: Data) throws -> Data {
        guard header.count == WireCipher.headerLength, body.count >= WireCipher.tagLength else {
            throw CryptoError.invalidFrame
        }
        guard recvCounter < WireCipher.maxCounter else {
            throw CryptoError.counterExhausted
        }
        let counter = recvCounter
        recvCounter &+= 1

        let split = body.index(body.endIndex, offsetBy: -WireCipher.tagLength)
        let ciphertext = body[..<split]
        let tag = body[split...]
        let nonce = try WireCipher.makeNonce(counter: counter)
        let sealed = try AES.GCM.SealedBox(nonce: nonce, ciphertext: ciphertext, tag: tag)
        return try AES.GCM.open(sealed, using: recvKey, authenticating: header)
    }

    @inline(__always)
    private static func makeNonce(counter: UInt64) throws -> AES.GCM.Nonce {
        var words: (UInt32, UInt32, UInt32) = (
            0,
            UInt32(truncatingIfNeeded: counter >> 32).bigEndian,
            UInt32(truncatingIfNeeded: counter).bigEndian
        )
        return try withUnsafeBytes(of: &words) { try AES.GCM.Nonce(data: $0) }
    }
}

func parseStrictBool(_ value: Any?) -> Bool? {
    guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else {
        return nil
    }
    return number.boolValue
}

func parseStrictInt(_ value: Any?) -> Int? {
    guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else {
        return nil
    }
    let double = number.doubleValue
    guard double.isFinite, floor(double) == double else { return nil }
    return number.intValue
}
