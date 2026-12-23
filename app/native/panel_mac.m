// macOS side of app/native/panel.h: NSStatusItem icon and menu, SMAppService login item, and
// the app's main window focus/minimize. Build with -fobjc-arc and macOS 14 or later.
#import <AppKit/AppKit.h>
#import <ServiceManagement/ServiceManagement.h>
#include <dispatch/dispatch.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "panel.h"
#include "panel_icon.h"

extern void st_log(const uint8_t *text, size_t len);

static void sp_logf(const char *fmt, ...) {
    char line[512];
    va_list args;
    va_start(args, fmt);
    int written = vsnprintf(line, sizeof line, fmt, args);
    va_end(args);
    if (written <= 0) return;
    size_t len = (size_t)written < sizeof line ? (size_t)written : sizeof line - 1;
    st_log((const uint8_t *)line, len);
}

// ---- Events and wake pipe ------------------------------------------------------------------

typedef struct SpEventQueue {
    SpEvent *items;
    size_t capacity, head, count;
} SpEventQueue;

static SpEventQueue gEvents;

static int sp_events_push(uint32_t kind, uint32_t value) {
    if (gEvents.count == gEvents.capacity) {
        size_t next = gEvents.capacity ? gEvents.capacity * 2 : 64;
        if (next < gEvents.capacity || next > SIZE_MAX / sizeof(SpEvent)) return 0;
        SpEvent *items = calloc(next, sizeof(SpEvent));
        if (!items) return 0;
        for (size_t i = 0; i < gEvents.count; i++) {
            items[i] = gEvents.items[(gEvents.head + i) % gEvents.capacity];
        }
        free(gEvents.items);
        gEvents.items = items;
        gEvents.capacity = next;
        gEvents.head = 0;
    }
    gEvents.items[(gEvents.head + gEvents.count) % gEvents.capacity] = (SpEvent){kind, value};
    gEvents.count++;
    return 1;
}

static int gWakeRead = -1;
static int gWakeWrite = -1;
static int gWakeTried = 0;

static void sp_wake_pipe_ensure(void) {
    if (gWakeTried) return;
    gWakeTried = 1;
    int fds[2];
    if (pipe(fds) != 0) {
        sp_logf("panel: pipe failed: %s (%d)", strerror(errno), errno);
        return;
    }
    for (int i = 0; i < 2; i++) {
        if (fcntl(fds[i], F_SETFL, O_NONBLOCK) != 0 || fcntl(fds[i], F_SETFD, FD_CLOEXEC) != 0) {
            sp_logf("panel: fcntl wake pipe failed: %s (%d)", strerror(errno), errno);
            close(fds[0]);
            close(fds[1]);
            return;
        }
    }
    gWakeRead = fds[0];
    gWakeWrite = fds[1];
}

static void sp_wake_pipe_signal(void) {
    sp_wake_pipe_ensure();
    if (gWakeWrite < 0) return;
    char byte = 1;
    for (;;) {
        ssize_t n = write(gWakeWrite, &byte, 1);
        if (n == 1) return;
        if (n < 0 && errno == EINTR) continue;
        // A full pipe is already readable; one byte is the whole message.
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) return;
        int err = errno;
        sp_logf("panel: wake pipe write failed: %s (%d)", strerror(err), err);
        return;
    }
}

static void sp_wake_pipe_drain(void) {
    if (gWakeRead < 0) return;
    char buf[64];
    for (;;) {
        ssize_t n = read(gWakeRead, buf, sizeof buf);
        if (n > 0) continue;
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) return;
        if (n == 0) return;
        int err = errno;
        sp_logf("panel: wake pipe read failed: %s (%d)", strerror(err), err);
        return;
    }
}

static void sp_post_event(uint32_t kind, uint32_t value) {
    if (!sp_events_push(kind, value)) {
        sp_logf("panel: event queue out of memory");
        return;
    }
    sp_wake_pipe_signal();
}

int32_t sp_next_event(SpEvent *out) {
    if (!out) {
        sp_logf("panel: sp_next_event: null out");
        return 0;
    }
    if (gEvents.count == 0) {
        sp_wake_pipe_drain();
        return 0;
    }
    *out = gEvents.items[gEvents.head];
    gEvents.head = (gEvents.head + 1) % gEvents.capacity;
    gEvents.count--;
    if (gEvents.count == 0) sp_wake_pipe_drain();
    return 1;
}

int32_t sp_wake_fd(void) {
    sp_wake_pipe_ensure();
    return gWakeRead;
}

// ---- Tray icon -----------------------------------------------------------------------------

@interface SpTrayTarget : NSObject
- (void)handleClick:(id)sender;
- (void)pickMenuItem:(NSMenuItem *)sender;
@end

static NSStatusItem *gStatusItem;
static NSStatusBarButton *gStatusButton;
static NSImage *gImage;
static NSString *gLabel;
static NSMenu *gMenu;
static SpTrayTarget *gTarget;
static BOOL gHighlighted;
static BOOL gShowingMenu;

static void sp_reapply_highlight(void) {
    if (gStatusButton) [gStatusButton highlight:gHighlighted ? YES : NO];
}

static void sp_schedule_highlight_reapply(void) {
    // Button click and menu tracking clear the button highlight when tracking ends; restore
    // the app-held highlight on the next main-queue turn.
    dispatch_async(dispatch_get_main_queue(), ^{
        sp_reapply_highlight();
    });
}

@implementation SpTrayTarget

- (void)handleClick:(id)sender {
    (void)sender;
    if (gShowingMenu) return;
    NSEvent *event = [NSApp currentEvent];
    BOOL secondary = NO;
    if (event) {
        NSEventType type = event.type;
        if (type == NSEventTypeRightMouseUp || type == NSEventTypeRightMouseDown) {
            secondary = YES;
        } else if (type == NSEventTypeLeftMouseUp &&
                   (event.modifierFlags & NSEventModifierFlagControl) != 0) {
            secondary = YES;
        }
    }
    if (secondary) {
        if (gMenu.numberOfItems > 0 && gStatusItem && gStatusButton) {
            gShowingMenu = YES;
            gStatusItem.menu = gMenu;
            [gStatusButton performClick:nil];
            gStatusItem.menu = nil;
            gShowingMenu = NO;
        }
    } else {
        sp_post_event(SP_EVENT_CLICK, 0);
    }
    sp_schedule_highlight_reapply();
}

- (void)pickMenuItem:(NSMenuItem *)sender {
    if (!sender.enabled) return;
    NSInteger tag = sender.tag;
    if (tag >= 0) {
        if ((uint64_t)tag > UINT32_MAX) {
            sp_logf("panel: menu line %ld does not fit in u32", (long)tag);
        } else {
            sp_post_event(SP_EVENT_MENU, (uint32_t)tag);
        }
    }
    sp_schedule_highlight_reapply();
}

@end

static void sp_ensure_target(void) {
    if (!gTarget) gTarget = [[SpTrayTarget alloc] init];
}

static NSBitmapImageRep *sp_bitmap_rep(uint32_t size, const uint8_t *rgba) {
    NSBitmapImageRep *rep = [[NSBitmapImageRep alloc]
        initWithBitmapDataPlanes:NULL
                      pixelsWide:(NSInteger)size
                      pixelsHigh:(NSInteger)size
                   bitsPerSample:8
                 samplesPerPixel:4
                        hasAlpha:YES
                        isPlanar:NO
                  colorSpaceName:NSDeviceRGBColorSpace
                     bitmapFormat:0
                      bytesPerRow:(NSInteger)(size * 4u)
                     bitsPerPixel:32];
    if (!rep) return nil;
    unsigned char *data = rep.bitmapData;
    NSInteger stride = rep.bytesPerRow;
    if (!data || stride < (NSInteger)(size * 4u)) return nil;
    for (uint32_t y = 0; y < size; y++) {
        unsigned char *dst = data + (NSInteger)y * stride;
        const uint8_t *src = rgba + (size_t)y * size * 4u;
        for (uint32_t x = 0; x < size; x++) {
            uint32_t a = src[x * 4u + 3u];
            dst[x * 4u + 0u] = (unsigned char)((src[x * 4u + 0u] * a + 127u) / 255u);
            dst[x * 4u + 1u] = (unsigned char)((src[x * 4u + 1u] * a + 127u) / 255u);
            dst[x * 4u + 2u] = (unsigned char)((src[x * 4u + 2u] * a + 127u) / 255u);
            dst[x * 4u + 3u] = (unsigned char)a;
        }
    }
    NSBitmapImageRep *srgb = [rep bitmapImageRepByRetaggingWithColorSpace:[NSColorSpace sRGBColorSpace]];
    if (srgb) rep = srgb;
    [rep setSize:NSMakeSize(22.0, 22.0)];
    return rep;
}

static NSImage *sp_make_icon_image(uint32_t state, NSString *label) {
    enum { ONE_X = 22, TWO_X = 44 };
    uint8_t rgba1[ONE_X * ONE_X * 4];
    uint8_t rgba2[TWO_X * TWO_X * 4];
    sp_icon_rgba(state, ONE_X, rgba1);
    sp_icon_rgba(state, TWO_X, rgba2);
    NSBitmapImageRep *rep1 = sp_bitmap_rep(ONE_X, rgba1);
    NSBitmapImageRep *rep2 = sp_bitmap_rep(TWO_X, rgba2);
    if (!rep1 || !rep2) return nil;
    NSImage *image = [[NSImage alloc] initWithSize:NSMakeSize(22.0, 22.0)];
    if (!image) return nil;
    [image addRepresentation:rep1];
    [image addRepresentation:rep2];
    [image setTemplate:YES];
    if (label.length > 0) [image setAccessibilityDescription:label];
    return image;
}

static BOOL sp_ensure_status_item(void) {
    if (gStatusItem) return YES;
    NSStatusBar *bar = [NSStatusBar systemStatusBar];
    NSStatusItem *item = [bar statusItemWithLength:NSVariableStatusItemLength];
    if (!item) return NO;
    NSStatusBarButton *button = item.button;
    if (!button) {
        [bar removeStatusItem:item];
        return NO;
    }
    [button setImageScaling:NSImageScaleProportionallyDown];
    [button setImagePosition:NSImageOnly];
    [button setTarget:gTarget];
    [button setAction:@selector(handleClick:)];
    [button sendActionOn:(NSEventMaskLeftMouseUp | NSEventMaskRightMouseUp)];
    gStatusItem = item;
    gStatusButton = button;
    return YES;
}

int32_t sp_tray_show(uint32_t icon, const uint8_t *label, size_t label_len) {
    @autoreleasepool {
        if (icon > SP_ICON_ATTENTION) {
            sp_logf("panel: sp_tray_show: invalid icon state %u", icon);
            return 0;
        }
        if (!label && label_len > 0) {
            sp_logf("panel: sp_tray_show: null label with length %zu", label_len);
            return 0;
        }
        NSString *text = nil;
        if (label_len > 0) {
            text = [[NSString alloc] initWithBytes:label
                                            length:label_len
                                          encoding:NSUTF8StringEncoding];
            if (!text) {
                sp_logf("panel: sp_tray_show: label is not valid UTF-8");
                return 0;
            }
        } else {
            text = @"";
        }
        NSImage *image = sp_make_icon_image(icon, text);
        if (!image) {
            sp_logf("panel: sp_tray_show: could not create the icon image");
            return 0;
        }
        sp_ensure_target();
        if (!gTarget || !sp_ensure_status_item()) {
            sp_logf("panel: sp_tray_show: could not create the status item");
            return 0;
        }
        NSStatusBarButton *button = gStatusButton;
        [button setImage:image];
        [button setImageScaling:NSImageScaleProportionallyDown];
        [button setToolTip:(text.length > 0 ? text : nil)];
        [button setAccessibilityLabel:(text.length > 0 ? text : nil)];
        gImage = image;
        gLabel = text;
        [button highlight:gHighlighted ? YES : NO];
        return 1;
    }
}

void sp_tray_hide(void) {
    @autoreleasepool {
        gHighlighted = NO;
        gShowingMenu = NO;
        if (gStatusItem) {
            NSStatusBarButton *button = gStatusButton ? gStatusButton : gStatusItem.button;
            if (button) {
                [button setTarget:nil];
                [button setAction:NULL];
                [button highlight:NO];
            }
            gStatusItem.menu = nil;
            [[NSStatusBar systemStatusBar] removeStatusItem:gStatusItem];
        }
        gStatusItem = nil;
        gStatusButton = nil;
        gImage = nil;
        gLabel = nil;
    }
}

void sp_tray_menu(const uint8_t *lines, size_t len) {
    @autoreleasepool {
        if (!lines && len > 0) {
            sp_logf("panel: sp_tray_menu: null lines with length %zu", len);
            return;
        }
        sp_ensure_target();
        if (!gTarget) {
            sp_logf("panel: sp_tray_menu: could not create the menu target");
            return;
        }
        NSMenu *menu = [[NSMenu alloc] initWithTitle:@""];
        if (!menu) {
            sp_logf("panel: sp_tray_menu: could not create the menu");
            return;
        }
        [menu setAutoenablesItems:NO];
        size_t pos = 0;
        size_t index = 0;
        for (;;) {
            size_t start = pos;
            while (pos < len && lines[pos] != '\n') pos++;
            size_t end = pos;
            if (end > start) {
                if (end - start == 1 && lines[start] == '-') {
                    [menu addItem:[NSMenuItem separatorItem]];
                } else if (index > (size_t)NSIntegerMax) {
                    sp_logf("panel: sp_tray_menu: too many lines");
                    break;
                } else {
                    size_t title_start = start;
                    BOOL enabled = YES;
                    if (end - start > 1 && lines[start] == '!') {
                        title_start = start + 1;
                        enabled = NO;
                    }
                    NSString *title = [[NSString alloc] initWithBytes:lines + title_start
                                                               length:end - title_start
                                                             encoding:NSUTF8StringEncoding];
                    if (!title) {
                        sp_logf("panel: sp_tray_menu: line %zu is not valid UTF-8", index);
                    } else {
                        NSMenuItem *item = [[NSMenuItem alloc] initWithTitle:title
                                                                      action:@selector(pickMenuItem:)
                                                               keyEquivalent:@""];
                        item.target = gTarget;
                        item.tag = (NSInteger)index;
                        item.enabled = enabled;
                        [menu addItem:item];
                    }
                }
            }
            if (pos == len) break;
            pos++;
            index++;
        }
        gMenu = menu;
    }
}

void sp_tray_highlight(uint32_t on) {
    @autoreleasepool {
        gHighlighted = on != 0;
        sp_reapply_highlight();
    }
}

double sp_tray_scale(void) {
    return 1.0;
}

int32_t sp_tray_rect(SpRect *icon, SpRect *screen) {
    @autoreleasepool {
        if (!icon || !screen) {
            sp_logf("panel: sp_tray_rect: null out");
            return 0;
        }
        if (!gStatusItem || !gStatusButton) {
            sp_logf("panel: sp_tray_rect: no tray icon");
            return 0;
        }
        NSWindow *window = gStatusButton.window;
        if (!window) {
            sp_logf("panel: sp_tray_rect: the status item has no window");
            return 0;
        }
        NSArray<NSScreen *> *screens = [NSScreen screens];
        NSScreen *primary = screens.count > 0 ? screens[0] : nil;
        if (!primary) {
            sp_logf("panel: sp_tray_rect: no screens");
            return 0;
        }
        NSRect inWindow = [gStatusButton convertRect:gStatusButton.bounds toView:nil];
        NSRect frame = [window convertRectToScreen:inWindow];
        if (!isfinite(frame.origin.x) || !isfinite(frame.origin.y) ||
            !isfinite(frame.size.width) || !isfinite(frame.size.height) ||
            frame.size.width <= 0.0 || frame.size.height <= 0.0) {
            sp_logf("panel: sp_tray_rect: invalid status item rect");
            return 0;
        }
        NSScreen *itemScreen = window.screen;
        if (!itemScreen) {
            itemScreen = primary;
            for (NSScreen *candidate in screens) {
                if (NSMouseInRect(NSMakePoint(NSMidX(frame), NSMidY(frame)), candidate.frame, NO)) {
                    itemScreen = candidate;
                    break;
                }
            }
        }
        NSRect visible = itemScreen.visibleFrame;
        if (!isfinite(visible.origin.x) || !isfinite(visible.origin.y) ||
            !isfinite(visible.size.width) || !isfinite(visible.size.height) ||
            visible.size.width <= 0.0 || visible.size.height <= 0.0) {
            sp_logf("panel: sp_tray_rect: invalid work area");
            return 0;
        }
        double primaryHeight = primary.frame.size.height;
        if (!isfinite(primaryHeight) || primaryHeight <= 0.0) {
            sp_logf("panel: sp_tray_rect: invalid primary screen height");
            return 0;
        }
        icon->x = frame.origin.x;
        icon->y = primaryHeight - (frame.origin.y + frame.size.height);
        icon->width = frame.size.width;
        icon->height = frame.size.height;
        screen->x = visible.origin.x;
        screen->y = primaryHeight - (visible.origin.y + visible.size.height);
        screen->width = visible.size.width;
        screen->height = visible.size.height;
        return 1;
    }
}

// ---- Login item ----------------------------------------------------------------------------

static const char *kAgentPlist = "com.andresmarpz.sidetab.login.plist";

static uint32_t sp_map_login_status(SMAppServiceStatus status) {
    switch (status) {
        case SMAppServiceStatusEnabled: return SP_LOGIN_ENABLED;
        case SMAppServiceStatusRequiresApproval: return SP_LOGIN_NEEDS_APPROVAL;
        case SMAppServiceStatusNotRegistered: return SP_LOGIN_DISABLED;
        case SMAppServiceStatusNotFound:
        default: return SP_LOGIN_UNSUPPORTED;
    }
}

static NSString *sp_app_bundle_path(void) {
    NSBundle *bundle = [NSBundle mainBundle];
    NSString *identifier = bundle.bundleIdentifier;
    NSString *path = bundle.bundlePath;
    if (identifier.length == 0 || path == nil || ![path hasSuffix:@".app"]) return nil;
    return path;
}

static NSString *sp_agent_plist_path(NSString *bundlePath) {
    NSString *plist = [NSString stringWithUTF8String:kAgentPlist];
    return [[bundlePath stringByAppendingPathComponent:@"Contents/Library/LaunchAgents"]
        stringByAppendingPathComponent:plist];
}

static BOOL sp_agent_plist_exists(NSString *bundlePath) {
    BOOL isDir = NO;
    NSString *path = sp_agent_plist_path(bundlePath);
    if (!path) return NO;
    BOOL exists = [[NSFileManager defaultManager] fileExistsAtPath:path isDirectory:&isDir];
    return exists && !isDir;
}

static SMAppService *sp_login_service(void) {
    NSString *plist = [NSString stringWithUTF8String:kAgentPlist];
    if (!plist) return nil;
    return [SMAppService agentServiceWithPlistName:plist];
}

static void sp_log_service_error(const char *what, NSError *error) {
    if (error) {
        const char *text = error.localizedDescription.UTF8String;
        sp_logf("panel: SMAppService %s failed: %s (code %ld)", what, text ? text : "?", (long)error.code);
    } else {
        sp_logf("panel: SMAppService %s failed without an error", what);
    }
}

uint32_t sp_login_status(void) {
    @autoreleasepool {
        NSString *bundle = sp_app_bundle_path();
        if (!bundle || !sp_agent_plist_exists(bundle)) return SP_LOGIN_UNSUPPORTED;
        SMAppService *service = sp_login_service();
        if (!service) return SP_LOGIN_UNSUPPORTED;
        return sp_map_login_status(service.status);
    }
}

uint32_t sp_login_set(uint32_t enabled) {
    @autoreleasepool {
        NSString *bundle = sp_app_bundle_path();
        if (!bundle) {
            sp_logf("panel: sp_login_set: the app is not running from a .app bundle with a bundle identifier");
            return SP_LOGIN_UNSUPPORTED;
        }
        if (!sp_agent_plist_exists(bundle)) {
            NSString *path = sp_agent_plist_path(bundle);
            sp_logf("panel: sp_login_set: bundled LaunchAgent plist not found at %s",
                    path ? path.UTF8String : kAgentPlist);
            return SP_LOGIN_UNSUPPORTED;
        }
        SMAppService *service = sp_login_service();
        if (!service) {
            sp_logf("panel: sp_login_set: SMAppService agentServiceWithPlistName returned nil");
            return SP_LOGIN_UNSUPPORTED;
        }
        NSError *error = nil;
        BOOL ok = enabled ? [service registerAndReturnError:&error]
                          : [service unregisterAndReturnError:&error];
        uint32_t after = sp_map_login_status(service.status);
        if (enabled) {
            // An item disabled in System Settings reports RequiresApproval even when registration fails.
            if (!ok && after != SP_LOGIN_NEEDS_APPROVAL) sp_log_service_error("register", error);
        } else {
            // Unregistering an already unregistered item is success.
            if (!ok && after != SP_LOGIN_DISABLED) sp_log_service_error("unregister", error);
        }
        return after;
    }
}

void sp_login_settings(void) {
    @autoreleasepool {
        [SMAppService openSystemSettingsLoginItems];
    }
}

// ---- App id, system observers, menu -------------------------------------------------------

int32_t sp_fix_popover(void) {
    return 1;
}

static NSMutableArray *gObservers;

static void sp_add_observer(id<NSObject> token) {
    if (!gObservers) gObservers = [[NSMutableArray alloc] init];
    if (gObservers && token) [gObservers addObject:token];
}

static void sp_install_system_observers(void) {
    static BOOL installed = NO;
    if (installed) return;
    installed = YES;
    void (^wake)(NSNotification *) = ^(NSNotification *note) {
        (void)note;
        sp_post_event(SP_EVENT_WAKE, 0);
    };
    NSNotificationCenter *center = [NSNotificationCenter defaultCenter];
    sp_add_observer([center addObserverForName:NSSystemColorsDidChangeNotification
                                        object:nil
                                         queue:[NSOperationQueue mainQueue]
                                    usingBlock:wake]);
    NSWorkspace *workspace = [NSWorkspace sharedWorkspace];
    NSNotificationCenter *workspaceCenter = workspace.notificationCenter;
    for (NSNotificationName name in @[NSWorkspaceWillSleepNotification,
                                       NSWorkspaceDidWakeNotification,
                                       NSWorkspaceScreensDidSleepNotification,
                                       NSWorkspaceScreensDidWakeNotification]) {
        sp_add_observer([workspaceCenter addObserverForName:name
                                                     object:nil
                                                      queue:[NSOperationQueue mainQueue]
                                                 usingBlock:wake]);
    }
    NSDistributedNotificationCenter *distributed = [NSDistributedNotificationCenter defaultCenter];
    sp_add_observer([distributed addObserverForName:@"AppleInterfaceThemeChangedNotification"
                                              object:nil
                                               queue:[NSOperationQueue mainQueue]
                                          usingBlock:wake]);
}

static NSString *sp_bundle_display_name(void) {
    NSBundle *bundle = [NSBundle mainBundle];
    for (NSString *key in @[@"CFBundleDisplayName", @"CFBundleName"]) {
        id value = [bundle objectForInfoDictionaryKey:key];
        if ([value isKindOfClass:[NSString class]] && [(NSString *)value length] > 0) {
            return value;
        }
    }
    NSString *process = [[NSProcessInfo processInfo] processName];
    return process.length > 0 ? process : @"Sidetab";
}

static BOOL sp_menu_has_action(NSMenu *menu, SEL action) {
    for (NSInteger i = 0; i < (NSInteger)menu.numberOfItems; i++) {
        NSMenuItem *item = [menu itemAtIndex:i];
        if (item.action == action) return YES;
    }
    return NO;
}

static NSMenu *sp_top_menu(NSMenu *bar, NSString *title) {
    for (NSInteger i = 0; i < (NSInteger)bar.numberOfItems; i++) {
        NSMenu *sub = [[bar itemAtIndex:i] submenu];
        if (sub && [sub.title isEqualToString:title]) return sub;
    }
    return nil;
}

void sp_setup_app_menu(void) {
    static BOOL patched = NO;
    if (patched) return;
    @autoreleasepool {
        NSMenu *bar = [NSApp mainMenu];
        if (!bar || bar.numberOfItems == 0) return;
        NSMenu *appMenu = [[bar itemAtIndex:0] submenu];
        if (!appMenu) return;
        NSString *name = sp_bundle_display_name();
        if (!sp_menu_has_action(appMenu, @selector(orderFrontStandardAboutPanel:))) {
            NSMenuItem *about = [[NSMenuItem alloc]
                initWithTitle:[@"About " stringByAppendingString:name]
                       action:@selector(orderFrontStandardAboutPanel:)
                keyEquivalent:@""];
            [appMenu insertItem:about atIndex:0];
            [appMenu insertItem:[NSMenuItem separatorItem] atIndex:1];
        }
        BOOL hasServices = NO;
        for (NSInteger i = 0; i < (NSInteger)appMenu.numberOfItems; i++) {
            NSMenuItem *item = [appMenu itemAtIndex:i];
            if (item.submenu && [item.submenu.title isEqualToString:@"Services"]) {
                hasServices = YES;
                break;
            }
        }
        if (!hasServices) {
            NSMenu *services = [[NSMenu alloc] initWithTitle:@"Services"];
            NSMenuItem *servicesItem = [[NSMenuItem alloc] initWithTitle:@"Services"
                                                                   action:NULL
                                                            keyEquivalent:@""];
            servicesItem.submenu = services;
            NSInteger after = 0;
            for (NSInteger i = 0; i < (NSInteger)appMenu.numberOfItems; i++) {
                if ([appMenu itemAtIndex:i].action == @selector(orderFrontStandardAboutPanel:)) {
                    after = i + 1;
                    break;
                }
            }
            if (after > 0) {
                [appMenu insertItem:[NSMenuItem separatorItem] atIndex:after];
                [appMenu insertItem:servicesItem atIndex:after + 1];
                [appMenu insertItem:[NSMenuItem separatorItem] atIndex:after + 2];
            } else {
                [appMenu insertItem:servicesItem atIndex:0];
                [appMenu insertItem:[NSMenuItem separatorItem] atIndex:1];
            }
            [NSApp setServicesMenu:services];
        }
        NSMenu *editMenu = sp_top_menu(bar, @"Edit");
        if (editMenu && !sp_menu_has_action(editMenu, @selector(startDictation:))) {
            [editMenu addItem:[NSMenuItem separatorItem]];
            [editMenu addItemWithTitle:@"Start Dictation"
                                action:@selector(startDictation:)
                         keyEquivalent:@""];
            NSMenuItem *emoji = [editMenu addItemWithTitle:@"Emoji & Symbols"
                                                    action:@selector(orderFrontCharacterPalette:)
                                             keyEquivalent:@" "];
            emoji.keyEquivalentModifierMask =
                NSEventModifierFlagCommand | NSEventModifierFlagControl;
        }
        NSMenu *windowMenu = sp_top_menu(bar, @"Window");
        if (windowMenu && !sp_menu_has_action(windowMenu, @selector(arrangeInFront:))) {
            [windowMenu addItem:[NSMenuItem separatorItem]];
            [windowMenu addItemWithTitle:@"Bring All to Front"
                                   action:@selector(arrangeInFront:)
                            keyEquivalent:@""];
        }
        patched = YES;
    }
}

void sp_set_app_id(void) {
    sp_install_system_observers();
    sp_setup_app_menu();
}

static NSWindow *sp_main_window(void) {
    NSWindow *main = [NSApp mainWindow];
    if (main && ![main isKindOfClass:[NSPanel class]] &&
        (main.styleMask & NSWindowStyleMaskTitled) != 0) {
        return main;
    }
    for (NSWindow *window in [NSApp windows]) {
        if ([window isKindOfClass:[NSPanel class]]) continue;
        if ((window.styleMask & NSWindowStyleMaskTitled) != 0) return window;
    }
    return nil;
}

void sp_focus_app(void) {
    @autoreleasepool {
        NSWindow *window = sp_main_window();
        if (!window) {
            sp_logf("panel: sp_focus_app: no main window");
            return;
        }
        if ([window isMiniaturized]) [window deminiaturize:nil];
        [NSApp activateIgnoringOtherApps:YES];
        [window makeKeyAndOrderFront:nil];
    }
}

void sp_minimize_app(void) {
    @autoreleasepool {
        NSWindow *window = sp_main_window();
        if (!window) {
            sp_logf("panel: sp_minimize_app: no main window");
            return;
        }
        if (![window isMiniaturized]) [window miniaturize:nil];
    }
}


int32_t sp_set_max_size(double width, double height) {
    if (!isfinite(width) || !isfinite(height) || width <= 0.0 || height <= 0.0) return 0;
    @autoreleasepool {
        NSWindow *window = sp_main_window();
        if (!window) {
            sp_logf("panel: sp_set_max_size: no main window");
            return 0;
        }
        [window setContentMaxSize:NSMakeSize((CGFloat)width, (CGFloat)height)];
        NSRect content = [window contentRectForFrameRect:window.frame];
        if (content.size.width > (CGFloat)width || content.size.height > (CGFloat)height) {
            NSRect next_content = NSMakeRect(content.origin.x, content.origin.y,
                                             content.size.width > (CGFloat)width ? (CGFloat)width : content.size.width,
                                             content.size.height > (CGFloat)height ? (CGFloat)height : content.size.height);
            NSRect next_frame = [window frameRectForContentRect:next_content];
            next_frame.origin.x = window.frame.origin.x;
            next_frame.origin.y = (window.frame.origin.y + window.frame.size.height) - next_frame.size.height;
            [window setFrame:next_frame display:YES];
        }
        return 1;
    }
}

int32_t sp_system_dark(void) {
    @autoreleasepool {
        if (@available(macOS 10.14, *)) {
            NSAppearance *appearance = NSApp ? NSApp.effectiveAppearance : nil;
            if (appearance) {
                NSAppearanceName name = [appearance
                    bestMatchFromAppearancesWithNames:@[NSAppearanceNameDarkAqua, NSAppearanceNameAqua]];
                return [name isEqualToString:NSAppearanceNameDarkAqua] ? 1 : 0;
            }
            NSString *style = [[NSUserDefaults standardUserDefaults] stringForKey:@"AppleInterfaceStyle"];
            return [style isEqualToString:@"Dark"] ? 1 : 0;
        }
        return 0;
    }
}

double sp_primary_height(void) {
    @autoreleasepool {
        NSArray<NSScreen *> *screens = [NSScreen screens];
        if (screens.count == 0) return 0.0;
        return (double)screens[0].frame.size.height;
    }
}

uint64_t sp_thread_cpu_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts) != 0) return 0uLL;
    return (uint64_t)ts.tv_sec * 1000000000uLL + (uint64_t)ts.tv_nsec;
}

static uint64_t g_bench_draw_ns = 0uLL;
static uint64_t g_bench_draw_count = 0uLL;

void sp_bench_add_draw(uint64_t ns) {
    g_bench_draw_ns += ns;
    g_bench_draw_count += 1uLL;
}

uint64_t sp_bench_draw_ns(void) {
    return g_bench_draw_ns;
}

uint64_t sp_bench_draw_count(void) {
    return g_bench_draw_count;
}
