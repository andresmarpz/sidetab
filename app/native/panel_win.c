// Windows side of app/native/panel.h: Shell_NotifyIconW tray icon and popup menu, the per-user
// Run registry login item, AppUserModelID, and the main window focus/minimize.
#define WIN32_LEAN_AND_MEAN
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0A00
#endif
#include <windows.h>
#include <shellapi.h>
#include <shobjidl_core.h>

#include <limits.h>
#include <math.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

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

// ---- Events --------------------------------------------------------------------------------
// Windows returns -1 from sp_wake_fd: the caller polls sp_next_event.

typedef struct SpEventQueue {
    SpEvent *items;
    size_t capacity, head, count;
} SpEventQueue;

static SpEventQueue gEvents;

static void sp_post_event(uint32_t kind, uint32_t value) {
    if (gEvents.count == gEvents.capacity) {
        size_t next = gEvents.capacity ? gEvents.capacity * 2 : 64;
        if (next < gEvents.capacity || next > SIZE_MAX / sizeof(SpEvent)) {
            sp_logf("panel: event queue out of memory");
            return;
        }
        SpEvent *items = calloc(next, sizeof(SpEvent));
        if (!items) {
            sp_logf("panel: event queue out of memory (Win32 error %lu)", (unsigned long)GetLastError());
            return;
        }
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
}

int32_t sp_next_event(SpEvent *out) {
    if (!out) {
        sp_logf("panel: sp_next_event: null out");
        return 0;
    }
    if (gEvents.count == 0) return 0;
    *out = gEvents.items[gEvents.head];
    gEvents.head = (gEvents.head + 1) % gEvents.capacity;
    gEvents.count--;
    return 1;
}

int32_t sp_wake_fd(void) {
    return -1;
}

// ---- Tray icon -----------------------------------------------------------------------------

#define TRAY_ICON_ID 1u
#define TRAY_CALLBACK (WM_APP + 1u)
#define TRAY_REOPEN (WM_APP + 2u)
#define TRAY_CLASS_NAME L"SidetabPanelTray"
#define TRAY_TIP_CHARS 128u

static HWND gTrayWnd;
static HICON gTrayIcon;
static UINT gTaskbarCreatedMsg;
static BOOL gClassRegistered;
static BOOL gTrayRegistered;
static uint32_t gIconState;
static wchar_t gTip[TRAY_TIP_CHARS];

typedef struct TrayMenuLine {
    wchar_t *text;
    uint32_t line_index;
    int separator;
    int disabled;
} TrayMenuLine;

static TrayMenuLine *gMenuLines;
static size_t gMenuCount;

typedef enum SpMenuAnchor {
    SP_ANCHOR_CURSOR = 0,
    SP_ANCHOR_ICON_OR_CURSOR = 1,
} SpMenuAnchor;

enum {
    MENU_IDLE = 0,
    MENU_PREPARING,
    MENU_TRACKING,
    MENU_CANCELLING,
    MENU_REOPEN_POSTED,
    MENU_CLOSING,
};

static int gMenuPhase = MENU_IDLE;
static SpMenuAnchor gMenuAnchor = SP_ANCHOR_CURSOR;
static double gTrayScale = 1.0;

static uint32_t sp_tray_icon_pixels(void) {
    UINT dpi = 96;
    if (gTrayWnd) dpi = GetDpiForWindow(gTrayWnd);
    if (dpi == 0) dpi = GetDpiForSystem();
    if (dpi == 0) dpi = 96;
    int pixels = (int)GetSystemMetricsForDpi(SM_CXSMICON, dpi);
    if (pixels <= 0) pixels = (int)GetSystemMetrics(SM_CXSMICON);
    if (pixels <= 0) pixels = 16;
    if (pixels > 256) pixels = 256;
    return (uint32_t)pixels;
}

static HICON sp_create_win_icon(uint32_t state, uint32_t size) {
    if (size == 0 || size > 1024) {
        sp_logf("panel: invalid tray icon size %u", size);
        return NULL;
    }
    size_t pixels_count = (size_t)size * size;
    if (pixels_count > SIZE_MAX / 4u) {
        sp_logf("panel: tray icon size overflow");
        return NULL;
    }
    size_t rgba_len = pixels_count * 4u;
    size_t stride = ((size_t)size + 15u) / 16u * 2u;
    if (pixels_count > SIZE_MAX / stride) {
        sp_logf("panel: tray icon mask size overflow");
        return NULL;
    }
    size_t mask_len = stride * size;
    uint8_t *rgba = malloc(rgba_len);
    uint8_t *mask = calloc(mask_len, 1);
    uint8_t *bgra = malloc(rgba_len);
    if (!rgba || !mask || !bgra) {
        sp_logf("panel: tray icon out of memory (Win32 error %lu)", (unsigned long)GetLastError());
        free(rgba);
        free(mask);
        free(bgra);
        return NULL;
    }
    sp_icon_rgba(state, size, rgba);
    for (uint32_t y = 0; y < size; y++) {
        for (uint32_t x = 0; x < size; x++) {
            const uint8_t *p = rgba + ((size_t)y * size + x) * 4u;
            uint8_t *dst = bgra + ((size_t)y * size + x) * 4u;
            dst[0] = p[2];
            dst[1] = p[1];
            dst[2] = p[0];
            dst[3] = p[3];
            if (p[3] == 0) mask[(size_t)y * stride + x / 8u] |= (uint8_t)(0x80u >> (x % 8u));
        }
    }
    HICON icon = CreateIcon(NULL, (int)size, (int)size, 1, 32, (const BYTE *)mask,
                            (const BYTE *)bgra);
    DWORD err = GetLastError();
    free(rgba);
    free(mask);
    free(bgra);
    if (!icon) {
        sp_logf("panel: CreateIcon(%ux%u) failed: Win32 error %lu", size, size,
                (unsigned long)err);
    }
    return icon;
}

static void sp_fill_notify(NOTIFYICONDATAW *data, HWND hwnd, DWORD flags) {
    ZeroMemory(data, sizeof *data);
    data->cbSize = sizeof *data;
    data->hWnd = hwnd;
    data->uID = TRAY_ICON_ID;
    data->uFlags = flags;
    if (flags != 0) {
        data->uCallbackMessage = TRAY_CALLBACK;
        data->hIcon = gTrayIcon;
        size_t tip_cap = sizeof data->szTip / sizeof data->szTip[0];
        size_t n = 0;
        while (n + 1 < tip_cap && gTip[n] != 0) {
            data->szTip[n] = gTip[n];
            n++;
        }
        data->szTip[n] = 0;
    }
}

static void sp_notify_delete(HWND hwnd) {
    NOTIFYICONDATAW data;
    sp_fill_notify(&data, hwnd, 0);
    // Deleting an icon that is not registered fails harmlessly.
    (void)Shell_NotifyIconW(NIM_DELETE, &data);
}

static BOOL sp_notify_icon(DWORD message) {
    NOTIFYICONDATAW data;
    sp_fill_notify(&data, gTrayWnd, NIF_MESSAGE | NIF_ICON | NIF_TIP);
    return Shell_NotifyIconW(message, &data) != 0;
}

static HRESULT sp_icon_rect_hr(RECT *out) {
    NOTIFYICONIDENTIFIER id;
    ZeroMemory(&id, sizeof id);
    id.cbSize = sizeof id;
    id.hWnd = gTrayWnd;
    id.uID = TRAY_ICON_ID;
    return Shell_NotifyIconGetRect(&id, out);
}

static BOOL sp_tip_from_utf8(const uint8_t *label, size_t len, wchar_t *out, size_t cap) {
    if (len == 0) {
        out[0] = 0;
        return TRUE;
    }
    if (!label || len > (size_t)INT_MAX) {
        SetLastError(ERROR_NO_UNICODE_TRANSLATION);
        return FALSE;
    }
    int units = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, (const char *)label, (int)len,
                                    NULL, 0);
    if (units <= 0) return FALSE;
    if ((size_t)units > (SIZE_MAX / sizeof(wchar_t)) - 1) {
        SetLastError(ERROR_NOT_ENOUGH_MEMORY);
        return FALSE;
    }
    wchar_t *buffer = malloc(((size_t)units + 1) * sizeof(wchar_t));
    if (!buffer) {
        SetLastError(ERROR_NOT_ENOUGH_MEMORY);
        return FALSE;
    }
    int got = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, (const char *)label, (int)len,
                                  buffer, units);
    if (got <= 0) {
        DWORD err = GetLastError();
        free(buffer);
        SetLastError(err);
        return FALSE;
    }
    size_t max = cap - 1;
    size_t n = 0;
    size_t i = 0;
    while (i < (size_t)got && n < max) {
        wchar_t c = buffer[i];
        if (c >= 0xD800 && c <= 0xDBFF) {
            // Do not split a surrogate pair at the tooltip limit.
            if (i + 1 >= (size_t)got || n + 2 > max) break;
            out[n++] = c;
            out[n++] = buffer[i + 1];
            i += 2;
        } else {
            out[n++] = c;
            i++;
        }
    }
    out[n] = 0;
    free(buffer);
    return TRUE;
}

static LRESULT CALLBACK sp_tray_wndproc(HWND hwnd, UINT message, WPARAM wparam, LPARAM lparam);

static BOOL sp_ensure_tray_class(void) {
    if (gClassRegistered) return TRUE;
    WNDCLASSW wc;
    ZeroMemory(&wc, sizeof wc);
    wc.lpfnWndProc = sp_tray_wndproc;
    wc.hInstance = GetModuleHandleW(NULL);
    wc.lpszClassName = TRAY_CLASS_NAME;
    if (!RegisterClassW(&wc) && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
        sp_logf("panel: RegisterClassW failed: Win32 error %lu", (unsigned long)GetLastError());
        return FALSE;
    }
    gClassRegistered = TRUE;
    return TRUE;
}

static BOOL sp_ensure_tray_window(void) {
    if (gTrayWnd) return TRUE;
    if (!gTaskbarCreatedMsg) {
        gTaskbarCreatedMsg = RegisterWindowMessageW(L"TaskbarCreated");
        if (!gTaskbarCreatedMsg) {
            sp_logf("panel: RegisterWindowMessageW(TaskbarCreated) failed: Win32 error %lu",
                    (unsigned long)GetLastError());
        }
    }
    if (!sp_ensure_tray_class()) return FALSE;
    // Unparented hidden WS_POPUP (not HWND_MESSAGE) so HWND_BROADCAST "TaskbarCreated" arrives
    // after Explorer restarts and primary-DPI changes. WS_EX_TOOLWINDOW keeps it out of the
    // taskbar, Alt+Tab, and single-instance window enumeration without blocking
    // SetForegroundWindow.
    HWND hwnd = CreateWindowExW(WS_EX_TOOLWINDOW, TRAY_CLASS_NAME, L"", WS_POPUP, 0, 0, 0, 0,
                                NULL, NULL, GetModuleHandleW(NULL), NULL);
    if (!hwnd) {
        sp_logf("panel: CreateWindowExW failed: Win32 error %lu", (unsigned long)GetLastError());
        return FALSE;
    }
    gTrayWnd = hwnd;
    gTrayRegistered = FALSE;
    gMenuPhase = MENU_IDLE;
    return TRUE;
}

static void sp_free_menu_lines(TrayMenuLine *lines, size_t count) {
    if (!lines) return;
    for (size_t i = 0; i < count; i++) free(lines[i].text);
    free(lines);
}

static BOOL sp_menu_reserve(TrayMenuLine **lines, size_t *capacity, size_t need) {
    if (need <= *capacity) return TRUE;
    size_t next = *capacity ? *capacity * 2 : 16;
    while (next < need) next *= 2;
    if (next > SIZE_MAX / sizeof(TrayMenuLine)) return FALSE;
    TrayMenuLine *grown = realloc(*lines, next * sizeof(TrayMenuLine));
    if (!grown) return FALSE;
    *lines = grown;
    *capacity = next;
    return TRUE;
}

static void sp_replace_menu_lines(TrayMenuLine *lines, size_t count) {
    sp_free_menu_lines(gMenuLines, gMenuCount);
    gMenuLines = lines;
    gMenuCount = count;
}

void sp_tray_menu(const uint8_t *lines, size_t len) {
    if (!lines && len > 0) {
        sp_logf("panel: sp_tray_menu: null lines with length %llu", (unsigned long long)len);
        return;
    }
    TrayMenuLine *built = NULL;
    size_t count = 0, capacity = 0;
    size_t pos = 0, index = 0;
    while (len > 0) {
        size_t start = pos;
        while (pos < len && lines[pos] != '\n') pos++;
        size_t segment = pos - start;
        if (segment > 0) {
            if (index > UINT32_MAX) {
                sp_logf("panel: sp_tray_menu: too many lines");
                sp_free_menu_lines(built, count);
                return;
            }
            BOOL separator = segment == 1 && lines[start] == '-';
            if (!separator && index >= 0xFFFFu) {
                // Menu commands are 16-bit; the command is the line index plus one.
                sp_logf("panel: sp_tray_menu: line %llu does not fit a 16-bit menu command",
                        (unsigned long long)index);
                sp_free_menu_lines(built, count);
                return;
            }
            if (!sp_menu_reserve(&built, &capacity, count + 1)) {
                sp_logf("panel: sp_tray_menu: out of memory");
                sp_free_menu_lines(built, count);
                return;
            }
            if (separator) {
                built[count] = (TrayMenuLine){NULL, (uint32_t)index, 1, 0};
                count++;
            } else {
                size_t title_start = start;
                int disabled = 0;
                if (segment > 1 && lines[start] == '!') {
                    title_start = start + 1;
                    disabled = 1;
                }
                const uint8_t *title_bytes = lines + title_start;
                size_t title_len = pos - title_start;
                if (title_len > (size_t)INT_MAX) {
                    sp_logf("panel: sp_tray_menu: line %llu is too long",
                            (unsigned long long)index);
                    sp_free_menu_lines(built, count);
                    return;
                }
                int units = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS,
                                                (const char *)title_bytes, (int)title_len, NULL,
                                                0);
                if (units <= 0) {
                    sp_logf("panel: sp_tray_menu: line %llu is not valid UTF-8: Win32 error %lu",
                            (unsigned long long)index, (unsigned long)GetLastError());
                    sp_free_menu_lines(built, count);
                    return;
                }
                if ((size_t)units > (SIZE_MAX / sizeof(wchar_t)) - 1) {
                    sp_logf("panel: sp_tray_menu: line %llu is too long",
                            (unsigned long long)index);
                    sp_free_menu_lines(built, count);
                    return;
                }
                wchar_t *text = malloc(((size_t)units + 1) * sizeof(wchar_t));
                if (!text) {
                    sp_logf("panel: sp_tray_menu: out of memory (Win32 error %lu)",
                            (unsigned long)GetLastError());
                    sp_free_menu_lines(built, count);
                    return;
                }
                if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS,
                                        (const char *)title_bytes, (int)title_len, text,
                                        units) <= 0) {
                    sp_logf("panel: sp_tray_menu: line %llu is not valid UTF-8: Win32 error %lu",
                            (unsigned long long)index, (unsigned long)GetLastError());
                    free(text);
                    sp_free_menu_lines(built, count);
                    return;
                }
                text[units] = 0;
                built[count] = (TrayMenuLine){text, (uint32_t)index, 0, disabled};
                count++;
            }
        }
        if (pos == len) break;
        pos++;
        index++;
    }
    sp_replace_menu_lines(built, count);
}

static POINT sp_anchor_point(SpMenuAnchor anchor) {
    POINT result = {0, 0};
    POINT cursor = {0, 0};
    BOOL have_cursor = GetCursorPos(&cursor) != 0;
    RECT rect;
    BOOL have_rect = FALSE;
    if (anchor == SP_ANCHOR_ICON_OR_CURSOR || !have_cursor) {
        if (gTrayWnd && SUCCEEDED(sp_icon_rect_hr(&rect)) && rect.right > rect.left &&
            rect.bottom > rect.top) {
            have_rect = TRUE;
        }
    }
    if (anchor == SP_ANCHOR_CURSOR) {
        if (have_cursor) return cursor;
        if (have_rect) {
            result.x = rect.left + (rect.right - rect.left) / 2;
            result.y = rect.top + (rect.bottom - rect.top) / 2;
        }
        return result;
    }
    if (have_rect) {
        result.x = rect.left + (rect.right - rect.left) / 2;
        result.y = rect.top + (rect.bottom - rect.top) / 2;
    } else if (have_cursor) {
        result = cursor;
    }
    return result;
}

static HMENU sp_build_popup(void) {
    HMENU popup = CreatePopupMenu();
    if (!popup) {
        sp_logf("panel: CreatePopupMenu failed: Win32 error %lu", (unsigned long)GetLastError());
        return NULL;
    }
    for (size_t i = 0; i < gMenuCount; i++) {
        TrayMenuLine *line = &gMenuLines[i];
        BOOL ok;
        if (line->separator) {
            ok = AppendMenuW(popup, MF_SEPARATOR, 0, NULL);
        } else if (line->line_index >= 0xFFFFu) {
            continue;
        } else {
            UINT flags = MF_STRING | (line->disabled ? (MF_GRAYED | MF_DISABLED) : 0u);
            ok = AppendMenuW(popup, flags, (UINT_PTR)(line->line_index + 1u), line->text);
        }
        if (!ok) {
            sp_logf("panel: AppendMenuW failed: Win32 error %lu", (unsigned long)GetLastError());
            DestroyMenu(popup);
            return NULL;
        }
    }
    return popup;
}

static void sp_dispatch_menu_pick(int picked) {
    if (picked <= 0) return;
    uint32_t index = (uint32_t)(picked - 1);
    for (size_t i = 0; i < gMenuCount; i++) {
        if (!gMenuLines[i].separator && !gMenuLines[i].disabled &&
            gMenuLines[i].line_index == index) {
            sp_post_event(SP_EVENT_MENU, index);
            return;
        }
    }
}

static int sp_track_menu(void) {
    HMENU popup = sp_build_popup();
    if (!popup) return 0;
    POINT at = sp_anchor_point(gMenuAnchor);
    // TPM_NONOTIFY + TPM_RETURNCMD returns the command id; WM_NULL must follow the shell's
    // dismissal before any deferred reopen (Microsoft Q135788).
    UINT flags = TPM_RETURNCMD | TPM_NONOTIFY | TPM_RIGHTBUTTON | TPM_LEFTALIGN;
    int picked = (int)TrackPopupMenu(popup, flags, at.x, at.y, 0, gTrayWnd, NULL);
    DestroyMenu(popup);
    if (gTrayWnd && gMenuPhase != MENU_CLOSING) PostMessageW(gTrayWnd, WM_NULL, 0, 0);
    return picked;
}

static void sp_cancel_active_menu(void) {
    if (!EndMenu() && gTrayWnd) {
        SendMessageW(gTrayWnd, WM_CANCELMODE, 0, 0);
    }
}

static void sp_open_menu(SpMenuAnchor anchor) {
    switch (gMenuPhase) {
        case MENU_IDLE:
            gMenuPhase = MENU_PREPARING;
            gMenuAnchor = anchor;
            break;
        case MENU_PREPARING:
        case MENU_CANCELLING:
        case MENU_REOPEN_POSTED:
            gMenuAnchor = anchor;
            return;
        case MENU_TRACKING:
            gMenuAnchor = anchor;
            gMenuPhase = MENU_CANCELLING;
            sp_cancel_active_menu();
            return;
        default:
            return;
    }
    if (gMenuCount == 0 || !gTrayWnd) {
        gMenuPhase = MENU_IDLE;
        return;
    }
    // Without the foreground, the popup menu can fail to dismiss when clicking elsewhere.
    if (!SetForegroundWindow(gTrayWnd)) {
        sp_logf("panel: SetForegroundWindow failed: Win32 error %lu",
                (unsigned long)GetLastError());
        gMenuPhase = MENU_IDLE;
        return;
    }
    if (gMenuPhase != MENU_PREPARING) return;
    gMenuPhase = MENU_TRACKING;
    int picked = sp_track_menu();
    if (gMenuPhase == MENU_TRACKING) {
        gMenuPhase = MENU_IDLE;
        sp_dispatch_menu_pick(picked);
    } else if (gMenuPhase == MENU_CANCELLING) {
        gMenuPhase = MENU_REOPEN_POSTED;
        if (!gTrayWnd || !PostMessageW(gTrayWnd, TRAY_REOPEN, 0, 0)) {
            sp_logf("panel: PostMessageW(REOPEN) failed: Win32 error %lu",
                    (unsigned long)GetLastError());
            gMenuPhase = MENU_IDLE;
        }
    } else {
        // Window teardown during tracking: discard any raced command.
        gMenuPhase = MENU_IDLE;
    }
}

static LRESULT CALLBACK sp_tray_wndproc(HWND hwnd, UINT message, WPARAM wparam, LPARAM lparam) {
    if (gTaskbarCreatedMsg != 0 && message == gTaskbarCreatedMsg) {
        // Delete before re-adding so primary-display DPI changes (where Explorer broadcasts
        // TaskbarCreated while keeping the previous icon registered) do not fail with duplicate id.
        sp_notify_delete(hwnd);
        HICON old = gTrayIcon;
        HICON fresh = sp_create_win_icon(gIconState, sp_tray_icon_pixels());
        if (fresh) gTrayIcon = fresh;
        if (sp_notify_icon(NIM_ADD)) {
            gTrayRegistered = TRUE;
        } else {
            gTrayRegistered = FALSE;
            sp_logf("panel: Shell_NotifyIconW(NIM_ADD) failed: Win32 error %lu",
                    (unsigned long)GetLastError());
        }
        if (fresh && old) DestroyIcon(old);
        return 0;
    }
    switch (message) {
        case TRAY_CALLBACK: {
            if ((UINT)wparam != TRAY_ICON_ID) return 0;
            UINT notification = (UINT)lparam;
            if (notification == WM_LBUTTONUP || notification == NIN_KEYSELECT) {
                sp_post_event(SP_EVENT_CLICK, 0);
            } else if (notification == WM_RBUTTONUP) {
                sp_open_menu(SP_ANCHOR_CURSOR);
            } else if (notification == WM_CONTEXTMENU) {
                sp_open_menu(SP_ANCHOR_ICON_OR_CURSOR);
            }
            return 0;
        }
        case TRAY_REOPEN:
            if (gMenuPhase == MENU_REOPEN_POSTED) {
                SpMenuAnchor anchor = gMenuAnchor;
                gMenuPhase = MENU_IDLE;
                sp_open_menu(anchor);
            }
            return 0;
        case WM_SETTINGCHANGE:
            if (lparam != 0 && wcscmp((const wchar_t *)lparam, L"ImmersiveColorSet") == 0) {
                sp_post_event(SP_EVENT_WAKE, 0);
            }
            return 0;
        case WM_POWERBROADCAST:
            if (wparam == PBT_APMRESUMEAUTOMATIC || wparam == PBT_APMRESUMESUSPEND) {
                sp_post_event(SP_EVENT_WAKE, 0);
            }
            return TRUE;
        case WM_DESTROY: {
            int previous = gMenuPhase;
            gMenuPhase = MENU_CLOSING;
            if (previous == MENU_TRACKING || previous == MENU_CANCELLING) EndMenu();
            sp_notify_delete(hwnd);
            gTrayRegistered = FALSE;
            if (gTrayWnd == hwnd) gTrayWnd = NULL;
            return 0;
        }
        default:
            return DefWindowProcW(hwnd, message, wparam, lparam);
    }
}

int32_t sp_tray_show(uint32_t icon, const uint8_t *label, size_t len) {
    if (icon > SP_ICON_ATTENTION) {
        sp_logf("panel: sp_tray_show: invalid icon state %u", icon);
        return 0;
    }
    if (!label && len > 0) {
        sp_logf("panel: sp_tray_show: null label with length %llu", (unsigned long long)len);
        return 0;
    }
    wchar_t new_tip[TRAY_TIP_CHARS];
    if (!sp_tip_from_utf8(label, len, new_tip, TRAY_TIP_CHARS)) {
        sp_logf("panel: sp_tray_show: label is not valid UTF-8: Win32 error %lu",
                (unsigned long)GetLastError());
        return 0;
    }
    if (!sp_ensure_tray_window()) return 0;
    HICON fresh = sp_create_win_icon(icon, sp_tray_icon_pixels());
    if (!fresh) {
        if (!gTrayIcon && gTrayWnd) DestroyWindow(gTrayWnd);
        return 0;
    }
    HICON old = gTrayIcon;
    gTrayIcon = fresh;
    memcpy(gTip, new_tip, sizeof gTip);
    gIconState = icon;
    DWORD op = gTrayRegistered ? NIM_MODIFY : NIM_ADD;
    if (sp_notify_icon(op)) {
        if (op == NIM_ADD) gTrayRegistered = TRUE;
    } else {
        DWORD err = GetLastError();
        sp_logf("panel: Shell_NotifyIconW(%s) failed: Win32 error %lu",
                op == NIM_MODIFY ? "NIM_MODIFY" : "NIM_ADD", (unsigned long)err);
        if (op == NIM_ADD && gTaskbarCreatedMsg == 0) {
            if (old) {
                gTrayIcon = old;
            } else {
                gTrayIcon = NULL;
            }
            DestroyIcon(fresh);
            if (gTrayWnd) DestroyWindow(gTrayWnd);
            return 0;
        }
    }
    if (old) DestroyIcon(old);
    return 1;
}

void sp_tray_hide(void) {
    if (gTrayWnd) {
        sp_notify_delete(gTrayWnd);
        HWND hwnd = gTrayWnd;
        DestroyWindow(hwnd);
    }
    if (gTrayIcon) {
        DestroyIcon(gTrayIcon);
        gTrayIcon = NULL;
    }
    gTrayRegistered = FALSE;
    gIconState = 0;
    gTip[0] = 0;
    gMenuPhase = MENU_IDLE;
}

void sp_tray_highlight(uint32_t on) {
    (void)on;
}

static double sp_monitor_scale(HMONITOR monitor) {
    typedef HRESULT (WINAPI *GetDpiForMonitorFn)(HMONITOR, int, UINT *, UINT *);
    static int tried = 0;
    static GetDpiForMonitorFn get_dpi = NULL;
    if (!tried) {
        tried = 1;
        HMODULE shcore = LoadLibraryW(L"shcore.dll");
        if (shcore) {
            get_dpi = (GetDpiForMonitorFn)(void *)GetProcAddress(shcore, "GetDpiForMonitor");
        }
    }
    UINT dx = 96, dy = 96;
    if (get_dpi && monitor && SUCCEEDED(get_dpi(monitor, 0, &dx, &dy)) && dx >= 48u) {
        return (double)dx / 96.0;
    }
    if (gTrayWnd) {
        UINT dpi = GetDpiForWindow(gTrayWnd);
        if (dpi >= 48u) return (double)dpi / 96.0;
    }
    return 1.0;
}

double sp_tray_scale(void) {
    return gTrayScale;
}

int32_t sp_tray_rect(SpRect *icon, SpRect *screen) {
    if (!icon || !screen) {
        sp_logf("panel: sp_tray_rect: null out");
        return 0;
    }
    if (!gTrayWnd) {
        sp_logf("panel: sp_tray_rect: no tray icon");
        return 0;
    }
    RECT rect;
    HRESULT hr = sp_icon_rect_hr(&rect);
    if (FAILED(hr)) {
        sp_logf("panel: Shell_NotifyIconGetRect failed: HRESULT 0x%08lX",
                (unsigned long)hr);
        return 0;
    }
    if (rect.right <= rect.left || rect.bottom <= rect.top) {
        sp_logf("panel: sp_tray_rect: empty icon rectangle");
        return 0;
    }
    HMONITOR monitor = MonitorFromRect(&rect, MONITOR_DEFAULTTONEAREST);
    if (!monitor) {
        sp_logf("panel: MonitorFromRect failed: Win32 error %lu", (unsigned long)GetLastError());
        return 0;
    }
    gTrayScale = sp_monitor_scale(monitor);
    MONITORINFO info;
    ZeroMemory(&info, sizeof info);
    info.cbSize = sizeof info;
    if (!GetMonitorInfoW(monitor, &info)) {
        sp_logf("panel: GetMonitorInfoW failed: Win32 error %lu", (unsigned long)GetLastError());
        return 0;
    }
    RECT work = info.rcWork;
    if (work.right <= work.left || work.bottom <= work.top) {
        sp_logf("panel: sp_tray_rect: empty monitor work area");
        return 0;
    }
    icon->x = (double)rect.left;
    icon->y = (double)rect.top;
    icon->width = (double)(rect.right - rect.left);
    icon->height = (double)(rect.bottom - rect.top);
    screen->x = (double)work.left;
    screen->y = (double)work.top;
    screen->width = (double)(work.right - work.left);
    screen->height = (double)(work.bottom - work.top);
    return 1;
}

// ---- Login item ----------------------------------------------------------------------------

static const wchar_t *const SP_APP_ID = L"com.andresmarpz.sidetab";
static const wchar_t *const SP_RUN_KEY =
    L"Software\\Microsoft\\Windows\\CurrentVersion\\Run";
static const wchar_t *const SP_APPROVED_RUN_KEY =
    L"Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\StartupApproved\\Run";

static BOOL sp_is_space(wchar_t c) {
    return c == L' ' || c == L'\t' || c == L'\r' || c == L'\n' || c == L'\v' || c == L'\f';
}

static BOOL sp_command_has_exe(const wchar_t *command, size_t units) {
    size_t i = 0;
    while (i < units && sp_is_space(command[i])) i++;
    if (i >= units) return FALSE;
    if (command[i] == L'"') {
        i++;
        size_t start = i;
        while (i < units && command[i] != L'"') i++;
        return i > start;
    }
    size_t start = i;
    while (i < units && !sp_is_space(command[i])) i++;
    return i > start;
}

static BOOL sp_run_value_has_exe(void) {
    HKEY key;
    LSTATUS status = RegOpenKeyExW(HKEY_CURRENT_USER, SP_RUN_KEY, 0, KEY_QUERY_VALUE, &key);
    if (status != ERROR_SUCCESS) {
        if (status != ERROR_FILE_NOT_FOUND && status != ERROR_PATH_NOT_FOUND) {
            sp_logf("panel: RegOpenKeyExW(Run) failed: Win32 error %ld", (long)status);
        }
        return FALSE;
    }
    BOOL present = FALSE;
    DWORD type = 0, size = 0;
    status = RegQueryValueExW(key, SP_APP_ID, NULL, &type, NULL, &size);
    if (status == ERROR_SUCCESS && (type == REG_SZ || type == REG_EXPAND_SZ) &&
        size >= sizeof(wchar_t)) {
        if (size > 64u * 1024u * 1024u) {
            sp_logf("panel: Run value is too long");
        } else {
            wchar_t *value = malloc((size_t)size + sizeof(wchar_t));
            if (!value) {
                sp_logf("panel: Run value out of memory (Win32 error %lu)",
                        (unsigned long)GetLastError());
            } else {
                DWORD got = size;
                status = RegQueryValueExW(key, SP_APP_ID, NULL, &type, (BYTE *)value, &got);
                if (status == ERROR_SUCCESS && (type == REG_SZ || type == REG_EXPAND_SZ) &&
                    got >= sizeof(wchar_t)) {
                    size_t units = (size_t)got / sizeof(wchar_t);
                    value[units] = 0;
                    present = sp_command_has_exe(value, units);
                } else if (status != ERROR_SUCCESS && status != ERROR_FILE_NOT_FOUND) {
                    sp_logf("panel: RegQueryValueExW(Run) failed: Win32 error %ld", (long)status);
                }
                free(value);
            }
        }
    } else if (status != ERROR_SUCCESS && status != ERROR_FILE_NOT_FOUND) {
        sp_logf("panel: RegQueryValueExW(Run) failed: Win32 error %ld", (long)status);
    }
    RegCloseKey(key);
    return present;
}

static BOOL sp_run_disabled_in_startup_approved(void) {
    HKEY key;
    LSTATUS status =
        RegOpenKeyExW(HKEY_CURRENT_USER, SP_APPROVED_RUN_KEY, 0, KEY_QUERY_VALUE, &key);
    if (status != ERROR_SUCCESS) {
        if (status != ERROR_FILE_NOT_FOUND && status != ERROR_PATH_NOT_FOUND) {
            sp_logf("panel: RegOpenKeyExW(StartupApproved\\Run) failed: Win32 error %ld",
                    (long)status);
        }
        return FALSE;
    }
    BOOL disabled = FALSE;
    DWORD type = 0, size = 0;
    status = RegQueryValueExW(key, SP_APP_ID, NULL, &type, NULL, &size);
    if (status == ERROR_SUCCESS && type == REG_BINARY && size > 0) {
        BYTE *bytes = malloc(size);
        if (!bytes) {
            sp_logf("panel: StartupApproved value out of memory (Win32 error %lu)",
                    (unsigned long)GetLastError());
        } else {
            DWORD got = size;
            status = RegQueryValueExW(key, SP_APP_ID, NULL, &type, bytes, &got);
            if (status == ERROR_SUCCESS && (type == REG_BINARY) && got > 0 &&
                (bytes[0] & 1u) != 0) {
                disabled = TRUE;
            } else if (status != ERROR_SUCCESS && status != ERROR_FILE_NOT_FOUND) {
                sp_logf("panel: RegQueryValueExW(StartupApproved\\Run) failed: Win32 error %ld",
                        (long)status);
            }
            free(bytes);
        }
    } else if (status != ERROR_SUCCESS && status != ERROR_FILE_NOT_FOUND) {
        sp_logf("panel: RegQueryValueExW(StartupApproved\\Run) failed: Win32 error %ld",
                (long)status);
    }
    RegCloseKey(key);
    return disabled;
}

uint32_t sp_login_status(void) {
    if (!sp_run_value_has_exe()) return SP_LOGIN_DISABLED;
    if (sp_run_disabled_in_startup_approved()) return SP_LOGIN_NEEDS_APPROVAL;
    return SP_LOGIN_ENABLED;
}

static wchar_t *sp_current_exe(void) {
    DWORD size = 260;
    for (;;) {
        wchar_t *buffer = malloc((size_t)size * sizeof(wchar_t));
        if (!buffer) {
            sp_logf("panel: GetModuleFileNameW out of memory (Win32 error %lu)",
                    (unsigned long)GetLastError());
            return NULL;
        }
        DWORD n = GetModuleFileNameW(NULL, buffer, size);
        if (n == 0) {
            sp_logf("panel: GetModuleFileNameW failed: Win32 error %lu",
                    (unsigned long)GetLastError());
            free(buffer);
            return NULL;
        }
        if (n < size) return buffer;
        free(buffer);
        if (size >= 32768) {
            sp_logf("panel: executable path is too long");
            return NULL;
        }
        size *= 2;
    }
}

static wchar_t *sp_run_command_for_exe(const wchar_t *exe) {
    for (const wchar_t *p = exe; *p; p++) {
        if (*p == L'"' || *p == L'\r' || *p == L'\n') {
            sp_logf("panel: executable path cannot be represented in the Windows Run key");
            return NULL;
        }
    }
    static const wchar_t ARG[] = L" --login";
    const size_t arg_len = (sizeof ARG / sizeof ARG[0]) - 1;
    size_t exe_len = wcslen(exe);
    if (exe_len > SIZE_MAX - arg_len - 4) {
        sp_logf("panel: executable path is too long");
        return NULL;
    }
    size_t total = 1 + exe_len + 1 + arg_len + 1;
    wchar_t *command = malloc(total * sizeof(wchar_t));
    if (!command) {
        sp_logf("panel: Run command out of memory (Win32 error %lu)",
                (unsigned long)GetLastError());
        return NULL;
    }
    command[0] = L'"';
    memcpy(command + 1, exe, exe_len * sizeof(wchar_t));
    command[1 + exe_len] = L'"';
    memcpy(command + 2 + exe_len, ARG, (arg_len + 1) * sizeof(wchar_t));
    return command;
}

static uint32_t sp_login_enable(void) {
    wchar_t *exe = sp_current_exe();
    if (!exe) return sp_login_status();
    wchar_t *command = sp_run_command_for_exe(exe);
    free(exe);
    if (!command) return sp_login_status();
    HKEY key;
    LSTATUS status = RegCreateKeyExW(HKEY_CURRENT_USER, SP_RUN_KEY, 0, NULL, 0, KEY_SET_VALUE,
                                     NULL, &key, NULL);
    if (status != ERROR_SUCCESS) {
        sp_logf("panel: RegCreateKeyExW(Run) failed: Win32 error %ld", (long)status);
        free(command);
        return sp_login_status();
    }
    size_t chars = wcslen(command) + 1;
    if (chars > (DWORD)-1 / sizeof(wchar_t)) {
        sp_logf("panel: Run command is too long");
    } else {
        DWORD bytes = (DWORD)(chars * sizeof(wchar_t));
        status = RegSetValueExW(key, SP_APP_ID, 0, REG_SZ, (const BYTE *)command, bytes);
        if (status != ERROR_SUCCESS) {
            sp_logf("panel: RegSetValueExW(Run) failed: Win32 error %ld", (long)status);
        }
    }
    RegCloseKey(key);
    free(command);
    return sp_login_status();
}

static uint32_t sp_login_disable(void) {
    HKEY key;
    LSTATUS status = RegOpenKeyExW(HKEY_CURRENT_USER, SP_RUN_KEY, 0, KEY_SET_VALUE, &key);
    if (status == ERROR_FILE_NOT_FOUND || status == ERROR_PATH_NOT_FOUND) {
        return sp_login_status();
    }
    if (status != ERROR_SUCCESS) {
        sp_logf("panel: RegOpenKeyExW(Run) failed: Win32 error %ld", (long)status);
        return sp_login_status();
    }
    status = RegDeleteValueW(key, SP_APP_ID);
    if (status != ERROR_SUCCESS && status != ERROR_FILE_NOT_FOUND) {
        sp_logf("panel: RegDeleteValueW(Run) failed: Win32 error %ld", (long)status);
    }
    RegCloseKey(key);
    return sp_login_status();
}

uint32_t sp_login_set(uint32_t enabled) {
    return enabled ? sp_login_enable() : sp_login_disable();
}

void sp_login_settings(void) {
    HINSTANCE result = ShellExecuteW(NULL, L"open", L"ms-settings:startupapps", NULL, NULL,
                                     SW_SHOWNORMAL);
    if ((INT_PTR)result <= 32) {
        sp_logf("panel: ShellExecuteW(ms-settings:startupapps) failed: %lld, Win32 error %lu",
                (long long)(INT_PTR)result, (unsigned long)GetLastError());
    }
}

// ---- App id, focus, minimize ---------------------------------------------------------------

static HWND sp_main_window(void);

// The UI shell sets a Mica-like DWM backdrop on every non-overlay window, which also sits
// behind a transparent popover's rounded corners. Turn the backdrop, border and rounding off
// for our WS_POPUP panel so the popover surface is the only visible chrome.
typedef HRESULT(WINAPI *SpDwmSetWindowAttribute)(HWND, DWORD, LPCVOID, DWORD);

typedef struct SpPopoverFix {
    DWORD process_id;
    SpDwmSetWindowAttribute set_attribute;
    unsigned matched;
    unsigned applied;
} SpPopoverFix;

static BOOL CALLBACK sp_fix_popover_window(HWND hwnd, LPARAM lparam) {
    SpPopoverFix *ctx = (SpPopoverFix *)lparam;
    DWORD process_id = 0;
    GetWindowThreadProcessId(hwnd, &process_id);
    if (process_id != ctx->process_id) return TRUE;
    if (!ctx->set_attribute) return FALSE;
    LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
    if ((style & WS_POPUP) == 0) return TRUE;
    wchar_t cls[64];
    if (GetClassNameW(hwnd, cls, 64) <= 0) return TRUE;
    if (wcscmp(cls, L"BloodUiWindowClass") != 0) return TRUE;
    enum {
        SP_DWMWA_WINDOW_CORNER_PREFERENCE = 33,
        SP_DWMWA_BORDER_COLOR = 34,
        SP_DWMWA_SYSTEMBACKDROP_TYPE = 38,
        SP_DWMWCP_DONOTROUND = 1,
        SP_DWMSBT_NONE = 1,
    };
    int backdrop = SP_DWMSBT_NONE;
    int corners = SP_DWMWCP_DONOTROUND;
    DWORD border = 0xFFFFFFFEu;
    ctx->matched++;
    if (SUCCEEDED(ctx->set_attribute(hwnd, SP_DWMWA_SYSTEMBACKDROP_TYPE, &backdrop, sizeof(backdrop)))
        || SUCCEEDED(ctx->set_attribute(hwnd, SP_DWMWA_WINDOW_CORNER_PREFERENCE, &corners, sizeof(corners)))) {
        ctx->applied++;
    }
    (void)ctx->set_attribute(hwnd, SP_DWMWA_BORDER_COLOR, &border, sizeof(border));
    return TRUE;
}

int32_t sp_fix_popover(void) {
    HMODULE dwm = LoadLibraryW(L"dwmapi.dll");
    if (!dwm) return 0;
    SpDwmSetWindowAttribute set_attribute =
        (SpDwmSetWindowAttribute)(void *)GetProcAddress(dwm, "DwmSetWindowAttribute");
    if (!set_attribute) {
        FreeLibrary(dwm);
        return 0;
    }
    SpPopoverFix ctx;
    ctx.process_id = GetCurrentProcessId();
    ctx.set_attribute = set_attribute;
    ctx.matched = 0;
    ctx.applied = 0;
    EnumWindows(sp_fix_popover_window, (LPARAM)&ctx);
    if (ctx.matched == 0) {
        // Still hidden on first open; the caller retries on the next turn until prepared.
        sp_logf("panel: sp_fix_popover: no popover window found");
    } else if (ctx.applied == 0) {
        sp_logf("panel: sp_fix_popover: DWM attributes were rejected");
    }
    FreeLibrary(dwm);
    return ctx.matched > 0 ? 1 : 0;
}

static void sp_apply_window_icon(void) {
    HWND hwnd = sp_main_window();
    if (!hwnd) return;
    HINSTANCE instance = GetModuleHandleW(NULL);
    if (!instance) return;
    HICON big_icon = (HICON)LoadImageW(instance, MAKEINTRESOURCEW(1), IMAGE_ICON,
                                       GetSystemMetrics(SM_CXICON), GetSystemMetrics(SM_CYICON),
                                       LR_DEFAULTCOLOR);
    HICON small_icon = (HICON)LoadImageW(instance, MAKEINTRESOURCEW(1), IMAGE_ICON,
                                         GetSystemMetrics(SM_CXSMICON), GetSystemMetrics(SM_CYSMICON),
                                         LR_DEFAULTCOLOR);
    if (big_icon) SendMessageW(hwnd, WM_SETICON, ICON_BIG, (LPARAM)big_icon);
    if (small_icon) SendMessageW(hwnd, WM_SETICON, ICON_SMALL, (LPARAM)small_icon);
}

void sp_setup_app_menu(void) {}

void sp_set_app_id(void) {
    HRESULT hr = SetCurrentProcessExplicitAppUserModelID(SP_APP_ID);
    if (FAILED(hr)) {
        sp_logf("panel: SetCurrentProcessExplicitAppUserModelID failed: HRESULT 0x%08lX",
                (unsigned long)hr);
    }
    sp_apply_window_icon();
}

typedef struct SpFindWindow {
    DWORD process_id;
    HWND found;
} SpFindWindow;

static BOOL CALLBACK sp_enum_main_window(HWND hwnd, LPARAM lparam) {
    SpFindWindow *ctx = (SpFindWindow *)lparam;
    DWORD process_id = 0;
    GetWindowThreadProcessId(hwnd, &process_id);
    if (process_id != ctx->process_id) return TRUE;
    if (hwnd == gTrayWnd) return TRUE;
    if (GetWindow(hwnd, GW_OWNER) != NULL) return TRUE;
    LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
    LONG_PTR exstyle = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
    // Panels and popovers are WS_POPUP / WS_EX_TOOLWINDOW; the main window is neither.
    if ((style & WS_POPUP) != 0 || (exstyle & WS_EX_TOOLWINDOW) != 0) return TRUE;
    ctx->found = hwnd;
    return FALSE;
}

static HWND sp_main_window(void) {
    SpFindWindow ctx;
    ctx.process_id = GetCurrentProcessId();
    ctx.found = NULL;
    EnumWindows(sp_enum_main_window, (LPARAM)&ctx);
    return ctx.found;
}

static BOOL sp_force_window_active(HWND hwnd) {
    // SetForegroundWindow can fail when another process owns the foreground; tapping Alt
    // through SendInput grants this process the foreground permission first.
    UINT alt_scan = MapVirtualKeyW(VK_MENU, MAPVK_VK_TO_VSC);
    INPUT inputs[2];
    ZeroMemory(inputs, sizeof inputs);
    inputs[0].type = INPUT_KEYBOARD;
    inputs[0].ki.wVk = VK_LMENU;
    inputs[0].ki.wScan = (WORD)alt_scan;
    inputs[0].ki.dwFlags = KEYEVENTF_EXTENDEDKEY;
    inputs[1].type = INPUT_KEYBOARD;
    inputs[1].ki.wVk = VK_LMENU;
    inputs[1].ki.wScan = (WORD)alt_scan;
    inputs[1].ki.dwFlags = KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP;
    SendInput((UINT)(sizeof inputs / sizeof inputs[0]), inputs, (int)sizeof(INPUT));
    return SetForegroundWindow(hwnd) != 0;
}

void sp_focus_app(void) {
    HWND hwnd = sp_main_window();
    if (!hwnd) {
        sp_logf("panel: sp_focus_app: no main window");
        return;
    }
    if (IsIconic(hwnd)) {
        ShowWindow(hwnd, SW_RESTORE);
    } else if (!IsWindowVisible(hwnd)) {
        ShowWindow(hwnd, SW_SHOW);
    }
    if (IsWindowVisible(hwnd) && !IsIconic(hwnd) && GetForegroundWindow() != hwnd) {
        if (!sp_force_window_active(hwnd)) {
            sp_logf("panel: sp_focus_app: SetForegroundWindow failed: Win32 error %lu",
                    (unsigned long)GetLastError());
        }
    }
}

void sp_minimize_app(void) {
    HWND hwnd = sp_main_window();
    if (!hwnd) {
        sp_logf("panel: sp_minimize_app: no main window");
        return;
    }
    if (IsIconic(hwnd)) return;
    if (!IsWindowVisible(hwnd)) {
        sp_logf("panel: sp_minimize_app: main window is hidden");
        return;
    }
    ShowWindow(hwnd, SW_MINIMIZE);
    if (!IsIconic(hwnd)) {
        sp_logf("panel: sp_minimize_app: ShowWindow(SW_MINIMIZE) failed: Win32 error %lu",
                (unsigned long)GetLastError());
    }
}


static HWND gMaxWindow;
static WNDPROC gMaxWindowProc;
static double gMaxWidthPt;
static double gMaxHeightPt;

static LRESULT CALLBACK sp_max_size_wndproc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    if (msg == WM_NCDESTROY) {
        LRESULT result = CallWindowProcW(gMaxWindowProc, hwnd, msg, wp, lp);
        if (hwnd == gMaxWindow) {
            gMaxWindow = NULL;
            gMaxWindowProc = NULL;
        }
        return result;
    }
    if (msg == WM_GETMINMAXINFO && lp != 0 && gMaxWidthPt > 0.0 && gMaxHeightPt > 0.0) {
        LRESULT result = CallWindowProcW(gMaxWindowProc, hwnd, msg, wp, lp);
        UINT dpi = GetDpiForWindow(hwnd);
        if (dpi < 48u) dpi = 96u;
        double scale = (double)dpi / 96.0;
        LONG max_w = (LONG)llround(gMaxWidthPt * scale);
        LONG max_h = (LONG)llround(gMaxHeightPt * scale);
        if (max_w < 1) max_w = 1;
        if (max_h < 1) max_h = 1;
        RECT rc = {0, 0, max_w, max_h};
        DWORD style = (DWORD)GetWindowLongPtrW(hwnd, GWL_STYLE);
        DWORD exstyle = (DWORD)GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        if (AdjustWindowRectExForDpi(&rc, style, FALSE, exstyle, dpi)) {
            LONG outer_w = rc.right - rc.left;
            LONG outer_h = rc.bottom - rc.top;
            MINMAXINFO *mmi = (MINMAXINFO *)lp;
            if (mmi->ptMaxTrackSize.x > outer_w) mmi->ptMaxTrackSize.x = outer_w;
            if (mmi->ptMaxTrackSize.y > outer_h) mmi->ptMaxTrackSize.y = outer_h;
            // Maximizing must honor the same maximum as dragging the frame.
            if (mmi->ptMaxSize.x > outer_w) mmi->ptMaxSize.x = outer_w;
            if (mmi->ptMaxSize.y > outer_h) mmi->ptMaxSize.y = outer_h;
        }
        return result;
    }
    return CallWindowProcW(gMaxWindowProc, hwnd, msg, wp, lp);
}

int32_t sp_set_max_size(double width, double height) {
    if (!isfinite(width) || !isfinite(height) || width <= 0.0 || height <= 0.0) return 0;
    HWND hwnd = sp_main_window();
    if (!hwnd) {
        sp_logf("panel: sp_set_max_size: no main window");
        return 0;
    }
    gMaxWidthPt = width;
    gMaxHeightPt = height;
    if (gMaxWindow != hwnd) {
        if (gMaxWindow && IsWindow(gMaxWindow) && gMaxWindowProc) {
            SetWindowLongPtrW(gMaxWindow, GWLP_WNDPROC, (LONG_PTR)gMaxWindowProc);
        }
        WNDPROC previous = (WNDPROC)SetWindowLongPtrW(hwnd, GWLP_WNDPROC, (LONG_PTR)sp_max_size_wndproc);
        if (!previous) {
            sp_logf("panel: sp_set_max_size: SetWindowLongPtrW failed: Win32 error %lu",
                    (unsigned long)GetLastError());
            gMaxWindow = NULL;
            gMaxWindowProc = NULL;
            return 0;
        }
        gMaxWindow = hwnd;
        gMaxWindowProc = previous;
    }
    UINT dpi = GetDpiForWindow(hwnd);
    if (dpi < 48u) dpi = 96u;
    double scale = (double)dpi / 96.0;
    LONG max_w = (LONG)llround(width * scale);
    LONG max_h = (LONG)llround(height * scale);
    if (max_w < 1) max_w = 1;
    if (max_h < 1) max_h = 1;
    RECT client = {0, 0, 0, 0};
    if (GetClientRect(hwnd, &client)) {
        LONG cw = client.right - client.left;
        LONG ch = client.bottom - client.top;
        if (cw > max_w || ch > max_h) {
            RECT rc = {0, 0, cw > max_w ? max_w : cw, ch > max_h ? max_h : ch};
            DWORD style = (DWORD)GetWindowLongPtrW(hwnd, GWL_STYLE);
            DWORD exstyle = (DWORD)GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
            if (AdjustWindowRectExForDpi(&rc, style, FALSE, exstyle, dpi)) {
                SetWindowPos(hwnd, NULL, 0, 0, rc.right - rc.left, rc.bottom - rc.top,
                             SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE);
            }
        }
    }
    return 1;
}

int32_t sp_system_dark(void) {
    DWORD light = 1;
    DWORD size = sizeof(light);
    if (RegGetValueA(HKEY_CURRENT_USER,
                     "Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize",
                     "AppsUseLightTheme", RRF_RT_REG_DWORD, NULL, &light, &size) != ERROR_SUCCESS) {
        return 0;
    }
    return light == 0 ? 1 : 0;
}

double sp_primary_height(void) {
    return 0.0;
}

uint64_t sp_thread_cpu_ns(void) {
    FILETIME created, exited, kernel, user;
    if (!GetThreadTimes(GetCurrentThread(), &created, &exited, &kernel, &user)) return 0uLL;
    ULARGE_INTEGER k, u;
    k.LowPart = kernel.dwLowDateTime;
    k.HighPart = kernel.dwHighDateTime;
    u.LowPart = user.dwLowDateTime;
    u.HighPart = user.dwHighDateTime;
    // FILETIME counts 100 ns ticks.
    return (k.QuadPart + u.QuadPart) * 100uLL;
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
