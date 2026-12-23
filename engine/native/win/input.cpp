// Windows mouse input and system cursor shape.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

#include <cmath>

#include "../platform.h"
#include "win.h"
#include "win_internal.h"

static bool virtual_desktop(RECT *desktop) {
    int x = GetSystemMetrics(SM_XVIRTUALSCREEN);
    int y = GetSystemMetrics(SM_YVIRTUALSCREEN);
    int width = GetSystemMetrics(SM_CXVIRTUALSCREEN);
    int height = GetSystemMetrics(SM_CYVIRTUALSCREEN);
    if (width <= 0 || height <= 0) {
        win_log("[input] virtual desktop has invalid size %dx%d (%lu)", width, height, (unsigned long)GetLastError());
        return false;
    }
    desktop->left = x;
    desktop->top = y;
    desktop->right = x + width;
    desktop->bottom = y + height;
    return true;
}

// Maps global desktop pixels to SendInput's 0..65535 virtual-desktop space.
static bool map_absolute(double x, double y, int32_t *out_x, int32_t *out_y) {
    if (!std::isfinite(x) || !std::isfinite(y)) {
        win_log("[input] non-finite pointer coordinate (%f, %f)", x, y);
        return false;
    }
    RECT desktop;
    if (!virtual_desktop(&desktop)) return false;
    double width = (double)(desktop.right - desktop.left);
    double height = (double)(desktop.bottom - desktop.top);
    double ax = ((x - (double)desktop.left + 0.5) * 65536.0) / width;
    double ay = ((y - (double)desktop.top + 0.5) * 65536.0) / height;
    if (ax < 0.0) ax = 0.0;
    if (ax > 65535.0) ax = 65535.0;
    if (ay < 0.0) ay = 0.0;
    if (ay > 65535.0) ay = 65535.0;
    *out_x = (int32_t)std::floor(ax);
    *out_y = (int32_t)std::floor(ay);
    return true;
}

static bool send_mouse(int32_t dx, int32_t dy, uint32_t data, DWORD flags) {
    INPUT input;
    memset(&input, 0, sizeof(input));
    input.type = INPUT_MOUSE;
    input.mi.dx = dx;
    input.mi.dy = dy;
    input.mi.mouseData = data;
    input.mi.dwFlags = flags;
    UINT sent = SendInput(1, &input, sizeof(INPUT));
    if (sent != 1) {
        win_log("[input] SendInput(0x%lx) inserted %u of 1 (%lu)", (unsigned long)flags, (unsigned)sent,
            (unsigned long)GetLastError());
        return false;
    }
    return true;
}

static uint32_t input_role_stream_enter(void) {
    uint32_t previous = win_thread_role_current();
    st_thread_role(ST_THREAD_ROLE_STREAM);
    return previous;
}

static void input_role_leave(uint32_t previous) {
    st_thread_role(previous);
}

int32_t st_input_mouse(uint32_t action, double x, double y) {
    win_ensure_dpi_awareness();
    uint32_t previous_role = input_role_stream_enter();
    DWORD flags = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE;
    switch (action) {
        case ST_MOUSE_MOVE:
        case ST_MOUSE_DRAG:
            break;
        case ST_MOUSE_LEFT_DOWN:
            flags |= MOUSEEVENTF_LEFTDOWN;
            break;
        case ST_MOUSE_LEFT_UP:
            flags |= MOUSEEVENTF_LEFTUP;
            break;
        case ST_MOUSE_RIGHT_DOWN:
            flags |= MOUSEEVENTF_RIGHTDOWN;
            break;
        case ST_MOUSE_RIGHT_UP:
            flags |= MOUSEEVENTF_RIGHTUP;
            break;
        default:
            win_log("[input] unknown mouse action %u", (unsigned)action);
            input_role_leave(previous_role);
            return 0;
    }
    int32_t ax = 0, ay = 0;
    if (!map_absolute(x, y, &ax, &ay)) { input_role_leave(previous_role); return 0; }
    int32_t result = send_mouse(ax, ay, 0, flags) ? 1 : 0;
    input_role_leave(previous_role);
    return result;
}

int32_t st_input_scroll(int32_t dx, int32_t dy, uint32_t at_point, double x, double y) {
    win_ensure_dpi_awareness();
    uint32_t previous_role = input_role_stream_enter();
    int ok = 1;
    if (at_point) {
        int32_t ax = 0, ay = 0;
        if (!map_absolute(x, y, &ax, &ay)) { input_role_leave(previous_role); return 0; }
        if (!send_mouse(ax, ay, 0, MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE)) ok = 0;
    }
    // dx and dy are already Windows wheel units (120 per notch), accumulated by the caller.
    if (dy != 0) {
        if (!send_mouse(0, 0, (uint32_t)dy, MOUSEEVENTF_WHEEL)) ok = 0;
    }
    if (dx != 0) {
        if (!send_mouse(0, 0, (uint32_t)dx, MOUSEEVENTF_HWHEEL)) ok = 0;
    }
    input_role_leave(previous_role);
    return ok;
}

int32_t st_cursor_position(double *x, double *y) {
    win_ensure_dpi_awareness();
    if (!x || !y) {
        win_log("[input] cursor_position requires two output pointers");
        return 0;
    }
    POINT point;
    if (!GetCursorPos(&point)) {
        win_log("[input] GetCursorPos failed (%lu)", (unsigned long)GetLastError());
        return 0;
    }
    *x = (double)point.x;
    *y = (double)point.y;
    return 1;
}

// ---- Cursor shape --------------------------------------------------------------------------

typedef struct MaskBits {
    uint8_t *bits;
    size_t stride;
    uint32_t width;
    uint32_t height;
} MaskBits;

static bool read_mask_bits(HBITMAP mask, uint32_t width, uint32_t height, MaskBits *out) {
    memset(out, 0, sizeof(*out));
    if (!mask || width == 0 || height == 0 || width > 4096 || height > 4096) return false;
    size_t stride = (((size_t)width + 31) / 32) * 4;
    if (stride == 0 || height > ((size_t)-1) / stride) return false;
    size_t total = stride * (size_t)height;
    uint8_t *bits = (uint8_t *)calloc(1, total);
    if (!bits) return false;

    struct {
        BITMAPINFO info;
        RGBQUAD extra;
    } bmi;
    memset(&bmi, 0, sizeof(bmi));
    bmi.info.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bmi.info.bmiHeader.biWidth = (LONG)width;
    bmi.info.bmiHeader.biHeight = -(LONG)height;
    bmi.info.bmiHeader.biPlanes = 1;
    bmi.info.bmiHeader.biBitCount = 1;
    bmi.info.bmiHeader.biCompression = BI_RGB;
    bmi.info.bmiColors[0].rgbRed = 0;
    bmi.info.bmiColors[0].rgbGreen = 0;
    bmi.info.bmiColors[0].rgbBlue = 0;
    bmi.extra.rgbRed = 255;
    bmi.extra.rgbGreen = 255;
    bmi.extra.rgbBlue = 255;

    HDC hdc = GetDC(NULL);
    if (!hdc) {
        free(bits);
        return false;
    }
    int lines = GetDIBits(hdc, mask, 0, height, bits, &bmi.info, DIB_RGB_COLORS);
    ReleaseDC(NULL, hdc);
    if (lines != (int)height) {
        free(bits);
        return false;
    }
    out->bits = bits;
    out->stride = stride;
    out->width = width;
    out->height = height;
    return true;
}

static bool read_color_bits(HBITMAP bitmap, uint32_t width, uint32_t height, uint8_t **out) {
    *out = NULL;
    if (!bitmap || width == 0 || height == 0 || width > 4096 || height > 4096) return false;
    size_t total = (size_t)width * (size_t)height * 4;
    uint8_t *bits = (uint8_t *)calloc(1, total);
    if (!bits) return false;
    BITMAPINFO bmi;
    memset(&bmi, 0, sizeof(bmi));
    bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bmi.bmiHeader.biWidth = (LONG)width;
    bmi.bmiHeader.biHeight = -(LONG)height;
    bmi.bmiHeader.biPlanes = 1;
    bmi.bmiHeader.biBitCount = 32;
    bmi.bmiHeader.biCompression = BI_RGB;
    HDC hdc = GetDC(NULL);
    if (!hdc) {
        free(bits);
        return false;
    }
    int lines = GetDIBits(hdc, bitmap, 0, height, bits, &bmi, DIB_RGB_COLORS);
    ReleaseDC(NULL, hdc);
    if (lines != (int)height) {
        free(bits);
        return false;
    }
    *out = bits;
    return true;
}

static uint8_t mask_bit(const MaskBits *mask, uint32_t x, uint32_t y) {
    if (!mask || !mask->bits || x >= mask->width || y >= mask->height) return 0;
    return (mask->bits[(size_t)y * mask->stride + (size_t)(x / 8)] & (0x80u >> (x & 7))) ? 1 : 0;
}

static size_t cursor_shape_from_icon(ICONINFO icon, double scale, StCursorShape *info, uint8_t *rgba, size_t cap) {
    if (!info) {
        win_log("[cursor] cursor_shape requires an info output");
        return 0;
    }
    if (rgba == NULL && cap > 0) {
        win_log("[cursor] cursor_shape requires a pixel buffer when cap is %zu", cap);
        return 0;
    }
    if (!std::isfinite(scale) || scale <= 0.0) {
        win_log("[cursor] cursor_shape rejected scale %f", scale);
        return 0;
    }

    bool ok = false;
    size_t result = 0;
    uint8_t *color = NULL;
    MaskBits mask;
    memset(&mask, 0, sizeof(mask));
    uint8_t *output = NULL;
    size_t out_len = 0;
    uint32_t src_w = 0, src_h = 0;
    bool monochrome = icon.hbmColor == NULL;
    bool color_has_alpha = false;
    uint32_t out_w = 0, out_h = 0, hot_x = 0, hot_y = 0;

    BITMAP bm;
    memset(&bm, 0, sizeof(bm));
    if (monochrome) {
        if (!icon.hbmMask || GetObjectW(icon.hbmMask, sizeof(BITMAP), &bm) == 0 || bm.bmHeight < 2 || bm.bmWidth <= 0) {
            win_log("[cursor] monochrome cursor has no usable mask (%lu)", (unsigned long)GetLastError());
            goto cleanup;
        }
        src_w = (uint32_t)bm.bmWidth;
        src_h = (uint32_t)(bm.bmHeight / 2);
    } else {
        if (GetObjectW(icon.hbmColor, sizeof(BITMAP), &bm) == 0 || bm.bmWidth <= 0 || bm.bmHeight <= 0) {
            win_log("[cursor] color cursor bitmap is invalid (%lu)", (unsigned long)GetLastError());
            goto cleanup;
        }
        src_w = (uint32_t)bm.bmWidth;
        src_h = (uint32_t)bm.bmHeight;
    }
    if (src_w == 0 || src_h == 0 || src_w > 1024 || src_h > 1024) {
        win_log("[cursor] cursor shape size %ux%u is not usable", (unsigned)src_w, (unsigned)src_h);
        goto cleanup;
    }

    {
        double dw = (double)src_w * scale;
        double dh = (double)src_h * scale;
        if (!std::isfinite(dw) || !std::isfinite(dh) || dw < 0.5 || dh < 0.5 || dw > 4096.0 || dh > 4096.0) {
            win_log("[cursor] scaled cursor size %f x %f is not usable", dw, dh);
            goto cleanup;
        }
        out_w = (uint32_t)std::floor(dw + 0.5);
        out_h = (uint32_t)std::floor(dh + 0.5);
        if (out_w == 0 || out_h == 0 || out_w > 4096 || out_h > 4096) {
            win_log("[cursor] scaled cursor size exceeds limit");
            goto cleanup;
        }
        double hx = (double)icon.xHotspot * scale;
        double hy = (double)icon.yHotspot * scale;
        if (!std::isfinite(hx) || !std::isfinite(hy) || hx < 0.0 || hy < 0.0) {
            win_log("[cursor] invalid cursor hotspot");
            goto cleanup;
        }
        uint32_t rounded_x = (uint32_t)std::floor(hx + 0.5);
        uint32_t rounded_y = (uint32_t)std::floor(hy + 0.5);
        hot_x = rounded_x < out_w ? rounded_x : out_w - 1;
        hot_y = rounded_y < out_h ? rounded_y : out_h - 1;
    }

    if (monochrome) {
        if (!read_mask_bits(icon.hbmMask, src_w, src_h * 2, &mask)) {
            win_log("[cursor] could not read monochrome cursor mask (%lu)", (unsigned long)GetLastError());
            goto cleanup;
        }
    } else {
        if (!read_color_bits(icon.hbmColor, src_w, src_h, &color)) {
            win_log("[cursor] could not read color cursor bitmap (%lu)", (unsigned long)GetLastError());
            goto cleanup;
        }
        size_t pixels = (size_t)src_w * (size_t)src_h;
        for (size_t i = 0; i < pixels; i++) {
            if (color[i * 4 + 3] != 0) {
                color_has_alpha = true;
                break;
            }
        }
        if (icon.hbmMask) {
            if (!read_mask_bits(icon.hbmMask, src_w, src_h, &mask)) {
                if (color_has_alpha) {
                    memset(&mask, 0, sizeof(mask));
                } else {
                    win_log("[cursor] could not read color cursor mask (%lu)", (unsigned long)GetLastError());
                    goto cleanup;
                }
            }
        }
    }

    out_len = (size_t)out_w * (size_t)out_h * 4;

    if (rgba && cap > 0) {
        output = (uint8_t *)calloc(1, out_len);
        if (!output) {
            win_log("[cursor] out of memory allocating %zu bytes", out_len);
            goto cleanup;
        }
        for (uint32_t dy = 0; dy < out_h; dy++) {
            uint32_t sy = (uint32_t)(((uint64_t)dy * src_h) / out_h);
            for (uint32_t dx = 0; dx < out_w; dx++) {
                uint32_t sx = (uint32_t)(((uint64_t)dx * src_w) / out_w);
                uint8_t r = 0, g = 0, b = 0, a = 0;
                if (monochrome) {
                    uint8_t and_bit = mask_bit(&mask, sx, sy);
                    uint8_t xor_bit = mask_bit(&mask, sx, sy + src_h);
                    switch ((and_bit << 1) | xor_bit) {
                        case 0:  // AND=0 XOR=0: black
                            r = 0; g = 0; b = 0; a = 255;
                            break;
                        case 1:  // AND=0 XOR=1: white
                            r = 255; g = 255; b = 255; a = 255;
                            break;
                        case 2:  // AND=1 XOR=0: transparent
                            break;
                        default:  // AND=1 XOR=1: invert; RGBA cannot invert the backdrop, so keep a visible gray
                            r = 128; g = 128; b = 128; a = 255;
                            break;
                    }
                } else {
                    size_t offset = ((size_t)sy * src_w + sx) * 4;
                    uint8_t blue = color[offset];
                    uint8_t green = color[offset + 1];
                    uint8_t red = color[offset + 2];
                    if (color_has_alpha) {
                        a = color[offset + 3];
                        if (a == 0) continue;
                        r = (uint8_t)(((uint32_t)red * a + 127) / 255);
                        g = (uint8_t)(((uint32_t)green * a + 127) / 255);
                        b = (uint8_t)(((uint32_t)blue * a + 127) / 255);
                    } else if (mask.bits && mask_bit(&mask, sx, sy)) {
                        continue;  // legacy AND mask bit 1 leaves the desktop untouched
                    } else {
                        r = red; g = green; b = blue; a = 255;
                    }
                }
                size_t dst = ((size_t)dy * out_w + dx) * 4;
                output[dst] = r;
                output[dst + 1] = g;
                output[dst + 2] = b;
                output[dst + 3] = a;
            }
        }
        memcpy(rgba, output, out_len < cap ? out_len : cap);
    }
    info->width = out_w;
    info->height = out_h;
    info->hot_x = hot_x;
    info->hot_y = hot_y;
    result = out_len;
    ok = true;

cleanup:
    if (color) free(color);
    if (mask.bits) free(mask.bits);
    if (output) free(output);
    if (icon.hbmMask) DeleteObject(icon.hbmMask);
    if (icon.hbmColor) DeleteObject(icon.hbmColor);
    return ok ? result : 0;
}

size_t st_cursor_shape(double scale, StCursorShape *info, uint8_t *rgba, size_t cap) {
    win_ensure_dpi_awareness();
    if (!info) {
        win_log("[cursor] cursor_shape requires an info output");
        return 0;
    }
    if (rgba == NULL && cap > 0) {
        win_log("[cursor] cursor_shape requires a pixel buffer when cap is %zu", cap);
        return 0;
    }
    if (!std::isfinite(scale) || scale <= 0.0) {
        win_log("[cursor] cursor_shape rejected scale %f", scale);
        return 0;
    }

    CURSORINFO cursor;
    memset(&cursor, 0, sizeof(cursor));
    cursor.cbSize = sizeof(cursor);
    if (!GetCursorInfo(&cursor)) {
        win_log("[cursor] GetCursorInfo failed (%lu)", (unsigned long)GetLastError());
        return 0;
    }
    if ((cursor.flags & CURSOR_SHOWING) == 0 || !cursor.hCursor) return 0;

    ICONINFO icon;
    memset(&icon, 0, sizeof(icon));
    if (!GetIconInfo(cursor.hCursor, &icon)) {
        win_log("[cursor] GetIconInfo failed (%lu)", (unsigned long)GetLastError());
        return 0;
    }
    return cursor_shape_from_icon(icon, scale, info, rgba, cap);
}

extern "C" size_t st_test_cursor_shape_from_info(const CURSORINFO *cursor, double scale, StCursorShape *info, uint8_t *rgba, size_t cap) {
    win_ensure_dpi_awareness();
    if (!cursor || (cursor->flags & CURSOR_SHOWING) == 0 || !cursor->hCursor) return 0;
    ICONINFO icon;
    memset(&icon, 0, sizeof(icon));
    if (!GetIconInfo(cursor->hCursor, &icon)) return 0;
    return cursor_shape_from_icon(icon, scale, info, rgba, cap);
}

extern "C" size_t st_test_cursor_shape_icon(void *hcursor, double scale, StCursorShape *info, uint8_t *rgba, size_t cap) {
    win_ensure_dpi_awareness();
    if (!hcursor) return 0;
    ICONINFO icon;
    memset(&icon, 0, sizeof(icon));
    if (!GetIconInfo((HICON)hcursor, &icon)) return 0;
    return cursor_shape_from_icon(icon, scale, info, rgba, cap);
}
