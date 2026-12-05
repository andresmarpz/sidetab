import Foundation

struct TrustedClient: Codable, Equatable {
    let id: String
    var name: String
    let publicKey: String
    let pairedAt: String
    var lastSeen: String
}

private struct TrustedFile: Codable {
    var clients: [TrustedClient]
}

private struct HostMetaFile: Codable {
    var name: String
}

final class TrustStore {
    private let trustedURL: URL
    private let hostMetaURL: URL
    private(set) var clients: [TrustedClient] = []

    private static let isoFormatter: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        return formatter
    }()

    init(dataDir: URL) throws {
        try AtomicFile.ensureDirectory(dataDir)
        self.trustedURL = dataDir.appendingPathComponent("trusted.json")
        self.hostMetaURL = dataDir.appendingPathComponent("host.json")
        try load()
    }

    private func load() throws {
        guard FileManager.default.fileExists(atPath: trustedURL.path) else {
            clients = []
            return
        }
        let data = try Data(contentsOf: trustedURL)
        let decoded = try JSONDecoder().decode(TrustedFile.self, from: data)
        clients = decoded.clients
        _ = chmod(trustedURL.path, 0o600)
    }

    func loadHostName() -> String? {
        guard FileManager.default.fileExists(atPath: hostMetaURL.path),
              let data = try? Data(contentsOf: hostMetaURL),
              let decoded = try? JSONDecoder().decode(HostMetaFile.self, from: data) else {
            return nil
        }
        let trimmed = decoded.name.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }

    func saveHostName(_ name: String) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let data = try encoder.encode(HostMetaFile(name: name))
        try AtomicFile.write(data, to: hostMetaURL, mode: 0o600)
    }

    func isTrusted(id: String, publicKeyBase64: String) -> Bool {
        clients.contains { $0.id == id && $0.publicKey == publicKeyBase64 }
    }

    func client(withID id: String) -> TrustedClient? {
        clients.first { $0.id == id }
    }

    @discardableResult
    func addOrUpdate(id: String, name: String, publicKeyBase64: String, now: Date = Date()) throws -> TrustedClient {
        let timestamp = TrustStore.isoFormatter.string(from: now)
        if let index = clients.firstIndex(where: { $0.id == id }) {
            let existing = clients[index]
            let updated = TrustedClient(
                id: id,
                name: name.isEmpty ? existing.name : name,
                publicKey: publicKeyBase64,
                pairedAt: existing.publicKey == publicKeyBase64 ? existing.pairedAt : timestamp,
                lastSeen: timestamp
            )
            clients[index] = updated
            try save()
            return updated
        }
        let created = TrustedClient(
            id: id,
            name: name.isEmpty ? "tablet" : name,
            publicKey: publicKeyBase64,
            pairedAt: timestamp,
            lastSeen: timestamp
        )
        clients.append(created)
        try save()
        return created
    }

    @discardableResult
    func touch(id: String, name: String?, now: Date = Date()) throws -> Bool {
        guard let index = clients.firstIndex(where: { $0.id == id }) else { return false }
        let timestamp = TrustStore.isoFormatter.string(from: now)
        clients[index].lastSeen = timestamp
        if let name, !name.isEmpty {
            clients[index].name = name
        }
        try save()
        return true
    }

    @discardableResult
    func remove(id: String) throws -> Bool {
        let before = clients.count
        clients.removeAll { $0.id == id }
        guard clients.count != before else { return false }
        try save()
        return true
    }

    func eventClients() -> [[String: Any]] {
        clients.map { client in
            [
                "id": client.id,
                "name": client.name,
                "pairedAt": client.pairedAt,
                "lastSeen": client.lastSeen,
            ]
        }
    }

    private func save() throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let data = try encoder.encode(TrustedFile(clients: clients))
        try AtomicFile.write(data, to: trustedURL, mode: 0o600)
    }
}
