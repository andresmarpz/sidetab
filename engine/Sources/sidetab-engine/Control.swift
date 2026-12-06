import Foundation

struct Settings: Equatable {
    var scale: Double = 2.0
    var fps: Int = 60
    var bitrateMbps: Double = 50
    var position: String = "auto"
    var prefer: String = "sharpness"
    var idleRefresh: Bool = true
    var lossless: Bool = true
    var dynamicResolution: Bool = true
    var regions: Bool = true
    /// Ask a tablet that offers front-buffer present to draw into its scan-out buffer (spec 02).
    var frontBuffer: Bool = false
    /// Use a 120 Hz virtual display while UI updates are small (spec 03). Default false.
    var highRefresh: Bool = false
}

enum Command {
    case configure(scale: Double?, fps: Int?, bitrateMbps: Double?, position: String?, prefer: String?, idleRefresh: Bool?, lossless: Bool?, dynamicResolution: Bool?, regions: Bool?, frontBuffer: Bool?, highRefresh: Bool?)
    case disconnect(id: String?)
    case pair(id: String, accept: Bool)
    case pairQR
    case cancelPairQR
    case forget(id: String)
    case rename(name: String)
    case mark(text: String)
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
                scale: parseNumber(object["scale"]),
                fps: parseStrictInt(object["fps"]),
                bitrateMbps: parseNumber(object["bitrateMbps"]),
                position: object["position"] as? String,
                prefer: object["prefer"] as? String,
                idleRefresh: parseStrictBool(object["idleRefresh"]),
                lossless: parseStrictBool(object["lossless"]),
                dynamicResolution: parseStrictBool(object["dynamicResolution"]),
                regions: parseStrictBool(object["regions"]),
                frontBuffer: parseStrictBool(object["frontBuffer"]),
                highRefresh: parseStrictBool(object["highRefresh"])
            )
        case "disconnect":
            return .disconnect(id: object["id"] as? String)
        case "pair":
            guard let id = object["id"] as? String, !id.isEmpty,
                  let accept = parseStrictBool(object["accept"]) else { return nil }
            return .pair(id: id, accept: accept)
        case "pairQR":
            return .pairQR
        case "cancelPairQR":
            return .cancelPairQR
        case "forget":
            guard let id = object["id"] as? String, !id.isEmpty else { return nil }
            return .forget(id: id)
        case "rename":
            guard let newName = object["name"] as? String else { return nil }
            return .rename(name: newName)
        case "mark":
            guard let text = object["text"] as? String else { return nil }
            return .mark(text: text)
        case "quit":
            return .quit
        default:
            return nil
        }
    }

    private static func parseNumber(_ value: Any?) -> Double? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else {
            return nil
        }
        return number.doubleValue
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
