import Foundation
import CoreVideo
import IOSurface
import Metal

/// Headless check for `RegionGPU` (`docs/specs/01-lossless-regions.md` §4.3). There is no display
/// in the test harness, so it builds IOSurfaces itself and compares against a CPU reference.
enum RegionGPUCheck {
    private struct Failure: Error {
        let step: String
    }

    static func run() -> Int32 {
        do {
            try check(width: 2400, height: 1600)
            try check(width: 200, height: 130)
            print("REGION GPU OK")
            return 0
        } catch let failure as Failure {
            print("REGION GPU FAIL: \(failure.step)")
            return 1
        } catch {
            print("REGION GPU FAIL: unexpected (\(error))")
            return 1
        }
    }

    private static func check(width: Int, height: Int) throws {
        guard let gpu = RegionGPU(width: width, height: height) else {
            throw Failure(step: "RegionGPU init \(width)x\(height) (Metal device or pipeline)")
        }
        guard let (buffer, surface) = makeSurface(width: width, height: height) else {
            throw Failure(step: "IOSurface \(width)x\(height)")
        }
        let blocksX = gpu.blocksX
        let blocksY = gpu.blocksY
        let allBlocks = Set(0..<(blocksX * blocksY))

        gpu.invalidateReference()
        let first = indices(of: gpu.changedBlocks(surface))
        guard first == allBlocks else {
            throw Failure(step: "changedBlocks after invalidateReference returned \(first.count) of \(allBlocks.count) blocks")
        }

        let fullRect = BlockRect(
            colStart: 0,
            colEnd: blocksX,
            rowStart: 0,
            rowEnd: blocksY,
            x: 0,
            y: 0,
            width: width,
            height: height
        )
        gpu.commit(surface, rects: [fullRect])
        guard indices(of: gpu.changedBlocks(surface)).isEmpty else {
            throw Failure(step: "changedBlocks after committing the whole canvas is not empty")
        }

        let touched = Set([
            min(1, blocksY - 1) * blocksX + min(2, blocksX - 1),
            min(4, blocksY - 1) * blocksX + min(7, blocksX - 1),
            (blocksY - 1) * blocksX + (blocksX - 1),
        ])
        for index in touched {
            mutate(buffer, blockIndex: index, blocksX: blocksX, width: width, height: height)
        }
        let actualAfterMutation = indices(of: gpu.changedBlocks(surface))
        guard actualAfterMutation == touched else {
            throw Failure(step: "changedBlocks returned \(actualAfterMutation.sorted()), expected \(touched.sorted())")
        }

        let packRect = BlockRect(
            colStart: 1,
            colEnd: 3,
            rowStart: 0,
            rowEnd: 1,
            x: 64,
            y: 0,
            width: 128,
            height: 64
        )
        let packStart = DispatchTime.now().uptimeNanoseconds
        let packed = gpu.packAndCommit(surface, rects: [packRect], alsoCommit: [])
        let packEnd = DispatchTime.now().uptimeNanoseconds
        let expected = cpuRGB(buffer, rect: packRect)
        guard packed.count == expected.count, packed.count == packRect.width * packRect.height * 3 else {
            throw Failure(step: "packed \(packed.count) bytes, expected \(expected.count)")
        }
        let packedBytes = Array(packed)
        guard packedBytes == expected else {
            throw Failure(step: "packed RGB differs from the CPU reference")
        }

        let rectBlocks = Set([1, 2])
        let remaining = indices(of: gpu.changedBlocks(surface))
        guard remaining == Set(touched).subtracting(rectBlocks) else {
            throw Failure(step: "changedBlocks after packAndCommit is wrong (\(remaining))")
        }

        let untouched = 0
        var forced = BlockMask(cols: blocksX, rows: blocksY, widthPx: width, heightPx: height)
        forced.set(index: untouched)
        gpu.invalidate(blocks: forced)
        guard indices(of: gpu.changedBlocks(surface)).contains(untouched) else {
            throw Failure(step: "invalidate(blocks:) did not force a block dirty")
        }

        var diffTotal: UInt64 = 0
        var packTotal: UInt64 = 0
        let rounds = 10
        for _ in 0..<rounds {
            let start = DispatchTime.now().uptimeNanoseconds
            _ = gpu.changedBlocks(surface)
            diffTotal += DispatchTime.now().uptimeNanoseconds - start

            let packTurbo = DispatchTime.now().uptimeNanoseconds
            _ = gpu.packAndCommit(surface, rects: [packRect], alsoCommit: [])
            packTotal += DispatchTime.now().uptimeNanoseconds - packTurbo
        }
        let diffMs = Double(diffTotal) / Double(rounds) / 1_000_000.0
        let packMs = Double(packTotal) / Double(rounds) / 1_000_000.0
        let singlePackMs = Double(packEnd - packStart) / 1_000_000.0
        print("region gpu \(width)x\(height): diff avg \(String(format: "%.3f", diffMs)) ms, "
            + "pack avg \(String(format: "%.3f", packMs)) ms (first \(String(format: "%.3f", singlePackMs)) ms)")
    }

    private static func indices(of mask: BlockMask) -> Set<Int> {
        var result = Set<Int>()
        mask.forEachSetIndex { result.insert($0) }
        return result
    }

    private static func makeSurface(width: Int, height: Int) -> (CVPixelBuffer, IOSurface)? {
        var buffer: CVPixelBuffer?
        let attributes: [CFString: Any] = [
            kCVPixelBufferIOSurfacePropertiesKey: [:] as CFDictionary,
            kCVPixelBufferMetalCompatibilityKey: true,
        ]
        guard CVPixelBufferCreate(
            kCFAllocatorDefault,
            width,
            height,
            kCVPixelFormatType_32BGRA,
            attributes as CFDictionary,
            &buffer
        ) == kCVReturnSuccess, let buffer else { return nil }
        guard CVPixelBufferLockBaseAddress(buffer, []) == kCVReturnSuccess,
              let base = CVPixelBufferGetBaseAddress(buffer) else { return nil }
        let bytesPerRow = CVPixelBufferGetBytesPerRow(buffer)
        let pixels = base.assumingMemoryBound(to: UInt8.self)
        for y in 0..<height {
            for x in 0..<width {
                let index = y * bytesPerRow + x * 4
                pixels[index + 0] = UInt8((x * 3 + y) & 255)
                pixels[index + 1] = UInt8((x ^ y) & 255)
                pixels[index + 2] = UInt8((7 * x + 3 * y) & 255)
                pixels[index + 3] = 255
            }
        }
        CVPixelBufferUnlockBaseAddress(buffer, [])
        guard let surface = CVPixelBufferGetIOSurface(buffer)?.takeUnretainedValue() else { return nil }
        return (buffer, surface)
    }

    private static func mutate(_ buffer: CVPixelBuffer, blockIndex: Int, blocksX: Int, width: Int, height: Int) {
        guard CVPixelBufferLockBaseAddress(buffer, []) == kCVReturnSuccess,
              let base = CVPixelBufferGetBaseAddress(buffer) else { return }
        let bytesPerRow = CVPixelBufferGetBytesPerRow(buffer)
        let pixels = base.assumingMemoryBound(to: UInt8.self)
        let col = blockIndex % blocksX
        let row = blockIndex / blocksX
        let x = min(width - 1, col * RegionWire.blockSize + 7)
        let y = min(height - 1, row * RegionWire.blockSize + 11)
        let index = y * bytesPerRow + x * 4
        pixels[index + 0] ^= 0x55
        pixels[index + 1] ^= 0x33
        pixels[index + 2] ^= 0x0F
        CVPixelBufferUnlockBaseAddress(buffer, [])
    }

    private static func cpuRGB(_ buffer: CVPixelBuffer, rect: BlockRect) -> [UInt8] {
        guard CVPixelBufferLockBaseAddress(buffer, []) == kCVReturnSuccess,
              let base = CVPixelBufferGetBaseAddress(buffer) else { return [] }
        defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
        return RegionWire.rgbFromBGRA(
            base,
            bytesPerRow: CVPixelBufferGetBytesPerRow(buffer),
            rect: RegionRect(rect)
        )
    }
}
