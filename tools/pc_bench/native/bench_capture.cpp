// Real desktop capture benchmark for the four capture variants with one own test window.
#include "bench_common.h"

#include "capture_compose.h"
#include "cursor.h"
#include "stale_rects.h"
#include "win_internal.h"

#include <dxgi1_2.h>
#include <dxgi1_5.h>

#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <memory>
#include <mutex>
#include <thread>
#include <mmsystem.h>

namespace bench {

namespace {

const UINT kAcquireTimeoutMs = 20;
const wchar_t kWindowClass[] = L"SidetabCaptureBenchWindow";
const UINT WM_APP_SET_MODE = WM_APP + 1;

struct PrimaryOutput {
    ComPtr<IDXGIAdapter1> adapter;
    ComPtr<IDXGIOutput1> output;
    std::string adapter_name;
    std::wstring device_name;
    int32_t left = 0, top = 0;
    uint32_t width = 0, height = 0;
};

bool find_output_by_device(const wchar_t *device, PrimaryOutput &out) {
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1),
                                    reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) return false;
    for (UINT ai = 0;; ++ai) {
        ComPtr<IDXGIAdapter1> adapter;
        if (FAILED(factory->EnumAdapters1(ai, adapter.GetAddressOf())) || !adapter) break;
        for (UINT oi = 0;; ++oi) {
            ComPtr<IDXGIOutput> output;
            if (FAILED(adapter->EnumOutputs(oi, output.GetAddressOf())) || !output) break;
            DXGI_OUTPUT_DESC desc{};
            if (FAILED(output->GetDesc(&desc))) continue;
            if (_wcsicmp(desc.DeviceName, device) == 0) {
                ComPtr<IDXGIOutput1> output1;
                if (FAILED(output.As(&output1)) || !output1) continue;
                DXGI_ADAPTER_DESC1 adesc{};
                if (SUCCEEDED(adapter->GetDesc1(&adesc))) {
                    out.adapter_name = wide_to_utf8(adesc.Description, wcsnlen(adesc.Description, 128));
                }
                out.adapter = adapter;
                out.output = output1;
                out.device_name = desc.DeviceName;
                return true;
            }
        }
    }
    return false;
}

bool primary_output(PrimaryOutput &out) {
    POINT origin{0, 0};
    HMONITOR monitor = MonitorFromPoint(origin, MONITOR_DEFAULTTOPRIMARY);
    MONITORINFOEXW info{};
    info.cbSize = sizeof(info);
    if (!monitor || !GetMonitorInfoW(monitor, &info)) return false;
    out.left = info.rcMonitor.left;
    out.top = info.rcMonitor.top;
    out.width = static_cast<uint32_t>(info.rcMonitor.right - info.rcMonitor.left);
    out.height = static_cast<uint32_t>(info.rcMonitor.bottom - info.rcMonitor.top);
    out.device_name = info.szDevice;
    return find_output_by_device(info.szDevice, out);
}

struct WindowState {
    HWND hwnd = nullptr;
    int width = 0, height = 0;
    std::vector<uint8_t> background;
    uint8_t *bits = nullptr;
    HDC memdc = nullptr;
    HBITMAP bitmap = nullptr;
    HGDIOBJ old_bitmap = nullptr;
    int mode = 0;  // 0 static, 1 small, 2 full, 3 cursor
    UINT_PTR timer = 0;
    uint64_t frame = 0;
};

void paint_small(uint8_t *canvas, const std::vector<uint8_t> &background, int width, int height,
                 int frame, RECT *dirty_a, RECT *dirty_b, int *dirty_count) {
    *dirty_count = 0;
    int size = 64;
    auto square_rect = [&](int f, RECT &r) {
        int x = static_cast<int>((f * 23) % static_cast<uint64_t>(width - size));
        int y = static_cast<int>((f * 17) % static_cast<uint64_t>(height - size));
        r.left = x;
        r.top = y;
        r.right = x + size;
        r.bottom = y + size;
    };
    auto restore = [&](int f) {
        RECT r;
        square_rect(f, r);
        for (int row = r.top; row < r.bottom; ++row) {
            std::memcpy(canvas + (static_cast<size_t>(row) * width + r.left) * 4,
                        background.data() + (static_cast<size_t>(row) * width + r.left) * 4,
                        static_cast<size_t>(size) * 4);
        }
        dirty_a[*dirty_count] = r;
        *dirty_count += 1;
    };
    if (frame > 1) restore(frame - 1);
    if (frame >= 1) {
        RECT r;
        square_rect(frame, r);
        for (int row = 0; row < size; ++row) {
            uint8_t *dst = canvas + (static_cast<size_t>(r.top + row) * width + r.left) * 4;
            for (int col = 0; col < size; ++col) {
                if (row < 2 || row >= size - 2 || col < 2 || col >= size - 2) {
                    dst[col * 4] = 255;
                    dst[col * 4 + 1] = 240;
                    dst[col * 4 + 2] = 30;
                } else {
                    dst[col * 4] = static_cast<uint8_t>(20 + ((frame * 31) & 127));
                    dst[col * 4 + 1] = static_cast<uint8_t>(120 + ((frame * 13) & 127));
                    dst[col * 4 + 2] = 230;
                }
                dst[col * 4 + 3] = 255;
            }
        }
        dirty_b[*dirty_count] = r;
        *dirty_count += 1;
    }
}

void paint_full(uint8_t *canvas, const std::vector<uint8_t> &background, int width, int height,
                uint64_t frame) {
    uint32_t *dst = reinterpret_cast<uint32_t *>(canvas);
    const uint32_t *src = reinterpret_cast<const uint32_t *>(background.data());
    uint32_t shift = static_cast<uint32_t>((frame * 7) % static_cast<uint64_t>(width));
    for (int row = 0; row < height; ++row) {
        const uint32_t *src_row = src + static_cast<size_t>(row) * width;
        uint32_t *dst_row = dst + static_cast<size_t>(row) * width;
        for (int col = 0; col < width; ++col) {
            uint32_t v = src_row[(col + shift) % width];
            dst_row[col] = (v & 0xFF000000u) | ((v ^ (static_cast<uint32_t>(frame) * 0x00010101u)) &
                                                0x00FFFFFFu);
        }
    }
}

void fill_background(std::vector<uint8_t> &pixels, int w, int h) {
    pixels.resize(static_cast<size_t>(w) * h * 4);
    for (int y = 0; y < h; ++y) {
        uint8_t *row = pixels.data() + static_cast<size_t>(y) * w * 4;
        for (int x = 0; x < w; ++x) {
            int v = (x * 2 + y * 3) & 255;
            row[x * 4] = static_cast<uint8_t>(40 + (v / 3));
            row[x * 4 + 1] = static_cast<uint8_t>(60 + ((x + y) & 127));
            row[x * 4 + 2] = static_cast<uint8_t>(80 + ((x * 3) & 127));
            row[x * 4 + 3] = 255;
        }
    }
    // A few defined static blocks so the picture is not a smooth flat field.
    for (int by = 64; by + 96 < h; by += 192) {
        for (int bx = 64; bx + 160 < w; bx += 256) {
            for (int y = 0; y < 64; ++y) {
                uint8_t *row = pixels.data() + (static_cast<size_t>(by + y) * w + bx) * 4;
                for (int x = 0; x < 128; ++x) {
                    bool on = ((x / 8 + y / 8 + bx / 256) & 1) != 0;
                    uint8_t c = on ? 210 : 35;
                    row[x * 4] = c;
                    row[x * 4 + 1] = static_cast<uint8_t>(on ? 190 : 45);
                    row[x * 4 + 2] = static_cast<uint8_t>(on ? 60 : 100);
                    row[x * 4 + 3] = 255;
                }
            }
        }
    }
    HDC screen = GetDC(nullptr);
    if (screen) {
        HDC dc = CreateCompatibleDC(screen);
        BITMAPINFO bmi{};
        bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        bmi.bmiHeader.biWidth = w;
        bmi.bmiHeader.biHeight = -h;
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = BI_RGB;
        void *bits = nullptr;
        HBITMAP bmp = CreateDIBSection(dc, &bmi, DIB_RGB_COLORS, &bits, nullptr, 0);
        if (bmp && bits) {
            HGDIOBJ old = SelectObject(dc, bmp);
            std::memcpy(bits, pixels.data(), pixels.size());
            HFONT font = CreateFontW(-32, 0, 0, 0, FW_SEMIBOLD, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
                                     OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, ANTIALIASED_QUALITY,
                                     DEFAULT_PITCH | FF_SWISS, L"Segoe UI");
            HGDIOBJ old_font = font ? SelectObject(dc, font) : nullptr;
            SetBkMode(dc, TRANSPARENT);
            SetTextColor(dc, RGB(255, 255, 255));
            RECT text_rect{32, 24, w - 32, 90};
            DrawTextW(dc, L"Sidetab capture test window (closes automatically)", -1, &text_rect,
                      DT_LEFT | DT_SINGLELINE | DT_NOPREFIX);
            GdiFlush();
            if (old_font) SelectObject(dc, old_font);
            if (font) DeleteObject(font);
            SelectObject(dc, old);
            std::memcpy(pixels.data(), bits, pixels.size());
            DeleteObject(bmp);
        }
        DeleteDC(dc);
        ReleaseDC(nullptr, screen);
    }
}

LRESULT CALLBACK window_proc(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam) {
    WindowState *state = reinterpret_cast<WindowState *>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));
    if (msg == WM_NCCREATE) {
        auto *cs = reinterpret_cast<CREATESTRUCTW *>(lparam);
        state = reinterpret_cast<WindowState *>(cs->lpCreateParams);
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(state));
        if (state) state->hwnd = hwnd;
        return TRUE;
    }
    if (!state) return DefWindowProcW(hwnd, msg, wparam, lparam);
    switch (msg) {
        case WM_APP_SET_MODE: {
            state->mode = static_cast<int>(wparam);
            state->frame = 0;
            if (state->timer) {
                KillTimer(hwnd, state->timer);
                state->timer = 0;
            }
            if (state->bits) {
                std::memcpy(state->bits, state->background.data(), state->background.size());
            }
            InvalidateRect(hwnd, nullptr, FALSE);
            UpdateWindow(hwnd);
            if (state->mode != 0) {
                state->timer = SetTimer(hwnd, 1, 16, nullptr);
            }
            return 0;
        }
        case WM_TIMER: {
            if (!state->bits) return 0;
            RECT dirty[2];
            int dirty_count = 0;
            if (state->mode == 1 || state->mode == 3) {
                state->frame++;
                paint_small(state->bits, state->background, state->width, state->height,
                            static_cast<int>(state->frame), &dirty[0], &dirty[1], &dirty_count);
                for (int i = 0; i < dirty_count; ++i) InvalidateRect(hwnd, &dirty[i], FALSE);
            } else if (state->mode == 2) {
                state->frame++;
                paint_full(state->bits, state->background, state->width, state->height, state->frame);
                InvalidateRect(hwnd, nullptr, FALSE);
            }
            return 0;
        }
        case WM_PAINT: {
            PAINTSTRUCT ps;
            HDC dc = BeginPaint(hwnd, &ps);
            if (dc && state->memdc) {
                BitBlt(dc, 0, 0, state->width, state->height, state->memdc, 0, 0, SRCCOPY);
            }
            EndPaint(hwnd, &ps);
            return 0;
        }
        case WM_ERASEBKGND:
            return 1;
        case WM_CLOSE:
            DestroyWindow(hwnd);
            return 0;
        case WM_DESTROY:
            if (state->timer) KillTimer(hwnd, state->timer);
            state->timer = 0;
            state->hwnd = nullptr;
            PostQuitMessage(0);
            return 0;
        default:
            return DefWindowProcW(hwnd, msg, wparam, lparam);
    }
}

bool start_window_thread(WindowState &state, std::thread &thread, std::string &error) {
    WNDCLASSEXW wc{};
    wc.cbSize = sizeof(wc);
    wc.lpfnWndProc = window_proc;
    wc.hInstance = GetModuleHandleW(nullptr);
    wc.lpszClassName = kWindowClass;
    wc.hCursor = LoadCursorW(nullptr, MAKEINTRESOURCEW(32512));
    wc.hbrBackground = nullptr;
    if (!RegisterClassExW(&wc) && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
        error = "RegisterClassExW failed";
        return false;
    }
    state.width = 0;
    state.height = 0;
    PrimaryOutput primary;
    if (!primary_output(primary)) {
        error = "no primary display output found";
        return false;
    }
    state.width = static_cast<int>(primary.width);
    state.height = static_cast<int>(primary.height);
    fill_background(state.background, state.width, state.height);
    HDC screen = GetDC(nullptr);
    if (!screen) {
        error = "GetDC failed";
        return false;
    }
    state.memdc = CreateCompatibleDC(screen);
    ReleaseDC(nullptr, screen);
    if (!state.memdc) {
        error = "CreateCompatibleDC failed";
        return false;
    }
    BITMAPINFO bmi{};
    bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bmi.bmiHeader.biWidth = state.width;
    bmi.bmiHeader.biHeight = -state.height;
    bmi.bmiHeader.biPlanes = 1;
    bmi.bmiHeader.biBitCount = 32;
    bmi.bmiHeader.biCompression = BI_RGB;
    void *bits = nullptr;
    state.bitmap = CreateDIBSection(state.memdc, &bmi, DIB_RGB_COLORS, &bits, nullptr, 0);
    if (!state.bitmap || !bits) {
        error = "CreateDIBSection failed";
        return false;
    }
    state.bits = static_cast<uint8_t *>(bits);
    state.old_bitmap = SelectObject(state.memdc, state.bitmap);
    std::memcpy(state.bits, state.background.data(), state.background.size());

    std::mutex ready_mutex;
    std::condition_variable ready_cv;
    bool ready = false;
    bool ok = false;
    HWND created = nullptr;
    const int32_t win_left = primary.left;
    const int32_t win_top = primary.top;
    thread = std::thread([&, win_left, win_top]() {
        HWND hwnd = CreateWindowExW(WS_EX_TOPMOST | WS_EX_TOOLWINDOW, kWindowClass,
                                    L"Sidetab capture test", WS_POPUP, win_left, win_top,
                                    state.width, state.height, nullptr, nullptr,
                                    GetModuleHandleW(nullptr), &state);
        if (hwnd) {
            ShowWindow(hwnd, SW_SHOWNOACTIVATE);
            SetWindowPos(hwnd, HWND_TOPMOST, win_left, win_top, state.width, state.height,
                         SWP_SHOWWINDOW | SWP_NOACTIVATE);
            UpdateWindow(hwnd);
            ok = true;
        }
        created = hwnd;
        {
            std::lock_guard<std::mutex> lock(ready_mutex);
            ready = true;
        }
        ready_cv.notify_all();
        if (!hwnd) return;
        MSG msg;
        while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        GdiFlush();
    });
    {
        std::unique_lock<std::mutex> lock(ready_mutex);
        ready_cv.wait(lock, [&] { return ready; });
    }
    if (!ok || !created) {
        error = "CreateWindowExW failed";
        return false;
    }
    return true;
}

void stop_window(WindowState &state, std::thread &thread) {
    if (thread.joinable()) {
        if (state.hwnd) {
            PostMessageW(state.hwnd, WM_CLOSE, 0, 0);
        } else {
            PostThreadMessageW(GetThreadId(thread.native_handle()), WM_QUIT, 0, 0);
        }
        thread.join();
    }
    if (state.old_bitmap && state.memdc) SelectObject(state.memdc, state.old_bitmap);
    if (state.bitmap) DeleteObject(state.bitmap);
    if (state.memdc) DeleteDC(state.memdc);
    state.bitmap = nullptr;
    state.memdc = nullptr;
}

struct Variant {
    const char *name;
    bool full_copies;
    bool gpu_cursor;
};

struct CaptureRunner {
    PrimaryOutput output;
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11Device> enc_device;
    ComPtr<ID3D11DeviceContext> enc_context;
    ComPtr<IDXGIOutputDuplication> duplication;
    CaptureComposer composer;
    std::shared_ptr<WinReleaseGate> gate;
    std::vector<DXGI_OUTDUPL_MOVE_RECT> move_rects;
    std::vector<RECT> dirty_rects;
    std::vector<StaleRect> raw_dirty;
    std::vector<StaleRect> cursor_dirty;
    uint32_t capture_width = 0, capture_height = 0;
    int cursor_frame = 0;
    CursorShape cursor_shape;
    std::string error;

    bool init(Variant variant) {
        if (!primary_output(output)) {
            error = "primary output lookup failed";
            return false;
        }
        if (!win_create_d3d11_device(output.adapter.Get(), device, context) ||
            !win_create_d3d11_device(output.adapter.Get(), enc_device, enc_context)) {
            error = "D3D11 device creation failed";
            return false;
        }
        gate = std::make_shared<WinReleaseGate>();
        if (!gate || !gate->ok()) {
            error = "CreateEvent failed for capture gate";
            return false;
        }
        if (!composer.init(device.Get(), context.Get(), enc_device.Get(), enc_context.Get(), gate,
                           variant.gpu_cursor, error)) {
            return false;
        }
        composer.set_full_copies(variant.full_copies);
        composer.set_cursor_shader_enabled(variant.gpu_cursor);
        if (!create_duplication()) return false;
        // Synthetic colour cursor for the cursor-move scenario.
        cursor_shape.kind = CursorShapeKind::Color;
        cursor_shape.width = 32;
        cursor_shape.height = 32;
        cursor_shape.pitch = 32 * 4;
        cursor_shape.data.resize(32 * 32 * 4);
        for (int y = 0; y < 32; ++y) {
            for (int x = 0; x < 32; ++x) {
                size_t i = (static_cast<size_t>(y) * 32 + x) * 4;
                cursor_shape.data[i] = static_cast<uint8_t>(30 + x * 6);
                cursor_shape.data[i + 1] = static_cast<uint8_t>(60 + y * 5);
                cursor_shape.data[i + 2] = 220;
                cursor_shape.data[i + 3] = static_cast<uint8_t>((x + y < 24) ? 255 : 0);
            }
        }
        return true;
    }

    bool create_duplication() {
        duplication.Reset();
        ComPtr<IDXGIOutput5> output5;
        HRESULT hr = E_FAIL;
        if (SUCCEEDED(output.output.As(&output5)) && output5) {
            DXGI_FORMAT formats[1] = {DXGI_FORMAT_B8G8R8A8_UNORM};
            hr = output5->DuplicateOutput1(device.Get(), 0, 1, formats, duplication.GetAddressOf());
            if (FAILED(hr)) {
                duplication.Reset();
                hr = output.output->DuplicateOutput(device.Get(), duplication.GetAddressOf());
            }
        } else {
            hr = output.output->DuplicateOutput(device.Get(), duplication.GetAddressOf());
        }
        if (FAILED(hr) || !duplication) {
            error = "DuplicateOutput failed: " + format_hresult(hr);
            return false;
        }
        DXGI_OUTDUPL_DESC desc{};
        duplication->GetDesc(&desc);
        capture_width = desc.ModeDesc.Width;
        capture_height = desc.ModeDesc.Height;
        if (capture_width == 0 || capture_height == 0) {
            error = "duplication mode has zero size";
            return false;
        }
        if (!composer.reset(capture_width, capture_height, error)) return false;
        return true;
    }

    bool read_dirty_and_move_rects(UINT metadata_bytes, std::vector<StaleRect> &out) {
        out.clear();
        if (metadata_bytes == 0) return true;
        size_t move_capacity =
            (static_cast<size_t>(metadata_bytes) + sizeof(DXGI_OUTDUPL_MOVE_RECT) - 1) /
            sizeof(DXGI_OUTDUPL_MOVE_RECT);
        if (move_capacity > 65536) move_capacity = 65536;
        move_rects.resize(move_capacity);
        UINT got = 0;
        if (FAILED(duplication->GetFrameMoveRects(
                static_cast<UINT>(move_rects.size() * sizeof(DXGI_OUTDUPL_MOVE_RECT)),
                move_rects.data(), &got))) {
            return false;
        }
        size_t move_count = static_cast<size_t>(got) / sizeof(DXGI_OUTDUPL_MOVE_RECT);
        if (move_count > move_rects.size()) move_count = move_rects.size();
        for (size_t i = 0; i < move_count; ++i) {
            const RECT &r = move_rects[i].DestinationRect;
            StaleRect s{};
            s.x = r.left;
            s.y = r.top;
            s.width = static_cast<int32_t>(r.right - r.left);
            s.height = static_cast<int32_t>(r.bottom - r.top);
            out.push_back(s);
        }
        size_t rect_capacity = (static_cast<size_t>(metadata_bytes) + sizeof(RECT) - 1) / sizeof(RECT);
        if (rect_capacity > 65536) rect_capacity = 65536;
        dirty_rects.resize(rect_capacity);
        got = 0;
        if (FAILED(duplication->GetFrameDirtyRects(
                static_cast<UINT>(dirty_rects.size() * sizeof(RECT)), dirty_rects.data(), &got))) {
            return false;
        }
        size_t rect_count = static_cast<size_t>(got) / sizeof(RECT);
        if (rect_count > dirty_rects.size()) rect_count = dirty_rects.size();
        for (size_t i = 0; i < rect_count; ++i) {
            const RECT &r = dirty_rects[i];
            StaleRect s{};
            s.x = r.left;
            s.y = r.top;
            s.width = static_cast<int32_t>(r.right - r.left);
            s.height = static_cast<int32_t>(r.bottom - r.top);
            out.push_back(s);
        }
        return true;
    }

    void update_cursor_for_scenario(int mode, int frame_index) {
        CursorState &cursor = composer.cursor();
        if (mode == 3) {
            cursor.has_shape = true;
            cursor.shape = cursor_shape;
            cursor.visible = true;
            int range_x = capture_width > 120 ? static_cast<int>(capture_width - 100) : 16;
            int range_y = capture_height > 120 ? static_cast<int>(capture_height - 100) : 16;
            double t = static_cast<double>(frame_index) * 0.11;
            cursor.x = 50 + static_cast<int>((std::sin(t) * 0.5 + 0.5) * range_x);
            cursor.y = 50 + static_cast<int>((std::cos(t * 0.8) * 0.5 + 0.5) * range_y);
            cursor_frame = frame_index;
        } else {
            if (cursor.visible || cursor.has_last) {
                cursor.visible = false;
            }
        }
    }

    struct PassStats {
        double seconds = 0.0;
        double frames = 0.0;
        double timeouts = 0.0;
        double total_events = 0.0;
        std::vector<double> capture_ms;
        std::vector<double> acquire_ms;
        std::vector<double> timeout_ms;
        std::vector<double> interval_ms;
        std::vector<double> present_delay_ms;
        std::vector<double> present_interval_ms;
        double missed_presents = 0.0;
        uint64_t last_present = 0;
        double thread_cpu_ms = 0.0;
        double process_cpu_ms = 0.0;
        bool ok = true;
    };

    bool measure(int mode, double seconds, int warmup_ms, PassStats &stats, std::string &err) {
        auto warm_start = std::chrono::steady_clock::now();
        uint64_t last_frame_time = 0;
        bool first = true;
        int local_frame = 0;
        while (std::chrono::duration<double>(std::chrono::steady_clock::now() - warm_start).count() *
                   1000.0 < warmup_ms) {
            // Warmup: run the same path but discard samples.
            if (!one_step(mode, local_frame, nullptr, last_frame_time, first, err)) return false;
        }
        uint64_t thread_cpu0 = thread_cpu_us();
        uint64_t process_cpu0 = process_cpu_us();
        auto measure_start = std::chrono::steady_clock::now();
        for (;;) {
            double elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() -
                                                           measure_start)
                                 .count();
            if (elapsed >= seconds) break;
            if (!one_step(mode, local_frame, &stats, last_frame_time, first, err)) return false;
        }
        stats.seconds = std::chrono::duration<double>(std::chrono::steady_clock::now() - measure_start)
                             .count();
        stats.thread_cpu_ms = static_cast<double>(thread_cpu_us() - thread_cpu0) / 1000.0;
        stats.process_cpu_ms = static_cast<double>(process_cpu_us() - process_cpu0) / 1000.0;
        return true;
    }

    bool one_step(int mode, int &local_frame, PassStats *stats, uint64_t &last_frame_time, bool &first,
                  std::string &err) {
        uint64_t call_start = qpc_now();
        DXGI_OUTDUPL_FRAME_INFO info{};
        ComPtr<IDXGIResource> resource;
        HRESULT hr = duplication->AcquireNextFrame(kAcquireTimeoutMs, &info, resource.GetAddressOf());
        uint64_t acquired = qpc_now();
        if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
            if (stats) {
                stats->timeouts += 1.0;
                stats->total_events += 1.0;
                stats->timeout_ms.push_back(static_cast<double>(acquired - call_start) * 1e6 /
                                            qpc_freq() / 1000.0);
            }
            return true;
        }
        if (FAILED(hr)) {
            if (hr == DXGI_ERROR_ACCESS_LOST) {
                err = "DXGI_ERROR_ACCESS_LOST";
            } else {
                err = "AcquireNextFrame failed: " + format_hresult(hr);
            }
            return false;
        }
        uint64_t process_start = qpc_now();
        try {
            bool shape_changed = false;
            (void)shape_changed;
            raw_dirty.clear();
            cursor_dirty.clear();
            bool had_image = info.LastPresentTime.QuadPart != 0;
            if (stats && had_image) {
                uint64_t present = static_cast<uint64_t>(info.LastPresentTime.QuadPart);
                double tick_ms = 1000.0 / qpc_freq();
                stats->present_delay_ms.push_back(
                    static_cast<double>(static_cast<int64_t>(acquired - present)) * tick_ms);
                if (stats->last_present != 0 && present > stats->last_present) {
                    stats->present_interval_ms.push_back(
                        static_cast<double>(present - stats->last_present) * tick_ms);
                }
                stats->last_present = present;
                if (info.AccumulatedFrames > 1) stats->missed_presents += info.AccumulatedFrames - 1;
            }
            bool first_frame = !composer.has_desktop_frame();
            bool image_copied = false;
            if (had_image) {
                if (!read_dirty_and_move_rects(info.TotalMetadataBufferSize, raw_dirty)) raw_dirty.clear();
                if (resource && composer.desktop()) {
                    ComPtr<ID3D11Texture2D> texture;
                    if (SUCCEEDED(resource.As(&texture)) && texture) {
                        bool unknown_image = first_frame || raw_dirty.empty();
                        std::string copy_error;
                        if (composer.update_desktop(texture.Get(), raw_dirty.data(), raw_dirty.size(),
                                                    unknown_image, copy_error)) {
                            image_copied = true;
                        } else {
                            err = copy_error;
                            duplication->ReleaseFrame();
                            return false;
                        }
                    }
                }
                if (!image_copied) raw_dirty.clear();
            }
            resource.Reset();
            HRESULT release_hr = duplication->ReleaseFrame();
            if (FAILED(release_hr)) {
                // Keep going on a release failure; next acquire usually succeeds.
            }
            if (!composer.has_desktop_frame()) return true;

            local_frame++;
            update_cursor_for_scenario(mode, local_frame);
            if (mode == 3) {
                composer.take_cursor_dirty_rects(false, cursor_dirty);
            } else {
                composer.cursor().visible = false;
                composer.take_cursor_dirty_rects(false, cursor_dirty);
            }
            if (!had_image && cursor_dirty.empty()) return true;
            int slot = -1;
            CaptureComposer::SlotPick pick = composer.pick_slot(slot, err);
            if (pick == CaptureComposer::SlotPick::Failed) {
                duplication->ReleaseFrame();
                return false;
            }
            if (pick == CaptureComposer::SlotPick::Wait) {
                // All slots retained: skip this frame.
                return true;
            }
            if (!composer.compose_slot(slot, err)) return false;
            composer.submit_capture_gpu();
            composer.wait_capture_gpu_query();
            uint64_t done = qpc_now();
            if (stats) {
                stats->frames += 1.0;
                stats->total_events += 1.0;
                stats->capture_ms.push_back(static_cast<double>(done - process_start) * 1e6 /
                                            qpc_freq() / 1000.0);
                stats->acquire_ms.push_back(static_cast<double>(acquired - call_start) * 1e6 /
                                            qpc_freq() / 1000.0);
                if (had_image) {
                    if (last_frame_time != 0) {
                        stats->interval_ms.push_back(static_cast<double>(acquired - last_frame_time) * 1e6 /
                                                     qpc_freq() / 1000.0);
                    }
                    last_frame_time = acquired;
                    first = false;
                }
            } else if (had_image) {
                last_frame_time = acquired;
            }
            return true;
        } catch (...) {
            try {
                duplication->ReleaseFrame();
            } catch (...) {
            }
            err = "capture step exception";
            return false;
        }
    }
};

std::string pass_json(const CaptureRunner::PassStats &s) {
    std::string out = "{";
    out += "\"ok\":" + json_bool(s.ok);
    out += ",\"seconds\":" + json_num(s.seconds, 4);
    out += ",\"frames\":" + json_int(static_cast<long long>(s.frames));
    out += ",\"timeouts\":" + json_int(static_cast<long long>(s.timeouts));
    out += ",\"events\":" + json_int(static_cast<long long>(s.total_events));
    out += ",\"capture_ms\":" + json_summary(s.capture_ms, true);
    out += ",\"acquire_ms\":" + json_summary(s.acquire_ms, false);
    out += ",\"timeout_ms\":" + json_summary(s.timeout_ms, false);
    out += ",\"interval_ms\":" + json_summary(s.interval_ms, false);
    out += ",\"present_delay_ms\":" + json_summary(s.present_delay_ms, false);
    out += ",\"present_interval_ms\":" + json_summary(s.present_interval_ms, false);
    out += ",\"missed_presents\":" + json_int(static_cast<long long>(s.missed_presents));
    double frames = s.frames > 0 ? s.frames : 1.0;
    double secs = s.seconds > 0.001 ? s.seconds : 0.001;
    out += ",\"fps\":" + json_num(s.frames / secs, 2);
    out += ",\"thread_cpu_ms_per_frame\":" + json_num(s.thread_cpu_ms / frames, 4);
    out += ",\"thread_cpu_ms_per_second\":" + json_num(s.thread_cpu_ms / secs, 4);
    out += ",\"process_cpu_ms_per_second\":" + json_num(s.process_cpu_ms / secs, 4);
    out += "}";
    return out;
}

// Keeps every logical processor busy at normal priority, as a game or a build does.
class CpuLoad {
public:
    explicit CpuLoad(bool on) {
        if (!on) return;
        unsigned count = std::max(1u, std::thread::hardware_concurrency());
        for (unsigned i = 0; i < count; ++i) {
            threads_.emplace_back([this]() {
                volatile uint64_t spin = 0;
                while (!stop_.load(std::memory_order_relaxed)) spin = spin + 1;
            });
        }
    }
    ~CpuLoad() {
        stop_.store(true);
        for (auto &thread : threads_) thread.join();
    }

private:
    std::atomic<bool> stop_{false};
    std::vector<std::thread> threads_;
};

// The capture thread with its thread role: thread priorities against MMCSS, interleaved.
std::string run_role_bench(HWND window, double seconds, int rounds, bool &any_error) {
    const char *load_names[2] = {"idle", "loaded"};
    const char *role_names[2] = {"priority", "mmcss"};
    const char *scenario_names[2] = {"small", "full"};
    const int scenario_modes[2] = {1, 2};
    std::string passes[2][2][2];
    bool joined_mmcss = false;
    for (int li = 0; li < 2; ++li) {
        CpuLoad load(li == 1);
        for (int si = 0; si < 2; ++si) {
            SendMessageW(window, WM_APP_SET_MODE, static_cast<WPARAM>(scenario_modes[si]), 0);
            for (int round = 0; round < rounds; ++round) {
                for (int order = 0; order < 2; ++order) {
                    int ri = (order + round) % 2;
                    CaptureRunner runner;
                    std::string err;
                    CaptureRunner::PassStats stats;
                    bool ok = runner.init(Variant{"stale-gpu", false, true});
                    if (ok) {
                        win_thread_role_set_task(ri == 1 ? L"Capture" : nullptr);
                        st_thread_role(ST_THREAD_ROLE_CAPTURE);
                        if (ri == 1 && win_thread_role_task()) joined_mmcss = true;
                        ok = runner.measure(scenario_modes[si], seconds, 150, stats, err);
                        st_thread_role(ST_THREAD_ROLE_NORMAL);
                    }
                    if (!ok) {
                        any_error = true;
                        stats.ok = false;
                    }
                    std::string pj = pass_json(stats);
                    if (!ok) {
                        pj.pop_back();
                        pj += ",\"error\":" + json_string(err.empty() ? runner.error : err) + "}";
                    }
                    std::string &list = passes[li][ri][si];
                    if (!list.empty()) list += ",";
                    list += pj;
                    runner.duplication.Reset();
                    runner.composer.clear_slots();
                    Sleep(15);
                }
            }
        }
    }
    win_thread_role_set_task(nullptr);
    std::string out = "{\"rounds\":" + json_int(rounds) + ",\"mmcss_joined\":" + json_bool(joined_mmcss);
    for (int li = 0; li < 2; ++li) {
        out += "," + json_string(load_names[li]) + ":{";
        for (int ri = 0; ri < 2; ++ri) {
            if (ri) out += ",";
            out += json_string(role_names[ri]) + ":{";
            for (int si = 0; si < 2; ++si) {
                if (si) out += ",";
                out += json_string(scenario_names[si]) + ":[" + passes[li][ri][si] + "]";
            }
            out += "}";
        }
        out += "}";
    }
    out += "}";
    return out;
}

}  // namespace

std::string run_capture_bench(const Args &args) {
    const double measure_seconds = std::max(0.4, std::min(3.0, args.number(L"--seconds", 1.1)));
    const int passes = static_cast<int>(std::max(1.0, std::min(4.0, args.number(L"--passes", 2))));
    const int role_rounds = static_cast<int>(std::max(0.0, std::min(8.0, args.number(L"--role-rounds", 4))));
    std::string result = "{\"ok\":false";
    WindowState window;
    std::thread window_thread;
    std::string error;
    if (!start_window_thread(window, window_thread, error)) {
        result += ",\"error\":" + json_string(error) + "}";
        if (window_thread.joinable()) window_thread.join();
        return result;
    }
    timeBeginPeriod(1);
    PrimaryOutput info;
    primary_output(info);
    bool hardware = false;
    if (info.adapter) {
        DXGI_ADAPTER_DESC1 adesc{};
        if (SUCCEEDED(info.adapter->GetDesc1(&adesc))) {
            bool software = (adesc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0 ||
                            (adesc.VendorId == 0x1414 && adesc.DeviceId == 0x008c);
            hardware = !software;
        }
    }
    result = "{\"ok\":true";
    result += ",\"hardware\":" + json_bool(hardware);
    result += ",\"adapter\":" + json_string(info.adapter_name);
    result += ",\"display\":{\"device\":" + json_string(info.device_name) +
              ",\"width\":" + json_int(static_cast<long long>(window.width)) +
              ",\"height\":" + json_int(static_cast<long long>(window.height)) + "}";
    result += ",\"measure_seconds\":" + json_num(measure_seconds, 2);
    result += ",\"passes\":" + json_int(passes);
    result += ",\"note\":\"cursor move uses synthetic cursor state in the capture composer; the real pointer is never moved\"";

    const char *scenario_names[4] = {"static", "small", "full", "cursor"};
    const int scenario_modes[4] = {0, 1, 2, 3};
    const Variant variants[4] = {
        {"stale-gpu", false, true},
        {"stale-cpu", false, false},
        {"full-gpu", true, true},
        {"full-cpu", true, false},
    };
    result += ",\"scenarios\":{";
    bool first_scenario = true;
    bool any_error = false;
    for (int si = 0; si < 4; ++si) {
        if (!first_scenario) result += ",";
        first_scenario = false;
        result += json_string(scenario_names[si]) + ":{";
        SendMessageW(window.hwnd, WM_APP_SET_MODE, static_cast<WPARAM>(scenario_modes[si]), 0);
        if (scenario_modes[si] == 0) Sleep(250);
        bool first_variant = true;
        for (int vi = 0; vi < 4; ++vi) {
            if (!first_variant) result += ",";
            first_variant = false;
            result += json_string(variants[vi].name) + ":[";
            for (int pass = 0; pass < passes; ++pass) {
                if (pass) result += ",";
                CaptureRunner runner;
                std::string err;
                bool ok = runner.init(variants[vi]);
                CaptureRunner::PassStats stats;
                if (ok) {
                    ok = runner.measure(scenario_modes[si], measure_seconds,
                                        pass == 0 ? 260 : 120, stats, err);
                }
                if (!ok) {
                    any_error = true;
                    stats.ok = false;
                }
                std::string pj = pass_json(stats);
                if (!ok) {
                    pj.pop_back();
                    pj += ",\"error\":" + json_string(err.empty() ? runner.error : err) + "}";
                }
                result += pj;
                // Let the previous duplication go before the next init.
                runner.duplication.Reset();
                runner.composer.clear_slots();
                Sleep(15);
            }
            result += "]";
        }
        result += "}";
    }
    result += "}";
    if (role_rounds > 0) {
        result += ",\"roles\":" + run_role_bench(window.hwnd, measure_seconds, role_rounds, any_error);
    }
    result += ",\"errors\":" + json_bool(any_error);
    if (window.hwnd) SendMessageW(window.hwnd, WM_APP_SET_MODE, 0, 0);
    stop_window(window, window_thread);
    timeEndPeriod(1);
    result += ",\"window_closed\":true}";
    return result;
}

}  // namespace bench
