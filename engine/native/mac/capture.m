#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#include <math.h>
#include <mach/mach_time.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#include "../platform.h"
#include "mac.h"

@interface StOnceSignal : NSObject
- (void)fire;
- (void)wait:(NSTimeInterval)seconds;
@end

@implementation StOnceSignal {
    NSLock *_lock;
    dispatch_semaphore_t _semaphore;
    BOOL _fired;
}

- (instancetype)init {
    self = [super init];
    if (!self) return nil;
    _lock = [[NSLock alloc] init];
    _semaphore = dispatch_semaphore_create(0);
    if (!_semaphore) return nil;
    return self;
}

- (void)fire {
    [_lock lock];
    if (_fired) {
        [_lock unlock];
        return;
    }
    _fired = YES;
    [_lock unlock];
    dispatch_semaphore_signal(_semaphore);
}

- (void)wait:(NSTimeInterval)seconds {
    dispatch_time_t timeout = dispatch_time(DISPATCH_TIME_NOW, (int64_t)(seconds * (NSTimeInterval)NSEC_PER_SEC));
    dispatch_semaphore_wait(_semaphore, timeout);
}

@end

static BOOL append_dirty_rect(StRect **rects, size_t *count, size_t *cap, CGRect raw) {
    CGRect rect = CGRectStandardize(raw);
    if (CGRectIsNull(rect) || CGRectIsEmpty(rect)) return YES;
    if (!isfinite(rect.origin.x) || !isfinite(rect.origin.y) ||
        !isfinite(rect.size.width) || !isfinite(rect.size.height)) {
        return YES;
    }
    if (*count == *cap) {
        size_t next = *cap == 0 ? 8 : *cap * 2;
        if (next < *cap || next > SIZE_MAX / sizeof(StRect)) return NO;
        StRect *grown = realloc(*rects, next * sizeof(StRect));
        if (!grown) return NO;
        *rects = grown;
        *cap = next;
    }
    (*rects)[*count] = (StRect){.x = rect.origin.x, .y = rect.origin.y,
                                .width = rect.size.width, .height = rect.size.height};
    (*count)++;
    return YES;
}

static BOOL parse_dirty_rects(id value, StRect **out_rects, size_t *out_count, size_t *out_cap) {
    *out_rects = NULL;
    *out_count = 0;
    *out_cap = 0;
    if (!value || ![value isKindOfClass:[NSArray class]]) return YES;
    NSArray *entries = (NSArray *)value;
    for (id entry in entries) {
        if ([entry isKindOfClass:[NSValue class]]) {
            NSValue *boxed = (NSValue *)entry;
            if (strcmp([boxed objCType], @encode(CGRect)) == 0) {
                if (!append_dirty_rect(out_rects, out_count, out_cap, [boxed rectValue])) return NO;
            }
        } else if ([entry isKindOfClass:[NSDictionary class]]) {
            NSDictionary *dictionary = (NSDictionary *)entry;
            id x = dictionary[@"X"];
            id y = dictionary[@"Y"];
            id width = dictionary[@"Width"];
            id height = dictionary[@"Height"];
            if ([x isKindOfClass:[NSNumber class]] && [y isKindOfClass:[NSNumber class]] &&
                [width isKindOfClass:[NSNumber class]] && [height isKindOfClass:[NSNumber class]]) {
                CGRect rect = CGRectMake([x doubleValue], [y doubleValue],
                                         [width doubleValue], [height doubleValue]);
                if (!append_dirty_rect(out_rects, out_count, out_cap, rect)) return NO;
            }
        }
    }
    return YES;
}

static BOOL dirty_contains_point(const StRect *rects, size_t count, CGPoint point) {
    for (size_t i = 0; i < count; i++) {
        CGRect rect = CGRectMake(rects[i].x, rects[i].y, rects[i].width, rects[i].height);
        if (CGRectContainsPoint(rect, point)) return YES;
    }
    return NO;
}

@interface StMacCapture : NSObject <SCStreamOutput, SCStreamDelegate> {
@public
    dispatch_queue_t _queue;
    dispatch_queue_t _sampleQueue;
    StHandle _eventQueue;
    CGDirectDisplayID _displayID;
    uint32_t _width;
    uint32_t _height;
    uint32_t _fps;
    OSType _pixelFormat;
    BOOL _showsCursor;
    SCStream *_stream;
    SCContentFilter *_filter;
    BOOL _stopped;
    BOOL _starting;
    BOOL _startInFlight;
    NSMutableArray<StOnceSignal *> *_stopWaiters;
    CFAbsoluteTime _deadline;
    CGPoint _lastCursorPoint;
    BOOL _hasLastCursorPoint;
    pthread_mutex_t _eventLock;
    _Atomic int _eventsClosed;
    mach_timebase_info_data_t _timebase;
}
- (instancetype)initWithEventQueue:(StHandle)queue
                         displayID:(CGDirectDisplayID)displayID
                            config:(const StCaptureConfig *)config
                       pixelFormat:(OSType)format;
- (void)start;
- (void)stopAndWait;
- (void)closeEvents;
- (void)captureStill:(uint32_t)requestId;
@end

@implementation StMacCapture

- (instancetype)initWithEventQueue:(StHandle)queue
                         displayID:(CGDirectDisplayID)displayID
                            config:(const StCaptureConfig *)config
                       pixelFormat:(OSType)format {
    self = [super init];
    if (!self) return nil;
    _queue = dispatch_queue_create("com.andresmarpz.sidetab.capture",
                                   dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0));
    _sampleQueue = dispatch_queue_create("com.andresmarpz.sidetab.capture.samples",
                                         dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0));
    if (!_queue || !_sampleQueue) return nil;
    _eventQueue = queue;
    _displayID = displayID;
    _width = config->width;
    _height = config->height;
    _fps = config->fps;
    _pixelFormat = format;
    _showsCursor = config->shows_cursor != 0;
    _stopWaiters = [[NSMutableArray alloc] init];
    if (!_stopWaiters) return nil;
    pthread_mutex_init(&_eventLock, NULL);
    atomic_init(&_eventsClosed, 0);
    mach_timebase_info(&_timebase);
    return self;
}

- (void)dealloc {
    pthread_mutex_destroy(&_eventLock);
}

- (void)postEvent:(StEvent)event {
    BOOL posted = NO;
    pthread_mutex_lock(&_eventLock);
    if (!atomic_load(&_eventsClosed)) {
        st_queue_post(_eventQueue, &event);
        posted = YES;
    }
    pthread_mutex_unlock(&_eventLock);
    if (!posted && event.handle) {
        if (event.kind == ST_EVENT_FRAME || event.kind == ST_EVENT_STILL) {
            st_frame_release(event.handle);
        } else {
            st_bytes_free(event.handle);
        }
    }
}

- (void)closeEvents {
    pthread_mutex_lock(&_eventLock);
    atomic_store(&_eventsClosed, 1);
    pthread_mutex_unlock(&_eventLock);
}

- (void)finishStopWaiters {
    NSArray<StOnceSignal *> *waiters = [_stopWaiters copy];
    [_stopWaiters removeAllObjects];
    for (StOnceSignal *signal in waiters) [signal fire];
}

- (void)postFailure:(NSString *)message {
    const char *text = message.UTF8String ?: "capture failed";
    st_mac_log("capture: %s", text);
    NSData *data = [message dataUsingEncoding:NSUTF8StringEncoding];
    StHandle reason = st_bytes_new(data ? (const uint8_t *)data.bytes : (const uint8_t *)"",
                                   data ? data.length : 0);
    if (!reason) {
        st_mac_log("capture: could not allocate failure reason");
        return;
    }
    StEvent event = {.kind = ST_EVENT_CAPTURE_FAILED, .source = 0, .handle = reason};
    [self postEvent:event];
}

- (void)fail:(NSString *)message {
    if (_stopped) return;
    _stopped = YES;
    _stream = nil;
    _filter = nil;
    [self finishStopWaiters];
    [self postFailure:message];
}

- (void)start {
    dispatch_async(_queue, ^{
        if (self->_stopped || self->_starting) return;
        self->_starting = YES;
        self->_deadline = CFAbsoluteTimeGetCurrent() + 3.0;
        [self findDisplay];
    });
}

- (void)findDisplay {
    __weak StMacCapture *weakSelf = self;
    [SCShareableContent getShareableContentExcludingDesktopWindows:NO
                                               onScreenWindowsOnly:YES
                                                 completionHandler:^(SCShareableContent *content, NSError *error) {
        StMacCapture *strongSelf = weakSelf;
        if (!strongSelf) return;
        dispatch_async(strongSelf->_queue, ^{
            if (strongSelf->_stopped) return;
            SCDisplay *found = nil;
            for (SCDisplay *display in content.displays) {
                if (display.displayID == strongSelf->_displayID) {
                    found = display;
                    break;
                }
            }
            if (found) {
                [strongSelf startStreamForDisplay:found];
                return;
            }
            if (CFAbsoluteTimeGetCurrent() < strongSelf->_deadline) {
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.15 * NSEC_PER_SEC)), strongSelf->_queue, ^{
                    [strongSelf findDisplay];
                });
                return;
            }
            NSString *reason = error
                ? [NSString stringWithFormat:@"capture unavailable: %@", error.localizedDescription]
                : [NSString stringWithFormat:@"capture display %u not found", strongSelf->_displayID];
            [strongSelf fail:reason];
        });
    }];
}

- (void)startStreamForDisplay:(SCDisplay *)display {
    SCContentFilter *filter = [[SCContentFilter alloc] initWithDisplay:display excludingWindows:@[]];
    _filter = filter;
    SCStreamConfiguration *configuration = [[SCStreamConfiguration alloc] init];
    configuration.width = _width;
    configuration.height = _height;
    // 10% under the frame period: at exactly 1/fps, a composite that lands a little early
    // (vsync jitter) is dropped, which cost ~3 frames a second at 60 Hz. The display's own
    // refresh still caps delivery at its rate.
    configuration.minimumFrameInterval = CMTimeMake(10, (int32_t)(_fps * 11u));
    configuration.pixelFormat = _pixelFormat;
    configuration.showsCursor = _showsCursor;
    configuration.queueDepth = 5;
    configuration.scalesToFit = YES;
    configuration.colorSpaceName = kCGColorSpaceSRGB;
    configuration.captureResolution = SCCaptureResolutionBest;
    SCStream *stream = [[SCStream alloc] initWithFilter:filter configuration:configuration delegate:self];
    NSError *error = nil;
    if (![stream addStreamOutput:self type:SCStreamOutputTypeScreen sampleHandlerQueue:_sampleQueue error:&error]) {
        NSString *reason = [NSString stringWithFormat:@"could not create capture stream: %@",
                            error ? error.localizedDescription : @"addStreamOutput failed"];
        [self fail:reason];
        return;
    }
    _stream = stream;
    _startInFlight = YES;
    __weak StMacCapture *weakSelf = self;
    [stream startCaptureWithCompletionHandler:^(NSError *startError) {
        StMacCapture *strongSelf = weakSelf;
        if (!strongSelf) return;
        dispatch_async(strongSelf->_queue, ^{
            StMacCapture *capture = strongSelf;
            capture->_startInFlight = NO;
            if (capture->_stopped) {
                capture->_stream = nil;
                if (startError == nil) {
                    [stream stopCaptureWithCompletionHandler:^(NSError *stopError) {
                        (void)stopError;
                        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.3 * NSEC_PER_SEC)),
                                       dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_DEFAULT, 0), ^{
                            dispatch_async(capture->_queue, ^{
                                [capture finishStopWaiters];
                            });
                        });
                    }];
                } else {
                    [capture finishStopWaiters];
                }
                return;
            }
            if (startError) {
                [capture fail:[NSString stringWithFormat:@"capture start failed: %@", startError.localizedDescription]];
            }
        });
    }];
}

- (void)stopAndWait {
    StOnceSignal *signal = [[StOnceSignal alloc] init];
    dispatch_async(_queue, ^{
        if (self->_stopped) {
            if (self->_startInFlight) {
                [self->_stopWaiters addObject:signal];
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.5 * NSEC_PER_SEC)),
                               dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_DEFAULT, 0), ^{
                    [signal fire];
                });
            } else {
                [signal fire];
            }
            return;
        }
        self->_stopped = YES;
        self->_filter = nil;
        if (self->_startInFlight) {
            [self->_stopWaiters addObject:signal];
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.5 * NSEC_PER_SEC)),
                           dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_DEFAULT, 0), ^{
                [signal fire];
            });
            return;
        }
        SCStream *stream = self->_stream;
        if (!stream) {
            [signal fire];
            return;
        }
        self->_stream = nil;
        [stream stopCaptureWithCompletionHandler:^(NSError *stopError) {
            (void)stopError;
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.3 * NSEC_PER_SEC)),
                           dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_DEFAULT, 0), ^{
                [signal fire];
            });
        }];
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.5 * NSEC_PER_SEC)),
                       dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_DEFAULT, 0), ^{
            [signal fire];
        });
    });
    [signal wait:3.0];
}

- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    __weak StMacCapture *weakSelf = self;
    dispatch_async(_queue, ^{
        StMacCapture *strongSelf = weakSelf;
        if (!strongSelf) return;
        [strongSelf fail:[NSString stringWithFormat:@"capture stopped: %@", error.localizedDescription]];
    });
}

- (uint64_t)displayMicros:(NSDictionary *)attachments {
    id raw = attachments[SCStreamFrameInfoDisplayTime];
    if (![raw isKindOfClass:[NSNumber class]]) return 0;
    uint64_t ticks = [(NSNumber *)raw unsignedLongLongValue];
    if (ticks == 0 || _timebase.denom == 0) return 0;
    return ticks / 1000 * (uint64_t)_timebase.numer / (uint64_t)_timebase.denom;
}

- (BOOL)cursorStreamPoint:(NSDictionary *)attachments point:(CGPoint *)out {
    CGEventRef event = CGEventCreate(NULL);
    if (!event) return NO;
    CGPoint global = CGEventGetLocation(event);
    CFRelease(event);
    CGRect bounds = CGDisplayBounds(_displayID);
    if (!(bounds.size.width > 0 && bounds.size.height > 0)) return NO;
    if (!CGRectContainsPoint(bounds, global)) return NO;
    double nx = (global.x - bounds.origin.x) / bounds.size.width;
    double ny = (global.y - bounds.origin.y) / bounds.size.height;
    CGRect contentPixels;
    BOOL haveContent = NO;
    id rectValue = attachments[SCStreamFrameInfoContentRect];
    if ([rectValue isKindOfClass:[NSDictionary class]]) {
        CGRect rect;
        if (CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)rectValue, &rect) &&
            rect.size.width > 0 && rect.size.height > 0) {
            id scaleValue = attachments[SCStreamFrameInfoScaleFactor];
            double scale = [scaleValue isKindOfClass:[NSNumber class]] ? [scaleValue doubleValue] : 1.0;
            contentPixels = CGRectMake(rect.origin.x * scale, rect.origin.y * scale,
                                       rect.size.width * scale, rect.size.height * scale);
            haveContent = YES;
        }
    }
    if (!haveContent) contentPixels = CGRectMake(0, 0, _width, _height);
    out->x = contentPixels.origin.x + nx * contentPixels.size.width;
    out->y = contentPixels.origin.y + ny * contentPixels.size.height;
    return YES;
}

- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sampleBuffer ofType:(SCStreamOutputType)type {
    if (type != SCStreamOutputTypeScreen) return;
    if (atomic_load(&_eventsClosed)) return;
    CFArrayRef attachmentsRef = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, false);
    if (!attachmentsRef || CFArrayGetCount(attachmentsRef) == 0) return;
    NSArray *attachments = (__bridge NSArray *)attachmentsRef;
    id firstObject = attachments[0];
    if (![firstObject isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *first = (NSDictionary *)firstObject;
    id rawStatus = first[SCStreamFrameInfoStatus];
    if (![rawStatus isKindOfClass:[NSNumber class]]) return;
    if ((SCFrameStatus)[rawStatus integerValue] != SCFrameStatusComplete) return;
    CVPixelBufferRef pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer);
    if (!pixelBuffer) return;

    StRect *dirty = NULL;
    size_t dirty_count = 0;
    size_t dirty_cap = 0;
    if (!parse_dirty_rects(first[SCStreamFrameInfoDirtyRects], &dirty, &dirty_count, &dirty_cap)) {
        free(dirty);
        st_mac_log("capture: could not allocate dirty rects");
        return;
    }
    size_t pixel_width = CVPixelBufferGetWidth(pixelBuffer);
    size_t pixel_height = CVPixelBufferGetHeight(pixelBuffer);
    if (dirty_count > 0 && pixel_width > 0 && pixel_height > 0 &&
        (pixel_width != _width || pixel_height != _height)) {
        double sx = (double)_width / (double)pixel_width;
        double sy = (double)_height / (double)pixel_height;
        for (size_t i = 0; i < dirty_count; i++) {
            dirty[i].x *= sx;
            dirty[i].y *= sy;
            dirty[i].width *= sx;
            dirty[i].height *= sy;
        }
    }

    BOOL has_cursor = NO;
    CGPoint cursor = CGPointZero;
    if (_showsCursor) has_cursor = [self cursorStreamPoint:first point:&cursor];
    BOOL cursor_changed = (has_cursor != _hasLastCursorPoint) ||
                          (has_cursor && (cursor.x != _lastCursorPoint.x || cursor.y != _lastCursorPoint.y));
    if (_showsCursor && dirty_count > 0 && cursor_changed) {
        if (_hasLastCursorPoint && !dirty_contains_point(dirty, dirty_count, _lastCursorPoint)) {
            CGRect around = CGRectMake(_lastCursorPoint.x - 48, _lastCursorPoint.y - 48, 96, 96);
            if (!append_dirty_rect(&dirty, &dirty_count, &dirty_cap, around)) {
                free(dirty);
                st_mac_log("capture: could not allocate cursor dirty rect");
                return;
            }
        }
        if (has_cursor && !dirty_contains_point(dirty, dirty_count, cursor)) {
            CGRect around = CGRectMake(cursor.x - 48, cursor.y - 48, 96, 96);
            if (!append_dirty_rect(&dirty, &dirty_count, &dirty_cap, around)) {
                free(dirty);
                st_mac_log("capture: could not allocate cursor dirty rect");
                return;
            }
        }
    }
    _hasLastCursorPoint = has_cursor;
    if (has_cursor) _lastCursorPoint = cursor;

    StHandle frame = st_mac_frame_new(pixelBuffer, dirty, dirty_count);
    free(dirty);
    if (!frame) return;

    uint64_t display_us = [self displayMicros:first];
    CMTime pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer);
    CMTime converted = CMTimeConvertScale(pts, 1000000, kCMTimeRoundingMethod_RoundHalfAwayFromZero);
    int64_t micros = converted.value;
    if (micros < 0) micros = 0;
    uint64_t pts_us = (uint64_t)micros;
    uint64_t arrival_us = st_now_us();
    StEvent event = {.kind = ST_EVENT_FRAME, .source = 0, .handle = frame,
                     .a = display_us, .b = pts_us, .c = arrival_us};
    [self postEvent:event];
}

- (void)finishStill:(CMSampleBufferRef)sampleBuffer error:(NSError *)error requestId:(uint32_t)requestId {
    StHandle frame = 0;
    if (!sampleBuffer) {
        if (error) {
            st_mac_log("still capture failed: %s", error.localizedDescription.UTF8String);
        } else {
            st_mac_log("still capture: no sample buffer");
        }
    } else {
        CVPixelBufferRef buffer = CMSampleBufferGetImageBuffer(sampleBuffer);
        if (!buffer) {
            if (error) {
                st_mac_log("still capture failed: %s", error.localizedDescription.UTF8String);
            } else {
                st_mac_log("still capture: sample buffer has no image buffer");
            }
        } else if (CVPixelBufferGetPixelFormatType(buffer) != kCVPixelFormatType_32BGRA) {
            st_mac_log("still capture: unexpected pixel format %u",
                       (unsigned)CVPixelBufferGetPixelFormatType(buffer));
        } else if (CVPixelBufferGetWidth(buffer) == 0 || CVPixelBufferGetHeight(buffer) == 0) {
            st_mac_log("still capture: empty image buffer");
        } else {
            frame = st_mac_frame_new(buffer, NULL, 0);
        }
    }
    StEvent event = {.kind = ST_EVENT_STILL, .source = requestId, .handle = frame};
    [self postEvent:event];
}

- (void)captureStill:(uint32_t)requestId {
    dispatch_async(_queue, ^{
        if (self->_stopped || !self->_filter) {
            st_mac_log("still capture: capture is not running");
            StEvent event = {.kind = ST_EVENT_STILL, .source = requestId, .handle = 0};
            [self postEvent:event];
            return;
        }
        SCStreamConfiguration *configuration = [[SCStreamConfiguration alloc] init];
        configuration.width = self->_width;
        configuration.height = self->_height;
        configuration.pixelFormat = kCVPixelFormatType_32BGRA;
        configuration.showsCursor = self->_showsCursor;
        configuration.scalesToFit = YES;
        configuration.colorSpaceName = kCGColorSpaceSRGB;
        configuration.captureResolution = SCCaptureResolutionBest;
        __weak StMacCapture *weakSelf = self;
        // Not `captureImage(contentFilter:)`: on macOS 26 that renders the display without
        // window shadows or the 1 px window rim (ignoreShadowsDisplay is already false), so
        // every still settled the blocks around a window to bare wallpaper (shadow-ring,
        // 2026-12-06). The sample-buffer path renders like the stream (ring diff 0).
        [SCScreenshotManager captureSampleBufferWithFilter:self->_filter
                                             configuration:configuration
                                         completionHandler:^(CMSampleBufferRef sampleBuffer, NSError *error) {
            StMacCapture *strongSelf = weakSelf;
            if (!strongSelf) return;
            [strongSelf finishStill:sampleBuffer error:error requestId:requestId];
        }];
    });
}

@end

StHandle st_capture_start(StHandle queue, StHandle display, const StCaptureConfig *config) {
    if (!queue || !display || !config) {
        st_mac_log("capture_start: invalid arguments");
        return 0;
    }
    if (config->width == 0 || config->height == 0) {
        st_mac_log("capture_start: invalid size %ux%u", config->width, config->height);
        return 0;
    }
    if (config->fps == 0 || config->fps > (uint32_t)INT32_MAX / 11u) {
        st_mac_log("capture_start: invalid fps %u", config->fps);
        return 0;
    }
    OSType pixel_format = 0;
    if (config->format == ST_FORMAT_BGRA) {
        pixel_format = kCVPixelFormatType_32BGRA;
    } else if (config->format == ST_FORMAT_NV12) {
        pixel_format = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
    } else {
        st_mac_log("capture_start: unsupported format %u", config->format);
        return 0;
    }
    CGDirectDisplayID display_id = st_mac_display_id(display);
    if (!display_id) {
        st_mac_log("capture_start: display has no active id");
        return 0;
    }
    StMacCapture *capture = [[StMacCapture alloc] initWithEventQueue:queue
                                                           displayID:display_id
                                                              config:config
                                                         pixelFormat:pixel_format];
    if (!capture) {
        st_mac_log("capture_start: could not allocate capture");
        return 0;
    }
    StHandle handle = (StHandle)(uintptr_t)(__bridge_retained void *)capture;
    [capture start];
    return handle;
}

void st_capture_still(StHandle handle, uint32_t request_id) {
    if (!handle) {
        st_mac_log("capture_still: null handle");
        return;
    }
    StMacCapture *capture = (__bridge StMacCapture *)(void *)(uintptr_t)handle;
    [capture captureStill:request_id];
}

void st_capture_stop(StHandle handle) {
    if (!handle) return;
    StMacCapture *capture = (__bridge StMacCapture *)(void *)(uintptr_t)handle;
    [capture stopAndWait];
    [capture closeEvents];
    StMacCapture *released = (__bridge_transfer StMacCapture *)(void *)(uintptr_t)handle;
    (void)released;
}
