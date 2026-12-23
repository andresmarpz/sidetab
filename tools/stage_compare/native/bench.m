#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreVideo/CoreVideo.h>
#import <VideoToolbox/VideoToolbox.h>
#import <AppKit/AppKit.h>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <objc/runtime.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#include "../../../engine/native/mac/mac.h"

int32_t sc_main_display_bounds(double *x, double *y, double *w, double *h) {
    if (!x || !y || !w || !h) return 0;
    CGRect bounds = CGDisplayBounds(CGMainDisplayID());
    *x = bounds.origin.x;
    *y = bounds.origin.y;
    *w = bounds.size.width;
    *h = bounds.size.height;
    return 1;
}

uint32_t sc_thread_qos(void) {
    qos_class_t qos = QOS_CLASS_UNSPECIFIED;
    int relpri = 0;
    if (pthread_get_qos_class_np(pthread_self(), &qos, &relpri) != 0) return 0;
    return (uint32_t)qos;
}

StHandle sc_frame_nv12(const uint8_t *y, size_t y_len, const uint8_t *uv, size_t uv_len,
                       uint32_t width, uint32_t height) {
    if (!y || !uv || width == 0 || height == 0 || (width & 1) || (height & 1)) return 0;
    size_t need_y = (size_t)width * (size_t)height;
    size_t need_uv = (size_t)width * (size_t)(height / 2);
    if (y_len < need_y || uv_len < need_uv) return 0;
    NSDictionary *attributes = @{
        (__bridge NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange),
        (__bridge NSString *)kCVPixelBufferWidthKey: @(width),
        (__bridge NSString *)kCVPixelBufferHeightKey: @(height),
        (__bridge NSString *)kCVPixelBufferIOSurfacePropertiesKey: @{},
    };
    CVPixelBufferRef buffer = NULL;
    CVReturn status = CVPixelBufferCreate(kCFAllocatorDefault, width, height,
                                          kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
                                          (__bridge CFDictionaryRef)attributes, &buffer);
    if (status != kCVReturnSuccess || !buffer) return 0;
    if (CVPixelBufferLockBaseAddress(buffer, 0) != kCVReturnSuccess) {
        CVPixelBufferRelease(buffer);
        return 0;
    }
    uint8_t *ybase = (uint8_t *)CVPixelBufferGetBaseAddressOfPlane(buffer, 0);
    uint8_t *uvbase = (uint8_t *)CVPixelBufferGetBaseAddressOfPlane(buffer, 1);
    size_t ystride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 0);
    size_t uvstride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 1);
    for (uint32_t row = 0; row < height; row++) {
        memcpy(ybase + (size_t)row * ystride, y + (size_t)row * width, width);
    }
    for (uint32_t row = 0; row < height / 2; row++) {
        memcpy(uvbase + (size_t)row * uvstride, uv + (size_t)row * width, width);
    }
    CVPixelBufferUnlockBaseAddress(buffer, 0);
    StHandle frame = st_mac_frame_new(buffer, NULL, 0);
    CVPixelBufferRelease(buffer);
    return frame;
}

StHandle sc_tcp_connect(uint16_t port) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return 0;
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        return 0;
    }
    return (StHandle)(uintptr_t)fd;
}

static _Atomic int drain_stop = 0;
static int drain_fd = -1;

static void *drain_main(void *arg) {
    (void)arg;
    uint8_t buf[65536];
    while (!atomic_load(&drain_stop)) {
        ssize_t n = recv(drain_fd, buf, sizeof(buf), 0);
        if (n <= 0) break;
    }
    return NULL;
}

void sc_tcp_drain_start(StHandle sock) {
    drain_fd = (int)(uintptr_t)sock;
    atomic_store(&drain_stop, 0);
    pthread_t thread;
    if (pthread_create(&thread, NULL, drain_main, NULL) == 0) {
        pthread_detach(thread);
    }
}

void sc_tcp_drain_stop(void) {
    atomic_store(&drain_stop, 1);
    if (drain_fd >= 0) shutdown(drain_fd, SHUT_RDWR);
}

static void describe_value(CFTypeRef value, char *out, size_t cap) {
    if (!value) { snprintf(out, cap, "null"); return; }
    CFTypeID type = CFGetTypeID(value);
    if (type == CFBooleanGetTypeID()) {
        snprintf(out, cap, "%s", CFBooleanGetValue((CFBooleanRef)value) ? "true" : "false");
        return;
    }
    if (type == CFNumberGetTypeID()) {
        long long v = 0;
        CFNumberGetValue((CFNumberRef)value, kCFNumberLongLongType, &v);
        snprintf(out, cap, "%lld", v);
        return;
    }
    if (type == CFStringGetTypeID()) {
        const char *text = [(__bridge NSString *)value UTF8String];
        snprintf(out, cap, "%s", text ? text : "");
        return;
    }
    NSString *description = [(__bridge id)value description];
    const char *text = description ? description.UTF8String : "";
    snprintf(out, cap, "%s", text ? text : "");
}

size_t sc_vt_encoder_properties(StHandle encoder, char *out, size_t cap) {
    if (!encoder || !out || cap == 0) return 0;
    id object = (__bridge id)(void *)(uintptr_t)encoder;
    Class cls = object_getClass(object);
    Ivar ivar = class_getInstanceVariable(cls, "_session");
    if (!ivar) { snprintf(out, cap, "error=no session ivar\n"); return strlen(out); }
    VTCompressionSessionRef session = *(VTCompressionSessionRef *)((char *)(__bridge void *)object + ivar_getOffset(ivar));
    if (!session) { snprintf(out, cap, "error=no session\n"); return strlen(out); }
    CFStringRef keys[] = {
        kVTCompressionPropertyKey_RealTime,
        kVTCompressionPropertyKey_AllowFrameReordering,
        kVTCompressionPropertyKey_ProfileLevel,
        kVTCompressionPropertyKey_AverageBitRate,
        kVTCompressionPropertyKey_ExpectedFrameRate,
        kVTCompressionPropertyKey_MaxKeyFrameInterval,
        kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration,
        kVTCompressionPropertyKey_MaxAllowedFrameQP,
        kVTCompressionPropertyKey_DataRateLimits,
        kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder,
    };
    size_t used = 0;
    for (size_t i = 0; i < sizeof(keys) / sizeof(keys[0]); i++) {
        CFTypeRef value = NULL;
        OSStatus status = VTSessionCopyProperty(session, keys[i], kCFAllocatorDefault, &value);
        char line[512];
        char name[128];
        if (!CFStringGetCString(keys[i], name, sizeof(name), kCFStringEncodingUTF8)) snprintf(name, sizeof(name), "?");
        if (status == noErr) {
            char text[384];
            describe_value(value, text, sizeof(text));
            snprintf(line, sizeof(line), "%s=%s\n", name, text);
            if (value) CFRelease(value);
        } else {
            snprintf(line, sizeof(line), "%s=<err %d>\n", name, (int)status);
        }
        size_t len = strlen(line);
        if (used + len < cap) {
            memcpy(out + used, line, len);
            used += len;
        }
    }
    out[used] = 0;
    return used;
}

static uint64_t bench_now_ns(void) {
    return (uint64_t)clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
}

typedef struct WakeArgs {
    StHandle queue;
    StHandle done;
    uint32_t count;
    uint64_t *out;
    size_t cap;
} WakeArgs;

static void *wake_consumer(void *arg) {
    WakeArgs *w = (WakeArgs *)arg;
    st_thread_role(1);
    for (uint32_t i = 0; i < w->count && i < w->cap; i++) {
        StEvent ev = {0};
        if (st_queue_wait(w->queue, &ev, 1000000) == 0) break;
        uint64_t t1 = bench_now_ns();
        w->out[i] = t1 >= ev.a ? t1 - ev.a : 0;
        StEvent done = {0};
        done.kind = 1;
        st_queue_post(w->done, &done);
    }
    return NULL;
}

size_t sc_queue_wake_bench(uint32_t count, uint64_t *out, size_t cap) {
    if (!out || count == 0 || cap < count) return 0;
    StHandle q = st_queue_new();
    StHandle done = st_queue_new();
    if (!q || !done) { if (q) st_queue_free(q); if (done) st_queue_free(done); return 0; }
    WakeArgs args = {q, done, count, out, cap};
    pthread_t thread;
    if (pthread_create(&thread, NULL, wake_consumer, &args) != 0) {
        st_queue_free(q); st_queue_free(done); return 0;
    }
    usleep(1000);
    for (uint32_t i = 0; i < count; i++) {
        usleep(200);
        StEvent ev = {0};
        ev.kind = 1;
        ev.a = bench_now_ns();
        st_queue_post(q, &ev);
        StEvent ack = {0};
        if (st_queue_wait(done, &ack, 2000000) == 0) break;
    }
    pthread_join(thread, NULL);
    st_queue_free(q);
    st_queue_free(done);
    return count;
}

size_t sc_queue_timer_bench(uint32_t count, uint32_t interval_ms, uint64_t *out, size_t cap) {
    if (!out || count == 0 || cap < count || interval_ms == 0) return 0;
    StHandle q = st_queue_new();
    if (!q) return 0;
    st_thread_role(1);
    uint64_t interval_ns = (uint64_t)interval_ms * 1000000ULL;
    uint64_t start = bench_now_ns();
    for (uint32_t i = 0; i < count; i++) {
        uint64_t target = start + (uint64_t)(i + 1) * interval_ns;
        uint64_t now = bench_now_ns();
        int64_t remaining_us = now < target ? (int64_t)((target - now) / 1000ULL) : 0;
        StEvent ev = {0};
        if (remaining_us > 0) st_queue_wait(q, &ev, remaining_us);
        uint64_t actual = bench_now_ns();
        out[i] = actual >= target ? actual - target : 0;
    }
    st_thread_role(0);
    st_queue_free(q);
    return count;
}
