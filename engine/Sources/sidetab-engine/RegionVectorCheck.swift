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
            try checkCopyMessages(root["copyMessages"])
            try checkCopyInvalid(root["copyInvalid"])
            try checkCopyPlanner(root["copyPlanner"])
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
            config.exclusive = (configObject["exclusive"] as? Bool) ?? false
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

    // MARK: - Copy messages

    /// `copyMessages[]`: encode byte for byte, parse, and apply copies then rects to a canvas.
    private static func checkCopyMessages(_ value: Any?) throws {
        guard let entries = value as? [[String: Any]] else { throw Failure(step: "copyMessages: read") }
        for (index, entry) in entries.enumerated() {
            let label = "copyMessages[\(index)] \(entry["name"] as? String ?? "")"
            guard let canvasW = int(entry["canvasW"]), let canvasH = int(entry["canvasH"]),
                  let pts = uint64(entry["ptsUs"]), let flags = uint8(entry["flags"]),
                  let entryCodec = int(entry["codec"]).flatMap(UInt8.init).flatMap(RegionCodec.init(rawValue:)),
                  let copies = copies(entry["copies"]),
                  let rects = rects(entry["rects"]),
                  let chunkRawBytes = int(entry["chunkRawBytes"]),
                  let payloadHex = entry["payloadHex"] as? String,
                  let payload = hex(payloadHex),
                  let expectedSHA = entry["rgbaSha256"] as? String,
                  let expectedCanvasSHA = entry["canvasRgbaSha256"] as? String else {
                throw Failure(step: "\(label): fields")
            }
            let rgb = RegionWire.patternNextRGB(width: canvasW, height: canvasH, rects: rects)
            guard let encoded = try? rgb.withUnsafeBytes({ buffer in
                try RegionWire.encode(
                    ptsMicros: pts, flags: flags, codec: entryCodec, copies: copies, rects: rects,
                    rgb: buffer, chunkRawBytes: chunkRawBytes
                )
            }) else {
                throw Failure(step: "\(label): encode")
            }
            if entryCodec == .raw, encoded != payload {
                throw Failure(step: "\(label): encoded payload differs from payloadHex")
            }

            guard let parsed = RegionWire.parse(
                payload: payload, canvasW: canvasW, canvasH: canvasH,
                maxRawBytes: canvasW * canvasH * 3, copyEnabled: true
            ) else {
                throw Failure(step: "\(label): parse")
            }
            guard parsed.ptsMicros == pts, parsed.flags == flags, parsed.codec == entryCodec,
                  parsed.copies == copies, parsed.rects == rects, parsed.hasCopies else {
                throw Failure(step: "\(label): parsed fields differ")
            }
            if let expectedRaw = int(entry["rawBytes"]), parsed.rawBytes != expectedRaw {
                throw Failure(step: "\(label): parsed rawBytes \(parsed.rawBytes) != \(expectedRaw)")
            }
            guard let decoded = RegionWire.decode(parsed) else {
                throw Failure(step: "\(label): decode")
            }
            guard sha256RGBA(decoded) == expectedSHA else {
                throw Failure(step: "\(label): decoded RGBA SHA differs")
            }

            // The tablet: copies with snapshot semantics first, then the rects' pixels.
            var canvas = RegionWire.patternRGB(
                width: canvasW, height: canvasH, rects: [RegionRect(0, 0, canvasW, canvasH)]
            )
            RegionCopyCPU.apply(copies, to: &canvas, width: canvasW, height: canvasH)
            var offset = 0
            for rect in rects {
                let length = rect.pixelBytes
                guard offset + length <= decoded.count else {
                    throw Failure(step: "\(label): decoded pixels are short")
                }
                let slice = Array(decoded[offset..<(offset + length)])
                RegionCopyCPU.upload(
                    ArraySlice(slice), rect: PixelRect(rect), to: &canvas, width: canvasW, height: canvasH
                )
                offset += length
            }
            guard sha256RGBA(Data(canvas)) == expectedCanvasSHA else {
                throw Failure(step: "\(label): canvas SHA after copies and rects differs")
            }
        }
    }

    private static func checkCopyInvalid(_ value: Any?) throws {
        guard let entries = value as? [[String: Any]] else { throw Failure(step: "copyInvalid: read") }
        for (index, entry) in entries.enumerated() {
            let label = "copyInvalid[\(index)] \(entry["name"] as? String ?? "")"
            guard let canvasW = int(entry["canvasW"]), let canvasH = int(entry["canvasH"]),
                  let maxRaw = int(entry["maxRawBytes"]), let stage = entry["stage"] as? String,
                  let copyEnabled = entry["copyEnabled"] as? Bool,
                  let payloadHex = entry["payloadHex"] as? String,
                  let payload = hex(payloadHex) else {
                throw Failure(step: "\(label): fields")
            }
            let parsed = RegionWire.parse(
                payload: payload, canvasW: canvasW, canvasH: canvasH, maxRawBytes: maxRaw,
                copyEnabled: copyEnabled
            )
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

    // MARK: - Copy planner

    private static func checkCopyPlanner(_ value: Any?) throws {
        guard let cases = value as? [[String: Any]] else { throw Failure(step: "copyPlanner: read") }
        for (index, entry) in cases.enumerated() {
            let label = "copyPlanner[\(index)] \(entry["name"] as? String ?? "")"
            guard let function = entry["fn"] as? String else {
                throw Failure(step: "\(label): fn")
            }
            switch function {
            case "fineRects":
                guard let blocksX = int(entry["blocksX"]), let canvasW = int(entry["canvasW"]),
                      let canvasH = int(entry["canvasH"]),
                      let blocksY = int(entry["blocksY"]), let segments = list(entry["segments"]),
                      let blocks = list(entry["blocks"]), let gapRows = int(entry["gapRows"]),
                      let maxRects = int(entry["maxRects"]), let expect = rectList(entry["expect"]) else {
                    throw Failure(step: "\(label): fields")
                }
                let mask = segmentMask(segments, blocksX: blocksX, height: canvasH)
                let within = blockMask(blocks, blocksX: blocksX, blocksY: blocksY, canvasW: canvasW, canvasH: canvasH)
                let result = fineRects(
                    mask, within: within, canvasW: canvasW, canvasH: canvasH,
                    gapRows: gapRows, maxRects: maxRects
                )
                guard result == expect else {
                    throw Failure(step: "\(label): got \(result), expected \(expect)")
                }
            case "copyRects":
                guard let blocksX = int(entry["blocksX"]), let canvasW = int(entry["canvasW"]),
                      let canvasH = int(entry["canvasH"]),
                      let segments = list(entry["segments"]), let shift = list(entry["shift"]),
                      shift.count == 2 else { throw Failure(step: "\(label): fields") }
                let mask = segmentMask(segments, blocksX: blocksX, height: canvasH)
                let result = copyRects(mask, shift: (dx: shift[0], dy: shift[1]), canvasW: canvasW)
                let expected: [RegionCopy]?
                if entry["expect"] is NSNull {
                    expected = nil
                } else {
                    guard let values = copies(entry["expect"]) else { throw Failure(step: "\(label): expect") }
                    expected = values
                }
                guard result == expected else {
                    throw Failure(step: "\(label): got \(String(describing: result)), expected \(String(describing: expected))")
                }
            case "probePositions":
                guard let blocksX = int(entry["blocksX"]), let canvasW = int(entry["canvasW"]),
                      let canvasH = int(entry["canvasH"]),
                      let blocks = list(entry["blocks"]), let limit = int(entry["limit"]),
                      let expect = points(entry["expect"]) else {
                    throw Failure(step: "\(label): fields")
                }
                let within = blockMask(
                    blocks, blocksX: blocksX, blocksY: (canvasH + 63) / 64, canvasW: canvasW, canvasH: canvasH
                )
                let result = probePositions(within, canvasW: canvasW, canvasH: canvasH, limit: limit)
                guard result.map({ [$0.x, $0.y] }) == expect else {
                    throw Failure(step: "\(label): got \(result), expected \(expect)")
                }
            case "voteShifts":
                guard let rawProbes = entry["probes"] as? [[Any]] else {
                    throw Failure(step: "\(label): probes")
                }
                guard let rawMatches = entry["matches"] as? [[Any]] else {
                    throw Failure(step: "\(label): matches")
                }
                guard let expect = points(entry["expect"]) else {
                    throw Failure(step: "\(label): expect")
                }
                var probes: [(x: Int, y: Int, hash: UInt64, uniform: Bool)] = []
                for probe in rawProbes {
                    guard probe.count == 4, let x = int(probe[0]), let y = int(probe[1]),
                          let hash = uint64(probe[2]), let uniform = probe[3] as? Bool else {
                        throw Failure(step: "\(label): probe")
                    }
                    probes.append((x: x, y: y, hash: hash, uniform: uniform))
                }
                var matches: [(x: Int32, y: Int32, probe: Int32)] = []
                for match in rawMatches {
                    guard match.count == 3, let x = int(match[0]), let y = int(match[1]),
                          let probe = int(match[2]) else { throw Failure(step: "\(label): match") }
                    matches.append((x: Int32(x), y: Int32(y), probe: Int32(probe)))
                }
                let result = voteShifts(probes: probes, matches: matches).map { [$0.dx, $0.dy] }
                guard result == expect else {
                    throw Failure(step: "\(label): got \(result), expected \(expect)")
                }
            default:
                throw Failure(step: "\(label): unknown fn \(function)")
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

    private static func points(_ value: Any?) -> [[Int]]? {
        guard let entries = value as? [[Any]] else { return nil }
        var result: [[Int]] = []
        for entry in entries {
            guard entry.count == 2, let x = int(entry[0]), let y = int(entry[1]) else { return nil }
            result.append([x, y])
        }
        return result
    }

    private static func rectList(_ value: Any?) -> [PixelRect]? {
        guard let entries = value as? [[Any]] else { return nil }
        var result: [PixelRect] = []
        for entry in entries {
            guard entry.count == 4, let x = int(entry[0]), let y = int(entry[1]),
                  let width = int(entry[2]), let height = int(entry[3]) else { return nil }
            result.append(PixelRect(x, y, width, height))
        }
        return result
    }

    private static func copies(_ value: Any?) -> [RegionCopy]? {
        guard let entries = value as? [[Any]] else { return nil }
        var result: [RegionCopy] = []
        for entry in entries {
            guard entry.count == 6, let sx = int(entry[0]), let sy = int(entry[1]),
                  let dx = int(entry[2]), let dy = int(entry[3]),
                  let w = int(entry[4]), let h = int(entry[5]) else { return nil }
            result.append(RegionCopy(sx: sx, sy: sy, dx: dx, dy: dy, w: w, h: h))
        }
        return result
    }

    private static func segmentMask(_ segments: [Int], blocksX: Int, height: Int) -> SegmentMask {
        var mask = SegmentMask(blocksX: blocksX, height: height)
        for segment in segments { mask.set(index: segment) }
        return mask
    }

    private static func blockMask(
        _ blocks: [Int], blocksX: Int, blocksY: Int, canvasW: Int, canvasH: Int
    ) -> BlockMask {
        var mask = BlockMask(cols: blocksX, rows: blocksY, widthPx: canvasW, heightPx: canvasH)
        for block in blocks { mask.set(index: block) }
        return mask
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
