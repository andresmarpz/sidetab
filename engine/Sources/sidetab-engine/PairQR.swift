import Foundation
import Darwin

/// A single-use QR pairing token. Held in RAM only, never written to disk or logged.
final class ActiveQRToken {
    static let maxFailedAttempts = 5

    let tokenBytes: Data
    let expiresAt: TimeInterval
    var failedAttempts = 0
    var timer: DispatchSourceTimer?

    init(tokenBytes: Data, ttl: TimeInterval, now: TimeInterval = ProcessInfo.processInfo.systemUptime) {
        self.tokenBytes = tokenBytes
        self.expiresAt = now + ttl
    }

    func isExpired(now: TimeInterval = ProcessInfo.processInfo.systemUptime) -> Bool {
        now >= expiresAt
    }
}

enum PairMethod: String {
    case code
    case usb
    case qr
}

struct PairRequestPayload {
    let method: PairMethod
    let nonce: Data
    let tokenProof: Data?

    static func parse(_ data: Data) -> PairRequestPayload? {
        guard let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let methodText = object["method"] as? String,
              let method = PairMethod(rawValue: methodText),
              let nonceText = object["nonce"] as? String,
              let nonce = Data(base64Encoded: nonceText),
              nonce.count == V3.nonceLength else {
            return nil
        }
        var proof: Data?
        if method == .qr {
            guard let proofText = object["tokenProof"] as? String,
                  let decoded = Data(base64URLEncoded: proofText),
                  decoded.count == 32 else {
                return nil
            }
            proof = decoded
        }
        return PairRequestPayload(method: method, nonce: nonce, tokenProof: proof)
    }
}

enum NetworkAddresses {
    static let maxAddresses = 4

    static func lanAddresses(includeLoopback: Bool = false) -> [String] {
        var entries: [(tier: Int, address: String)] = []
        var list: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&list) == 0, let first = list else {
            return finish([], includeLoopback: includeLoopback)
        }
        defer { freeifaddrs(first) }

        var cursor: UnsafeMutablePointer<ifaddrs>? = first
        while let ifaddr = cursor {
            defer { cursor = ifaddr.pointee.ifa_next }
            guard let socketAddress = ifaddr.pointee.ifa_addr else { continue }
            let flags = Int32(bitPattern: ifaddr.pointee.ifa_flags)
            guard flags & IFF_UP != 0, flags & IFF_RUNNING != 0 else { continue }
            let name = String(cString: ifaddr.pointee.ifa_name)
            guard !excludedInterface(name) else { continue }

            var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            let length = socklen_t(socketAddress.pointee.sa_len)
            guard getnameinfo(socketAddress, length, &host, socklen_t(host.count), nil, 0, NI_NUMERICHOST) == 0 else {
                continue
            }
            let address = String(cString: host)
            guard let tier = tier(address: address, physical: name.hasPrefix("en")) else { continue }
            entries.append((tier, address))
        }

        var seen = Set<String>()
        var ordered: [String] = []
        for entry in entries.sorted(by: { ($0.tier, $0.address) < ($1.tier, $1.address) }) {
            guard !seen.contains(entry.address) else { continue }
            seen.insert(entry.address)
            ordered.append(entry.address)
            if ordered.count == maxAddresses { break }
        }
        return finish(ordered, includeLoopback: includeLoopback)
    }

    private static func finish(_ addresses: [String], includeLoopback: Bool) -> [String] {
        var result = addresses
        if includeLoopback, !result.contains("127.0.0.1"), result.count < maxAddresses {
            result.append("127.0.0.1")
        }
        return result
    }

    private static func excludedInterface(_ name: String) -> Bool {
        for prefix in ["lo", "awdl", "llw", "anpi", "ap", "gif", "stf", "XHC", "bridge"] where name.hasPrefix(prefix) {
            return true
        }
        return false
    }

    private static func tier(address: String, physical: Bool) -> Int? {
        if let octets = ipv4Octets(address) {
            if octets[0] == 127 || octets[0] == 0 { return nil }
            if octets[0] == 169 && octets[1] == 254 { return nil }
            if octets[0] >= 224 { return nil }
            if octets[0] == 10
                || (octets[0] == 172 && octets[1] >= 16 && octets[1] <= 31)
                || (octets[0] == 192 && octets[1] == 168) {
                return physical ? 0 : 1
            }
            return 2
        }

        let withoutZone = address.split(separator: "%", maxSplits: 1).first.map(String.init) ?? address
        let lower = withoutZone.lowercased()
        guard let first = firstHextet(lower) else { return nil }
        if lower.hasPrefix("::ffff:") && lower.contains(".") { return nil }
        if first == 0 { return nil }
        if first == 1 { return nil }
        if (0xfe80...0xfebf).contains(first) { return nil }
        if (0xff00...0xffff).contains(first) { return nil }
        if (0xfc00...0xfdff).contains(first) || (0x2000...0x3fff).contains(first) {
            return physical ? 3 : 4
        }
        return nil
    }

    private static func ipv4Octets(_ address: String) -> [Int]? {
        let parts = address.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else { return nil }
        var octets: [Int] = []
        for part in parts {
            guard let value = Int(part), value >= 0, value <= 255, String(value) == part || part == "0" else { return nil }
            octets.append(value)
        }
        return octets
    }

    private static func firstHextet(_ address: String) -> Int? {
        guard let text = address.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false).first,
              !text.isEmpty else { return nil }
        return Int(text, radix: 16)
    }
}

enum PairURI {
    static let maxNameBytes = 48

    static func build(hostId: String, name: String, addresses: [String], port: UInt16, tokenBytes: Data) -> String {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let encodedName = percentEncode(truncate(trimmed, maxBytes: maxNameBytes))
        var uri = "sidetab://pair?v=1&id=\(hostId)"
        if !encodedName.isEmpty {
            uri += "&n=\(encodedName)"
        }
        uri += "&a=\(addresses.joined(separator: ","))&p=\(port)&t=\(tokenBytes.base64URLEncodedString())"
        return uri
    }

    static func truncate(_ text: String, maxBytes: Int) -> String {
        var result = ""
        var used = 0
        for scalar in text.unicodeScalars {
            let size = String(scalar).utf8.count
            if used + size > maxBytes { break }
            result.unicodeScalars.append(scalar)
            used += size
        }
        return result
    }

    static func percentEncode(_ text: String) -> String {
        var output = ""
        for byte in text.utf8 {
            switch byte {
            case UInt8(ascii: "A")...UInt8(ascii: "Z"),
                 UInt8(ascii: "a")...UInt8(ascii: "z"),
                 UInt8(ascii: "0")...UInt8(ascii: "9"),
                 UInt8(ascii: "-"), UInt8(ascii: "."), UInt8(ascii: "_"), UInt8(ascii: "~"):
                output.append(Character(UnicodeScalar(byte)))
            default:
                output += String(format: "%%%02X", byte)
            }
        }
        return output
    }
}
