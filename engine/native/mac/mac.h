#pragma once
#include "../platform.h"

#include <CoreGraphics/CoreGraphics.h>
#include <CoreVideo/CoreVideo.h>
#include <stdatomic.h>

#ifdef __cplusplus
extern "C" {
#endif

// Shared between the macOS bindings. A frame owns a reference to its pixel buffer.
typedef struct StFrame {
    _Atomic uint32_t refs;
    CVPixelBufferRef buffer;
    size_t dirty_count;
    StRect *dirty;
} StFrame;

// The pixel buffer behind a frame, without retaining it. NULL for a null handle.
CVPixelBufferRef st_mac_pixel_buffer(StHandle frame);

// Wraps a pixel buffer in a new frame and retains the buffer. The dirty rects are copied.
StHandle st_mac_frame_new(CVPixelBufferRef buffer, const StRect *dirty, size_t count);

// The CGDirectDisplayID behind a display handle, or 0.
CGDirectDisplayID st_mac_display_id(StHandle display);

// One line to st_log, formatted like printf.
void st_mac_log(const char *format, ...) __attribute__((format(printf, 1, 2)));

#ifdef __cplusplus
}
#endif
