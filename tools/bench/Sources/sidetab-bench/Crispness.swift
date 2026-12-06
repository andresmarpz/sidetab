import Foundation
import CoreGraphics
import ImageIO

struct CrispnessResult {
    let macWidth: Int
    let macHeight: Int
    let tabWidth: Int
    let tabHeight: Int
    let maePercent: Double
    let diffPixelPercent: Double
    let maxChannelDiff: Int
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
        try runProcess(adb, args: ["-s", serial, "exec-out", "screencap", "-p"], stdoutPath: path)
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
        var sumDiff: UInt64 = 0
        var diffPx = 0
        var maxDiff = 0
        let totalPx = mw * mh
        mb.withUnsafeBufferPointer { mp in
            tb.withUnsafeBufferPointer { tp in
                var i = 0
                let end = totalPx * 4
                while i < end {
                    let dr = abs(Int(mp[i]) - Int(tp[i]))
                    let dg = abs(Int(mp[i + 1]) - Int(tp[i + 1]))
                    let db = abs(Int(mp[i + 2]) - Int(tp[i + 2]))
                    sumDiff += UInt64(dr + dg + db)
                    let m = max(dr, max(dg, db))
                    if m > 0 { diffPx += 1 }
                    if m > maxDiff { maxDiff = m }
                    i += 4
                }
            }
        }
        let mae = Double(sumDiff) / Double(totalPx * 3) / 255.0 * 100.0
        let diffPct = Double(diffPx) / Double(totalPx) * 100.0
        return CrispnessResult(
            macWidth: mw,
            macHeight: mh,
            tabWidth: tw,
            tabHeight: th,
            maePercent: mae,
            diffPixelPercent: diffPct,
            maxChannelDiff: maxDiff,
            macPath: macPath,
            tabPath: tabPath
        )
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
