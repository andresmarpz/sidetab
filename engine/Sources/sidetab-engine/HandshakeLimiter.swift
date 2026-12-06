import Foundation

/// Two token buckets, one global and one per source address, that cap handshakes from
/// clients the host does not trust. Main-queue only.
final class HandshakeLimiter {
    static let globalCapacity = 10.0
    static let globalRate = 2.0
    static let ipCapacity = 5.0
    static let ipRate = 1.0
    static let maxTracked = 256

    private struct Bucket {
        var tokens: Double
        var lastUse: TimeInterval
    }

    private let now: () -> TimeInterval
    private var global: Bucket
    private var perSource: [String: Bucket] = [:]

    init(now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) {
        self.now = now
        self.global = Bucket(tokens: Self.globalCapacity, lastUse: now())
    }

    func allow(peer: String) -> Bool {
        let key = Self.sourceKey(peer: peer)
        let time = now()

        Self.refill(&global, capacity: Self.globalCapacity, rate: Self.globalRate, at: time)

        if perSource[key] == nil, perSource.count >= Self.maxTracked {
            evict(at: time)
        }
        var bucket = perSource[key] ?? Bucket(tokens: Self.ipCapacity, lastUse: time)
        Self.refill(&bucket, capacity: Self.ipCapacity, rate: Self.ipRate, at: time)
        bucket.lastUse = time

        let allowed = global.tokens >= 1 && bucket.tokens >= 1
        if allowed {
            global.tokens -= 1
            bucket.tokens -= 1
        }
        perSource[key] = bucket
        return allowed
    }

    static func sourceKey(peer: String) -> String {
        var host = peer
        if let colon = host.lastIndex(of: ":") {
            host = String(host[..<colon])
        }
        if let zone = host.firstIndex(of: "%") {
            host = String(host[..<zone])
        }
        host = host.trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        host = host.lowercased()
        let mappedPrefix = "::ffff:"
        if host.hasPrefix(mappedPrefix) {
            let tail = String(host.dropFirst(mappedPrefix.count))
            if tail.contains(".") {
                host = tail
            }
        }
        return host
    }

    private static func refill(_ bucket: inout Bucket, capacity: Double, rate: Double, at time: TimeInterval) {
        let elapsed = max(0, time - bucket.lastUse)
        bucket.tokens = min(capacity, bucket.tokens + elapsed * rate)
        bucket.lastUse = time
    }

    private func evict(at time: TimeInterval) {
        var full: [String] = []
        for (key, bucket) in perSource {
            var copy = bucket
            Self.refill(&copy, capacity: Self.ipCapacity, rate: Self.ipRate, at: time)
            if copy.tokens >= Self.ipCapacity {
                full.append(key)
            }
        }
        for key in full {
            perSource.removeValue(forKey: key)
        }
        guard perSource.count >= Self.maxTracked else { return }
        let oldest = perSource.min { $0.value.lastUse < $1.value.lastUse }
        if let oldest {
            perSource.removeValue(forKey: oldest.key)
        }
    }
}
