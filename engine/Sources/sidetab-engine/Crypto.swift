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

struct ClientHello {
    let id: String
    let name: String
    let publicKeyData: Data
    let publicKeyBase64: String
    let publicKey: P256.KeyAgreement.PublicKey
    let ephemeralPublicKey: P256.KeyAgreement.PublicKey
    let nonce: Data
    let rawPayload: Data

    static func parse(_ data: Data) -> ClientHello? {
        guard let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let proto = parseStrictInt(object["protocol"]),
              proto == 2,
              let id = object["id"] as? String,
              let pubB64 = object["publicKey"] as? String,
              let ephB64 = object["ephemeral"] as? String,
              let nonceB64 = object["nonce"] as? String,
              let pubData = Data(base64Encoded: pubB64),
              let ephData = Data(base64Encoded: ephB64),
              let nonceData = Data(base64Encoded: nonceB64),
              nonceData.count == 16,
              let staticKey = Identity.parseUncompressedPublicKey(pubData),
              let ephemeralKey = Identity.parseUncompressedPublicKey(ephData) else {
            return nil
        }
        let derivedID = Identity.deviceID(forPublicKey: pubData)
        guard id == derivedID else { return nil }

        let rawName = (object["name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let name = rawName.isEmpty ? "tablet" : rawName

        return ClientHello(
            id: id,
            name: name,
            publicKeyData: pubData,
            publicKeyBase64: pubData.base64EncodedString(),
            publicKey: staticKey,
            ephemeralPublicKey: ephemeralKey,
            nonce: nonceData,
            rawPayload: data
        )
    }
}

struct HandshakeResult {
    let hostHelloPayload: Data
    let cipher: WireCipher
    let pairCode: String

    static func respond(
        to clientHello: ClientHello,
        identity: Identity,
        hostName: String,
        known: Bool
    ) throws -> HandshakeResult {
        let hostEphemeral = P256.KeyAgreement.PrivateKey()
        let hostNonce = try randomBytes(count: 16)

        let hostHelloObject: [String: Any] = [
            "protocol": 2,
            "id": identity.id,
            "name": hostName,
            "os": "macos",
            "publicKey": identity.publicKeyBase64,
            "ephemeral": hostEphemeral.publicKey.x963Representation.base64EncodedString(),
            "nonce": hostNonce.base64EncodedString(),
            "known": known,
        ]
        let hostHelloPayload = try JSONSerialization.data(
            withJSONObject: hostHelloObject,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )

        let dh1 = try hostEphemeral.sharedSecretFromKeyAgreement(with: clientHello.ephemeralPublicKey)
        let dh2 = try hostEphemeral.sharedSecretFromKeyAgreement(with: clientHello.publicKey)
        let dh3 = try identity.privateKey.sharedSecretFromKeyAgreement(with: clientHello.ephemeralPublicKey)

        var ikmData = Data(capacity: 96)
        dh1.withUnsafeBytes { ikmData.append(contentsOf: $0) }
        dh2.withUnsafeBytes { ikmData.append(contentsOf: $0) }
        dh3.withUnsafeBytes { ikmData.append(contentsOf: $0) }

        var transcriptHasher = SHA256()
        transcriptHasher.update(data: clientHello.rawPayload)
        transcriptHasher.update(data: hostHelloPayload)
        let transcript = Data(transcriptHasher.finalize())

        let prk = HKDF<SHA256>.extract(inputKeyMaterial: SymmetricKey(data: ikmData), salt: transcript)
        let kC2H = HKDF<SHA256>.expand(
            pseudoRandomKey: prk,
            info: Data("sidetab v2 client to host".utf8),
            outputByteCount: 32
        )
        let kH2C = HKDF<SHA256>.expand(
            pseudoRandomKey: prk,
            info: Data("sidetab v2 host to client".utf8),
            outputByteCount: 32
        )
        let pairCodeKey = HKDF<SHA256>.expand(
            pseudoRandomKey: prk,
            info: Data("sidetab v2 pair code".utf8),
            outputByteCount: 4
        )
        let codeValue: UInt32 = pairCodeKey.withUnsafeBytes { raw in
            (UInt32(raw[0]) << 24)
                | (UInt32(raw[1]) << 16)
                | (UInt32(raw[2]) << 8)
                | UInt32(raw[3])
        } % 1_000_000
        let pairCode = String(format: "%03u %03u", codeValue / 1000, codeValue % 1000)

        return HandshakeResult(
            hostHelloPayload: hostHelloPayload,
            cipher: WireCipher(sendKey: kH2C, recvKey: kC2H),
            pairCode: pairCode
        )
    }

    private static func randomBytes(count: Int) throws -> Data {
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
}

/// Per-connection AES-256-GCM framer. Must be accessed only from its connection's serial queue.
final class WireCipher {
    static let tagLength = 16
    static let headerLength = 5
    static let maxCounter: UInt64 = 1 << 48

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
