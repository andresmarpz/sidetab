#import <Foundation/Foundation.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <VideoToolbox/VideoToolbox.h>

#include "mac.h"
#include "../platform.h"

#include <limits.h>
#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

// Frameworks: VideoToolbox, CoreMedia, CoreVideo, CoreFoundation, Foundation.

static void enc_log(const char *fmt, ...) {
    char text[1024];
    va_list args;
    va_start(args, fmt);
    int length = vsnprintf(text, sizeof text, fmt, args);
    va_end(args);
    if (length <= 0) return;
    size_t len = (size_t)length < sizeof text ? (size_t)length : sizeof text - 1;
    st_log((const uint8_t *)text, len);
}

static uint64_t enc_now_us(void) {
    return (uint64_t)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1000;
}

static uint32_t enc_clamp_bps(uint64_t bps) {
    if (bps < 1) return 1;
    if (bps > 200000000u) return 200000000u;
    return (uint32_t)bps;
}

static uint64_t enc_pts_micros(CMTime pts) {
    CMTime micros = CMTimeConvertScale(pts, 1000000, kCMTimeRoundingMethod_RoundHalfAwayFromZero);
    int64_t value = micros.value;
    if (value < 0) value = 0;
    return (uint64_t)value;
}

static void enc_log_property(const char *prefix, CFStringRef key, OSStatus status) {
    char name[128];
    if (!CFStringGetCString(key, name, sizeof name, kCFStringEncodingUTF8)) {
        snprintf(name, sizeof name, "?");
    }
    enc_log("%s: property %s not accepted (%d)", prefix, name, (int)status);
}

static void enc_set_session_property(VTCompressionSessionRef session, CFStringRef key, CFTypeRef value) {
    OSStatus status = VTSessionSetProperty(session, key, value);
    if (status != noErr) enc_log_property("encoder", key, status);
}

static void encoder_output_callback(void *outputCallbackRefCon, void *sourceFrameRefCon, OSStatus status,
                                    VTEncodeInfoFlags infoFlags, CMSampleBufferRef sampleBuffer);

typedef struct StFrameRefcon {
    uint64_t pts_us;
    uint64_t scale_us;
} StFrameRefcon;

static CVPixelBufferPoolRef enc_make_pool(uint32_t width, uint32_t height, BOOL tiles) {
    NSDictionary *bufferAttributes = @{
        (__bridge id)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange),
        (__bridge id)kCVPixelBufferWidthKey: @(width),
        (__bridge id)kCVPixelBufferHeightKey: @(height),
        (__bridge id)kCVPixelBufferIOSurfacePropertiesKey: @{},
    };
    NSUInteger minimum = 4;
    if (tiles) {
        bufferAttributes = @{
            (__bridge id)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange),
            (__bridge id)kCVPixelBufferWidthKey: @(width),
            (__bridge id)kCVPixelBufferHeightKey: @(height),
            (__bridge id)kCVPixelBufferIOSurfacePropertiesKey: @{},
            (__bridge id)kCVPixelBufferCGImageCompatibilityKey: @NO,
            (__bridge id)kCVPixelBufferCGBitmapContextCompatibilityKey: @NO,
        };
        minimum = 6;
    }
    NSDictionary *poolAttributes = @{
        (__bridge id)kCVPixelBufferPoolMinimumBufferCountKey: @(minimum),
    };
    CVPixelBufferPoolRef pool = NULL;
    CVReturn status = CVPixelBufferPoolCreate(
        kCFAllocatorDefault,
        (__bridge CFDictionaryRef)poolAttributes,
        (__bridge CFDictionaryRef)bufferAttributes,
        &pool
    );
    if (status != kCVReturnSuccess || !pool) {
        enc_log("%s: CVPixelBufferPoolCreate failed (%d)", tiles ? "tiles" : "scaler", (int)status);
        if (pool) CVPixelBufferPoolRelease(pool);
        return NULL;
    }
    return pool;
}

static VTPixelTransferSessionRef enc_make_transfer_session(void) {
    VTPixelTransferSessionRef session = NULL;
    OSStatus status = VTPixelTransferSessionCreate(kCFAllocatorDefault, &session);
    if (status != noErr || !session) {
        enc_log("scaler: VTPixelTransferSessionCreate failed (%d)", (int)status);
        if (session) CFRelease(session);
        return NULL;
    }
    OSStatus result = VTSessionSetProperty(session, kVTPixelTransferPropertyKey_ScalingMode, kVTScalingMode_Normal);
    if (result != noErr) enc_log_property("scaler", kVTPixelTransferPropertyKey_ScalingMode, result);
    result = VTSessionSetProperty(session, kVTPixelTransferPropertyKey_DownsamplingMode, kVTDownsamplingMode_Average);
    if (result != noErr) enc_log_property("scaler", kVTPixelTransferPropertyKey_DownsamplingMode, result);
    result = VTSessionSetProperty(session, kVTPixelTransferPropertyKey_RealTime, kCFBooleanTrue);
    if (result != noErr) enc_log_property("scaler", kVTPixelTransferPropertyKey_RealTime, result);
    return session;
}

@interface StEncoder : NSObject {
    dispatch_queue_t _workQueue;
    StHandle _queueHandle;
    uint32_t _sourceId;
    uint32_t _width;
    uint32_t _height;
    uint32_t _fps;
    StPixelRect _crop;
    CMTime _frameDuration;
    VTCompressionSessionRef _session;
    void *_refcon;
    BOOL _invalidated;
    uint32_t _normalBitrate;
    uint32_t _highBitrate;
    double _highRatio;
    BOOL _bitrateRaised;
    NSCondition *_pendingCondition;
    NSUInteger _pendingFrames;
    VTPixelTransferSessionRef _transferSession;
    CVPixelBufferPoolRef _scalePool;
    CVPixelBufferPoolRef _cropPool;
    CVPixelBufferPoolRef _convertPool;
    uint32_t _convertWidth;
    uint32_t _convertHeight;
}
- (instancetype)initWithQueue:(StHandle)queue config:(const StEncoderConfig *)config;
- (void)submitFrame:(StHandle)frameHandle pts:(uint64_t)pts flags:(uint32_t)flags;
- (void)setBitrate:(uint32_t)bitrate high:(uint32_t)high;
- (void)shutdown;
@end

@implementation StEncoder

- (void)postEventKind:(uint32_t)kind handle:(StHandle)handle a:(uint64_t)a b:(uint64_t)b c:(uint64_t)c {
    StEvent event = {
        .kind = kind,
        .source = _sourceId,
        .handle = handle,
        .a = a,
        .b = b,
        .c = c,
    };
    st_queue_post(_queueHandle, &event);
}

- (void)postDrop:(uint64_t)pts {
    [self postEventKind:ST_EVENT_SAMPLE_DROPPED handle:0 a:pts b:0 c:0];
}

- (void)postEncoded:(const uint8_t *)data length:(size_t)length keyframe:(BOOL)keyframe pts:(uint64_t)pts scaleUs:(uint64_t)scaleUs {
    StHandle bytes = st_bytes_new(data, length);
    if (!bytes) {
        enc_log("encoder: out of memory for %zu-byte sample", length);
        [self postDrop:pts];
        [self postFailureReason:@"out of memory for sample"];
        return;
    }
    [self postEventKind:ST_EVENT_SAMPLE handle:bytes a:pts b:keyframe ? 1 : 0 c:scaleUs];
}

- (void)postFailureReason:(NSString *)reason {
    const char *utf8 = reason.UTF8String;
    size_t length = utf8 ? strlen(utf8) : 0;
    if (length == 0) return;
    StHandle bytes = st_bytes_new((const uint8_t *)utf8, length);
    if (!bytes) {
        enc_log("encoder: out of memory for failure event");
        return;
    }
    [self postEventKind:ST_EVENT_ENCODER_FAILED handle:bytes a:0 b:0 c:0];
}

- (void)failSubmit:(uint64_t)pts reason:(NSString *)reason {
    enc_log("encoder: %s", reason.UTF8String ?: "failed");
    [self postDrop:pts];
    [self postFailureReason:reason];
}

- (instancetype)initWithQueue:(StHandle)queue config:(const StEncoderConfig *)config {
    self = [super init];
    if (!self) return nil;
    if (!queue || !config) {
        enc_log("encoder: missing queue or config");
        return nil;
    }
    if (config->width <= 1 || config->height <= 1 || (config->width & 1) != 0 || (config->height & 1) != 0 ||
        config->width > INT32_MAX || config->height > INT32_MAX) {
        enc_log("encoder: invalid size %ux%u", config->width, config->height);
        return nil;
    }
    _queueHandle = queue;
    _sourceId = config->id;
    _width = config->width;
    _height = config->height;
    _fps = config->fps;
    _crop = config->crop;
    if (_crop.width > 0) {
        if (_crop.width > INT32_MAX || _crop.height > INT32_MAX || _crop.height == 0) {
            enc_log("encoder: invalid crop %u,%u %ux%u for %ux%u output",
                    _crop.x, _crop.y, _crop.width, _crop.height, _width, _height);
            return nil;
        }
    }
    int32_t timescale = config->fps > INT32_MAX ? INT32_MAX : (config->fps ? (int32_t)config->fps : 1);
    _frameDuration = CMTimeMake(1, timescale);
    _normalBitrate = enc_clamp_bps(config->bitrate);
    if (config->high_bitrate == 0) {
        uint64_t fallback = (uint64_t)_normalBitrate * 4;
        if (fallback < 60000000u) fallback = 60000000u;
        _highBitrate = enc_clamp_bps(fallback);
    } else {
        _highBitrate = enc_clamp_bps(config->high_bitrate);
    }
    _highRatio = (double)_highBitrate / (double)_normalBitrate;

    _workQueue = dispatch_queue_create(
        "com.andresmarpz.sidetab.encoder",
        dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0)
    );
    if (!_workQueue) {
        enc_log("encoder: dispatch queue creation failed");
        return nil;
    }
    _pendingCondition = [[NSCondition alloc] init];
    if (!_pendingCondition) {
        enc_log("encoder: condition creation failed");
        return nil;
    }

    _transferSession = enc_make_transfer_session();
    if (!_transferSession) return nil;
    if (_crop.width > 0) {
        _cropPool = enc_make_pool(_width, _height, YES);
        if (!_cropPool) return nil;
    } else {
        _scalePool = enc_make_pool(_width, _height, NO);
        if (!_scalePool) return nil;
    }

    NSDictionary *hardwareSpec = @{
        (__bridge id)kVTVideoEncoderSpecification_EnableLowLatencyRateControl: @YES,
        (__bridge id)kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder: @YES,
    };
    NSDictionary *softwareSpec = @{
        (__bridge id)kVTVideoEncoderSpecification_EnableHardwareAcceleratedVideoEncoder: @NO,
    };
    NSDictionary *relaxedSpec = @{
        (__bridge id)kVTVideoEncoderSpecification_EnableLowLatencyRateControl: @YES,
    };
    void *refcon = (__bridge_retained void *)self;
    VTCompressionSessionRef session = NULL;
    OSStatus status;
    if (config->software) {
        status = VTCompressionSessionCreate(kCFAllocatorDefault, (int32_t)_width, (int32_t)_height,
                                           kCMVideoCodecType_H264, (__bridge CFDictionaryRef)softwareSpec,
                                           NULL, NULL, encoder_output_callback, refcon, &session);
    } else {
        status = VTCompressionSessionCreate(kCFAllocatorDefault, (int32_t)_width, (int32_t)_height,
                                           kCMVideoCodecType_H264, (__bridge CFDictionaryRef)hardwareSpec,
                                           NULL, NULL, encoder_output_callback, refcon, &session);
        if (status != noErr) {
            session = NULL;
            status = VTCompressionSessionCreate(kCFAllocatorDefault, (int32_t)_width, (int32_t)_height,
                                               kCMVideoCodecType_H264, (__bridge CFDictionaryRef)relaxedSpec,
                                               NULL, NULL, encoder_output_callback, refcon, &session);
        }
    }
    if (status != noErr || !session) {
        StEncoder *held = (__bridge_transfer StEncoder *)refcon;
        (void)held;
        if (session) CFRelease(session);
        enc_log("encoder: VTCompressionSessionCreate failed (%d)", (int)status);
        return nil;
    }
    _session = session;
    _refcon = refcon;

    enc_set_session_property(session, kVTCompressionPropertyKey_RealTime, kCFBooleanTrue);
    enc_set_session_property(session, kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse);
    // Constrained High promises the decoder no B-frames, so it never buffers for reordering.
    // (The low-latency encoder rejects MaxFrameDelayCount, PrioritizeEncodingSpeedOverQuality and
    // MaxH264SliceBytes with kVTPropertyNotSupportedErr, so they are not set.)
    enc_set_session_property(session, kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_ConstrainedHigh_AutoLevel);
    enc_set_session_property(session, kVTCompressionPropertyKey_AverageBitRate, (__bridge CFTypeRef)@((long long)_normalBitrate));
    enc_set_session_property(session, kVTCompressionPropertyKey_ExpectedFrameRate, (__bridge CFTypeRef)@((long long)_fps));
    enc_set_session_property(session, kVTCompressionPropertyKey_MaxKeyFrameInterval,
                             (__bridge CFTypeRef)@((long long)_fps * 30));
    enc_set_session_property(session, kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, (__bridge CFTypeRef)@30);

    if (config->max_qp != 0) {
        OSStatus qpStatus = VTSessionSetProperty(session, kVTCompressionPropertyKey_MaxAllowedFrameQP,
                                                 (__bridge CFTypeRef)@((long long)config->max_qp));
        if (qpStatus != noErr) {
            static BOOL loggedMaxQPUnsupported = NO;
            BOOL shouldLog = NO;
            @synchronized([StEncoder class]) {
                if (!loggedMaxQPUnsupported) {
                    loggedMaxQPUnsupported = YES;
                    shouldLog = YES;
                }
            }
            if (shouldLog) {
                enc_log("encoder: kVTCompressionPropertyKey_MaxAllowedFrameQP not supported (%d)", (int)qpStatus);
            }
        }
    }
    OSStatus prepareStatus = VTCompressionSessionPrepareToEncodeFrames(session);
    if (prepareStatus != noErr) {
        enc_log("encoder: VTCompressionSessionPrepareToEncodeFrames failed (%d)", (int)prepareStatus);
    }
    return self;
}

- (void)dealloc {
    if (_session) {
        VTCompressionSessionInvalidate(_session);
        CFRelease(_session);
        _session = NULL;
    }
    if (_transferSession) {
        VTPixelTransferSessionInvalidate(_transferSession);
        CFRelease(_transferSession);
        _transferSession = NULL;
    }
    if (_scalePool) {
        CVPixelBufferPoolRelease(_scalePool);
        _scalePool = NULL;
    }
    if (_cropPool) {
        CVPixelBufferPoolRelease(_cropPool);
        _cropPool = NULL;
    }
    if (_convertPool) {
        CVPixelBufferPoolRelease(_convertPool);
        _convertPool = NULL;
    }
}

- (CVPixelBufferRef)pooledBufferFromPool:(CVPixelBufferPoolRef)pool {
    CVPixelBufferRef output = NULL;
    CVReturn status = CVPixelBufferPoolCreatePixelBuffer(kCFAllocatorDefault, pool, &output);
    if (status != kCVReturnSuccess || !output) {
        enc_log("encoder: CVPixelBufferPoolCreatePixelBuffer failed (%d)", (int)status);
        if (output) CVPixelBufferRelease(output);
        return NULL;
    }
    return output;
}

- (CVPixelBufferRef)scaleSource:(CVPixelBufferRef)source {
    if (!_transferSession || !_scalePool) return NULL;
    CVPixelBufferRef output = [self pooledBufferFromPool:_scalePool];
    if (!output) return NULL;
    OSStatus status = VTPixelTransferSessionTransferImage(_transferSession, source, output);
    if (status != noErr) {
        enc_log("encoder: VTPixelTransferSessionTransferImage failed (%d)", (int)status);
        CVPixelBufferRelease(output);
        return NULL;
    }
    CVBufferPropagateAttachments(source, output);
    return output;
}

- (CVPixelBufferPoolRef)convertPoolForWidth:(size_t)width height:(size_t)height {
    if (_convertPool && _convertWidth == width && _convertHeight == height) return _convertPool;
    if (_convertPool) {
        CVPixelBufferPoolRelease(_convertPool);
        _convertPool = NULL;
        _convertWidth = 0;
        _convertHeight = 0;
    }
    if (width <= 1 || height <= 1 || width > INT32_MAX || height > INT32_MAX || (width & 1) != 0 || (height & 1) != 0) {
        enc_log("encoder: invalid conversion size %zux%zu", width, height);
        return NULL;
    }
    CVPixelBufferPoolRef pool = enc_make_pool((uint32_t)width, (uint32_t)height, NO);
    if (!pool) return NULL;
    _convertPool = pool;
    _convertWidth = (uint32_t)width;
    _convertHeight = (uint32_t)height;
    return pool;
}

- (CVPixelBufferRef)convertToNV12:(CVPixelBufferRef)source {
    size_t width = CVPixelBufferGetWidth(source);
    size_t height = CVPixelBufferGetHeight(source);
    CVPixelBufferPoolRef pool = [self convertPoolForWidth:width height:height];
    if (!pool) return NULL;
    CVPixelBufferRef output = [self pooledBufferFromPool:pool];
    if (!output) return NULL;
    OSStatus status = VTPixelTransferSessionTransferImage(_transferSession, source, output);
    if (status != noErr) {
        enc_log("encoder: VTPixelTransferSessionTransferImage failed (%d)", (int)status);
        CVPixelBufferRelease(output);
        return NULL;
    }
    return output;
}

- (CVPixelBufferRef)cropNV12:(CVPixelBufferRef)source
                           x:(uint32_t)x
                           y:(uint32_t)y
                       width:(uint32_t)width
                      height:(uint32_t)height {
    if (CVPixelBufferGetPixelFormatType(source) != kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange ||
        CVPixelBufferGetPlaneCount(source) < 2) {
        enc_log("tiles: source is not 420v bi-planar");
        return NULL;
    }
    uint64_t sourceWidth = CVPixelBufferGetWidth(source);
    uint64_t sourceHeight = CVPixelBufferGetHeight(source);
    if ((uint64_t)x + width > sourceWidth || (uint64_t)y + height > sourceHeight ||
        (x & 1) != 0 || (y & 1) != 0 || (width & 1) != 0 || (height & 1) != 0) {
        enc_log("tiles: crop %u,%u %ux%u outside %llux%llu frame",
                x, y, width, height, sourceWidth, sourceHeight);
        return NULL;
    }
    CVPixelBufferRef tile = [self pooledBufferFromPool:_cropPool];
    if (!tile) return NULL;
    CVReturn lockSource = CVPixelBufferLockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
    if (lockSource != kCVReturnSuccess) {
        enc_log("tiles: source lock failed (%d)", (int)lockSource);
        CVPixelBufferRelease(tile);
        return NULL;
    }
    CVReturn lockTile = CVPixelBufferLockBaseAddress(tile, 0);
    if (lockTile != kCVReturnSuccess) {
        enc_log("tiles: tile lock failed (%d)", (int)lockTile);
        CVPixelBufferUnlockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
        CVPixelBufferRelease(tile);
        return NULL;
    }
    BOOL ok = YES;
    for (size_t plane = 0; plane < 2 && ok; plane++) {
        uint8_t *sourceBase = CVPixelBufferGetBaseAddressOfPlane(source, plane);
        uint8_t *tileBase = CVPixelBufferGetBaseAddressOfPlane(tile, plane);
        if (!sourceBase || !tileBase) {
            ok = NO;
            break;
        }
        size_t sourceStride = CVPixelBufferGetBytesPerRowOfPlane(source, plane);
        size_t tileStride = CVPixelBufferGetBytesPerRowOfPlane(tile, plane);
        size_t sourceRows = CVPixelBufferGetHeightOfPlane(source, plane);
        size_t rows = CVPixelBufferGetHeightOfPlane(tile, plane);
        size_t sourceRow = plane == 0 ? y : y / 2;
        // Bi-planar chroma is two bytes per pixel pair, so x even pixels is x bytes on both planes.
        size_t sourceColumn = x;
        if (sourceStride < sourceColumn + width || tileStride < width || sourceRows < sourceRow + rows) {
            ok = NO;
            break;
        }
        for (size_t line = 0; line < rows; line++) {
            memcpy(tileBase + line * tileStride,
                   sourceBase + (sourceRow + line) * sourceStride + sourceColumn,
                   width);
        }
    }
    CVPixelBufferUnlockBaseAddress(tile, 0);
    CVPixelBufferUnlockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
    if (!ok) {
        enc_log("tiles: crop plane copy failed");
        CVPixelBufferRelease(tile);
        return NULL;
    }
    return tile;
}

// Crops _crop out of source and scales it to the encoder's output size as NV12.
// The crop edges may be odd when the capture frame and stream sizes differ.
- (CVPixelBufferRef)scaleCrop:(CVPixelBufferRef)source {
    if (!_cropPool) return NULL;
    size_t sourceWidth = CVPixelBufferGetWidth(source);
    size_t sourceHeight = CVPixelBufferGetHeight(source);
    if ((uint64_t)_crop.x + _crop.width > sourceWidth ||
        (uint64_t)_crop.y + _crop.height > sourceHeight ||
        _crop.width == 0 || _crop.height == 0) {
        enc_log("tiles: crop %u,%u %ux%u outside %llux%llu frame",
                _crop.x, _crop.y, _crop.width, _crop.height, sourceWidth, sourceHeight);
        return NULL;
    }
    OSType format = CVPixelBufferGetPixelFormatType(source);
    BOOL bgra = format == kCVPixelFormatType_32BGRA;
    BOOL nv12 = format == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
    if (!bgra && !nv12) {
        enc_log("tiles: unsupported crop source format %u", (unsigned)format);
        return NULL;
    }
    CVPixelBufferRef output = [self pooledBufferFromPool:_cropPool];
    if (!output) return NULL;
    if (CVPixelBufferLockBaseAddress(source, kCVPixelBufferLock_ReadOnly) != kCVReturnSuccess) {
        enc_log("tiles: source lock failed");
        CVPixelBufferRelease(output);
        return NULL;
    }
    if (CVPixelBufferLockBaseAddress(output, 0) != kCVReturnSuccess) {
        enc_log("tiles: output lock failed");
        CVPixelBufferUnlockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
        CVPixelBufferRelease(output);
        return NULL;
    }
    BOOL ok = YES;
    uint8_t *outY = CVPixelBufferGetBaseAddressOfPlane(output, 0);
    uint8_t *outUV = CVPixelBufferGetBaseAddressOfPlane(output, 1);
    size_t outYStride = CVPixelBufferGetBytesPerRowOfPlane(output, 0);
    size_t outUVStride = CVPixelBufferGetBytesPerRowOfPlane(output, 1);
    if (!outY || !outUV || _width == 0 || _height == 0 || (_width & 1) != 0 || (_height & 1) != 0) {
        ok = NO;
    }
    const uint8_t *bgraBase = NULL;
    size_t bgraStride = 0;
    const uint8_t *srcY = NULL;
    size_t srcYStride = 0;
    const uint8_t *srcUV = NULL;
    size_t srcUVStride = 0;
    size_t chromaWidth = 0;
    size_t chromaHeight = 0;
    if (ok) {
        if (bgra) {
            bgraBase = CVPixelBufferGetBaseAddress(source);
            bgraStride = CVPixelBufferGetBytesPerRow(source);
            if (!bgraBase || bgraStride < ((size_t)_crop.x + _crop.width) * 4) ok = NO;
        } else {
            srcY = CVPixelBufferGetBaseAddressOfPlane(source, 0);
            srcUV = CVPixelBufferGetBaseAddressOfPlane(source, 1);
            srcYStride = CVPixelBufferGetBytesPerRowOfPlane(source, 0);
            srcUVStride = CVPixelBufferGetBytesPerRowOfPlane(source, 1);
            chromaWidth = CVPixelBufferGetWidthOfPlane(source, 1);
            chromaHeight = CVPixelBufferGetHeightOfPlane(source, 1);
            if (!srcY || !srcUV || srcYStride < (size_t)_crop.x + _crop.width ||
                chromaWidth == 0 || chromaHeight == 0) ok = NO;
        }
    }
    if (ok) {
        const uint64_t cropX = _crop.x;
        const uint64_t cropY = _crop.y;
        const uint64_t cropW = _crop.width;
        const uint64_t cropH = _crop.height;
        const uint64_t maxSx = cropX + cropW - 1;
        const uint64_t maxSy = cropY + cropH - 1;
        for (uint32_t y = 0; y < _height && ok; y++) {
            uint64_t sy = cropY + ((uint64_t)(2 * y + 1) * cropH) / (2ull * _height);
            if (sy > maxSy) sy = maxSy;
            uint64_t cy = sy / 2;
            if (nv12 && cy >= chromaHeight) cy = chromaHeight - 1;
            for (uint32_t x = 0; x < _width; x++) {
                uint64_t sx = cropX + ((uint64_t)(2 * x + 1) * cropW) / (2ull * _width);
                if (sx > maxSx) sx = maxSx;
                if (bgra) {
                    const uint8_t *px = bgraBase + sy * bgraStride + sx * 4;
                    int b = px[0], g = px[1], r = px[2];
                    int yv = (16 * 256 + 47 * r + 157 * g + 16 * b + 128) >> 8;
                    outY[y * outYStride + x] = (uint8_t)(yv < 0 ? 0 : (yv > 255 ? 255 : yv));
                    if ((x & 1) == 0 && (y & 1) == 0) {
                        uint64_t sx2 = cropX + ((uint64_t)(2 * (uint64_t)(x + 1) + 1) * cropW) / (2ull * _width);
                        uint64_t sy2 = cropY + ((uint64_t)(2 * (uint64_t)(y + 1) + 1) * cropH) / (2ull * _height);
                        if (sx2 > maxSx) sx2 = maxSx;
                        if (sy2 > maxSy) sy2 = maxSy;
                        const uint8_t *px2 = bgraBase + sy2 * bgraStride + sx2 * 4;
                        int b2 = px2[0], g2 = px2[1], r2 = px2[2];
                        int cb = (128 * 256 - 26 * r2 - 86 * g2 + 112 * b2 + 128) >> 8;
                        int cr = (128 * 256 + 112 * r2 - 102 * g2 - 10 * b2 + 128) >> 8;
                        outUV[(y / 2) * outUVStride + x] = (uint8_t)(cb < 0 ? 0 : (cb > 255 ? 255 : cb));
                        outUV[(y / 2) * outUVStride + x + 1] = (uint8_t)(cr < 0 ? 0 : (cr > 255 ? 255 : cr));
                    }
                } else {
                    outY[y * outYStride + x] = srcY[sy * srcYStride + sx];
                    if ((x & 1) == 0 && (y & 1) == 0) {
                        uint64_t sx2 = cropX + ((uint64_t)(2 * (uint64_t)(x + 1) + 1) * cropW) / (2ull * _width);
                        uint64_t sy2 = cropY + ((uint64_t)(2 * (uint64_t)(y + 1) + 1) * cropH) / (2ull * _height);
                        if (sx2 > maxSx) sx2 = maxSx;
                        if (sy2 > maxSy) sy2 = maxSy;
                        uint64_t cx = sx2 / 2;
                        uint64_t ccy = sy2 / 2;
                        if (cx >= chromaWidth) cx = chromaWidth - 1;
                        if (ccy >= chromaHeight) ccy = chromaHeight - 1;
                        const uint8_t *uv = srcUV + ccy * srcUVStride + cx * 2;
                        outUV[(y / 2) * outUVStride + x] = uv[0];
                        outUV[(y / 2) * outUVStride + x + 1] = uv[1];
                    }
                }
            }
        }
    }
    CVPixelBufferUnlockBaseAddress(output, 0);
    CVPixelBufferUnlockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
    if (!ok) {
        enc_log("tiles: scaled crop failed");
        CVPixelBufferRelease(output);
        return NULL;
    }
    return output;
}

- (void)applyBitrateForHighQuality:(BOOL)highQuality {
    BOOL lower = NO;
    uint32_t lowerValue = 0;
    if (_bitrateRaised && !highQuality) {
        _bitrateRaised = NO;
        lower = YES;
        lowerValue = _normalBitrate;
    }
    BOOL raised = NO;
    if (highQuality) {
        _bitrateRaised = YES;
        raised = YES;
    }
    if (lower) {
        OSStatus status = VTSessionSetProperty(_session, kVTCompressionPropertyKey_AverageBitRate,
                                               (__bridge CFTypeRef)@((long long)lowerValue));
        if (status != noErr) enc_log_property("encoder", kVTCompressionPropertyKey_AverageBitRate, status);
    }
    if (raised) {
        OSStatus status = VTSessionSetProperty(_session, kVTCompressionPropertyKey_AverageBitRate,
                                               (__bridge CFTypeRef)@((long long)_highBitrate));
        if (status != noErr) enc_log_property("encoder", kVTCompressionPropertyKey_AverageBitRate, status);
    }
}

- (void)processBuffer:(CVPixelBufferRef)buffer pts:(uint64_t)pts flags:(uint32_t)flags {
    if (_invalidated || !_session) {
        [self postDrop:pts];
        return;
    }
    size_t sourceWidth = CVPixelBufferGetWidth(buffer);
    size_t sourceHeight = CVPixelBufferGetHeight(buffer);
    uint64_t scaleUs = 0;
    CVPixelBufferRef input = NULL;
    BOOL releaseInput = NO;
    if (_crop.width > 0) {
        if (sourceWidth > UINT32_MAX || sourceHeight > UINT32_MAX ||
            (uint64_t)_crop.x + _crop.width > sourceWidth ||
            (uint64_t)_crop.y + _crop.height > sourceHeight) {
            [self failSubmit:pts reason:@"crop outside frame"];
            return;
        }
        uint64_t started = enc_now_us();
        BOOL exact = _crop.width == _width && _crop.height == _height &&
            (_crop.x & 1) == 0 && (_crop.y & 1) == 0 && (_crop.width & 1) == 0 && (_crop.height & 1) == 0;
        CVPixelBufferRef tile = NULL;
        if (exact) {
            CVPixelBufferRef nv12 = buffer;
            BOOL releaseNV12 = NO;
            if (CVPixelBufferGetPixelFormatType(buffer) != kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange) {
                nv12 = [self convertToNV12:buffer];
                if (!nv12) {
                    [self failSubmit:pts reason:@"BGRA to NV12 conversion failed"];
                    return;
                }
                releaseNV12 = YES;
            }
            tile = [self cropNV12:nv12 x:_crop.x y:_crop.y width:_crop.width height:_crop.height];
            if (releaseNV12) CVPixelBufferRelease(nv12);
        } else {
            tile = [self scaleCrop:buffer];
        }
        if (!tile) {
            [self failSubmit:pts reason:@"crop failed"];
            return;
        }
        CVBufferPropagateAttachments(buffer, tile);
        scaleUs = enc_now_us() - started;
        input = tile;
        releaseInput = YES;
    } else if (sourceWidth != _width || sourceHeight != _height) {
        uint64_t started = enc_now_us();
        input = [self scaleSource:buffer];
        if (!input) {
            enc_log("encoder: scale failed");
            [self postEventKind:ST_EVENT_SCALE_FAILED handle:0 a:pts b:0 c:0];
            return;
        }
        scaleUs = enc_now_us() - started;
        releaseInput = YES;
    } else {
        input = buffer;
        releaseInput = NO;
        scaleUs = 0;
    }

    [self applyBitrateForHighQuality:(flags & ST_ENCODE_HIGH_BITRATE) != 0];
    BOOL forceKeyframe = (flags & ST_ENCODE_KEYFRAME) != 0;
    StFrameRefcon *frameRefcon = malloc(sizeof(StFrameRefcon));
    if (!frameRefcon) {
        if (releaseInput) CVPixelBufferRelease(input);
        [self failSubmit:pts reason:@"out of memory for frame refcon"];
        return;
    }
    frameRefcon->pts_us = pts;
    frameRefcon->scale_us = scaleUs;
    NSDictionary *properties = forceKeyframe
        ? @{(__bridge id)kVTEncodeFrameOptionKey_ForceKeyFrame: @YES}
        : nil;
    uint64_t clampedPts = pts > (uint64_t)INT64_MAX ? (uint64_t)INT64_MAX : pts;
    CMTime presentationTime = CMTimeMake((int64_t)clampedPts, 1000000);
    [_pendingCondition lock];
    _pendingFrames += 1;
    [_pendingCondition unlock];
    OSStatus status = VTCompressionSessionEncodeFrame(
        _session,
        input,
        presentationTime,
        _frameDuration,
        (__bridge CFDictionaryRef)properties,
        frameRefcon,
        NULL
    );
    if (releaseInput) CVPixelBufferRelease(input);
    if (status != noErr) {
        free(frameRefcon);
        [self finishPendingFrame];
        NSString *reason = [NSString stringWithFormat:@"VTCompressionSessionEncodeFrame failed (%d)", (int)status];
        [self failSubmit:pts reason:reason];
    }
}

- (void)finishPendingFrame {
    [_pendingCondition lock];
    if (_pendingFrames > 0) _pendingFrames -= 1;
    [_pendingCondition broadcast];
    [_pendingCondition unlock];
}

- (void)submitFrame:(StHandle)frameHandle pts:(uint64_t)pts flags:(uint32_t)flags {
    CVPixelBufferRef buffer = frameHandle ? st_mac_pixel_buffer(frameHandle) : NULL;
    if (!buffer) {
        [self failSubmit:pts reason:@"frame has no pixel buffer"];
        return;
    }
    CVPixelBufferRetain(buffer);
    dispatch_async(_workQueue, ^{
        @autoreleasepool {
            [self processBuffer:buffer pts:pts flags:flags];
            CVPixelBufferRelease(buffer);
        }
    });
}

- (void)setBitrate:(uint32_t)bitrate high:(uint32_t)high {
    dispatch_async(_workQueue, ^{
        self->_normalBitrate = enc_clamp_bps(bitrate);
        if (high == 0) {
            double scaled = (double)self->_normalBitrate * self->_highRatio;
            self->_highBitrate = enc_clamp_bps(scaled < 0 ? 0 : (uint64_t)llround(scaled));
        } else {
            self->_highBitrate = enc_clamp_bps(high);
            self->_highRatio = (double)self->_highBitrate / (double)self->_normalBitrate;
        }
        self->_bitrateRaised = NO;
        if (self->_invalidated || !self->_session) return;
        OSStatus status = VTSessionSetProperty(self->_session, kVTCompressionPropertyKey_AverageBitRate,
                                               (__bridge CFTypeRef)@((long long)self->_normalBitrate));
        if (status != noErr) enc_log_property("encoder", kVTCompressionPropertyKey_AverageBitRate, status);
        double bytesPerSecondValue = (double)self->_normalBitrate / 8.0 * 1.5;
        uint64_t bytesPerSecond = bytesPerSecondValue > 1 ? (uint64_t)bytesPerSecondValue : 1;
        NSArray *limits = @[@((long long)bytesPerSecond), @1];
        status = VTSessionSetProperty(self->_session, kVTCompressionPropertyKey_DataRateLimits,
                                      (__bridge CFTypeRef)limits);
        if (status != noErr) enc_log_property("encoder", kVTCompressionPropertyKey_DataRateLimits, status);
    });
}

- (void)shutdown {
    dispatch_sync(_workQueue, ^{});
    if (_session) {
        OSStatus status = VTCompressionSessionCompleteFrames(_session, kCMTimeInvalid);
        if (status != noErr) enc_log("encoder: VTCompressionSessionCompleteFrames failed (%d)", (int)status);
        [_pendingCondition lock];
        while (_pendingFrames > 0 && status == noErr) [_pendingCondition wait];
        NSUInteger remaining = _pendingFrames;
        [_pendingCondition unlock];
        if (remaining > 0) enc_log("encoder: %lu frames still pending at shutdown", (unsigned long)remaining);
        _invalidated = YES;
        VTCompressionSessionInvalidate(_session);
        CFRelease(_session);
        _session = NULL;
    } else {
        _invalidated = YES;
    }
    if (_refcon) {
        StEncoder *held = (__bridge_transfer StEncoder *)_refcon;
        _refcon = NULL;
        (void)held;
    }
}

- (BOOL)annexBForSampleBuffer:(CMSampleBufferRef)sampleBuffer keyframe:(BOOL)keyframe out:(uint8_t **)outBytes outLength:(size_t *)outLength {
    CMBlockBufferRef blockBuffer = CMSampleBufferGetDataBuffer(sampleBuffer);
    if (!blockBuffer) return NO;
    size_t length = CMBlockBufferGetDataLength(blockBuffer);
    if (length == 0) return NO;
    uint8_t *bytes = malloc(length);
    if (!bytes) {
        enc_log("encoder: out of memory for %zu-byte sample buffer", length);
        return NO;
    }
    OSStatus copyStatus = CMBlockBufferCopyDataBytes(blockBuffer, 0, length, bytes);
    if (copyStatus != kCMBlockBufferNoErr) {
        enc_log("encoder: CMBlockBufferCopyDataBytes failed (%d)", (int)copyStatus);
        free(bytes);
        return NO;
    }

    size_t capacity = length + 256;
    if (capacity < length) {
        free(bytes);
        return NO;
    }
    uint8_t *output = malloc(capacity);
    if (!output) {
        enc_log("encoder: out of memory for Annex B sample");
        free(bytes);
        return NO;
    }
    size_t written = 0;
    BOOL ok = YES;

    int32_t nalHeaderLength = 4;
    CMFormatDescriptionRef format = CMSampleBufferGetFormatDescription(sampleBuffer);
    if (format) {
        size_t count = 0;
        OSStatus infoStatus = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
            format, 0, NULL, NULL, &count, &nalHeaderLength
        );
        if (keyframe && infoStatus == noErr && count > 0) {
            for (size_t index = 0; index < count && ok; index++) {
                const uint8_t *parameter = NULL;
                size_t size = 0;
                OSStatus status = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                    format, index, &parameter, &size, NULL, NULL
                );
                if (status == noErr && parameter && size > 0) {
                    if (size > SIZE_MAX - written - 4) {
                        enc_log("encoder: Annex B parameter set too large");
                        ok = NO;
                        break;
                    }
                    size_t needed = written + 4 + size;
                    if (needed > capacity) {
                        uint8_t *grown = realloc(output, needed);
                        if (!grown) {
                            enc_log("encoder: out of memory growing Annex B sample to %zu bytes", needed);
                            ok = NO;
                            break;
                        }
                        output = grown;
                        capacity = needed;
                    }
                    output[written++] = 0;
                    output[written++] = 0;
                    output[written++] = 0;
                    output[written++] = 1;
                    memcpy(output + written, parameter, size);
                    written += size;
                }
            }
        }
    }

    if (ok) {
        int headerSize = nalHeaderLength < 1 ? 1 : (nalHeaderLength > 4 ? 4 : nalHeaderLength);
        size_t offset = 0;
        BOOL wroteVideoNAL = NO;
        while (offset + (size_t)headerSize <= length) {
            size_t nalLength = 0;
            for (int byteIndex = 0; byteIndex < headerSize; byteIndex++) {
                nalLength = (nalLength << 8) | bytes[offset + (size_t)byteIndex];
            }
            offset += (size_t)headerSize;
            if (nalLength == 0 || nalLength > length - offset) break;
            if (nalLength > SIZE_MAX - written - 4) {
                ok = NO;
                break;
            }
            size_t needed = written + 4 + nalLength;
            if (needed > capacity) {
                uint8_t *grown = realloc(output, needed);
                if (!grown) {
                    enc_log("encoder: out of memory growing Annex B sample to %zu bytes", needed);
                    ok = NO;
                    break;
                }
                output = grown;
                capacity = needed;
            }
            output[written++] = 0;
            output[written++] = 0;
            output[written++] = 0;
            output[written++] = 1;
            memcpy(output + written, bytes + offset, nalLength);
            written += nalLength;
            offset += nalLength;
            wroteVideoNAL = YES;
        }
        if (!wroteVideoNAL) ok = NO;
    }
    free(bytes);
    if (!ok) {
        free(output);
        return NO;
    }
    *outBytes = output;
    *outLength = written;
    return YES;
}

- (void)processOutputStatus:(OSStatus)status infoFlags:(VTEncodeInfoFlags)infoFlags sampleBuffer:(CMSampleBufferRef)sampleBuffer frameRefcon:(StFrameRefcon *)frameRefcon {
    uint64_t fallbackPts = frameRefcon ? frameRefcon->pts_us : 0;
    uint64_t scaleUs = frameRefcon ? frameRefcon->scale_us : 0;
    free(frameRefcon);
    if (status != noErr || (infoFlags & kVTEncodeInfo_FrameDropped) != 0 || !sampleBuffer) {
        if (status != noErr) {
            enc_log("encoder: output callback failed (%d)", (int)status);
        } else if (!sampleBuffer && (infoFlags & kVTEncodeInfo_FrameDropped) == 0) {
            enc_log("encoder: output callback had no sample buffer");
        }
        [self postDrop:fallbackPts];
        return;
    }
    CFArrayRef attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, false);
    BOOL notSync = NO;
    if (attachments && CFArrayGetCount(attachments) > 0) {
        CFDictionaryRef dictionary = (CFDictionaryRef)CFArrayGetValueAtIndex(attachments, 0);
        if (dictionary && CFGetTypeID(dictionary) == CFDictionaryGetTypeID()) {
            CFTypeRef value = CFDictionaryGetValue(dictionary, kCMSampleAttachmentKey_NotSync);
            if (value && CFGetTypeID(value) == CFBooleanGetTypeID()) {
                notSync = CFBooleanGetValue((CFBooleanRef)value);
            }
        }
    }
    BOOL keyframe = !notSync;
    uint8_t *bytes = NULL;
    size_t length = 0;
    if (![self annexBForSampleBuffer:sampleBuffer keyframe:keyframe out:&bytes outLength:&length]) {
        enc_log("encoder: Annex B conversion failed");
        [self postDrop:fallbackPts];
        return;
    }
    CMTime samplePts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer);
    uint64_t pts = CMTIME_IS_VALID(samplePts) ? enc_pts_micros(samplePts) : fallbackPts;
    [self postEncoded:bytes length:length keyframe:keyframe pts:pts scaleUs:scaleUs];
    free(bytes);
}

- (void)handleOutputStatus:(OSStatus)status infoFlags:(VTEncodeInfoFlags)infoFlags sampleBuffer:(CMSampleBufferRef)sampleBuffer frameRefcon:(StFrameRefcon *)frameRefcon {
    [self processOutputStatus:status infoFlags:infoFlags sampleBuffer:sampleBuffer frameRefcon:frameRefcon];
    [self finishPendingFrame];
}

@end

static void encoder_output_callback(void *outputCallbackRefCon, void *sourceFrameRefCon, OSStatus status,
                                    VTEncodeInfoFlags infoFlags, CMSampleBufferRef sampleBuffer) {
    if (!outputCallbackRefCon) {
        free(sourceFrameRefCon);
        return;
    }
    StEncoder *encoder = (__bridge StEncoder *)outputCallbackRefCon;
    [encoder handleOutputStatus:status infoFlags:infoFlags sampleBuffer:sampleBuffer frameRefcon:sourceFrameRefCon];
}

StHandle st_encoder_new(StHandle queue, const StEncoderConfig *config) {
    @autoreleasepool {
        if (!queue || !config) {
            enc_log("encoder: invalid argument to st_encoder_new");
            return 0;
        }
        StEncoder *encoder = [[StEncoder alloc] initWithQueue:queue config:config];
        if (!encoder) return 0;
        return (StHandle)(uintptr_t)(__bridge_retained void *)encoder;
    }
}

void st_encoder_submit(StHandle encoder, StHandle frame, uint64_t pts_us, uint32_t flags) {
    @autoreleasepool {
        if (!encoder) {
            enc_log("encoder: submit with null encoder");
            return;
        }
        StEncoder *instance = (__bridge StEncoder *)(void *)(uintptr_t)encoder;
        [instance submitFrame:frame pts:pts_us flags:flags];
    }
}

void st_encoder_set_bitrate(StHandle encoder, uint32_t bitrate, uint32_t high_bitrate) {
    @autoreleasepool {
        if (!encoder) {
            enc_log("encoder: set_bitrate with null encoder");
            return;
        }
        StEncoder *instance = (__bridge StEncoder *)(void *)(uintptr_t)encoder;
        [instance setBitrate:bitrate high:high_bitrate];
    }
}

void st_encoder_free(StHandle encoder) {
    @autoreleasepool {
        if (!encoder) return;
        StEncoder *instance = (__bridge_transfer StEncoder *)(void *)(uintptr_t)encoder;
        [instance shutdown];
    }
}
