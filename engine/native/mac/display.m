#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>
#include <math.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>

#include "../platform.h"
#include "mac.h"
#import "../../Sources/CGVirtualDisplayPrivate/include/CGVirtualDisplayPrivate.h"

@interface StMacDisplay : NSObject {
@public
    pthread_mutex_t _lock;
    CGDirectDisplayID _displayID;
    StHandle _queue;
    uint32_t _configuredPixelWidth;
    uint32_t _configuredPixelHeight;
    uint32_t _refreshHz;
    uint32_t _maxRefreshHz;
    double _scale;
    CGVirtualDisplay *_virtualDisplay;
    CGVirtualDisplaySettings *_settings;
}
@end

@implementation StMacDisplay

- (instancetype)init {
    self = [super init];
    if (!self) return nil;
    if (pthread_mutex_init(&_lock, NULL) != 0) return nil;
    return self;
}

- (void)dealloc {
    pthread_mutex_destroy(&_lock);
}

@end

static pthread_mutex_t g_live_lock = PTHREAD_MUTEX_INITIALIZER;
static NSMutableArray<StMacDisplay *> *g_live_displays = nil;
static BOOL g_callback_registered = NO;

static void run_on_main(dispatch_block_t block) {
    if (pthread_main_np() != 0) {
        block();
    } else {
        dispatch_sync(dispatch_get_main_queue(), block);
    }
}

static CGDirectDisplayID display_id(StMacDisplay *display) {
    pthread_mutex_lock(&display->_lock);
    CGDirectDisplayID id = display->_displayID;
    pthread_mutex_unlock(&display->_lock);
    return id;
}

static void display_reconfiguration_callback(CGDirectDisplayID changed_id, CGDisplayChangeSummaryFlags flags, void *userInfo) {
    (void)userInfo;
    if (!(flags & kCGDisplaySetModeFlag) || (flags & kCGDisplayBeginConfigurationFlag)) return;
    dispatch_async(dispatch_get_main_queue(), ^{
        StHandle queue = 0;
        pthread_mutex_lock(&g_live_lock);
        for (StMacDisplay *display in g_live_displays) {
            if (display_id(display) == changed_id) {
                queue = display->_queue;
                break;
            }
        }
        pthread_mutex_unlock(&g_live_lock);
        if (queue) {
            StEvent event = {.kind = ST_EVENT_DISPLAY_CHANGED};
            st_queue_post(queue, &event);
        }
    });
}

static void add_live_display(StMacDisplay *display) {
    pthread_mutex_lock(&g_live_lock);
    if (!g_live_displays) g_live_displays = [NSMutableArray array];
    [g_live_displays addObject:display];
    pthread_mutex_unlock(&g_live_lock);
    if (!g_callback_registered) {
        CGError error = CGDisplayRegisterReconfigurationCallback(display_reconfiguration_callback, NULL);
        if (error == kCGErrorSuccess) {
            g_callback_registered = YES;
        } else {
            st_mac_log("virtual display: CGDisplayRegisterReconfigurationCallback failed (error %d)", (int)error);
        }
    }
}

static void remove_live_display(StMacDisplay *display) {
    pthread_mutex_lock(&g_live_lock);
    if (g_live_displays) {
        for (NSUInteger i = 0; i < g_live_displays.count; i++) {
            if (g_live_displays[i] == display) {
                [g_live_displays removeObjectAtIndex:i];
                break;
            }
        }
    }
    BOOL empty = g_live_displays.count == 0;
    pthread_mutex_unlock(&g_live_lock);
    if (empty && g_callback_registered) {
        CGError error = CGDisplayRemoveReconfigurationCallback(display_reconfiguration_callback, NULL);
        if (error != kCGErrorSuccess) {
            st_mac_log("virtual display: CGDisplayRemoveReconfigurationCallback failed (error %d)", (int)error);
        }
        g_callback_registered = NO;
    }
}

static uint32_t configured_width_for_display_id(CGDirectDisplayID display_id_value) {
    uint32_t width = 0;
    pthread_mutex_lock(&g_live_lock);
    for (StMacDisplay *display in g_live_displays) {
        if (display_id(display) == display_id_value) {
            width = display->_configuredPixelWidth;
            break;
        }
    }
    pthread_mutex_unlock(&g_live_lock);
    return width;
}

static void fill_display_mode(CGDirectDisplayID id, StDisplayMode *out, BOOL is_handle) {
    CGDisplayModeRef mode = CGDisplayCopyDisplayMode(id);
    size_t point_width = mode ? CGDisplayModeGetWidth(mode) : 0;
    size_t point_height = mode ? CGDisplayModeGetHeight(mode) : 0;
    size_t pixel_width = mode ? CGDisplayModeGetPixelWidth(mode) : 0;
    size_t pixel_height = mode ? CGDisplayModeGetPixelHeight(mode) : 0;
    double refresh = mode ? CGDisplayModeGetRefreshRate(mode) : 0;
    if (mode) CGDisplayModeRelease(mode);
    CGRect bounds = CGDisplayBounds(id);
    uint32_t configured_width = 0;
    if (is_handle) {
        pthread_mutex_lock(&g_live_lock);
        for (StMacDisplay *display in g_live_displays) {
            if (display_id(display) == id) {
                configured_width = display->_configuredPixelWidth;
                break;
            }
        }
        pthread_mutex_unlock(&g_live_lock);
    } else {
        configured_width = configured_width_for_display_id(id);
    }
    double scale = 0;
    if (point_width > 0) {
        if (configured_width > 0) {
            scale = (double)configured_width / (double)point_width;
        } else {
            scale = (double)pixel_width / (double)point_width;
        }
    }
    *out = (StDisplayMode){
        .display_id = id,
        .active = CGDisplayIsActive(id) ? 1u : 0u,
        .x = (int32_t)llround(bounds.origin.x),
        .y = (int32_t)llround(bounds.origin.y),
        .point_width = (uint32_t)point_width,
        .point_height = (uint32_t)point_height,
        .pixel_width = (uint32_t)pixel_width,
        .pixel_height = (uint32_t)pixel_height,
        .refresh_hz = refresh,
        .scale = scale,
    };
}

static CGDisplayModeRef find_display_mode(CGDirectDisplayID id, const StDisplayMode *wanted) {
    CFMutableDictionaryRef options = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 0, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    if (!options) return NULL;
    CFDictionarySetValue(options, kCGDisplayShowDuplicateLowResolutionModes, kCFBooleanTrue);
    CFArrayRef modes = CGDisplayCopyAllDisplayModes(id, options);
    CFRelease(options);
    if (!modes) return NULL;

    CGDisplayModeRef best = NULL;
    int best_tier = 0;
    double best_rate_delta = 0;
    CFIndex count = CFArrayGetCount(modes);
    for (CFIndex i = 0; i < count; i++) {
        CGDisplayModeRef mode = (CGDisplayModeRef)CFArrayGetValueAtIndex(modes, i);
        size_t width = CGDisplayModeGetWidth(mode);
        size_t height = CGDisplayModeGetHeight(mode);
        if (width != wanted->point_width || height != wanted->point_height) continue;
        double rate = CGDisplayModeGetRefreshRate(mode);
        double rate_delta = fabs(rate - wanted->refresh_hz);
        BOOL rate_matches = rate_delta <= 1.0;
        BOOL pixel_matches = NO;
        if (wanted->pixel_width > 0 && wanted->pixel_height > 0) {
            pixel_matches = CGDisplayModeGetPixelWidth(mode) == wanted->pixel_width &&
                            CGDisplayModeGetPixelHeight(mode) == wanted->pixel_height;
        }
        int tier = 4;
        if (rate_matches && pixel_matches) tier = 1;
        else if (rate_matches) tier = 2;
        else if (pixel_matches) tier = 3;
        if (!best || tier < best_tier || (tier == best_tier && rate_delta < best_rate_delta)) {
            best = mode;
            best_tier = tier;
            best_rate_delta = rate_delta;
        }
    }
    CGDisplayModeRef result = NULL;
    if (best) result = CGDisplayModeRetain(best);
    CFRelease(modes);
    return result;
}

CGDirectDisplayID st_mac_display_id(StHandle handle) {
    if (!handle) return 0;
    StMacDisplay *display = (__bridge StMacDisplay *)(void *)(uintptr_t)handle;
    return display_id(display);
}

StHandle st_display_create(StHandle queue, const StDisplayRequest *request, const StPointSize *modes, size_t mode_count) {
    if (!queue || !request || !modes || mode_count == 0) {
        st_mac_log("virtual display: invalid create arguments");
        return 0;
    }
    if (request->pixel_width == 0 || request->pixel_height == 0) {
        st_mac_log("virtual display: invalid pixel size %ux%u", request->pixel_width, request->pixel_height);
        return 0;
    }
    if (request->max_pixel_width == 0 || request->max_pixel_height == 0) {
        st_mac_log("virtual display: invalid maximum pixel size %ux%u",
                   request->max_pixel_width, request->max_pixel_height);
        return 0;
    }
    uint32_t refresh_hz = request->refresh_hz > 0 ? request->refresh_hz : 1;
    __block StHandle handle = 0;
    run_on_main(^{
        NSMutableArray<CGVirtualDisplayMode *> *mode_array = [NSMutableArray array];
        for (size_t i = 0; i < mode_count; i++) {
            if (modes[i].width == 0 || modes[i].height == 0) continue;
            CGVirtualDisplayMode *mode = [[CGVirtualDisplayMode alloc] initWithWidth:modes[i].width
                                                                              height:modes[i].height
                                                                         refreshRate:(double)refresh_hz];
            if (mode) [mode_array addObject:mode];
        }
        if (mode_array.count == 0) {
            st_mac_log("virtual display: no usable mode");
            return;
        }

        CGVirtualDisplayDescriptor *descriptor = [[CGVirtualDisplayDescriptor alloc] init];
        descriptor.name = @"Sidetab";
        descriptor.vendorID = 0x5354;
        descriptor.productID = 0x7462;
        descriptor.serialNum = request->serial;
        descriptor.queue = dispatch_get_main_queue();
        descriptor.sizeInMillimeters = CGSizeMake(request->millimeters_wide, request->millimeters_high);
        descriptor.maxPixelsWide = request->max_pixel_width;
        descriptor.maxPixelsHigh = request->max_pixel_height;

        CGVirtualDisplay *created = [[CGVirtualDisplay alloc] initWithDescriptor:descriptor];
        if (!created) {
            st_mac_log("virtual display: CGVirtualDisplay init returned nil");
            return;
        }
        CGVirtualDisplaySettings *settings = [[CGVirtualDisplaySettings alloc] init];
        settings.modes = mode_array;
        // macOS generates the 1x and 2x variants of each point size under this flag.
        settings.hiDPI = 1;
        if (![created applySettings:settings]) {
            st_mac_log("virtual display: applySettings failed");
            return;
        }
        CGDirectDisplayID display_id_value = created.displayID;
        if (display_id_value == 0) {
            st_mac_log("virtual display: CGVirtualDisplay returned display id 0");
            return;
        }
        StMacDisplay *display = [[StMacDisplay alloc] init];
        if (!display) {
            st_mac_log("virtual display: could not allocate display");
            return;
        }
        display->_displayID = display_id_value;
        display->_queue = queue;
        display->_configuredPixelWidth = request->pixel_width;
        display->_configuredPixelHeight = request->pixel_height;
        display->_refreshHz = refresh_hz;
        display->_maxRefreshHz = request->max_refresh_hz;
        display->_scale = request->scale;
        display->_virtualDisplay = created;
        display->_settings = settings;
        add_live_display(display);
        handle = (StHandle)(uintptr_t)(__bridge_retained void *)display;
    });
    return handle;
}

void st_display_destroy(StHandle handle) {
    if (!handle) return;
    StMacDisplay *display = (__bridge StMacDisplay *)(void *)(uintptr_t)handle;
    run_on_main(^{
        remove_live_display(display);
        pthread_mutex_lock(&display->_lock);
        display->_displayID = 0;
        display->_queue = 0;
        pthread_mutex_unlock(&display->_lock);
        display->_virtualDisplay = nil;
        display->_settings = nil;
    });
    StMacDisplay *released = (__bridge_transfer StMacDisplay *)(void *)(uintptr_t)handle;
    (void)released;
}

int32_t st_display_reapply(StHandle handle) {
    if (!handle) {
        st_mac_log("virtual display: reapply with null handle");
        return 0;
    }
    StMacDisplay *display = (__bridge StMacDisplay *)(void *)(uintptr_t)handle;
    __block int32_t result = 0;
    run_on_main(^{
        CGVirtualDisplay *virtual_display = display->_virtualDisplay;
        CGVirtualDisplaySettings *settings = display->_settings;
        if (!virtual_display || !settings) {
            st_mac_log("virtual display: reapply without a display");
            return;
        }
        if ([virtual_display applySettings:settings]) {
            result = 1;
        } else {
            st_mac_log("virtual display: applySettings failed");
        }
    });
    return result;
}

int32_t st_display_mode(StHandle handle, StDisplayMode *out) {
    if (!handle || !out) {
        st_mac_log("virtual display: mode with invalid arguments");
        return 0;
    }
    StMacDisplay *display = (__bridge StMacDisplay *)(void *)(uintptr_t)handle;
    CGDirectDisplayID id = display_id(display);
    if (!id) {
        st_mac_log("virtual display: display is not created");
        return 0;
    }
    CGDisplayModeRef mode = CGDisplayCopyDisplayMode(id);
    if (!mode || CGDisplayModeGetWidth(mode) == 0) {
        if (mode) CGDisplayModeRelease(mode);
        st_mac_log("virtual display: could not read current mode for display %u", id);
        return 0;
    }
    CGDisplayModeRelease(mode);
    fill_display_mode(id, out, YES);
    return 1;
}

int32_t st_display_select(StHandle handle, const StDisplayMode *wanted) {
    if (!handle || !wanted) {
        st_mac_log("virtual display: select with invalid arguments");
        return 0;
    }
    StMacDisplay *display = (__bridge StMacDisplay *)(void *)(uintptr_t)handle;
    __block int32_t result = 0;
    run_on_main(^{
        CGDirectDisplayID id = display_id(display);
        if (!id) {
            st_mac_log("virtual display: display is not created");
            return;
        }
        CGDisplayModeRef mode = find_display_mode(id, wanted);
        if (!mode) {
            st_mac_log("virtual display: no mode matching %ux%u@%.0f",
                       wanted->point_width, wanted->point_height, wanted->refresh_hz);
            return;
        }
        CGDisplayConfigRef config = NULL;
        CGError error = CGBeginDisplayConfiguration(&config);
        if (error != kCGErrorSuccess) {
            st_mac_log("virtual display: could not begin display configuration (error %d)", (int)error);
            CGDisplayModeRelease(mode);
            return;
        }
        CGConfigureDisplayWithDisplayMode(config, id, mode, NULL);
        error = CGCompleteDisplayConfiguration(config, kCGConfigureForSession);
        if (error != kCGErrorSuccess) {
            st_mac_log("virtual display: could not select %zux%zu (error %d)",
                       CGDisplayModeGetWidth(mode), CGDisplayModeGetHeight(mode), (int)error);
        } else {
            result = 1;
        }
        CGDisplayModeRelease(mode);
    });
    return result;
}

int32_t st_display_move(StHandle handle, int32_t x, int32_t y) {
    if (!handle) {
        st_mac_log("virtual display: move with null handle");
        return 0;
    }
    StMacDisplay *display = (__bridge StMacDisplay *)(void *)(uintptr_t)handle;
    __block int32_t result = 0;
    run_on_main(^{
        CGDirectDisplayID id = display_id(display);
        if (!id) {
            st_mac_log("virtual display: display is not created");
            return;
        }
        CGDisplayConfigRef config = NULL;
        CGError error = CGBeginDisplayConfiguration(&config);
        if (error != kCGErrorSuccess) {
            st_mac_log("virtual display: could not begin display configuration (error %d)", (int)error);
            return;
        }
        CGConfigureDisplayOrigin(config, id, x, y);
        error = CGCompleteDisplayConfiguration(config, kCGConfigureForSession);
        if (error != kCGErrorSuccess) {
            st_mac_log("virtual display: could not place display (error %d)", (int)error);
        } else {
            result = 1;
        }
    });
    return result;
}

size_t st_displays(StDisplayMode *out, size_t cap) {
    if (!out && cap > 0) {
        st_mac_log("displays: null output with capacity %zu", cap);
        return 0;
    }
    CGDirectDisplayID ids[32];
    uint32_t count = 0;
    CGError error = CGGetActiveDisplayList(32, ids, &count);
    if (error != kCGErrorSuccess) {
        st_mac_log("displays: CGGetActiveDisplayList failed (error %d)", (int)error);
        return 0;
    }
    if (count > 32) count = 32;
    CGDirectDisplayID ordered[32];
    size_t ordered_count = 0;
    CGDirectDisplayID main_id = CGMainDisplayID();
    for (uint32_t i = 0; i < count; i++) {
        if (ids[i] == main_id) {
            ordered[ordered_count++] = ids[i];
            break;
        }
    }
    for (uint32_t i = 0; i < count; i++) {
        if (ids[i] == main_id) continue;
        ordered[ordered_count++] = ids[i];
    }
    size_t total = 0;
    for (size_t i = 0; i < ordered_count; i++) {
        CGDisplayModeRef mode = CGDisplayCopyDisplayMode(ordered[i]);
        if (!mode || CGDisplayModeGetWidth(mode) == 0) {
            if (mode) CGDisplayModeRelease(mode);
            st_mac_log("displays: could not read mode for display %u", ordered[i]);
            continue;
        }
        CGDisplayModeRelease(mode);
        StDisplayMode value;
        fill_display_mode(ordered[i], &value, NO);
        if (out && total < cap) out[total] = value;
        total++;
    }
    return total;
}

int32_t st_display_driver(uint8_t *detail, size_t cap, size_t *len) {
    (void)detail;
    (void)cap;
    if (len) *len = 0;
    return 1;
}

size_t st_display_driver_dir(uint8_t *out, size_t cap) {
    (void)out;
    (void)cap;
    return 0;
}

int32_t st_display_detach_stale(void) {
    return 0;
}

void st_display_watchdog(const uint8_t *arguments, size_t len) {
    (void)arguments;
    (void)len;
}
