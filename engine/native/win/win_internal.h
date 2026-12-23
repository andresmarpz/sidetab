// Private helpers shared by the Windows native bindings.
#pragma once
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>

#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#include "../platform.h"

// Applies the per-executable NVIDIA DRS profile once; no-op without an NVIDIA driver.
void win_nvapi_drs_apply(void);

// Sets per-monitor-v2 DPI awareness once per process, before coordinates are read.
void win_ensure_dpi_awareness(void);

// A QueryPerformanceCounter value in the microseconds of st_now_us.
uint64_t win_qpc_to_us(uint64_t ticks);
// The scheduling role currently set by st_thread_role on the calling thread.
uint32_t win_thread_role_current(void);
// The MMCSS task handle of the calling thread, or NULL.
HANDLE win_thread_role_task(void);
// For tests and benchmarks: the MMCSS task that roles join. NULL: thread priorities only.
void win_thread_role_set_task(const wchar_t *task);

#ifdef __cplusplus
// MMCSS keeps a task handle until it is reverted, so a native thread must leave its role.
struct WinThreadRole {
    explicit WinThreadRole(uint32_t role) { st_thread_role(role); }
    ~WinThreadRole() { st_thread_role(ST_THREAD_ROLE_NORMAL); }
    WinThreadRole(const WinThreadRole &) = delete;
    WinThreadRole &operator=(const WinThreadRole &) = delete;
};
#endif

// Appends to a caller buffer while always tracking the full length.
typedef struct WinOut {
    uint8_t *out;
    size_t cap;
    size_t len;
} WinOut;

static inline void win_out_init(WinOut *w, uint8_t *out, size_t cap) {
    w->out = out;
    w->cap = cap;
    w->len = 0;
}

static inline void win_out_bytes(WinOut *w, const void *data, size_t n) {
    if (!data || n == 0) return;
    if (w->out && w->len < w->cap) {
        size_t room = w->cap - w->len;
        memcpy(w->out + w->len, data, n < room ? n : room);
    }
    if (n > (size_t)-1 - w->len) {
        w->len = (size_t)-1;
    } else {
        w->len += n;
    }
}

static inline size_t win_wide_len(const wchar_t *s, size_t max) {
    size_t n = 0;
    while (n < max && s[n] != 0) n++;
    return n;
}

// Copies min(cap, len) bytes and returns the full length.
static inline size_t win_copy_out(uint8_t *out, size_t cap, const void *data, size_t len) {
    if (out && cap && len) memcpy(out, data, len < cap ? len : cap);
    return len;
}

// Allocates a NUL-terminated wide copy of UTF-8 bytes. Returns NULL and sets err on failure.
static inline wchar_t *win_utf8_to_wide(const uint8_t *utf8, size_t len, DWORD *err) {
    if (err) *err = 0;
    if (len > 0x7fffffff) {
        if (err) *err = ERROR_BAD_LENGTH;
        return NULL;
    }
    if (len == 0) {
        wchar_t *empty = (wchar_t *)calloc(1, sizeof(wchar_t));
        if (!empty && err) *err = ERROR_NOT_ENOUGH_MEMORY;
        return empty;
    }
    int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, (const char *)utf8, (int)len, NULL, 0);
    if (count <= 0) {
        if (err) *err = GetLastError();
        return NULL;
    }
    wchar_t *wide = (wchar_t *)malloc(((size_t)count + 1) * sizeof(wchar_t));
    if (!wide) {
        if (err) *err = ERROR_NOT_ENOUGH_MEMORY;
        return NULL;
    }
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, (const char *)utf8, (int)len, wide, count) != count) {
        if (err) *err = GetLastError();
        free(wide);
        return NULL;
    }
    wide[count] = 0;
    return wide;
}

// Converts a wide string (without needing NUL) to UTF-8, truncating to cap and returning full length.
static inline size_t win_wide_to_utf8(const wchar_t *wide, size_t wide_len, uint8_t *out, size_t cap) {
    if (!wide || wide_len == 0) return 0;
    if (wide_len > 0x7fffffff) return 0;
    int full = WideCharToMultiByte(CP_UTF8, 0, wide, (int)wide_len, NULL, 0, NULL, NULL);
    if (full <= 0) return 0;
    if (out && cap >= (size_t)full) {
        if (WideCharToMultiByte(CP_UTF8, 0, wide, (int)wide_len, (char *)out, (int)cap, NULL, NULL) <= 0) return 0;
        return (size_t)full;
    }
    uint8_t stack[512];
    if ((size_t)full <= sizeof(stack)) {
        if (WideCharToMultiByte(CP_UTF8, 0, wide, (int)wide_len, (char *)stack, (int)sizeof(stack), NULL, NULL) <= 0)
            return 0;
        return win_copy_out(out, cap, stack, (size_t)full);
    }
    uint8_t *buf = (uint8_t *)malloc((size_t)full);
    if (!buf) return 0;
    if (WideCharToMultiByte(CP_UTF8, 0, wide, (int)wide_len, (char *)buf, full, NULL, NULL) <= 0) {
        free(buf);
        return 0;
    }
    size_t result = win_copy_out(out, cap, buf, (size_t)full);
    free(buf);
    return result;
}

// Appends the UTF-8 form of a wide string to an output accumulator.
static inline void win_out_wide(WinOut *w, const wchar_t *wide, size_t wide_len) {
    if (!wide || wide_len == 0) return;
    uint8_t stack[512];
    int full = 0;
    if (wide_len <= 0x7fffffff) full = WideCharToMultiByte(CP_UTF8, 0, wide, (int)wide_len, NULL, 0, NULL, NULL);
    if (full <= 0) return;
    if ((size_t)full <= sizeof(stack)) {
        if (WideCharToMultiByte(CP_UTF8, 0, wide, (int)wide_len, (char *)stack, (int)sizeof(stack), NULL, NULL) == full) {
            win_out_bytes(w, stack, (size_t)full);
        }
        return;
    }
    char *buf = (char *)malloc((size_t)full);
    if (!buf) return;
    if (WideCharToMultiByte(CP_UTF8, 0, wide, (int)wide_len, buf, full, NULL, NULL) == full) {
        win_out_bytes(w, buf, (size_t)full);
    }
    free(buf);
}

// Checks whether an ASCII lowercase needle occurs in a wide string, ASCII case-insensitively.
static inline bool win_wide_contains_ci(const wchar_t *wide, const char *needle) {
    if (!wide || !needle || !needle[0]) return false;
    size_t nlen = strlen(needle);
    for (size_t i = 0; wide[i] != 0; i++) {
        size_t j = 0;
        while (j < nlen && wide[i + j] != 0) {
            wchar_t c = wide[i + j];
            if (c >= 'A' && c <= 'Z') c = (wchar_t)(c - 'A' + 'a');
            if ((char)c != needle[j]) break;
            j++;
        }
        if (j == nlen) return true;
    }
    return false;
}

static inline bool win_wide_eq_ci(const wchar_t *a, const wchar_t *b) {
    if (!a || !b) return a == b;
    DWORD i = 0;
    for (;;) {
        wchar_t ca = a[i];
        wchar_t cb = b[i];
        if (ca >= 'A' && ca <= 'Z') ca = (wchar_t)(ca - 'A' + 'a');
        if (cb >= 'A' && cb <= 'Z') cb = (wchar_t)(cb - 'A' + 'a');
        if (ca != cb) return false;
        if (ca == 0) return true;
        i++;
    }
}

