#!/usr/bin/env python3
"""Side-by-side stage benchmark: Blood engine code against the Swift reference from git.

The Swift harness is generated in the system temp directory from files at the reference
commit plus the main below; no Swift file lives in this tree.
"""
import argparse
import hashlib
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HERE = os.path.dirname(os.path.abspath(__file__))
REFERENCE = "dbfbb50"
SWIFT_FILES = [
    "RegionGPU", "RegionCodec", "RegionCopy", "Stills", "RegionPlanner",
    "RegionCopyDetect", "ContentProbe", "Scaler", "Tiles", "Encoder",
    "Crypto", "Cursor", "Server", "MotionPolicy", "Telemetry",
]
BLOOD = os.environ.get("BLOOD") or shutil.which("blood") or os.path.expanduser("~/.blood/bin/blood")

SWIFT_MAIN = r'''import Foundation
import CoreGraphics
import CoreMedia
import CoreVideo
import Darwin
import Metal
import IOSurface
import VideoToolbox
import Network
import CryptoKit
import Compression

// Generated benchmark harness: compiled in $TMPDIR against Swift files from the reference commit.

func log(_ message: String) {}

func nowNs() -> UInt64 { clock_gettime_nsec_np(CLOCK_UPTIME_RAW) }

struct Digest {
    var h: UInt64 = 0xcbf29ce484222325
    mutating func add(_ v: UInt64) {
        var x = v
        for _ in 0..<8 {
            h = (h ^ (x & 0xff)) &* 0x100000001b3
            x >>= 8
        }
    }
    mutating func add(_ v: Int) { add(UInt64(bitPattern: Int64(v))) }
    mutating func add(bytes: UnsafeRawBufferPointer) {
        for b in bytes { h = (h ^ UInt64(b)) &* 0x100000001b3 }
    }
    mutating func add(_ b: [UInt8]) {
        for v in b { h = (h ^ UInt64(v)) &* 0x100000001b3 }
    }
    mutating func add(data: Data) {
        data.withUnsafeBytes { add(bytes: $0) }
    }
    var hex: String { String(format: "%016llx", h) }
}

struct Args {
    var stage = ""
    var warmup = 3
    var iters = 20
    var verify = false
    var out = ""
    var width = 2400
    var height = 1600
    var codec = "zstd"
    var payload = 16384
}

func parseArgs() -> Args {
    var a = Args()
    let argv = CommandLine.arguments
    var i = 1
    while i < argv.count {
        let flag = argv[i]
        if flag == "--verify" { a.verify = true; i += 1; continue }
        if i + 1 < argv.count {
            let value = argv[i + 1]
            switch flag {
            case "--stage": a.stage = value
            case "--warmup": a.warmup = Int(value) ?? a.warmup
            case "--iters": a.iters = Int(value) ?? a.iters
            case "--out": a.out = value
            case "--width": a.width = Int(value) ?? a.width
            case "--height": a.height = Int(value) ?? a.height
            case "--codec": a.codec = value
            case "--payload": a.payload = Int(value) ?? a.payload
            default: i += 1; continue
            }
            i += 2
        } else {
            i += 1
        }
    }
    return a
}

func emit(_ stage: String, _ samples: [UInt64], _ digest: Digest, _ bytes: Int, _ note: String) {
    let list = samples.map { String($0) }.joined(separator: ",")
    print("{\"stage\":\"\(stage)\",\"samples_ns\":[\(list)],\"digest\":\"\(digest.hex)\",\"bytes\":\(bytes),\"note\":\"\(note)\"}")
}

func digestBlockMask(_ d: inout Digest, _ m: BlockMask) {
    d.add(UInt64(m.cols)); d.add(UInt64(m.rows)); d.add(UInt64(m.widthPx)); d.add(UInt64(m.heightPx))
    let words = m.benchWords()
    d.add(UInt64(words.count))
    for w in words { d.add(w) }
}

func digestSegmentMask(_ d: inout Digest, _ s: SegmentMask) {
    d.add(UInt64(s.blocksX)); d.add(UInt64(s.height)); d.add(UInt64(s.widthPx))
    let words = s.benchWords()
    d.add(UInt64(words.count))
    for w in words { d.add(w) }
}

func digestCopies(_ d: inout Digest, _ copies: [RegionCopy]) {
    d.add(UInt64(copies.count))
    for c in copies {
        d.add(UInt64(c.sx)); d.add(UInt64(c.sy)); d.add(UInt64(c.dx)); d.add(UInt64(c.dy))
        d.add(UInt64(c.w)); d.add(UInt64(c.h))
    }
}

func makeBgra(_ w: Int, _ h: Int, _ variant: UInt32, _ shift: UInt32, _ seed: UInt32) -> (CVPixelBuffer, IOSurface) {
    let attrs: [CFString: Any] = [
        kCVPixelBufferPixelFormatTypeKey: kCVPixelFormatType_32BGRA,
        kCVPixelBufferWidthKey: w,
        kCVPixelBufferHeightKey: h,
        kCVPixelBufferIOSurfacePropertiesKey: [:] as CFDictionary,
        kCVPixelBufferMetalCompatibilityKey: true,
    ]
    var pb: CVPixelBuffer?
    let st = CVPixelBufferCreate(kCFAllocatorDefault, w, h, kCVPixelFormatType_32BGRA, attrs as CFDictionary, &pb)
    precondition(st == kCVReturnSuccess && pb != nil, "BGRA buffer")
    CVPixelBufferLockBaseAddress(pb!, [])
    let base = CVPixelBufferGetBaseAddress(pb!)!.assumingMemoryBound(to: UInt8.self)
    let stride = CVPixelBufferGetBytesPerRow(pb!)
    sc_fill_bgra(base, stride * h, stride, UInt32(w), UInt32(h), variant, shift, seed)
    CVPixelBufferUnlockBaseAddress(pb!, [])
    let surf = CVPixelBufferGetIOSurface(pb!)!.takeUnretainedValue()
    return (pb!, surf)
}

func makeNv12(_ w: Int, _ h: Int, _ variant: UInt32, _ shift: UInt32, _ seed: UInt32) -> CVPixelBuffer {
    let attrs: [CFString: Any] = [
        kCVPixelBufferPixelFormatTypeKey: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
        kCVPixelBufferWidthKey: w,
        kCVPixelBufferHeightKey: h,
        kCVPixelBufferIOSurfacePropertiesKey: [:] as CFDictionary,
    ]
    var pb: CVPixelBuffer?
    let st = CVPixelBufferCreate(kCFAllocatorDefault, w, h, kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, attrs as CFDictionary, &pb)
    precondition(st == kCVReturnSuccess && pb != nil, "NV12 buffer")
    CVPixelBufferLockBaseAddress(pb!, [])
    let ybase = CVPixelBufferGetBaseAddressOfPlane(pb!, 0)!.assumingMemoryBound(to: UInt8.self)
    let uvbase = CVPixelBufferGetBaseAddressOfPlane(pb!, 1)!.assumingMemoryBound(to: UInt8.self)
    let ystride = CVPixelBufferGetBytesPerRowOfPlane(pb!, 0)
    let uvstride = CVPixelBufferGetBytesPerRowOfPlane(pb!, 1)
    sc_fill_nv12(ybase, ystride * h, ystride, uvbase, uvstride * (h / 2), uvstride,
                 UInt32(w), UInt32(h), variant, shift, seed)
    CVPixelBufferUnlockBaseAddress(pb!, [])
    return pb!
}

func makeRgb(_ w: Int, _ h: Int, _ variant: UInt32, _ seed: UInt32) -> [UInt8] {
    var out = [UInt8](repeating: 0, count: w * h * 3)
    out.withUnsafeMutableBufferPointer { buf in
        sc_fill_rgb24(buf.baseAddress!, buf.count, w * 3, UInt32(w), UInt32(h), variant, seed)
    }
    return out
}

func packRects(_ w: Int, _ h: Int, full: Bool) -> [PixelRect] {
    var out: [PixelRect] = []
    if full {
        let rows = (h + 63) / 64
        for r in 0..<rows {
            let y = r * 64
            let hh = min(64, h - y)
            out.append(PixelRect(0, y, w, hh))
        }
        return out
    }
    let cols4 = w / 4
    let rows4 = h / 4
    for i in 0..<8 {
        let cx = (i % 4) * cols4
        let cy = (i / 4) * rows4 + 64
        let ww = min(cols4, 320)
        let hh = min(rows4, 96)
        let xx = cx + ww > w ? w - ww : cx
        let yy = cy + hh > h ? h - hh : cy
        out.append(PixelRect(xx, yy, ww, hh))
    }
    return out
}

func plannerMask(cols: Int, rows: Int, w: Int, h: Int, t: UInt64) -> BlockMask {
    var mask = BlockMask(cols: cols, rows: rows, widthPx: w, heightPx: h)
    let winCols = min(6, cols)
    let winRows = min(3, rows)
    let baseCol = Int((t / 2) % UInt64(cols - winCols + 1))
    let baseRow = 2 % (rows - winRows + 1)
    for r in 0..<winRows {
        for c in 0..<winCols {
            mask.set(index: (baseRow + r) * cols + baseCol + c)
        }
    }
    if (t / 7) % 2 == 0 { mask.set(index: cols + 1) }
    if t % 90 == 0 {
        for br in 0..<min(8, rows) {
            for bc in 0..<min(12, cols) {
                mask.set(index: br * cols + bc)
            }
        }
    }
    return mask
}

func plannerConfig(cols: Int, rows: Int) -> RegionPlannerConfig {
    var cfg = RegionPlannerConfig()
    cfg.hotMin = 5
    cfg.settleUs = 100_000
    cfg.budgetBytes = 262_144
    cfg.videoBytesPerBlock = nil
    cfg.hotBlocksMax = cols * rows * 2 / 5
    cfg.exclusive = true
    cfg.stickyMin = 16
    return cfg
}

func codecNamed(_ name: String) -> RegionCodec? {
    switch name {
    case "raw": return .raw
    case "lz4": return .lz4
    case "zstd": return .zstd
    default: return nil
    }
}

func runRegionDiff(_ a: Args) {
    guard let gpu = RegionGPU(width: a.width, height: a.height) else { fatalError("no gpu") }
    let (_, surfA) = makeBgra(a.width, a.height, 0, 0, 7)
    let (_, surfB) = makeBgra(a.width, a.height, 1, 32, 7)
    let full = [PixelRect(0, 0, a.width, a.height)]
    gpu.commit(surfA, rects: full)
    let cols = (a.width + 63) / 64
    let rows = (a.height + 63) / 64
    var samples: [UInt64] = []
    var last = BlockMask(cols: cols, rows: rows, widthPx: a.width, heightPx: a.height)
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        last = gpu.changedBlocks(surfB)
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
    }
    var d = Digest()
    digestBlockMask(&d, last)
    var count = 0
    last.forEachSetIndex { _ in count += 1 }
    emit(a.stage, samples, d, count, "changed blocks")
}

func runCopyDetect(_ a: Args, steady: Bool) {
    guard let gpu = RegionGPU(width: a.width, height: a.height) else { fatalError("no gpu") }
    let (_, surfA) = makeBgra(a.width, a.height, 0, 0, 7)
    let (_, surfB) = makeBgra(a.width, a.height, 1, 32, 7)
    let full = [PixelRect(0, 0, a.width, a.height)]
    let cols = (a.width + 63) / 64
    let rows = (a.height + 63) / 64
    let planner = RegionPlanner(blocksX: cols, blocksY: rows, config: plannerConfig(cols: cols, rows: rows))
    let previous: RegionCopyDetect.Previous? = steady
        ? RegionCopyDetect.Previous(shift: (dx: 0, dy: 32), ratio: 0.9) : nil
    var samples: [UInt64] = []
    var lastResult: RegionCopyDetect.Result?
    for t in 0..<(a.warmup + a.iters) {
        gpu.commit(surfA, rects: full)
        let input = gpu.changedSegments(surfB)
        let t0 = nowNs()
        let result = RegionCopyDetect.detect(
            surface: surfB, segments: input, gpu: gpu, planner: planner,
            canvasW: a.width, canvasH: a.height, previous: previous
        )
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
        lastResult = result
    }
    let result = lastResult!
    var d = Digest()
    digestCopies(&d, result.copies)
    d.add(result.shift != nil ? 1 : 0)
    d.add(result.shift?.dx ?? 0)
    d.add(result.shift?.dy ?? 0)
    d.add(result.verifies)
    d.add(result.applyFailed ? 1 : 0)
    digestSegmentMask(&d, result.segments)
    digestBlockMask(&d, result.changed)
    emit(a.stage, samples, d, result.copies.count, "copy detect")
}

func runPack(_ a: Args, full: Bool) {
    guard let gpu = RegionGPU(width: a.width, height: a.height) else { fatalError("no gpu") }
    let (_, surf) = makeBgra(a.width, a.height, 1, 0, 7)
    let rects = packRects(a.width, a.height, full: full)
    var expected = 0
    for r in rects { expected += r.width * r.height * 3 }
    var samples: [UInt64] = []
    var lastRaw = UnsafeRawBufferPointer(start: nil, count: 0)
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        lastRaw = gpu.packAndCommit(surf, rects: rects, alsoCommit: [])
        let dt = nowNs() - t0
        if lastRaw.count != expected { print("pack length mismatch \(lastRaw.count) \(expected)") }
        if t >= a.warmup { samples.append(dt) }
    }
    var d = Digest()
    d.add(bytes: lastRaw)
    d.add(UInt64(lastRaw.count))
    emit(a.stage, samples, d, lastRaw.count, "packed RGB24")
}

func runPlanner(_ a: Args) {
    let cols = (a.width + 63) / 64
    let rows = (a.height + 63) / 64
    let planner = RegionPlanner(blocksX: cols, blocksY: rows, config: plannerConfig(cols: cols, rows: rows))
    var samples: [UInt64] = []
    var d = Digest()
    func count(_ m: BlockMask) -> Int { var n = 0; m.forEachSetIndex { _ in n += 1 }; return n }
    for t in 0..<(a.warmup + a.iters) {
        let mask = plannerMask(cols: cols, rows: rows, w: a.width, h: a.height, t: UInt64(t))
        let nowUs = Int64(UInt64(t) * 16_667)
        let t0 = nowNs()
        let split = planner.observe(mask, nowUs: nowUs)
        let hotN = count(split.hotNew)
        let coldN = count(split.cold)
        let decision = planner.decide(
            sticky: split.sticky, hotNew: split.hotNew, hotNewBytes: hotN * 24,
            cold: split.cold, coldBytes: coldN * 48
        )
        planner.commit(lossless: decision.lossless, video: decision.video)
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            digestBlockMask(&d, split.sticky)
            digestBlockMask(&d, split.hotNew)
            digestBlockMask(&d, split.cold)
            digestBlockMask(&d, decision.lossless)
            digestBlockMask(&d, decision.video)
        }
    }
    emit(a.stage, samples, d, samples.count, "planner observe+decide+commit")
}

func runPlannerSettle(_ a: Args) {
    let cols = (a.width + 63) / 64
    let rows = (a.height + 63) / 64
    let planner = RegionPlanner(blocksX: cols, blocksY: rows, config: plannerConfig(cols: cols, rows: rows))
    let warmMask = plannerMask(cols: cols, rows: rows, w: a.width, h: a.height, t: 0)
    let split = planner.observe(warmMask, nowUs: 0)
    let decision = planner.decide(sticky: split.sticky, hotNew: split.hotNew, hotNewBytes: 0, cold: split.cold, coldBytes: 0)
    planner.commit(lossless: decision.lossless, video: split.hotNew)
    var samples: [UInt64] = []
    var d = Digest()
    var last = BlockMask(cols: cols, rows: rows, widthPx: a.width, heightPx: a.height)
    for t in 0..<(a.warmup + a.iters) {
        let nowUs = Int64(200_000 + UInt64(t) * 16_667)
        let t0 = nowNs()
        last = planner.settleDue(nowUs: nowUs)
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            digestBlockMask(&d, last)
        }
    }
    var count = 0
    last.forEachSetIndex { _ in count += 1 }
    emit(a.stage, samples, d, count, "planner settle_due")
}

func runCompress(_ a: Args) {
    guard let codec = codecNamed(a.codec) else { fatalError("bad codec") }
    let rgb = makeRgb(a.width, a.height, 1, 7)
    let queue = DispatchQueue(label: "stage.regions", qos: .userInteractive)
    var samples: [UInt64] = []
    var lastChunks: [RegionChunk] = []
    let slice = rgb.withUnsafeBytes { UnsafeRawBufferPointer($0) }
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let chunks: [RegionChunk] = queue.sync {
            (try? RegionWire.compress(slice, codec: codec, chunkRawBytes: RegionWire.hostChunkRawBytes)) ?? []
        }
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
        lastChunks = chunks
    }
    var d = Digest()
    var total = 0
    for chunk in lastChunks {
        total += chunk.comp.count
        if let decoded = RegionWire.decodeChunk(chunk, codec: codec) {
            d.add(data: decoded)
            if ProcessInfo.processInfo.environment["SC_DEBUG"] != nil {
                FileHandle.standardError.write("chunk raw=\(chunk.rawLen) comp=\(chunk.comp.count) dec=\(decoded.count)\n".data(using: .utf8)!)
            }
        } else if ProcessInfo.processInfo.environment["SC_DEBUG"] != nil {
            FileHandle.standardError.write("chunk raw=\(chunk.rawLen) comp=\(chunk.comp.count) DECODE FAIL\n".data(using: .utf8)!)
        }
    }
    d.add(UInt64(lastChunks.reduce(0) { $0 + $1.rawLen }))
    emit(a.stage, samples, d, total, "compressed bytes; digest is decoded RGB")
}

func runMessageBuild(_ a: Args) {
    let copies = [
        RegionCopy(sx: 0, sy: 0, dx: 0, dy: 32, w: 2400, h: 1400),
        RegionCopy(sx: 64, sy: 100, dx: 64, dy: 132, w: 640, h: 320),
    ]
    let rects = [
        RegionRect(0, 0, 2400, 32),
        RegionRect(64, 64, 512, 128),
        RegionRect(640, 64, 512, 128),
        RegionRect(0, 256, 2400, 64),
        RegionRect(128, 384, 768, 192),
        RegionRect(1024, 384, 768, 192),
    ]
    var comp = [UInt8](repeating: 0, count: 2304)
    comp.withUnsafeMutableBufferPointer { buf in sc_fill_bytes(buf.baseAddress!, buf.count, 11) }
    let chunks = [
        RegionChunk(rawLen: 262_144, comp: Data(comp[0..<2048])),
        RegionChunk(rawLen: 4096, comp: Data(comp[2048..<2304])),
    ]
    var samples: [UInt64] = []
    var d = Digest()
    var lastLen = 0
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let payload = RegionWire.payload(
            ptsMicros: 123_456_789, flags: 0x02, codec: .zstd, copies: copies, rects: rects, chunks: chunks
        )
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            d.add(data: payload)
        }
        lastLen = payload.count
    }
    emit(a.stage, samples, d, lastLen, "REGION message bytes")
}

func runRefresh(_ a: Args) {
    guard let gpu = RegionGPU(width: a.width, height: a.height) else { fatalError("no gpu") }
    let (_, surf) = makeBgra(a.width, a.height, 1, 0, 7)
    let rows = (a.height + 63) / 64
    var rects: [PixelRect] = []
    for row in 0..<rows {
        let y = row * 64
        rects.append(PixelRect(0, y, a.width, min(64, a.height - y)))
    }
    let queue = DispatchQueue(label: "stage.regions", qos: .userInteractive)
    var samples: [UInt64] = []
    var lastChunks: [RegionChunk] = []
    var lastLen = 0
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let raw = gpu.packAndCommit(surf, rects: rects, alsoCommit: [])
        let chunks: [RegionChunk] = queue.sync {
            (try? RegionWire.compress(raw, codec: .zstd, chunkRawBytes: RegionWire.hostChunkRawBytes)) ?? []
        }
        let payload = RegionWire.payload(
            ptsMicros: 999, flags: 0x01, codec: .zstd, copies: [],
            rects: rects.map(RegionRect.init), chunks: chunks
        )
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
        lastChunks = chunks
        lastLen = payload.count
    }
    var d = Digest()
    for chunk in lastChunks {
        if let decoded = RegionWire.decodeChunk(chunk, codec: .zstd) { d.add(data: decoded) }
    }
    d.add(UInt64(lastChunks.reduce(0) { $0 + $1.rawLen }))
    d.add(UInt64(rects.count))
    for r in rects { d.add(UInt64(r.x)); d.add(UInt64(r.y)); d.add(UInt64(r.width)); d.add(UInt64(r.height)) }
    emit(a.stage, samples, d, lastLen, "refresh pack+compress+message; digest decoded RGB+rects")
}

func runSettle(_ a: Args) {
    guard let gpu = RegionGPU(width: a.width, height: a.height) else { fatalError("no gpu") }
    let (_, surf) = makeBgra(a.width, a.height, 1, 0, 7)
    let cols = (a.width + 63) / 64
    let rows = (a.height + 63) / 64
    var mask = BlockMask(cols: cols, rows: rows, widthPx: a.width, heightPx: a.height)
    var r = 0
    while r < rows {
        let c = (r * 7) % cols
        for k in 0..<2 where c + k < cols { mask.set(index: r * cols + c + k) }
        r += 3
    }
    let rects = mask.mergedRects().map { PixelRect($0) }
    let queue = DispatchQueue(label: "stage.regions", qos: .userInteractive)
    var samples: [UInt64] = []
    var lastChunks: [RegionChunk] = []
    var lastLen = 0
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let raw = gpu.packAndCommit(surf, rects: rects, alsoCommit: [])
        let chunks: [RegionChunk] = queue.sync {
            (try? RegionWire.compress(raw, codec: .zstd, chunkRawBytes: RegionWire.hostChunkRawBytes)) ?? []
        }
        let payload = RegionWire.payload(
            ptsMicros: 555, flags: 0, codec: .zstd, copies: [],
            rects: rects.map(RegionRect.init), chunks: chunks
        )
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
        lastChunks = chunks
        lastLen = payload.count
    }
    var d = Digest()
    for chunk in lastChunks {
        if let decoded = RegionWire.decodeChunk(chunk, codec: .zstd) { d.add(data: decoded) }
    }
    d.add(UInt64(lastChunks.reduce(0) { $0 + $1.rawLen }))
    digestBlockMask(&d, mask)
    emit(a.stage, samples, d, lastLen, "settle pack+compress+message; digest decoded RGB+mask")
}

func digestBlockRects(_ d: inout Digest, _ rects: [BlockRect]) {
    d.add(UInt64(rects.count))
    for r in rects {
        d.add(UInt64(r.colStart)); d.add(UInt64(r.colEnd)); d.add(UInt64(r.rowStart)); d.add(UInt64(r.rowEnd))
        d.add(UInt64(r.x)); d.add(UInt64(r.y)); d.add(UInt64(r.width)); d.add(UInt64(r.height))
    }
}

func dirtyRectsA() -> [CGRect] {
    [CGRect(x: 0, y: 0, width: 640, height: 128),
     CGRect(x: 1024, y: 256, width: 512, height: 320),
     CGRect(x: 200, y: 600, width: 300, height: 200)]
}

func dirtyRectsB() -> [CGRect] {
    [CGRect(x: 64, y: 64, width: 128, height: 128),
     CGRect(x: 1500, y: 900, width: 600, height: 400)]
}

func runBlockMasks(_ a: Args) {
    let tracker = StillTracker(widthPx: a.width, heightPx: a.height, isLoopback: true, now: 0)
    let ra = dirtyRectsA()
    let rb = dirtyRectsB()
    var samples: [UInt64] = []
    var d = Digest()
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        var mask = tracker.mask(forDirtyRects: ra, unknown: false)
        var count = 0
        mask.forEachSetIndex { _ in count += 1 }
        let merged = mask.mergedRects(maxBlockRows: 5)
        let other = tracker.mask(forDirtyRects: rb, unknown: false)
        mask.formUnion(other)
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            digestBlockMask(&d, mask)
            d.add(UInt64(count))
            digestBlockRects(&d, merged)
        }
    }
    emit(a.stage, samples, d, 0, "dirty mask + merged rects + union")
}

func runStillsReady(_ a: Args) {
    let tracker = StillTracker(widthPx: a.width, heightPx: a.height, isLoopback: true, now: 0)
    let ra = dirtyRectsA()
    let mask = tracker.mask(forDirtyRects: ra, unknown: false)
    tracker.markDirty(mask, now: 0)
    var samples: [UInt64] = []
    var d = Digest()
    var bytes = 0
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let outcome = tracker.readyRects(now: 0.3, quietSeconds: 0.2, maxBlockRows: 5)
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            if let pair = outcome {
                digestBlockRects(&d, pair.rects)
                d.add(pair.snapshotEpoch)
                bytes = pair.rects.count
            } else {
                d.add(0xFFFF_FFFF)
            }
        }
    }
    emit(a.stage, samples, d, bytes, "ready still rects")
}

func pngBlockRect(_ x: Int, _ y: Int, _ w: Int, _ h: Int) -> BlockRect {
    BlockRect(colStart: x / 64, colEnd: (x + w + 63) / 64, rowStart: y / 64, rowEnd: (y + h + 63) / 64,
              x: x, y: y, width: w, height: h)
}

func stillsRects(_ w: Int, _ h: Int, mode: Int) -> [BlockRect] {
    if mode == 0 { return [pngBlockRect(0, 0, w, min(320, h))] }
    var out: [BlockRect] = []
    if mode == 1 {
        for i in 0..<4 {
            let x = i * 512
            if x + 512 <= w { out.append(pngBlockRect(x, 128, 512, 256)) }
        }
        return out
    }
    if mode == 2 {
        for i in 0..<16 {
            let x = (i % 4) * 384
            let y = (i / 4) * 256
            if x + 384 <= w && y + 256 <= h { out.append(pngBlockRect(x, y, 384, 256)) }
        }
        return out
    }
    if mode == 4 {
        let rows = (h + 63) / 64
        for i in 0..<rows {
            let y = i * 64
            out.append(pngBlockRect(0, y, w, min(64, h - y)))
        }
        return out
    }
    if mode == 5 {
        for i in 0..<32 {
            let x = (i % 4) * 384
            let y = (i / 4) * 192
            if x + 384 <= w && y + 192 <= h { out.append(pngBlockRect(x, y, 384, 192)) }
        }
        return out
    }
    if mode == 6 {
        for i in 0..<64 {
            let x = (i % 8) * 256
            let y = (i / 8) * 128
            if x + 256 <= w && y + 128 <= h { out.append(pngBlockRect(x, y, 256, 128)) }
        }
        return out
    }
    return [pngBlockRect(0, 0, w, h)]
}

func makeBgraBytes(_ w: Int, _ h: Int, _ variant: UInt32, _ seed: UInt32) -> [UInt8] {
    var out = [UInt8](repeating: 0, count: w * h * 4)
    out.withUnsafeMutableBufferPointer { buf in
        sc_fill_bgra(buf.baseAddress!, buf.count, w * 4, UInt32(w), UInt32(h), variant, 0, seed)
    }
    return out
}

func bgraImage(_ bgra: [UInt8], _ w: Int, _ h: Int) -> CGImage {
    let data = Data(bgra)
    let provider = CGDataProvider(data: data as CFData)!
    let space = CGColorSpace(name: CGColorSpace.sRGB)!
    let info = CGBitmapInfo(rawValue: CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.premultipliedFirst.rawValue)
    return CGImage(width: w, height: h, bitsPerComponent: 8, bitsPerPixel: 32, bytesPerRow: w * 4,
                   space: space, bitmapInfo: info, provider: provider, decode: nil,
                   shouldInterpolate: false, intent: .defaultIntent)!
}

func runStillsPng(_ a: Args, mode: Int) {
    let bgra = makeBgraBytes(a.width, a.height, 1, 7)
    let cg = bgraImage(bgra, a.width, a.height)
    let rects = stillsRects(a.width, a.height, mode: mode)
    var samples: [UInt64] = []
    var lastPngs: [Data] = []
    var bytes = 0
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let pngs = StillTracker.encodePNGs(image: cg, rects: rects)
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
        bytes = 0
        lastPngs = []
        for item in pngs {
            bytes += item.png.count
            lastPngs.append(item.png)
        }
    }
    if a.verify {
        for (i, png) in lastPngs.enumerated() {
            let path = lastPngs.count == 1 ? a.out : "\(a.out).\(i)"
            try? png.write(to: URL(fileURLWithPath: path))
        }
    }
    var d = Digest()
    d.add(bgra)
    d.add(UInt64(rects.count))
    emit(a.stage, samples, d, bytes, "PNG encode; digest is source BGRA")
}

func runStillsDeflate(_ a: Args) {
    let rgb = makeRgb(a.width, a.height, 1, 7)
    var samples: [UInt64] = []
    var lastOut = Data()
    for t in 0..<(a.warmup + a.iters) {
        let bound = rgb.count + rgb.count / 255 + 64
        var out = [UInt8](repeating: 0, count: bound)
        let t0 = nowNs()
        let written = rgb.withUnsafeBytes { src -> Int in
            out.withUnsafeMutableBytes { dst in
                compression_encode_buffer(dst.baseAddress!.assumingMemoryBound(to: UInt8.self), bound,
                                          src.baseAddress!.assumingMemoryBound(to: UInt8.self), rgb.count,
                                          nil, COMPRESSION_ZLIB)
            }
        }
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
        lastOut = Data(out[0..<max(0, written)])
    }
    var decoded = [UInt8](repeating: 0, count: rgb.count)
    let decodedCount = lastOut.withUnsafeBytes { src -> Int in
        decoded.withUnsafeMutableBufferPointer { dst in
            compression_decode_buffer(dst.baseAddress!, rgb.count, src.baseAddress!.assumingMemoryBound(to: UInt8.self),
                                      lastOut.count, nil, COMPRESSION_ZLIB)
        }
    }
    var d = Digest()
    d.add(Array(decoded[0..<max(0, decodedCount)]))
    d.add(UInt64(decodedCount))
    emit(a.stage, samples, d, lastOut.count, "zlib deflate level 3; digest is decoded bytes")
}

func tileDirtyRects() -> [CGRect] {
    [CGRect(x: 0, y: 0, width: 300, height: 200),
     CGRect(x: 900, y: 500, width: 200, height: 150),
     CGRect(x: 2300, y: 1500, width: 50, height: 50)]
}

func runTilesMask(_ a: Args) {
    let cutter = TileCutter(width: a.width, height: a.height, tilesX: 2, tilesY: 2)!
    let rects = tileDirtyRects()
    var samples: [UInt64] = []
    var mask: UInt8 = 0
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        mask = cutter.mask(forDirtyRects: rects)
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
    }
    var d = Digest()
    d.add(UInt64(mask))
    emit(a.stage, samples, d, Int(mask), "tile dirty mask")
}

func digestTileBuffer(_ d: inout Digest, _ buffer: CVPixelBuffer, width: Int, height: Int) {
    CVPixelBufferLockBaseAddress(buffer, .readOnly)
    defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
    for plane in 0..<2 {
        guard let base = CVPixelBufferGetBaseAddressOfPlane(buffer, plane) else { continue }
        let stride = CVPixelBufferGetBytesPerRowOfPlane(buffer, plane)
        let rows = CVPixelBufferGetHeightOfPlane(buffer, plane)
        let rowBytes = plane == 0 ? width : width
        let ptr = base.assumingMemoryBound(to: UInt8.self)
        for row in 0..<rows {
            d.add(bytes: UnsafeRawBufferPointer(start: ptr + row * stride, count: rowBytes))
        }
    }
}

func runTilesCut(_ a: Args) {
    let cutter = TileCutter(width: a.width, height: a.height, tilesX: 2, tilesY: 2)!
    let source = makeNv12(a.width, a.height, 1, 0, 7)
    var samples: [UInt64] = []
    var lastCopies: [(index: Int, buffer: CVPixelBuffer)] = []
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let res = cutter.cut(source, mask: cutter.fullMask)
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
        if let res { lastCopies = res.copies.sorted { $0.index < $1.index } } else { lastCopies = [] }
    }
    var d = Digest()
    var bytes = 0
    for item in lastCopies {
        digestTileBuffer(&d, item.buffer, width: cutter.tileWidth, height: cutter.tileHeight)
        bytes += cutter.tileWidth * cutter.tileHeight * 3 / 2
    }
    emit(a.stage, samples, d, bytes, "cut 4 NV12 tiles")
}

func runTilesCompare(_ a: Args) {
    let cutter = TileCutter(width: a.width, height: a.height, tilesX: 2, tilesY: 2)!
    let sourceA = makeNv12(a.width, a.height, 0, 0, 7)
    let sourceB = makeNv12(a.width, a.height, 0, 0, 7)
    var samples: [UInt64] = []
    var lastMask: UInt8 = 0
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let res = cutter.cut(sourceB, mask: cutter.fullMask, previous: sourceA, requiredMask: 0)
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
        lastMask = res?.mask ?? 0
    }
    var d = Digest()
    d.add(UInt64(lastMask))
    emit(a.stage, samples, d, Int(lastMask), "compare 4 equal tiles")
}

func runTilesSkip(_ a: Args) {
    let cutter = TileCutter(width: a.width, height: a.height, tilesX: 2, tilesY: 2)!
    let sourceA = makeNv12(a.width, a.height, 0, 0, 7)
    let sourceB = makeNv12(a.width, a.height, 1, 0, 7)
    var samples: [UInt64] = []
    var lastMask: UInt8 = 0
    var lastCopies: [(index: Int, buffer: CVPixelBuffer)] = []
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let res = cutter.cut(sourceB, mask: cutter.fullMask, previous: sourceA, requiredMask: 0)
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
        if let res {
            lastMask = res.mask
            lastCopies = res.copies.sorted { $0.index < $1.index }
        } else {
            lastMask = 0
            lastCopies = []
        }
    }
    var d = Digest()
    d.add(UInt64(lastMask))
    emit(a.stage, samples, d, Int(lastMask), "compare 4 tiles + cut changed")
}

final class SampleSink {
    var data = Data()
    var keyframe = false
    var dropped = false
    let sem = DispatchSemaphore(value: 0)
}

func makeEncoder(_ w: Int, _ h: Int, _ queue: DispatchQueue, bitrate: Double) -> Encoder {
    return Encoder(width: w, height: h, fps: 60, bitrateMbps: bitrate, queue: queue,
                   highQualityBitrateMbps: nil, maxAllowedFrameQP: 36)!
}

func runEncode(_ a: Args, scaled: Bool) {
    let callbackQueue = DispatchQueue(label: "stage.encode.callback", qos: .userInteractive)
    let encodeQueue = DispatchQueue(label: "stage.encode.work", qos: .userInteractive)
    let encoder = makeEncoder(a.width, a.height, callbackQueue, bitrate: 50)
    let source: CVPixelBuffer = scaled ? makeBgra(2400, 1600, 1, 0, 7).0 : makeNv12(a.width, a.height, 1, 0, 7)
    let scaler: Scaler? = scaled ? Scaler(width: a.width, height: a.height) : nil
    var samples: [UInt64] = []
    var d = Digest()
    var bytes = 0
    for t in 0..<(a.warmup + a.iters) {
        let sink = SampleSink()
        encoder.onSample = { data, key, _ in sink.data = data; sink.keyframe = key; sink.sem.signal() }
        encoder.onDrop = { _ in sink.dropped = true; sink.sem.signal() }
        encoder.onError = { _ in sink.dropped = true; sink.sem.signal() }
        let pts = CMTime(value: Int64(t * 16_667), timescale: 1_000_000)
        let force = t == 0
        let t0 = nowNs()
        if let scaler {
            encodeQueue.async {
                if let scaledBuffer = scaler.scale(source) {
                    encoder.encode(scaledBuffer, pts: pts, forceKeyframe: force, highQuality: false)
                } else {
                    sink.dropped = true
                    sink.sem.signal()
                }
            }
        } else {
            encodeQueue.async {
                encoder.encode(source, pts: pts, forceKeyframe: force, highQuality: false)
            }
        }
        sink.sem.wait()
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            if sink.dropped {
                d.add(UInt64(0xFFFF_FFFF))
            } else {
                d.add(data: sink.data)
                d.add(sink.keyframe ? 1 : 0)
            }
        }
        bytes = sink.data.count
    }
    emit(a.stage, samples, d, bytes, scaled ? "scaled H.264 submit to output" : "H.264 submit to output")
    encoder.invalidate()
}

final class TileCollector {
    let lock = NSLock()
    var datas: [Data]
    var keys: [Bool]
    var dropped: [Bool]
    var done = 0
    let sem = DispatchSemaphore(value: 0)
    init(count: Int) {
        datas = Array(repeating: Data(), count: count)
        keys = Array(repeating: false, count: count)
        dropped = Array(repeating: false, count: count)
    }
    func finish(_ index: Int, _ data: Data, _ key: Bool, dropped: Bool) {
        lock.lock()
        datas[index] = data
        keys[index] = key
        if dropped { self.dropped[index] = true }
        done += 1
        let complete = done == datas.count
        lock.unlock()
        if complete { sem.signal() }
    }
}

func runTileEncode(_ a: Args) {
    let callbackQueue = DispatchQueue(label: "stage.tile.callback", qos: .userInteractive)
    let cutter = TileCutter(width: 2400, height: 1600, tilesX: 2, tilesY: 2)!
    var encoders: [Encoder] = []
    var queues: [DispatchQueue] = []
    for i in 0..<4 {
        encoders.append(makeEncoder(1200, 800, callbackQueue, bitrate: 12.5))
        queues.append(DispatchQueue(label: "stage.tile.work.\(i)", qos: .userInteractive))
    }
    let source = makeNv12(2400, 1600, 1, 0, 7)
    var samples: [UInt64] = []
    var d = Digest()
    var bytes = 0
    for t in 0..<(a.warmup + a.iters) {
        let collector = TileCollector(count: 4)
        for i in 0..<4 {
            let encoder = encoders[i]
            encoder.onSample = { data, key, _ in collector.finish(i, data, key, dropped: false) }
            encoder.onDrop = { _ in collector.finish(i, Data(), false, dropped: true) }
            encoder.onError = { _ in collector.finish(i, Data(), false, dropped: true) }
        }
        let pts = CMTime(value: Int64(t * 16_667), timescale: 1_000_000)
        let force = t == 0
        let t0 = nowNs()
        guard let cut = cutter.cut(source, mask: cutter.fullMask) else { fatalError("cut") }
        for item in cut.copies {
            let index = item.index
            let buffer = item.buffer
            queues[index].async {
                encoders[index].encode(buffer, pts: pts, forceKeyframe: force, highQuality: false)
            }
        }
        collector.sem.wait()
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            collector.lock.lock()
            let datas = collector.datas
            let keys = collector.keys
            let dropped = collector.dropped
            collector.lock.unlock()
            bytes = 0
            for i in 0..<4 {
                if dropped[i] { d.add(0xFFFF_FFFF) } else { d.add(data: datas[i]); d.add(keys[i] ? 1 : 0) }
                bytes += datas[i].count
            }
        }
    }
    emit(a.stage, samples, d, bytes, "4 tile H.264 submit to output")
    encoders.forEach { $0.invalidate() }
}

func queryQos() -> UInt32 {
    var qos = qos_class_t(rawValue: 0)
    var relpri: Int32 = 0
    pthread_get_qos_class_np(pthread_self(), &qos, &relpri)
    return qos.rawValue
}

func runEncodeProperties(_ a: Args) {
    let callbackQueue = DispatchQueue(label: "stage.encode.callback", qos: .userInteractive)
    let encoder = makeEncoder(a.width, a.height, callbackQueue, bitrate: 50)
    for line in encoder.benchProperties().split(separator: "\n", omittingEmptySubsequences: true) {
        print("PROP \(line)")
    }
    print("PROP qos=\(queryQos())")
    encoder.invalidate()
}

func runContentProbe(_ a: Args, refresh: Bool) {
    let fa = makeNv12(a.width, a.height, 0, 0, 7)
    let fb = makeNv12(a.width, a.height, 1, 0, 7)
    let probe = ContentProbe(width: a.width, height: a.height)
    var samples: [UInt64] = []
    var d = Digest()
    var bytes = 0
    if refresh {
        for t in 0..<(a.warmup + a.iters) {
            let buf = t % 2 == 0 ? fa : fb
            let t0 = nowNs()
            probe.refresh(buf)
            let dt = nowNs() - t0
            if t >= a.warmup {
                samples.append(dt)
                d.add(1)
            }
        }
    } else {
        _ = probe.changedRects(fa)
        for t in 0..<(a.warmup + a.iters) {
            let buf = t % 2 == 0 ? fb : fa
            let t0 = nowNs()
            let rects = probe.changedRects(buf)
            let dt = nowNs() - t0
            if t >= a.warmup {
                samples.append(dt)
                if let rects {
                    d.add(UInt64(rects.count))
                    for r in rects {
                        d.add(Int(r.origin.x.rounded()))
                        d.add(Int(r.origin.y.rounded()))
                        d.add(Int(r.size.width.rounded()))
                        d.add(Int(r.size.height.rounded()))
                    }
                    bytes = rects.count
                } else {
                    d.add(0xFFFF_FFFF)
                }
            }
        }
    }
    emit(a.stage, samples, d, bytes, "content probe")
}

func digestNv12(_ d: inout Digest, _ buffer: CVPixelBuffer) -> Int {
    CVPixelBufferLockBaseAddress(buffer, .readOnly)
    defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
    var total = 0
    for plane in 0..<2 {
        guard let base = CVPixelBufferGetBaseAddressOfPlane(buffer, plane) else { continue }
        let stride = CVPixelBufferGetBytesPerRowOfPlane(buffer, plane)
        let rows = CVPixelBufferGetHeightOfPlane(buffer, plane)
        let width = CVPixelBufferGetWidthOfPlane(buffer, plane)
        let bytesPerPixel = plane == 0 ? 1 : 2
        let rowBytes = width * bytesPerPixel
        let ptr = base.assumingMemoryBound(to: UInt8.self)
        for row in 0..<rows {
            d.add(bytes: UnsafeRawBufferPointer(start: ptr + row * stride, count: rowBytes))
            total += rowBytes
        }
    }
    return total
}

func runColorConvert(_ a: Args) {
    let source = makeBgra(a.width, a.height, 1, 0, 7).0
    let scaler = Scaler(width: a.width, height: a.height)!
    var samples: [UInt64] = []
    var last: CVPixelBuffer?
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        last = scaler.scale(source)
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
    }
    var d = Digest()
    var bytes = 0
    if let last { bytes = digestNv12(&d, last) }
    emit(a.stage, samples, d, bytes, "VideoToolbox BGRA to 420v at same size")
    scaler.invalidate()
}

final class CursorCapture {
    var payload: Data?
    var sends = 0
}

func parseShapeKey(_ key: String) -> (Int, Int, Int, Int, UInt64)? {
    let parts = key.split(separator: ":")
    guard parts.count == 2 else { return nil }
    let dims = parts[0].split(separator: "@")
    guard dims.count == 2 else { return nil }
    let wh = dims[0].split(separator: "x")
    let hot = dims[1].split(separator: ",")
    guard wh.count == 2, hot.count == 2, let w = Int(wh[0]), let h = Int(wh[1]),
          let hx = Int(hot[0]), let hy = Int(hot[1]) else { return nil }
    let hashValue: UInt64
    if let signed = Int64(parts[1]) {
        hashValue = UInt64(bitPattern: signed)
    } else if let unsigned = UInt64(parts[1]) {
        hashValue = unsigned
    } else {
        return nil
    }
    return (w, h, hx, hy, hashValue)
}

func runCursorPosition(_ a: Args) {
    let cap = CursorCapture()
    let tracker = CursorTracker(displayID: CGMainDisplayID(), streamWidth: a.width) { _, _ in
        cap.sends += 1
    }
    var samples: [UInt64] = []
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        tracker.benchSamplePosition()
        let dt = nowNs() - t0
        if t >= a.warmup { samples.append(dt) }
    }
    var d = Digest()
    d.add(UInt64(cap.sends))
    emit(a.stage, samples, d, cap.sends, "cursor position poll")
}

func runCursorShape(_ a: Args, png: Bool) {
    let cap = CursorCapture()
    let tracker = CursorTracker(displayID: CGMainDisplayID(), streamWidth: a.width) { _, payload in
        cap.payload = payload
    }
    var samples: [UInt64] = []
    var d = Digest()
    var bytes = 0
    var lastPng: Data?
    for t in 0..<(a.warmup + a.iters) {
        if png { tracker.benchResetShapeKey() }
        let t0 = nowNs()
        tracker.benchSampleShape()
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            if let key = tracker.benchShapeKey(), let fields = parseShapeKey(key) {
                d.add(UInt64(fields.0)); d.add(UInt64(fields.1))
                d.add(UInt64(bitPattern: Int64(fields.2))); d.add(UInt64(bitPattern: Int64(fields.3)))
                d.add(fields.4)
                bytes = fields.0 * fields.1 * 4
            } else {
                d.add(0xFFFF_FFFF)
            }
            if png, let payload = cap.payload, payload.count > 4 {
                lastPng = payload.subdata(in: 4..<payload.count)
            }
        }
    }
    if a.verify, png, let pngData = lastPng {
        try? pngData.write(to: URL(fileURLWithPath: a.out))
    }
    emit(a.stage, samples, d, bytes, png ? "cursor shape + PNG" : "cursor shape render+hash")
}

func runEncrypt(_ a: Args) {
    var key = [UInt8](repeating: 0, count: 32)
    for i in 0..<32 { key[i] = UInt8((i * 7 + 3) & 255) }
    let cipher = WireCipher(sendKey: SymmetricKey(data: Data(key)), recvKey: SymmetricKey(data: Data(key)))
    var payload = [UInt8](repeating: 0, count: a.payload)
    payload.withUnsafeMutableBufferPointer { buf in sc_fill_bytes(buf.baseAddress!, buf.count, 5) }
    let payloadData = Data(payload)
    var samples: [UInt64] = []
    var d = Digest()
    var lastLen = 0
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let frame = try! cipher.encrypt(type: Wire.region, payload: payloadData)
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            d.add(data: frame)
        }
        lastLen = frame.count
    }
    emit(a.stage, samples, d, lastLen, "AES-GCM frame")
}

final class PortBox {
    var port: UInt16 = 0
}

final class PeerBox {
    var conn: NWConnection?
    let sem = DispatchSemaphore(value: 0)
}

final class SwiftTcpPair {
    var listener: NWListener!
    var client: NWConnection!
    var peer: NWConnection!
    let listenerQueue = DispatchQueue(label: "stage.nw.listener", qos: .userInteractive)
    let clientQueue = DispatchQueue(label: "stage.nw.client", qos: .userInteractive)
    let peerQueue = DispatchQueue(label: "stage.nw.peer", qos: .userInteractive)
    var stopped = false

    init?() {
        guard let l = try? NWListener(using: .tcp, on: .any) else { return nil }
        listener = l
        let portSem = DispatchSemaphore(value: 0)
        let box = PortBox()
        let peerBox = PeerBox()
        l.stateUpdateHandler = { state in
            if case .ready = state {
                box.port = l.port?.rawValue ?? 0
                portSem.signal()
            }
        }
        l.newConnectionHandler = { conn in
            peerBox.conn = conn
            conn.stateUpdateHandler = { state in
                if case .ready = state { peerBox.sem.signal() }
            }
            conn.start(queue: self.peerQueue)
            self.drain(conn)
        }
        l.start(queue: listenerQueue)
        _ = portSem.wait(timeout: .now() + 5)
        guard box.port != 0 else { return nil }
        let port = NWEndpoint.Port(rawValue: box.port)!
        let c = NWConnection(host: "127.0.0.1", port: port, using: .tcp)
        client = c
        let clientSem = DispatchSemaphore(value: 0)
        c.stateUpdateHandler = { state in
            if case .ready = state { clientSem.signal() }
        }
        c.start(queue: clientQueue)
        _ = clientSem.wait(timeout: .now() + 5)
        _ = peerBox.sem.wait(timeout: .now() + 5)
        guard let p = peerBox.conn else { return nil }
        peer = p
    }

    func drain(_ conn: NWConnection) {
        conn.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [weak self] _, _, _, _ in
            guard let self, !self.stopped else { return }
            self.drain(conn)
        }
    }

    func close() {
        stopped = true
        client.cancel()
        peer.cancel()
        listener.cancel()
    }
}

func runSocketWrite(_ a: Args) {
    guard let pair = SwiftTcpPair() else { fatalError("tcp pair") }
    var payload = [UInt8](repeating: 0, count: a.payload)
    payload.withUnsafeMutableBufferPointer { buf in sc_fill_bytes(buf.baseAddress!, buf.count, 13) }
    let data = Data(payload)
    var samples: [UInt64] = []
    var ok = true
    for t in 0..<(a.warmup + a.iters) {
        let sem = DispatchSemaphore(value: 0)
        var failed = false
        let t0 = nowNs()
        pair.client.send(content: data, contentContext: .defaultMessage, isComplete: false,
                         completion: .contentProcessed { error in
            if error != nil { failed = true }
            sem.signal()
        })
        _ = sem.wait(timeout: .now() + 5)
        let dt = nowNs() - t0
        if failed { ok = false }
        if t >= a.warmup { samples.append(dt) }
    }
    pair.close()
    var d = Digest()
    d.add(payload)
    emit(a.stage, samples, d, a.payload, ok ? "loopback TCP send" : "loopback TCP send failed")
}

func runAckParse(_ a: Args) {
    var payload = [UInt8](repeating: 0, count: 52)
    payload.withUnsafeMutableBufferPointer { buf in sc_fill_bytes(buf.baseAddress!, buf.count, 9) }
    let data = Data(payload)
    var samples: [UInt64] = []
    var d = Digest()
    for t in 0..<(a.warmup + a.iters) {
        let t0 = nowNs()
        let parsed = PresentedReport.parse(data)
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            if let r = parsed {
                d.add(r.ptsMicros); d.add(r.tabletPresentUs); d.add(r.tabletRecvFirstUs)
                d.add(UInt64(r.recvSpanUs)); d.add(UInt64(r.inputWaitUs)); d.add(UInt64(r.decodeUs))
                d.add(UInt64(r.presentHoldUs)); d.add(UInt64(r.flags)); d.add(UInt64(r.tilesPresented))
                d.add(UInt64(r.tilesExpected)); d.add(UInt64(r.inFlight))
            } else {
                d.add(0xFFFF_FFFF)
            }
        }
    }
    emit(a.stage, samples, d, 52, "PRESENTED_ACK parse")
}

func runPolicyOnAck(_ a: Args) {
    let policy = MotionPolicy(fps: 60, transport: .usb, hasNative: true, nativeTiles: 4,
                              nativeTileMp: 0.96, nativeUntiledMp: 0, rungMps: [1.776, 1.382, 0.96])
    var samples: [UInt64] = []
    var d = Digest()
    for t in 0..<(a.warmup + a.iters) {
        let tabletUs = Int64(8000 + (t % 7) * 300)
        let turnaroundUs = Int64(10000 + (t % 5) * 500)
        let decodeUs = Int64(6000 + (t % 3) * 400)
        let t0 = nowNs()
        policy.onAck(now: Int64(t) * 16_667, rep: .native, unit: 2, cls: 2,
                     tabletUs: tabletUs, turnaroundUs: turnaroundUs, bytes: 4000, clean: true, decodeUs: decodeUs)
        let dt = nowNs() - t0
        if t >= a.warmup {
            samples.append(dt)
            let nowUs = Int64(100_000 + t * 16_667)
            let decision = policy.decide(now: nowUs, p: 2, a: 0.4, unknown: false)
            let rung = decision.rung ?? -1
            d.add(rung < 0 ? UInt64.max : UInt64(rung))
        }
    }
    emit(a.stage, samples, d, 0, "motion policy on_ack")
}

func runWakeupQueue(_ a: Args) {
    let count = a.iters
    let queue = DispatchQueue(label: "stage.session", qos: .userInteractive)
    let ptr = UnsafeMutablePointer<UInt64>.allocate(capacity: count)
    defer { ptr.deallocate() }
    var samples: [UInt64] = []
    for i in 0..<count {
        usleep(200)
        let sem = DispatchSemaphore(value: 0)
        let t0 = nowNs()
        queue.async {
            let t1 = nowNs()
            ptr[i] = t1 >= t0 ? t1 - t0 : 0
            sem.signal()
        }
        sem.wait()
        samples.append(ptr[i])
    }
    var d = Digest()
    d.add(UInt64(samples.count))
    emit(a.stage, samples, d, 0, "DispatchQueue wake lateness")
}

final class TimerState {
    let lock = NSLock()
    var samples: [UInt64] = []
    let sem = DispatchSemaphore(value: 0)
}

func runWakeupTimer(_ a: Args) {
    let count = a.iters
    let state = TimerState()
    let queue = DispatchQueue(label: "stage.timer", qos: .userInteractive)
    let timer = DispatchSource.makeTimerSource(queue: queue)
    let start = nowNs()
    let intervalNs: UInt64 = 25_000_000
    var fired = 0
    timer.schedule(deadline: .now() + .milliseconds(25), repeating: .milliseconds(25), leeway: .milliseconds(5))
    timer.setEventHandler {
        let actual = nowNs()
        state.lock.lock()
        fired += 1
        let index = fired
        state.lock.unlock()
        let target = start + UInt64(index) * intervalNs
        let late = actual >= target ? actual - target : 0
        state.lock.lock()
        state.samples.append(late)
        state.lock.unlock()
        state.sem.signal()
    }
    timer.resume()
    for _ in 0..<count { state.sem.wait() }
    timer.cancel()
    state.lock.lock()
    let samples = state.samples
    state.lock.unlock()
    var d = Digest()
    d.add(UInt64(samples.count))
    emit(a.stage, samples, d, 0, "DispatchSourceTimer 25ms leeway 5ms lateness")
}

func runThreadQos(_ a: Args) {
    let mainQos = queryQos()
    var queueQos: UInt32 = 0
    DispatchQueue(label: "stage.qos", qos: .userInteractive).sync {
        queueQos = queryQos()
    }
    print("QOS main=\(mainQos) queue=\(queueQos)")
    let d = Digest()
    emit("thread_qos", [], d, 0, "qos classes")
}

let args = parseArgs()
switch args.stage {
case "region_diff": runRegionDiff(args)
case "copy_detect_steady": runCopyDetect(args, steady: true)
case "copy_detect_probe": runCopyDetect(args, steady: false)
case "pack_small": runPack(args, full: false)
case "pack_full": runPack(args, full: true)
case "planner_frame": runPlanner(args)
case "planner_settle": runPlannerSettle(args)
case "compress": runCompress(args)
case "message_build": runMessageBuild(args)
case "refresh": runRefresh(args)
case "settle": runSettle(args)
case "block_masks": runBlockMasks(args)
case "stills_ready": runStillsReady(args)
case "stills_png_single": runStillsPng(args, mode: 0)
case "stills_png_multi": runStillsPng(args, mode: 1)
case "stills_png_many": runStillsPng(args, mode: 2)
case "stills_png_full": runStillsPng(args, mode: 3)
case "stills_png_bands": runStillsPng(args, mode: 4)
case "stills_png_many32": runStillsPng(args, mode: 5)
case "stills_png_many64": runStillsPng(args, mode: 6)
case "stills_deflate": runStillsDeflate(args)
case "tiles_mask": runTilesMask(args)
case "tiles_cut": runTilesCut(args)
case "tiles_skip": runTilesSkip(args)
case "tiles_compare": runTilesCompare(args)
case "encode": runEncode(args, scaled: false)
case "scaled_encode": runEncode(args, scaled: true)
case "tile_encode": runTileEncode(args)
case "encode_properties": runEncodeProperties(args)
case "content_probe_changed": runContentProbe(args, refresh: false)
case "content_probe_refresh": runContentProbe(args, refresh: true)
case "color_convert": runColorConvert(args)
case "cursor_position": runCursorPosition(args)
case "cursor_shape": runCursorShape(args, png: false)
case "cursor_png": runCursorShape(args, png: true)
case "encrypt": runEncrypt(args)
case "socket_write": runSocketWrite(args)
case "ack_parse": runAckParse(args)
case "policy_on_ack": runPolicyOnAck(args)
case "wakeup_queue": runWakeupQueue(args)
case "wakeup_timer": runWakeupTimer(args)
case "thread_qos": runThreadQos(args)
default:
    fputs("unknown stage: \(args.stage)\n", stderr)
    exit(1)
}
'''

SWIFT_EXTENSIONS = {
    "Stills.swift": """
extension BlockMask { func benchWords() -> [UInt64] { words } }
""",
    "RegionCopy.swift": """
extension SegmentMask { func benchWords() -> [UInt64] { words } }
""",
    "Cursor.swift": """
extension CursorTracker {
    func benchSamplePosition() { samplePosition() }
    func benchSampleShape() { sampleShape() }
    func benchResetShapeKey() { lastShapeKey = nil }
    func benchShapeKey() -> String? { lastShapeKey }
}
""",
    "Encoder.swift": """
extension Encoder {
    func benchProperties() -> String {
        guard let session else { return "error=no session\\n" }
        let keys: [CFString] = [
            kVTCompressionPropertyKey_RealTime,
            kVTCompressionPropertyKey_AllowFrameReordering,
            kVTCompressionPropertyKey_ProfileLevel,
            kVTCompressionPropertyKey_AverageBitRate,
            kVTCompressionPropertyKey_ExpectedFrameRate,
            kVTCompressionPropertyKey_MaxKeyFrameInterval,
            kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration,
            kVTCompressionPropertyKey_MaxAllowedFrameQP,
            kVTCompressionPropertyKey_DataRateLimits,
            kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder,
        ]
        var out = ""
        for key in keys {
            let name = key as String
            var value: CFTypeRef?
            let status = VTSessionCopyProperty(session, key: key, allocator: kCFAllocatorDefault, valueOut: &value)
            if status == noErr, let value {
                let type = CFGetTypeID(value)
                var text = ""
                if type == CFBooleanGetTypeID() {
                    text = CFBooleanGetValue((value as! CFBoolean)) ? "true" : "false"
                } else if type == CFNumberGetTypeID() {
                    text = "\\((value as! NSNumber).int64Value)"
                } else if type == CFStringGetTypeID() {
                    text = String(describing: value)
                } else {
                    text = "\\(value)"
                }
                out += "\\(name)=\\(text)\\n"
            } else {
                out += "\\(name)=<err \\(status)>\\n"
            }
        }
        return out
    }
}
""",
}

# name: (warmup, iters, args, gate, informational, blood_only, verify)
STAGES = [
    ("region_diff_2400", 15, 50, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("region_diff_1200", 15, 50, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("copy_detect_steady_2400", 15, 15, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("copy_detect_probe_2400", 15, 40, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("copy_detect_steady_1200", 15, 50, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("copy_detect_probe_1200", 15, 20, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("pack_small_2400", 15, 20, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("pack_full_2400", 15, 20, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("pack_small_1200", 20, 20, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("pack_full_1200", 20, 30, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("planner_frame_2400", 5, 100, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("planner_frame_1200", 5, 100, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("planner_settle_2400", 5, 100, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("compress_raw_2400", 2, 8, ["--width", "2400", "--height", "1600", "--codec", "raw"], True, False, False, False),
    ("compress_lz4_2400", 2, 5, ["--width", "2400", "--height", "1600", "--codec", "lz4"], True, False, False, False),
    ("compress_zstd_2400", 2, 5, ["--width", "2400", "--height", "1600", "--codec", "zstd"], True, False, False, False),
    ("compress_raw_1200", 2, 10, ["--width", "1200", "--height", "800", "--codec", "raw"], True, False, False, False),
    ("compress_lz4_1200", 2, 8, ["--width", "1200", "--height", "800", "--codec", "lz4"], True, False, False, False),
    ("compress_zstd_1200", 2, 8, ["--width", "1200", "--height", "800", "--codec", "zstd"], True, False, False, False),
    ("message_build", 5, 100, [], True, False, False, False),
    ("refresh_2400", 1, 3, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("refresh_1200", 2, 5, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("settle_2400", 15, 30, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("settle_1200", 20, 30, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("block_masks_2400", 5, 100, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("block_masks_1200", 5, 100, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("stills_ready_2400", 5, 50, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("stills_png_single", 1, 3, ["--width", "2400", "--height", "1600"], True, False, False, True),
    ("stills_png_multi", 1, 3, ["--width", "2400", "--height", "1600"], True, False, False, True),
    ("stills_png_many", 1, 3, ["--width", "2400", "--height", "1600"], True, False, False, True),
    ("stills_png_bands", 1, 2, ["--width", "2400", "--height", "1600"], True, False, False, True),
    ("stills_png_many32", 1, 2, ["--width", "2400", "--height", "1600"], True, False, False, True),
    ("stills_png_many64", 1, 2, ["--width", "2400", "--height", "1600"], True, False, False, True),
    ("stills_png_full", 1, 2, ["--width", "2400", "--height", "1600"], True, False, False, True),
    ("stills_deflate", 2, 5, ["--width", "512", "--height", "256"], True, False, False, False),
    ("tiles_mask", 5, 100, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("tiles_skip", 3, 30, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("tiles_compare", 3, 30, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("tiles_cut", 2, 10, ["--width", "2400", "--height", "1600"], False, True, False, False),
    ("encode_1632", 2, 5, ["--width", "1632", "--height", "1088"], True, False, False, False),
    ("encode_1200", 2, 5, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("scaled_encode_1632", 2, 5, ["--width", "1632", "--height", "1088"], True, False, False, False),
    ("scaled_encode_1200", 2, 5, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("tile_encode", 1, 3, [], True, False, False, False),
    ("content_probe_changed_2400", 3, 20, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("content_probe_refresh_2400", 3, 20, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("content_probe_changed_1200", 3, 30, ["--width", "1200", "--height", "800"], True, False, False, False),
    ("color_convert_2400", 1, 3, ["--width", "2400", "--height", "1600"], False, True, False, False),
    ("cursor_position", 2, 20, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("cursor_shape", 1, 5, ["--width", "2400", "--height", "1600"], True, False, False, False),
    ("cursor_png", 1, 5, ["--width", "2400", "--height", "1600"], True, False, False, True),
    ("encrypt", 3, 30, ["--payload", "16384"], True, False, False, False),
    ("socket_write", 2, 10, ["--payload", "65536"], True, False, False, False),
    ("ack_parse", 5, 100, [], True, False, False, False),
    ("policy_on_ack", 5, 100, [], True, False, False, False),
    ("input_handle", 5, 100, [], False, True, True, False),
    ("wakeup_queue", 1, 40, [], True, False, False, False),
    ("wakeup_timer", 0, 8, [], True, False, False, False),
]

def binary_stage(name):
    for prefix in (
        "region_diff_", "copy_detect_steady_", "copy_detect_probe_", "pack_small_",
        "pack_full_", "planner_frame_", "planner_settle_", "compress_", "refresh_",
        "settle_", "block_masks_", "stills_ready_", "scaled_encode_",
        "content_probe_changed_", "content_probe_refresh_", "color_convert_",
    ):
        if name.startswith(prefix):
            return prefix[:-1]
    if name.startswith("encode_"):
        return "encode"
    return name

def stage_by_name():
    return {s[0]: s for s in STAGES}

def run(cmd, cwd=None, env=None):
    result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError("command failed (%d): %s\n%s\n%s" % (
            result.returncode, " ".join(cmd), result.stdout, result.stderr))
    return result.stdout

def build_blood(rebuild=False):
    tmp = os.path.join(tempfile.gettempdir(), "opencode", "stage_compare")
    os.makedirs(tmp, exist_ok=True)
    binary = os.path.join(tmp, "stage_compare_blood")
    if rebuild or not os.path.exists(binary):
        env = dict(os.environ)
        env["MACOSX_DEPLOYMENT_TARGET"] = "14.0"
        run([BLOOD, "build", "tools/stage_compare", "--release", "--symbols", "-o", binary],
            cwd=REPO, env=env)
    return binary

def build_swift(ref, rebuild=False):
    tmp = os.path.join(tempfile.gettempdir(), "opencode", "stage_compare_swift")
    binary = os.path.join(tmp, "stage_compare_swift")
    src_dir = os.path.join(tmp, "src")
    cz_dir = os.path.join(tmp, "CZstd")
    os.makedirs(os.path.join(cz_dir, "include"), exist_ok=True)
    os.makedirs(src_dir, exist_ok=True)
    digest = hashlib.sha256()
    digest.update(ref.encode())
    digest.update(SWIFT_MAIN.encode())
    for name in sorted(SWIFT_EXTENSIONS):
        digest.update(SWIFT_EXTENSIONS[name].encode())
    pattern = os.path.join(HERE, "native", "pattern.c")
    pattern_h = os.path.join(HERE, "native", "pattern.h")
    digest.update(Path(pattern).read_bytes())
    digest.update(Path(pattern_h).read_bytes())
    stamp = os.path.join(tmp, "stamp")
    if not rebuild and os.path.exists(binary) and os.path.exists(stamp) and Path(stamp).read_text() == digest.hexdigest():
        return binary
    files = {
        os.path.join(cz_dir, "include", "zstd.h"): "engine/Sources/CZstd/include/zstd.h",
        os.path.join(cz_dir, "include", "module.modulemap"): "engine/Sources/CZstd/include/module.modulemap",
        os.path.join(cz_dir, "zstd.c"): "engine/Sources/CZstd/zstd.c",
    }
    for path, git_path in files.items():
        out = subprocess.run(["git", "show", "%s:%s" % (ref, git_path)], cwd=REPO, capture_output=True)
        if out.returncode != 0:
            raise RuntimeError("git show %s:%s failed" % (ref, git_path))
        Path(path).write_bytes(out.stdout)
    for name in SWIFT_FILES:
        git_path = "engine/Sources/sidetab-engine/%s.swift" % name
        out = subprocess.run(["git", "show", "%s:%s" % (ref, git_path)], cwd=REPO, capture_output=True)
        if out.returncode != 0:
            raise RuntimeError("git show %s:%s failed" % (ref, git_path))
        text = out.stdout.decode()
        if (name + ".swift") in SWIFT_EXTENSIONS:
            text += SWIFT_EXTENSIONS[name + ".swift"]
        Path(os.path.join(src_dir, name + ".swift")).write_text(text)
    Path(os.path.join(src_dir, "main.swift")).write_text(SWIFT_MAIN)
    env = dict(os.environ)
    env["MACOSX_DEPLOYMENT_TARGET"] = "14.0"
    run(["clang", "-O3", "-c", os.path.join(cz_dir, "zstd.c"), "-o", os.path.join(cz_dir, "zstd.o"),
         "-I" + os.path.join(cz_dir, "include")], env=env)
    run(["clang", "-O2", "-c", pattern, "-o", os.path.join(tmp, "pattern.o")], env=env)
    swift_sources = [os.path.join(src_dir, name + ".swift") for name in SWIFT_FILES] + [os.path.join(src_dir, "main.swift")]
    cmd = ["xcrun", "swiftc", "-O", "-I", os.path.join(cz_dir, "include"),
           "-import-objc-header", pattern_h] + swift_sources + [
        os.path.join(cz_dir, "zstd.o"), os.path.join(tmp, "pattern.o"),
        "-lcompression", "-framework", "CoreGraphics", "-framework", "ImageIO",
        "-framework", "UniformTypeIdentifiers", "-framework", "VideoToolbox",
        "-framework", "CoreMedia", "-framework", "CoreVideo", "-framework", "Metal",
        "-framework", "IOSurface", "-framework", "Network", "-framework", "AppKit",
        "-framework", "ApplicationServices", "-o", binary]
    run(cmd, env=env)
    Path(stamp).write_text(digest.hexdigest())
    return binary

def invoke(binary, stage, warmup, iters, args):
    cmd = [binary, "--stage", binary_stage(stage), "--warmup", str(warmup), "--iters", str(iters)] + args
    out = run(cmd)
    payload = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("{"):
            payload = json.loads(line)
    if payload is None:
        raise RuntimeError("no JSON from %s: %s" % (" ".join(cmd), out))
    return payload

def percentile(values, p):
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return s[idx]

def bootstrap_ci(diffs, seed=12345, resamples=10000):
    if not diffs:
        return (0.0, 0.0)
    rng = random.Random(seed)
    medians = []
    n = len(diffs)
    for _ in range(resamples):
        sample = [diffs[rng.randrange(n)] for _ in range(n)]
        medians.append(statistics.median(sample))
    medians.sort()
    return (percentiles(medians, 0.025), percentiles(medians, 0.975))

def percentiles(sorted_values, p):
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, max(0, int(round((len(sorted_values) - 1) * p))))
    return sorted_values[idx]

# PNG decode for still/cursor verification.
def decode_png(data):
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("bad png magic")
    pos = 8
    width = height = color = None
    idat = bytearray()
    while pos + 12 <= len(data):
        length = int.from_bytes(data[pos:pos+4], "big")
        kind = data[pos+4:pos+8]
        chunk = data[pos+8:pos+8+length]
        pos += 12 + length
        if kind == b"IHDR":
            width = int.from_bytes(chunk[0:4], "big")
            height = int.from_bytes(chunk[4:8], "big")
            depth = chunk[8]
            color = chunk[9]
            interlace = chunk[12]
            if depth != 8 or interlace != 0 or color not in (2, 6):
                raise ValueError("unsupported png")
        elif kind == b"IDAT":
            idat.extend(chunk)
        elif kind == b"IEND":
            break
    bpp = 3 if color == 2 else 4
    raw = zlib.decompress(bytes(idat))
    stride = width * bpp
    rows = []
    prev = bytearray(stride)
    off = 0
    for y in range(height):
        f = raw[off]
        off += 1
        row = bytearray(raw[off:off+stride])
        off += stride
        if f == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i-bpp]) & 255
        elif f == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 255
        elif f == 3:
            for i in range(stride):
                left = row[i-bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 255
        elif f == 4:
            for i in range(stride):
                left = row[i-bpp] if i >= bpp else 0
                up = prev[i]
                upleft = prev[i-bpp] if i >= bpp else 0
                p = left + up - upleft
                pa, pb, pc = abs(p-left), abs(p-up), abs(p-upleft)
                pr = left if (pa <= pb and pa <= pc) else (up if pb <= pc else upleft)
                row[i] = (row[i] + pr) & 255
        elif f != 0:
            raise ValueError("bad filter")
        rows.append(bytes(row))
        prev = row
    return width, height, color, b"".join(rows)

def pattern_rgb(x, y, w, h, variant=1, shift=0, seed=7):
    sy = y - shift
    if sy < 0:
        r, g, b = 36, 72, 120
    else:
        line = sy // 20
        row = sy % 20
        cell = x // 12
        gx = x % 12
        ink = False
        if sy < 56:
            ink = row >= 6 and row < 14 and (x % 97) < 63
            r, g, b = (230, 230, 230) if ink else (36, 72, 120)
        else:
            in_cell = gx < 9 and row >= 4 and row < 16
            ident = (line * 17 + cell * 7 + seed) % 16
            if in_cell:
                col = gx
                gr = row - 4
                ink = ((ident * 13 + gr * 7 + col * 11 + (gr * col) * 3) % 11) < 4
            if ink:
                if (line % 37 == 11) and (cell % 23 == 5):
                    r, g, b = 40, 70, 190
                else:
                    r, g, b = 32, 32, 32
            else:
                r, g, b = 246, 246, 246
    if variant > 0:
        spanx = w - 128 if w > 128 else 1
        spany = h - 128 if h > 128 else 1
        x0 = (seed * 37 + 64) % spanx
        y0 = (seed * 53 + 96) % spany
        if x0 <= x < x0 + 64 and y0 <= y < y0 + 64:
            check = (((x - x0) // 8) + ((y - y0) // 8) + variant) & 1
            r, g, b = (235, 60, 40) if check else (30, 180, 90)
    return bytes((r, g, b))

def still_rects(w, h, stage):
    def rect(x, y, rw, rh):
        return (x, y, rw, rh)
    if stage == "stills_png_single":
        return [rect(0, 0, w, min(320, h))]
    if stage == "stills_png_multi":
        return [rect(i * 512, 128, 512, 256) for i in range(4) if i * 512 + 512 <= w]
    if stage == "stills_png_many":
        return [rect((i % 4) * 384, (i // 4) * 256, 384, 256) for i in range(16)
                if (i % 4) * 384 + 384 <= w and (i // 4) * 256 + 256 <= h]
    if stage == "stills_png_bands":
        rows = (h + 63) // 64
        return [rect(0, i * 64, w, min(64, h - i * 64)) for i in range(rows)]
    if stage == "stills_png_many32":
        return [rect((i % 4) * 384, (i // 4) * 192, 384, 192) for i in range(32)
                if (i % 4) * 384 + 384 <= w and (i // 4) * 192 + 192 <= h]
    if stage == "stills_png_many64":
        return [rect((i % 8) * 256, (i // 8) * 128, 256, 128) for i in range(64)
                if (i % 8) * 256 + 256 <= w and (i // 8) * 128 + 128 <= h]
    if stage == "stills_png_full":
        return [rect(0, 0, w, h)]
    return []

def verify_pngs(swift_bin, blood_bin, stage, args, tmp):
    spec = stage_by_name()[stage]
    w, h = 2400, 1600
    for i, v in enumerate(args):
        if v == "--width" and i + 1 < len(args):
            w = int(args[i + 1])
        if v == "--height" and i + 1 < len(args):
            h = int(args[i + 1])
    base = os.path.join(tmp, "verify_" + stage)
    for side, binary in (("swift", swift_bin), ("blood", blood_bin)):
        out = base + "_" + side
        for path in [out] + [out + ".%d" % i for i in range(80)]:
            if os.path.exists(path):
                os.unlink(path)
        run([binary, "--stage", binary_stage(stage), "--warmup", "1", "--iters", "1", "--verify", "--out", out] + args)
    if stage == "cursor_png":
        sp = base + "_swift"
        bp = base + "_blood"
        sw = decode_png(Path(sp).read_bytes())
        bw = decode_png(Path(bp).read_bytes())
        if sw != bw:
            raise RuntimeError("cursor_png decoded pixels differ: %s vs %s" % (sw[:3], bw[:3]))
        return "cursor PNG decoded %dx%d pixels identical" % (sw[0], sw[1])
    rects = still_rects(w, h, stage)
    paths_s = [base + "_swift" if len(rects) == 1 else base + "_swift.%d" % i for i in range(len(rects))]
    paths_b = [base + "_blood" if len(rects) == 1 else base + "_blood.%d" % i for i in range(len(rects))]
    pixels = 0
    for idx, rect in enumerate(rects):
        ps = decode_png(Path(paths_s[idx]).read_bytes())
        pb = decode_png(Path(paths_b[idx]).read_bytes())
        if ps[0] != rect[2] or ps[1] != rect[3] or pb[0] != rect[2] or pb[1] != rect[3]:
            raise RuntimeError("%s rect %d size mismatch" % (stage, idx))
        if ps[3] != pb[3]:
            raise RuntimeError("%s rect %d Swift/Blood decoded pixels differ" % (stage, idx))
        x0, y0, rw, rh = rect
        expected = bytearray()
        for yy in range(y0, y0 + rh):
            for xx in range(x0, x0 + rw):
                expected.extend(pattern_rgb(xx, yy, w, h))
        if ps[3] != bytes(expected):
            raise RuntimeError("%s rect %d decoded pixels differ from source" % (stage, idx))
        pixels += rw * rh
    return "%d rects, %d pixels identical to source and between sides" % (len(rects), pixels)

def run_gate(args, swift_bin, blood_bin):
    stages = [s for s in STAGES if s[4] and not s[5] and not s[6]]
    if args.stages:
        wanted = set(args.stages.split(","))
        stages = [s for s in stages if s[0] in wanted]
    rounds = args.rounds
    tmp = os.path.join(tempfile.gettempdir(), "opencode", "stage_compare")
    os.makedirs(tmp, exist_ok=True)
    any_slower = False
    any_inconclusive = False
    any_mismatch = False
    rows = []
    for name, warmup, iters, stage_args, gate, informational, blood_only, verify in stages:
        swift_rounds = []
        blood_rounds = []
        swift_all = []
        blood_all = []
        digest_s = None
        digest_b = None
        for r in range(rounds):
            order = [("swift", swift_bin), ("blood", blood_bin)] if r % 2 == 0 else [("blood", blood_bin), ("swift", swift_bin)]
            for side, binary in order:
                res = invoke(binary, name, warmup, iters, stage_args)
                med = statistics.median(res["samples_ns"])
                if side == "swift":
                    swift_rounds.append(med)
                    swift_all.extend(res["samples_ns"])
                    digest_s = res["digest"]
                else:
                    blood_rounds.append(med)
                    blood_all.extend(res["samples_ns"])
                    digest_b = res["digest"]
        diffs = [b - s for b, s in zip(blood_rounds, swift_rounds)]
        med_diff = statistics.median(diffs)
        ci_lo, ci_hi = bootstrap_ci(diffs)
        swift_med = statistics.median(swift_rounds)
        floor = max(20_000.0, 0.02 * swift_med)
        if ci_lo > floor:
            verdict = "SLOWER"
            any_slower = True
        elif ci_hi <= floor:
            verdict = "pass"
        else:
            verdict = "inconclusive"
            any_inconclusive = True
        digest_ok = digest_s == digest_b
        if not digest_ok:
            verdict += "/DIGEST"
            any_mismatch = True
        s_p50 = percentile(swift_all, 0.50) / 1e6
        s_p95 = percentile(swift_all, 0.95) / 1e6
        b_p50 = percentile(blood_all, 0.50) / 1e6
        b_p95 = percentile(blood_all, 0.95) / 1e6
        rows.append((name, s_p50, s_p95, b_p50, b_p95, med_diff / 1e6, ci_lo / 1e6, ci_hi / 1e6, floor / 1e6, verdict, rounds))
        print("%-28s swift %8.3f/%8.3f ms  blood %8.3f/%8.3f ms  diff %+8.3f ms  CI [%+8.3f, %+8.3f]  floor %.3f  %s  digest=%s" % (
            name, s_p50, s_p95, b_p50, b_p95, med_diff / 1e6, ci_lo / 1e6, ci_hi / 1e6, floor / 1e6, verdict,
            "ok" if digest_ok else "MISMATCH"))
        sys.stdout.flush()
    if args.verify:
        for name, warmup, iters, stage_args, gate, informational, blood_only, verify in stages:
            if verify:
                msg = verify_pngs(swift_bin, blood_bin, name, stage_args, tmp)
                print("VERIFY %-24s %s" % (name, msg))
    print("load average end:", " ".join("%.2f" % x for x in os.getloadavg()))
    if any_mismatch:
        return 1
    if any_slower:
        return 1
    if any_inconclusive:
        return 2
    return 0

def run_table(args, swift_bin, blood_bin, rounds):
    stages = [s for s in STAGES if not s[6]]
    if args.stages:
        wanted = set(args.stages.split(","))
        stages = [s for s in stages if s[0] in wanted]
    print("| Stage | Swift p50/p95 (ms) | Blood p50/p95 (ms) | rounds | digest |")
    print("|---|---|---|---|---|")
    for name, warmup, iters, stage_args, gate, informational, blood_only, verify in stages:
        s_all = []
        b_all = []
        d_s = d_b = None
        for r in range(rounds):
            order = [("swift", swift_bin), ("blood", blood_bin)] if r % 2 == 0 else [("blood", blood_bin), ("swift", swift_bin)]
            for side, binary in order:
                res = invoke(binary, name, warmup, iters, stage_args)
                if side == "swift":
                    s_all.extend(res["samples_ns"]); d_s = res["digest"]
                else:
                    b_all.extend(res["samples_ns"]); d_b = res["digest"]
        print("| %s | %.3f / %.3f | %.3f / %.3f | %d | %s |" % (
            name, percentile(s_all, 0.50) / 1e6, percentile(s_all, 0.95) / 1e6,
            percentile(b_all, 0.50) / 1e6, percentile(b_all, 0.95) / 1e6, rounds,
            "ok" if d_s == d_b else "differs"))

def run_info(swift_bin, blood_bin):
    for side, binary in (("swift", swift_bin), ("blood", blood_bin)):
        print("== %s encode_properties" % side)
        out = run([binary, "--stage", "encode_properties", "--width", "1632", "--height", "1088"])
        for line in out.splitlines():
            print(line)
        print("== %s thread_qos" % side)
        out = run([binary, "--stage", "thread_qos"])
        for line in out.splitlines():
            print(line)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gate", action="store_true", help="interleaved paired rounds with bootstrap CI")
    parser.add_argument("--table", action="store_true", help="print a markdown table")
    parser.add_argument("--info", action="store_true", help="encoder properties and thread QoS")
    parser.add_argument("--verify", action="store_true", help="decode PNG outputs and compare pixels")
    parser.add_argument("--stage", help="run one stage once (debug)")
    parser.add_argument("--stages", help="comma separated stage names")
    parser.add_argument("--rounds", type=int, default=25)
    parser.add_argument("--table-rounds", type=int, default=3)
    parser.add_argument("--swift-ref", default=REFERENCE)
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--blood-bin", default=None)
    parser.add_argument("--swift-bin", default=None)
    args = parser.parse_args()
    blood_bin = args.blood_bin or build_blood(args.rebuild)
    swift_bin = args.swift_bin or build_swift(args.swift_ref, args.rebuild)
    if args.stage:
        spec = stage_by_name().get(args.stage)
        if not spec:
            print("unknown stage", args.stage, file=sys.stderr)
            return 1
        name, warmup, iters, stage_args, gate, informational, blood_only, verify = spec
        if not blood_only:
            print("swift", invoke(swift_bin, name, warmup, iters, stage_args))
        print("blood", invoke(blood_bin, name, warmup, iters, stage_args))
        return 0
    if args.info:
        run_info(swift_bin, blood_bin)
        return 0
    if args.table:
        run_table(args, swift_bin, blood_bin, args.table_rounds)
        return 0
    if args.gate:
        return run_gate(args, swift_bin, blood_bin)
    parser.print_help()
    return 0

if __name__ == "__main__":
    sys.exit(main())
