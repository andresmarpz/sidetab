import CoreGraphics
import CoreVideo
import Foundation

/// A sparse luma probe that checks how much of the picture really changed when
/// ScreenCaptureKit claims (almost) all of it.
///
/// Some setups report a whole window as dirty for a tiny change: on this Mac a full-display
/// BetterDisplay overlay sits above everything, and Chrome's window then comes back as one
/// 2400x1540 rect about once a second while the screen is still. The policy reads that as
/// full-screen motion and leaves native for one soft scaled frame. The probe samples a 4x4
/// grid of luma pixels in every 64 px block (the still tracker's grid, ~15 KB) and compares it
/// with the last sample. It only runs when the policy would leave native on such a claim, so
/// it costs nothing during motion.
///
/// The probe only informs the decision. The frame is still encoded and its stills are still
/// invalidated from ScreenCaptureKit's rects, so a change the grid misses is never lost.
final class ContentProbe {
    static let blockSize = StillTracker.blockSize
    private static let grid = 4
    private static let tolerance: Int = 2

    let width: Int
    let height: Int
    private let cols: Int
    private let rows: Int
    private var reference: [UInt8]?

    init(width: Int, height: Int) {
        self.width = width
        self.height = height
        self.cols = (width + Self.blockSize - 1) / Self.blockSize
        self.rows = (height + Self.blockSize - 1) / Self.blockSize
    }

    func reset() {
        reference = nil
    }

    /// Takes a new reference sample (the picture the tablet is converging to).
    func refresh(_ buffer: CVPixelBuffer) {
        if let samples = sample(buffer) {
            reference = samples
        }
    }

    /// The 64 px blocks that differ from the reference, as rects, and the new sample becomes
    /// the reference. Nil when there is no reference yet or the buffer can't be read.
    func changedRects(_ buffer: CVPixelBuffer) -> [CGRect]? {
        guard let current = sample(buffer) else { return nil }
        defer { reference = current }
        guard let reference, reference.count == current.count else { return nil }
        let perBlock = Self.grid * Self.grid
        var rects: [CGRect] = []
        for block in 0..<(cols * rows) {
            let base = block * perBlock
            var changed = false
            for i in base..<(base + perBlock) where abs(Int(current[i]) - Int(reference[i])) > Self.tolerance {
                changed = true
                break
            }
            if changed {
                let x = (block % cols) * Self.blockSize
                let y = (block / cols) * Self.blockSize
                rects.append(CGRect(
                    x: x,
                    y: y,
                    width: min(Self.blockSize, width - x),
                    height: min(Self.blockSize, height - y)
                ))
            }
        }
        return rects
    }

    private func sample(_ buffer: CVPixelBuffer) -> [UInt8]? {
        guard CVPixelBufferGetWidth(buffer) == width, CVPixelBufferGetHeight(buffer) == height,
              CVPixelBufferIsPlanar(buffer), CVPixelBufferGetPlaneCount(buffer) >= 1 else { return nil }
        guard CVPixelBufferLockBaseAddress(buffer, .readOnly) == kCVReturnSuccess else { return nil }
        defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddressOfPlane(buffer, 0) else { return nil }
        let rowBytes = CVPixelBufferGetBytesPerRowOfPlane(buffer, 0)
        let luma = base.assumingMemoryBound(to: UInt8.self)
        let step = Self.blockSize / Self.grid
        var out = [UInt8](repeating: 0, count: cols * rows * Self.grid * Self.grid)
        var i = 0
        for by in 0..<rows {
            for bx in 0..<cols {
                for sy in 0..<Self.grid {
                    let y = min(by * Self.blockSize + sy * step + step / 2, height - 1)
                    let row = luma + y * rowBytes
                    for sx in 0..<Self.grid {
                        let x = min(bx * Self.blockSize + sx * step + step / 2, width - 1)
                        out[i] = row[x]
                        i += 1
                    }
                }
            }
        }
        return out
    }
}
