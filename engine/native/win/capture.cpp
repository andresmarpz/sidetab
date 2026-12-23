// DXGI Desktop Duplication capture with cursor compositing and lossless stills.
#include "win.h"

#include <dxgi1_2.h>
#include <dxgi1_5.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstring>
#include <cwchar>
#include <exception>
#include <memory>
#include <mutex>
#include <new>
#include <string>
#include <thread>
#include <vector>

namespace {

constexpr int MAX_RING_SLOTS = 8;
constexpr UINT ACQUIRE_TIMEOUT_MS = 20;

static int32_t sat_i32(int64_t value) {
    if (value > INT32_MAX) return INT32_MAX;
    if (value < INT32_MIN) return INT32_MIN;
    return static_cast<int32_t>(value);
}

static int32_t clamp_i32(double value) {
    if (value >= static_cast<double>(INT32_MAX)) return INT32_MAX;
    if (value <= static_cast<double>(INT32_MIN)) return INT32_MIN;
    return static_cast<int32_t>(value);
}

struct DirtyRect {
    int32_t x = 0;
    int32_t y = 0;
    int32_t width = 0;
    int32_t height = 0;
};

static bool dirty_clip(const DirtyRect &rect, uint32_t max_w, uint32_t max_h, DirtyRect &out) {
    int64_t x0 = rect.x > 0 ? rect.x : 0;
    int64_t y0 = rect.y > 0 ? rect.y : 0;
    int64_t x1 = static_cast<int64_t>(rect.x) + rect.width;
    int64_t y1 = static_cast<int64_t>(rect.y) + rect.height;
    if (x1 > static_cast<int64_t>(max_w)) x1 = static_cast<int64_t>(max_w);
    if (y1 > static_cast<int64_t>(max_h)) y1 = static_cast<int64_t>(max_h);
    if (x1 > x0 && y1 > y0) {
        out.x = sat_i32(x0);
        out.y = sat_i32(y0);
        out.width = sat_i32(x1 - x0);
        out.height = sat_i32(y1 - y0);
        return true;
    }
    return false;
}

static DirtyRect dirty_from_rect(const RECT &r) {
    DirtyRect out;
    out.x = sat_i32(r.left);
    out.y = sat_i32(r.top);
    out.width = sat_i32(static_cast<int64_t>(r.right) - r.left);
    out.height = sat_i32(static_cast<int64_t>(r.bottom) - r.top);
    return out;
}

static bool dirty_scale(const DirtyRect &r, uint32_t src_w, uint32_t src_h, uint32_t dst_w, uint32_t dst_h,
                        DirtyRect &out) {
    if (src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0 || r.width <= 0 || r.height <= 0) {
        return false;
    }
    if (src_w == dst_w && src_h == dst_h) return dirty_clip(r, dst_w, dst_h, out);
    double sx = static_cast<double>(dst_w) / static_cast<double>(src_w);
    double sy = static_cast<double>(dst_h) / static_cast<double>(src_h);
    int32_t x0 = clamp_i32(std::floor(static_cast<double>(r.x) * sx));
    int32_t y0 = clamp_i32(std::floor(static_cast<double>(r.y) * sy));
    int32_t x1 = clamp_i32(std::ceil(static_cast<double>(static_cast<int64_t>(r.x) + r.width) * sx));
    int32_t y1 = clamp_i32(std::ceil(static_cast<double>(static_cast<int64_t>(r.y) + r.height) * sy));
    DirtyRect scaled;
    scaled.x = x0;
    scaled.y = y0;
    scaled.width = sat_i32(static_cast<int64_t>(x1) - x0);
    scaled.height = sat_i32(static_cast<int64_t>(y1) - y0);
    return dirty_clip(scaled, dst_w, dst_h, out);
}

static bool safe_bgra_size(uint32_t width, uint32_t height, size_t &bytes) {
    if (width == 0 || height == 0) return false;
    size_t w = static_cast<size_t>(width);
    size_t h = static_cast<size_t>(height);
    if (w > SIZE_MAX / h) return false;
    size_t pixels = w * h;
    if (pixels > SIZE_MAX / 4) return false;
    bytes = pixels * 4;
    return true;
}

enum class CursorShapeKind { Monochrome, Color, MaskedColor };

struct CursorShape {
    CursorShapeKind kind = CursorShapeKind::Color;
    uint32_t width = 0;
    uint32_t height = 0;
    uint32_t pitch = 0;
    std::vector<uint8_t> data;

    uint32_t visible_height() const {
        return kind == CursorShapeKind::Monochrome ? height / 2 : height;
    }
};

struct CursorState {
    bool has_shape = false;
    CursorShape shape;
    bool visible = false;
    int32_t x = 0;
    int32_t y = 0;
    bool has_last = false;
    DirtyRect last_drawn;

    bool current_rect(uint32_t frame_w, uint32_t frame_h, DirtyRect &out) const {
        if (!visible || !has_shape) return false;
        uint32_t h = shape.visible_height();
        if (shape.width == 0 || h == 0) return false;
        DirtyRect rect;
        rect.x = x;
        rect.y = y;
        rect.width = sat_i32(shape.width);
        rect.height = sat_i32(h);
        return dirty_clip(rect, frame_w, frame_h, out);
    }

    void take_dirty_rects(uint32_t frame_w, uint32_t frame_h, bool shape_changed, std::vector<DirtyRect> &out) {
        DirtyRect now;
        bool has_now = current_rect(frame_w, frame_h, now);
        bool same = has_now == has_last &&
                    (!has_now || (now.x == last_drawn.x && now.y == last_drawn.y && now.width == last_drawn.width &&
                                  now.height == last_drawn.height));
        if (shape_changed || !same) {
            if (has_last) out.push_back(last_drawn);
            if (has_now) out.push_back(now);
            has_last = has_now;
            if (has_now) last_drawn = now;
        }
    }
};

// Software cursor compositing: monochrome, color and masked-color pointer shapes.
static void composite_cursor_bgra(std::vector<uint8_t> &dst, size_t dst_stride, int32_t buf_origin_x,
                                  int32_t buf_origin_y, uint32_t buf_w, uint32_t buf_h, const CursorShape &shape,
                                  int32_t pos_x, int32_t pos_y) {
    uint32_t vis_h = shape.visible_height();
    if (shape.width == 0 || vis_h == 0 || buf_w == 0 || buf_h == 0) return;
    size_t pitch = shape.pitch;

    for (uint32_t sy = 0; sy < vis_h; ++sy) {
        int64_t fy = static_cast<int64_t>(pos_y) + sy;
        int64_t dy = fy - buf_origin_y;
        if (dy < 0 || dy >= static_cast<int64_t>(buf_h)) continue;
        for (uint32_t sx = 0; sx < shape.width; ++sx) {
            int64_t fx = static_cast<int64_t>(pos_x) + sx;
            int64_t dx = fx - buf_origin_x;
            if (dx < 0 || dx >= static_cast<int64_t>(buf_w)) continue;
            size_t dst_idx = static_cast<size_t>(dy) * dst_stride + static_cast<size_t>(dx) * 4;
            if (dst_idx + 4 > dst.size()) continue;

            switch (shape.kind) {
                case CursorShapeKind::Monochrome: {
                    size_t byte_col = static_cast<size_t>(sx) / 8;
                    uint8_t mask = static_cast<uint8_t>(0x80u >> (static_cast<size_t>(sx) & 7));
                    size_t and_off = static_cast<size_t>(sy) * pitch + byte_col;
                    size_t xor_off = (static_cast<size_t>(sy) + vis_h) * pitch + byte_col;
                    if (and_off >= shape.data.size() || xor_off >= shape.data.size()) continue;
                    bool and_bit = (shape.data[and_off] & mask) != 0;
                    bool xor_bit = (shape.data[xor_off] & mask) != 0;
                    if (!and_bit && !xor_bit) {
                        dst[dst_idx] = 0;
                        dst[dst_idx + 1] = 0;
                        dst[dst_idx + 2] = 0;
                        dst[dst_idx + 3] = 255;
                    } else if (!and_bit && xor_bit) {
                        dst[dst_idx] = 255;
                        dst[dst_idx + 1] = 255;
                        dst[dst_idx + 2] = 255;
                        dst[dst_idx + 3] = 255;
                    } else if (and_bit && !xor_bit) {
                        // Transparent.
                    } else {
                        dst[dst_idx] = static_cast<uint8_t>(255 - dst[dst_idx]);
                        dst[dst_idx + 1] = static_cast<uint8_t>(255 - dst[dst_idx + 1]);
                        dst[dst_idx + 2] = static_cast<uint8_t>(255 - dst[dst_idx + 2]);
                        dst[dst_idx + 3] = 255;
                    }
                    break;
                }
                case CursorShapeKind::Color: {
                    size_t src_idx = static_cast<size_t>(sy) * pitch + static_cast<size_t>(sx) * 4;
                    if (src_idx + 4 > shape.data.size()) continue;
                    uint32_t sb = shape.data[src_idx];
                    uint32_t sg = shape.data[src_idx + 1];
                    uint32_t sr = shape.data[src_idx + 2];
                    uint32_t sa = shape.data[src_idx + 3];
                    if (sa == 0) continue;
                    if (sa == 255) {
                        dst[dst_idx] = static_cast<uint8_t>(sb);
                        dst[dst_idx + 1] = static_cast<uint8_t>(sg);
                        dst[dst_idx + 2] = static_cast<uint8_t>(sr);
                        dst[dst_idx + 3] = 255;
                    } else {
                        uint32_t inv = 255 - sa;
                        dst[dst_idx] = static_cast<uint8_t>((sb * sa + dst[dst_idx] * inv + 127) / 255);
                        dst[dst_idx + 1] =
                            static_cast<uint8_t>((sg * sa + dst[dst_idx + 1] * inv + 127) / 255);
                        dst[dst_idx + 2] =
                            static_cast<uint8_t>((sr * sa + dst[dst_idx + 2] * inv + 127) / 255);
                        dst[dst_idx + 3] = 255;
                    }
                    break;
                }
                case CursorShapeKind::MaskedColor: {
                    size_t src_idx = static_cast<size_t>(sy) * pitch + static_cast<size_t>(sx) * 4;
                    if (src_idx + 4 > shape.data.size()) continue;
                    uint8_t sb = shape.data[src_idx];
                    uint8_t sg = shape.data[src_idx + 1];
                    uint8_t sr = shape.data[src_idx + 2];
                    uint8_t mask = shape.data[src_idx + 3];
                    if (mask == 0) {
                        dst[dst_idx] = sb;
                        dst[dst_idx + 1] = sg;
                        dst[dst_idx + 2] = sr;
                        dst[dst_idx + 3] = 255;
                    } else {
                        dst[dst_idx] ^= sb;
                        dst[dst_idx + 1] ^= sg;
                        dst[dst_idx + 2] ^= sr;
                        dst[dst_idx + 3] = 255;
                    }
                    break;
                }
            }
        }
    }
}

static std::vector<uint8_t> resize_bgra(const std::vector<uint8_t> &src, size_t src_stride, uint32_t src_w,
                                        uint32_t src_h, uint32_t dst_w, uint32_t dst_h) {
    if (src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0) return {};
    if (src_w == dst_w && src_h == dst_h && src_stride == static_cast<size_t>(src_w) * 4) {
        return std::vector<uint8_t>(src.begin(), src.begin() + static_cast<size_t>(src_w) * src_h * 4);
    }
    size_t dst_size = 0;
    if (!safe_bgra_size(dst_w, dst_h, dst_size)) return {};
    std::vector<uint8_t> dst(dst_size, 0);
    size_t sw = src_w;
    size_t sh = src_h;
    size_t dw = dst_w;
    size_t dh = dst_h;
    for (size_t y = 0; y < dh; ++y) {
        double sy = (static_cast<double>(y) + 0.5) * static_cast<double>(sh) / static_cast<double>(dh) - 0.5;
        if (sy < 0.0) sy = 0.0;
        double max_y = static_cast<double>(sh > 0 ? sh - 1 : 0);
        if (sy > max_y) sy = max_y;
        size_t y0 = static_cast<size_t>(std::floor(sy));
        size_t y1 = y0 + 1 < sh ? y0 + 1 : sh - 1;
        double fy = sy - static_cast<double>(y0);
        for (size_t x = 0; x < dw; ++x) {
            double sx = (static_cast<double>(x) + 0.5) * static_cast<double>(sw) / static_cast<double>(dw) - 0.5;
            if (sx < 0.0) sx = 0.0;
            double max_x = static_cast<double>(sw > 0 ? sw - 1 : 0);
            if (sx > max_x) sx = max_x;
            size_t x0 = static_cast<size_t>(std::floor(sx));
            size_t x1 = x0 + 1 < sw ? x0 + 1 : sw - 1;
            double fx = sx - static_cast<double>(x0);
            size_t i00 = y0 * src_stride + x0 * 4;
            size_t i10 = y0 * src_stride + x1 * 4;
            size_t i01 = y1 * src_stride + x0 * 4;
            size_t i11 = y1 * src_stride + x1 * 4;
            size_t out = (y * dw + x) * 4;
            for (size_t c = 0; c < 4; ++c) {
                double top = static_cast<double>(src[i00 + c]) * (1.0 - fx) +
                             static_cast<double>(src[i10 + c]) * fx;
                double bot = static_cast<double>(src[i01 + c]) * (1.0 - fx) +
                             static_cast<double>(src[i11 + c]) * fx;
                double value = top * (1.0 - fy) + bot * fy;
                long rounded = std::lround(value);
                if (rounded < 0) rounded = 0;
                if (rounded > 255) rounded = 255;
                dst[out + c] = static_cast<uint8_t>(rounded);
            }
        }
    }
    return dst;
}

static std::string narrow_wstring(const wchar_t *text) {
    int len = WideCharToMultiByte(CP_UTF8, 0, text, -1, nullptr, 0, nullptr, nullptr);
    if (len <= 1) return std::string();
    std::string out(static_cast<size_t>(len), '\0');
    WideCharToMultiByte(CP_UTF8, 0, text, -1, out.data(), len, nullptr, nullptr);
    out.resize(static_cast<size_t>(len - 1));
    return out;
}

static std::wstring fixed_wstring(const wchar_t *text, size_t cap) {
    size_t len = 0;
    while (len < cap && text[len]) ++len;
    return std::wstring(text, len);
}

static bool wide_equal_ignore_case(const wchar_t *a, const wchar_t *b) {
    for (;;) {
        wchar_t ca = *a++;
        wchar_t cb = *b++;
        if (ca >= L'A' && ca <= L'Z') ca = static_cast<wchar_t>(ca - L'A' + L'a');
        if (cb >= L'A' && cb <= L'Z') cb = static_cast<wchar_t>(cb - L'A' + L'a');
        if (ca != cb) return false;
        if (!ca) return true;
    }
}

static std::string make_error(const char *what, HRESULT hr) {
    char buffer[256];
    std::snprintf(buffer, sizeof(buffer), "%s: 0x%08lX", what, static_cast<unsigned long>(hr));
    return std::string(buffer);
}

static bool find_output_by_name(const std::wstring &device_name, ComPtr<IDXGIAdapter1> &out_adapter,
                                ComPtr<IDXGIOutput1> &out_output, std::string &adapter_name, std::string &error) {
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) {
        error = make_error("CreateDXGIFactory1 failed", hr);
        return false;
    }
    for (UINT adapter_index = 0;; ++adapter_index) {
        ComPtr<IDXGIAdapter1> adapter;
        hr = factory->EnumAdapters1(adapter_index, adapter.GetAddressOf());
        if (FAILED(hr) || !adapter) break;
        for (UINT output_index = 0;; ++output_index) {
            ComPtr<IDXGIOutput> output;
            hr = adapter->EnumOutputs(output_index, output.GetAddressOf());
            if (FAILED(hr) || !output) break;
            DXGI_OUTPUT_DESC desc{};
            if (SUCCEEDED(output->GetDesc(&desc))) {
                std::wstring name = fixed_wstring(desc.DeviceName, 32);
                if (wide_equal_ignore_case(name.c_str(), device_name.c_str())) {
                    ComPtr<IDXGIOutput1> output1;
                    hr = output.As(&output1);
                    if (FAILED(hr) || !output1) {
                        error = make_error("QI IDXGIOutput1 failed", hr);
                        return false;
                    }
                    DXGI_ADAPTER_DESC1 adapter_desc{};
                    if (SUCCEEDED(adapter->GetDesc1(&adapter_desc))) {
                        std::wstring description = fixed_wstring(adapter_desc.Description, 128);
                        adapter_name = narrow_wstring(description.c_str());
                    }
                    out_adapter = adapter;
                    out_output = output1;
                    return true;
                }
            }
        }
    }
    error = "DXGI output " + narrow_wstring(device_name.c_str()) + " not found";
    return false;
}

struct RingSlot {
    ComPtr<ID3D11Texture2D> capture_tex;
    WinFrame *frame = nullptr;
};

struct Capture {
    StHandle queue = 0;
    uint32_t stream_width = 0;
    uint32_t stream_height = 0;
    uint32_t fps = 0;
    bool shows_cursor = true;
    std::wstring device_name;
    std::shared_ptr<WinReleaseGate> gate;
    std::atomic<bool> stop{false};
    std::mutex still_mutex;
    std::vector<uint32_t> still_requests;
    std::thread thread;
    std::mutex init_mutex;
    std::condition_variable init_cv;
    bool init_done = false;
    bool init_ok = false;

    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11Device> enc_device;
    ComPtr<ID3D11DeviceContext> enc_context;
    ComPtr<IDXGIOutputDuplication> duplication;
    uint32_t capture_width = 0;
    uint32_t capture_height = 0;
    ComPtr<ID3D11Texture2D> desktop_bgra;
    RingSlot ring[MAX_RING_SLOTS];
    int ring_count = 0;
    int last_slot = -1;
    ComPtr<ID3D11Query> event_query;
    ComPtr<ID3D11Texture2D> cursor_staging;
    uint32_t cursor_staging_width = 0;
    uint32_t cursor_staging_height = 0;
    ComPtr<ID3D11Texture2D> still_staging;
    uint32_t still_staging_width = 0;
    uint32_t still_staging_height = 0;
    CursorState cursor;
    bool has_desktop_frame = false;
    bool logged_access_lost = false;

    Capture(StHandle q, const StCaptureConfig &config, std::wstring name)
        : queue(q),
          stream_width(config.width),
          stream_height(config.height),
          fps(config.fps),
          shows_cursor(config.shows_cursor != 0),
          device_name(std::move(name)),
          gate(std::make_shared<WinReleaseGate>()) {}

    ~Capture() { clear_ring(); }

    void clear_ring() {
        for (int i = 0; i < ring_count; ++i) {
            if (ring[i].frame) {
                st_frame_release(win_frame_handle(ring[i].frame));
                ring[i].frame = nullptr;
            }
            ring[i].capture_tex.Reset();
        }
        ring_count = 0;
        last_slot = -1;
    }

    void wait_interruptible(uint32_t milliseconds) const {
        if (gate && gate->event) {
            WaitForSingleObject(gate->event, milliseconds);
        } else {
            Sleep(milliseconds);
        }
    }

    static void try_attach_input_desktop() {
        HDESK desktop = OpenInputDesktop(DF_ALLOWOTHERACCOUNTHOOK, FALSE, GENERIC_READ);
        if (!desktop) {
            win_log("[capture] OpenInputDesktop failed: %lu", static_cast<unsigned long>(GetLastError()));
            return;
        }
        if (!SetThreadDesktop(desktop)) {
            win_log("[capture] SetThreadDesktop failed: %lu", static_cast<unsigned long>(GetLastError()));
        }
        if (!CloseDesktop(desktop)) {
            win_log("[capture] CloseDesktop failed: %lu", static_cast<unsigned long>(GetLastError()));
        }
    }

    bool recreate_duplication(std::string &error) {
        duplication.Reset();
        desktop_bgra.Reset();
        // Frames still held by the session stay alive through their refcount; new frames use a
        // fresh ring sized for the (possibly new) mode.
        clear_ring();
        still_staging.Reset();
        still_staging_width = 0;
        still_staging_height = 0;
        has_desktop_frame = false;

        try_attach_input_desktop();

        ComPtr<IDXGIAdapter1> adapter;
        ComPtr<IDXGIOutput1> output1;
        std::string adapter_name;
        if (!find_output_by_name(device_name, adapter, output1, adapter_name, error)) return false;

        ComPtr<IDXGIOutputDuplication> duplicate;
        HRESULT hr = E_FAIL;
        ComPtr<IDXGIOutput5> output5;
        if (SUCCEEDED(output1.As(&output5)) && output5) {
            DXGI_FORMAT formats[1] = {DXGI_FORMAT_B8G8R8A8_UNORM};
            hr = output5->DuplicateOutput1(device.Get(), 0, 1, formats, duplicate.GetAddressOf());
            if (FAILED(hr)) {
                duplicate.Reset();
                hr = output1->DuplicateOutput(device.Get(), duplicate.GetAddressOf());
            }
        } else {
            hr = output1->DuplicateOutput(device.Get(), duplicate.GetAddressOf());
        }
        if (FAILED(hr) || !duplicate) {
            char buffer[160];
            std::snprintf(buffer, sizeof(buffer), "DuplicateOutput failed for %s",
                          narrow_wstring(device_name.c_str()).c_str());
            error = make_error(buffer, hr);
            return false;
        }

        DXGI_OUTDUPL_DESC desc{};
        duplicate->GetDesc(&desc);
        uint32_t width = desc.ModeDesc.Width;
        uint32_t height = desc.ModeDesc.Height;
        if (width == 0 || height == 0) {
            error = "duplication mode has zero size";
            return false;
        }

        D3D11_TEXTURE2D_DESC tex_desc{};
        tex_desc.Width = width;
        tex_desc.Height = height;
        tex_desc.MipLevels = 1;
        tex_desc.ArraySize = 1;
        tex_desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        tex_desc.SampleDesc.Count = 1;
        tex_desc.SampleDesc.Quality = 0;
        tex_desc.Usage = D3D11_USAGE_DEFAULT;
        tex_desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
        tex_desc.CPUAccessFlags = 0;
        tex_desc.MiscFlags = 0;
        ComPtr<ID3D11Texture2D> desktop;
        hr = device->CreateTexture2D(&tex_desc, nullptr, desktop.GetAddressOf());
        if (FAILED(hr) || !desktop) {
            error = make_error("CreateTexture2D(desktop) failed", hr);
            return false;
        }

        duplication = duplicate;
        desktop_bgra = desktop;
        capture_width = width;
        capture_height = height;
        logged_access_lost = false;
        win_log("[capture] DXGI duplication active on %s via '%s' (%ux%u -> stream %ux%u)",
                narrow_wstring(device_name.c_str()).c_str(), adapter_name.c_str(), capture_width,
                capture_height, stream_width, stream_height);
        return true;
    }

    bool init() {
        ComPtr<IDXGIFactory1> factory;
        HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
        if (FAILED(hr) || !factory) {
            win_log("[capture] CreateDXGIFactory1 failed: 0x%08lX", static_cast<unsigned long>(hr));
            return false;
        }
        std::string error;
        ComPtr<IDXGIAdapter1> adapter;
        ComPtr<IDXGIOutput1> output1;
        std::string adapter_name;
        if (!find_output_by_name(device_name, adapter, output1, adapter_name, error)) {
            win_log("[capture] %s", error.c_str());
            return false;
        }
        if (!win_create_d3d11_device(adapter.Get(), device, context)) return false;
        if (!win_create_d3d11_device(adapter.Get(), enc_device, enc_context)) return false;
        if (!recreate_duplication(error)) {
            win_log("[capture] %s", error.c_str());
            return false;
        }
        return true;
    }

    bool ensure_cursor_staging(uint32_t width, uint32_t height, std::string &error) {
        if (cursor_staging && cursor_staging_width >= width && cursor_staging_height >= height) return true;
        uint32_t staging_width = width > 64 ? width : 64;
        uint32_t staging_height = height > 64 ? height : 64;
        D3D11_TEXTURE2D_DESC desc{};
        desc.Width = staging_width;
        desc.Height = staging_height;
        desc.MipLevels = 1;
        desc.ArraySize = 1;
        desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        desc.SampleDesc.Count = 1;
        desc.SampleDesc.Quality = 0;
        desc.Usage = D3D11_USAGE_STAGING;
        desc.BindFlags = 0;
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        desc.MiscFlags = 0;
        ComPtr<ID3D11Texture2D> staging;
        HRESULT hr = device->CreateTexture2D(&desc, nullptr, staging.GetAddressOf());
        if (FAILED(hr) || !staging) {
            error = make_error("CreateTexture2D(cursor staging) failed", hr);
            return false;
        }
        cursor_staging = staging;
        cursor_staging_width = staging_width;
        cursor_staging_height = staging_height;
        return true;
    }

    bool create_ring_slot(RingSlot &slot, std::string &error) {
        D3D11_TEXTURE2D_DESC desc{};
        desc.Width = capture_width;
        desc.Height = capture_height;
        desc.MipLevels = 1;
        desc.ArraySize = 1;
        desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        desc.SampleDesc.Count = 1;
        desc.SampleDesc.Quality = 0;
        desc.Usage = D3D11_USAGE_DEFAULT;
        desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
        desc.CPUAccessFlags = 0;
        desc.MiscFlags = D3D11_RESOURCE_MISC_SHARED;
        ComPtr<ID3D11Texture2D> capture_tex;
        HRESULT hr = device->CreateTexture2D(&desc, nullptr, capture_tex.GetAddressOf());
        if (FAILED(hr) || !capture_tex) {
            error = make_error("CreateTexture2D(shared frame) failed", hr);
            return false;
        }
        ComPtr<IDXGIResource> resource;
        hr = capture_tex.As(&resource);
        if (FAILED(hr) || !resource) {
            error = make_error("QI IDXGIResource failed", hr);
            return false;
        }
        HANDLE handle = nullptr;
        hr = resource->GetSharedHandle(&handle);
        if (FAILED(hr)) {
            error = make_error("GetSharedHandle failed", hr);
            return false;
        }
        if (!handle) {
            error = "GetSharedHandle returned null";
            return false;
        }
        ComPtr<ID3D11Texture2D> opened;
        hr = enc_device->OpenSharedResource(handle, __uuidof(ID3D11Texture2D),
                                            reinterpret_cast<void **>(opened.GetAddressOf()));
        if (FAILED(hr) || !opened) {
            error = make_error("OpenSharedResource(frame) failed", hr);
            return false;
        }
        std::unique_ptr<WinFrame> frame(new (std::nothrow) WinFrame());
        if (!frame) {
            error = "out of memory allocating frame";
            return false;
        }
        frame->width = capture_width;
        frame->height = capture_height;
        frame->device = enc_device;
        frame->context = enc_context;
        frame->texture = opened;
        frame->shared_handle = handle;
        frame->gate = gate;
        slot.capture_tex = capture_tex;
        slot.frame = frame.release();
        return true;
    }

    enum class SlotStatus { Ok, Stopped, Failed };

    SlotStatus acquire_ring_slot(int &slot_index, std::string &error) {
        for (;;) {
            if (stop.load()) return SlotStatus::Stopped;
            for (int i = 0; i < ring_count; ++i) {
                if (i == last_slot) continue;
                WinFrame *frame = ring[i].frame;
                if (frame && frame->refs.load(std::memory_order_acquire) == 1) {
                    slot_index = i;
                    return SlotStatus::Ok;
                }
            }
            if (ring_count < MAX_RING_SLOTS) {
                RingSlot slot;
                if (!create_ring_slot(slot, error)) return SlotStatus::Failed;
                ring[ring_count].capture_tex = std::move(slot.capture_tex);
                ring[ring_count].frame = slot.frame;
                slot.frame = nullptr;
                slot_index = ring_count;
                ring_count += 1;
                return SlotStatus::Ok;
            }
            // Hold the frame until a released ring slot is available; do not drop its dirty data.
            wait_interruptible(ACQUIRE_TIMEOUT_MS);
            if (stop.load()) return SlotStatus::Stopped;
            process_pending_stills();
        }
    }

    void wait_for_capture_gpu() {
        if (!event_query) {
            D3D11_QUERY_DESC desc{};
            desc.Query = D3D11_QUERY_EVENT;
            desc.MiscFlags = 0;
            ComPtr<ID3D11Query> query;
            HRESULT hr = device->CreateQuery(&desc, query.GetAddressOf());
            if (FAILED(hr) || !query) {
                win_log("[capture] CreateQuery(event) failed: 0x%08lX", static_cast<unsigned long>(hr));
                context->Flush();
                return;
            }
            event_query = query;
        }
        context->End(event_query.Get());
        context->Flush();
        auto start = std::chrono::steady_clock::now();
        for (;;) {
            BOOL done = FALSE;
            HRESULT hr = context->GetData(event_query.Get(), &done, sizeof(BOOL), 0);
            if (FAILED(hr)) {
                win_log("[capture] GetData(event query) failed: 0x%08lX", static_cast<unsigned long>(hr));
                break;
            }
            if (done) break;
            if (std::chrono::steady_clock::now() - start > std::chrono::milliseconds(100)) break;
            std::this_thread::yield();
        }
    }

    bool composite_cursor_onto_gpu(ID3D11Texture2D *composited, std::string &error) {
        if (!desktop_bgra) return true;
        context->CopyResource(composited, desktop_bgra.Get());
        DirtyRect rect;
        if (!cursor.current_rect(capture_width, capture_height, rect)) return true;
        if (!cursor.has_shape) return true;
        uint32_t rw = static_cast<uint32_t>(rect.width);
        uint32_t rh = static_cast<uint32_t>(rect.height);
        if (!ensure_cursor_staging(rw, rh, error)) return false;
        ID3D11Texture2D *desktop = desktop_bgra.Get();

        D3D11_BOX src_box{};
        src_box.left = static_cast<UINT>(rect.x);
        src_box.top = static_cast<UINT>(rect.y);
        src_box.front = 0;
        src_box.right = static_cast<UINT>(static_cast<int64_t>(rect.x) + rw);
        src_box.bottom = static_cast<UINT>(static_cast<int64_t>(rect.y) + rh);
        src_box.back = 1;

        size_t patch_stride = static_cast<size_t>(rw) * 4;
        if (patch_stride > UINT_MAX || (rh && patch_stride > SIZE_MAX / rh)) {
            error = "cursor patch is too large";
            return false;
        }
        size_t patch_size = patch_stride * rh;
        std::vector<uint8_t> patch(patch_size, 0);
        context->CopySubresourceRegion(cursor_staging.Get(), 0, 0, 0, 0, desktop, 0, &src_box);
        D3D11_MAPPED_SUBRESOURCE mapped{};
        HRESULT hr = context->Map(cursor_staging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
        if (FAILED(hr) || !mapped.pData) {
            error = make_error("Map(cursor staging) failed", hr);
            return false;
        }
        if (mapped.RowPitch < patch_stride) {
            context->Unmap(cursor_staging.Get(), 0);
            error = "cursor staging pitch too small";
            return false;
        }
        const uint8_t *src = static_cast<const uint8_t *>(mapped.pData);
        for (uint32_t row = 0; row < rh; ++row) {
            std::memcpy(patch.data() + static_cast<size_t>(row) * patch_stride,
                        src + static_cast<size_t>(row) * mapped.RowPitch, patch_stride);
        }
        context->Unmap(cursor_staging.Get(), 0);

        composite_cursor_bgra(patch, patch_stride, rect.x, rect.y, rw, rh, cursor.shape, cursor.x, cursor.y);
        context->UpdateSubresource(composited, 0, &src_box, patch.data(), static_cast<UINT>(patch_stride), 0);
        return true;
    }

    bool update_pointer(IDXGIOutputDuplication *dupl, const DXGI_OUTDUPL_FRAME_INFO &info) {
        bool shape_changed = false;
        if (info.LastMouseUpdateTime.QuadPart != 0) {
            cursor.visible = info.PointerPosition.Visible != FALSE;
            cursor.x = info.PointerPosition.Position.x;
            cursor.y = info.PointerPosition.Position.y;
        }
        if (info.PointerShapeBufferSize > 0) {
            std::vector<uint8_t> buffer(info.PointerShapeBufferSize, 0);
            UINT required = 0;
            DXGI_OUTDUPL_POINTER_SHAPE_INFO shape_info{};
            HRESULT hr = dupl->GetFramePointerShape(info.PointerShapeBufferSize, buffer.data(), &required,
                                                    &shape_info);
            if (SUCCEEDED(hr)) {
                bool known = true;
                CursorShapeKind kind = CursorShapeKind::Color;
                if (shape_info.Type == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MONOCHROME) {
                    kind = CursorShapeKind::Monochrome;
                } else if (shape_info.Type == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_COLOR) {
                    kind = CursorShapeKind::Color;
                } else if (shape_info.Type == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MASKED_COLOR) {
                    kind = CursorShapeKind::MaskedColor;
                } else {
                    known = false;
                }
                if (known) {
                    cursor.has_shape = true;
                    cursor.shape.kind = kind;
                    cursor.shape.width = shape_info.Width;
                    cursor.shape.height = shape_info.Height;
                    cursor.shape.pitch = shape_info.Pitch;
                    cursor.shape.data = std::move(buffer);
                    shape_changed = true;
                }
            } else {
                win_log("[capture] GetFramePointerShape failed: 0x%08lX", static_cast<unsigned long>(hr));
            }
        }
        return shape_changed;
    }

    // Buffers are sized from TotalMetadataBufferSize, like Microsoft's DesktopDuplication sample.
    // Probing with a null buffer fails without returning the required size.
    bool read_dirty_and_move_rects(IDXGIOutputDuplication *dupl, UINT metadata_bytes,
                                   std::vector<DirtyRect> &out) {
        out.clear();
        if (metadata_bytes == 0) return true;
        size_t move_capacity =
            (static_cast<size_t>(metadata_bytes) + sizeof(DXGI_OUTDUPL_MOVE_RECT) - 1) /
            sizeof(DXGI_OUTDUPL_MOVE_RECT);
        size_t move_bytes = move_capacity * sizeof(DXGI_OUTDUPL_MOVE_RECT);
        if (move_bytes > UINT_MAX) {
            win_log("[capture] move rect metadata %u is too large", metadata_bytes);
            return false;
        }
        std::vector<DXGI_OUTDUPL_MOVE_RECT> moves(move_capacity);
        UINT got = 0;
        HRESULT hr = dupl->GetFrameMoveRects(static_cast<UINT>(move_bytes), moves.data(), &got);
        if (FAILED(hr)) {
            win_log("[capture] GetFrameMoveRects failed: 0x%08lX", static_cast<unsigned long>(hr));
            return false;
        }
        size_t move_count = static_cast<size_t>(got) / sizeof(DXGI_OUTDUPL_MOVE_RECT);
        if (move_count > move_capacity) move_count = move_capacity;
        for (size_t i = 0; i < move_count; ++i) {
            const RECT &r = moves[i].DestinationRect;
            out.push_back(dirty_from_rect(r));
        }

        size_t rect_capacity = (static_cast<size_t>(metadata_bytes) + sizeof(RECT) - 1) / sizeof(RECT);
        size_t rect_bytes = rect_capacity * sizeof(RECT);
        if (rect_bytes > UINT_MAX) {
            win_log("[capture] dirty rect metadata %u is too large", metadata_bytes);
            return false;
        }
        std::vector<RECT> rects(rect_capacity);
        got = 0;
        hr = dupl->GetFrameDirtyRects(static_cast<UINT>(rect_bytes), rects.data(), &got);
        if (FAILED(hr)) {
            win_log("[capture] GetFrameDirtyRects failed: 0x%08lX", static_cast<unsigned long>(hr));
            return false;
        }
        size_t rect_count = static_cast<size_t>(got) / sizeof(RECT);
        if (rect_count > rect_capacity) rect_count = rect_capacity;
        for (size_t i = 0; i < rect_count; ++i) out.push_back(dirty_from_rect(rects[i]));
        return true;
    }

    void post_capture_failed(const std::string &reason) {
        if (stop.load()) return;
        StHandle bytes = st_bytes_new(reinterpret_cast<const uint8_t *>(reason.data()), reason.size());
        if (!bytes) win_log("[capture] could not allocate capture failure message");
        StEvent event{};
        event.kind = ST_EVENT_CAPTURE_FAILED;
        event.handle = bytes;
        st_queue_post(queue, &event);
    }

    void post_still_failed(uint32_t request_id) {
        StEvent event{};
        event.kind = ST_EVENT_STILL;
        event.source = request_id;
        event.handle = 0;
        st_queue_post(queue, &event);
    }

    void handle_still(uint32_t request_id) {
        try {
            if (!has_desktop_frame) {
                win_log("[capture] still %u requested before first frame", request_id);
                post_still_failed(request_id);
                return;
            }
            ID3D11Texture2D *composited = nullptr;
            if (last_slot >= 0 && last_slot < ring_count) {
                composited = ring[last_slot].capture_tex.Get();
            }
            if (!composited) {
                win_log("[capture] no captured frame available for still %u", request_id);
                post_still_failed(request_id);
                return;
            }
            if (!still_staging || still_staging_width != capture_width || still_staging_height != capture_height) {
                D3D11_TEXTURE2D_DESC desc{};
                desc.Width = capture_width;
                desc.Height = capture_height;
                desc.MipLevels = 1;
                desc.ArraySize = 1;
                desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
                desc.SampleDesc.Count = 1;
                desc.SampleDesc.Quality = 0;
                desc.Usage = D3D11_USAGE_STAGING;
                desc.BindFlags = 0;
                desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
                desc.MiscFlags = 0;
                ComPtr<ID3D11Texture2D> staging;
                HRESULT hr = device->CreateTexture2D(&desc, nullptr, staging.GetAddressOf());
                if (FAILED(hr) || !staging) {
                    win_log("[capture] CreateTexture2D(still staging) failed: 0x%08lX",
                            static_cast<unsigned long>(hr));
                    post_still_failed(request_id);
                    return;
                }
                still_staging = staging;
                still_staging_width = capture_width;
                still_staging_height = capture_height;
            }
            context->CopyResource(still_staging.Get(), composited);
            D3D11_MAPPED_SUBRESOURCE mapped{};
            HRESULT hr = context->Map(still_staging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
            if (FAILED(hr) || !mapped.pData) {
                win_log("[capture] Map(still staging) failed: 0x%08lX", static_cast<unsigned long>(hr));
                post_still_failed(request_id);
                return;
            }
            size_t row_bytes = static_cast<size_t>(capture_width) * 4;
            size_t raw_size = 0;
            if (!safe_bgra_size(capture_width, capture_height, raw_size) ||
                static_cast<size_t>(mapped.RowPitch) < row_bytes) {
                context->Unmap(still_staging.Get(), 0);
                win_log("[capture] still staging map size mismatch");
                post_still_failed(request_id);
                return;
            }
            std::vector<uint8_t> raw(raw_size);
            const uint8_t *src = static_cast<const uint8_t *>(mapped.pData);
            for (uint32_t row = 0; row < capture_height; ++row) {
                std::memcpy(raw.data() + static_cast<size_t>(row) * row_bytes,
                            src + static_cast<size_t>(row) * mapped.RowPitch, row_bytes);
            }
            context->Unmap(still_staging.Get(), 0);

            size_t stream_size = 0;
            if (!safe_bgra_size(stream_width, stream_height, stream_size)) {
                win_log("[capture] invalid stream size %ux%u for still", stream_width, stream_height);
                post_still_failed(request_id);
                return;
            }
            std::vector<uint8_t> pixels;
            if (capture_width == stream_width && capture_height == stream_height) {
                pixels = std::move(raw);
            } else {
                pixels = resize_bgra(raw, row_bytes, capture_width, capture_height, stream_width, stream_height);
            }
            if (pixels.size() != stream_size) {
                win_log("[capture] still resize size mismatch");
                post_still_failed(request_id);
                return;
            }
            if (stop.load()) return;
            std::unique_ptr<WinFrame> frame(new WinFrame());
            frame->width = stream_width;
            frame->height = stream_height;
            frame->pixels = std::move(pixels);
            StHandle handle = win_frame_handle(frame.get());
            frame.release();
            StEvent event{};
            event.kind = ST_EVENT_STILL;
            event.source = request_id;
            event.handle = handle;
            st_queue_post(queue, &event);
        } catch (const std::bad_alloc &) {
            win_log("[capture] still %u: out of memory", request_id);
            post_still_failed(request_id);
        } catch (...) {
            win_log("[capture] still %u failed", request_id);
            post_still_failed(request_id);
        }
    }

    void process_pending_stills() {
        std::vector<uint32_t> requests;
        {
            std::lock_guard<std::mutex> lock(still_mutex);
            requests.swap(still_requests);
        }
        for (uint32_t request_id : requests) {
            if (stop.load()) break;
            handle_still(request_id);
        }
    }

    // 0: keep looping, -1: exit the capture thread.
    int next_frame_step() {
        if (stop.load()) return -1;
        if (!duplication) {
            std::string error;
            if (!recreate_duplication(error)) {
                if (!logged_access_lost) {
                    win_log("[capture] waiting to reacquire desktop duplication: %s", error.c_str());
                    logged_access_lost = true;
                }
                wait_interruptible(ACQUIRE_TIMEOUT_MS);
                return 0;
            }
        }

        ComPtr<IDXGIOutputDuplication> dupl = duplication;
        DXGI_OUTDUPL_FRAME_INFO frame_info{};
        ComPtr<IDXGIResource> resource;
        HRESULT acquire = dupl->AcquireNextFrame(ACQUIRE_TIMEOUT_MS, &frame_info, resource.GetAddressOf());
        if (FAILED(acquire)) {
            if (acquire == DXGI_ERROR_WAIT_TIMEOUT) return 0;
            if (acquire == DXGI_ERROR_ACCESS_LOST) {
                if (!logged_access_lost) {
                    win_log("[capture] DXGI_ERROR_ACCESS_LOST (mode switch / UAC / lock screen); holding last frame");
                    logged_access_lost = true;
                }
                duplication.Reset();
                wait_interruptible(120);
                return 0;
            }
            char buffer[160];
            std::snprintf(buffer, sizeof(buffer), "AcquireNextFrame failed: 0x%08lX",
                          static_cast<unsigned long>(acquire));
            win_log("[capture] %s", buffer);
            post_capture_failed(buffer);
            return -1;
        }

        bool shape_changed = false;
        if (shows_cursor) shape_changed = update_pointer(dupl.Get(), frame_info);
        std::vector<DirtyRect> cursor_dirty;
        if (shows_cursor) cursor.take_dirty_rects(capture_width, capture_height, shape_changed, cursor_dirty);

        bool had_image = frame_info.LastPresentTime.QuadPart != 0;
        bool first_frame = !has_desktop_frame;
        std::vector<DirtyRect> raw_dirty;
        if (had_image) {
            std::vector<DirtyRect> rects;
            if (read_dirty_and_move_rects(dupl.Get(), frame_info.TotalMetadataBufferSize, rects)) {
                raw_dirty = std::move(rects);
            }
            if (resource && desktop_bgra) {
                ComPtr<ID3D11Texture2D> texture;
                HRESULT hr = resource.As(&texture);
                if (SUCCEEDED(hr) && texture) {
                    context->CopyResource(desktop_bgra.Get(), texture.Get());
                    has_desktop_frame = true;
                } else {
                    win_log("[capture] resource cast to ID3D11Texture2D failed: 0x%08lX",
                            static_cast<unsigned long>(hr));
                }
            }
        }
        resource.Reset();
        HRESULT release_hr = dupl->ReleaseFrame();
        if (FAILED(release_hr)) {
            win_log("[capture] ReleaseFrame failed: 0x%08lX", static_cast<unsigned long>(release_hr));
        }

        if (!has_desktop_frame || (!had_image && cursor_dirty.empty())) return 0;
        // Decided before the cursor rects join, or a failed read would look like a cursor-only change.
        bool unknown_dirty = first_frame || (had_image && raw_dirty.empty());
        raw_dirty.insert(raw_dirty.end(), cursor_dirty.begin(), cursor_dirty.end());
        if (stop.load()) return -1;

        int slot_index = -1;
        std::string error;
        SlotStatus status = acquire_ring_slot(slot_index, error);
        if (status == SlotStatus::Stopped) return -1;
        if (status == SlotStatus::Failed) {
            win_log("[capture] %s", error.c_str());
            post_capture_failed(error);
            return -1;
        }

        if (!composite_cursor_onto_gpu(ring[slot_index].capture_tex.Get(), error)) {
            win_log("[capture] %s", error.c_str());
            post_capture_failed(error);
            return -1;
        }
        wait_for_capture_gpu();
        last_slot = slot_index;

        WinFrame *frame = ring[slot_index].frame;
        frame->dirty.clear();
        if (!unknown_dirty) {
            for (const DirtyRect &r : raw_dirty) {
                DirtyRect scaled;
                if (!dirty_scale(r, capture_width, capture_height, stream_width, stream_height, scaled)) continue;
                StRect out{};
                out.x = scaled.x;
                out.y = scaled.y;
                out.width = scaled.width;
                out.height = scaled.height;
                frame->dirty.push_back(out);
            }
        }

        uint64_t capture_us = st_now_us();
        if (stop.load()) return -1;
        StEvent event{};
        event.kind = ST_EVENT_FRAME;
        event.handle = win_frame_handle(frame);
        event.a = 0;  // Desktop Duplication has no display time.
        event.b = capture_us;
        event.c = st_now_us();
        st_frame_retain(event.handle);
        st_queue_post(queue, &event);
        return 0;
    }

    void run() {
        while (!stop.load()) {
            process_pending_stills();
            if (stop.load()) break;
            if (next_frame_step() < 0) break;
        }
    }
};

static void capture_thread(Capture *capture) {
    bool ok = false;
    try {
        ok = capture->init();
    } catch (const std::bad_alloc &) {
        win_log("[capture] init: out of memory");
    } catch (...) {
        win_log("[capture] init failed");
    }
    {
        std::lock_guard<std::mutex> lock(capture->init_mutex);
        capture->init_ok = ok;
        capture->init_done = true;
    }
    capture->init_cv.notify_all();
    if (!ok) return;
    try {
        capture->run();
    } catch (const std::bad_alloc &) {
        win_log("[capture] worker: out of memory");
        if (!capture->stop.load()) capture->post_capture_failed("capture worker out of memory");
    } catch (const std::exception &e) {
        win_log("[capture] worker failed: %s", e.what());
        if (!capture->stop.load()) capture->post_capture_failed(e.what());
    } catch (...) {
        win_log("[capture] worker failed");
        if (!capture->stop.load()) capture->post_capture_failed("capture worker failed");
    }
}

}  // namespace

extern "C" {

StHandle st_capture_start(StHandle queue, StHandle display, const StCaptureConfig *config) {
    try {
        if (!config) {
            win_log("[capture] st_capture_start: missing config");
            return 0;
        }
        if (!queue || !display) {
            win_log("[capture] st_capture_start: invalid queue or display");
            return 0;
        }
        if (config->fps == 0) {
            win_log("[capture] st_capture_start: invalid fps %u", config->fps);
            return 0;
        }
        if (config->format != ST_FORMAT_BGRA && config->format != ST_FORMAT_NV12) {
            win_log("[capture] st_capture_start: unsupported format %u", config->format);
            return 0;
        }
        size_t stream_size = 0;
        if (!safe_bgra_size(config->width, config->height, stream_size)) {
            win_log("[capture] st_capture_start: invalid stream size %ux%u", config->width, config->height);
            return 0;
        }
        wchar_t name[32] = {};
        if (!win_display_device_name(display, name)) {
            win_log("[capture] st_capture_start: display %llu has no DXGI output name",
                    static_cast<unsigned long long>(display));
            return 0;
        }
        name[31] = 0;
        size_t name_len = 0;
        while (name_len < 32 && name[name_len]) ++name_len;
        if (name_len == 0) {
            win_log("[capture] st_capture_start: empty display device name");
            return 0;
        }
        Capture *capture = new Capture(queue, *config, std::wstring(name, name_len));
        if (!capture->gate || !capture->gate->ok()) {
            win_log("[capture] st_capture_start: CreateEvent failed: %lu",
                    static_cast<unsigned long>(GetLastError()));
            delete capture;
            return 0;
        }
        try {
            capture->thread = std::thread(capture_thread, capture);
        } catch (...) {
            win_log("[capture] st_capture_start: could not start capture thread");
            delete capture;
            return 0;
        }
        bool ok = false;
        {
            std::unique_lock<std::mutex> lock(capture->init_mutex);
            capture->init_cv.wait(lock, [capture] { return capture->init_done; });
            ok = capture->init_ok;
        }
        if (!ok) {
            if (capture->thread.joinable()) capture->thread.join();
            delete capture;
            return 0;
        }
        return static_cast<StHandle>(reinterpret_cast<uintptr_t>(capture));
    } catch (const std::bad_alloc &) {
        win_log("[capture] st_capture_start: out of memory");
        return 0;
    } catch (...) {
        win_log("[capture] st_capture_start failed");
        return 0;
    }
}

void st_capture_still(StHandle handle, uint32_t request_id) {
    Capture *capture = reinterpret_cast<Capture *>(static_cast<uintptr_t>(handle));
    if (!capture) return;
    try {
        {
            std::lock_guard<std::mutex> lock(capture->still_mutex);
            if (capture->stop.load()) return;
            capture->still_requests.push_back(request_id);
        }
        if (capture->gate) capture->gate->signal();
    } catch (const std::bad_alloc &) {
        win_log("[capture] st_capture_still: out of memory");
        StEvent event{};
        event.kind = ST_EVENT_STILL;
        event.source = request_id;
        st_queue_post(capture->queue, &event);
    } catch (...) {
        win_log("[capture] st_capture_still failed");
        StEvent event{};
        event.kind = ST_EVENT_STILL;
        event.source = request_id;
        st_queue_post(capture->queue, &event);
    }
}

void st_capture_stop(StHandle handle) {
    try {
        Capture *capture = reinterpret_cast<Capture *>(static_cast<uintptr_t>(handle));
        if (!capture) return;
        capture->stop.store(true);
        if (capture->gate) capture->gate->signal();
        if (capture->thread.joinable()) capture->thread.join();
        delete capture;
    } catch (...) {
        win_log("[capture] st_capture_stop failed");
    }
}

}  // extern "C"
