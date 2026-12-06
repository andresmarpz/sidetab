import Foundation
import CryptoKit

/// Checks the shared v3 pairing vectors against the engine's real crypto and handshake code.
enum VectorCheck {
    private struct Failure: Error {
        let step: String
    }

    static func run(path: String) -> Int32 {
        do {
            let data = try Data(contentsOf: URL(fileURLWithPath: path))
            guard let root = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
                throw Failure(step: "read JSON")
            }
            try check(root)
            print("VECTORS OK")
            return 0
        } catch let failure as Failure {
            print("VECTORS FAIL: \(failure.step)")
            return 1
        } catch {
            print("VECTORS FAIL: unexpected (\(error))")
            return 1
        }
    }

    private static func check(_ root: [String: Any]) throws {
        guard let inputs = root["inputs"] as? [String: Any],
              let keys = root["keys"] as? [String: Any],
              let messages = root["messages"] as? [String: Any],
              let derived = root["derived"] as? [String: Any],
              let pairCode = root["pairCode"] as? [String: Any],
              let qr = root["qr"] as? [String: Any] else {
            throw Failure(step: "read JSON")
        }

        guard let clientStaticScalar = hex(inputs["clientStaticScalarHex"]),
              let clientEphemeralScalar = hex(inputs["clientEphemeralScalarHex"]),
              let hostStaticScalar = hex(inputs["hostStaticScalarHex"]),
              let hostEphemeralScalar = hex(inputs["hostEphemeralScalarHex"]),
              let clientNonce = hex(inputs["clientNonceHex"]),
              let hostNonce = hex(inputs["hostNonceHex"]),
              let clientStaticKey = try? P256.KeyAgreement.PrivateKey(rawRepresentation: clientStaticScalar),
              let clientEphemeralKey = try? P256.KeyAgreement.PrivateKey(rawRepresentation: clientEphemeralScalar),
              let hostStaticKey = try? P256.KeyAgreement.PrivateKey(rawRepresentation: hostStaticScalar),
              let hostEphemeralKey = try? P256.KeyAgreement.PrivateKey(rawRepresentation: hostEphemeralScalar) else {
            throw Failure(step: "inputs")
        }

        if clientStaticKey.publicKey.x963Representation != hex(keys["clientStaticPublicHex"])
            || clientEphemeralKey.publicKey.x963Representation != hex(keys["clientEphemeralPublicHex"])
            || hostStaticKey.publicKey.x963Representation != hex(keys["hostStaticPublicHex"])
            || hostEphemeralKey.publicKey.x963Representation != hex(keys["hostEphemeralPublicHex"]) {
            throw Failure(step: "public keys")
        }

        guard Identity.deviceID(forPublicKey: clientStaticKey.publicKey.x963Representation) == keys["clientId"] as? String,
              Identity.deviceID(forPublicKey: hostStaticKey.publicKey.x963Representation) == keys["hostId"] as? String else {
            throw Failure(step: "device ids")
        }

        guard let clientHelloBytes = hex(messages["clientHelloHex"]),
              case .ok(let clientHello) = ClientHello.parse(clientHelloBytes),
              clientHello.rawPayload == clientHelloBytes else {
            throw Failure(step: "CLIENT_HELLO parse")
        }

        guard HandshakeResult.commit(
            clientStatic: clientHello.publicKeyData,
            clientEphemeral: clientHello.ephemeralRaw,
            nonce: clientNonce
        ) == hex(derived["commitHex"]) else {
            throw Failure(step: "commit")
        }

        let identity = Identity(privateKey: hostStaticKey)
        guard let hostHelloBytes = hex(messages["hostHelloHex"]) else {
            throw Failure(step: "transcript and keys")
        }
        let derivation = try HandshakeResult.derive(
            clientHello: clientHello,
            hostHelloPayload: hostHelloBytes,
            hostEphemeral: hostEphemeralKey,
            identity: identity
        )
        guard derivation.transcript == hex(derived["transcriptHex"]),
              symmetricKeyBytes(derivation.prk) == hex(derived["prkHex"]),
              symmetricKeyBytes(derivation.kC2H) == hex(derived["kC2HHex"]),
              symmetricKeyBytes(derivation.kH2C) == hex(derived["kH2CHex"]) else {
            throw Failure(step: "transcript and keys")
        }

        guard HandshakeResult.pairCode(prk: derivation.prk, clientNonce: clientNonce, hostNonce: hostNonce)
            == pairCode["display"] as? String else {
            throw Failure(step: "pair code")
        }

        guard let qrToken = hex(qr["tokenHex"]),
              let transcript = hex(derived["transcriptHex"]),
              let expectedProof = hex(qr["tokenProofHex"]),
              HandshakeResult.qrProof(token: qrToken, transcript: transcript) == expectedProof,
              HandshakeResult.verifyQRProof(token: qrToken, transcript: transcript, proof: expectedProof) else {
            throw Failure(step: "QR proof")
        }
        let negatives = root["negative"] as? [[String: Any]] ?? []
        for entry in negatives {
            guard let proofHex = hex(entry["tokenProofHex"]) else { continue }
            if HandshakeResult.verifyQRProof(token: qrToken, transcript: transcript, proof: proofHex) {
                throw Failure(step: "QR proof")
            }
        }

        try checkFrames(root, kC2H: derivation.kC2H, kH2C: derivation.kH2C)

        guard case .outdated(protocol: 2, name: _) = ClientHello.parse(Data(#"{"protocol":2}"#.utf8)) else {
            throw Failure(step: "protocol 2 is outdated")
        }

        let sourceKeys = [
            "192.168.1.5:5000": "192.168.1.5",
            "::ffff:10.0.0.2:1": "10.0.0.2",
            "fe80::1%en0:7": "fe80::1",
            "[::1]:9": "::1",
        ]
        for (peer, expected) in sourceKeys where HandshakeLimiter.sourceKey(peer: peer) != expected {
            throw Failure(step: "source key")
        }
    }

    private static func checkFrames(_ root: [String: Any], kC2H: SymmetricKey, kH2C: SymmetricKey) throws {
        guard let frames = root["frames"] as? [String: Any],
              let c2h = frames["c2h"] as? [[String: Any]],
              let h2c = frames["h2c"] as? [[String: Any]],
              let negatives = root["negative"] as? [[String: Any]] else {
            throw Failure(step: "frame seal and open")
        }

        try checkDirection(c2h, sendKey: kC2H, recvKey: kC2H)

        try checkDirection(h2c, sendKey: kH2C, recvKey: kH2C)

        guard let tampered = negatives.first(where: { ($0["name"] as? String)?.contains("HOST_CONFIRM") == true }),
              let header = hex(tampered["headerHex"]),
              let body = hex(tampered["ciphertextAndTagHex"]) else {
            throw Failure(step: "frame seal and open")
        }
        do {
            _ = try WireCipher(sendKey: kH2C, recvKey: kH2C).decrypt(header: header, body: body)
            throw Failure(step: "frame seal and open")
        } catch is Failure {
            throw Failure(step: "frame seal and open")
        } catch {
            // A failed authentication is the expected outcome.
        }
    }

    private static func checkDirection(_ entries: [[String: Any]], sendKey: SymmetricKey, recvKey: SymmetricKey) throws {
        let sealer = WireCipher(sendKey: sendKey, recvKey: recvKey)
        let opener = WireCipher(sendKey: recvKey, recvKey: recvKey)
        let ordered = entries.sorted { ($0["counter"] as? Int ?? 0) < ($1["counter"] as? Int ?? 0) }
        for (index, entry) in ordered.enumerated() {
            guard (entry["counter"] as? Int) == index,
                  let typeText = entry["type"] as? String,
                  let type = UInt8(typeText.replacingOccurrences(of: "0x", with: ""), radix: 16),
                  let plaintext = hex(entry["plaintextHex"]),
                  let wire = hex(entry["wireHex"]) else {
                throw Failure(step: "frame seal and open")
            }
            let sealed = try sealer.encrypt(type: type, payload: plaintext)
            guard sealed == wire else { throw Failure(step: "frame seal and open") }
            let header = Data(wire.prefix(WireCipher.headerLength))
            let body = Data(wire.dropFirst(WireCipher.headerLength))
            guard try opener.decrypt(header: header, body: body) == plaintext else {
                throw Failure(step: "frame seal and open")
            }
        }
    }

    private static func hex(_ value: Any?) -> Data? {
        guard let text = value as? String else { return nil }
        var data = Data(capacity: text.count / 2)
        var index = text.startIndex
        while index < text.endIndex {
            let next = text.index(index, offsetBy: 2)
            guard next <= text.endIndex, let byte = UInt8(text[index..<next], radix: 16) else { return nil }
            data.append(byte)
            index = next
        }
        return data
    }

    private static func symmetricKeyBytes(_ key: SymmetricKey) -> Data {
        key.withUnsafeBytes { Data($0) }
    }
}
