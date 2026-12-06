import Foundation
import CryptoKit

/// Checks `docs/test-vectors/regions-v1.json` against the Swift encoder, parser, decoder and
/// planner (`docs/specs/01-lossless-regions.md` §8).
enum RegionVectorCheck {
    private struct Failure: Error {
        let step: String
    }

    static func run(path: String) -> Int32 {
        do {
            let data = try Data(contentsOf: URL(fileURLWithPath: path))
            guard let root = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
                throw Failure(step: "read JSON")
            }
            try checkMessages(root["messages"], name: "messages", codec: RegionCodec.raw)
            try checkMessages(root["zstdMessages"], name: "zstdMessages", codec: .zstd)
            try checkMessages(root["lz4Messages"], name: "lz4Messages", codec: .lz4)
            try checkInvalid(root["invalid"])
            try checkPlanner(root["planner"])
            try checkRate(root["rate"])
            try checkDisplayHz(root["displayHz"])
            try checkVideoPacer()
            print("REGION VECTORS OK")
            return 0
        } catch let failure as Failure {
            print("REGION VECTORS FAIL: \(failure.step)")
            return 1
        } catch {
            print("REGION VECTORS FAIL: unexpected (\(error))")
            return 1
        }
    }

    // MARK: - Messages

    private static func checkMessages(_ value: Any?, name: String, codec expectedCodec: RegionCodec) throws {
        guard let entries = value as? [[String: Any]] else { throw Failure(step: "\(name): read") }
        for (index, entry) in entries.enumerated() {
            let label = "\(name)[\(index)] \(entry["name"] as? String ?? "")"
            guard let canvasW = int(entry["canvasW"]), let canvasH = int(entry["canvasH"]),
                  let pts = uint64(entry["ptsUs"]), let flags = uint8(entry["flags"]),
                  let entryCodec = int(entry["codec"]).flatMap(UInt8.init).flatMap(RegionCodec.init(rawValue:)),
                  entryCodec == expectedCodec,
                  let rects = rects(entry["rects"]),
                  let chunkRawBytes = int(entry["chunkRawBytes"]),
                  let payloadHex = entry["payloadHex"] as? String,
                  let payload = hex(payloadHex),
                  let expectedSHA = entry["rgbaSha256"] as? String else {
                throw Failure(step: "\(label): fields")
            }
            let rgb = RegionWire.patternRGB(width: canvasW, height: canvasH, rects: rects)
            guard let encoded = try? rgb.withUnsafeBytes({ buffer in
                try RegionWire.encode(
                    ptsMicros: pts,
                    flags: flags,
                    codec: entryCodec,
                    rects: rects,
                    rgb: buffer,
                    chunkRawBytes: chunkRawBytes
                )
            }) else {
                throw Failure(step: "\(label): encode")
            }
            if entryCodec == .raw, encoded != payload {
                throw Failure(step: "\(label): encoded payload differs from payloadHex")
            }

            guard let parsed = RegionWire.parse(
                payload: payload,
                canvasW: canvasW,
                canvasH: canvasH,
                maxRawBytes: canvasW * canvasH * 3
            ) else {
                throw Failure(step: "\(label): parse")
            }
            guard parsed.ptsMicros == pts, parsed.flags == flags, parsed.codec == entryCodec,
                  parsed.rects == rects else {
                throw Failure(step: "\(label): parsed header fields differ")
            }
            if let expectedRaw = int(entry["rawBytes"]), parsed.rawBytes != expectedRaw {
                throw Failure(step: "\(label): parsed rawBytes \(parsed.rawBytes) != \(expectedRaw)")
            }
            let expectedChunks = RegionWire.chunkBounds(rawBytes: rgb.count, chunkRawBytes: chunkRawBytes)
            guard parsed.chunks.map(\.rawLen) == expectedChunks.map(\.length) else {
                throw Failure(step: "\(label): parsed chunk raw lengths differ")
            }

            guard let decoded = RegionWire.decode(parsed) else {
                throw Failure(step: "\(label): decode")
            }
            guard sha256RGBA(decoded) == expectedSHA else {
                throw Failure(step: "\(label): decoded RGBA SHA differs")
            }

            guard let roundTrip = try? rgb.withUnsafeBytes({ buffer in
                try RegionWire.encode(
                    ptsMicros: pts,
                    flags: flags,
                    codec: entryCodec,
                    rects: rects,
                    rgb: buffer,
                    chunkRawBytes: chunkRawBytes
                )
            }), let reparsed = RegionWire.parse(
                payload: roundTrip,
                canvasW: canvasW,
                canvasH: canvasH,
                maxRawBytes: canvasW * canvasH * 3
            ), let redecoded = RegionWire.decode(reparsed) else {
                throw Failure(step: "\(label): encoder round trip")
            }
            guard sha256RGBA(redecoded) == expectedSHA else {
                throw Failure(step: "\(label): encoder round trip SHA differs")
            }
        }
    }

    // MARK: - Invalid

    private static func checkInvalid(_ value: Any?) throws {
        guard let entries = value as? [[String: Any]] else { throw Failure(step: "invalid: read") }
        for (index, entry) in entries.enumerated() {
            let label = "invalid[\(index)] \(entry["name"] as? String ?? "")"
            guard let canvasW = int(entry["canvasW"]), let canvasH = int(entry["canvasH"]),
                  let maxRaw = int(entry["maxRawBytes"]), let stage = entry["stage"] as? String,
                  let payloadHex = entry["payloadHex"] as? String,
                  let payload = hex(payloadHex) else {
                throw Failure(step: "\(label): fields")
            }
            let parsed = RegionWire.parse(payload: payload, canvasW: canvasW, canvasH: canvasH, maxRawBytes: maxRaw)
            switch stage {
            case "parse":
                if parsed != nil { throw Failure(step: "\(label): accepted by parse") }
            case "decode":
                guard let parsed else { throw Failure(step: "\(label): rejected by parse, expected a decode failure") }
                if RegionWire.decode(parsed) != nil {
                    throw Failure(step: "\(label): decoded, expected a decode failure")
                }
            default:
                throw Failure(step: "\(label): unknown stage \(stage)")
            }
        }
    }

    // MARK: - Planner

    private static func checkPlanner(_ value: Any?) throws {
        guard let cases = value as? [[String: Any]] else { throw Failure(step: "planner: read") }
        for (caseIndex, entry) in cases.enumerated() {
            let label = "planner[\(caseIndex)] \(entry["name"] as? String ?? "")"
            guard let configObject = entry["config"] as? [String: Any],
                  let steps = entry["steps"] as? [[String: Any]],
                  let blocksX = int(configObject["blocksX"]), let blocksY = int(configObject["blocksY"]),
                  let hotMin = int(configObject["hotMin"]), let settleUs = int64(configObject["settleUs"]),
                  let budget = int(configObject["budgetBytes"]) else {
                throw Failure(step: "\(label): config")
            }
            var config = RegionPlannerConfig()
            config.hotMin = hotMin
            config.settleUs = settleUs
            config.budgetBytes = budget
            if let raw = configObject["videoBytesPerBlock"] {
                config.videoBytesPerBlock = raw is NSNull ? nil : int(raw)
            }
            if let raw = configObject["hotBlocksMax"] {
                config.hotBlocksMax = raw is NSNull ? nil : int(raw)
            }
            let planner = RegionPlanner(blocksX: blocksX, blocksY: blocksY, config: config)
            let dims = (blocksX, blocksY)
            var lastObserve: (sticky: BlockMask, hotNew: BlockMask, cold: BlockMask)?

            for step in steps {
                guard let op = step["op"] as? String else { throw Failure(step: "\(label): step op") }
                switch op {
                case "observe":
                    guard let changed = list(step["changed"]), let nowUs = int64(step["nowUs"]),
                          let expect = step["expect"] as? [String: Any],
                          let expectSticky = list(expect["sticky"]),
                          let expectHot = list(expect["hotNew"]),
                          let expectCold = list(expect["cold"]) else {
                        throw Failure(step: "\(label): observe fields")
                    }
                    let result = planner.observe(mask(changed, dims), nowUs: nowUs)
                    lastObserve = result
                    if set(result.sticky) != Set(expectSticky)
                        || set(result.hotNew) != Set(expectHot)
                        || set(result.cold) != Set(expectCold) {
                        throw Failure(step: "\(label): observe output")
                    }
                case "decide":
                    guard let hotBytes = int(step["hotNewBytes"]), let coldBytes = int(step["coldBytes"]),
                          let expect = step["expect"] as? [String: Any],
                          let expectLossless = list(expect["lossless"]),
                          let expectVideo = list(expect["video"]) else {
                        throw Failure(step: "\(label): decide fields")
                    }
                    guard let lastObserve else { throw Failure(step: "\(label): decide before observe") }
                    let result = planner.decide(
                        sticky: lastObserve.sticky,
                        hotNew: lastObserve.hotNew,
                        hotNewBytes: hotBytes,
                        cold: lastObserve.cold,
                        coldBytes: coldBytes
                    )
                    if set(result.lossless) != Set(expectLossless) || set(result.video) != Set(expectVideo) {
                        throw Failure(step: "\(label): decide output")
                    }
                case "commit":
                    guard let lossless = list(step["lossless"]), let video = list(step["video"]) else {
                        throw Failure(step: "\(label): commit fields")
                    }
                    planner.commit(lossless: mask(lossless, dims), video: mask(video, dims))
                case "settleDue":
                    guard let nowUs = int64(step["nowUs"]), let expect = list(step["expect"]) else {
                        throw Failure(step: "\(label): settleDue fields")
                    }
                    let due = planner.settleDue(nowUs: nowUs)
                    if set(due) != Set(expect) { throw Failure(step: "\(label): settleDue output") }
                case "reset":
                    planner.reset()
                default:
                    throw Failure(step: "\(label): unknown op \(op)")
                }
            }
        }
    }

    // MARK: - Rate governor and display rate

    private static func checkRate(_ value: Any?) throws {
        guard let cases = value as? [[String: Any]] else { throw Failure(step: "rate: read") }
        for (caseIndex, entry) in cases.enumerated() {
            let label = "rate[\(caseIndex)] \(entry["name"] as? String ?? "")"
            guard let configObject = entry["config"] as? [String: Any],
                  let steps = entry["steps"] as? [[String: Any]],
                  let slowHz = int(configObject["slowHz"]), let exitUs = int64(configObject["exitUs"]),
                  let marginUs = int64(configObject["marginUs"]),
                  let motionBlocks = int(configObject["motionBlocks"]) else {
                throw Failure(step: "\(label): config")
            }
            var config = RateGovernorConfig(motionBlocks: motionBlocks)
            config.slowHz = slowHz
            config.exitUs = exitUs
            config.marginUs = marginUs
            let governor = RateGovernor(config: config)

            for step in steps {
                guard let op = step["op"] as? String else { throw Failure(step: "\(label): step op") }
                switch op {
                case "admit":
                    guard let frameUs = int64(step["frameUs"]) else {
                        throw Failure(step: "\(label): admit fields")
                    }
                    let admit = governor.admit(frameUs: frameUs)
                    if let expect = step["expect"] as? String {
                        if expect != "process" || admit != .process {
                            throw Failure(step: "\(label): admit output \(admit), expected \(expect)")
                        }
                    } else if let expect = step["expect"] as? [String: Any],
                              let deadline = int64(expect["deferUntil"]) {
                        if admit != .deferUntil(deadline) {
                            throw Failure(step: "\(label): admit output \(admit), expected deferUntil \(deadline)")
                        }
                    } else {
                        throw Failure(step: "\(label): admit expect")
                    }
                case "didProcess":
                    guard let frameUs = int64(step["frameUs"]), let motion = step["motion"] as? Bool else {
                        throw Failure(step: "\(label): didProcess fields")
                    }
                    let changed = governor.didProcess(frameUs: frameUs, motion: motion)
                    let expected = (step["expect"] as? String).flatMap(RateMode.init(rawValue:))
                    if changed != expected {
                        throw Failure(step: "\(label): didProcess output \(String(describing: changed))")
                    }
                case "mode":
                    guard let text = step["expect"] as? String, let expected = RateMode(rawValue: text),
                          governor.mode == expected else {
                        throw Failure(step: "\(label): mode output \(governor.mode)")
                    }
                case "reset":
                    governor.reset()
                default:
                    throw Failure(step: "\(label): unknown op \(op)")
                }
            }
        }
    }

    private static func checkDisplayHz(_ value: Any?) throws {
        guard let cases = value as? [[String: Any]] else { throw Failure(step: "displayHz: read") }
        for (index, entry) in cases.enumerated() {
            let label = "displayHz[\(index)] \(entry["name"] as? String ?? "")"
            guard let highRefresh = entry["highRefresh"] as? Bool,
                  let regionsActive = entry["regionsActive"] as? Bool,
                  let helloMaxFps = int(entry["helloMaxFps"]),
                  let settingsFps = int(entry["settingsFps"]),
                  let refused = entry["refused"] as? Bool,
                  let streamFps = int(entry["streamFps"]),
                  let expected = int(entry["expect"]) else {
                throw Failure(step: "\(label): fields")
            }
            let rate = RateGovernor.displayHz(
                highRefresh: highRefresh,
                regionsActive: regionsActive,
                helloMaxFps: helloMaxFps,
                settingsFps: settingsFps,
                refused: refused,
                streamFps: streamFps
            )
            if rate != expected {
                throw Failure(step: "\(label): got \(rate), expected \(expected)")
            }
        }
    }

    private static func checkVideoPacer() throws {
        let cases: [(now: Int64, last: Int64, fps: Int, expected: Bool)] = [
            (12_500, 0, 60, true),
            (12_499, 0, 60, false),
            (27_500, 15_000, 60, true),
            (27_499, 15_000, 60, false),
            (6_250, 0, 120, true),
            (6_249, 0, 120, false),
            (25_000, 0, 30, true),
            (24_999, 0, 30, false),
            (0, 0, 0, true),
        ]
        for item in cases {
            let got = RateGovernor.shouldSubmitVideo(nowUs: item.now, lastUs: item.last, streamFps: item.fps)
            if got != item.expected {
                throw Failure(step: "video pacer: now \(item.now) last \(item.last) fps \(item.fps) got \(got)")
            }
        }
    }

    // MARK: - Helpers

    private static func mask(_ indices: [Int], _ dims: (Int, Int)) -> BlockMask {
        var result = BlockMask(
            cols: dims.0,
            rows: dims.1,
            widthPx: dims.0 * RegionWire.blockSize,
            heightPx: dims.1 * RegionWire.blockSize
        )
        for index in indices { result.set(index: index) }
        return result
    }

    private static func set(_ mask: BlockMask) -> Set<Int> {
        var result = Set<Int>()
        mask.forEachSetIndex { result.insert($0) }
        return result
    }

    private static func rects(_ value: Any?) -> [RegionRect]? {
        guard let entries = value as? [[Any]] else { return nil }
        var rects: [RegionRect] = []
        for entry in entries {
            guard entry.count == 4,
                  let x = int(entry[0]), let y = int(entry[1]),
                  let width = int(entry[2]), let height = int(entry[3]) else { return nil }
            rects.append(RegionRect(x, y, width, height))
        }
        return rects
    }

    private static func list(_ value: Any?) -> [Int]? {
        guard let numbers = value as? [Any] else { return nil }
        return numbers.compactMap { int($0) }
    }

    private static func int(_ value: Any?) -> Int? {
        guard !(value is NSNull), let number = value as? NSNumber else { return nil }
        return number.intValue
    }

    private static func int64(_ value: Any?) -> Int64? {
        guard !(value is NSNull), let number = value as? NSNumber else { return nil }
        return number.int64Value
    }

    private static func uint64(_ value: Any?) -> UInt64? {
        guard !(value is NSNull), let number = value as? NSNumber else { return nil }
        return number.uint64Value
    }

    private static func uint8(_ value: Any?) -> UInt8? {
        guard let number = int(value), (0...255).contains(number) else { return nil }
        return UInt8(number)
    }

    private static func hex(_ text: String) -> Data? {
        guard text.count % 2 == 0 else { return nil }
        var data = Data(capacity: text.count / 2)
        var index = text.startIndex
        while index < text.endIndex {
            let next = text.index(index, offsetBy: 2)
            guard let byte = UInt8(text[index..<next], radix: 16) else { return nil }
            data.append(byte)
            index = next
        }
        return data
    }

    private static func sha256RGBA(_ rgb: Data) -> String {
        var rgba = Data(capacity: rgb.count / 3 * 4)
        var index = 0
        while index + 2 < rgb.count {
            rgba.append(rgb[index])
            rgba.append(rgb[index + 1])
            rgba.append(rgb[index + 2])
            rgba.append(255)
            index += 3
        }
        return SHA256.hash(data: rgba).map { String(format: "%02x", $0) }.joined()
    }
}
