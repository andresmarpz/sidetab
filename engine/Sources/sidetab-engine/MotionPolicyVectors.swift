import Foundation

/// Replays the shared hybrid policy vectors against the engine's `MotionPolicy`.
enum MotionPolicyVectors {
    private struct Failure: Error {
        let step: String
    }

    static func run(path: String) -> Int32 {
        do {
            let data = try Data(contentsOf: URL(fileURLWithPath: path))
            guard let root = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  let cases = root["cases"] as? [[String: Any]] else {
                throw Failure(step: "read JSON")
            }
            var mismatches = 0
            var expectations = 0
            for rawCase in cases {
                let result = try replay(rawCase)
                mismatches += result.mismatches
                expectations += result.expectations
            }
            if mismatches == 0 {
                print("POLICY VECTORS OK (\(cases.count) cases, \(expectations) expectations)")
                return 0
            }
            print("POLICY VECTORS FAIL (\(mismatches) mismatches in \(cases.count) cases)")
            return 1
        } catch let failure as Failure {
            print("POLICY VECTORS FAIL: \(failure.step)")
            return 1
        } catch {
            print("POLICY VECTORS FAIL: unexpected (\(error))")
            return 1
        }
    }

    private static func replay(_ rawCase: [String: Any]) throws -> (mismatches: Int, expectations: Int) {
        guard let name = rawCase["name"] as? String,
              let config = rawCase["config"] as? [String: Any],
              let events = rawCase["events"] as? [[String: Any]],
              let expect = rawCase["expect"] as? [[String: Any]],
              let fps = int(config["fps"]),
              let transportName = config["transport"] as? String,
              let transport = Transport(rawValue: transportName),
              let hasNative = bool(config["has_native"]),
              let nativeTiles = int(config["native_tiles"]),
              let nativeTileMp = double(config["native_tile_mp"]),
              let nativeUntiledMp = double(config["native_untiled_mp"]),
              let rungMps = config["rung_mps"] as? [Double] else {
            throw Failure(step: "\(rawCase["name"] as? String ?? "?"): config")
        }

        let policy = MotionPolicy(
            fps: fps,
            transport: transport,
            hasNative: hasNative,
            nativeTiles: nativeTiles,
            nativeTileMp: nativeTileMp,
            nativeUntiledMp: nativeUntiledMp,
            rungMps: rungMps
        )
        var seen = 0
        var mismatches = 0

        for (index, event) in events.enumerated() {
            guard let type = event["type"] as? String else {
                throw Failure(step: "\(name): event \(index)")
            }
            switch type {
            case "decide":
                guard let now = int64(event["now"]),
                      let p = int(event["p"]),
                      let a = double(event["a"]) else {
                    throw Failure(step: "\(name): decide \(index)")
                }
                let decision = policy.decide(now: now, p: p, a: a, unknown: bool(event["unknown"]) ?? false)
                guard seen < expect.count,
                      let repText = expect[seen]["rep"] as? String,
                      let expectedRep = Rep(rawValue: repText),
                      let reason = expect[seen]["reason"] as? String else {
                    throw Failure(step: "\(name): expectation \(seen)")
                }
                let expectedRung = int(expect[seen]["rung"])
                seen += 1
                if decision.rep != expectedRep || decision.rung != expectedRung || decision.reason != reason {
                    mismatches += 1
                    print("FAIL \(name) \(index) expected \(describe(expectedRep, expectedRung, reason)) got \(describe(decision))")
                }
            case "encoded":
                guard let repText = event["rep"] as? String,
                      let rep = Rep(rawValue: repText),
                      let unit = int(event["unit"]),
                      let encodeUs = int64(event["encodeUs"]),
                      let bytes = int64(event["bytes"]) else {
                    throw Failure(step: "\(name): encoded \(index)")
                }
                policy.onEncoded(rep: rep, unit: unit, encodeUs: encodeUs, bytes: bytes)
            case "ack":
                guard let now = int64(event["now"]),
                      let repText = event["rep"] as? String,
                      let rep = Rep(rawValue: repText),
                      let unit = int(event["unit"]),
                      let cls = int(event["cls"]),
                      let tabletUs = int64(event["tabletUs"]),
                      let turnaroundUs = int64(event["turnaroundUs"]),
                      let bytes = int64(event["bytes"]) else {
                    throw Failure(step: "\(name): ack \(index)")
                }
                policy.onAck(
                    now: now,
                    rep: rep,
                    unit: unit,
                    cls: cls,
                    tabletUs: tabletUs,
                    turnaroundUs: turnaroundUs,
                    bytes: bytes,
                    clean: event["clean"] as? Bool ?? true,
                    decodeUs: int64(event["decodeUs"])
                )
            case "skip":
                guard let now = int64(event["now"]) else {
                    throw Failure(step: "\(name): skip \(index)")
                }
                policy.onSkip(now: now)
            case "backlog":
                guard let now = int64(event["now"]),
                      let bytes = int64(event["bytes"]) else {
                    throw Failure(step: "\(name): backlog \(index)")
                }
                policy.onBacklog(now: now, bytes: bytes)
            default:
                throw Failure(step: "\(name): unknown event \(type)")
            }
        }

        guard seen == expect.count else {
            throw Failure(step: "\(name): \(seen) decides, \(expect.count) expectations")
        }
        return (mismatches, expect.count)
    }

    private static func describe(_ rep: Rep, _ rung: Int?, _ reason: String) -> String {
        "rep=\(rep.rawValue) rung=\(rung.map(String.init) ?? "-") reason=\(reason)"
    }

    private static func describe(_ decision: PolicyDecision) -> String {
        describe(decision.rep, decision.rung, decision.reason)
    }

    private static func int(_ value: Any?) -> Int? {
        (value as? NSNumber)?.intValue
    }

    private static func int64(_ value: Any?) -> Int64? {
        (value as? NSNumber)?.int64Value
    }

    private static func double(_ value: Any?) -> Double? {
        (value as? NSNumber)?.doubleValue
    }

    private static func bool(_ value: Any?) -> Bool? {
        (value as? NSNumber)?.boolValue
    }
}
