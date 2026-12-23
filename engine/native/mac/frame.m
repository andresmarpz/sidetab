#import <Foundation/Foundation.h>
#import <CoreVideo/CoreVideo.h>
#import <Accelerate/Accelerate.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../platform.h"
#include "mac.h"

void st_mac_log(const char *format, ...) {
    char line[1024];
    va_list args;
    va_start(args, format);
    int written = vsnprintf(line, sizeof(line), format, args);
    va_end(args);
    if (written < 0) {
        static const char fallback[] = "native: could not format log line";
        st_log((const uint8_t *)fallback, sizeof(fallback) - 1);
        return;
    }
    size_t len = (size_t)written < sizeof(line) ? (size_t)written : sizeof(line) - 1;
    for (size_t i = 0; i < len; i++) {
        if (line[i] == '\n' || line[i] == '\r') line[i] = ' ';
    }
    st_log((const uint8_t *)line, len);
}

static int frame_format(CVPixelBufferRef buffer) {
    OSType type = CVPixelBufferGetPixelFormatType(buffer);
    if (type == kCVPixelFormatType_32BGRA) return ST_FORMAT_BGRA;
    if (type == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange) return ST_FORMAT_NV12;
    st_mac_log("frame: unsupported pixel format %u", (unsigned)type);
    return 0;
}

static StFrame *frame_from_handle(StHandle handle) {
    return (StFrame *)(uintptr_t)handle;
}

CVPixelBufferRef st_mac_pixel_buffer(StHandle handle) {
    if (!handle) return NULL;
    return frame_from_handle(handle)->buffer;
}

StHandle st_mac_frame_new(CVPixelBufferRef buffer, const StRect *dirty, size_t count) {
    if (!buffer) {
        st_mac_log("frame: null pixel buffer");
        return 0;
    }
    if (count > 0 && !dirty) {
        st_mac_log("frame: %zu dirty rects without a pointer", count);
        return 0;
    }
    if (count > SIZE_MAX / sizeof(StRect)) {
        st_mac_log("frame: dirty rect count %zu is too large", count);
        return 0;
    }
    StFrame *frame = calloc(1, sizeof(StFrame));
    if (!frame) {
        st_mac_log("frame: could not allocate frame");
        return 0;
    }
    if (count > 0) {
        frame->dirty = malloc(count * sizeof(StRect));
        if (!frame->dirty) {
            free(frame);
            st_mac_log("frame: could not allocate %zu dirty rects", count);
            return 0;
        }
        memcpy(frame->dirty, dirty, count * sizeof(StRect));
    }
    atomic_init(&frame->refs, 1);
    frame->buffer = CVPixelBufferRetain(buffer);
    frame->dirty_count = count;
    if (!frame->buffer) {
        free(frame->dirty);
        free(frame);
        st_mac_log("frame: could not retain pixel buffer");
        return 0;
    }
    return (StHandle)(uintptr_t)frame;
}

void st_frame_retain(StHandle handle) {
    if (!handle) return;
    StFrame *frame = frame_from_handle(handle);
    atomic_fetch_add(&frame->refs, 1);
}

void st_frame_release(StHandle handle) {
    if (!handle) return;
    StFrame *frame = frame_from_handle(handle);
    uint32_t old = atomic_fetch_sub(&frame->refs, 1);
    if (old == 1) {
        CVPixelBufferRelease(frame->buffer);
        free(frame->dirty);
        free(frame);
    }
}

static StHandle frame_from_bgra_impl(const uint8_t *pixels, size_t len, uint32_t width, uint32_t height,
                                     const StRect *dirty, size_t dirty_count, BOOL backed) {
    if (!pixels || width == 0 || height == 0) {
        st_mac_log("frame_from_bgra: invalid arguments (%ux%u, %zu bytes)", width, height, len);
        return 0;
    }
    if (dirty_count > 0 && !dirty) {
        st_mac_log("frame_from_bgra: %zu dirty rects without a pointer", dirty_count);
        return 0;
    }
    if ((size_t)width > SIZE_MAX / 4) {
        st_mac_log("frame_from_bgra: width %u is too large", width);
        return 0;
    }
    size_t row_bytes = (size_t)width * 4;
    if ((size_t)height > SIZE_MAX / row_bytes) {
        st_mac_log("frame_from_bgra: height %u is too large", height);
        return 0;
    }
    size_t needed = row_bytes * (size_t)height;
    if (len < needed) {
        st_mac_log("frame_from_bgra: %zu bytes is less than %zu", len, needed);
        return 0;
    }

    NSDictionary *attributes = backed ? @{
        (__bridge NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA),
        (__bridge NSString *)kCVPixelBufferWidthKey: @(width),
        (__bridge NSString *)kCVPixelBufferHeightKey: @(height),
        (__bridge NSString *)kCVPixelBufferIOSurfacePropertiesKey: @{},
        (__bridge NSString *)kCVPixelBufferMetalCompatibilityKey: @YES,
    } : @{
        (__bridge NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA),
        (__bridge NSString *)kCVPixelBufferWidthKey: @(width),
        (__bridge NSString *)kCVPixelBufferHeightKey: @(height),
    };
    CVPixelBufferRef buffer = NULL;
    CVReturn status = CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA,
                                          (__bridge CFDictionaryRef)attributes, &buffer);
    if (status != kCVReturnSuccess || !buffer) {
        st_mac_log("frame_from_bgra: CVPixelBufferCreate failed (%d)", (int)status);
        if (buffer) CVPixelBufferRelease(buffer);
        return 0;
    }
    status = CVPixelBufferLockBaseAddress(buffer, 0);
    if (status != kCVReturnSuccess) {
        st_mac_log("frame_from_bgra: CVPixelBufferLockBaseAddress failed (%d)", (int)status);
        CVPixelBufferRelease(buffer);
        return 0;
    }
    uint8_t *base = (uint8_t *)CVPixelBufferGetBaseAddress(buffer);
    size_t stride = CVPixelBufferGetBytesPerRow(buffer);
    if (!base || stride < row_bytes) {
        st_mac_log("frame_from_bgra: pixel buffer has no writable base (%zu stride, %zu row)", stride, row_bytes);
        CVPixelBufferUnlockBaseAddress(buffer, 0);
        CVPixelBufferRelease(buffer);
        return 0;
    }
    for (uint32_t y = 0; y < height; y++) {
        memcpy(base + (size_t)y * stride, pixels + (size_t)y * row_bytes, row_bytes);
    }
    CVPixelBufferUnlockBaseAddress(buffer, 0);

    StHandle frame = st_mac_frame_new(buffer, dirty, dirty_count);
    CVPixelBufferRelease(buffer);
    return frame;
}

StHandle st_frame_from_bgra(const uint8_t *pixels, size_t len, uint32_t width, uint32_t height,
                            const StRect *dirty, size_t dirty_count) {
    return frame_from_bgra_impl(pixels, len, width, height, dirty, dirty_count, YES);
}

StHandle st_frame_from_bgra_unbacked(const uint8_t *pixels, size_t len, uint32_t width, uint32_t height,
                                     const StRect *dirty, size_t dirty_count) {
    return frame_from_bgra_impl(pixels, len, width, height, dirty, dirty_count, NO);
}

uint32_t st_frame_refs(StHandle handle) {
    StFrame *frame = frame_from_handle(handle);
    if (!frame) return 0;
    uint32_t refs = (uint32_t)atomic_load(&frame->refs);
    if (frame->buffer) {
        CFIndex buffer_refs = CFGetRetainCount((CFTypeRef)frame->buffer);
        if (buffer_refs > (CFIndex)refs) {
            refs = buffer_refs > (CFIndex)UINT32_MAX ? UINT32_MAX : (uint32_t)buffer_refs;
        }
    }
    return refs;
}

int32_t st_frame_update_bgra(StHandle handle, const uint8_t *pixels, size_t len, uint32_t width,
                             uint32_t height, const StRect *copy_rects, size_t copy_count,
                             const StRect *dirty_rects, size_t dirty_count) {
    StFrame *frame = frame_from_handle(handle);
    if (!frame || !pixels || width == 0 || height == 0 || len < (size_t)width * height * 4) {
        st_mac_log("frame_update_bgra: invalid arguments");
        return 0;
    }
    if (copy_count > 0 && !copy_rects) {
        st_mac_log("frame_update_bgra: copy rects without a pointer");
        return 0;
    }
    if (dirty_count > 0 && !dirty_rects) {
        st_mac_log("frame_update_bgra: dirty rects without a pointer");
        return 0;
    }
    if (atomic_load(&frame->refs) != 1) {
        st_mac_log("frame_update_bgra: frame is still referenced");
        return 0;
    }
    CVPixelBufferRef buffer = frame->buffer;
    if (!buffer || frame_format(buffer) != ST_FORMAT_BGRA) {
        st_mac_log("frame_update_bgra: frame is not BGRA");
        return 0;
    }
    size_t image_w = CVPixelBufferGetWidth(buffer);
    size_t image_h = CVPixelBufferGetHeight(buffer);
    if (image_w != width || image_h != height) {
        st_mac_log("frame_update_bgra: size mismatch");
        return 0;
    }
    if (CVPixelBufferLockBaseAddress(buffer, 0) != kCVReturnSuccess) {
        st_mac_log("frame_update_bgra: lock failed");
        return 0;
    }
    uint8_t *base = (uint8_t *)CVPixelBufferGetBaseAddress(buffer);
    size_t stride = CVPixelBufferGetBytesPerRow(buffer);
    size_t src_stride = (size_t)width * 4;
    if (!base || stride < src_stride) {
        CVPixelBufferUnlockBaseAddress(buffer, 0);
        st_mac_log("frame_update_bgra: no writable base");
        return 0;
    }
    for (size_t i = 0; i < copy_count; i++) {
        double x0d = copy_rects[i].x, y0d = copy_rects[i].y;
        double x1d = x0d + copy_rects[i].width, y1d = y0d + copy_rects[i].height;
        if (!(x1d > 0 && y1d > 0 && x0d < (double)width && y0d < (double)height)) continue;
        if (x0d < 0) x0d = 0;
        if (y0d < 0) y0d = 0;
        if (x1d > (double)width) x1d = (double)width;
        if (y1d > (double)height) y1d = (double)height;
        size_t x0 = (size_t)x0d, y0 = (size_t)y0d;
        size_t x1 = (size_t)x1d, y1 = (size_t)y1d;
        if (x1 <= x0 || y1 <= y0) continue;
        size_t row_bytes = (x1 - x0) * 4;
        for (size_t y = y0; y < y1; y++) {
            memcpy(base + y * stride + x0 * 4, pixels + y * src_stride + x0 * 4, row_bytes);
        }
    }
    CVPixelBufferUnlockBaseAddress(buffer, 0);
    if (dirty_count > SIZE_MAX / sizeof(StRect)) return 0;
    free(frame->dirty);
    frame->dirty = NULL;
    frame->dirty_count = 0;
    if (dirty_count > 0) {
        frame->dirty = malloc(dirty_count * sizeof(StRect));
        if (!frame->dirty) return 0;
        memcpy(frame->dirty, dirty_rects, dirty_count * sizeof(StRect));
        frame->dirty_count = dirty_count;
    }
    return 1;
}

StHandle st_frame_resize_bgra(StHandle handle, uint32_t width, uint32_t height) {
    if (!handle || width == 0 || height == 0) return 0;
    StFrame *frame = frame_from_handle(handle);
    CVPixelBufferRef source = frame->buffer;
    if (!source || frame_format(source) != ST_FORMAT_BGRA) return 0;
    size_t src_w = CVPixelBufferGetWidth(source);
    size_t src_h = CVPixelBufferGetHeight(source);
    if (src_w == width && src_h == height) {
        st_frame_retain(handle);
        return handle;
    }
    NSDictionary *attributes = @{
        (__bridge NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA),
        (__bridge NSString *)kCVPixelBufferWidthKey: @(width),
        (__bridge NSString *)kCVPixelBufferHeightKey: @(height),
        (__bridge NSString *)kCVPixelBufferIOSurfacePropertiesKey: @{},
        (__bridge NSString *)kCVPixelBufferMetalCompatibilityKey: @YES,
    };
    CVPixelBufferRef output = NULL;
    CVReturn status = CVPixelBufferCreate(kCFAllocatorDefault, width, height,
                                          kCVPixelFormatType_32BGRA,
                                          (__bridge CFDictionaryRef)attributes, &output);
    if (status != kCVReturnSuccess || !output) {
        st_mac_log("frame_resize_bgra: could not create %ux%u frame (%d)", width, height, (int)status);
        return 0;
    }
    if (CVPixelBufferLockBaseAddress(source, kCVPixelBufferLock_ReadOnly) != kCVReturnSuccess) {
        CVPixelBufferRelease(output);
        return 0;
    }
    if (CVPixelBufferLockBaseAddress(output, 0) != kCVReturnSuccess) {
        CVPixelBufferUnlockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
        CVPixelBufferRelease(output);
        return 0;
    }
    vImage_Buffer src = {
        CVPixelBufferGetBaseAddress(source),
        CVPixelBufferGetHeight(source),
        CVPixelBufferGetWidth(source),
        CVPixelBufferGetBytesPerRow(source),
    };
    vImage_Buffer dst = {
        CVPixelBufferGetBaseAddress(output),
        height,
        width,
        CVPixelBufferGetBytesPerRow(output),
    };
    vImage_Error scale = vImageScale_ARGB8888(&src, &dst, NULL, kvImageNoFlags);
    CVPixelBufferUnlockBaseAddress(output, 0);
    CVPixelBufferUnlockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
    if (scale != kvImageNoError) {
        st_mac_log("frame_resize_bgra: vImageScale failed (%ld)", (long)scale);
        CVPixelBufferRelease(output);
        return 0;
    }
    StHandle resized = st_mac_frame_new(output, NULL, 0);
    CVPixelBufferRelease(output);
    return resized;
}

int32_t st_frame_surface(StHandle handle) {
    if (!handle) return 0;
    StFrame *frame = frame_from_handle(handle);
    if (!frame->buffer) return 0;
    return CVPixelBufferGetIOSurface(frame->buffer) != NULL ? 1 : 0;
}

int32_t st_frame_info(StHandle handle, StFrameInfo *out) {
    if (!handle || !out) {
        st_mac_log("frame_info: invalid arguments");
        return 0;
    }
    StFrame *frame = frame_from_handle(handle);
    if (!frame->buffer) {
        st_mac_log("frame_info: frame has no pixel buffer");
        return 0;
    }
    int format = frame_format(frame->buffer);
    if (!format) return 0;
    size_t width = CVPixelBufferGetWidth(frame->buffer);
    size_t height = CVPixelBufferGetHeight(frame->buffer);
    if (width > UINT32_MAX || height > UINT32_MAX || frame->dirty_count > UINT32_MAX) {
        st_mac_log("frame_info: frame dimensions are too large");
        return 0;
    }
    out->width = (uint32_t)width;
    out->height = (uint32_t)height;
    out->format = (uint32_t)format;
    out->dirty_count = (uint32_t)frame->dirty_count;
    return 1;
}

size_t st_frame_dirty(StHandle handle, StRect *out, size_t cap) {
    if (!handle) {
        st_mac_log("frame_dirty: null frame");
        return 0;
    }
    if (!out && cap > 0) {
        st_mac_log("frame_dirty: null output with capacity %zu", cap);
        return 0;
    }
    StFrame *frame = frame_from_handle(handle);
    if (out && cap > 0 && frame->dirty_count > 0) {
        size_t copy = frame->dirty_count < cap ? frame->dirty_count : cap;
        memcpy(out, frame->dirty, copy * sizeof(StRect));
    }
    return frame->dirty_count;
}

static int32_t frame_lock_read(CVPixelBufferRef buffer) {
    CVReturn status = CVPixelBufferLockBaseAddress(buffer, kCVPixelBufferLock_ReadOnly);
    if (status != kCVReturnSuccess) {
        st_mac_log("frame: CVPixelBufferLockBaseAddress failed (%d)", (int)status);
        return 0;
    }
    return 1;
}

int32_t st_frame_read(StHandle handle, uint32_t plane, const StPixelRect *rect, uint8_t *out, size_t cap) {
    if (!handle || !rect) {
        st_mac_log("frame_read: invalid arguments");
        return 0;
    }
    StFrame *frame = frame_from_handle(handle);
    CVPixelBufferRef buffer = frame->buffer;
    if (!buffer) {
        st_mac_log("frame_read: frame has no pixel buffer");
        return 0;
    }
    int format = frame_format(buffer);
    if (!format) return 0;

    size_t plane_width = 0;
    size_t plane_height = 0;
    size_t bytes_per_pixel = 0;
    BOOL planar = NO;
    if (format == ST_FORMAT_BGRA) {
        if (plane != 0) {
            st_mac_log("frame_read: BGRA frame has no plane %u", plane);
            return 0;
        }
        plane_width = CVPixelBufferGetWidth(buffer);
        plane_height = CVPixelBufferGetHeight(buffer);
        bytes_per_pixel = 4;
    } else {
        planar = YES;
        if (plane == 0) {
            bytes_per_pixel = 1;
        } else if (plane == 1) {
            bytes_per_pixel = 2;
        } else {
            st_mac_log("frame_read: NV12 frame has no plane %u", plane);
            return 0;
        }
        plane_width = CVPixelBufferGetWidthOfPlane(buffer, plane);
        plane_height = CVPixelBufferGetHeightOfPlane(buffer, plane);
    }
    uint64_t x_end = (uint64_t)rect->x + rect->width;
    uint64_t y_end = (uint64_t)rect->y + rect->height;
    if (x_end > plane_width || y_end > plane_height) {
        st_mac_log("frame_read: rect %u,%u %ux%u exceeds plane %u bounds %zux%zu",
                   rect->x, rect->y, rect->width, rect->height, plane, plane_width, plane_height);
        return 0;
    }
    uint64_t row_bytes = (uint64_t)rect->width * bytes_per_pixel;
    uint64_t total = row_bytes * rect->height;
    if (total > SIZE_MAX) {
        st_mac_log("frame_read: rect is too large");
        return 0;
    }
    if (total > 0 && !out) {
        st_mac_log("frame_read: null output for %llu bytes", (unsigned long long)total);
        return 0;
    }
    if (total > cap) {
        st_mac_log("frame_read: capacity %zu is less than %llu", cap, (unsigned long long)total);
        return 0;
    }
    if (total == 0) return 1;
    if (!frame_lock_read(buffer)) return 0;
    const uint8_t *base = planar ? CVPixelBufferGetBaseAddressOfPlane(buffer, plane)
                                 : CVPixelBufferGetBaseAddress(buffer);
    size_t stride = planar ? CVPixelBufferGetBytesPerRowOfPlane(buffer, plane)
                           : CVPixelBufferGetBytesPerRow(buffer);
    if (!base) {
        CVPixelBufferUnlockBaseAddress(buffer, kCVPixelBufferLock_ReadOnly);
        st_mac_log("frame_read: plane %u has no base address", plane);
        return 0;
    }
    for (uint32_t row = 0; row < rect->height; row++) {
        memcpy(out + (size_t)row * (size_t)row_bytes,
               base + ((size_t)rect->y + row) * stride + (size_t)rect->x * bytes_per_pixel,
               (size_t)row_bytes);
    }
    CVPixelBufferUnlockBaseAddress(buffer, kCVPixelBufferLock_ReadOnly);
    return 1;
}

int32_t st_frame_sample(StHandle handle, const uint32_t *xs, size_t x_count, const uint32_t *ys, size_t y_count,
                        uint8_t *out, size_t cap) {
    if (!handle) {
        st_mac_log("frame_sample: null frame");
        return 0;
    }
    if ((x_count > 0 && !xs) || (y_count > 0 && !ys)) {
        st_mac_log("frame_sample: null coordinate array");
        return 0;
    }
    StFrame *frame = frame_from_handle(handle);
    CVPixelBufferRef buffer = frame->buffer;
    if (!buffer) {
        st_mac_log("frame_sample: frame has no pixel buffer");
        return 0;
    }
    int format = frame_format(buffer);
    if (!format) return 0;

    size_t bytes_per_pixel = 0;
    size_t width = 0;
    size_t height = 0;
    BOOL planar = NO;
    if (format == ST_FORMAT_BGRA) {
        bytes_per_pixel = 4;
        width = CVPixelBufferGetWidth(buffer);
        height = CVPixelBufferGetHeight(buffer);
    } else {
        planar = YES;
        bytes_per_pixel = 1;
        width = CVPixelBufferGetWidthOfPlane(buffer, 0);
        height = CVPixelBufferGetHeightOfPlane(buffer, 0);
    }
    if (x_count > 0 && y_count > SIZE_MAX / x_count) {
        st_mac_log("frame_sample: sample counts are too large");
        return 0;
    }
    uint64_t points = (uint64_t)x_count * y_count;
    if (points > SIZE_MAX / bytes_per_pixel) {
        st_mac_log("frame_sample: sample count is too large");
        return 0;
    }
    size_t total = (size_t)points * bytes_per_pixel;
    if (total > cap) {
        st_mac_log("frame_sample: capacity %zu is less than %zu", cap, total);
        return 0;
    }
    if (total > 0 && !out) {
        st_mac_log("frame_sample: null output for %zu bytes", total);
        return 0;
    }
    for (size_t i = 0; i < x_count; i++) {
        if ((uint64_t)xs[i] >= width) {
            st_mac_log("frame_sample: x %u is outside width %zu", xs[i], width);
            return 0;
        }
    }
    for (size_t j = 0; j < y_count; j++) {
        if ((uint64_t)ys[j] >= height) {
            st_mac_log("frame_sample: y %u is outside height %zu", ys[j], height);
            return 0;
        }
    }
    if (total == 0) return 1;
    if (!frame_lock_read(buffer)) return 0;
    const uint8_t *base = planar ? CVPixelBufferGetBaseAddressOfPlane(buffer, 0)
                                 : CVPixelBufferGetBaseAddress(buffer);
    size_t stride = planar ? CVPixelBufferGetBytesPerRowOfPlane(buffer, 0)
                           : CVPixelBufferGetBytesPerRow(buffer);
    if (!base) {
        CVPixelBufferUnlockBaseAddress(buffer, kCVPixelBufferLock_ReadOnly);
        st_mac_log("frame_sample: plane 0 has no base address");
        return 0;
    }
    if (bytes_per_pixel == 1) {
        for (size_t j = 0; j < y_count; j++) {
            const uint8_t *row = base + (size_t)ys[j] * stride;
            uint8_t *dst = out + j * x_count;
            for (size_t i = 0; i < x_count; i++) {
                dst[i] = row[xs[i]];
            }
        }
    } else if (bytes_per_pixel == 4) {
        for (size_t j = 0; j < y_count; j++) {
            const uint8_t *row = base + (size_t)ys[j] * stride;
            uint32_t *dst = (uint32_t *)(out + j * x_count * 4u);
            for (size_t i = 0; i < x_count; i++) {
                uint32_t value;
                memcpy(&value, row + (size_t)xs[i] * 4u, 4u);
                dst[i] = value;
            }
        }
    } else {
        uint8_t *dst = out;
        for (size_t j = 0; j < y_count; j++) {
            const uint8_t *row = base + (size_t)ys[j] * stride;
            for (size_t i = 0; i < x_count; i++) {
                memcpy(dst, row + (size_t)xs[i] * bytes_per_pixel, bytes_per_pixel);
                dst += bytes_per_pixel;
            }
        }
    }
    CVPixelBufferUnlockBaseAddress(buffer, kCVPixelBufferLock_ReadOnly);
    return 1;
}

int32_t st_frame_rect_equal(StHandle a, StHandle b, const StPixelRect *rect) {
    if (!a || !b || !rect) {
        st_mac_log("frame_rect_equal: invalid arguments");
        return 0;
    }
    StFrame *frame_a = frame_from_handle(a);
    StFrame *frame_b = frame_from_handle(b);
    CVPixelBufferRef buffer_a = frame_a->buffer;
    CVPixelBufferRef buffer_b = frame_b->buffer;
    if (!buffer_a || !buffer_b) {
        st_mac_log("frame_rect_equal: frame has no pixel buffer");
        return 0;
    }
    int format_a = frame_format(buffer_a);
    int format_b = frame_format(buffer_b);
    if (!format_a || !format_b) return 0;
    if (format_a != format_b) return 0;
    if (CVPixelBufferGetWidth(buffer_a) != CVPixelBufferGetWidth(buffer_b) ||
        CVPixelBufferGetHeight(buffer_a) != CVPixelBufferGetHeight(buffer_b)) {
        return 0;
    }
    size_t width = CVPixelBufferGetWidth(buffer_a);
    size_t height = CVPixelBufferGetHeight(buffer_a);
    uint64_t x_end = (uint64_t)rect->x + rect->width;
    uint64_t y_end = (uint64_t)rect->y + rect->height;
    if (x_end > width || y_end > height) {
        st_mac_log("frame_rect_equal: rect %u,%u %ux%u exceeds frame %zux%zu",
                   rect->x, rect->y, rect->width, rect->height, width, height);
        return 0;
    }
    uint32_t cx = 0, cy = 0, cw = 0, ch = 0;
    if (format_a == ST_FORMAT_NV12) {
        uint64_t cx_end = ((uint64_t)rect->x + rect->width + 1) / 2;
        uint64_t cy_end = ((uint64_t)rect->y + rect->height + 1) / 2;
        cx = rect->x / 2;
        cy = rect->y / 2;
        cw = (uint32_t)(cx_end - cx);
        ch = (uint32_t)(cy_end - cy);
        size_t chroma_width = CVPixelBufferGetWidthOfPlane(buffer_a, 1);
        size_t chroma_height = CVPixelBufferGetHeightOfPlane(buffer_a, 1);
        if ((uint64_t)cx + cw > chroma_width || (uint64_t)cy + ch > chroma_height) {
            st_mac_log("frame_rect_equal: chroma rect exceeds plane %zux%zu", chroma_width, chroma_height);
            return 0;
        }
    }
    if (a == b) return 1;

    if (!frame_lock_read(buffer_a)) return 0;
    if (!frame_lock_read(buffer_b)) {
        CVPixelBufferUnlockBaseAddress(buffer_a, kCVPixelBufferLock_ReadOnly);
        return 0;
    }
    int equal = 1;
    if (format_a == ST_FORMAT_BGRA) {
        const uint8_t *base_a = CVPixelBufferGetBaseAddress(buffer_a);
        const uint8_t *base_b = CVPixelBufferGetBaseAddress(buffer_b);
        size_t stride_a = CVPixelBufferGetBytesPerRow(buffer_a);
        size_t stride_b = CVPixelBufferGetBytesPerRow(buffer_b);
        if (!base_a || !base_b) {
            equal = 0;
            st_mac_log("frame_rect_equal: BGRA frame has no base address");
        } else {
            size_t row_bytes = (size_t)rect->width * 4;
            for (uint32_t row = 0; row < rect->height && equal; row++) {
                const uint8_t *row_a = base_a + ((size_t)rect->y + row) * stride_a + (size_t)rect->x * 4;
                const uint8_t *row_b = base_b + ((size_t)rect->y + row) * stride_b + (size_t)rect->x * 4;
                if (memcmp(row_a, row_b, row_bytes) != 0) equal = 0;
            }
        }
    } else {
        for (uint32_t plane = 0; plane < 2 && equal; plane++) {
            const uint8_t *base_a = CVPixelBufferGetBaseAddressOfPlane(buffer_a, plane);
            const uint8_t *base_b = CVPixelBufferGetBaseAddressOfPlane(buffer_b, plane);
            size_t stride_a = CVPixelBufferGetBytesPerRowOfPlane(buffer_a, plane);
            size_t stride_b = CVPixelBufferGetBytesPerRowOfPlane(buffer_b, plane);
            if (!base_a || !base_b) {
                equal = 0;
                st_mac_log("frame_rect_equal: NV12 plane %u has no base address", plane);
                break;
            }
            uint32_t px = plane == 0 ? rect->x : cx;
            uint32_t py = plane == 0 ? rect->y : cy;
            uint32_t pw = plane == 0 ? rect->width : cw;
            uint32_t ph = plane == 0 ? rect->height : ch;
            size_t bytes_per_pixel = plane == 0 ? 1 : 2;
            size_t row_bytes = (size_t)pw * bytes_per_pixel;
            for (uint32_t row = 0; row < ph && equal; row++) {
                const uint8_t *row_a = base_a + ((size_t)py + row) * stride_a + (size_t)px * bytes_per_pixel;
                const uint8_t *row_b = base_b + ((size_t)py + row) * stride_b + (size_t)px * bytes_per_pixel;
                if (memcmp(row_a, row_b, row_bytes) != 0) equal = 0;
            }
        }
    }
    CVPixelBufferUnlockBaseAddress(buffer_b, kCVPixelBufferLock_ReadOnly);
    CVPixelBufferUnlockBaseAddress(buffer_a, kCVPixelBufferLock_ReadOnly);
    return equal;
}

static int frame_rect_equal_locked(CVPixelBufferRef buffer_a, CVPixelBufferRef buffer_b,
                                   int format_a, const StPixelRect *rect) {
    int equal = 1;
    if (format_a == ST_FORMAT_BGRA) {
        const uint8_t *base_a = CVPixelBufferGetBaseAddress(buffer_a);
        const uint8_t *base_b = CVPixelBufferGetBaseAddress(buffer_b);
        size_t stride_a = CVPixelBufferGetBytesPerRow(buffer_a);
        size_t stride_b = CVPixelBufferGetBytesPerRow(buffer_b);
        if (!base_a || !base_b) return -1;
        size_t row_bytes = (size_t)rect->width * 4;
        for (uint32_t row = 0; row < rect->height && equal; row++) {
            const uint8_t *row_a = base_a + ((size_t)rect->y + row) * stride_a + (size_t)rect->x * 4;
            const uint8_t *row_b = base_b + ((size_t)rect->y + row) * stride_b + (size_t)rect->x * 4;
            if (memcmp(row_a, row_b, row_bytes) != 0) equal = 0;
        }
        return equal;
    }
    uint64_t cx_end = ((uint64_t)rect->x + rect->width + 1) / 2;
    uint64_t cy_end = ((uint64_t)rect->y + rect->height + 1) / 2;
    uint32_t cx = rect->x / 2;
    uint32_t cy = rect->y / 2;
    uint32_t cw = (uint32_t)(cx_end - cx);
    uint32_t ch = (uint32_t)(cy_end - cy);
    for (uint32_t plane = 0; plane < 2 && equal; plane++) {
        const uint8_t *base_a = CVPixelBufferGetBaseAddressOfPlane(buffer_a, plane);
        const uint8_t *base_b = CVPixelBufferGetBaseAddressOfPlane(buffer_b, plane);
        size_t stride_a = CVPixelBufferGetBytesPerRowOfPlane(buffer_a, plane);
        size_t stride_b = CVPixelBufferGetBytesPerRowOfPlane(buffer_b, plane);
        if (!base_a || !base_b) return -1;
        uint32_t px = plane == 0 ? rect->x : cx;
        uint32_t py = plane == 0 ? rect->y : cy;
        uint32_t pw = plane == 0 ? rect->width : cw;
        uint32_t ph = plane == 0 ? rect->height : ch;
        size_t bytes_per_pixel = plane == 0 ? 1 : 2;
        size_t row_bytes = (size_t)pw * bytes_per_pixel;
        for (uint32_t row = 0; row < ph && equal; row++) {
            const uint8_t *row_a = base_a + ((size_t)py + row) * stride_a + (size_t)px * bytes_per_pixel;
            const uint8_t *row_b = base_b + ((size_t)py + row) * stride_b + (size_t)px * bytes_per_pixel;
            if (memcmp(row_a, row_b, row_bytes) != 0) equal = 0;
        }
    }
    return equal;
}

int64_t st_frame_rects_differ(StHandle a, StHandle b, const StPixelRect *rects, size_t count) {
    if (!a || !b || (count > 0 && !rects) || count > 63) {
        st_mac_log("frame_rects_differ: invalid arguments");
        return -1;
    }
    if (count == 0) return 0;
    if (a == b) return 0;
    StFrame *frame_a = frame_from_handle(a);
    StFrame *frame_b = frame_from_handle(b);
    CVPixelBufferRef buffer_a = frame_a->buffer;
    CVPixelBufferRef buffer_b = frame_b->buffer;
    if (!buffer_a || !buffer_b) {
        st_mac_log("frame_rects_differ: frame has no pixel buffer");
        return -1;
    }
    int format_a = frame_format(buffer_a);
    int format_b = frame_format(buffer_b);
    if (!format_a || !format_b || format_a != format_b) return -1;
    size_t width = CVPixelBufferGetWidth(buffer_a);
    size_t height = CVPixelBufferGetHeight(buffer_a);
    if (CVPixelBufferGetWidth(buffer_b) != width || CVPixelBufferGetHeight(buffer_b) != height) return -1;
    size_t chroma_width = 0, chroma_height = 0;
    if (format_a == ST_FORMAT_NV12) {
        chroma_width = CVPixelBufferGetWidthOfPlane(buffer_a, 1);
        chroma_height = CVPixelBufferGetHeightOfPlane(buffer_a, 1);
    }
    for (size_t index = 0; index < count; index++) {
        const StPixelRect *rect = &rects[index];
        uint64_t x_end = (uint64_t)rect->x + rect->width;
        uint64_t y_end = (uint64_t)rect->y + rect->height;
        if (rect->width == 0 || rect->height == 0 || x_end > width || y_end > height) {
            st_mac_log("frame_rects_differ: rect %zu outside %zux%zu", index, width, height);
            return -1;
        }
        if (format_a == ST_FORMAT_NV12) {
            uint64_t cx_end = ((uint64_t)rect->x + rect->width + 1) / 2;
            uint64_t cy_end = ((uint64_t)rect->y + rect->height + 1) / 2;
            uint32_t cx = rect->x / 2;
            uint32_t cy = rect->y / 2;
            if ((uint64_t)cx + (cx_end - cx) > chroma_width || (uint64_t)cy + (cy_end - cy) > chroma_height) {
                st_mac_log("frame_rects_differ: chroma rect %zu exceeds plane", index);
                return -1;
            }
        }
    }
    if (!frame_lock_read(buffer_a)) return -1;
    if (!frame_lock_read(buffer_b)) {
        CVPixelBufferUnlockBaseAddress(buffer_a, kCVPixelBufferLock_ReadOnly);
        return -1;
    }
    int64_t bits = 0;
    uint64_t total_pixels = 0;
    for (size_t index = 0; index < count; index++) {
        total_pixels += (uint64_t)rects[index].width * rects[index].height;
    }
    if (count > 1 && total_pixels >= 262144) {
        int results[63] = {0};
        int *result_ptr = results;
        dispatch_apply(count, dispatch_get_global_queue(QOS_CLASS_USER_INTERACTIVE, 0), ^(size_t index) {
            int equal = frame_rect_equal_locked(buffer_a, buffer_b, format_a, &rects[index]);
            result_ptr[index] = equal < 0 ? -1 : (equal == 0 ? 1 : 0);
        });
        for (size_t index = 0; index < count; index++) {
            if (results[index] < 0) {
                CVPixelBufferUnlockBaseAddress(buffer_b, kCVPixelBufferLock_ReadOnly);
                CVPixelBufferUnlockBaseAddress(buffer_a, kCVPixelBufferLock_ReadOnly);
                return -1;
            }
            if (results[index] > 0) bits |= (int64_t)1 << index;
        }
    } else {
        for (size_t index = 0; index < count; index++) {
            int equal = frame_rect_equal_locked(buffer_a, buffer_b, format_a, &rects[index]);
            if (equal < 0) {
                CVPixelBufferUnlockBaseAddress(buffer_b, kCVPixelBufferLock_ReadOnly);
                CVPixelBufferUnlockBaseAddress(buffer_a, kCVPixelBufferLock_ReadOnly);
                return -1;
            }
            if (equal == 0) bits |= (int64_t)1 << index;
        }
    }
    CVPixelBufferUnlockBaseAddress(buffer_b, kCVPixelBufferLock_ReadOnly);
    CVPixelBufferUnlockBaseAddress(buffer_a, kCVPixelBufferLock_ReadOnly);
    return bits;
}
