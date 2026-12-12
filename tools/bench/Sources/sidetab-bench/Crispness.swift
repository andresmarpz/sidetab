import Foundation
import CoreGraphics
import ImageIO

/// Per-pixel difference accumulator shared by the full and masked measurements.
struct DiffAccumulator {
    let width: Int
    let blocksX: Int
    var sumDiff: UInt64 = 0
    var diffPx = 0
    var diffPxOver4 = 0
    var maxDiff = 0
    var counted = 0
    var blockMax: [Int]

    init(width: Int, height: Int) {
        self.width = width
        blocksX = (width + 63) / 64
        blockMax = [Int](repeating: -1, count: blocksX * ((height + 63) / 64))
    }

    mutating func add(x: Int, y: Int, dr: Int, dg: Int, db: Int) {
        sumDiff += UInt64(dr + dg + db)
        let m = max(dr, max(dg, db))
        if m > 0 { diffPx += 1 }
        if m > 4 { diffPxOver4 += 1 }
        if m > maxDiff { maxDiff = m }
        counted += 1
        let b = (y / 64) * blocksX + x / 64
        if m > blockMax[b] { blockMax[b] = m }
    }

    func result(macWidth: Int, macHeight: Int, tabWidth: Int, tabHeight: Int, macPath: String, tabPath: String) -> CrispnessResult {
        let n = Double(max(counted, 1))
        return CrispnessResult(
            macWidth: macWidth,
            macHeight: macHeight,
            tabWidth: tabWidth,
            tabHeight: tabHeight,
            maePercent: counted > 0 ? Double(sumDiff) / (n * 3) / 255.0 * 100.0 : 0,
            diffPixelPercent: counted > 0 ? Double(diffPx) / n * 100.0 : 0,
            maxChannelDiff: maxDiff,
            diffPixelOver4Percent: counted > 0 ? Double(diffPxOver4) / n * 100.0 : 0,
            badBlocks: blockMax.filter { $0 > 16 }.count,
            countedBlocks: blockMax.filter { $0 >= 0 }.count,
            macPath: macPath,
            tabPath: tabPath
        )
    }
}

struct CrispnessResult {
    let macWidth: Int
    let macHeight: Int
    let tabWidth: Int
    let tabHeight: Int
    let maePercent: Double
    let diffPixelPercent: Double
    let maxChannelDiff: Int
    /// Pixels whose largest channel difference exceeds 4. Screencaps of an exact canvas still
    /// differ by 1–3 per channel while video plays (the tablet's colour pipeline shifts the
    /// whole panel), so `diffPixelPercent` alone reads as stale content when it is not.
    let diffPixelOver4Percent: Double
    /// 64 px blocks (of those with any counted pixel) whose largest channel difference
    /// exceeds 16: wrong or stale content, as opposed to colour noise.
    let badBlocks: Int
    let countedBlocks: Int
    let macPath: String
    let tabPath: String
}

enum ScreenCheck {
    static func runProcess(_ executable: String, args: [String], stdoutPath: String? = nil) throws {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executable)
        proc.arguments = args
        if let stdoutPath {
            FileManager.default.createFile(atPath: stdoutPath, contents: nil)
            let fh = try FileHandle(forWritingTo: URL(fileURLWithPath: stdoutPath))
            proc.standardOutput = fh
            try proc.run()
            proc.waitUntilExit()
            try? fh.close()
        } else {
            proc.standardOutput = FileHandle.nullDevice
            try proc.run()
            proc.waitUntilExit()
        }
        if proc.terminationStatus != 0 {
            throw NSError(domain: "ScreenCheck", code: Int(proc.terminationStatus), userInfo: [
                NSLocalizedDescriptionKey: "\(executable) \(args.joined(separator: " ")) failed (\(proc.terminationStatus))"
            ])
        }
    }

    static func captureTablet(serial: String, to path: String) throws {
        let adb = findAdb()
        try runProcess(adb, args: (serial.isEmpty ? [] : ["-s", serial]) + ["exec-out", "screencap", "-p"], stdoutPath: path)
    }

    static func captureMac(displayIndex1Based: Int, to path: String) throws {
        try runProcess("/usr/sbin/screencapture", args: ["-x", "-D", "\(displayIndex1Based)", path])
    }

    static func measureCrispness(displayIndex1Based: Int, serial: String, outDir: String, tag: String = "idle") throws -> CrispnessResult {
        try FileManager.default.createDirectory(atPath: outDir, withIntermediateDirectories: true)
        let macPath = (outDir as NSString).appendingPathComponent("\(tag)_mac.png")
        let tabPath = (outDir as NSString).appendingPathComponent("\(tag)_tab.png")
        try captureMac(displayIndex1Based: displayIndex1Based, to: macPath)
        try captureTablet(serial: serial, to: tabPath)

        let (mw, mh, mb) = try loadSRGB(macPath)
        let (tw, th, tb) = try loadSRGB(tabPath)
        guard mw == tw, mh == th, mw > 0, mh > 0 else {
            throw NSError(domain: "ScreenCheck", code: 2, userInfo: [
                NSLocalizedDescriptionKey: "size mismatch: mac \(mw)x\(mh) vs tab \(tw)x\(th)"
            ])
        }
        var acc = DiffAccumulator(width: mw, height: mh)
        mb.withUnsafeBufferPointer { mp in
            tb.withUnsafeBufferPointer { tp in
                for y in 0..<mh {
                    var i = y * mw * 4
                    for x in 0..<mw {
                        acc.add(x: x, y: y,
                                dr: abs(Int(mp[i]) - Int(tp[i])),
                                dg: abs(Int(mp[i + 1]) - Int(tp[i + 1])),
                                db: abs(Int(mp[i + 2]) - Int(tp[i + 2])))
                        i += 4
                    }
                }
            }
        }
        return acc.result(macWidth: mw, macHeight: mh, tabWidth: tw, tabHeight: th, macPath: macPath, tabPath: tabPath)
    }

    /// MAE over every pixel outside `excludeRects` (display-local points, AppKit bottom-left
    /// origin). Used by the `video` workload: the animated panel and chat column change between
    /// the Mac and tablet captures, so only the static backdrop is compared.
    static func measureMaskedCrispness(
        displayIndex1Based: Int,
        serial: String,
        outDir: String,
        tag: String = "masked",
        displaySize: CGSize,
        excludeRects: [CGRect]
    ) throws -> CrispnessResult {
        try FileManager.default.createDirectory(atPath: outDir, withIntermediateDirectories: true)
        let macPath = (outDir as NSString).appendingPathComponent("\(tag)_mac.png")
        let tabPath = (outDir as NSString).appendingPathComponent("\(tag)_tab.png")
        try captureMac(displayIndex1Based: displayIndex1Based, to: macPath)
        try captureTablet(serial: serial, to: tabPath)

        let (mw, mh, mb) = try loadSRGB(macPath)
        let (tw, th, tb) = try loadSRGB(tabPath)
        guard mw == tw, mh == th, mw > 0, mh > 0 else {
            throw NSError(domain: "ScreenCheck", code: 2, userInfo: [
                NSLocalizedDescriptionKey: "size mismatch: mac \(mw)x\(mh) vs tab \(tw)x\(th)"
            ])
        }
        guard displaySize.width > 0, displaySize.height > 0 else {
            throw NSError(domain: "ScreenCheck", code: 4, userInfo: [
                NSLocalizedDescriptionKey: "empty display size"
            ])
        }

        // Display points -> image pixels (top-left origin), with a margin for window edges.
        let sx = Double(mw) / Double(displaySize.width)
        let sy = Double(mh) / Double(displaySize.height)
        let pixelRects = excludeRects.map { r -> (Double, Double, Double, Double) in
            let padded = r.insetBy(dx: -8, dy: -8)
            let x0 = max(0, Double(padded.minX) * sx)
            let x1 = min(Double(mw), Double(padded.maxX) * sx)
            let y0 = max(0, Double(displaySize.height - padded.maxY) * sy)
            let y1 = min(Double(mh), Double(displaySize.height - padded.minY) * sy)
            return (x0, y0, x1, y1)
        }
        func excluded(_ x: Int, _ y: Int) -> Bool {
            for r in pixelRects where Double(x) >= r.0 && Double(x) < r.2 && Double(y) >= r.1 && Double(y) < r.3 {
                return true
            }
            return false
        }

        var acc = DiffAccumulator(width: mw, height: mh)
        for y in 0..<mh {
            var i = y * mw * 4
            for x in 0..<mw {
                defer { i += 4 }
                if excluded(x, y) { continue }
                acc.add(x: x, y: y,
                        dr: abs(Int(mb[i]) - Int(tb[i])),
                        dg: abs(Int(mb[i + 1]) - Int(tb[i + 1])),
                        db: abs(Int(mb[i + 2]) - Int(tb[i + 2])))
            }
        }
        return acc.result(macWidth: mw, macHeight: mh, tabWidth: tw, tabHeight: th, macPath: macPath, tabPath: tabPath)
    }

    private static func loadSRGB(_ path: String) throws -> (Int, Int, [UInt8]) {
        let url = URL(fileURLWithPath: path)
        guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
              let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
            throw NSError(domain: "ScreenCheck", code: 1, userInfo: [
                NSLocalizedDescriptionKey: "could not decode PNG at \(path)"
            ])
        }
        let w = img.width
        let h = img.height
        var buf = [UInt8](repeating: 0, count: w * h * 4)
        let cs = CGColorSpace(name: CGColorSpace.sRGB)!
        guard let ctx = CGContext(
            data: &buf,
            width: w,
            height: h,
            bitsPerComponent: 8,
            bytesPerRow: w * 4,
            space: cs,
            bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue
        ) else {
            throw NSError(domain: "ScreenCheck", code: 3, userInfo: [NSLocalizedDescriptionKey: "CGContext failed"])
        }
        ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
        return (w, h, buf)
    }

    private static func findAdb() -> String {
        for candidate in ["/opt/homebrew/bin/adb", "/usr/local/bin/adb", NSHomeDirectory() + "/Library/Android/sdk/platform-tools/adb"] {
            if FileManager.default.isExecutableFile(atPath: candidate) {
                return candidate
            }
        }
        return "/usr/bin/env"
    }
}
