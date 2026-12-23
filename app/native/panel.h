// The OS services the desktop panel needs beyond Blood's `ui`: the menu bar or notification-area
// icon, start at login, and window focus. macOS: native/panel_mac.m, Windows: native/panel_win.c.
//
// Call everything from the UI thread. Text is UTF-8 with its length. Results: 1 ok, 0 failed.
#pragma once
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum { SP_ICON_IDLE = 0, SP_ICON_STREAMING = 1, SP_ICON_ATTENTION = 2 };

enum {
    SP_EVENT_NONE = 0,
    SP_EVENT_CLICK = 1,  // primary click on the icon
    SP_EVENT_MENU = 2,   // value: the index of the chosen menu line
    SP_EVENT_WAKE = 3,   // system appearance, power or screen state changed
};

typedef struct SpEvent {
    uint32_t kind;
    uint32_t value;
} SpEvent;

typedef struct SpRect {
    double x, y, width, height;  // points on macOS, pixels on Windows; top-left origin
} SpRect;

// The icon is drawn in code: an outline tablet, a filled tablet, a tablet with a badge. On macOS it
// is a template image. `label` is the tooltip and the accessibility label.
int32_t sp_tray_show(uint32_t icon, const uint8_t *label, size_t label_len);  // creates or updates
void sp_tray_hide(void);
// Lines separated by '\n'; "-" is a separator; a leading '!' marks a disabled item.
void sp_tray_menu(const uint8_t *lines, size_t len);
void sp_tray_highlight(uint32_t on);
int32_t sp_tray_rect(SpRect *icon, SpRect *screen);  // the icon and the work area of its screen
double sp_tray_scale(void);  // DPI scale of the icon's screen; 1.0 on macOS

int32_t sp_next_event(SpEvent *out);  // 1 while there are events
int32_t sp_wake_fd(void);             // readable when an event waits; -1 when the caller must poll

enum { SP_LOGIN_UNSUPPORTED = 0, SP_LOGIN_DISABLED = 1, SP_LOGIN_ENABLED = 2, SP_LOGIN_NEEDS_APPROVAL = 3 };
uint32_t sp_login_status(void);
uint32_t sp_login_set(uint32_t enabled);  // returns the new status
void sp_login_settings(void);             // opens the OS page where the user approves it

void sp_set_app_id(void);    // Windows AppUserModelID "com.andresmarpz.sidetab"; nothing on macOS
void sp_setup_app_menu(void); // macOS standard app-menu items; nothing elsewhere
void sp_focus_app(void);     // brings the panel's main window to the front
void sp_minimize_app(void);  // for a launch from the login item
int32_t sp_set_max_size(double width, double height);  // content maximum in points; 1 ok, 0 unsupported
int32_t sp_fix_popover(void);  // removes the OS backdrop/border/rounding behind the popover surface; 1 when found
int32_t sp_system_dark(void);       // 1 when the system appearance is dark
double sp_primary_height(void);     // primary display height in points (macOS top-left coordinate base)
// CPU time consumed by the calling thread, in nanoseconds (for performance measurements).
uint64_t sp_thread_cpu_ns(void);
// Accumulated wall time spent drawing views, for the headless benchmark harness.
void sp_bench_add_draw(uint64_t ns);
uint64_t sp_bench_draw_ns(void);
uint64_t sp_bench_draw_count(void);

#ifdef __cplusplus
}
#endif
