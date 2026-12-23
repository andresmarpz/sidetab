#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <CoreVideo/CoreVideo.h>
#import <CoreVideo/CVPixelBufferIOSurface.h>
#import <IOSurface/IOSurface.h>

#include "mac.h"
#include "../platform.h"

#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// Frameworks: Metal, IOSurface, CoreVideo, CoreFoundation, Foundation.

static void reg_log(const char *fmt, ...) {
    char text[1024];
    va_list args;
    va_start(args, fmt);
    int length = vsnprintf(text, sizeof text, fmt, args);
    va_end(args);
    if (length <= 0) return;
    size_t len = (size_t)length < sizeof text ? (size_t)length : sizeof text - 1;
    st_log((const uint8_t *)text, len);
}

typedef struct StGPUVec2 {
    uint32_t x, y;
} StGPUVec2;

typedef struct StGPUInt2 {
    int32_t x, y;
} StGPUInt2;

typedef struct StGPUMatch {
    int32_t x, y, probe, pad;
} StGPUMatch;

_Static_assert(sizeof(StGPUVec2) == 8, "uint2 layout");
_Static_assert(sizeof(StGPUInt2) == 8, "int2 layout");
_Static_assert(sizeof(StGPUMatch) == 16, "int3 layout");

static NSString *const kRegionShader = @"\
#include <metal_stdlib>\n\
using namespace metal;\n\
\n\
// One bit per (pixel row, 64 px block column), set when any pixel of the segment changed.\n\
// One threadgroup per 64 px block: warps reduce each row, then one atomic per changed segment.\n\
kernel void regionSegmentDiff(texture2d<uint, access::read> current [[texture(0)]],\n\
                              texture2d<uint, access::read> reference [[texture(1)]],\n\
                              device atomic_uint *bits [[buffer(0)]],\n\
                              constant uint &blocksX [[buffer(1)]],\n\
                              uint2 tg [[threadgroup_position_in_grid]],\n\
                              uint2 tid [[thread_position_in_threadgroup]]) {\n\
    threadgroup uint rows[64];\n\
    if (tid.y == 0u) { rows[tid.x] = 0u; }\n\
    threadgroup_barrier(mem_flags::mem_threadgroup);\n\
    uint x = tg.x * 64u + tid.x;\n\
    uint height = current.get_height();\n\
    for (uint k = 0u; k < 16u; ++k) {\n\
        uint y = tg.y * 64u + tid.y + k * 4u;\n\
        bool changed = false;\n\
        if (x < current.get_width() && y < height) {\n\
            uint2 p = uint2(x, y);\n\
            changed = current.read(p).r != reference.read(p).r;\n\
        }\n\
        if (simd_any(changed) && (tid.x & 31u) == 0u) {\n\
            uint row = tid.y + k * 4u;\n\
            atomic_fetch_or_explicit((threadgroup atomic_uint *)&rows[row], 1u, memory_order_relaxed);\n\
        }\n\
    }\n\
    threadgroup_barrier(mem_flags::mem_threadgroup);\n\
    if (tid.y == 0u && rows[tid.x] != 0u) {\n\
        uint y = tg.y * 64u + tid.x;\n\
        if (y < height) {\n\
            uint index = y * blocksX + tg.x;\n\
            atomic_fetch_or_explicit(&bits[index >> 5], 1u << (index & 31), memory_order_relaxed);\n\
        }\n\
    }\n\
}\n\
\n\
// One threadgroup per 64 px block. Marks changed blocks and copies changed pixels into the reference.\n\
kernel void regionBlockDiffCommit(texture2d<uint, access::read> current [[texture(0)]],\n\
                                  texture2d<uint, access::read_write> reference [[texture(1)]],\n\
                                  device atomic_uint *bits [[buffer(0)]],\n\
                                  constant uint &blocksX [[buffer(1)]],\n\
                                  uint2 tg [[threadgroup_position_in_grid]],\n\
                                  uint2 tid [[thread_position_in_threadgroup]]) {\n\
    uint x = tg.x * 64u + tid.x;\n\
    uint y = tg.y * 64u + tid.y;\n\
    uint changed = 0u;\n\
    if (x < current.get_width()) {\n\
        for (uint k = 0u; k < 16u && y < current.get_height(); ++k, y += 4u) {\n\
            uint2 p = uint2(x, y);\n\
            uint v = current.read(p).r;\n\
            if (v != reference.read(p).r) {\n\
                reference.write(v, p);\n\
                changed = 1u;\n\
            }\n\
        }\n\
    }\n\
    threadgroup uint any;\n\
    if (tid.x == 0u && tid.y == 0u) { any = 0u; }\n\
    threadgroup_barrier(mem_flags::mem_threadgroup);\n\
    if (changed != 0u) {\n\
        atomic_fetch_or_explicit((threadgroup atomic_uint *)&any, 1u, memory_order_relaxed);\n\
    }\n\
    threadgroup_barrier(mem_flags::mem_threadgroup);\n\
    if (tid.x == 0u && tid.y == 0u && any != 0u) {\n\
        uint block = tg.y * blocksX + tg.x;\n\
        atomic_fetch_or_explicit(&bits[block >> 5], 1u << (block & 31), memory_order_relaxed);\n\
    }\n\
}\n\
\n\
// Segments of `area` where content is not the reference moved by `shift`.\n\
kernel void regionShiftMismatch(texture2d<uint, access::read> current [[texture(0)]],\n\
                                texture2d<uint, access::read> reference [[texture(1)]],\n\
                                device atomic_uint *bits [[buffer(0)]],\n\
                                constant uint2 &origin [[buffer(1)]],\n\
                                constant int2 &shift [[buffer(2)]],\n\
                                constant uint &blocksX [[buffer(3)]],\n\
                                uint2 gid [[thread_position_in_grid]]) {\n\
    uint2 p = origin + gid;\n\
    if (p.x >= current.get_width() || p.y >= current.get_height()) { return; }\n\
    int2 s = int2(p) - shift;\n\
    bool mismatch = s.x < 0 || s.y < 0\n\
        || s.x + 1 > int(current.get_width()) || s.y + 1 > int(current.get_height());\n\
    if (!mismatch) {\n\
        mismatch = current.read(p).r != reference.read(uint2(s)).r;\n\
    }\n\
    if (mismatch) {\n\
        uint index = p.y * blocksX + (p.x >> 6);\n\
        atomic_fetch_or_explicit(&bits[index >> 5], 1u << (index & 31), memory_order_relaxed);\n\
    }\n\
}\n\
\n\
constant ulong kHashPrime = 0x100000001B3ul;\n\
\n\
// 64-bit polynomial hash of a 64 px row window, and whether all its pixels are equal.\n\
kernel void regionProbeHash(texture2d<uint, access::read> current [[texture(0)]],\n\
                            device ulong *hashes [[buffer(0)]],\n\
                            device uint *uniforms [[buffer(1)]],\n\
                            constant uint2 *positions [[buffer(2)]],\n\
                            constant uint &count [[buffer(3)]],\n\
                            uint gid [[thread_position_in_grid]]) {\n\
    if (gid >= count) { return; }\n\
    uint2 p = positions[gid];\n\
    uint first = current.read(p).r;\n\
    ulong h = 0;\n\
    uint uniform = 1;\n\
    for (uint k = 0; k < 64; ++k) {\n\
        uint v = current.read(uint2(p.x + k, p.y)).r;\n\
        if (v != first) { uniform = 0; }\n\
        h = h * kHashPrime + ulong(v);\n\
    }\n\
    hashes[gid] = h;\n\
    uniforms[gid] = uniform;\n\
}\n\
\n\
// Reference positions whose row-window hash is in `sortedHashes`, appended until `limit`.\n\
kernel void regionReferenceMatch(texture2d<uint, access::read> reference [[texture(0)]],\n\
                                 device const ulong *sortedHashes [[buffer(0)]],\n\
                                 constant uint &hashCount [[buffer(1)]],\n\
                                 constant uint2 &areaOrigin [[buffer(2)]],\n\
                                 constant uint2 &areaSize [[buffer(3)]],\n\
                                 device atomic_uint *matchCount [[buffer(4)]],\n\
                                 device int3 *matches [[buffer(5)]],\n\
                                 constant uint &limit [[buffer(6)]],\n\
                                 uint2 gid [[thread_position_in_grid]]) {\n\
    if (gid.x + 64 > areaSize.x || gid.y >= areaSize.y) { return; }\n\
    uint2 p = areaOrigin + gid;\n\
    ulong h = 0;\n\
    for (uint k = 0; k < 64; ++k) {\n\
        h = h * kHashPrime + ulong(reference.read(uint2(p.x + k, p.y)).r);\n\
    }\n\
    uint lo = 0;\n\
    uint hi = hashCount;\n\
    while (lo < hi) {\n\
        uint mid = (lo + hi) >> 1;\n\
        if (sortedHashes[mid] < h) { lo = mid + 1; } else { hi = mid; }\n\
    }\n\
    if (lo >= hashCount || sortedHashes[lo] != h) { return; }\n\
    uint slot = atomic_fetch_add_explicit(matchCount, 1u, memory_order_relaxed);\n\
    if (slot < limit) {\n\
        matches[slot] = int3(int(p.x), int(p.y), int(lo));\n\
    }\n\
}\n\
\n\
kernel void regionPack(texture2d<uint, access::read> current [[texture(0)]],\n\
                       device uchar *staging [[buffer(0)]],\n\
                       constant uint2 &origin [[buffer(1)]],\n\
                       constant uint &rectW [[buffer(2)]],\n\
                       constant uint &offset [[buffer(3)]],\n\
                       uint2 gid [[thread_position_in_grid]]) {\n\
    if (gid.x >= rectW) { return; }\n\
    uint v = current.read(uint2(origin.x + gid.x, origin.y + gid.y)).r;\n\
    uint i = gid.y * rectW + gid.x;\n\
    staging[offset + 3 * i + 0] = (v >> 16) & 0xff;\n\
    staging[offset + 3 * i + 1] = (v >> 8) & 0xff;\n\
    staging[offset + 3 * i + 2] = v & 0xff;\n\
}";

@interface StRegions : NSObject {
    uint32_t _width;
    uint32_t _height;
    uint32_t _blocksX;
    uint32_t _blocksY;
    uint32_t _segmentWords;
    uint32_t _blockWords;
    NSUInteger _segmentBitsLength;
    id<MTLDevice> _device;
    id<MTLCommandQueue> _queue;
    id<MTLComputePipelineState> _segmentDiffPipeline;
    id<MTLComputePipelineState> _blockDiffCommitPipeline;
    id<MTLComputePipelineState> _shiftMismatchPipeline;
    id<MTLComputePipelineState> _probeHashPipeline;
    id<MTLComputePipelineState> _referenceMatchPipeline;
    id<MTLComputePipelineState> _packPipeline;
    id<MTLTexture> _reference;
    id<MTLBuffer> _segmentBits;
    id<MTLBuffer> _probePositionsBuffer;
    id<MTLBuffer> _probeHashesBuffer;
    id<MTLBuffer> _probeUniformsBuffer;
    id<MTLBuffer> _sortedHashesBuffer;
    id<MTLBuffer> _matchCountBuffer;
    id<MTLBuffer> _matchesBuffer;
    id<MTLBuffer> _staging;
    NSUInteger _stagingLength;
    id<MTLTexture> _scratch;
    id<MTLBuffer> _directStaging;
    void *_directPtr;
    NSUInteger _directLength;
    NSMutableDictionary<NSNumber *, id<MTLTexture>> *_surfaceTextures;
    NSMutableArray<NSNumber *> *_surfaceOrder;
}
- (instancetype)initWithWidth:(uint32_t)width height:(uint32_t)height;
- (int32_t)changedFrame:(CVPixelBufferRef)buffer bits:(uint32_t *)bits words:(size_t)words;
- (int32_t)changedCommitFrame:(CVPixelBufferRef)buffer bits:(uint32_t *)bits words:(size_t)words;
- (int32_t)shiftMismatchFrame:(CVPixelBufferRef)buffer dx:(int32_t)dx dy:(int32_t)dy area:(const StPixelRect *)area bits:(uint32_t *)bits words:(size_t)words;
- (int32_t)probeHashesFrame:(CVPixelBufferRef)buffer points:(const StPoint *)points count:(size_t)count hashes:(uint64_t *)hashes hashCap:(size_t)hashCap uniform:(uint32_t *)uniform uniformCap:(size_t)uniformCap;
- (int64_t)referenceMatchesHashes:(const uint64_t *)sortedHashes count:(size_t)count area:(const StPixelRect *)area out:(StMatch *)out cap:(size_t)cap;
- (int32_t)applyCopies:(const StBlockCopy *)copies count:(size_t)count;
- (size_t)packFrame:(CVPixelBufferRef)buffer rects:(const StPixelRect *)rects count:(size_t)count alsoCommit:(const StPixelRect *)alsoCommit alsoCount:(size_t)alsoCount out:(uint8_t *)out cap:(size_t)cap;
- (int32_t)commitFrame:(CVPixelBufferRef)buffer rects:(const StPixelRect *)rects count:(size_t)count;
@end

@implementation StRegions

- (instancetype)initWithWidth:(uint32_t)width height:(uint32_t)height {
    if (width <= 1 || height <= 1) {
        reg_log("regions: invalid size %ux%u", width, height);
        return nil;
    }
    self = [super init];
    if (!self) return nil;
    _width = width;
    _height = height;
    _blocksX = (uint32_t)(((uint64_t)width + 63) / 64);
    _blocksY = (uint32_t)(((uint64_t)height + 63) / 64);
    uint64_t segments = (uint64_t)_height * (uint64_t)_blocksX;
    uint64_t words = (segments + 31) / 32;
    if (words == 0 || words > UINT32_MAX || words > NSUIntegerMax / 4) {
        reg_log("regions: invalid segment count for %ux%u", width, height);
        return nil;
    }
    _segmentWords = (uint32_t)words;
    uint64_t blockCells = (uint64_t)_blocksX * (uint64_t)_blocksY;
    uint64_t blockWords = (blockCells + 31u) / 32u;
    if (blockWords == 0u || blockWords > UINT32_MAX) {
        reg_log("regions: invalid block count for %ux%u", width, height);
        return nil;
    }
    _blockWords = (uint32_t)blockWords;
    uint64_t segmentBitsLength = words * 4;
    if (segmentBitsLength < 16) segmentBitsLength = 16;
    if (segmentBitsLength > NSUIntegerMax) {
        reg_log("regions: segment bits too large for %ux%u", width, height);
        return nil;
    }
    _segmentBitsLength = (NSUInteger)segmentBitsLength;

    id<MTLDevice> device = MTLCreateSystemDefaultDevice();
    if (!device) {
        reg_log("regions: no Metal device");
        return nil;
    }
    _device = device;
    id<MTLCommandQueue> queue = [device newCommandQueue];
    if (!queue) {
        reg_log("regions: Metal command queue failed");
        return nil;
    }
    _queue = queue;

    NSError *error = nil;
    id<MTLLibrary> library = [device newLibraryWithSource:kRegionShader options:nil error:&error];
    if (!library) {
        reg_log("regions: Metal library failed: %s", error ? error.localizedDescription.UTF8String : "unknown");
        return nil;
    }
    NSArray<NSString *> *names = @[
        @"regionSegmentDiff", @"regionBlockDiffCommit", @"regionShiftMismatch", @"regionProbeHash",
        @"regionReferenceMatch", @"regionPack",
    ];
    NSMutableArray<id<MTLComputePipelineState>> *pipelines = [NSMutableArray arrayWithCapacity:names.count];
    for (NSString *name in names) {
        id<MTLFunction> function = [library newFunctionWithName:name];
        if (!function) {
            reg_log("regions: Metal function %s missing", name.UTF8String);
            return nil;
        }
        NSError *pipelineError = nil;
        id<MTLComputePipelineState> pipeline = [device newComputePipelineStateWithFunction:function error:&pipelineError];
        if (!pipeline) {
            reg_log("regions: Metal pipeline %s failed: %s", name.UTF8String,
                    pipelineError ? pipelineError.localizedDescription.UTF8String : "unknown");
            return nil;
        }
        [pipelines addObject:pipeline];
    }
    _segmentDiffPipeline = pipelines[0];
    _blockDiffCommitPipeline = pipelines[1];
    _shiftMismatchPipeline = pipelines[2];
    _probeHashPipeline = pipelines[3];
    _referenceMatchPipeline = pipelines[4];
    _packPipeline = pipelines[5];

    MTLTextureDescriptor *referenceDescriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatR32Uint
                                                                                                     width:width
                                                                                                    height:height
                                                                                                 mipmapped:NO];
    referenceDescriptor.usage = MTLTextureUsageShaderRead | MTLTextureUsageShaderWrite;
    referenceDescriptor.storageMode = MTLStorageModePrivate;
    id<MTLTexture> reference = [device newTextureWithDescriptor:referenceDescriptor];
    if (!reference) {
        reg_log("regions: reference texture failed for %ux%u", width, height);
        return nil;
    }
    _reference = reference;
    if (![self clearReference]) return nil;

    id<MTLBuffer> segmentBits = [device newBufferWithLength:_segmentBitsLength
                                                     options:MTLResourceStorageModeShared];
    if (!segmentBits) {
        reg_log("regions: segment bits buffer failed (%lu bytes)", (unsigned long)_segmentBitsLength);
        return nil;
    }
    _segmentBits = segmentBits;

    uint64_t stagingLength = (uint64_t)width * (uint64_t)height * 3u;
    if (stagingLength == 0 || stagingLength > NSUIntegerMax) {
        reg_log("regions: invalid staging length for %ux%u", width, height);
        return nil;
    }
    _stagingLength = (NSUInteger)stagingLength;

    // Copy detection works on at most 512 probes and 65,536 reference matches.
    id<MTLBuffer> positions = [device newBufferWithLength:512 * sizeof(StGPUVec2) options:MTLResourceStorageModeShared];
    id<MTLBuffer> hashes = [device newBufferWithLength:512 * sizeof(uint64_t) options:MTLResourceStorageModeShared];
    id<MTLBuffer> uniforms = [device newBufferWithLength:512 * sizeof(uint32_t) options:MTLResourceStorageModeShared];
    id<MTLBuffer> sorted = [device newBufferWithLength:512 * sizeof(uint64_t) options:MTLResourceStorageModeShared];
    id<MTLBuffer> matchCount = [device newBufferWithLength:sizeof(uint32_t) options:MTLResourceStorageModeShared];
    id<MTLBuffer> matches = [device newBufferWithLength:65536 * sizeof(StGPUMatch) options:MTLResourceStorageModeShared];
    if (!positions || !hashes || !uniforms || !sorted || !matchCount || !matches) {
        reg_log("regions: probe or match buffer failed");
        return nil;
    }
    _probePositionsBuffer = positions;
    _probeHashesBuffer = hashes;
    _probeUniformsBuffer = uniforms;
    _sortedHashesBuffer = sorted;
    _matchCountBuffer = matchCount;
    _matchesBuffer = matches;

    id<MTLBuffer> staging = [device newBufferWithLength:_stagingLength options:MTLResourceStorageModeShared];
    if (!staging) {
        reg_log("regions: staging buffer failed (%lu bytes)", (unsigned long)_stagingLength);
        return nil;
    }
    _staging = staging;
    _surfaceTextures = [NSMutableDictionary dictionary];
    _surfaceOrder = [NSMutableArray array];
    return self;
}

- (BOOL)clearReference {
    uint64_t bytesPerRow = (uint64_t)_width * 4u;
    if (bytesPerRow == 0 || bytesPerRow > NSUIntegerMax) return NO;
    NSUInteger alignedRow = (NSUInteger)((bytesPerRow + 255u) & ~255ull);
    uint64_t maxBand = 4u * 1024u * 1024u;
    uint64_t rows = maxBand / alignedRow;
    if (rows < 1) rows = 1;
    if (rows > _height) rows = _height;
    NSUInteger bandRows = (NSUInteger)rows;
    NSUInteger bandLength = alignedRow * bandRows;
    id<MTLBuffer> zero = [_device newBufferWithLength:bandLength options:MTLResourceStorageModeShared];
    if (!zero) {
        reg_log("regions: zero buffer failed (%lu bytes)", (unsigned long)bandLength);
        return NO;
    }
    memset(zero.contents, 0, bandLength);
    id<MTLCommandBuffer> commandBuffer = [_queue commandBuffer];
    id<MTLBlitCommandEncoder> blit = [commandBuffer blitCommandEncoder];
    if (!commandBuffer || !blit) {
        reg_log("regions: Metal command or blit encoder failed");
        return NO;
    }
    for (uint32_t y = 0; y < _height; y += (uint32_t)bandRows) {
        NSUInteger count = MIN(bandRows, (NSUInteger)(_height - y));
        [blit copyFromBuffer:zero
                sourceOffset:0
           sourceBytesPerRow:alignedRow
         sourceBytesPerImage:alignedRow * count
                  sourceSize:MTLSizeMake(_width, count, 1)
                   toTexture:_reference
            destinationSlice:0
            destinationLevel:0
           destinationOrigin:MTLOriginMake(0, y, 0)];
    }
    [blit endEncoding];
    [commandBuffer commit];
    [commandBuffer waitUntilCompleted];
    if (commandBuffer.error) {
        reg_log("regions: reference clear failed: %s", commandBuffer.error.localizedDescription.UTF8String);
        return NO;
    }
    return YES;
}

- (id<MTLTexture>)sourceTextureForBuffer:(CVPixelBufferRef)pixelBuffer {
    if (!pixelBuffer) return nil;
    IOSurfaceRef surface = CVPixelBufferGetIOSurface(pixelBuffer);
    if (!surface) return nil;
    IOSurfaceID surfaceId = IOSurfaceGetID(surface);
    NSNumber *key = @(surfaceId);
    id<MTLTexture> cached = _surfaceTextures[key];
    if (cached) return cached;
    if (IOSurfaceGetWidth(surface) < _width || IOSurfaceGetHeight(surface) < _height) return nil;
    MTLTextureDescriptor *descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatR32Uint
                                                                                          width:_width
                                                                                         height:_height
                                                                                      mipmapped:NO];
    descriptor.usage = MTLTextureUsageShaderRead;
    descriptor.storageMode = MTLStorageModeShared;
    id<MTLTexture> texture = [_device newTextureWithDescriptor:descriptor iosurface:surface plane:0];
    if (!texture) return nil;
    _surfaceTextures[key] = texture;
    [_surfaceOrder addObject:key];
    if (_surfaceOrder.count > 16) {
        NSNumber *evicted = _surfaceOrder.firstObject;
        [_surfaceOrder removeObjectAtIndex:0];
        [_surfaceTextures removeObjectForKey:evicted];
    }
    return texture;
}

- (void)writeAllBits:(uint32_t *)bits words:(size_t)words {
    uint64_t segments = (uint64_t)_height * (uint64_t)_blocksX;
    for (size_t index = 0; index < words; index++) bits[index] = UINT32_MAX;
    if (words > 0) {
        uint32_t remainder = (uint32_t)(segments & 31u);
        if (remainder != 0) bits[words - 1] = (1u << remainder) - 1u;
    }
}

- (void)writeZeroBits:(uint32_t *)bits words:(size_t)words {
    memset(bits, 0, words * sizeof(uint32_t));
}

- (void)readSegmentBits:(uint32_t *)bits words:(size_t)words {
    const uint32_t *source = (const uint32_t *)_segmentBits.contents;
    memcpy(bits, source, words * sizeof(uint32_t));
    uint64_t segments = (uint64_t)_height * (uint64_t)_blocksX;
    uint32_t remainder = (uint32_t)(segments & 31u);
    if (remainder != 0 && words > 0) {
        bits[words - 1] &= (1u << remainder) - 1u;
    }
}

- (int32_t)changedFrame:(CVPixelBufferRef)buffer bits:(uint32_t *)bits words:(size_t)words {
    @synchronized(self) {
        uint32_t needed = _segmentWords;
        if (!bits) {
            reg_log("regions: changed with null bits");
            return 0;
        }
        if (words < needed) return (int32_t)needed;
        if (!buffer) {
            reg_log("regions: changed with null frame");
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        id<MTLTexture> source = [self sourceTextureForBuffer:buffer];
        if (!source) {
            reg_log("regions: frame has no usable IOSurface for %ux%u", _width, _height);
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        id<MTLCommandBuffer> commandBuffer = [_queue commandBuffer];
        if (!commandBuffer) {
            reg_log("regions: Metal command buffer failed");
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        id<MTLBlitCommandEncoder> blit = [commandBuffer blitCommandEncoder];
        if (!blit) {
            reg_log("regions: Metal blit encoder failed");
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        [blit fillBuffer:_segmentBits range:NSMakeRange(0, _segmentBitsLength) value:0];
        [blit endEncoding];
        id<MTLComputeCommandEncoder> encoder = [commandBuffer computeCommandEncoder];
        if (!encoder) {
            reg_log("regions: Metal compute encoder failed");
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        [encoder setComputePipelineState:_segmentDiffPipeline];
        [encoder setTexture:source atIndex:0];
        [encoder setTexture:_reference atIndex:1];
        [encoder setBuffer:_segmentBits offset:0 atIndex:0];
        uint32_t blocksX = _blocksX;
        [encoder setBytes:&blocksX length:sizeof blocksX atIndex:1];
        [encoder dispatchThreadgroups:MTLSizeMake(_blocksX, _blocksY, 1)
                threadsPerThreadgroup:MTLSizeMake(64, 4, 1)];
        [encoder endEncoding];
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: changed failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        [self readSegmentBits:bits words:needed];
        return (int32_t)needed;
    }
}

- (int32_t)changedCommitFrame:(CVPixelBufferRef)buffer bits:(uint32_t *)bits words:(size_t)words {
    @synchronized(self) {
        uint32_t needed = _blockWords;
        if (!bits) {
            reg_log("regions: changed_commit with null bits");
            return 0;
        }
        if (words < needed) return (int32_t)needed;
        if (!buffer) {
            reg_log("regions: changed_commit with null frame");
            for (uint32_t i = 0; i < needed; i++) bits[i] = UINT32_MAX;
            return (int32_t)needed;
        }
        id<MTLTexture> source = [self sourceTextureForBuffer:buffer];
        if (!source) {
            reg_log("regions: frame has no usable IOSurface for %ux%u", _width, _height);
            for (uint32_t i = 0; i < needed; i++) bits[i] = UINT32_MAX;
            return (int32_t)needed;
        }
        NSUInteger bitBytes = (NSUInteger)needed * 4u;
        id<MTLCommandBuffer> commandBuffer = [_queue commandBuffer];
        if (!commandBuffer) {
            reg_log("regions: Metal command buffer failed");
            for (uint32_t i = 0; i < needed; i++) bits[i] = UINT32_MAX;
            return (int32_t)needed;
        }
        id<MTLBlitCommandEncoder> blit = [commandBuffer blitCommandEncoder];
        if (!blit) {
            reg_log("regions: Metal blit encoder failed");
            for (uint32_t i = 0; i < needed; i++) bits[i] = UINT32_MAX;
            return (int32_t)needed;
        }
        [blit fillBuffer:_segmentBits range:NSMakeRange(0, bitBytes) value:0];
        [blit endEncoding];
        id<MTLComputeCommandEncoder> encoder = [commandBuffer computeCommandEncoder];
        if (!encoder) {
            reg_log("regions: Metal compute encoder failed");
            for (uint32_t i = 0; i < needed; i++) bits[i] = UINT32_MAX;
            return (int32_t)needed;
        }
        [encoder setComputePipelineState:_blockDiffCommitPipeline];
        [encoder setTexture:source atIndex:0];
        [encoder setTexture:_reference atIndex:1];
        [encoder setBuffer:_segmentBits offset:0 atIndex:0];
        uint32_t blocksX = _blocksX;
        [encoder setBytes:&blocksX length:sizeof blocksX atIndex:1];
        [encoder dispatchThreadgroups:MTLSizeMake(_blocksX, _blocksY, 1)
                threadsPerThreadgroup:MTLSizeMake(64, 4, 1)];
        [encoder endEncoding];
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: changed_commit failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            for (uint32_t i = 0; i < needed; i++) bits[i] = UINT32_MAX;
            return (int32_t)needed;
        }
        memcpy(bits, _segmentBits.contents, bitBytes);
        return (int32_t)needed;
    }
}

- (int32_t)shiftMismatchFrame:(CVPixelBufferRef)buffer dx:(int32_t)dx dy:(int32_t)dy area:(const StPixelRect *)area bits:(uint32_t *)bits words:(size_t)words {
    @synchronized(self) {
        uint32_t needed = _segmentWords;
        if (!bits) {
            reg_log("regions: shift_mismatch with null bits");
            return 0;
        }
        if (!area) {
            reg_log("regions: shift_mismatch with null area");
            return 0;
        }
        if (words < needed) return (int32_t)needed;
        if (area->width == 0 || area->height == 0) {
            [self writeZeroBits:bits words:needed];
            return (int32_t)needed;
        }
        id<MTLTexture> source = [self sourceTextureForBuffer:buffer];
        if (!source) {
            reg_log("regions: frame has no usable IOSurface for %ux%u", _width, _height);
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        uint32_t dispatchWidth = 0;
        uint32_t dispatchHeight = 0;
        if (area->x < _width && area->y < _height) {
            uint64_t availableWidth = (uint64_t)_width - area->x;
            uint64_t availableHeight = (uint64_t)_height - area->y;
            dispatchWidth = area->width < availableWidth ? area->width : (uint32_t)availableWidth;
            dispatchHeight = area->height < availableHeight ? area->height : (uint32_t)availableHeight;
        }
        if (dispatchWidth == 0 || dispatchHeight == 0) {
            [self writeZeroBits:bits words:needed];
            return (int32_t)needed;
        }
        id<MTLCommandBuffer> commandBuffer = [_queue commandBuffer];
        id<MTLBlitCommandEncoder> blit = [commandBuffer blitCommandEncoder];
        if (!commandBuffer || !blit) {
            reg_log("regions: Metal command or blit encoder failed");
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        [blit fillBuffer:_segmentBits range:NSMakeRange(0, _segmentBitsLength) value:0];
        [blit endEncoding];
        id<MTLComputeCommandEncoder> encoder = [commandBuffer computeCommandEncoder];
        if (!encoder) {
            reg_log("regions: Metal compute encoder failed");
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        [encoder setComputePipelineState:_shiftMismatchPipeline];
        [encoder setTexture:source atIndex:0];
        [encoder setTexture:_reference atIndex:1];
        [encoder setBuffer:_segmentBits offset:0 atIndex:0];
        StGPUVec2 origin = { area->x, area->y };
        [encoder setBytes:&origin length:sizeof origin atIndex:1];
        StGPUInt2 shift = { dx, dy };
        [encoder setBytes:&shift length:sizeof shift atIndex:2];
        uint32_t blocksX = _blocksX;
        [encoder setBytes:&blocksX length:sizeof blocksX atIndex:3];
        [encoder dispatchThreads:MTLSizeMake(dispatchWidth, dispatchHeight, 1) threadsPerThreadgroup:MTLSizeMake(32, 8, 1)];
        [encoder endEncoding];
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: shift_mismatch failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        [self readSegmentBits:bits words:needed];
        return (int32_t)needed;
    }
}

- (int32_t)probeHashesFrame:(CVPixelBufferRef)buffer points:(const StPoint *)points count:(size_t)count hashes:(uint64_t *)hashes hashCap:(size_t)hashCap uniform:(uint32_t *)uniform uniformCap:(size_t)uniformCap {
    @synchronized(self) {
        if (count == 0) return 0;
        if (count > 512) {
            reg_log("regions: probe count %zu exceeds 512", count);
            return 0;
        }
        if (hashCap < count || uniformCap < count) return (int32_t)count;
        if (!points || !hashes || !uniform) {
            reg_log("regions: probe_hashes with null buffer");
            return 0;
        }
        for (size_t index = 0; index < count; index++) {
            uint64_t x = points[index].x;
            if (x + 64u > _width || points[index].y >= _height) {
                reg_log("regions: probe %zu at %u,%u outside %ux%u",
                        index, points[index].x, points[index].y, _width, _height);
                return 0;
            }
        }
        id<MTLTexture> source = [self sourceTextureForBuffer:buffer];
        if (!source) {
            reg_log("regions: frame has no usable IOSurface for %ux%u", _width, _height);
            return 0;
        }
        id<MTLCommandBuffer> commandBuffer = [_queue commandBuffer];
        if (!commandBuffer) {
            reg_log("regions: Metal command buffer failed");
            return 0;
        }
        StGPUVec2 *positions = (StGPUVec2 *)_probePositionsBuffer.contents;
        for (size_t index = 0; index < count; index++) {
            positions[index].x = points[index].x;
            positions[index].y = points[index].y;
        }
        id<MTLComputeCommandEncoder> encoder = [commandBuffer computeCommandEncoder];
        if (!encoder) {
            reg_log("regions: Metal compute encoder failed");
            return 0;
        }
        [encoder setComputePipelineState:_probeHashPipeline];
        [encoder setTexture:source atIndex:0];
        [encoder setBuffer:_probeHashesBuffer offset:0 atIndex:0];
        [encoder setBuffer:_probeUniformsBuffer offset:0 atIndex:1];
        [encoder setBuffer:_probePositionsBuffer offset:0 atIndex:2];
        uint32_t countValue = (uint32_t)count;
        [encoder setBytes:&countValue length:sizeof countValue atIndex:3];
        [encoder dispatchThreads:MTLSizeMake(count, 1, 1)
            threadsPerThreadgroup:MTLSizeMake(MIN((size_t)64, count), 1, 1)];
        [encoder endEncoding];
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: probe_hashes failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            return 0;
        }
        const uint64_t *hashValues = (const uint64_t *)_probeHashesBuffer.contents;
        const uint32_t *uniformValues = (const uint32_t *)_probeUniformsBuffer.contents;
        memcpy(hashes, hashValues, count * sizeof(uint64_t));
        memcpy(uniform, uniformValues, count * sizeof(uint32_t));
        return (int32_t)count;
    }
}

- (int64_t)referenceMatchesHashes:(const uint64_t *)sortedHashes count:(size_t)count area:(const StPixelRect *)area out:(StMatch *)out cap:(size_t)cap {
    @synchronized(self) {
        if (!area) {
            reg_log("regions: reference_matches with null area");
            return -1;
        }
        if (count > 0 && !sortedHashes) {
            reg_log("regions: reference_matches with null hashes");
            return -1;
        }
        if (cap > 0 && !out) {
            reg_log("regions: reference_matches with null output");
            return -1;
        }
        if (count > 512) {
            reg_log("regions: reference_matches hash count %zu exceeds 512", count);
            return -1;
        }
        if (count == 0 || area->width < 64 || area->height == 0) return 0;
        if (area->x >= _width || area->y >= _height) return 0;
        uint64_t availableWidth = (uint64_t)_width - area->x;
        uint64_t availableHeight = (uint64_t)_height - area->y;
        uint32_t areaWidth = area->width < availableWidth ? area->width : (uint32_t)availableWidth;
        uint32_t areaHeight = area->height < availableHeight ? area->height : (uint32_t)availableHeight;
        if (areaWidth < 64 || areaHeight == 0) return 0;

        id<MTLCommandBuffer> commandBuffer = [_queue commandBuffer];
        if (!commandBuffer) {
            reg_log("regions: Metal command buffer failed");
            return -1;
        }
        uint64_t *hashValues = (uint64_t *)_sortedHashesBuffer.contents;
        for (size_t index = 0; index < count; index++) hashValues[index] = sortedHashes[index];
        *(uint32_t *)_matchCountBuffer.contents = 0;
        id<MTLComputeCommandEncoder> encoder = [commandBuffer computeCommandEncoder];
        if (!encoder) {
            reg_log("regions: Metal compute encoder failed");
            return -1;
        }
        [encoder setComputePipelineState:_referenceMatchPipeline];
        [encoder setTexture:_reference atIndex:0];
        [encoder setBuffer:_sortedHashesBuffer offset:0 atIndex:0];
        uint32_t hashCount = (uint32_t)count;
        [encoder setBytes:&hashCount length:sizeof hashCount atIndex:1];
        StGPUVec2 origin = { area->x, area->y };
        [encoder setBytes:&origin length:sizeof origin atIndex:2];
        StGPUVec2 size = { areaWidth, areaHeight };
        [encoder setBytes:&size length:sizeof size atIndex:3];
        [encoder setBuffer:_matchCountBuffer offset:0 atIndex:4];
        [encoder setBuffer:_matchesBuffer offset:0 atIndex:5];
        uint32_t limit = cap > 65536 ? 65536u : (uint32_t)cap;
        [encoder setBytes:&limit length:sizeof limit atIndex:6];
        [encoder dispatchThreads:MTLSizeMake(areaWidth, areaHeight, 1)
            threadsPerThreadgroup:MTLSizeMake(32, 8, 1)];
        [encoder endEncoding];
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: reference_matches failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            return -1;
        }
        uint32_t total = *(const uint32_t *)_matchCountBuffer.contents;
        uint32_t stored = total < limit ? total : limit;
        const StGPUMatch *values = (const StGPUMatch *)_matchesBuffer.contents;
        for (uint32_t index = 0; index < stored; index++) {
            out[index].x = values[index].x;
            out[index].y = values[index].y;
            out[index].probe = values[index].probe;
        }
        return (int64_t)total;
    }
}

- (id<MTLTexture>)scratchTexture {
    if (_scratch) return _scratch;
    MTLTextureDescriptor *descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatR32Uint
                                                                                          width:_width
                                                                                         height:_height
                                                                                      mipmapped:NO];
    descriptor.usage = MTLTextureUsageShaderRead;
    descriptor.storageMode = MTLStorageModePrivate;
    id<MTLTexture> scratch = [_device newTextureWithDescriptor:descriptor];
    if (!scratch) {
        reg_log("regions: scratch texture failed for %ux%u", _width, _height);
        return nil;
    }
    _scratch = scratch;
    return scratch;
}

- (int32_t)applyCopies:(const StBlockCopy *)copies count:(size_t)count {
    @synchronized(self) {
        if (count == 0) return 1;
        if (!copies) {
            reg_log("regions: apply_copies with null copies");
            return 0;
        }
        if (count > 65536) {
            reg_log("regions: apply_copies count %zu too large", count);
            return 0;
        }
        for (size_t index = 0; index < count; index++) {
            const StBlockCopy *copy = &copies[index];
            if (copy->width == 0 || copy->height == 0 ||
                (uint64_t)copy->sx + copy->width > _width ||
                (uint64_t)copy->sy + copy->height > _height ||
                (uint64_t)copy->dx + copy->width > _width ||
                (uint64_t)copy->dy + copy->height > _height) {
                reg_log("regions: copy %zu outside %ux%u", index, _width, _height);
                return 0;
            }
        }
        id<MTLTexture> scratch = [self scratchTexture];
        if (!scratch) return 0;
        id<MTLCommandBuffer> commandBuffer = [_queue commandBuffer];
        if (!commandBuffer) {
            reg_log("regions: Metal command buffer failed");
            return 0;
        }
        id<MTLBlitCommandEncoder> toScratch = [commandBuffer blitCommandEncoder];
        if (!toScratch) {
            reg_log("regions: Metal blit encoder failed");
            return 0;
        }
        for (size_t index = 0; index < count; index++) {
            const StBlockCopy *copy = &copies[index];
            [toScratch copyFromTexture:_reference
                           sourceSlice:0
                           sourceLevel:0
                          sourceOrigin:MTLOriginMake(copy->sx, copy->sy, 0)
                            sourceSize:MTLSizeMake(copy->width, copy->height, 1)
                               toTexture:scratch
                        destinationSlice:0
                        destinationLevel:0
                       destinationOrigin:MTLOriginMake(copy->sx, copy->sy, 0)];
        }
        [toScratch endEncoding];
        id<MTLBlitCommandEncoder> fromScratch = [commandBuffer blitCommandEncoder];
        if (!fromScratch) {
            reg_log("regions: Metal blit encoder failed");
            return 0;
        }
        for (size_t index = 0; index < count; index++) {
            const StBlockCopy *copy = &copies[index];
            [fromScratch copyFromTexture:scratch
                             sourceSlice:0
                             sourceLevel:0
                            sourceOrigin:MTLOriginMake(copy->sx, copy->sy, 0)
                              sourceSize:MTLSizeMake(copy->width, copy->height, 1)
                                 toTexture:_reference
                          destinationSlice:0
                          destinationLevel:0
                         destinationOrigin:MTLOriginMake(copy->dx, copy->dy, 0)];
        }
        [fromScratch endEncoding];
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: apply_copies failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            return 0;
        }
        return 1;
    }
}

- (BOOL)validateRect:(const StPixelRect *)rect {
    if (!rect || rect->width == 0 || rect->height == 0) return NO;
    if ((uint64_t)rect->x + rect->width > _width) return NO;
    if ((uint64_t)rect->y + rect->height > _height) return NO;
    return YES;
}

- (size_t)packFrame:(CVPixelBufferRef)buffer rects:(const StPixelRect *)rects count:(size_t)count alsoCommit:(const StPixelRect *)alsoCommit alsoCount:(size_t)alsoCount out:(uint8_t *)out cap:(size_t)cap {
    @synchronized(self) {
        if (!buffer) {
            reg_log("regions: pack with null frame");
            return 0;
        }
        if ((count > 0 && !rects) || (alsoCount > 0 && !alsoCommit)) {
            reg_log("regions: pack with null rects");
            return 0;
        }
        if (cap > 0 && !out) {
            reg_log("regions: pack with null output");
            return 0;
        }
        if (count > 65536 || alsoCount > 65536) {
            reg_log("regions: pack rect count too large");
            return 0;
        }
        uint64_t packedBytes = 0;
        for (size_t index = 0; index < count; index++) {
            if (![self validateRect:&rects[index]]) {
                reg_log("regions: pack rect %zu outside %ux%u", index, _width, _height);
                return 0;
            }
            uint64_t bytes = (uint64_t)rects[index].width * rects[index].height * 3u;
            if (bytes > UINT32_MAX || packedBytes > UINT32_MAX - bytes || packedBytes + bytes > _stagingLength) {
                reg_log("regions: packed bytes exceed staging buffer");
                return 0;
            }
            packedBytes += bytes;
        }
        for (size_t index = 0; index < alsoCount; index++) {
            if (![self validateRect:&alsoCommit[index]]) {
                reg_log("regions: pack also_commit rect %zu outside %ux%u", index, _width, _height);
                return 0;
            }
        }
        id<MTLTexture> source = [self sourceTextureForBuffer:buffer];
        if (!source) {
            reg_log("regions: frame has no usable IOSurface for %ux%u", _width, _height);
            return 0;
        }
        id<MTLCommandBuffer> commandBuffer = [_queue commandBuffer];
        if (!commandBuffer) {
            reg_log("regions: Metal command buffer failed");
            return 0;
        }
        id<MTLBuffer> staging = _staging;
        BOOL direct = NO;
        if (count > 0 && packedBytes > 0 && out && cap >= packedBytes && (((uintptr_t)out) & 4095u) == 0) {
            if (_directStaging && _directPtr == out && _directLength == (NSUInteger)packedBytes) {
                staging = _directStaging;
                direct = YES;
            } else {
                id<MTLBuffer> wrapping = [_device newBufferWithBytesNoCopy:out
                                                                    length:(NSUInteger)packedBytes
                                                                   options:MTLResourceStorageModeShared
                                                               deallocator:nil];
                if (wrapping) {
                    _directStaging = wrapping;
                    _directPtr = out;
                    _directLength = (NSUInteger)packedBytes;
                    staging = wrapping;
                    direct = YES;
                }
            }
        }
        if (count > 0) {
            id<MTLComputeCommandEncoder> encoder = [commandBuffer computeCommandEncoder];
            if (!encoder) {
                reg_log("regions: Metal compute encoder failed");
                return 0;
            }
            [encoder setComputePipelineState:_packPipeline];
            [encoder setTexture:source atIndex:0];
            [encoder setBuffer:staging offset:0 atIndex:0];
            uint32_t offset = 0;
            for (size_t index = 0; index < count; index++) {
                const StPixelRect *rect = &rects[index];
                StGPUVec2 origin = { rect->x, rect->y };
                uint32_t rectWidth = rect->width;
                uint32_t rectOffset = offset;
                [encoder setBytes:&origin length:sizeof origin atIndex:1];
                [encoder setBytes:&rectWidth length:sizeof rectWidth atIndex:2];
                [encoder setBytes:&rectOffset length:sizeof rectOffset atIndex:3];
                [encoder dispatchThreads:MTLSizeMake(rect->width, rect->height, 1)
                    threadsPerThreadgroup:MTLSizeMake(MIN((uint32_t)32, rect->width), 8, 1)];
                offset += rect->width * rect->height * 3u;
            }
            [encoder endEncoding];
        }
        if (count > 0) {
            id<MTLBlitCommandEncoder> blit = [commandBuffer blitCommandEncoder];
            if (!blit) {
                reg_log("regions: Metal blit encoder failed");
                return 0;
            }
            for (size_t index = 0; index < count; index++) {
                const StPixelRect *rect = &rects[index];
                [blit copyFromTexture:source
                          sourceSlice:0
                          sourceLevel:0
                         sourceOrigin:MTLOriginMake(rect->x, rect->y, 0)
                           sourceSize:MTLSizeMake(rect->width, rect->height, 1)
                              toTexture:_reference
                       destinationSlice:0
                       destinationLevel:0
                      destinationOrigin:MTLOriginMake(rect->x, rect->y, 0)];
            }
            [blit endEncoding];
        }
        if (alsoCount > 0) {
            id<MTLBlitCommandEncoder> blit = [commandBuffer blitCommandEncoder];
            if (!blit) {
                reg_log("regions: Metal blit encoder failed");
                return 0;
            }
            for (size_t index = 0; index < alsoCount; index++) {
                const StPixelRect *rect = &alsoCommit[index];
                [blit copyFromTexture:source
                          sourceSlice:0
                          sourceLevel:0
                         sourceOrigin:MTLOriginMake(rect->x, rect->y, 0)
                           sourceSize:MTLSizeMake(rect->width, rect->height, 1)
                              toTexture:_reference
                       destinationSlice:0
                       destinationLevel:0
                      destinationOrigin:MTLOriginMake(rect->x, rect->y, 0)];
            }
            [blit endEncoding];
        }
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: pack failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            return 0;
        }
        if (!direct && packedBytes > 0 && out && cap > 0) {
            size_t copyLength = cap < packedBytes ? cap : (size_t)packedBytes;
            memcpy(out, _staging.contents, copyLength);
        }
        return (size_t)packedBytes;
    }
}

- (int32_t)commitFrame:(CVPixelBufferRef)buffer rects:(const StPixelRect *)rects count:(size_t)count {
    @synchronized(self) {
        if (count == 0) return 1;
        if (!buffer) {
            reg_log("regions: commit with null frame");
            return 0;
        }
        if (!rects) {
            reg_log("regions: commit with null rects");
            return 0;
        }
        if (count > 65536) {
            reg_log("regions: commit rect count too large");
            return 0;
        }
        for (size_t index = 0; index < count; index++) {
            if (![self validateRect:&rects[index]]) {
                reg_log("regions: commit rect %zu outside %ux%u", index, _width, _height);
                return 0;
            }
        }
        id<MTLTexture> source = [self sourceTextureForBuffer:buffer];
        if (!source) {
            reg_log("regions: frame has no usable IOSurface for %ux%u", _width, _height);
            return 0;
        }
        id<MTLCommandBuffer> commandBuffer = [_queue commandBuffer];
        if (!commandBuffer) {
            reg_log("regions: Metal command buffer failed");
            return 0;
        }
        id<MTLBlitCommandEncoder> blit = [commandBuffer blitCommandEncoder];
        if (!blit) {
            reg_log("regions: Metal blit encoder failed");
            return 0;
        }
        for (size_t index = 0; index < count; index++) {
            const StPixelRect *rect = &rects[index];
            [blit copyFromTexture:source
                      sourceSlice:0
                      sourceLevel:0
                     sourceOrigin:MTLOriginMake(rect->x, rect->y, 0)
                       sourceSize:MTLSizeMake(rect->width, rect->height, 1)
                          toTexture:_reference
                   destinationSlice:0
                   destinationLevel:0
                  destinationOrigin:MTLOriginMake(rect->x, rect->y, 0)];
        }
        [blit endEncoding];
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: commit failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            return 0;
        }
        return 1;
    }
}

@end

static CVPixelBufferRef regions_pixel_buffer(StHandle frame) {
    return frame ? st_mac_pixel_buffer(frame) : NULL;
}

StHandle st_regions_new(uint32_t width, uint32_t height) {
    @autoreleasepool {
        StRegions *regions = [[StRegions alloc] initWithWidth:width height:height];
        if (!regions) return 0;
        return (StHandle)(uintptr_t)(__bridge_retained void *)regions;
    }
}

void st_regions_free(StHandle regions) {
    @autoreleasepool {
        if (!regions) return;
        StRegions *instance = (__bridge_transfer StRegions *)(void *)(uintptr_t)regions;
        (void)instance;
    }
}

int32_t st_regions_changed(StHandle regions, StHandle frame, uint32_t *bits, size_t words) {
    @autoreleasepool {
        if (!regions) {
            reg_log("regions: changed with null handle");
            return 0;
        }
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        return [instance changedFrame:regions_pixel_buffer(frame) bits:bits words:words];
    }
}

int32_t st_regions_changed_commit(StHandle regions, StHandle frame, uint32_t *bits, size_t words) {
    @autoreleasepool {
        if (!regions) {
            reg_log("regions: changed_commit with null handle");
            return 0;
        }
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        return [instance changedCommitFrame:regions_pixel_buffer(frame) bits:bits words:words];
    }
}

int32_t st_regions_shift_mismatch(StHandle regions, StHandle frame, int32_t dx, int32_t dy, const StPixelRect *area, uint32_t *bits, size_t words) {
    @autoreleasepool {
        if (!regions) {
            reg_log("regions: shift_mismatch with null handle");
            return 0;
        }
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        return [instance shiftMismatchFrame:regions_pixel_buffer(frame) dx:dx dy:dy area:area bits:bits words:words];
    }
}

int32_t st_regions_probe_hashes(StHandle regions, StHandle frame, const StPoint *points, size_t count, uint64_t *hashes, size_t hash_cap, uint32_t *uniform, size_t uniform_cap) {
    @autoreleasepool {
        if (!regions) {
            reg_log("regions: probe_hashes with null handle");
            return 0;
        }
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        return [instance probeHashesFrame:regions_pixel_buffer(frame) points:points count:count hashes:hashes hashCap:hash_cap uniform:uniform uniformCap:uniform_cap];
    }
}

int64_t st_regions_reference_matches(StHandle regions, const uint64_t *sorted_hashes, size_t count, const StPixelRect *area, StMatch *out, size_t cap) {
    @autoreleasepool {
        if (!regions) {
            reg_log("regions: reference_matches with null handle");
            return -1;
        }
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        return [instance referenceMatchesHashes:sorted_hashes count:count area:area out:out cap:cap];
    }
}

int32_t st_regions_apply_copies(StHandle regions, const StBlockCopy *copies, size_t count) {
    @autoreleasepool {
        if (!regions) {
            reg_log("regions: apply_copies with null handle");
            return 0;
        }
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        return [instance applyCopies:copies count:count];
    }
}

size_t st_regions_pack(StHandle regions, StHandle frame, const StPixelRect *rects, size_t count, const StPixelRect *also_commit, size_t also_count, uint8_t *out, size_t cap) {
    @autoreleasepool {
        if (!regions) {
            reg_log("regions: pack with null handle");
            return 0;
        }
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        return [instance packFrame:regions_pixel_buffer(frame) rects:rects count:count alsoCommit:also_commit alsoCount:also_count out:out cap:cap];
    }
}

int32_t st_regions_commit(StHandle regions, StHandle frame, const StPixelRect *rects, size_t count) {
    @autoreleasepool {
        if (!regions) {
            reg_log("regions: commit with null handle");
            return 0;
        }
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        return [instance commitFrame:regions_pixel_buffer(frame) rects:rects count:count];
    }
}
