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
    private let diffPipeline: MTLComputePipelineState
    private let packPipeline: MTLComputePipelineState
    private let reference: MTLTexture
    private let flagsBuffer: MTLBuffer
    private let flagsLength: Int
    private let staging: MTLBuffer
    private let stagingLength: Int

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

        kernel void regionDiff(texture2d<uint, access::read> current [[texture(0)]],
                               texture2d<uint, access::read> reference [[texture(1)]],
                               device atomic_uint *flags [[buffer(0)]],
                               constant uint &blocksX [[buffer(1)]],
                               uint2 gid [[thread_position_in_grid]]) {
            if (gid.x >= current.get_width() || gid.y >= current.get_height()) { return; }
            if (current.read(gid).r != reference.read(gid).r) {
                uint index = (gid.y >> 6) * blocksX + (gid.x >> 6);
                atomic_store_explicit(&flags[index], 1u, memory_order_relaxed);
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
              let diff = library.makeFunction(name: "regionDiff"),
              let pack = library.makeFunction(name: "regionPack"),
              let diffPipeline = try? device.makeComputePipelineState(function: diff),
              let packPipeline = try? device.makeComputePipelineState(function: pack) else { return nil }
        self.diffPipeline = diffPipeline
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

        let blocks = self.blocksX * self.blocksY
        let flagsLength = max(16, blocks * MemoryLayout<UInt32>.stride)
        guard let flags = device.makeBuffer(length: flagsLength, options: .storageModeShared) else { return nil }
        self.flagsBuffer = flags
        self.flagsLength = flagsLength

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
        var result = BlockMask(cols: blocksX, rows: blocksY, widthPx: width, heightPx: height)
        if referenceInvalid {
            result.setAll()
            forceDirty.clear()
            return result
        }
        guard let source = sourceTexture(surface) else {
            result.setAll()
            return result
        }
        guard let commandBuffer = queue.makeCommandBuffer() else {
            result.setAll()
            return result
        }
        guard let blit = commandBuffer.makeBlitCommandEncoder() else {
            result.setAll()
            return result
        }
        blit.fill(buffer: flagsBuffer, range: 0..<flagsLength, value: 0)
        blit.endEncoding()
        guard let encoder = commandBuffer.makeComputeCommandEncoder() else {
            result.setAll()
            return result
        }
        encoder.setComputePipelineState(diffPipeline)
        encoder.setTexture(source, index: 0)
        encoder.setTexture(reference, index: 1)
        encoder.setBuffer(flagsBuffer, offset: 0, index: 0)
        var blocksXValue = UInt32(blocksX)
        encoder.setBytes(&blocksXValue, length: MemoryLayout<UInt32>.size, index: 1)
        let threadgroup = MTLSize(width: 32, height: 8, depth: 1)
        let grid = MTLSize(width: width, height: height, depth: 1)
        encoder.dispatchThreads(grid, threadsPerThreadgroup: threadgroup)
        encoder.endEncoding()
        commandBuffer.commit()
        commandBuffer.waitUntilCompleted()

        let flags = flagsBuffer.contents().bindMemory(to: UInt32.self, capacity: blocksX * blocksY)
        for index in 0..<(blocksX * blocksY) where flags[index] != 0 {
            result.set(index: index)
        }
        result.formUnion(forceDirty)
        forceDirty.clear()
        return result
    }

    /// Packs `rects` as RGB24 into the staging buffer, in order, and copies `rects` plus
    /// `alsoCommit` into the reference. Synchronous; the returned view is valid until the next call.
    func packAndCommit(_ surface: IOSurface, rects: [BlockRect], alsoCommit: [BlockRect]) -> UnsafeRawBufferPointer {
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
    func commit(_ surface: IOSurface, rects: [BlockRect]) {
        guard !rects.isEmpty, let source = sourceTexture(surface),
              let commandBuffer = queue.makeCommandBuffer() else { return }
        copy(rects, from: source, in: commandBuffer)
        commandBuffer.commit()
        commandBuffer.waitUntilCompleted()
        referenceInvalid = false
    }

    private func copy(_ rects: [BlockRect], from source: MTLTexture, in commandBuffer: MTLCommandBuffer) {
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
