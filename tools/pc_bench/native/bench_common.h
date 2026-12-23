// Shared helpers for the Windows PC benchmark helper.
#pragma once
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <shellapi.h>

#include <algorithm>
#include <cmath>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "win.h"

namespace bench {

struct Args {
    std::vector<std::wstring> values;

    bool flag(const wchar_t *name) const {
        for (const auto &v : values) {
            if (v == name) return true;
        }
        return false;
    }

    std::wstring option(const wchar_t *name, const wchar_t *fallback = L"") const {
        for (size_t i = 0; i + 1 < values.size(); ++i) {
            if (values[i] == name) return values[i + 1];
        }
        return fallback;
    }

    double number(const wchar_t *name, double fallback) const {
        std::wstring text = option(name, L"");
        if (text.empty()) return fallback;
        wchar_t *end = nullptr;
        double v = wcstod(text.c_str(), &end);
        if (end == text.c_str() || !std::isfinite(v)) return fallback;
        return v;
    }
};

inline Args parse_args() {
    Args args;
    int argc = 0;
    LPWSTR *argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (!argv) return args;
    for (int i = 1; i < argc; ++i) {
        args.values.push_back(argv[i]);
    }
    LocalFree(argv);
    return args;
}

inline std::string wide_to_utf8(const wchar_t *text, size_t len) {
    if (!text || len == 0) return std::string();
    int needed = WideCharToMultiByte(CP_UTF8, 0, text, static_cast<int>(len), nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return std::string();
    std::string out(static_cast<size_t>(needed), '\0');
    WideCharToMultiByte(CP_UTF8, 0, text, static_cast<int>(len), &out[0], needed, nullptr, nullptr);
    return out;
}

inline std::string wide_to_utf8(const std::wstring &text) {
    return wide_to_utf8(text.c_str(), text.size());
}

inline std::wstring utf8_to_wide(const char *text) {
    if (!text || !*text) return std::wstring();
    int needed = MultiByteToWideChar(CP_UTF8, 0, text, -1, nullptr, 0);
    if (needed <= 0) return std::wstring();
    std::wstring out(static_cast<size_t>(needed - 1), L'\0');
    if (needed > 1) MultiByteToWideChar(CP_UTF8, 0, text, -1, &out[0], needed);
    return out;
}

inline bool write_file_double(const wchar_t *path, const std::string &data) {
    HANDLE handle = CreateFileW(path, GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS,
                                FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle == INVALID_HANDLE_VALUE) return false;
    const char *ptr = data.data();
    size_t left = data.size();
    bool ok = true;
    while (left > 0) {
        DWORD chunk = static_cast<DWORD>(left > 0x7fffffff ? 0x7fffffff : left);
        DWORD written = 0;
        if (!WriteFile(handle, ptr, chunk, &written, nullptr) || written == 0) {
            ok = false;
            break;
        }
        ptr += written;
        left -= written;
    }
    CloseHandle(handle);
    return ok;
}

inline bool read_file_double(const wchar_t *path, std::string &out) {
    HANDLE handle = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr,
                                OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle == INVALID_HANDLE_VALUE) return false;
    LARGE_INTEGER size{};
    if (!GetFileSizeEx(handle, &size) || size.QuadPart < 0 || size.QuadPart > 512ll * 1024 * 1024) {
        CloseHandle(handle);
        return false;
    }
    out.resize(static_cast<size_t>(size.QuadPart));
    size_t got = 0;
    while (got < out.size()) {
        DWORD n = 0;
        DWORD want = static_cast<DWORD>(std::min<size_t>(out.size() - got, 1u << 20));
        if (!ReadFile(handle, &out[got], want, &n, nullptr) || n == 0) break;
        got += n;
    }
    out.resize(got);
    CloseHandle(handle);
    return true;
}

inline std::string json_string(const std::string &text) {
    std::string out = "\"";
    for (unsigned char c : text) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                } else {
                    out += static_cast<char>(c);
                }
        }
    }
    out += "\"";
    return out;
}

inline std::string json_string(const std::wstring &text) {
    return json_string(wide_to_utf8(text));
}

inline std::string json_num(double v, int decimals = 3) {
    if (!std::isfinite(v)) return "null";
    char buf[64];
    std::snprintf(buf, sizeof(buf), "%.*f", decimals, v);
    return std::string(buf);
}

inline std::string json_bool(bool v) { return v ? "true" : "false"; }

inline std::string json_int(long long v) {
    char buf[64];
    std::snprintf(buf, sizeof(buf), "%lld", v);
    return std::string(buf);
}

inline std::string json_u64(unsigned long long v) {
    char buf[64];
    std::snprintf(buf, sizeof(buf), "%llu", v);
    return std::string(buf);
}

inline double percentile_sorted(const std::vector<double> &sorted, double p) {
    if (sorted.empty()) return 0.0;
    if (p <= 0.0) return sorted.front();
    if (p >= 1.0) return sorted.back();
    double rank = (static_cast<double>(sorted.size()) - 1.0) * p;
    size_t lo = static_cast<size_t>(std::floor(rank));
    size_t hi = static_cast<size_t>(std::ceil(rank));
    double frac = rank - static_cast<double>(lo);
    if (hi >= sorted.size()) hi = sorted.size() - 1;
    return sorted[lo] * (1.0 - frac) + sorted[hi] * frac;
}

struct Summary {
    size_t n = 0;
    double p50 = 0.0, p95 = 0.0, p99 = 0.0, min = 0.0, max = 0.0, mean = 0.0;
};

inline Summary summarize(std::vector<double> values) {
    Summary s;
    if (values.empty()) return s;
    s.n = values.size();
    double sum = 0.0;
    for (double v : values) sum += v;
    s.mean = sum / static_cast<double>(values.size());
    std::sort(values.begin(), values.end());
    s.min = values.front();
    s.max = values.back();
    s.p50 = percentile_sorted(values, 0.50);
    s.p95 = percentile_sorted(values, 0.95);
    s.p99 = percentile_sorted(values, 0.99);
    return s;
}

inline std::string json_summary(const Summary &s, bool with_samples = false,
                                const std::vector<double> *samples = nullptr) {
    std::string out = "{\"n\":" + json_int(static_cast<long long>(s.n)) +
                      ",\"p50\":" + json_num(s.p50) +
                      ",\"p95\":" + json_num(s.p95) +
                      ",\"p99\":" + json_num(s.p99) +
                      ",\"min\":" + json_num(s.min) +
                      ",\"max\":" + json_num(s.max) +
                      ",\"mean\":" + json_num(s.mean);
    if (with_samples && samples) {
        out += ",\"samples\":[";
        for (size_t i = 0; i < samples->size(); ++i) {
            if (i) out += ",";
            out += json_num((*samples)[i], 4);
        }
        out += "]";
    }
    out += "}";
    return out;
}

inline std::string json_summary(const std::vector<double> &values, bool with_samples = false) {
    Summary s = summarize(values);
    return json_summary(s, with_samples, &values);
}

inline uint64_t qpc_now() {
    LARGE_INTEGER c;
    QueryPerformanceCounter(&c);
    return static_cast<uint64_t>(c.QuadPart);
}

inline double qpc_freq() {
    static const double freq = []() {
        LARGE_INTEGER f;
        QueryPerformanceFrequency(&f);
        return static_cast<double>(f.QuadPart);
    }();
    return freq;
}

inline double us_since(uint64_t start) {
    return static_cast<double>(qpc_now() - start) * 1e6 / qpc_freq();
}

// User + system CPU time of the calling process in microseconds.
inline uint64_t process_cpu_us() {
    FILETIME creation{}, exit_time{}, kernel{}, user{};
    if (!GetProcessTimes(GetCurrentProcess(), &creation, &exit_time, &kernel, &user)) return 0;
    ULARGE_INTEGER k{}, u{};
    k.LowPart = kernel.dwLowDateTime;
    k.HighPart = kernel.dwHighDateTime;
    u.LowPart = user.dwLowDateTime;
    u.HighPart = user.dwHighDateTime;
    return (k.QuadPart + u.QuadPart) / 10ull;
}

inline uint64_t thread_cpu_us() {
    FILETIME creation{}, exit_time{}, kernel{}, user{};
    if (!GetThreadTimes(GetCurrentThread(), &creation, &exit_time, &kernel, &user)) return 0;
    ULARGE_INTEGER k{}, u{};
    k.LowPart = kernel.dwLowDateTime;
    k.HighPart = kernel.dwHighDateTime;
    u.LowPart = user.dwLowDateTime;
    u.HighPart = user.dwHighDateTime;
    return (k.QuadPart + u.QuadPart) / 10ull;
}

inline std::string cpu_json(double ms_per_frame, double ms_per_second) {
    return "{\"ms_per_frame\":" + json_num(ms_per_frame) +
           ",\"ms_per_second\":" + json_num(ms_per_second) + "}";
}

inline bool set_dpi_awareness() {
    HMODULE user32 = GetModuleHandleW(L"user32.dll");
    typedef BOOL(WINAPI *SetDpiCtxFn)(HANDLE);
    if (!user32) return false;
    FARPROC proc = GetProcAddress(user32, "SetProcessDpiAwarenessContext");
    if (proc) {
        auto fn = reinterpret_cast<SetDpiCtxFn>(proc);
        // DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 is (HANDLE)-4.
        if (fn(reinterpret_cast<HANDLE>(static_cast<intptr_t>(-4)))) return true;
    }
    return false;
}

inline std::string format_hresult(HRESULT hr) {
    char buf[32];
    std::snprintf(buf, sizeof(buf), "0x%08lX", static_cast<unsigned long>(hr));
    return std::string(buf);
}

}  // namespace bench
