import Foundation
import CoreGraphics
import CoreVideo
import ImageIO

/// Headless check for the still source (`Capture.stillImage` + `StillTracker.encodePNGs`): a
/// 32BGRA capture buffer, padded rows and non-opaque alpha included, must come back out of the
/// PNG stills with the exact RGB it went in with. Stills are captured with
/// `captureSampleBuffer` since the shadow-ring fix, so this conversion is now on the still path.
enum StillImageCheck {
    private struct Failure: Error {
        let step: String
    }

    static func run() -> Int32 {
        do {
            try check(width: 203, height: 131)
            try check(width: 2400, height: 1600)
            print("STILL IMAGE OK")
            return 0
        } catch let failure as Failure {
            print("STILL IMAGE FAIL: \(failure.step)")
            return 1
        } catch {
            print("STILL IMAGE FAIL: unexpected (\(error))")
            return 1
        }
    }

    /// Deterministic BGRA pattern; alpha varies so a premultiplied path would show.
    private static func pixel(_ x: Int, _ y: Int) -> (b: UInt8, g: UInt8, r: UInt8, a: UInt8) {
        let v = UInt32(truncatingIfNeeded: x &* 2_654_435_761 &+ y &* 40_503 &+ (x ^ y))
        return (UInt8(v & 0xff), UInt8((v >> 8) & 0xff), UInt8((v >> 16) & 0xff), UInt8(64 + (v >> 24) % 192))
    }

    private static func check(width: Int, height: Int) throws {
        var created: CVPixelBuffer?
        let attributes: [CFString: Any] = [kCVPixelBufferBytesPerRowAlignmentKey: 256]
        guard CVPixelBufferCreate(nil, width, height, kCVPixelFormatType_32BGRA, attributes as CFDictionary, &created) == kCVReturnSuccess,
              let buffer = created else { throw Failure(step: "CVPixelBufferCreate \(width)x\(height)") }
        CVPixelBufferLockBaseAddress(buffer, [])
        let rowBytes = CVPixelBufferGetBytesPerRow(buffer)
        if width == 203, rowBytes == width * 4 { throw Failure(step: "test buffer has no row padding") }
        let base = CVPixelBufferGetBaseAddress(buffer)!.assumingMemoryBound(to: UInt8.self)
        for y in 0..<height {
            for x in 0..<width {
                let p = pixel(x, y)
                let at = y * rowBytes + x * 4
                base[at] = p.b
                base[at + 1] = p.g
                base[at + 2] = p.r
                base[at + 3] = p.a
            }
        }
        CVPixelBufferUnlockBaseAddress(buffer, [])

        guard let image = Capture.stillImage(from: buffer) else { throw Failure(step: "stillImage \(width)x\(height)") }
        guard image.width == width, image.height == height else { throw Failure(step: "stillImage size") }

        let block = RegionWire.blockSize
        let cols = (width + block - 1) / block
        let rows = (height + block - 1) / block
        var rects: [BlockRect] = []
        for (c0, c1, r0, r1) in [(0, 1, 0, 1), (cols - 1, cols, rows - 1, rows), (0, cols, 0, min(2, rows))] {
            let x = c0 * block
            let y = r0 * block
            rects.append(BlockRect(
                colStart: c0, colEnd: c1, rowStart: r0, rowEnd: r1,
                x: x, y: y,
                width: min(c1 * block, width) - x,
                height: min(r1 * block, height) - y
            ))
        }
        let encoded = StillTracker.encodePNGs(image: image, rects: rects)
        guard encoded.count == rects.count else { throw Failure(step: "encodePNGs returned \(encoded.count) of \(rects.count)") }
        for (rect, png) in encoded {
            guard let source = CGImageSourceCreateWithData(png as CFData, nil),
                  let decoded = CGImageSourceCreateImageAtIndex(source, 0, nil),
                  decoded.width == rect.width, decoded.height == rect.height else {
                throw Failure(step: "PNG decode \(rect.cgRect)")
            }
            var out = [UInt8](repeating: 0, count: rect.width * rect.height * 4)
            let drawn = out.withUnsafeMutableBytes { raw -> Bool in
                guard let context = CGContext(
                    data: raw.baseAddress,
                    width: rect.width,
                    height: rect.height,
                    bitsPerComponent: 8,
                    bytesPerRow: rect.width * 4,
                    space: decoded.colorSpace ?? CGColorSpace(name: CGColorSpace.sRGB)!,
                    bitmapInfo: CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.noneSkipFirst.rawValue
                ) else { return false }
                context.draw(decoded, in: CGRect(x: 0, y: 0, width: rect.width, height: rect.height))
                return true
            }
            guard drawn else { throw Failure(step: "CGContext \(rect.cgRect)") }
            for y in 0..<rect.height {
                for x in 0..<rect.width {
                    let want = pixel(rect.x + x, rect.y + y)
                    let at = (y * rect.width + x) * 4
                    if out[at] != want.b || out[at + 1] != want.g || out[at + 2] != want.r {
                        throw Failure(step: "\(width)x\(height) rect \(rect.cgRect) pixel (\(rect.x + x),\(rect.y + y)) got \(out[at + 2]),\(out[at + 1]),\(out[at]) want \(want.r),\(want.g),\(want.b)")
                    }
                }
            }
        }
    }
}
