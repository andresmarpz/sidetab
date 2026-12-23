#import "bench_mac.h"

#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreVideo/CoreVideo.h>
#import <Foundation/Foundation.h>
#import <ImageIO/ImageIO.h>
#import <QuartzCore/QuartzCore.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#import <WebKit/WebKit.h>
#import <fcntl.h>
#import <math.h>
#import <signal.h>
#import <stdatomic.h>
#import <stdlib.h>
#import <string.h>
#import <sys/wait.h>
#import <unistd.h>

void bench_draw_prims(const BenchPrim *prims, size_t count, const uint8_t *text, size_t text_len);

typedef struct BenchImage {
    CGImageRef image;
    uint32_t width;
    uint32_t height;
    uint8_t *pixels;
} BenchImage;

@interface BenchView : NSView
@property (nonatomic, assign) BOOL opaqueContent;
@property (nonatomic, strong) NSData *primData;
@property (nonatomic, strong) NSData *textData;
@end

@implementation BenchView
- (BOOL)isOpaque { return self.opaqueContent; }
- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    if (self.primData.length == 0) return;
    size_t count = self.primData.length / sizeof(BenchPrim);
    const BenchPrim *prims = (const BenchPrim *)self.primData.bytes;
    const uint8_t *text = (const uint8_t *)self.textData.bytes;
    size_t text_len = self.textData.length;
    // Draw through the same routine as offscreen renders.
    bench_draw_prims(prims, count, text, text_len);
}
@end

@interface BenchPanel : NSPanel
@end
@implementation BenchPanel
- (BOOL)canBecomeKeyWindow { return NO; }
- (BOOL)canBecomeMainWindow { return NO; }
@end

@interface BenchWebView : WKWebView
@property (nonatomic, strong) WKFrameInfo *benchVideoFrame;
@property (nonatomic, assign) BOOL benchVideoSeen;
@property (nonatomic, strong) id benchHandler;
@end
@implementation BenchWebView
@end

@interface BenchWebHandler : NSObject <WKScriptMessageHandler>
@property (nonatomic, weak) BenchWebView *web;
@end
@implementation BenchWebHandler
- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message {
    (void)userContentController;
    BenchWebView *web = self.web;
    if (!web) return;
    id body = message.body;
    if ([body isKindOfClass:[NSNumber class]]) {
        web.benchVideoSeen = YES;
        if (message.frameInfo) web.benchVideoFrame = message.frameInfo;
    }
}
@end

// Runs in every frame (including the cross-origin YouTube iframe) and reports the video's
// currentTime so Blood can verify playback before it starts measuring.
static NSString *const kBenchVideoProbe =
    @"(function(){"
     "function benchTick(){try{"
     "var vs=document.querySelectorAll('video');"
     "var best=-1;"
     "for(var i=0;i<vs.length;i++){"
     "var v=vs[i];"
     "if(v&&typeof v.currentTime==='number'&&v.currentTime>best){best=v.currentTime;}"
     "}"
     "if(best>=0&&window.webkit&&window.webkit.messageHandlers&&window.webkit.messageHandlers.benchVideo){"
     "window.webkit.messageHandlers.benchVideo.postMessage(best);"
     "}"
     "}catch(e){}}"
     "setInterval(benchTick,100);"
     "document.addEventListener('DOMContentLoaded',benchTick);"
     "benchTick();"
     "})();";

static NSMutableArray<NSWindow *> *g_windows = nil;
static CVDisplayLinkRef g_link = NULL;
static dispatch_source_t g_timer = NULL;
static _Atomic uint64_t g_timer_gen = 0;
static _Atomic bool g_timer_active = false;
static bool g_tick_pending = false;
static dispatch_source_t g_sig_source = nil;
static bool g_mouse_down = false;
static bool g_has_saved_mouse = false;
static CGPoint g_saved_mouse = {0.0, 0.0};
static int32_t g_inited = 0;

static NSColor *bench_color(BenchColor c) {
    switch (c.space) {
        case BENCH_COLOR_RGB:
            return [NSColor colorWithCalibratedRed:c.r green:c.g blue:c.b alpha:c.a];
        case BENCH_COLOR_WHITE:
            return [NSColor colorWithCalibratedWhite:c.r alpha:c.a];
        case BENCH_COLOR_HSB:
            return [NSColor colorWithCalibratedHue:c.r saturation:c.g brightness:c.b alpha:c.a];
        case BENCH_COLOR_SYSTEM:
            switch (c.system_code) {
                case BENCH_SYS_WHITE: return [NSColor whiteColor];
                case BENCH_SYS_BLACK: return [NSColor blackColor];
                case BENCH_SYS_GRAY: return [NSColor grayColor];
                case BENCH_SYS_RED: return [NSColor systemRedColor];
                case BENCH_SYS_ORANGE: return [NSColor systemOrangeColor];
                case BENCH_SYS_GREEN: return [NSColor systemGreenColor];
                case BENCH_SYS_BLUE: return [NSColor systemBlueColor];
                case BENCH_SYS_PURPLE: return [NSColor systemPurpleColor];
                case BENCH_SYS_PINK: return [NSColor systemPinkColor];
                case BENCH_SYS_YELLOW: return [NSColor systemYellowColor];
                case BENCH_SYS_CYAN: return [NSColor systemCyanColor];
                default: return [NSColor blackColor];
            }
        default:
            return [NSColor colorWithCalibratedRed:c.r green:c.g blue:c.b alpha:c.a];
    }
}

static NSMutableDictionary *g_font_cache = nil;

static NSFont *bench_font(const BenchPrim *p) {
    if (!g_font_cache) g_font_cache = [NSMutableDictionary dictionary];
    double raw_size = p->font_size > 0.0 ? p->font_size : 12.0;
    uint64_t bits = 0;
    memcpy(&bits, &raw_size, sizeof(bits));
    NSString *key = [NSString stringWithFormat:@"%u/%u/%llx", p->font_kind, p->font_weight,
                                               (unsigned long long)bits];
    NSFont *cached = g_font_cache[key];
    if (cached) return cached;
    CGFloat size = (CGFloat)raw_size;
    NSFontWeight weight = NSFontWeightRegular;
    if (p->font_weight == BENCH_WEIGHT_SEMIBOLD) weight = NSFontWeightSemibold;
    else if (p->font_weight == BENCH_WEIGHT_BOLD) weight = NSFontWeightBold;
    NSFont *result = nil;
    switch (p->font_kind) {
        case BENCH_FONT_MONO:
            result = [NSFont monospacedSystemFontOfSize:size weight:weight];
            break;
        case BENCH_FONT_MENLO_BOLD: {
            NSFont *f = [NSFont fontWithName:@"Menlo-Bold" size:size];
            result = f ?: [NSFont boldSystemFontOfSize:size];
            break;
        }
        case BENCH_FONT_SYSTEM_BOLD:
            result = [NSFont boldSystemFontOfSize:size];
            break;
        default:
            result = [NSFont systemFontOfSize:size weight:weight];
            break;
    }
    if (result) g_font_cache[key] = result;
    return result;
}

void bench_draw_prims(const BenchPrim *prims, size_t count, const uint8_t *text,
                      size_t text_len) {
    for (size_t i = 0; i < count; i++) {
        const BenchPrim *p = &prims[i];
        NSRect rect = NSMakeRect((CGFloat)p->rect.x, (CGFloat)p->rect.y, (CGFloat)p->rect.width,
                                 (CGFloat)p->rect.height);
        switch (p->kind) {
            case BENCH_PRIM_FILL_RECT: {
                [bench_color(p->colors[0]) setFill];
                NSRectFillUsingOperation(rect, NSCompositingOperationSourceOver);
                break;
            }
            case BENCH_PRIM_GRADIENT_RECT: {
                NSMutableArray<NSColor *> *colors = [NSMutableArray arrayWithCapacity:4];
                for (int c = 0; c < 4; c++) [colors addObject:bench_color(p->colors[c])];
                NSGradient *grad = [[NSGradient alloc] initWithColors:colors];
                if (grad) [grad drawInRect:rect angle:(CGFloat)p->p0];
                break;
            }
            case BENCH_PRIM_ROUNDED_RECT: {
                NSBezierPath *path = [NSBezierPath bezierPathWithRoundedRect:rect
                                                                     xRadius:(CGFloat)p->radius
                                                                     yRadius:(CGFloat)p->radius];
                if (p->flags & 1u) {
                    [bench_color(p->colors[0]) setFill];
                    [path fill];
                }
                if (p->flags & 2u) {
                    [bench_color(p->colors[1]) setStroke];
                    path.lineWidth = (CGFloat)(p->line_width > 0.0 ? p->line_width : 1.0);
                    [path stroke];
                }
                break;
            }
            case BENCH_PRIM_STROKE_RECT: {
                NSBezierPath *path = [NSBezierPath bezierPathWithRect:rect];
                path.lineWidth = (CGFloat)(p->line_width > 0.0 ? p->line_width : 1.0);
                [bench_color(p->colors[0]) setStroke];
                [path stroke];
                break;
            }
            case BENCH_PRIM_LINE: {
                NSBezierPath *path = [NSBezierPath bezierPath];
                path.lineWidth = (CGFloat)(p->line_width > 0.0 ? p->line_width : 1.0);
                [path moveToPoint:NSMakePoint((CGFloat)p->rect.x, (CGFloat)p->rect.y)];
                [path lineToPoint:NSMakePoint((CGFloat)p->rect.width, (CGFloat)p->rect.height)];
                [bench_color(p->colors[0]) setStroke];
                [path stroke];
                break;
            }
            case BENCH_PRIM_OVAL_FILL: {
                NSBezierPath *path = [NSBezierPath bezierPathWithOvalInRect:rect];
                [bench_color(p->colors[0]) setFill];
                [path fill];
                break;
            }
            case BENCH_PRIM_ARC_STROKE: {
                NSBezierPath *path = [NSBezierPath bezierPath];
                [path appendBezierPathWithArcWithCenter:NSMakePoint((CGFloat)p->rect.x, (CGFloat)p->rect.y)
                                                 radius:(CGFloat)p->rect.width
                                             startAngle:(CGFloat)p->p0
                                               endAngle:(CGFloat)p->p1];
                path.lineWidth = (CGFloat)(p->line_width > 0.0 ? p->line_width : 1.0);
                if (p->flags & 1u) path.lineCapStyle = NSLineCapStyleRound;
                [bench_color(p->colors[0]) setStroke];
                [path stroke];
                break;
            }
            case BENCH_PRIM_TEXT: {
                if (p->text_len == 0 || !text) break;
                size_t off = p->text_offset;
                size_t len = p->text_len;
                if (off > text_len || len > text_len - off) break;
                NSString *s = [[NSString alloc] initWithBytes:(text + off)
                                                       length:len
                                                     encoding:NSUTF8StringEncoding];
                if (!s) break;
                NSDictionary *attrs = @{
                    NSFontAttributeName : bench_font(p),
                    NSForegroundColorAttributeName : bench_color(p->colors[0]),
                };
                [s drawAtPoint:NSMakePoint((CGFloat)p->rect.x, (CGFloat)p->rect.y)
                withAttributes:attrs];
                break;
            }
            case BENCH_PRIM_IMAGE: {
                BenchImage *img = (BenchImage *)(uintptr_t)p->image_handle;
                if (!img || !img->image) break;
                NSImage *nsimg = [[NSImage alloc] initWithCGImage:img->image
                                                             size:NSMakeSize((CGFloat)img->width,
                                                                             (CGFloat)img->height)];
                [nsimg drawInRect:rect
                         fromRect:NSZeroRect
                        operation:NSCompositingOperationCopy
                         fraction:1.0
                   respectFlipped:NO
                            hints:nil];
                break;
            }
            default:
                break;
        }
    }
}

static void bench_drain_events(void) {
    for (;;) {
        NSEvent *ev = [NSApp nextEventMatchingMask:NSEventMaskAny
                                         untilDate:[NSDate distantPast]
                                            inMode:NSDefaultRunLoopMode
                                           dequeue:YES];
        if (!ev) break;
        [NSApp sendEvent:ev];
    }
}

static void bench_pump(CFTimeInterval seconds) {
    CFAbsoluteTime deadline = CFAbsoluteTimeGetCurrent() + seconds;
    for (;;) {
        CFAbsoluteTime now = CFAbsoluteTimeGetCurrent();
        if (now >= deadline) break;
        CFTimeInterval slice = deadline - now;
        if (slice > 0.01) slice = 0.01;
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, slice, false);
        bench_drain_events();
    }
}

static void bench_close_window(NSWindow *win) {
    if (!win) return;
    [win orderOut:nil];
    [win close];
}

static void bench_restore_mouse_at(CGPoint pt) {
    if (g_mouse_down) {
        g_mouse_down = false;
        CGEventRef up = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseUp, pt, kCGMouseButtonLeft);
        if (up) {
            CGEventPost(kCGHIDEventTap, up);
            CFRelease(up);
        }
    }
    if (g_has_saved_mouse) {
        g_has_saved_mouse = false;
        usleep(15000);
        CGEventRef move =
            CGEventCreateMouseEvent(NULL, kCGEventMouseMoved, g_saved_mouse, kCGMouseButtonLeft);
        if (move) {
            CGEventPost(kCGHIDEventTap, move);
            CFRelease(move);
        }
    }
}

void bench_cleanup(void) {
    bench_timer_stop();
    CGEventRef cur = CGEventCreate(NULL);
    CGPoint pt = cur ? CGEventGetLocation(cur) : CGPointZero;
    if (cur) CFRelease(cur);
    bench_restore_mouse_at(pt);
    if (g_windows) {
        NSArray<NSWindow *> *copy = [g_windows copy];
        for (NSWindow *win in copy) bench_close_window(win);
        [g_windows removeAllObjects];
    }
}

int32_t bench_init(void) {
    if (g_inited) return 1;
    @autoreleasepool {
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        g_windows = [NSMutableArray array];
        signal(SIGINT, SIG_IGN);
        g_sig_source = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0,
                                              dispatch_get_main_queue());
        dispatch_source_set_event_handler(g_sig_source, ^{
            bench_cleanup();
            exit(130);
        });
        dispatch_resume(g_sig_source);
    }
    g_inited = 1;
    return 1;
}

int32_t bench_find_sidetab_display(BenchDisplay *out) {
    if (!out) return 0;
    @autoreleasepool {
        NSArray<NSScreen *> *screens = [NSScreen screens];
        if (screens.count == 0) return 0;
        CGDirectDisplayID main_id = CGMainDisplayID();
        double primary_h = (double)CGRectGetHeight(CGDisplayBounds(main_id));
        CGDirectDisplayID ids[16];
        uint32_t active_count = 0;
        memset(ids, 0, sizeof(ids));
        if (CGGetActiveDisplayList(16, ids, &active_count) != kCGErrorSuccess) active_count = 0;
        if (active_count > 16) active_count = 16;
        for (NSScreen *screen in screens) {
            if ([screen.localizedName rangeOfString:@"sidetab"
                                         options:NSCaseInsensitiveSearch].location == NSNotFound) {
                continue;
            }
            NSNumber *num = screen.deviceDescription[@"NSScreenNumber"];
            CGDirectDisplayID did = num ? (CGDirectDisplayID)num.unsignedIntValue : 0;
            uint32_t idx = 1;
            for (uint32_t i = 0; i < active_count; i++) {
                if (ids[i] == did) {
                    idx = i + 1;
                    break;
                }
            }
            NSRect frame = screen.frame;
            CGRect bounds = CGDisplayBounds(did);
            out->display_id = did;
            out->capture_index = idx;
            out->x = frame.origin.x;
            out->y = frame.origin.y;
            out->width = frame.size.width;
            out->height = frame.size.height;
            out->cg_x = bounds.origin.x;
            out->cg_y = bounds.origin.y;
            out->cg_width = bounds.size.width;
            out->cg_height = bounds.size.height;
            out->primary_height = primary_h;
            return 1;
        }
    }
    return 0;
}

int32_t bench_now_us(uint64_t *out) {
    if (!out) return 0;
    *out = (uint64_t)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1000u;
    return 1;
}

uint64_t bench_panel_create(double x, double y, double width, double height, uint32_t style,
                            uint32_t level, uint32_t has_shadow) {
    NSWindow *win = nil;
    @autoreleasepool {
        NSRect content = NSMakeRect((CGFloat)x, (CGFloat)y, (CGFloat)width, (CGFloat)height);
        if (style & 1u) {
            win = [[NSPanel alloc] initWithContentRect:content
                                             styleMask:(NSWindowStyleMaskTitled |
                                                        NSWindowStyleMaskNonactivatingPanel)
                                               backing:NSBackingStoreBuffered
                                                 defer:NO];
        } else {
            win = [[BenchPanel alloc] initWithContentRect:content
                                                styleMask:(NSWindowStyleMaskBorderless |
                                                           NSWindowStyleMaskNonactivatingPanel)
                                                  backing:NSBackingStoreBuffered
                                                    defer:NO];
        }
        if (!win) return 0;
        win.releasedWhenClosed = NO;
        win.hidesOnDeactivate = NO;
        win.hasShadow = has_shadow != 0u;
        if (level == 1u) win.level = NSFloatingWindowLevel;
        else if (level == 2u) win.level = NSStatusWindowLevel;
        if (style & 2u) {
            win.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces |
                                     NSWindowCollectionBehaviorStationary;
        }
        BenchView *view = [[BenchView alloc] initWithFrame:NSMakeRect(0, 0, (CGFloat)width, (CGFloat)height)];
        view.opaqueContent = YES;
        view.primData = [NSData data];
        view.textData = [NSData data];
        win.contentView = view;
        [win setFrameOrigin:NSMakePoint((CGFloat)x, (CGFloat)y)];
        [g_windows addObject:win];
        return (uint64_t)(uintptr_t)(__bridge_retained void *)win;
    }
}

static NSWindow *bench_window(uint64_t panel) {
    if (!panel) return nil;
    return (__bridge NSWindow *)(void *)(uintptr_t)panel;
}

void bench_panel_show(uint64_t panel) {
    NSWindow *win = bench_window(panel);
    if (!win) return;
    [win orderFrontRegardless];
}

void bench_panel_set_origin(uint64_t panel, double x, double y) {
    NSWindow *win = bench_window(panel);
    if (!win) return;
    [win setFrameOrigin:NSMakePoint((CGFloat)x, (CGFloat)y)];
}

int32_t bench_panel_frame(uint64_t panel, BenchRect *out) {
    NSWindow *win = bench_window(panel);
    if (!win || !out) return 0;
    NSRect f = win.frame;
    out->x = (double)f.origin.x;
    out->y = (double)f.origin.y;
    out->width = (double)f.size.width;
    out->height = (double)f.size.height;
    return 1;
}

void bench_panel_set_title(uint64_t panel, const uint8_t *title, size_t title_len) {
    NSWindow *win = bench_window(panel);
    if (!win || !title) return;
    @autoreleasepool {
        NSString *s = [[NSString alloc] initWithBytes:title
                                               length:title_len
                                             encoding:NSUTF8StringEncoding];
        if (s) win.title = s;
    }
}

void bench_panel_draw(uint64_t panel, const BenchPrim *prims, size_t prim_count,
                      const uint8_t *text, size_t text_len) {
    NSWindow *win = bench_window(panel);
    if (!win) return;
    @autoreleasepool {
        BenchView *view = (BenchView *)win.contentView;
        if (![view isKindOfClass:[BenchView class]]) return;
        view.primData = prims && prim_count ? [NSData dataWithBytes:prims
                                                            length:prim_count * sizeof(BenchPrim)]
                                            : [NSData data];
        view.textData = text && text_len ? [NSData dataWithBytes:text length:text_len] : [NSData data];
        view.needsDisplay = YES;
    }
}

void bench_panel_close(uint64_t panel) {
    if (!panel) return;
    NSWindow *win = (__bridge_transfer NSWindow *)(void *)(uintptr_t)panel;
    if (g_windows) [g_windows removeObjectIdenticalTo:win];
    bench_close_window(win);
}

int32_t bench_panel_set_html(uint64_t panel, const uint8_t *html, size_t html_len,
                             const uint8_t *base_url, size_t base_url_len) {
    NSWindow *win = bench_window(panel);
    if (!win || !html || html_len == 0 || !base_url || base_url_len == 0) return 0;
    @autoreleasepool {
        NSString *html_str = [[NSString alloc] initWithBytes:html
                                                      length:html_len
                                                    encoding:NSUTF8StringEncoding];
        NSString *base_str = [[NSString alloc] initWithBytes:base_url
                                                      length:base_url_len
                                                    encoding:NSUTF8StringEncoding];
        if (!html_str || !base_str) return 0;
        NSURL *url = [NSURL URLWithString:base_str];
        if (!url) return 0;
        WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
        config.mediaTypesRequiringUserActionForPlayback = WKAudiovisualMediaTypeNone;
        WKUserContentController *ucc = [[WKUserContentController alloc] init];
        WKUserScript *probe = [[WKUserScript alloc]
            initWithSource:kBenchVideoProbe
             injectionTime:WKUserScriptInjectionTimeAtDocumentStart
          forMainFrameOnly:NO];
        [ucc addUserScript:probe];
        BenchWebHandler *handler = [[BenchWebHandler alloc] init];
        [ucc addScriptMessageHandler:handler name:@"benchVideo"];
        config.userContentController = ucc;
        NSRect bounds = win.contentView ? win.contentView.bounds
                                        : NSMakeRect(0, 0, win.frame.size.width, win.frame.size.height);
        BenchWebView *web = [[BenchWebView alloc] initWithFrame:bounds configuration:config];
        handler.web = web;
        web.benchHandler = handler;
        web.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        [web loadHTMLString:html_str baseURL:url];
        win.contentView = web;
        return 1;
    }
}

double bench_panel_eval_number(uint64_t panel, const uint8_t *script, size_t script_len) {
    NSWindow *win = bench_window(panel);
    if (!win || !script || script_len == 0) return -1000.0;
    if (![win.contentView isKindOfClass:[BenchWebView class]]) return -1000.0;
    BenchWebView *web = (BenchWebView *)win.contentView;
    @autoreleasepool {
        NSString *js = [[NSString alloc] initWithBytes:script
                                                length:script_len
                                              encoding:NSUTF8StringEncoding];
        if (!js) return -1000.0;
        typedef struct {
            bool done;
            int32_t status;
            double value;
        } BenchEvalState;
        BenchEvalState *state = (BenchEvalState *)calloc(1, sizeof(BenchEvalState));
        if (!state) return -1000.0;
        void (^handler)(id, NSError *) = ^(id result, NSError *error) {
            if (error) {
                state->status = -1002;
            } else if ([result isKindOfClass:[NSNumber class]]) {
                state->status = 1;
                state->value = [(NSNumber *)result doubleValue];
            } else {
                state->status = -1003;
            }
            state->done = true;
        };
        WKFrameInfo *frame = web.benchVideoSeen ? web.benchVideoFrame : nil;
        if (frame) {
            [web evaluateJavaScript:js
                            inFrame:frame
                     inContentWorld:WKContentWorld.pageWorld
                  completionHandler:handler];
        } else {
            [web evaluateJavaScript:js completionHandler:handler];
        }
        CFAbsoluteTime deadline = CFAbsoluteTimeGetCurrent() + 5.0;
        while (!state->done && CFAbsoluteTimeGetCurrent() < deadline) {
            CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.01, false);
            bench_drain_events();
        }
        if (!state->done) {
            // A late completion may still write to state; leave it allocated.
            return -1001.0;
        }
        int32_t status = state->status;
        double value = state->value;
        free(state);
        if (status == 1) return value;
        return status == -1002 ? -1002.0 : -1003.0;
    }
}

static void bench_set_tick(uint64_t gen) {
    if (!atomic_load(&g_timer_active)) return;
    if (gen != atomic_load(&g_timer_gen)) return;
    g_tick_pending = true;
    CFRunLoopStop(CFRunLoopGetMain());
}

int32_t bench_timer_start(uint32_t display_id) {
    bench_timer_stop();
    uint64_t gen = atomic_fetch_add(&g_timer_gen, 1u) + 1u;
    g_tick_pending = false;
    atomic_store(&g_timer_active, true);
    CVDisplayLinkRef link = NULL;
    if (CVDisplayLinkCreateWithCGDisplay((CGDirectDisplayID)display_id, &link) == kCVReturnSuccess &&
        link) {
        CVDisplayLinkSetOutputHandler(link, ^(CVDisplayLinkRef l, const CVTimeStamp *inNow,
                                              const CVTimeStamp *inOutputTime,
                                              CVOptionFlags flagsIn, CVOptionFlags *flagsOut) {
            (void)l;
            (void)inNow;
            (void)inOutputTime;
            (void)flagsIn;
            (void)flagsOut;
            dispatch_async(dispatch_get_main_queue(), ^{
                bench_set_tick(gen);
            });
            return kCVReturnSuccess;
        });
        g_link = link;
        if (CVDisplayLinkStart(link) == kCVReturnSuccess) return 1;
        CVDisplayLinkStop(link);
        CFRelease(link);
        g_link = NULL;
    }
    dispatch_source_t timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0,
                                                     dispatch_get_main_queue());
    if (!timer) return 0;
    dispatch_source_set_timer(timer, DISPATCH_TIME_NOW, 16667ull * 1000ull, 0);
    dispatch_source_set_event_handler(timer, ^{
        bench_set_tick(gen);
    });
    dispatch_resume(timer);
    g_timer = timer;
    return 1;
}

void bench_timer_stop(void) {
    atomic_store(&g_timer_active, false);
    atomic_fetch_add(&g_timer_gen, 1u);
    if (g_link) {
        CVDisplayLinkStop(g_link);
        CFRelease(g_link);
        g_link = NULL;
    }
    if (g_timer) {
        dispatch_source_cancel(g_timer);
        g_timer = NULL;
    }
    g_tick_pending = false;
}

int32_t bench_wait_tick(void) {
    while (!g_tick_pending) {
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.05, false);
        bench_drain_events();
    }
    g_tick_pending = false;
    bench_drain_events();
    return 1;
}

void bench_wait_ms(uint32_t millis) {
    bench_pump((CFTimeInterval)millis / 1000.0);
}

void bench_mouse_snapshot(void) {
    CGEventRef ev = CGEventCreate(NULL);
    if (!ev) return;
    g_saved_mouse = CGEventGetLocation(ev);
    CFRelease(ev);
    g_has_saved_mouse = true;
}

void bench_drag_begin(double x, double y) {
    CGPoint pt = CGPointMake((CGFloat)x, (CGFloat)y);
    CGEventRef move = CGEventCreateMouseEvent(NULL, kCGEventMouseMoved, pt, kCGMouseButtonLeft);
    if (move) {
        CGEventPost(kCGHIDEventTap, move);
        CFRelease(move);
    }
    usleep(20000);
    CGEventRef down = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseDown, pt, kCGMouseButtonLeft);
    if (down) {
        CGEventPost(kCGHIDEventTap, down);
        CFRelease(down);
    }
    g_mouse_down = true;
}

void bench_drag_move(double x, double y) {
    CGPoint pt = CGPointMake((CGFloat)x, (CGFloat)y);
    CGEventRef ev = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseDragged, pt, kCGMouseButtonLeft);
    if (ev) {
        CGEventPost(kCGHIDEventTap, ev);
        CFRelease(ev);
    }
}

void bench_mouse_move(double x, double y) {
    CGPoint pt = CGPointMake((CGFloat)x, (CGFloat)y);
    CGEventRef ev = CGEventCreateMouseEvent(NULL, kCGEventMouseMoved, pt, kCGMouseButtonLeft);
    if (ev) {
        CGEventPost(kCGHIDEventTap, ev);
        CFRelease(ev);
    }
}

void bench_mouse_release(double x, double y) {
    bench_restore_mouse_at(CGPointMake((CGFloat)x, (CGFloat)y));
}

void bench_mouse_cleanup(void) {
    CGEventRef cur = CGEventCreate(NULL);
    CGPoint pt = cur ? CGEventGetLocation(cur) : CGPointZero;
    if (cur) CFRelease(cur);
    bench_restore_mouse_at(pt);
}

uint64_t bench_image_open(const uint8_t *path, size_t path_len) {
    if (!path || path_len == 0) return 0;
    @autoreleasepool {
        NSString *s = [[NSString alloc] initWithBytes:path
                                               length:path_len
                                             encoding:NSUTF8StringEncoding];
        if (!s) return 0;
        NSURL *url = [NSURL fileURLWithPath:s];
        CGImageSourceRef src = CGImageSourceCreateWithURL((__bridge CFURLRef)url, NULL);
        if (!src) return 0;
        CGImageRef img = CGImageSourceCreateImageAtIndex(src, 0, NULL);
        CFRelease(src);
        if (!img) return 0;
        size_t w = CGImageGetWidth(img);
        size_t h = CGImageGetHeight(img);
        if (w == 0 || h == 0 || w > 16384 || h > 16384 || w * h > 100000000ull) {
            CGImageRelease(img);
            return 0;
        }
        uint8_t *pixels = (uint8_t *)calloc(w * h * 4ull, 1);
        if (!pixels) {
            CGImageRelease(img);
            return 0;
        }
        CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
        CGContextRef ctx = cs ? CGBitmapContextCreate(pixels, w, h, 8, w * 4ull, cs,
                                                      (CGBitmapInfo)kCGImageAlphaNoneSkipLast)
                              : NULL;
        if (!ctx) {
            if (cs) CGColorSpaceRelease(cs);
            free(pixels);
            CGImageRelease(img);
            return 0;
        }
        CGContextDrawImage(ctx, CGRectMake(0, 0, (CGFloat)w, (CGFloat)h), img);
        CGContextRelease(ctx);
        CGColorSpaceRelease(cs);
        BenchImage *bi = (BenchImage *)calloc(1, sizeof(BenchImage));
        if (!bi) {
            free(pixels);
            CGImageRelease(img);
            return 0;
        }
        bi->image = img;
        bi->width = (uint32_t)w;
        bi->height = (uint32_t)h;
        bi->pixels = pixels;
        return (uint64_t)(uintptr_t)bi;
    }
}

uint32_t bench_image_width(uint64_t image) {
    BenchImage *bi = (BenchImage *)(uintptr_t)image;
    return bi ? bi->width : 0u;
}

uint32_t bench_image_height(uint64_t image) {
    BenchImage *bi = (BenchImage *)(uintptr_t)image;
    return bi ? bi->height : 0u;
}

int32_t bench_image_copy_pixels(uint64_t image, uint8_t *out, size_t cap) {
    BenchImage *bi = (BenchImage *)(uintptr_t)image;
    if (!bi || !out) return 0;
    size_t need = (size_t)bi->width * (size_t)bi->height * 4u;
    if (cap < need) return 0;
    memcpy(out, bi->pixels, need);
    return 1;
}

void bench_image_close(uint64_t image) {
    BenchImage *bi = (BenchImage *)(uintptr_t)image;
    if (!bi) return;
    if (bi->image) CGImageRelease(bi->image);
    free(bi->pixels);
    free(bi);
}

int32_t bench_capture_display_png(uint32_t display_index, const uint8_t *path, size_t path_len) {
    if (!path || path_len == 0) return 0;
    @autoreleasepool {
        NSString *s = [[NSString alloc] initWithBytes:path
                                               length:path_len
                                             encoding:NSUTF8StringEncoding];
        if (!s) return 0;
        char idx[16];
        snprintf(idx, sizeof(idx), "%u", display_index);
        pid_t pid = fork();
        if (pid < 0) return 0;
        if (pid == 0) {
            int fd = open("/dev/null", O_WRONLY);
            if (fd >= 0) {
                dup2(fd, STDOUT_FILENO);
                close(fd);
            }
            execl("/usr/sbin/screencapture", "screencapture", "-x", "-D", idx,
                  s.fileSystemRepresentation, (char *)NULL);
            _exit(127);
        }
        int status = 0;
        while (waitpid(pid, &status, 0) < 0) {
            if (errno != EINTR) return 0;
        }
        return (WIFEXITED(status) && WEXITSTATUS(status) == 0) ? 1 : 0;
    }
}

double bench_measure_text(const uint8_t *text, size_t text_len, uint32_t font_kind,
                          uint32_t font_weight, double font_size) {
    if (!text || text_len == 0) return 0.0;
    @autoreleasepool {
        NSString *s = [[NSString alloc] initWithBytes:text
                                               length:text_len
                                             encoding:NSUTF8StringEncoding];
        if (!s) return 0.0;
        BenchPrim p;
        memset(&p, 0, sizeof(p));
        p.font_kind = font_kind;
        p.font_weight = font_weight;
        p.font_size = font_size;
        NSDictionary *attrs = @{NSFontAttributeName : bench_font(&p)};
        NSSize sz = [s sizeWithAttributes:attrs];
        return (double)sz.width;
    }
}

int32_t bench_render_png(uint32_t width_pt, uint32_t height_pt, double scale,
                         const BenchPrim *prims, size_t prim_count, const uint8_t *text,
                         size_t text_len, const uint8_t *path, size_t path_len) {
    if (width_pt == 0 || height_pt == 0 || !path || path_len == 0) return 0;
    if (scale <= 0.0) scale = 1.0;
    @autoreleasepool {
        uint32_t pw = (uint32_t)llround((double)width_pt * scale);
        uint32_t ph = (uint32_t)llround((double)height_pt * scale);
        if (pw == 0 || ph == 0) return 0;
        NSBitmapImageRep *rep = [[NSBitmapImageRep alloc]
            initWithBitmapDataPlanes:NULL
                          pixelsWide:pw
                          pixelsHigh:ph
                       bitsPerSample:8
                     samplesPerPixel:4
                            hasAlpha:YES
                            isPlanar:NO
                      colorSpaceName:NSDeviceRGBColorSpace
                         bytesPerRow:0
                        bitsPerPixel:0];
        if (!rep) return 0;
        rep.size = NSMakeSize((CGFloat)width_pt, (CGFloat)height_pt);
        NSGraphicsContext *ctx = [NSGraphicsContext graphicsContextWithBitmapImageRep:rep];
        if (!ctx) return 0;
        [NSGraphicsContext saveGraphicsState];
        [NSGraphicsContext setCurrentContext:ctx];
        if (scale != 1.0) {
            CGContextScaleCTM([[NSGraphicsContext currentContext] CGContext], (CGFloat)scale,
                              (CGFloat)scale);
        }
        bench_draw_prims(prims, prim_count, text, text_len);
        [NSGraphicsContext restoreGraphicsState];
        NSData *png = [rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
        if (!png) return 0;
        NSString *s = [[NSString alloc] initWithBytes:path
                                               length:path_len
                                             encoding:NSUTF8StringEncoding];
        if (!s) return 0;
        return [png writeToFile:s atomically:YES] ? 1 : 0;
    }
}
