import Foundation
import CoreGraphics
import ImageIO
import UniformTypeIdentifiers

struct BlockRect: Equatable {
    let colStart: Int
    let colEnd: Int
    let rowStart: Int
    let rowEnd: Int
    let x: Int
    let y: Int
    let width: Int
    let height: Int

    var cgRect: CGRect {
        CGRect(x: x, y: y, width: width, height: height)
    }
}

struct BlockMask {
    let cols: Int
    let rows: Int
    let widthPx: Int
    let heightPx: Int
    private var words: [UInt64]

    init(cols: Int, rows: Int, widthPx: Int, heightPx: Int) {
        self.cols = cols
        self.rows = rows
        self.widthPx = widthPx
        self.heightPx = heightPx
        let count = cols * rows
        self.words = [UInt64](repeating: 0, count: (count + 63) / 64)
    }

    var isEmpty: Bool {
        words.allSatisfy { $0 == 0 }
    }

    mutating func set(index: Int) {
        words[index >> 6] |= (1 &<< (index & 63))
    }

    func contains(index: Int) -> Bool {
        (words[index >> 6] & (1 &<< (index & 63))) != 0
    }

    mutating func setAll() {
        let count = cols * rows
        guard count > 0 else { return }
        for i in 0..<words.count {
            words[i] = ~UInt64(0)
        }
        let remainder = count & 63
        if remainder != 0 {
            words[words.count - 1] = (1 &<< remainder) - 1
        }
    }

    mutating func clear() {
        for i in 0..<words.count {
            words[i] = 0
        }
    }

    mutating func formUnion(_ other: BlockMask) {
        guard words.count == other.words.count else { return }
        for i in 0..<words.count {
            words[i] |= other.words[i]
        }
    }

    func forEachSetIndex(_ body: (Int) -> Void) {
        let count = cols * rows
        for wordIndex in 0..<words.count {
            var word = words[wordIndex]
            let base = wordIndex << 6
            while word != 0 {
                let bit = word.trailingZeroBitCount
                let index = base + bit
                if index < count {
                    body(index)
                }
                word &= word - 1
            }
        }
    }

    func mergedRects(maxBlockRows: Int? = nil) -> [BlockRect] {
        struct ActiveRun {
            let colStart: Int
            let colEnd: Int
            let rowStart: Int
            var rowEnd: Int
        }

        var finished: [ActiveRun] = []
        var active: [ActiveRun] = []

        for row in 0..<rows {
            var nextActive: [ActiveRun] = []
            var col = 0
            while col < cols {
                while col < cols && !contains(index: row * cols + col) {
                    col += 1
                }
                if col >= cols { break }
                let start = col
                while col < cols && contains(index: row * cols + col) {
                    col += 1
                }
                let end = col

                if let matchIndex = active.firstIndex(where: {
                    $0.colStart == start && $0.colEnd == end && $0.rowEnd == row
                        && (maxBlockRows == nil || ($0.rowEnd - $0.rowStart) < maxBlockRows!)
                }) {
                    var run = active.remove(at: matchIndex)
                    run.rowEnd = row + 1
                    nextActive.append(run)
                } else {
                    nextActive.append(ActiveRun(colStart: start, colEnd: end, rowStart: row, rowEnd: row + 1))
                }
            }
            finished.append(contentsOf: active)
            active = nextActive
        }
        finished.append(contentsOf: active)

        return finished.map { run in
            let x = run.colStart * StillTracker.blockSize
            let y = run.rowStart * StillTracker.blockSize
            let x2 = min(run.colEnd * StillTracker.blockSize, widthPx)
            let y2 = min(run.rowEnd * StillTracker.blockSize, heightPx)
            return BlockRect(
                colStart: run.colStart,
                colEnd: run.colEnd,
                rowStart: run.rowStart,
                rowEnd: run.rowEnd,
                x: x,
                y: y,
                width: x2 - x,
                height: y2 - y
            )
        }
    }
}

final class StillTracker {
    static let blockSize = 64
    static let maxStillBlockRows = 5
    static let maxStillBlockRowsWifi = 3
    static let usbBytesPerSecond: Double = 24_000_000
    static let wifiBytesPerSecond: Double = 8_000_000

    let widthPx: Int
    let heightPx: Int
    let cols: Int
    let rows: Int
    var blockCount: Int { cols * rows }

    private var settled: [Bool]
    private(set) var settledCount = 0
    private var lastDirtyAt: [Double]
    private var lastDirtyEpoch: [UInt64]
    private var dirtyEpoch: UInt64 = 0
    private(set) var hasReceivedFrame = false

    private let bytesPerSecond: Double
    private let burstBytes: Double
    private var tokens: Double
    private var lastRefillAt: Double

    init(widthPx: Int, heightPx: Int, isLoopback: Bool, now: Double) {
        self.widthPx = widthPx
        self.heightPx = heightPx
        self.cols = (widthPx + StillTracker.blockSize - 1) / StillTracker.blockSize
        self.rows = (heightPx + StillTracker.blockSize - 1) / StillTracker.blockSize
        let count = self.cols * self.rows
        self.settled = [Bool](repeating: false, count: count)
        self.lastDirtyAt = [Double](repeating: now, count: count)
        self.lastDirtyEpoch = [UInt64](repeating: 0, count: count)
        self.bytesPerSecond = isLoopback ? StillTracker.usbBytesPerSecond : StillTracker.wifiBytesPerSecond
        self.burstBytes = self.bytesPerSecond * 0.2
        self.tokens = self.burstBytes
        self.lastRefillAt = now
    }

    func emptyMask() -> BlockMask {
        BlockMask(cols: cols, rows: rows, widthPx: widthPx, heightPx: heightPx)
    }

    func fullMask() -> BlockMask {
        var mask = emptyMask()
        mask.setAll()
        return mask
    }

    func settledMask() -> BlockMask {
        var mask = emptyMask()
        for idx in 0..<settled.count where settled[idx] {
            mask.set(index: idx)
        }
        return mask
    }

    func mask(forDirtyRects rects: [CGRect], unknown: Bool) -> BlockMask {
        if unknown || rects.isEmpty {
            return fullMask()
        }
        var mask = emptyMask()
        let bounds = CGRect(x: 0, y: 0, width: widthPx, height: heightPx)
        for raw in rects {
            let clipped = raw.standardized.intersection(bounds)
            guard !clipped.isNull, !clipped.isEmpty,
                  clipped.origin.x.isFinite, clipped.origin.y.isFinite,
                  clipped.width.isFinite, clipped.height.isFinite else { continue }
            let c0 = max(0, Int(floor(clipped.minX / Double(StillTracker.blockSize))))
            let r0 = max(0, Int(floor(clipped.minY / Double(StillTracker.blockSize))))
            let c1 = min(cols, Int(ceil(clipped.maxX / Double(StillTracker.blockSize))))
            let r1 = min(rows, Int(ceil(clipped.maxY / Double(StillTracker.blockSize))))
            guard c0 < c1, r0 < r1 else { continue }
            for row in r0..<r1 {
                let rowOffset = row * cols
                for col in c0..<c1 {
                    mask.set(index: rowOffset + col)
                }
            }
        }
        return mask
    }

    func markDirty(_ mask: BlockMask, now: Double) {
        hasReceivedFrame = true
        guard !mask.isEmpty else { return }
        dirtyEpoch &+= 1
        let epoch = dirtyEpoch
        mask.forEachSetIndex { idx in
            lastDirtyAt[idx] = now
            lastDirtyEpoch[idx] = epoch
        }
    }

    func markAllDirty(now: Double) -> BlockMask {
        let all = fullMask()
        dirtyEpoch &+= 1
        let epoch = dirtyEpoch
        for idx in 0..<lastDirtyAt.count {
            lastDirtyAt[idx] = now
            lastDirtyEpoch[idx] = epoch
        }
        return all
    }

    func touchAllQuietStart(now: Double) {
        hasReceivedFrame = true
        dirtyEpoch &+= 1
        let epoch = dirtyEpoch
        for idx in 0..<lastDirtyAt.count {
            lastDirtyAt[idx] = now
            lastDirtyEpoch[idx] = epoch
        }
    }

    func consumeDirtyForSend(_ mask: BlockMask) -> [BlockRect]? {
        guard settledCount > 0, !mask.isEmpty else { return nil }
        mask.forEachSetIndex { idx in
            if settled[idx] {
                settled[idx] = false
                settledCount -= 1
            }
        }
        return mask.mergedRects(maxBlockRows: nil)
    }

    func readyRects(
        now: Double,
        quietSeconds: Double = 0.2,
        maxBlockRows: Int
    ) -> (rects: [BlockRect], snapshotEpoch: UInt64)? {
        guard hasReceivedFrame else { return nil }
        var ready = emptyMask()
        for idx in 0..<settled.count {
            if !settled[idx], (now - lastDirtyAt[idx]) >= quietSeconds {
                ready.set(index: idx)
            }
        }
        guard !ready.isEmpty else { return nil }
        let rects = ready.mergedRects(maxBlockRows: maxBlockRows)
        return rects.isEmpty ? nil : (rects, dirtyEpoch)
    }

    func canSendRect(_ rect: BlockRect, snapshotEpoch: UInt64) -> Bool {
        for row in rect.rowStart..<rect.rowEnd {
            let rowOffset = row * cols
            for col in rect.colStart..<rect.colEnd {
                let idx = rowOffset + col
                if settled[idx] || lastDirtyEpoch[idx] > snapshotEpoch {
                    return false
                }
            }
        }
        return true
    }

    func markSettled(_ rect: BlockRect) {
        for row in rect.rowStart..<rect.rowEnd {
            let rowOffset = row * cols
            for col in rect.colStart..<rect.colEnd {
                let idx = rowOffset + col
                if !settled[idx] {
                    settled[idx] = true
                    settledCount += 1
                }
            }
        }
    }

    func refillBudget(now: Double) {
        let elapsed = max(0, min(now - lastRefillAt, 1.0))
        tokens = min(burstBytes, tokens + elapsed * bytesPerSecond)
        lastRefillAt = now
    }

    func hasBudget(now: Double) -> Bool {
        refillBudget(now: now)
        return tokens > 0
    }

    func consumeBudget(bytes: Int, now: Double) -> Bool {
        refillBudget(now: now)
        let needed = Double(bytes)
        if tokens >= needed || (tokens >= burstBytes && needed > burstBytes) {
            tokens -= needed
            return true
        }
        return false
    }

    static func dirtyPayload(ptsMicros: UInt64, rects: [BlockRect]) -> Data {
        var data = Data(capacity: 10 + rects.count * 8)
        appendBigEndian(&data, ptsMicros)
        appendBigEndian(&data, UInt16(rects.count))
        for rect in rects {
            appendBigEndian(&data, UInt16(rect.x))
            appendBigEndian(&data, UInt16(rect.y))
            appendBigEndian(&data, UInt16(rect.width))
            appendBigEndian(&data, UInt16(rect.height))
        }
        return data
    }

    static func stillPayload(ptsMicros: UInt64, rect: BlockRect, png: Data) -> Data {
        var data = Data(capacity: 17 + png.count)
        appendBigEndian(&data, ptsMicros)
        appendBigEndian(&data, UInt16(rect.x))
        appendBigEndian(&data, UInt16(rect.y))
        appendBigEndian(&data, UInt16(rect.width))
        appendBigEndian(&data, UInt16(rect.height))
        data.append(1)
        data.append(png)
        return data
    }

    static func encodePNGs(image: CGImage, rects: [BlockRect]) -> [(rect: BlockRect, png: Data)] {
        let source = opaqueImage(from: image)
        if rects.count == 1 {
            guard let png = cropAndEncodePNG(source: source, rect: rects[0]) else { return [] }
            return [(rects[0], png)]
        }
        var encoded = [Data?](repeating: nil, count: rects.count)
        encoded.withUnsafeMutableBufferPointer { buffer in
            DispatchQueue.concurrentPerform(iterations: rects.count) { index in
                buffer[index] = cropAndEncodePNG(source: source, rect: rects[index])
            }
        }
        var result: [(rect: BlockRect, png: Data)] = []
        result.reserveCapacity(rects.count)
        for index in 0..<rects.count {
            if let png = encoded[index] {
                result.append((rects[index], png))
            }
        }
        return result
    }

    private static func opaqueImage(from image: CGImage) -> CGImage {
        guard image.bitsPerComponent == 8,
              image.bitsPerPixel == 32,
              let provider = image.dataProvider,
              let colorSpace = image.colorSpace else {
            return image
        }
        let targetAlpha: CGImageAlphaInfo
        switch image.alphaInfo {
        case .premultipliedFirst, .first:
            targetAlpha = .noneSkipFirst
        case .premultipliedLast, .last:
            targetAlpha = .noneSkipLast
        default:
            return image
        }
        let info = CGBitmapInfo(
            rawValue: (image.bitmapInfo.rawValue & ~CGBitmapInfo.alphaInfoMask.rawValue) | targetAlpha.rawValue
        )
        return CGImage(
            width: image.width,
            height: image.height,
            bitsPerComponent: image.bitsPerComponent,
            bitsPerPixel: image.bitsPerPixel,
            bytesPerRow: image.bytesPerRow,
            space: colorSpace,
            bitmapInfo: info,
            provider: provider,
            decode: image.decode,
            shouldInterpolate: image.shouldInterpolate,
            intent: image.renderingIntent
        ) ?? image
    }

    private static func cropAndEncodePNG(source: CGImage, rect: BlockRect) -> Data? {
        guard let cropped = source.cropping(to: rect.cgRect),
              cropped.width == rect.width,
              cropped.height == rect.height else { return nil }
        let output = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(
            output,
            UTType.png.identifier as CFString,
            1,
            nil
        ) else { return nil }
        CGImageDestinationAddImage(destination, cropped, nil)
        guard CGImageDestinationFinalize(destination) else { return nil }
        return output as Data
    }

    private static func appendBigEndian<T: FixedWidthInteger>(_ data: inout Data, _ value: T) {
        var big = value.bigEndian
        withUnsafeBytes(of: &big) { data.append(contentsOf: $0) }
    }
}
