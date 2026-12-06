import Foundation
import CoreVideo

/// Cuts one full-size 420v bi-planar frame into equal tile buffers taken from fixed pools.
final class TileCutter {
    let width: Int
    let height: Int
    let tilesX: Int
    let tilesY: Int
    let tileWidth: Int
    let tileHeight: Int

    var tileCount: Int { tilesX * tilesY }
    var fullMask: UInt8 { UInt8((1 << tileCount) - 1) }

    private var pools: [CVPixelBufferPool] = []

    init?(width: Int, height: Int, tilesX: Int, tilesY: Int) {
        guard tilesX > 0, tilesY > 0, tilesX * tilesY <= 8,
              width > 1, height > 1,
              width % tilesX == 0, height % tilesY == 0 else { return nil }
        let tileWidth = width / tilesX
        let tileHeight = height / tilesY
        guard tileWidth % 2 == 0, tileHeight % 2 == 0 else { return nil }

        self.width = width
        self.height = height
        self.tilesX = tilesX
        self.tilesY = tilesY
        self.tileWidth = tileWidth
        self.tileHeight = tileHeight

        var created: [CVPixelBufferPool] = []
        for _ in 0..<(tilesX * tilesY) {
            guard let pool = TileCutter.makePool(width: tileWidth, height: tileHeight) else { return nil }
            created.append(pool)
        }
        self.pools = created
    }

    func mask(forDirtyRects rects: [CGRect]) -> UInt8 {
        let valid = rects.compactMap { raw -> CGRect? in
            let rect = raw.standardized
            guard !rect.isNull, !rect.isEmpty,
                  rect.origin.x.isFinite, rect.origin.y.isFinite,
                  rect.width.isFinite, rect.height.isFinite else { return nil }
            return rect.insetBy(dx: -2, dy: -2)
        }
        if valid.isEmpty { return fullMask }
        var mask: UInt8 = 0
        for index in 0..<tileCount {
            let column = index % tilesX
            let row = index / tilesX
            let tile = CGRect(
                x: column * tileWidth,
                y: row * tileHeight,
                width: tileWidth,
                height: tileHeight
            )
            if valid.contains(where: { $0.intersects(tile) }) {
                mask |= UInt8(1 << index)
            }
        }
        return mask == 0 ? fullMask : mask
    }

    func cut(
        _ source: CVPixelBuffer,
        mask: UInt8,
        previous: CVPixelBuffer? = nil,
        requiredMask: UInt8 = 0xFF
    ) -> (copies: [(index: Int, buffer: CVPixelBuffer)], mask: UInt8)? {
        guard CVPixelBufferGetPixelFormatType(source) == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
              CVPixelBufferGetPlaneCount(source) >= 2,
              CVPixelBufferGetWidth(source) == width,
              CVPixelBufferGetHeight(source) == height,
              CVPixelBufferLockBaseAddress(source, .readOnly) == kCVReturnSuccess else { return nil }
        defer { CVPixelBufferUnlockBaseAddress(source, .readOnly) }

        var compareBuffer: CVPixelBuffer?
        if let prev = previous,
           prev !== source,
           mask & ~requiredMask != 0,
           CVPixelBufferGetPixelFormatType(prev) == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
           CVPixelBufferGetPlaneCount(prev) >= 2,
           CVPixelBufferGetWidth(prev) == width,
           CVPixelBufferGetHeight(prev) == height,
           CVPixelBufferLockBaseAddress(prev, .readOnly) == kCVReturnSuccess {
            compareBuffer = prev
        }
        defer {
            if let compareBuffer {
                CVPixelBufferUnlockBaseAddress(compareBuffer, .readOnly)
            }
        }

        var indices: [Int] = []
        indices.reserveCapacity(mask.nonzeroBitCount)
        for index in 0..<tileCount where mask & (1 << index) != 0 {
            indices.append(index)
        }
        var buffers = [CVPixelBuffer?](repeating: nil, count: indices.count)
        var unchanged = [Bool](repeating: false, count: indices.count)
        if indices.count <= 1 {
            for (pos, index) in indices.enumerated() {
                if let prev = compareBuffer,
                   requiredMask & (1 << index) == 0,
                   tilesEqual(source, prev, index: index) {
                    unchanged[pos] = true
                    continue
                }
                guard let tile = makeTile(source, index: index) else { return nil }
                buffers[pos] = tile
            }
        } else {
            buffers.withUnsafeMutableBufferPointer { bufPtr in
                unchanged.withUnsafeMutableBufferPointer { samePtr in
                    DispatchQueue.concurrentPerform(iterations: indices.count) { pos in
                        let index = indices[pos]
                        if let prev = compareBuffer,
                           requiredMask & (1 << index) == 0,
                           tilesEqual(source, prev, index: index) {
                            samePtr[pos] = true
                            return
                        }
                        bufPtr[pos] = makeTile(source, index: index)
                    }
                }
            }
        }
        var result: [(index: Int, buffer: CVPixelBuffer)] = []
        result.reserveCapacity(indices.count)
        var outMask: UInt8 = 0
        for (pos, index) in indices.enumerated() {
            if unchanged[pos] { continue }
            guard let tile = buffers[pos] else { return nil }
            result.append((index, tile))
            outMask |= UInt8(1 << index)
        }
        return (result, outMask)
    }

    func rect(forTile index: Int) -> CGRect {
        let column = index % tilesX
        let row = index / tilesX
        return CGRect(
            x: column * tileWidth,
            y: row * tileHeight,
            width: tileWidth,
            height: tileHeight
        )
    }

    private func tilesEqual(_ a: CVPixelBuffer, _ b: CVPixelBuffer, index: Int) -> Bool {
        let column = index % tilesX
        let row = index / tilesX
        for plane in 0..<2 {
            guard let aBase = CVPixelBufferGetBaseAddressOfPlane(a, plane),
                  let bBase = CVPixelBufferGetBaseAddressOfPlane(b, plane) else { return false }
            let aStride = CVPixelBufferGetBytesPerRowOfPlane(a, plane)
            let bStride = CVPixelBufferGetBytesPerRowOfPlane(b, plane)
            let aRows = CVPixelBufferGetHeightOfPlane(a, plane)
            let bRows = CVPixelBufferGetHeightOfPlane(b, plane)
            let rows = aRows / tilesY
            let startRow = row * rows
            let startCol = column * tileWidth
            guard aStride >= startCol + tileWidth,
                  bStride >= startCol + tileWidth,
                  aRows >= startRow + rows,
                  bRows >= startRow + rows else { return false }
            for line in 0..<rows {
                if memcmp(
                    aBase.advanced(by: (startRow + line) * aStride + startCol),
                    bBase.advanced(by: (startRow + line) * bStride + startCol),
                    tileWidth
                ) != 0 {
                    return false
                }
            }
        }
        return true
    }

    private func makeTile(_ source: CVPixelBuffer, index: Int) -> CVPixelBuffer? {
        var tile: CVPixelBuffer?
        guard CVPixelBufferPoolCreatePixelBuffer(kCFAllocatorDefault, pools[index], &tile) == kCVReturnSuccess,
              let tile else { return nil }
        guard CVPixelBufferLockBaseAddress(tile, []) == kCVReturnSuccess else { return nil }
        defer { CVPixelBufferUnlockBaseAddress(tile, []) }

        let column = index % tilesX
        let row = index / tilesX
        for plane in 0..<2 {
            guard let sourceBase = CVPixelBufferGetBaseAddressOfPlane(source, plane),
                  let tileBase = CVPixelBufferGetBaseAddressOfPlane(tile, plane) else { return nil }
            let sourceStride = CVPixelBufferGetBytesPerRowOfPlane(source, plane)
            let tileStride = CVPixelBufferGetBytesPerRowOfPlane(tile, plane)
            let sourceRows = CVPixelBufferGetHeightOfPlane(source, plane)
            let rows = CVPixelBufferGetHeightOfPlane(tile, plane)
            let sourceRow = row * rows
            let sourceColumn = column * tileWidth
            guard sourceStride >= sourceColumn + tileWidth,
                  tileStride >= tileWidth,
                  sourceRows >= sourceRow + rows else { return nil }
            for line in 0..<rows {
                memcpy(
                    tileBase.advanced(by: line * tileStride),
                    sourceBase.advanced(by: (sourceRow + line) * sourceStride + sourceColumn),
                    tileWidth
                )
            }
        }
        CVBufferPropagateAttachments(source, tile)
        return tile
    }

    private static func makePool(width: Int, height: Int) -> CVPixelBufferPool? {
        let bufferAttributes: [CFString: Any] = [
            kCVPixelBufferPixelFormatTypeKey: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
            kCVPixelBufferWidthKey: width,
            kCVPixelBufferHeightKey: height,
            kCVPixelBufferIOSurfacePropertiesKey: [:] as CFDictionary,
            kCVPixelBufferCGImageCompatibilityKey: false,
            kCVPixelBufferCGBitmapContextCompatibilityKey: false,
        ]
        let poolAttributes: [CFString: Any] = [
            kCVPixelBufferPoolMinimumBufferCountKey: 6,
        ]
        var pool: CVPixelBufferPool?
        let status = CVPixelBufferPoolCreate(
            kCFAllocatorDefault,
            poolAttributes as CFDictionary,
            bufferAttributes as CFDictionary,
            &pool
        )
        guard status == kCVReturnSuccess else {
            log("tiles: CVPixelBufferPoolCreate failed (\(status))")
            return nil
        }
        return pool
    }
}
