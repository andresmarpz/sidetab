import Foundation

struct Settings: Equatable {
    var scale: Double = 2.0
    var fps: Int = 60
    var bitrateMbps: Double = 50
    var position: String = "auto"
    var prefer: String = "sharpness"
    var idleRefresh: Bool = true
    var lossless: Bool = true
}

enum Command {
    case configure(scale: Double?, fps: Int?, bitrateMbps: Double?, position: String?, prefer: String?, idleRefresh: Bool?, lossless: Bool?)
    case disconnect
    case quit
}

/// The engine side of the stdin/stdout control protocol. Commands call `onCommand` on the main
/// queue; every event is one JSON object per line on stdout.
final class Control {
    var onCommand: ((Command) -> Void)?
    var onEOF: (() -> Void)?

    private let emitLock = NSLock()
    private let queue = DispatchQueue(label: "com.andresmarpz.sidetab.control")

    func start() {
        queue.async { [weak self] in
            while let line = readLine(strippingNewline: true) {
                guard let self else { return }
                let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !trimmed.isEmpty else { continue }
                if let command = Command.parse(trimmed) {
                    DispatchQueue.main.async { self.onCommand?(command) }
                } else {
                    log("control: ignoring unreadable line: \(trimmed)")
                }
            }
            DispatchQueue.main.async { self?.onEOF?() }
        }
    }

    func emit(_ event: [String: Any]) {
        guard let line = jsonLine(event) else { return }
        emitLock.lock()
        try? FileHandle.standardOutput.write(contentsOf: Data(line.utf8))
        emitLock.unlock()
    }
}

extension Command {
    static func parse(_ line: String) -> Command? {
        guard let data = line.data(using: .utf8),
              let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let name = object["cmd"] as? String else { return nil }
        switch name {
        case "configure":
            return .configure(
                scale: (object["scale"] as? NSNumber)?.doubleValue,
                fps: (object["fps"] as? NSNumber)?.intValue,
                bitrateMbps: (object["bitrateMbps"] as? NSNumber)?.doubleValue,
                position: object["position"] as? String,
                prefer: object["prefer"] as? String,
                idleRefresh: object["idleRefresh"] as? Bool,
                lossless: object["lossless"] as? Bool
            )
        case "disconnect":
            return .disconnect
        case "quit":
            return .quit
        default:
            return nil
        }
    }
}

func jsonLine(_ event: [String: Any]) -> String? {
    guard let data = try? JSONSerialization.data(withJSONObject: event, options: [.sortedKeys, .withoutEscapingSlashes]),
          let text = String(data: data, encoding: .utf8) else { return nil }
    return text + "\n"
}

func eventJSON(_ event: [String: Any]) -> String? {
    jsonLine(event)?.trimmingCharacters(in: .newlines)
}
