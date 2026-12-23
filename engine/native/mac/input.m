#include "../platform.h"
#include "st_internal.h"

#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>

#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdlib.h>

static _Atomic int untrusted_logged;

static int require_accessibility(void) {
    if (AXIsProcessTrusted()) return 1;
    if (!atomic_exchange(&untrusted_logged, 1)) {
        st_logf("st_input: accessibility permission not granted; tablet input is dropped");
    }
    return 0;
}

static void on_main(dispatch_block_t block) {
    if (pthread_main_np()) block();
    else dispatch_sync(dispatch_get_main_queue(), block);
}

static uint32_t input_role_stream_enter(void) {
    uint32_t previous = st_mac_thread_role_current();
    st_thread_role(ST_THREAD_ROLE_STREAM);
    return previous;
}

static void input_role_leave(uint32_t previous) {
    st_thread_role(previous);
}

int32_t st_input_mouse(uint32_t action, double x, double y) {
    uint32_t previous_role = input_role_stream_enter();
    CGEventType type;
    CGMouseButton button;
    switch (action) {
        case ST_MOUSE_MOVE:       type = kCGEventMouseMoved;    button = kCGMouseButtonLeft;  break;
        case ST_MOUSE_DRAG:       type = kCGEventLeftMouseDragged; button = kCGMouseButtonLeft; break;
        case ST_MOUSE_LEFT_DOWN:  type = kCGEventLeftMouseDown; button = kCGMouseButtonLeft;  break;
        case ST_MOUSE_LEFT_UP:    type = kCGEventLeftMouseUp;   button = kCGMouseButtonLeft;  break;
        case ST_MOUSE_RIGHT_DOWN: type = kCGEventRightMouseDown; button = kCGMouseButtonRight; break;
        case ST_MOUSE_RIGHT_UP:   type = kCGEventRightMouseUp;  button = kCGMouseButtonRight; break;
        default:
            st_logf("st_input_mouse: unknown action %u", action);
            input_role_leave(previous_role);
            return 0;
    }
    if (!isfinite(x) || !isfinite(y)) {
        st_logf("st_input_mouse: non-finite position");
        input_role_leave(previous_role);
        return 0;
    }
    if (!require_accessibility()) { input_role_leave(previous_role); return 0; }

    CGEventRef event = CGEventCreateMouseEvent(NULL, type, CGPointMake(x, y), button);
    if (!event) {
        st_logf("st_input_mouse: CGEventCreateMouseEvent failed");
        input_role_leave(previous_role);
        return 0;
    }
    CGEventPost(kCGHIDEventTap, event);
    CFRelease(event);
    input_role_leave(previous_role);
    return 1;
}

int32_t st_input_scroll(int32_t dx, int32_t dy, uint32_t at_point, double x, double y) {
    uint32_t previous_role = input_role_stream_enter();
    if (at_point && (!isfinite(x) || !isfinite(y))) {
        st_logf("st_input_scroll: non-finite position");
        input_role_leave(previous_role);
        return 0;
    }
    if (!require_accessibility()) { input_role_leave(previous_role); return 0; }

    CGEventRef event = CGEventCreateScrollWheelEvent(NULL, kCGScrollEventUnitPixel, 2, (int32_t)dy, (int32_t)dx);
    if (!event) {
        st_logf("st_input_scroll: CGEventCreateScrollWheelEvent failed");
        input_role_leave(previous_role);
        return 0;
    }
    // Trackpad-style pixel scrolling: apps apply smooth scrolling and their own momentum rules.
    CGEventSetIntegerValueField(event, kCGScrollWheelEventIsContinuous, 1);
    if (at_point) CGEventSetLocation(event, CGPointMake(x, y));
    CGEventPost(kCGHIDEventTap, event);
    CFRelease(event);
    input_role_leave(previous_role);
    return 1;
}

int32_t st_cursor_position(double *x, double *y) {
    if (!x || !y) {
        st_logf("st_cursor_position: null output");
        return 0;
    }
    CGEventRef event = CGEventCreate(NULL);
    if (!event) {
        st_logf("st_cursor_position: CGEventCreate failed");
        return 0;
    }
    CGPoint point = CGEventGetLocation(event);
    CFRelease(event);
    *x = point.x;
    *y = point.y;
    return 1;
}

size_t st_cursor_shape(double scale, StCursorShape *info, uint8_t *rgba, size_t cap) {
    if (!info) {
        st_logf("st_cursor_shape: null info");
        return 0;
    }
    if (!isfinite(scale) || scale <= 0) {
        st_logf("st_cursor_shape: invalid scale");
        return 0;
    }

    __block size_t length = 0;
    __block StCursorShape shape = {0, 0, 0, 0};
    __block uint8_t *rendered = NULL;
    __block int failed = 0;

    on_main(^{
        @autoreleasepool {
            // nil means the system cursor is hidden.
            NSCursor *cursor = [NSCursor currentSystemCursor];
            if (!cursor) return;
            NSImage *image = cursor.image;
            if (!image) {
                failed = 1;
                return;
            }
            NSSize size = image.size;
            if (!(size.width > 0) || !(size.height > 0)) {
                failed = 1;
                return;
            }

            double w = round(size.width * scale);
            double h = round(size.height * scale);
            if (!isfinite(w) || !isfinite(h) || w <= 0 || h <= 0 ||
                w > (double)UINT32_MAX || h > (double)UINT32_MAX) {
                failed = 1;
                return;
            }
            size_t width = (size_t)w;
            size_t height = (size_t)h;
            if (height > SIZE_MAX / 4 / width) {
                failed = 1;
                return;
            }
            size_t bytes = width * height * 4;

            NSPoint hot = cursor.hotSpot;
            double hx = round(hot.x * scale);
            double hy = round(hot.y * scale);
            if (!isfinite(hx)) hx = 0;
            if (!isfinite(hy)) hy = 0;
            if (hx < 0) hx = 0;
            if (hx > (double)UINT32_MAX) hx = (double)UINT32_MAX;
            if (hy < 0) hy = 0;
            if (hy > (double)UINT32_MAX) hy = (double)UINT32_MAX;

            shape = (StCursorShape){(uint32_t)width, (uint32_t)height, (uint32_t)hx, (uint32_t)hy};
            length = bytes;
            if (!rgba || cap < bytes) return;

            CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
            if (!space) {
                failed = 1;
                return;
            }
            CGContextRef context = CGBitmapContextCreate(NULL, width, height, 8, width * 4, space,
                                                         (CGBitmapInfo)kCGImageAlphaPremultipliedLast);
            CGColorSpaceRelease(space);
            if (!context) {
                failed = 1;
                return;
            }
            NSGraphicsContext *graphics = [NSGraphicsContext graphicsContextWithCGContext:context flipped:NO];
            if (!graphics) {
                CGContextRelease(context);
                failed = 1;
                return;
            }
            [NSGraphicsContext saveGraphicsState];
            [NSGraphicsContext setCurrentContext:graphics];
            [image drawInRect:NSMakeRect(0, 0, (CGFloat)width, (CGFloat)height)];
            [NSGraphicsContext restoreGraphicsState];
            CGContextFlush(context);

            const void *pixels = CGBitmapContextGetData(context);
            if (!pixels) {
                CGContextRelease(context);
                failed = 1;
                return;
            }
            rendered = malloc(bytes);
            if (!rendered) {
                CGContextRelease(context);
                failed = 1;
                return;
            }
            memcpy(rendered, pixels, bytes);
            CGContextRelease(context);
        }
    });

    if (failed) {
        st_logf("st_cursor_shape: could not render the system cursor");
        return 0;
    }
    if (length == 0) return 0;
    *info = shape;
    if (rendered) {
        memcpy(rgba, rendered, length);
        free(rendered);
    }
    return length;
}
