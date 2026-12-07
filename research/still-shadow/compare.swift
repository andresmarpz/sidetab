// Compares the two ScreenCaptureKit screenshot paths on one display, read-only:
//   captureImage(contentFilter:)        (the still source before the shadow-ring fix)
//   captureSampleBuffer(contentFilter:) (the still source after it; renders like the SCStream)
// Prints how many 64 px blocks differ and the max channel diff. Needs Screen Recording.
// Usage: swiftc -O compare.swift -o compare && ./compare <displayID> <width> <height>
import ScreenCaptureKit
import CoreGraphics

func bgra(_ image: CGImage, _ w: Int, _ h: Int) -> [UInt8] {
    var out = [UInt8](repeating: 0, count: w * h * 4)
    out.withUnsafeMutableBytes { raw in
        let ctx = CGContext(data: raw.baseAddress, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4,
                            space: CGColorSpace(name: CGColorSpace.sRGB)!,
                            bitmapInfo: CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.noneSkipFirst.rawValue)!
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
    }
    return out
}

let args = CommandLine.arguments
guard args.count == 4, let id = UInt32(args[1]), let w = Int(args[2]), let h = Int(args[3]) else {
    print("usage: compare <displayID> <width> <height>"); exit(2)
}
let done = DispatchSemaphore(value: 0)
SCShareableContent.getWithCompletionHandler { content, error in
    guard let display = content?.displays.first(where: { $0.displayID == id }) else { print("no display \(id)", error as Any); exit(1) }
    let filter = SCContentFilter(display: display, excludingWindows: [])
    let c = SCStreamConfiguration()
    c.width = w; c.height = h; c.pixelFormat = kCVPixelFormatType_32BGRA; c.showsCursor = false
    c.scalesToFit = true; c.colorSpaceName = CGColorSpace.sRGB; c.captureResolution = .best
    SCScreenshotManager.captureImage(contentFilter: filter, configuration: c) { image, _ in
        SCScreenshotManager.captureSampleBuffer(contentFilter: filter, configuration: c) { sample, _ in
            guard let image, let sample, let pb = CMSampleBufferGetImageBuffer(sample) else { print("capture failed"); exit(1) }
            let a = bgra(image, w, h)
            CVPixelBufferLockBaseAddress(pb, .readOnly)
            let base = CVPixelBufferGetBaseAddress(pb)!.assumingMemoryBound(to: UInt8.self)
            let row = CVPixelBufferGetBytesPerRow(pb)
            var blocks = Set<Int>(); var maxDiff = 0
            let bx = (w + 63) / 64
            for y in 0..<h { for x in 0..<w { for k in 0..<3 {
                let d = abs(Int(a[(y * w + x) * 4 + k]) - Int(base[y * row + x * 4 + k]))
                if d > 4 { blocks.insert((y / 64) * bx + x / 64) }
                maxDiff = max(maxDiff, d)
            } } }
            print("blocks differing (>4): \(blocks.count) of \(bx * ((h + 63) / 64)), max channel diff \(maxDiff)")
            done.signal()
        }
    }
}
_ = done.wait(timeout: .now() + 15)
