import Foundation
import CoreVideo
import IOSurface
import Metal

/// Metal side of the lossless region path: exact 64 px block diff against a reference texture,
/// and RGB24 packing of the rects that go out (`docs/specs/01-lossless-regions.md` §4.3).
final class RegionGPU {
    let width: Int
    let height: Int
    let blocksX: Int
    let blocksY: Int

    private let device: MTLDevice
    private let queue: MTLCommandQueue
    private let segmentDiffPipeline: MTLComputePipelineState
    private let shiftMismatchPipeline: MTLComputePipelineState
    private let probeHashPipeline: MTLComputePipelineState
    private let referenceMatchPipeline: MTLComputePipelineState
    private let packPipeline: MTLComputePipelineState
    private let reference: MTLTexture
    private let segmentBits: MTLBuffer
    private let segmentBitsLength: Int
    private let probePositionsBuffer: MTLBuffer
    private let probeHashesBuffer: MTLBuffer
    private let probeUniformsBuffer: MTLBuffer
    private let sortedHashesBuffer: MTLBuffer
    private let matchCountBuffer: MTLBuffer
    private let matchesBuffer: MTLBuffer
    private let staging: MTLBuffer
    private let stagingLength: Int
    private var scratch: MTLTexture?

    private var surfaceTextures: [IOSurfaceID: MTLTexture] = [:]
    private var surfaceOrder: [IOSurfaceID] = []
    private var forceDirty: BlockMask
    private var referenceInvalid = false

    private static let textureCacheLimit = 16

    init?(width: Int, height: Int) {
        guard width > 1, height > 1,
              let device = MTLCreateSystemDefaultDevice(),
              let queue = device.makeCommandQueue() else { return nil }
        self.width = width
        self.height = height
        self.blocksX = (width + RegionWire.blockSize - 1) / RegionWire.blockSize
        self.blocksY = (height + RegionWire.blockSize - 1) / RegionWire.blockSize
        self.device = device
        self.queue = queue

        let source = """
        #include <metal_stdlib>
        using namespace metal;

        // One bit per (pixel row, 64 px block column), set when any pixel of the segment changed.
        kernel void regionSegmentDiff(texture2d<uint, access::read> current [[texture(0)]],
                                      texture2d<uint, access::read> reference [[texture(1)]],
                                      device atomic_uint *bits [[buffer(0)]],
                                      constant uint &blocksX [[buffer(1)]],
                                      uint2 gid [[thread_position_in_grid]]) {
            if (gid.x >= current.get_width() || gid.y >= current.get_height()) { return; }
            if (current.read(gid).r != reference.read(gid).r) {
                uint index = gid.y * blocksX + (gid.x >> 6);
                atomic_fetch_or_explicit(&bits[index >> 5], 1u << (index & 31), memory_order_relaxed);
            }
        }

        // Segments of `area` where content is not the reference moved by `shift`.
        kernel void regionShiftMismatch(texture2d<uint, access::read> current [[texture(0)]],
                                        texture2d<uint, access::read> reference [[texture(1)]],
                                        device atomic_uint *bits [[buffer(0)]],
                                        constant uint2 &origin [[buffer(1)]],
                                        constant int2 &shift [[buffer(2)]],
                                        constant uint &blocksX [[buffer(3)]],
                                        uint2 gid [[thread_position_in_grid]]) {
            uint2 p = origin + gid;
            if (p.x >= current.get_width() || p.y >= current.get_height()) { return; }
            int2 s = int2(p) - shift;
            bool mismatch = s.x < 0 || s.y < 0
                || s.x + 1 > int(current.get_width()) || s.y + 1 > int(current.get_height());
            if (!mismatch) {
                mismatch = current.read(p).r != reference.read(uint2(s)).r;
            }
            if (mismatch) {
                uint index = p.y * blocksX + (p.x >> 6);
                atomic_fetch_or_explicit(&bits[index >> 5], 1u << (index & 31), memory_order_relaxed);
            }
        }

        constant ulong kHashPrime = 0x100000001B3ul;

        // 64-bit polynomial hash of a 64 px row window, and whether all its pixels are equal.
        kernel void regionProbeHash(texture2d<uint, access::read> current [[texture(0)]],
                                    device ulong *hashes [[buffer(0)]],
                                    device uint *uniforms [[buffer(1)]],
                                    constant uint2 *positions [[buffer(2)]],
                                    constant uint &count [[buffer(3)]],
                                    uint gid [[thread_position_in_grid]]) {
            if (gid >= count) { return; }
            uint2 p = positions[gid];
            uint first = current.read(p).r;
            ulong h = 0;
            uint uniform = 1;
            for (uint k = 0; k < 64; ++k) {
                uint v = current.read(uint2(p.x + k, p.y)).r;
                if (v != first) { uniform = 0; }
                h = h * kHashPrime + ulong(v);
            }
            hashes[gid] = h;
            uniforms[gid] = uniform;
        }

        // Reference positions whose row-window hash is in `sortedHashes`, appended until `limit`.
        kernel void regionReferenceMatch(texture2d<uint, access::read> reference [[texture(0)]],
                                         device const ulong *sortedHashes [[buffer(0)]],
                                         constant uint &hashCount [[buffer(1)]],
                                         constant uint2 &areaOrigin [[buffer(2)]],
                                         constant uint2 &areaSize [[buffer(3)]],
                                         device atomic_uint *matchCount [[buffer(4)]],
                                         device int3 *matches [[buffer(5)]],
                                         constant uint &limit [[buffer(6)]],
                                         uint2 gid [[thread_position_in_grid]]) {
            if (gid.x + 64 > areaSize.x || gid.y >= areaSize.y) { return; }
            uint2 p = areaOrigin + gid;
            ulong h = 0;
            for (uint k = 0; k < 64; ++k) {
                h = h * kHashPrime + ulong(reference.read(uint2(p.x + k, p.y)).r);
            }
            uint lo = 0;
            uint hi = hashCount;
            while (lo < hi) {
                uint mid = (lo + hi) >> 1;
                if (sortedHashes[mid] < h) { lo = mid + 1; } else { hi = mid; }
            }
            if (lo >= hashCount || sortedHashes[lo] != h) { return; }
            uint slot = atomic_fetch_add_explicit(matchCount, 1u, memory_order_relaxed);
            if (slot < limit) {
                matches[slot] = int3(int(p.x), int(p.y), int(lo));
            }
        }

        kernel void regionPack(texture2d<uint, access::read> current [[texture(0)]],
                               device uchar *staging [[buffer(0)]],
                               constant uint2 &origin [[buffer(1)]],
                               constant uint &rectW [[buffer(2)]],
                               constant uint &offset [[buffer(3)]],
                               uint2 gid [[thread_position_in_grid]]) {
            if (gid.x >= rectW) { return; }
            uint v = current.read(uint2(origin.x + gid.x, origin.y + gid.y)).r;
            uint i = gid.y * rectW + gid.x;
            staging[offset + 3 * i + 0] = (v >> 16) & 0xff;
            staging[offset + 3 * i + 1] = (v >> 8) & 0xff;
            staging[offset + 3 * i + 2] = v & 0xff;
        }
        """
        guard let library = try? device.makeLibrary(source: source, options: nil),
              let segmentDiff = library.makeFunction(name: "regionSegmentDiff"),
              let shiftMismatch = library.makeFunction(name: "regionShiftMismatch"),
              let probeHash = library.makeFunction(name: "regionProbeHash"),
              let referenceMatch = library.makeFunction(name: "regionReferenceMatch"),
              let pack = library.makeFunction(name: "regionPack"),
              let segmentDiffPipeline = try? device.makeComputePipelineState(function: segmentDiff),
              let shiftMismatchPipeline = try? device.makeComputePipelineState(function: shiftMismatch),
              let probeHashPipeline = try? device.makeComputePipelineState(function: probeHash),
              let referenceMatchPipeline = try? device.makeComputePipelineState(function: referenceMatch),
              let packPipeline = try? device.makeComputePipelineState(function: pack) else { return nil }
        self.segmentDiffPipeline = segmentDiffPipeline
        self.shiftMismatchPipeline = shiftMismatchPipeline
        self.probeHashPipeline = probeHashPipeline
        self.referenceMatchPipeline = referenceMatchPipeline
        self.packPipeline = packPipeline

        let referenceDescriptor = MTLTextureDescriptor.texture2DDescriptor(
            pixelFormat: .r32Uint,
            width: width,
            height: height,
            mipmapped: false
        )
        referenceDescriptor.usage = [.shaderRead]
        referenceDescriptor.storageMode = .private
        guard let reference = device.makeTexture(descriptor: referenceDescriptor) else { return nil }
        self.reference = reference

        let segments = width * self.blocksX
        let segmentBitsLength = max(16, ((segments + 31) / 32) * MemoryLayout<UInt32>.stride)
        guard let bits = device.makeBuffer(length: segmentBitsLength, options: .storageModeShared) else { return nil }
        self.segmentBits = bits
        self.segmentBitsLength = segmentBitsLength

        // Copy detection works on at most 512 probes and 65,536 reference matches (§5.2).
        guard let positions = device.makeBuffer(length: 512 * MemoryLayout<SIMD2<UInt32>>.stride,
                                                options: .storageModeShared),
              let hashes = device.makeBuffer(length: 512 * MemoryLayout<UInt64>.stride,
                                             options: .storageModeShared),
              let uniforms = device.makeBuffer(length: 512 * MemoryLayout<UInt32>.stride,
                                               options: .storageModeShared),
              let sorted = device.makeBuffer(length: 512 * MemoryLayout<UInt64>.stride,
                                             options: .storageModeShared),
              let matchCount = device.makeBuffer(length: MemoryLayout<UInt32>.stride,
                                                options: .storageModeShared),
              let matches = device.makeBuffer(length: 65_536 * MemoryLayout<SIMD3<Int32>>.stride,
                                              options: .storageModeShared) else { return nil }
        self.probePositionsBuffer = positions
        self.probeHashesBuffer = hashes
        self.probeUniformsBuffer = uniforms
        self.sortedHashesBuffer = sorted
        self.matchCountBuffer = matchCount
        self.matchesBuffer = matches

        let stagingLength = width * height * 3
        guard let staging = device.makeBuffer(length: stagingLength, options: .storageModeShared) else { return nil }
        self.staging = staging
        self.stagingLength = stagingLength
        self.forceDirty = BlockMask(cols: self.blocksX, rows: self.blocksY, widthPx: width, heightPx: height)
    }

    func fullMask() -> BlockMask {
        var mask = BlockMask(cols: blocksX, rows: blocksY, widthPx: width, heightPx: height)
        mask.setAll()
        return mask
    }

    func invalidateReference() {
        referenceInvalid = true
    }

    func invalidate(blocks: BlockMask) {
        forceDirty.formUnion(blocks)
    }

    /// Blocks that differ between `surface` and the reference. Synchronous.
    func changedBlocks(_ surface: IOSurface) -> BlockMask {
        changedSegments(surface).blocks(blocksY: blocksY)
    }

    /// Segments (pixel rows of 64 px block columns) that differ between `surface` and the
    /// reference. Synchronous.
    func changedSegments(_ surface: IOSurface) -> SegmentMask {
        var result = SegmentMask(blocksX: blocksX, height: height, widthPx: width)
        if referenceInvalid {
            result.setAll()
            forceDirty.clear()
            return result
        }
        guard let source = sourceTexture(surface), let commandBuffer = queue.makeCommandBuffer(),
              let blit = commandBuffer.makeBlitCommandEncoder() else {
            result.setAll()
            return result
        }
        blit.fill(buffer: segmentBits, range: 0..<segmentBitsLength, value: 0)
        blit.endEncoding()
        guard let encoder = commandBuffer.makeComputeCommandEncoder() else {
            result.setAll()
            return result
        }
        encoder.setComputePipelineState(segmentDiffPipeline)
        encoder.setTexture(source, index: 0)
        encoder.setTexture(reference, index: 1)
        encoder.setBuffer(segmentBits, offset: 0, index: 0)
        var blocksXValue = UInt32(blocksX)
        encoder.setBytes(&blocksXValue, length: MemoryLayout<UInt32>.size, index: 1)
        encoder.dispatchThreads(
            MTLSize(width: width, height: height, depth: 1),
            threadsPerThreadgroup: MTLSize(width: 32, height: 8, depth: 1)
        )
        encoder.endEncoding()
        commandBuffer.commit()
        commandBuffer.waitUntilCompleted()

        let words = segmentBits.contents().bindMemory(to: UInt32.self, capacity: segmentBitsLength / 4)
        for wordIndex in 0..<(segmentBitsLength / 4) where words[wordIndex] != 0 {
            var word = words[wordIndex]
            while word != 0 {
                let index = wordIndex * 32 + word.trailingZeroBitCount
                result.set(index: index)
                word &= word - 1
            }
        }
        forceDirty.forEachSetIndex { result.setBlock($0) }
        forceDirty.clear()
        return result
    }

    /// Segments in `area`, with block-column aligned x, where a pixel `p` has `p - shift` outside
    /// the canvas or `current[p] != reference[p - shift]`. Segments outside `area` stay 0.
    func shiftMismatch(_ surface: IOSurface, shift: (dx: Int, dy: Int), area: PixelRect) -> SegmentMask {
        var result = SegmentMask(blocksX: blocksX, height: height, widthPx: width)
        guard area.width > 0, area.height > 0 else { return result }
        // A failure here must not read as "nothing mismatched": that would copy unverified pixels.
        guard let source = sourceTexture(surface), let commandBuffer = queue.makeCommandBuffer(),
              let blit = commandBuffer.makeBlitCommandEncoder() else {
            result.setAll()
            return result
        }
        blit.fill(buffer: segmentBits, range: 0..<segmentBitsLength, value: 0)
        blit.endEncoding()
        guard let encoder = commandBuffer.makeComputeCommandEncoder() else {
            result.setAll()
            return result
        }
        encoder.setComputePipelineState(shiftMismatchPipeline)
        encoder.setTexture(source, index: 0)
        encoder.setTexture(reference, index: 1)
        encoder.setBuffer(segmentBits, offset: 0, index: 0)
        var origin = SIMD2<UInt32>(UInt32(area.x), UInt32(area.y))
        encoder.setBytes(&origin, length: MemoryLayout<SIMD2<UInt32>>.size, index: 1)
        var shiftValue = SIMD2<Int32>(Int32(shift.dx), Int32(shift.dy))
        encoder.setBytes(&shiftValue, length: MemoryLayout<SIMD2<Int32>>.size, index: 2)
        var blocksXValue = UInt32(blocksX)
        encoder.setBytes(&blocksXValue, length: MemoryLayout<UInt32>.size, index: 3)
        encoder.dispatchThreads(
            MTLSize(width: area.width, height: area.height, depth: 1),
            threadsPerThreadgroup: MTLSize(width: 32, height: 8, depth: 1)
        )
        encoder.endEncoding()
        commandBuffer.commit()
        commandBuffer.waitUntilCompleted()

        let words = segmentBits.contents().bindMemory(to: UInt32.self, capacity: segmentBitsLength / 4)
        for wordIndex in 0..<(segmentBitsLength / 4) where words[wordIndex] != 0 {
            var word = words[wordIndex]
            while word != 0 {
                let index = wordIndex * 32 + word.trailingZeroBitCount
                result.set(index: index)
                word &= word - 1
            }
        }
        return result
    }

    /// 64-bit hashes of the current frame's 64 px row windows at `positions`, plus a uniform flag
    /// (every pixel equal). Synchronous.
    func probeHashes(_ surface: IOSurface, positions: [(x: Int, y: Int)]) -> [(hash: UInt64, uniform: Bool)] {
        guard !positions.isEmpty, positions.count <= 512, let source = sourceTexture(surface),
              let commandBuffer = queue.makeCommandBuffer() else { return [] }
        let count = positions.count
        let positionValues = probePositionsBuffer.contents().bindMemory(
            to: SIMD2<UInt32>.self,
            capacity: count
        )
        for (index, position) in positions.enumerated() {
            positionValues[index] = SIMD2<UInt32>(UInt32(position.x), UInt32(position.y))
        }
        guard let encoder = commandBuffer.makeComputeCommandEncoder() else { return [] }
        encoder.setComputePipelineState(probeHashPipeline)
        encoder.setTexture(source, index: 0)
        encoder.setBuffer(probeHashesBuffer, offset: 0, index: 0)
        encoder.setBuffer(probeUniformsBuffer, offset: 0, index: 1)
        encoder.setBuffer(probePositionsBuffer, offset: 0, index: 2)
        var countValue = UInt32(count)
        encoder.setBytes(&countValue, length: MemoryLayout<UInt32>.size, index: 3)
        encoder.dispatchThreads(
            MTLSize(width: count, height: 1, depth: 1),
            threadsPerThreadgroup: MTLSize(width: min(64, count), height: 1, depth: 1)
        )
        encoder.endEncoding()
        commandBuffer.commit()
        commandBuffer.waitUntilCompleted()

        let hashes = probeHashesBuffer.contents().bindMemory(to: UInt64.self, capacity: count)
        let uniforms = probeUniformsBuffer.contents().bindMemory(to: UInt32.self, capacity: count)
        return (0..<count).map { (hash: hashes[$0], uniform: uniforms[$0] != 0) }
    }

    /// Every reference position in `area` whose 64 px row window hash is in `sortedHashes`, as
    /// (x, y, index into sortedHashes). Stops storing at `limit` matches and reports truncation.
    func referenceMatches(
        sortedHashes: [UInt64],
        area: PixelRect,
        limit: Int
    ) -> (matches: [(x: Int32, y: Int32, probe: Int32)], truncated: Bool) {
        guard !sortedHashes.isEmpty, sortedHashes.count <= 512,
              area.width >= 64, area.height >= 1,
              let commandBuffer = queue.makeCommandBuffer() else { return ([], false) }
        let hashValues = sortedHashesBuffer.contents().bindMemory(to: UInt64.self, capacity: sortedHashes.count)
        for (index, hash) in sortedHashes.enumerated() {
            hashValues[index] = hash
        }
        matchCountBuffer.contents().bindMemory(to: UInt32.self, capacity: 1)[0] = 0
        guard let encoder = commandBuffer.makeComputeCommandEncoder() else { return ([], false) }
        encoder.setComputePipelineState(referenceMatchPipeline)
        encoder.setTexture(reference, index: 0)
        encoder.setBuffer(sortedHashesBuffer, offset: 0, index: 0)
        var hashCount = UInt32(sortedHashes.count)
        encoder.setBytes(&hashCount, length: MemoryLayout<UInt32>.size, index: 1)
        var origin = SIMD2<UInt32>(UInt32(area.x), UInt32(area.y))
        encoder.setBytes(&origin, length: MemoryLayout<SIMD2<UInt32>>.size, index: 2)
        var size = SIMD2<UInt32>(UInt32(area.width), UInt32(area.height))
        encoder.setBytes(&size, length: MemoryLayout<SIMD2<UInt32>>.size, index: 3)
        encoder.setBuffer(matchCountBuffer, offset: 0, index: 4)
        encoder.setBuffer(matchesBuffer, offset: 0, index: 5)
        var limitValue = UInt32(limit)
        encoder.setBytes(&limitValue, length: MemoryLayout<UInt32>.size, index: 6)
        encoder.dispatchThreads(
            MTLSize(width: area.width, height: area.height, depth: 1),
            threadsPerThreadgroup: MTLSize(width: 32, height: 8, depth: 1)
        )
        encoder.endEncoding()
        commandBuffer.commit()
        commandBuffer.waitUntilCompleted()

        let total = Int(matchCountBuffer.contents().bindMemory(to: UInt32.self, capacity: 1)[0])
        let stored = min(total, limit)
        let values = matchesBuffer.contents().bindMemory(to: SIMD3<Int32>.self, capacity: max(1, stored))
        let matches = (0..<stored).map { (x: values[$0].x, y: values[$0].y, probe: values[$0].z) }
        return (matches, total > limit)
    }

    /// Applies `copies` to the reference with snapshot semantics (§4.2): sources go to a private
    /// scratch texture first, then the scratch copies reach their destinations. Synchronous.
    /// False when the reference may not have moved: the caller must refresh instead of trusting it.
    func applyCopies(_ copies: [RegionCopy]) -> Bool {
        guard !copies.isEmpty else { return true }
        guard let commandBuffer = queue.makeCommandBuffer(), let scratch = scratchTexture() else {
            return false
        }
        if let blit = commandBuffer.makeBlitCommandEncoder() {
            for copy in copies {
                blit.copy(
                    from: reference,
                    sourceSlice: 0,
                    sourceLevel: 0,
                    sourceOrigin: MTLOrigin(x: copy.sx, y: copy.sy, z: 0),
                    sourceSize: MTLSize(width: copy.w, height: copy.h, depth: 1),
                    to: scratch,
                    destinationSlice: 0,
                    destinationLevel: 0,
                    destinationOrigin: MTLOrigin(x: copy.sx, y: copy.sy, z: 0)
                )
            }
            blit.endEncoding()
        } else {
            return false
        }
        if let blit = commandBuffer.makeBlitCommandEncoder() {
            for copy in copies {
                blit.copy(
                    from: scratch,
                    sourceSlice: 0,
                    sourceLevel: 0,
                    sourceOrigin: MTLOrigin(x: copy.sx, y: copy.sy, z: 0),
                    sourceSize: MTLSize(width: copy.w, height: copy.h, depth: 1),
                    to: reference,
                    destinationSlice: 0,
                    destinationLevel: 0,
                    destinationOrigin: MTLOrigin(x: copy.dx, y: copy.dy, z: 0)
                )
            }
            blit.endEncoding()
        } else {
            return false
        }
        commandBuffer.commit()
        commandBuffer.waitUntilCompleted()
        return commandBuffer.error == nil
    }

    private func scratchTexture() -> MTLTexture? {
        if let scratch { return scratch }
        let descriptor = MTLTextureDescriptor.texture2DDescriptor(
            pixelFormat: .r32Uint,
            width: width,
            height: height,
            mipmapped: false
        )
        descriptor.usage = [.shaderRead]
        descriptor.storageMode = .private
        scratch = device.makeTexture(descriptor: descriptor)
        return scratch
    }

    /// Packs `rects` as RGB24 into the staging buffer, in order, and copies `rects` plus
    /// `alsoCommit` into the reference. Synchronous; the returned view is valid until the next call.
    func packAndCommit<Rect: PixelGeometry>(
        _ surface: IOSurface,
        rects: [Rect],
        alsoCommit: [Rect]
    ) -> UnsafeRawBufferPointer {
        guard let source = sourceTexture(surface), let commandBuffer = queue.makeCommandBuffer() else {
            return UnsafeRawBufferPointer(start: nil, count: 0)
        }
        var packedBytes = 0
        if let encoder = commandBuffer.makeComputeCommandEncoder() {
            encoder.setComputePipelineState(packPipeline)
            encoder.setTexture(source, index: 0)
            encoder.setBuffer(staging, offset: 0, index: 0)
            for rect in rects {
                var origin = SIMD2<UInt32>(UInt32(rect.x), UInt32(rect.y))
                var rectWidth = UInt32(rect.width)
                var offset = UInt32(packedBytes)
                encoder.setBytes(&origin, length: MemoryLayout<SIMD2<UInt32>>.size, index: 1)
                encoder.setBytes(&rectWidth, length: MemoryLayout<UInt32>.size, index: 2)
                encoder.setBytes(&offset, length: MemoryLayout<UInt32>.size, index: 3)
                encoder.dispatchThreads(
                    MTLSize(width: rect.width, height: rect.height, depth: 1),
                    threadsPerThreadgroup: MTLSize(width: min(32, rect.width), height: 8, depth: 1)
                )
                packedBytes += rect.width * rect.height * 3
            }
            encoder.endEncoding()
        }
        copy(rects, from: source, in: commandBuffer)
        copy(alsoCommit, from: source, in: commandBuffer)
        commandBuffer.commit()
        commandBuffer.waitUntilCompleted()
        referenceInvalid = false
        return UnsafeRawBufferPointer(start: staging.contents(), count: packedBytes)
    }

    /// Copies `rects` of `surface` into the reference without packing (video-path blocks).
    func commit<Rect: PixelGeometry>(_ surface: IOSurface, rects: [Rect]) {
        guard !rects.isEmpty, let source = sourceTexture(surface),
              let commandBuffer = queue.makeCommandBuffer() else { return }
        copy(rects, from: source, in: commandBuffer)
        commandBuffer.commit()
        commandBuffer.waitUntilCompleted()
        referenceInvalid = false
    }

    private func copy<Rect: PixelGeometry>(_ rects: [Rect], from source: MTLTexture, in commandBuffer: MTLCommandBuffer) {
        guard !rects.isEmpty, let blit = commandBuffer.makeBlitCommandEncoder() else { return }
        for rect in rects {
            blit.copy(
                from: source,
                sourceSlice: 0,
                sourceLevel: 0,
                sourceOrigin: MTLOrigin(x: rect.x, y: rect.y, z: 0),
                sourceSize: MTLSize(width: rect.width, height: rect.height, depth: 1),
                to: reference,
                destinationSlice: 0,
                destinationLevel: 0,
                destinationOrigin: MTLOrigin(x: rect.x, y: rect.y, z: 0)
            )
        }
        blit.endEncoding()
    }

    private func sourceTexture(_ surface: IOSurface) -> MTLTexture? {
        let id = IOSurfaceGetID(surface)
        if let cached = surfaceTextures[id] { return cached }
        guard IOSurfaceGetWidth(surface) >= width, IOSurfaceGetHeight(surface) >= height else { return nil }
        let descriptor = MTLTextureDescriptor.texture2DDescriptor(
            pixelFormat: .r32Uint,
            width: width,
            height: height,
            mipmapped: false
        )
        descriptor.usage = [.shaderRead]
        descriptor.storageMode = .shared
        guard let texture = device.makeTexture(descriptor: descriptor, iosurface: surface, plane: 0) else {
            return nil
        }
        surfaceTextures[id] = texture
        surfaceOrder.append(id)
        if surfaceOrder.count > Self.textureCacheLimit {
            let evicted = surfaceOrder.removeFirst()
            surfaceTextures.removeValue(forKey: evicted)
        }
        return texture
    }
}
