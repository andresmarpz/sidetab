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


_Static_assert(sizeof(StGPUVec2) == 8, "uint2 layout");
_Static_assert(sizeof(StGPUInt2) == 8, "int2 layout");

// The caller picks how far around its centre to search; the axes are searched further out.
enum { kSearchMaxRadius = 128, kSearchReach = 256, kSearchProbes = 32 };
// Both radii and the reach are multiples of 8, so a thread's 16 shifts stay on one line.
static uint32_t search_shift_count(int32_t radius) { return 4 * radius * radius + 4 * kSearchReach; }

static NSString *const kRegionShader = @"\
#include <metal_stdlib>\n\
using namespace metal;\n\
\n\
// One bit per (pixel row, 64 px block column), set when any pixel of the segment changed.\n\
// One pixel per thread. A SIMD group that shares one bit writes it once; any other group\n\
// writes one bit per changed lane, so no layout of lanes over pixels loses a change.\n\
kernel void regionSegmentDiff(texture2d<uint, access::read> current [[texture(0)]],\n\
                              texture2d<uint, access::read> reference [[texture(1)]],\n\
                              device atomic_uint *bits [[buffer(0)]],\n\
                              constant uint &blocksX [[buffer(1)]],\n\
                              uint2 gid [[thread_position_in_grid]]) {\n\
    bool changed = false;\n\
    if (gid.x < current.get_width() && gid.y < current.get_height()) {\n\
        changed = current.read(gid).r != reference.read(gid).r;\n\
    }\n\
    if (!simd_any(changed)) { return; }\n\
    uint index = gid.y * blocksX + (gid.x >> 6);\n\
    if (simd_all(index == simd_broadcast_first(index))) {\n\
        if (simd_is_first()) {\n\
            atomic_fetch_or_explicit(&bits[index >> 5], 1u << (index & 31), memory_order_relaxed);\n\
        }\n\
    } else if (changed) {\n\
        atomic_fetch_or_explicit(&bits[index >> 5], 1u << (index & 31), memory_order_relaxed);\n\
    }\n\
}\n\
\n\
// The same vote, one bit per 64 px block.\n\
kernel void regionBlockDiff(texture2d<uint, access::read> current [[texture(0)]],\n\
                            texture2d<uint, access::read> reference [[texture(1)]],\n\
                            device atomic_uint *bits [[buffer(0)]],\n\
                            constant uint &blocksX [[buffer(1)]],\n\
                            uint2 gid [[thread_position_in_grid]]) {\n\
    bool changed = false;\n\
    if (gid.x < current.get_width() && gid.y < current.get_height()) {\n\
        changed = current.read(gid).r != reference.read(gid).r;\n\
    }\n\
    if (!simd_any(changed)) { return; }\n\
    uint block = (gid.y >> 6) * blocksX + (gid.x >> 6);\n\
    if (simd_all(block == simd_broadcast_first(block))) {\n\
        if (simd_is_first()) {\n\
            atomic_fetch_or_explicit(&bits[block >> 5], 1u << (block & 31), memory_order_relaxed);\n\
        }\n\
    } else if (changed) {\n\
        atomic_fetch_or_explicit(&bits[block >> 5], 1u << (block & 31), memory_order_relaxed);\n\
    }\n\
}\n\
\n\
// Per probe block, one thread per pixel row: `rows` keeps, of the rows that differ from the row\n\
// above (scaled content repeats rows, and a repeated row matches several shifts), the one with the\n\
// most changes of colour, as (changes << 12 | row << 6 | first change).\n\
kernel void regionProbePick(texture2d<uint, access::read> current [[texture(0)]],\n\
                            device const uint2 *blocks [[buffer(0)]],\n\
                            device atomic_uint *rows [[buffer(1)]],\n\
                            uint2 gid [[thread_position_in_grid]]) {\n\
    uint2 o = blocks[gid.x];\n\
    uint y = o.y + gid.y;\n\
    if (y == 0 || y >= current.get_height()) { return; }\n\
    uint w = min(64u, current.get_width() - o.x);\n\
    uint last = current.read(uint2(o.x, y)).r;\n\
    uint changes = 0, first = 0;\n\
    bool edge = last != current.read(uint2(o.x, y - 1)).r;\n\
    for (uint x = 1; x < w; ++x) {\n\
        uint v = current.read(uint2(o.x + x, y)).r;\n\
        if (v != last && changes++ == 0) { first = x; }\n\
        if (v != current.read(uint2(o.x + x, y - 1)).r) { edge = true; }\n\
        last = v;\n\
    }\n\
    if (edge && changes >= 4) {\n\
        atomic_fetch_max_explicit(&rows[gid.x], (changes << 12) | (gid.y << 6) | first, memory_order_relaxed);\n\
    }\n\
}\n\
\n\
// The shifts tried: a square around `center`, then dy = 0 and dx = 0 out to `reach` for fast\n\
// scrolls. Every run of 16 indices from a multiple of 16 lies on one line.\n\
struct ShiftSearch { int2 center; int radius; int reach; };\n\
static int2 searchShift(uint index, constant ShiftSearch &s) {\n\
    int side = 2 * s.radius;\n\
    int i = int(index);\n\
    if (i < side * side) { return s.center + int2(i % side, i / side) - s.radius; }\n\
    int k = i - side * side;\n\
    int line = 2 * s.reach;\n\
    return k < line ? int2(k - s.reach, 0) : int2(0, k - line - s.reach);\n\
}\n\
\n\
// One thread per (probe, 16 shifts). Only a reference pixel that looks like the probe's first\n\
// change of colour is compared further, so a wrong shift costs one read. A probe row found in the\n\
// reference votes for that shift; `best` keeps (votes << 20 | shift index) of the most voted one.\n\
kernel void regionShiftSearch(texture2d<uint, access::read> current [[texture(0)]],\n\
                              texture2d<uint, access::read> reference [[texture(1)]],\n\
                              device const uint *rows [[buffer(0)]],\n\
                              device atomic_uint *votes [[buffer(1)]],\n\
                              device atomic_uint *best [[buffer(2)]],\n\
                              constant ShiftSearch &search [[buffer(3)]],\n\
                              device const uint2 *blocks [[buffer(4)]],\n\
                              uint2 gid [[thread_position_in_grid]]) {\n\
    uint row = rows[gid.x];\n\
    if (row == 0) { return; }\n\
    uint2 o = blocks[gid.x];\n\
    int w = int(min(64u, current.get_width() - o.x));\n\
    int2 p = int2(o.x, o.y + ((row >> 6) & 63));\n\
    int first = int(row & 63);\n\
    uint key = current.read(uint2(p + int2(first, 0))).r;\n\
    int2 last = int2(int(reference.get_width()) - w, int(reference.get_height()) - 1);\n\
    for (uint index = gid.y * 16; index < gid.y * 16 + 16; ++index) {\n\
        int2 d = searchShift(index, search);\n\
        int2 s = p - d;\n\
        if (s.x < 0 || s.y < 1 || any(s > last) || all(d == 0)\n\
            || reference.read(uint2(s + int2(first, 0))).r != key) { continue; }\n\
        // On from the change of colour, so the flat lead-in that many shifts share comes last.\n\
        int j = 1;\n\
        for (int k = first + 1; j < w; ++j, ++k) {\n\
            if (k == w) { k = 0; }\n\
            if (current.read(uint2(p.x + k, p.y)).r != reference.read(uint2(s.x + k, s.y)).r) { break; }\n\
        }\n\
        // The row above pins the shift to the pixel.\n\
        for (int k = 0; j == w && k < w; ++k) {\n\
            if (current.read(uint2(p.x + k, p.y - 1)).r != reference.read(uint2(s.x + k, s.y - 1)).r) { j = 0; }\n\
        }\n\
        if (j < w) { continue; }\n\
        uint n = atomic_fetch_add_explicit(&votes[index], 1u, memory_order_relaxed) + 1;\n\
        atomic_fetch_max_explicit(best, (n << 20) | index, memory_order_relaxed);\n\
    }\n\
}\n\
\n\
// Segments of `area` that are not the reference moved by the shift the search found.\n\
kernel void regionFoundMismatch(texture2d<uint, access::read> current [[texture(0)]],\n\
                                texture2d<uint, access::read> reference [[texture(1)]],\n\
                                device atomic_uint *bits [[buffer(0)]],\n\
                                constant uint2 &origin [[buffer(1)]],\n\
                                device const uint *best [[buffer(2)]],\n\
                                constant ShiftSearch &search [[buffer(3)]],\n\
                                constant uint &blocksX [[buffer(4)]],\n\
                                uint2 gid [[thread_position_in_grid]]) {\n\
    uint2 p = origin + gid;\n\
    bool mismatch = false;\n\
    if (*best != 0 && p.x < current.get_width() && p.y < current.get_height()) {\n\
        int2 s = int2(p) - searchShift(*best & 0xfffff, search);\n\
        mismatch = s.x < 0 || s.y < 0\n\
            || s.x >= int(current.get_width()) || s.y >= int(current.get_height())\n\
            || current.read(p).r != reference.read(uint2(s)).r;\n\
    }\n\
    if (!simd_any(mismatch)) { return; }\n\
    uint index = p.y * blocksX + (p.x >> 6);\n\
    bool shared = simd_all(index == simd_broadcast_first(index));\n\
    if (shared ? simd_is_first() : mismatch) {\n\
        atomic_fetch_or_explicit(&bits[index >> 5], 1u << (index & 31), memory_order_relaxed);\n\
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

typedef struct StShiftSearch {
    const StPoint *blocks;
    size_t count;
    int32_t center_x, center_y, radius;
    StPixelRect area;
    int32_t *shift; // dx, dy, votes
    uint32_t *mismatch;
} StShiftSearch;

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
    id<MTLComputePipelineState> _blockDiffPipeline;
    id<MTLComputePipelineState> _probePickPipeline;
    id<MTLComputePipelineState> _shiftSearchPipeline;
    id<MTLComputePipelineState> _foundMismatchPipeline;
    id<MTLComputePipelineState> _packPipeline;
    id<MTLTexture> _reference;
    id<MTLBuffer> _segmentBits;
    id<MTLBuffer> _probeBlocks;
    id<MTLBuffer> _probeRows;
    id<MTLBuffer> _shiftVotes;
    id<MTLBuffer> _bestShift;
    id<MTLBuffer> _mismatchBits;
    id<MTLCommandBuffer> _pendingCopies;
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
- (int32_t)changedFrame:(CVPixelBufferRef)buffer bits:(uint32_t *)bits words:(size_t)words search:(const StShiftSearch *)search;
- (int32_t)changedBlocksFrame:(CVPixelBufferRef)buffer bits:(uint32_t *)bits words:(size_t)words;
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
        @"regionSegmentDiff", @"regionBlockDiff", @"regionProbePick",
        @"regionShiftSearch", @"regionFoundMismatch", @"regionPack",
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
    _blockDiffPipeline = pipelines[1];
    _probePickPipeline = pipelines[2];
    _shiftSearchPipeline = pipelines[3];
    _foundMismatchPipeline = pipelines[4];
    _packPipeline = pipelines[5];

    MTLTextureDescriptor *referenceDescriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatR32Uint
                                                                                                     width:width
                                                                                                    height:height
                                                                                                 mipmapped:NO];
    referenceDescriptor.usage = MTLTextureUsageShaderRead;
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

    _probeBlocks = [device newBufferWithLength:kSearchProbes * sizeof(StGPUVec2) options:MTLResourceStorageModeShared];
    _probeRows = [device newBufferWithLength:kSearchProbes * sizeof(uint32_t) options:MTLResourceStorageModePrivate];
    _shiftVotes = [device newBufferWithLength:search_shift_count(kSearchMaxRadius) * sizeof(uint32_t) options:MTLResourceStorageModePrivate];
    _bestShift = [device newBufferWithLength:sizeof(uint32_t) options:MTLResourceStorageModeShared];
    _mismatchBits = [device newBufferWithLength:_segmentBitsLength options:MTLResourceStorageModeShared];
    if (!_probeBlocks || !_probeRows || !_shiftVotes || !_bestShift || !_mismatchBits) {
        reg_log("regions: shift search buffer failed");
        return nil;
    }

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

- (void)readBits:(id<MTLBuffer>)buffer into:(uint32_t *)bits words:(size_t)words {
    const uint32_t *source = (const uint32_t *)buffer.contents;
    memcpy(bits, source, words * sizeof(uint32_t));
    uint64_t segments = (uint64_t)_height * (uint64_t)_blocksX;
    uint32_t remainder = (uint32_t)(segments & 31u);
    if (remainder != 0 && words > 0) {
        bits[words - 1] &= (1u << remainder) - 1u;
    }
}

- (int32_t)changedFrame:(CVPixelBufferRef)buffer bits:(uint32_t *)bits words:(size_t)words search:(const StShiftSearch *)search {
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
        bool searching = search && [self search:search clearedBy:blit];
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
        [encoder dispatchThreads:MTLSizeMake(_width, _height, 1)
                threadsPerThreadgroup:MTLSizeMake(32, 8, 1)];
        if (searching) [self encodeSearch:search frame:source into:encoder];
        [encoder endEncoding];
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: changed failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            [self writeAllBits:bits words:needed];
            return (int32_t)needed;
        }
        [self readBits:_segmentBits into:bits words:needed];
        if (searching) [self readShift:search];
        return (int32_t)needed;
    }
}

- (int32_t)changedBlocksFrame:(CVPixelBufferRef)buffer bits:(uint32_t *)bits words:(size_t)words {
    @synchronized(self) {
        uint32_t needed = _blockWords;
        if (!bits) {
            reg_log("regions: changed_blocks with null bits");
            return 0;
        }
        if (words < needed) return (int32_t)needed;
        if (!buffer) {
            reg_log("regions: changed_blocks with null frame");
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
        [encoder setComputePipelineState:_blockDiffPipeline];
        [encoder setTexture:source atIndex:0];
        [encoder setTexture:_reference atIndex:1];
        [encoder setBuffer:_segmentBits offset:0 atIndex:0];
        uint32_t blocksX = _blocksX;
        [encoder setBytes:&blocksX length:sizeof blocksX atIndex:1];
        [encoder dispatchThreads:MTLSizeMake(_width, _height, 1)
                threadsPerThreadgroup:MTLSizeMake(32, 8, 1)];
        [encoder endEncoding];
        [commandBuffer commit];
        [commandBuffer waitUntilCompleted];
        if (commandBuffer.error) {
            reg_log("regions: changed_blocks failed: %s", commandBuffer.error.localizedDescription.UTF8String);
            for (uint32_t i = 0; i < needed; i++) bits[i] = UINT32_MAX;
            return (int32_t)needed;
        }
        memcpy(bits, _segmentBits.contents, bitBytes);
        return (int32_t)needed;
    }
}

// The search rides in the diff's command buffer, so detection adds GPU work but no second wait.
// Both encode into a serial encoder: each dispatch sees what the one before it wrote.
- (BOOL)search:(const StShiftSearch *)search clearedBy:(id<MTLBlitCommandEncoder>)blit {
    const StPixelRect *area = &search->area;
    if (search->radius < 8 || search->radius > kSearchMaxRadius || search->radius % 8 != 0) return NO;
    if (!search->blocks || search->count == 0 || search->count > kSearchProbes || area->width == 0 || area->height == 0 ||
        (uint64_t)area->x + area->width > _width || (uint64_t)area->y + area->height > _height) return NO;
    for (size_t i = 0; i < search->count; i++) {
        if (search->blocks[i].x >= _width || search->blocks[i].y >= _height) return NO;
    }
    memcpy(_probeBlocks.contents, search->blocks, search->count * sizeof(StPoint));
    [blit fillBuffer:_mismatchBits range:NSMakeRange(0, _segmentBitsLength) value:0];
    [blit fillBuffer:_probeRows range:NSMakeRange(0, _probeRows.length) value:0];
    [blit fillBuffer:_shiftVotes range:NSMakeRange(0, _shiftVotes.length) value:0];
    [blit fillBuffer:_bestShift range:NSMakeRange(0, _bestShift.length) value:0];
    return YES;
}

- (void)encodeSearch:(const StShiftSearch *)search frame:(id<MTLTexture>)source into:(id<MTLComputeCommandEncoder>)encoder {
    struct { StGPUInt2 center; int32_t radius; int32_t reach; } shifts = {
        { search->center_x, search->center_y }, search->radius, kSearchReach,
    };
    [encoder setTexture:source atIndex:0];
    [encoder setTexture:_reference atIndex:1];
    [encoder setComputePipelineState:_probePickPipeline];
    [encoder setBuffer:_probeBlocks offset:0 atIndex:0];
    [encoder setBuffer:_probeRows offset:0 atIndex:1];
    [encoder dispatchThreads:MTLSizeMake(search->count, 64, 1) threadsPerThreadgroup:MTLSizeMake(1, 64, 1)];
    [encoder setComputePipelineState:_shiftSearchPipeline];
    [encoder setBuffer:_probeRows offset:0 atIndex:0];
    [encoder setBuffer:_shiftVotes offset:0 atIndex:1];
    [encoder setBuffer:_bestShift offset:0 atIndex:2];
    [encoder setBytes:&shifts length:sizeof shifts atIndex:3];
    [encoder setBuffer:_probeBlocks offset:0 atIndex:4];
    [encoder dispatchThreads:MTLSizeMake(search->count, search_shift_count(search->radius) / 16, 1) threadsPerThreadgroup:MTLSizeMake(1, 256, 1)];
    [encoder setComputePipelineState:_foundMismatchPipeline];
    [encoder setBuffer:_mismatchBits offset:0 atIndex:0];
    StGPUVec2 origin = { search->area.x, search->area.y };
    [encoder setBytes:&origin length:sizeof origin atIndex:1];
    [encoder setBuffer:_bestShift offset:0 atIndex:2];
    uint32_t blocksX = _blocksX;
    [encoder setBytes:&blocksX length:sizeof blocksX atIndex:4];
    [encoder dispatchThreads:MTLSizeMake(search->area.width, search->area.height, 1) threadsPerThreadgroup:MTLSizeMake(32, 8, 1)];
}

- (void)readShift:(const StShiftSearch *)search {
    uint32_t best = *(const uint32_t *)_bestShift.contents;
    if (best == 0) return;
    int32_t index = (int32_t)(best & 0xfffff);
    int32_t side = 2 * search->radius;
    int32_t line = 2 * kSearchReach;
    int32_t beyond = index - side * side;
    if (beyond < 0) {
        search->shift[0] = search->center_x + index % side - search->radius;
        search->shift[1] = search->center_y + index / side - search->radius;
    } else {
        search->shift[0] = beyond < line ? beyond - kSearchReach : 0;
        search->shift[1] = beyond < line ? 0 : beyond - line - kSearchReach;
    }
    search->shift[2] = (int32_t)(best >> 20);
    [self readBits:_mismatchBits into:search->mismatch words:_segmentWords];
}

// Copies are not waited for; a failed one is reported by the next call that does wait.
- (BOOL)copiesFailed {
    if (!_pendingCopies || _pendingCopies.status < MTLCommandBufferStatusCompleted) return NO;
    NSError *error = _pendingCopies.error;
    if (error) reg_log("regions: apply_copies failed: %s", error.localizedDescription.UTF8String);
    _pendingCopies = nil;
    return error != nil;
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
        _pendingCopies = commandBuffer;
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
        if ([self copiesFailed]) return 0;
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
        if ([self copiesFailed]) return 0;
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
        return [instance changedFrame:regions_pixel_buffer(frame) bits:bits words:words search:NULL];
    }
}

int32_t st_regions_changed_blocks(StHandle regions, StHandle frame, uint32_t *bits, size_t words) {
    @autoreleasepool {
        if (!regions) {
            reg_log("regions: changed_blocks with null handle");
            return 0;
        }
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        return [instance changedBlocksFrame:regions_pixel_buffer(frame) bits:bits words:words];
    }
}

int32_t st_regions_changed_search(StHandle regions, StHandle frame, uint32_t *bits, size_t words, const StPoint *blocks,
                                  size_t count, int32_t center_x, int32_t center_y, int32_t radius, const StPixelRect *area,
                                  int32_t *shift, size_t shift_len, uint32_t *mismatch, size_t mismatch_words) {
    @autoreleasepool {
        if (!regions || !area || !shift || shift_len < 3 || !mismatch || mismatch_words < words) return 0;
        StRegions *instance = (__bridge StRegions *)(void *)(uintptr_t)regions;
        shift[2] = 0;
        StShiftSearch search = { blocks, count, center_x, center_y, radius, *area, shift, mismatch };
        return [instance changedFrame:regions_pixel_buffer(frame) bits:bits words:words search:&search];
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
