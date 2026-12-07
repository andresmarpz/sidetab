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
            try checkLinkMeter(root["linkMeter"])
            try checkBucket(root["bucket"])
            try checkSettle(root["settle"])
            try checkBudget(root["budget"])
            try checkRung(root["rung"])
            try checkEncoderTargets()
            try checkRate(root["rate"])
            try checkDisplayHz(root["displayHz"])
            try checkVideoPacer()
            try checkMotion()
            try checkRungSkipFeeds()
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
            if let raw = configObject["stickyMin"] {
                config.stickyMin = raw is NSNull ? nil : int(raw)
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

    // MARK: - Link budget

    private static func checkLinkMeter(_ value: Any?) throws {
        guard let cases = value as? [[String: Any]] else { throw Failure(step: "linkMeter: read") }
        for (caseIndex, entry) in cases.enumerated() {
            let label = "linkMeter[\(caseIndex)] \(entry["name"] as? String ?? "")"
            guard let configObject = entry["config"] as? [String: Any],
                  let steps = entry["steps"] as? [[String: Any]] else {
                throw Failure(step: "\(label): fields")
            }
            var config = LinkMeterConfig()
            guard let initial = double(configObject["initialBps"]),
                  let floor = double(configObject["floorBps"]),
                  let windowUs = int64(configObject["windowUs"]),
                  let minBusyUs = int64(configObject["minBusyUs"]),
                  let alpha = double(configObject["alpha"]),
                  let idle = double(configObject["idleGrowthPerSec"]),
                  let bloatRtt = double(configObject["bloatRttMs"]),
                  let bloatFactor = double(configObject["bloatFactor"]) else {
                throw Failure(step: "\(label): config")
            }
            config.initialBps = initial
            config.floorBps = floor
            // A case that omits a key checks the shipped default for it.
            if let ceiling = double(configObject["ceilingBps"]) { config.ceilingBps = ceiling }
            config.windowUs = windowUs
            config.minBusyUs = minBusyUs
            config.alpha = alpha
            config.idleGrowthPerSec = idle
            config.bloatRttMs = bloatRtt
            config.bloatFactor = bloatFactor
            if let gain = double(configObject["goodputGain"]) { config.goodputGain = gain }
            if let windows = int(configObject["goodputWindows"]) { config.goodputWindows = windows }
            let meter = LinkMeter(config: config, nowUs: int64(entry["startUs"]) ?? 0)
            for step in steps {
                guard let op = step["op"] as? String, let expect = double(step["expectBps"]) else {
                    throw Failure(step: "\(label): step fields")
                }
                switch op {
                case "send":
                    guard let bytes = int(step["bytes"]), let startUs = int64(step["startUs"]),
                          let doneUs = int64(step["doneUs"]), let waited = step["waited"] as? Bool else {
                        throw Failure(step: "\(label): send fields")
                    }
                    meter.onSendDone(bytes: bytes, startUs: startUs, doneUs: doneUs, waited: waited)
                case "rtt":
                    guard let ms = double(step["ms"]), let nowUs = int64(step["nowUs"]) else {
                        throw Failure(step: "\(label): rtt fields")
                    }
                    meter.onRtt(ms: ms, nowUs: nowUs)
                case "tick":
                    guard let nowUs = int64(step["nowUs"]) else {
                        throw Failure(step: "\(label): tick fields")
                    }
                    meter.tick(nowUs: nowUs)
                default:
                    throw Failure(step: "\(label): unknown op \(op)")
                }
                if !close(meter.bps, expect) {
                    throw Failure(step: "\(label): bps \(meter.bps) != \(expect)")
                }
            }
        }
    }

    private static func checkBucket(_ value: Any?) throws {
        guard let cases = value as? [[String: Any]] else { throw Failure(step: "bucket: read") }
        for (caseIndex, entry) in cases.enumerated() {
            let label = "bucket[\(caseIndex)] \(entry["name"] as? String ?? "")"
            guard let depth = int(entry["depth"]), let startUs = int64(entry["startUs"]),
                  let steps = entry["steps"] as? [[String: Any]] else {
                throw Failure(step: "\(label): fields")
            }
            var bucket = RegionBucket(depth: depth, nowUs: startUs)
            for step in steps {
                guard let op = step["op"] as? String else { throw Failure(step: "\(label): step op") }
                switch op {
                case "refill":
                    guard let nowUs = int64(step["nowUs"]), let rate = double(step["rateBps"]),
                          let expect = double(step["expectTokens"]) else {
                        throw Failure(step: "\(label): refill fields")
                    }
                    bucket.refill(nowUs: nowUs, rateBps: rate)
                    if !close(bucket.tokens, expect) {
                        throw Failure(step: "\(label): tokens \(bucket.tokens) != \(expect)")
                    }
                case "spend":
                    guard let bytes = int(step["bytes"]), let expect = double(step["expectTokens"]) else {
                        throw Failure(step: "\(label): spend fields")
                    }
                    bucket.spend(bytes)
                    if !close(bucket.tokens, expect) {
                        throw Failure(step: "\(label): tokens \(bucket.tokens) != \(expect)")
                    }
                case "canAfford":
                    guard let bytes = int(step["bytes"]), let expect = step["expectAfford"] as? Bool else {
                        throw Failure(step: "\(label): canAfford fields")
                    }
                    if bucket.canAfford(bytes) != expect {
                        throw Failure(step: "\(label): canAfford \(bytes) != \(expect)")
                    }
                default:
                    throw Failure(step: "\(label): unknown op \(op)")
                }
            }
        }
    }

    private static func checkSettle(_ value: Any?) throws {
        guard let cases = value as? [[String: Any]] else { throw Failure(step: "settle: read") }
        for (caseIndex, entry) in cases.enumerated() {
            let label = "settle[\(caseIndex)] \(entry["name"] as? String ?? "")"
            guard let fn = entry["fn"] as? String else { throw Failure(step: "\(label): fn") }
            switch fn {
            case "settleCount":
                guard let tokens = double(entry["tokens"]), let reserve = int(entry["reserve"]),
                      let est = double(entry["estBytesPerBlock"]),
                      let transportName = entry["transport"] as? String,
                      let maxBlocks = int(entry["maxSettleBlocks"]), let expect = int(entry["expect"]) else {
                    throw Failure(step: "\(label): fields")
                }
                let transport: LinkTransport = transportName == "usb" ? .usb : .wifi
                let actual = LinkBudget.settleCount(
                    tokens: tokens,
                    reserve: reserve,
                    estBytesPerBlock: est,
                    transport: transport,
                    maxSettleBlocks: maxBlocks
                )
                if actual != expect { throw Failure(step: "\(label): \(actual) != \(expect)") }
            case "settlePick":
                guard let due = list(entry["due"]), let n = int(entry["n"]),
                      let expect = list(entry["expect"]) else {
                    throw Failure(step: "\(label): fields")
                }
                let actual = LinkBudget.settlePick(due, n)
                if actual != expect { throw Failure(step: "\(label): \(actual) != \(expect)") }
            default:
                throw Failure(step: "\(label): unknown fn \(fn)")
            }
        }
    }

    private static func checkBudget(_ value: Any?) throws {
        guard let cases = value as? [[String: Any]] else { throw Failure(step: "budget: read") }
        for (caseIndex, entry) in cases.enumerated() {
            let label = "budget[\(caseIndex)] \(entry["name"] as? String ?? "")"
            guard let fn = entry["fn"] as? String, let link = double(entry["linkBps"]) else {
                throw Failure(step: "\(label): fn")
            }
            switch fn {
            case "regionRate":
                guard let video = double(entry["video1sBps"]), let expect = double(entry["expect"]) else {
                    throw Failure(step: "\(label): fields")
                }
                let actual = LinkBudget.regionRate(linkBps: link, video1sBps: video)
                if !close(actual, expect) { throw Failure(step: "\(label): \(actual) != \(expect)") }
            case "videoTargetBps":
                guard let settings = int(entry["settingsBps"]), let expect = double(entry["expect"]) else {
                    throw Failure(step: "\(label): fields")
                }
                let actual = LinkBudget.videoTargetBps(linkBps: link, settingsBps: settings)
                if !close(actual, expect) { throw Failure(step: "\(label): \(actual) != \(expect)") }
            case "backlogLimit":
                guard let expect = int(entry["expect"]) else { throw Failure(step: "\(label): fields") }
                let actual = LinkBudget.backlogLimit(linkBps: link)
                if actual != expect { throw Failure(step: "\(label): \(actual) != \(expect)") }
            default:
                throw Failure(step: "\(label): unknown fn \(fn)")
            }
        }
    }

    private static func checkRung(_ value: Any?) throws {
        guard let cases = value as? [[String: Any]] else { throw Failure(step: "rung: read") }
        for (caseIndex, entry) in cases.enumerated() {
            let label = "rung[\(caseIndex)] \(entry["name"] as? String ?? "")"
            guard let configObject = entry["config"] as? [String: Any],
                  let rungCount = int(entry["rungCount"]),
                  let steps = entry["steps"] as? [[String: Any]],
                  let rung0Bps = double(configObject["rung0Bps"]),
                  let rung1Bps = double(configObject["rung1Bps"]),
                  let skipMax = int(configObject["skipMax"]),
                  let skipWindowUs = int64(configObject["skipWindowUs"]),
                  let backlogWindowUs = int64(configObject["backlogWindowUs"]),
                  let upDwellUs = int64(configObject["upDwellUs"]) else {
                throw Failure(step: "\(label): config")
            }
            var config = RungGovernorConfig()
            config.rung0Bps = rung0Bps
            config.rung1Bps = rung1Bps
            config.skipMax = skipMax
            config.skipWindowUs = skipWindowUs
            config.backlogWindowUs = backlogWindowUs
            config.upDwellUs = upDwellUs
            let governor = RungGovernor(rungCount: rungCount, config: config)
            for step in steps {
                guard let op = step["op"] as? String else { throw Failure(step: "\(label): step op") }
                switch op {
                case "skip":
                    guard let nowUs = int64(step["nowUs"]) else {
                        throw Failure(step: "\(label): skip fields")
                    }
                    governor.onSkip(nowUs: nowUs)
                case "tick":
                    guard let nowUs = int64(step["nowUs"]), let targetBps = double(step["targetBps"]),
                          let blBytes = int(step["blBytes"]), let backlogLimit = int(step["backlogLimit"]),
                          let expectRung = int(step["expectRung"]) else {
                        throw Failure(step: "\(label): tick fields")
                    }
                    let expectWhy = step["expectWhy"] as? String
                    let result = governor.tick(
                        nowUs: nowUs,
                        targetBps: targetBps,
                        blBytes: blBytes,
                        backlogLimit: backlogLimit
                    )
                    if result.rung != expectRung {
                        throw Failure(step: "\(label): rung \(result.rung) != \(expectRung)")
                    }
                    if result.why != expectWhy {
                        throw Failure(step: "\(label): why \(result.why ?? "nil") != \(expectWhy ?? "nil")")
                    }
                default:
                    throw Failure(step: "\(label): unknown op \(op)")
                }
            }
        }
    }

    private static func checkEncoderTargets() throws {
        let cases: [(Int, Double, Int, Int)] = [
            (20_000_000, 4, 20_000_000, 80_000_000),
            (0, 4, 1, 4),
            (500_000_000, 4, 200_000_000, 200_000_000),
            (20_000_000, 0.5, 20_000_000, 10_000_000),
        ]
        for (bps, ratio, expectNormal, expectHigh) in cases {
            let plan = Encoder.targetBitrates(normalBps: bps, highRatio: ratio)
            if plan.normal != expectNormal || plan.high != expectHigh {
                throw Failure(step: "encoder target \(bps): \(plan) != (\(expectNormal), \(expectHigh))")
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
            config.captureIntervalUs = int64(configObject["captureIntervalUs"]) ?? 8_333
            let governor = RateGovernor(config: config)
            // The session's deferred frame and its armed timer.
            var deferredFrameUs: Int64?
            var deferredDeadlineUs: Int64?

            for step in steps {
                guard let op = step["op"] as? String else { throw Failure(step: "\(label): step op") }
                switch op {
                case "admit":
                    guard let frameUs = int64(step["frameUs"]) else {
                        throw Failure(step: "\(label): admit fields")
                    }
                    let admit = governor.admit(frameUs: frameUs, nowUs: int64(step["nowUs"]) ?? frameUs)
                    switch admit {
                    case .process:
                        deferredFrameUs = nil
                        deferredDeadlineUs = nil
                    case .deferUntil(let deadlineUs):
                        deferredFrameUs = frameUs
                        deferredDeadlineUs = deadlineUs
                    }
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
                case "fire":
                    let nowUs = int64(step["nowUs"]) ?? 0
                    let motion = step["motion"] as? Bool ?? false
                    var processed: Int64?
                    if let pending = deferredFrameUs, let deadline = deferredDeadlineUs, nowUs >= deadline {
                        processed = pending
                        _ = governor.didProcess(frameUs: pending, motion: motion)
                    }
                    deferredFrameUs = nil
                    deferredDeadlineUs = nil
                    if processed != int64(step["expect"]) {
                        throw Failure(step: "\(label): fire output \(String(describing: processed)), expected \(String(describing: int64(step["expect"])))")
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
                    deferredFrameUs = nil
                    deferredDeadlineUs = nil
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

    /// Spec 06 R2: typing-sized hot sets must not switch the governor to slow.
    private static func checkMotion() throws {
        typealias Case = (hot: Int, sticky: Int, video: Int, changed: Int, copied: Bool, motion: Bool, why: String)
        let cases: [Case] = [
            (4, 0, 0, 6, false, false, "quiet"),
            (15, 0, 0, 15, false, false, "quiet"),
            (16, 0, 0, 16, false, true, "hot"),
            (232, 0, 0, 240, false, true, "hot"),
            (0, 16, 0, 16, false, true, "video"),
            (3, 0, 1, 4, false, true, "video"),
            (0, 0, 0, 2, true, true, "copy"),
            (0, 0, 0, 66, false, true, "area"),
            (0, 0, 0, 65, false, false, "quiet"),
        ]
        for item in cases {
            let got = RateGovernor.isMotion(
                hotNew: item.hot,
                sticky: item.sticky,
                video: item.video,
                changed: item.changed,
                copied: item.copied,
                motionBlocks: 66
            )
            if got.motion != item.motion || got.why != item.why {
                throw Failure(step: "motion: \(item) got \(got)")
            }
        }
    }

    /// Spec 06 R4a: which region-path skips count as link evidence for the rung governor.
    private static func checkRungSkipFeeds() throws {
        let cases: [(reason: String, age: Int64, expected: Bool)] = [
            ("backlog", 0, true),
            ("backlog", 500_000, true),
            ("tabletBehind", 40_000, false),
            ("tabletBehind", 99_999, false),
            ("tabletBehind", 100_000, true),
            ("pendingSets", 900_000, false),
            ("coalesced", 900_000, false),
        ]
        for item in cases where RungGovernor.skipFeeds(reason: item.reason, oldestUnackedAgeUs: item.age) != item.expected {
            throw Failure(step: "rung skipFeeds \(item.reason) age \(item.age) expected \(item.expected)")
        }
        // A fed skip burst steps the governor down: skipMax+1 skips inside the window.
        let governor = RungGovernor(rungCount: 3)
        for index in 0...governor.config.skipMax {
            governor.onSkip(nowUs: 1_000_000 + Int64(index) * 1_000)
        }
        let result = governor.tick(nowUs: 1_100_000, targetBps: 1e12, blBytes: 0, backlogLimit: 1_000_000)
        if result.rung != 1 || result.why != "skips" {
            throw Failure(step: "rung skipFeeds: a skip burst gave \(result)")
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

    private static func double(_ value: Any?) -> Double? {
        guard !(value is NSNull), let number = value as? NSNumber else { return nil }
        return number.doubleValue
    }

    private static func close(_ lhs: Double, _ rhs: Double) -> Bool {
        abs(lhs - rhs) <= max(1e-6, abs(rhs) * 1e-9)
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
