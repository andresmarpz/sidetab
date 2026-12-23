// Self-tests for the Windows capture composition path. Runs without a display.
#include "../platform.h"
#include "win.h"
#include "capture_compose.h"
#include "cursor.h"
#include "stale_rects.h"

#include <dxgi1_2.h>
#include <dxgi1_5.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <thread>
#include <utility>
#include <vector>

struct CaptureTestRng {
    uint32_t state;

    explicit CaptureTestRng(uint32_t seed) : state(seed ? seed : 1u) {}

    uint32_t next() {
        uint32_t x = state;
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        state = x;
        return x;
    }

    int32_t range(int32_t low, int32_t high) {
        if (high <= low) return low;
        uint32_t span = static_cast<uint32_t>(high - low + 1);
        return low + static_cast<int32_t>(next() % span);
    }
};

static void capture_begin(const char *name) {
    printf("[test] %s\n", name);
    fflush(stdout);
}

static bool capture_check(const char *name, bool ok) {
    printf("%s: %s\n", name, ok ? "ok" : "FAIL");
    return ok;
}

static bool stale_expect(const char *name, bool ok, const char *detail) {
    if (ok) return true;
    printf("  capture_stale_rects: %s: expected %s\n", name, detail);
    return false;
}

static bool exercise_stale_rects_explicit(void) {
    bool ok = true;
    StaleRects stale;
    stale.set_bounds(23, 17);
    ok = stale_expect("new bounds", stale.empty() && !stale.is_full(), "empty and not full") && ok;
    stale.mark_all();
    ok = stale_expect("mark_all", stale.is_full(), "full") && ok;
    stale.clear();
    stale.mark_rect(-5, -5, 3, 3);
    ok = stale_expect("outside rect", stale.empty() && !stale.is_full(), "empty and not full") && ok;
    stale.mark_rect(2, 3, 5, 4);
    stale.mark_rect(3, 4, 2, 2);
    ok = stale_expect("contained rect", stale.count() == 1 && !stale.is_full(), "one rect") && ok;
    stale.clear();
    stale.mark_rect(0, 0, 23, 9);
    ok = stale_expect("half screen", stale.is_full(), "full") && ok;
    stale.clear();
    for (int i = 0; i < static_cast<int>(StaleRects::MAX_RECTS); ++i) {
        stale.mark_rect(i, 0, 1, 1);
    }
    ok = stale_expect("max rects", !stale.is_full() &&
                                          stale.count() == StaleRects::MAX_RECTS,
                      "stored max rects without full fallback") &&
         ok;
    stale.mark_rect(0, 1, 1, 1);
    ok = stale_expect("over max rects", stale.is_full(), "full") && ok;
    return ok;
}

static bool exercise_stale_rects_random(void) {
    const int32_t width = 23;
    const int32_t height = 17;
    const int slots_count = 4;
    const int steps = 3000;
    CaptureTestRng rng(0x51d3a7u);
    std::vector<uint32_t> desktop(static_cast<size_t>(width) * height);
    for (size_t i = 0; i < desktop.size(); ++i) desktop[i] = rng.next();

    struct Slot {
        std::vector<uint32_t> pixels;
        StaleRects stale;
    };
    std::vector<Slot> slots(slots_count);
    for (int i = 0; i < slots_count; ++i) {
        slots[i].pixels.resize(desktop.size());
        for (size_t p = 0; p < desktop.size(); ++p) slots[i].pixels[p] = rng.next();
        slots[i].stale.set_bounds(width, height);
        slots[i].stale.mark_all();
    }

    auto rect_pixels = [&](const StaleRect &rect, auto &&fn) {
        StaleRect clipped = rect;
        if (!clip_stale_rect(clipped, width, height)) return;
        for (int32_t y = clipped.y; y < clipped.y + clipped.height; ++y) {
            for (int32_t x = clipped.x; x < clipped.x + clipped.width; ++x) {
                fn(static_cast<size_t>(y) * width + static_cast<size_t>(x));
            }
        }
    };

    auto check_whole = [&](int step, int slot_index, const char *what) -> bool {
        const Slot &slot = slots[slot_index];
        for (size_t p = 0; p < desktop.size(); ++p) {
            if (slot.pixels[p] != desktop[p]) {
                printf("  capture_stale_rects: step %d slot %d %s: pixel (%zu,%zu) expected 0x%08X, "
                       "got 0x%08X\n",
                       step, slot_index, what, p % width, p / width, desktop[p], slot.pixels[p]);
                return false;
            }
        }
        return true;
    };

    auto check_coverage = [&](int step, int slot_index) -> bool {
        const Slot &slot = slots[slot_index];
        if (slot.stale.is_full()) return true;
        for (size_t p = 0; p < desktop.size(); ++p) {
            if (slot.pixels[p] == desktop[p]) continue;
            int32_t px = static_cast<int32_t>(p % width);
            int32_t py = static_cast<int32_t>(p / width);
            bool covered = false;
            for (size_t r = 0; r < slot.stale.count(); ++r) {
                const StaleRect &rect = slot.stale.at(r);
                if (px >= rect.x && px < rect.x + rect.width && py >= rect.y &&
                    py < rect.y + rect.height) {
                    covered = true;
                    break;
                }
            }
            if (!covered) {
                printf("  capture_stale_rects: step %d slot %d coverage: pixel (%d,%d) differs but "
                       "is not stale\n",
                       step, slot_index, px, py);
                return false;
            }
        }
        return true;
    };

    for (int step = 0; step < steps; ++step) {
        uint32_t op = rng.next() % 3;
        if (op == 0) {
            StaleRect rect;
            rect.x = rng.range(-8, width + 8);
            rect.y = rng.range(-8, height + 8);
            rect.width = rng.range(1, width);
            rect.height = rng.range(1, height);
            rect_pixels(rect, [&](size_t p) { desktop[p] = rng.next(); });
            for (int s = 0; s < slots_count; ++s) slots[s].stale.mark_rect(rect);
        } else if (op == 1) {
            int s = static_cast<int>(rng.next() % slots_count);
            StaleRect rect;
            rect.x = rng.range(-8, width + 8);
            rect.y = rng.range(-8, height + 8);
            rect.width = rng.range(1, 9);
            rect.height = rng.range(1, 9);
            uint32_t xor_value = rng.next() | 0x01010101u;
            rect_pixels(rect, [&](size_t p) { slots[s].pixels[p] ^= xor_value; });
            slots[s].stale.mark_rect(rect);
        } else {
            int s = static_cast<int>(rng.next() % slots_count);
            Slot &slot = slots[s];
            if (slot.stale.is_full()) {
                slot.pixels = desktop;
            } else {
                for (size_t r = 0; r < slot.stale.count(); ++r) {
                    StaleRect rect = slot.stale.at(r);
                    if (rect.x < 0 || rect.y < 0 || rect.width <= 0 || rect.height <= 0 ||
                        rect.x + rect.width > width || rect.y + rect.height > height) {
                        printf("  capture_stale_rects: step %d slot %d rect %zu: expected in-bounds "
                               "rect, got (%d,%d %dx%d)\n",
                               step, s, r, rect.x, rect.y, rect.width, rect.height);
                        return false;
                    }
                    rect_pixels(rect, [&](size_t p) { slot.pixels[p] = desktop[p]; });
                }
            }
            slot.stale.clear();
            if (!check_whole(step, s, "after update")) return false;
        }
        for (int s = 0; s < slots_count; ++s) {
            if (!check_coverage(step, s)) return false;
        }
    }
    return true;
}

static bool exercise_stale_rects(void) {
    bool ok = true;
    ok = exercise_stale_rects_explicit() && ok;
    ok = exercise_stale_rects_random() && ok;
    return capture_check("capture_stale_rects", ok);
}

// ---- WARP helpers ------------------------------------------------------------------------------

static bool create_warp_device(ComPtr<ID3D11Device> &device, ComPtr<ID3D11DeviceContext> &context,
                               std::string &error) {
    D3D_FEATURE_LEVEL level = D3D_FEATURE_LEVEL_11_0;
    HRESULT hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                                   &level, 1, D3D11_SDK_VERSION, device.GetAddressOf(), nullptr,
                                   context.GetAddressOf());
    if (FAILED(hr) || !device || !context) {
        char buffer[128];
        snprintf(buffer, sizeof(buffer), "D3D11CreateDevice(WARP) failed: 0x%08lX",
                 static_cast<unsigned long>(hr));
        error = buffer;
        return false;
    }
    return true;
}

static bool create_bgra_texture(ID3D11Device *device, uint32_t width, uint32_t height, uint32_t bind_flags,
                                D3D11_USAGE usage, uint32_t cpu_access, ComPtr<ID3D11Texture2D> &texture,
                                std::string &error) {
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = width;
    desc.Height = height;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.SampleDesc.Quality = 0;
    desc.Usage = usage;
    desc.BindFlags = bind_flags;
    desc.CPUAccessFlags = cpu_access;
    desc.MiscFlags = 0;
    HRESULT hr = device->CreateTexture2D(&desc, nullptr, texture.GetAddressOf());
    if (FAILED(hr) || !texture) {
        char buffer[128];
        snprintf(buffer, sizeof(buffer), "CreateTexture2D(%ux%u) failed: 0x%08lX", width, height,
                 static_cast<unsigned long>(hr));
        error = buffer;
        return false;
    }
    return true;
}

static bool read_texture_bgra(ID3D11DeviceContext *context, ID3D11Texture2D *texture,
                              ID3D11Texture2D *staging, uint32_t width, uint32_t height,
                              std::vector<uint8_t> &out, std::string &error) {
    context->CopyResource(staging, texture);
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = context->Map(staging, 0, D3D11_MAP_READ, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        char buffer[128];
        snprintf(buffer, sizeof(buffer), "Map(staging) failed: 0x%08lX", static_cast<unsigned long>(hr));
        error = buffer;
        return false;
    }
    size_t row_bytes = static_cast<size_t>(width) * 4;
    if (mapped.RowPitch < row_bytes) {
        context->Unmap(staging, 0);
        error = "staging pitch is too small";
        return false;
    }
    out.resize(static_cast<size_t>(width) * height * 4);
    const uint8_t *src = static_cast<const uint8_t *>(mapped.pData);
    for (uint32_t y = 0; y < height; ++y) {
        std::memcpy(out.data() + static_cast<size_t>(y) * row_bytes,
                    src + static_cast<size_t>(y) * mapped.RowPitch, row_bytes);
    }
    context->Unmap(staging, 0);
    return true;
}

static CursorShape make_color_shape(uint32_t width, uint32_t height, uint32_t pitch, uint32_t seed) {
    CursorShape shape;
    shape.kind = CursorShapeKind::Color;
    shape.width = width;
    shape.height = height;
    uint32_t min_pitch = width * 4;
    if (pitch < min_pitch) pitch = min_pitch;
    shape.pitch = pitch;
    shape.data.assign(static_cast<size_t>(pitch) * height, 0);
    uint32_t state = seed ? seed : 1u;
    for (uint32_t y = 0; y < height; ++y) {
        for (uint32_t x = 0; x < width; ++x) {
            state = state * 1664525u + 1013904223u;
            size_t idx = static_cast<size_t>(y) * pitch + static_cast<size_t>(x) * 4;
            shape.data[idx] = static_cast<uint8_t>(state >> 24);
            shape.data[idx + 1] = static_cast<uint8_t>(state >> 16);
            shape.data[idx + 2] = static_cast<uint8_t>(state >> 8);
            shape.data[idx + 3] = static_cast<uint8_t>((x * 17u + y * 31u + seed) & 0xFFu);
        }
    }
    return shape;
}

static CursorShape make_masked_shape(uint32_t width, uint32_t height, uint32_t pitch, uint32_t seed) {
    CursorShape shape = make_color_shape(width, height, pitch, seed);
    shape.kind = CursorShapeKind::MaskedColor;
    for (uint32_t y = 0; y < height; ++y) {
        for (uint32_t x = 0; x < width; ++x) {
            size_t idx = static_cast<size_t>(y) * shape.pitch + static_cast<size_t>(x) * 4;
            shape.data[idx + 3] = static_cast<uint8_t>((x * 29u + y * 13u + seed) & 0xFFu);
        }
    }
    return shape;
}

static CursorShape make_mono_shape(uint32_t width, uint32_t visible_h, uint32_t pitch, uint32_t seed) {
    CursorShape shape;
    shape.kind = CursorShapeKind::Monochrome;
    shape.width = width;
    shape.height = visible_h * 2;
    uint32_t min_pitch = (width + 7) / 8;
    if (pitch < min_pitch) pitch = min_pitch;
    shape.pitch = pitch;
    shape.data.assign(static_cast<size_t>(pitch) * shape.height, 0);
    uint32_t state = seed ? seed : 1u;
    for (size_t i = 0; i < shape.data.size(); ++i) {
        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;
        shape.data[i] = static_cast<uint8_t>(state);
    }
    return shape;
}

// ---- (b) Cursor shader against the CPU reference -----------------------------------------------

static bool compare_cursor_pixels(const char *label, const CursorShape &shape, int32_t pos_x, int32_t pos_y,
                                  const std::vector<uint8_t> &expected, const std::vector<uint8_t> &got,
                                  uint32_t width, uint32_t height) {
    size_t total = static_cast<size_t>(width) * height * 4;
    for (size_t i = 0; i < total; ++i) {
        if (expected[i] == got[i]) continue;
        size_t pixel = i / 4;
        size_t offset = pixel * 4;
        printf("  capture_cursor_shader: %s kind=%d shape=%ux%u pitch=%u pos=(%d,%d): pixel (%zu,%zu) "
               "expected BGRA %u,%u,%u,%u, got %u,%u,%u,%u\n",
               label, static_cast<int>(shape.kind), shape.width, shape.height, shape.pitch, pos_x, pos_y,
               pixel % width, pixel / width, expected[offset], expected[offset + 1], expected[offset + 2],
               expected[offset + 3], got[offset], got[offset + 1], got[offset + 2], got[offset + 3]);
        return false;
    }
    return true;
}

static bool exercise_cursor_shader(void) {
    std::string error;
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    if (!create_warp_device(device, context, error)) {
        printf("  capture_cursor_shader: expected WARP device, got %s\n", error.c_str());
        return capture_check("capture_cursor_shader", false);
    }
    const uint32_t width = 53;
    const uint32_t height = 37;
    ComPtr<ID3D11Texture2D> desktop;
    ComPtr<ID3D11Texture2D> dst;
    ComPtr<ID3D11Texture2D> staging;
    if (!create_bgra_texture(device.Get(), width, height, D3D11_BIND_SHADER_RESOURCE, D3D11_USAGE_DEFAULT, 0,
                             desktop, error) ||
        !create_bgra_texture(device.Get(), width, height,
                             D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE, D3D11_USAGE_DEFAULT, 0,
                             dst, error) ||
        !create_bgra_texture(device.Get(), width, height, 0, D3D11_USAGE_STAGING, D3D11_CPU_ACCESS_READ,
                             staging, error)) {
        printf("  capture_cursor_shader: expected textures, got %s\n", error.c_str());
        return capture_check("capture_cursor_shader", false);
    }
    std::vector<uint8_t> desktop_cpu(static_cast<size_t>(width) * height * 4);
    for (uint32_t y = 0; y < height; ++y) {
        for (uint32_t x = 0; x < width; ++x) {
            size_t i = (static_cast<size_t>(y) * width + x) * 4;
            desktop_cpu[i] = static_cast<uint8_t>((x * 11u + y * 3u) & 0xFFu);
            desktop_cpu[i + 1] = static_cast<uint8_t>((x * 5u + y * 17u) & 0xFFu);
            desktop_cpu[i + 2] = static_cast<uint8_t>((x * 23u + y * 7u) & 0xFFu);
            desktop_cpu[i + 3] = static_cast<uint8_t>((x * 13u + y * 19u) & 0xFFu);
        }
    }
    context->UpdateSubresource(desktop.Get(), 0, nullptr, desktop_cpu.data(), width * 4, 0);

    ComPtr<ID3D11RenderTargetView> rtv;
    HRESULT hr = device->CreateRenderTargetView(dst.Get(), nullptr, rtv.GetAddressOf());
    if (FAILED(hr) || !rtv) {
        printf("  capture_cursor_shader: expected RTV, got HRESULT 0x%08lX\n", static_cast<unsigned long>(hr));
        return capture_check("capture_cursor_shader", false);
    }
    CursorGpu cursor_gpu;
    if (!cursor_gpu.init_shaders(device.Get(), context.Get(), error)) {
        printf("  capture_cursor_shader: expected shader creation to succeed, got %s\n", error.c_str());
        return capture_check("capture_cursor_shader", false);
    }
    if (!cursor_gpu.set_desktop(desktop.Get(), error)) {
        printf("  capture_cursor_shader: expected desktop view, got %s\n", error.c_str());
        return capture_check("capture_cursor_shader", false);
    }

    std::vector<CursorShape> shapes;
    shapes.push_back(make_color_shape(1, 1, 4, 1));
    shapes.push_back(make_color_shape(3, 5, 12, 2));
    shapes.push_back(make_color_shape(7, 9, 7 * 4 + 4, 3));
    shapes.push_back(make_color_shape(17, 3, 17 * 4, 4));
    shapes.push_back(make_color_shape(31, 17, 31 * 4, 5));
    {
        CursorShape all_alpha = make_color_shape(256, 2, 256 * 4, 6);
        for (uint32_t x = 0; x < 256; ++x) {
            all_alpha.data[(0 * 256 + x) * 4 + 3] = static_cast<uint8_t>(x);
            all_alpha.data[(1 * 256 + x) * 4 + 3] = static_cast<uint8_t>(255 - x);
        }
        shapes.push_back(all_alpha);
    }
    shapes.push_back(make_masked_shape(1, 1, 4, 7));
    shapes.push_back(make_masked_shape(5, 7, 5 * 4 + 4, 8));
    shapes.push_back(make_masked_shape(9, 9, 9 * 4, 9));
    shapes.push_back(make_masked_shape(17, 5, 17 * 4, 10));
    {
        CursorShape all_masks = make_masked_shape(256, 1, 256 * 4, 11);
        for (uint32_t x = 0; x < 256; ++x) {
            all_masks.data[x * 4 + 3] = static_cast<uint8_t>(x);
        }
        shapes.push_back(all_masks);
    }
    shapes.push_back(make_mono_shape(1, 1, 1, 12));
    shapes.push_back(make_mono_shape(3, 2, 1, 13));
    shapes.push_back(make_mono_shape(7, 3, 1, 14));
    shapes.push_back(make_mono_shape(8, 5, 1, 15));
    shapes.push_back(make_mono_shape(9, 7, 2, 16));
    shapes.push_back(make_mono_shape(15, 1, 2, 17));
    shapes.push_back(make_mono_shape(16, 3, 2, 18));
    shapes.push_back(make_mono_shape(17, 9, 3, 19));
    shapes.push_back(make_mono_shape(31, 2, 4, 20));
    shapes.push_back(make_mono_shape(33, 5, 5, 21));

    bool ok = true;
    for (const CursorShape &shape : shapes) {
        int32_t w = static_cast<int32_t>(shape.width);
        int32_t h = static_cast<int32_t>(shape.visible_height());
        int32_t sw = static_cast<int32_t>(width);
        int32_t sh = static_cast<int32_t>(height);
        std::vector<std::pair<int32_t, int32_t>> positions;
        positions.push_back(std::make_pair(-w, -h));
        positions.push_back(std::make_pair(-w + 1, -h + 1));
        positions.push_back(std::make_pair(-1, -1));
        positions.push_back(std::make_pair(0, 0));
        positions.push_back(std::make_pair(sw - w, sh - h));
        positions.push_back(std::make_pair(sw - w + 1, sh - h + 1));
        positions.push_back(std::make_pair(sw - 1, sh - 1));
        positions.push_back(std::make_pair(sw, sh));
        positions.push_back(std::make_pair(-w, sh));
        positions.push_back(std::make_pair(sw, -h));
        positions.push_back(std::make_pair(sw / 2 - w / 2, sh / 2 - h / 2));
        positions.push_back(std::make_pair(-w - 1, 5));
        positions.push_back(std::make_pair(sw - w + 1, 5));
        positions.push_back(std::make_pair(5, -h - 1));
        positions.push_back(std::make_pair(5, sh - h + 1));
        positions.push_back(std::make_pair(sw - w, 0));
        positions.push_back(std::make_pair(0, sh - h));
        positions.push_back(std::make_pair(sw / 2, 0));
        positions.push_back(std::make_pair(0, sh / 2));
        for (int32_t x = 0; x < w; x += sw) positions.push_back(std::make_pair(-x, 0));
        for (int32_t y = 0; y < h; y += sh) positions.push_back(std::make_pair(0, -y));
        for (const auto &pos : positions) {
            context->CopyResource(dst.Get(), desktop.Get());
            StaleRect clip;
            clip.x = pos.first;
            clip.y = pos.second;
            clip.width = w;
            clip.height = h;
            if (!clip_stale_rect(clip, sw, sh)) clip = StaleRect();
            if (!cursor_gpu.draw(rtv.Get(), shape, pos.first, pos.second, clip, width, height, error)) {
                printf("  capture_cursor_shader: kind=%d shape=%ux%u pos=(%d,%d): expected draw to "
                       "succeed, got %s\n",
                       static_cast<int>(shape.kind), shape.width, shape.height, pos.first, pos.second,
                       error.c_str());
                ok = false;
                break;
            }
            std::vector<uint8_t> got;
            if (!read_texture_bgra(context.Get(), dst.Get(), staging.Get(), width, height, got, error)) {
                printf("  capture_cursor_shader: kind=%d shape=%ux%u pos=(%d,%d): expected readback, got "
                       "%s\n",
                       static_cast<int>(shape.kind), shape.width, shape.height, pos.first, pos.second,
                       error.c_str());
                ok = false;
                break;
            }
            std::vector<uint8_t> expected = desktop_cpu;
            composite_cursor_bgra(expected, width * 4, 0, 0, width, height, shape, pos.first, pos.second);
            if (!compare_cursor_pixels("shader", shape, pos.first, pos.second, expected, got, width, height)) {
                ok = false;
                break;
            }
        }
        if (!ok) break;
    }
    return capture_check("capture_cursor_shader", ok);
}

// ---- (c) Complete compose path against full copies ---------------------------------------------

static bool exercise_compose_path(bool use_shader, const char *label, uint32_t seed) {
    std::string error;
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    if (!create_warp_device(device, context, error)) {
        printf("  %s: expected WARP device, got %s\n", label, error.c_str());
        return capture_check(label, false);
    }
    const uint32_t width = 61;
    const uint32_t height = 43;
    CaptureComposer composer;
    std::shared_ptr<WinReleaseGate> gate;
    if (!composer.init(device.Get(), context.Get(), nullptr, nullptr, gate, use_shader, error)) {
        printf("  %s: expected composer init, got %s\n", label, error.c_str());
        return capture_check(label, false);
    }
    if (!composer.reset(width, height, error)) {
        printf("  %s: expected composer reset, got %s\n", label, error.c_str());
        return capture_check(label, false);
    }
    if (use_shader && !composer.cursor_shader_ready()) {
        printf("  %s: expected cursor shader ready on WARP, got false\n", label);
        return capture_check(label, false);
    }
    ComPtr<ID3D11Texture2D> acquired;
    ComPtr<ID3D11Texture2D> staging;
    if (!create_bgra_texture(device.Get(), width, height, 0, D3D11_USAGE_DEFAULT, 0, acquired, error) ||
        !create_bgra_texture(device.Get(), width, height, 0, D3D11_USAGE_STAGING, D3D11_CPU_ACCESS_READ,
                             staging, error)) {
        printf("  %s: expected textures, got %s\n", label, error.c_str());
        return capture_check(label, false);
    }

    std::vector<CursorShape> shapes;
    shapes.push_back(make_color_shape(5, 4, 20, 1));
    shapes.push_back(make_masked_shape(3, 3, 12, 2));
    shapes.push_back(make_mono_shape(7, 3, 2, 3));
    shapes.push_back(make_color_shape(9, 7, 9 * 4 + 4, 4));

    CaptureTestRng rng(seed);
    std::vector<uint8_t> acquired_cpu(static_cast<size_t>(width) * height * 4);
    for (size_t i = 0; i < acquired_cpu.size(); ++i) acquired_cpu[i] = static_cast<uint8_t>(rng.next());
    std::vector<uint8_t> desktop_cpu = acquired_cpu;
    context->UpdateSubresource(acquired.Get(), 0, nullptr, acquired_cpu.data(), width * 4, 0);

    CursorState &cursor = composer.cursor();
    cursor.has_shape = true;
    cursor.shape = shapes[0];
    cursor.visible = true;
    cursor.x = static_cast<int32_t>(width / 2);
    cursor.y = static_cast<int32_t>(height / 2);

    bool first = true;
    const int steps = use_shader ? 140 : 70;
    for (int step = 0; step < steps; ++step) {
        bool shape_changed = false;
        if (rng.next() % 10 == 0) {
            cursor.shape = shapes[rng.next() % shapes.size()];
            cursor.has_shape = true;
            shape_changed = true;
        }
        if (rng.next() % 2 == 0) {
            cursor.visible = (rng.next() % 4) != 0;
            cursor.x = rng.range(-12, static_cast<int32_t>(width) + 12);
            cursor.y = rng.range(-12, static_cast<int32_t>(height) + 12);
        }
        std::vector<StaleRect> cursor_dirty;
        composer.take_cursor_dirty_rects(shape_changed, cursor_dirty);

        bool desktop_changed = false;
        uint32_t choice = rng.next() % 10;
        if (first || choice < 2) {
            for (size_t i = 0; i < acquired_cpu.size(); ++i) acquired_cpu[i] = static_cast<uint8_t>(rng.next());
            context->UpdateSubresource(acquired.Get(), 0, nullptr, acquired_cpu.data(), width * 4, 0);
            if (!composer.update_desktop(acquired.Get(), nullptr, 0, true, error)) {
                printf("  %s: step %d: expected full desktop update, got %s\n", label, step, error.c_str());
                return capture_check(label, false);
            }
            desktop_cpu = acquired_cpu;
            desktop_changed = true;
            first = false;
        } else if (choice < 9) {
            size_t count = static_cast<size_t>(rng.range(1, 5));
            if (choice == 8) count = 20;
            std::vector<StaleRect> rects(count);
            for (size_t r = 0; r < count; ++r) {
                rects[r].x = rng.range(-6, static_cast<int32_t>(width) + 6);
                rects[r].y = rng.range(-6, static_cast<int32_t>(height) + 6);
                rects[r].width = rng.range(1, static_cast<int32_t>(width));
                rects[r].height = rng.range(1, static_cast<int32_t>(height));
                StaleRect clipped = rects[r];
                if (!clip_stale_rect(clipped, static_cast<int32_t>(width), static_cast<int32_t>(height))) {
                    continue;
                }
                for (int32_t y = clipped.y; y < clipped.y + clipped.height; ++y) {
                    for (int32_t x = clipped.x; x < clipped.x + clipped.width; ++x) {
                        size_t idx = (static_cast<size_t>(y) * width + x) * 4;
                        acquired_cpu[idx] = static_cast<uint8_t>(rng.next());
                        acquired_cpu[idx + 1] = static_cast<uint8_t>(rng.next());
                        acquired_cpu[idx + 2] = static_cast<uint8_t>(rng.next());
                        acquired_cpu[idx + 3] = static_cast<uint8_t>(rng.next());
                    }
                }
            }
            context->UpdateSubresource(acquired.Get(), 0, nullptr, acquired_cpu.data(), width * 4, 0);
            if (!composer.update_desktop(acquired.Get(), rects.data(), rects.size(), false, error)) {
                printf("  %s: step %d: expected partial desktop update, got %s\n", label, step,
                       error.c_str());
                return capture_check(label, false);
            }
            desktop_cpu = acquired_cpu;
            desktop_changed = true;
        }
        (void)desktop_changed;

        int slot_index = -1;
        CaptureComposer::SlotPick pick = composer.pick_slot(slot_index, error);
        if (pick != CaptureComposer::SlotPick::Ok) {
            printf("  %s: step %d: expected free ring slot, got %s\n", label, step,
                   pick == CaptureComposer::SlotPick::Wait ? "wait" : error.c_str());
            return capture_check(label, false);
        }
        if (!composer.compose_slot(slot_index, error)) {
            printf("  %s: step %d slot %d: expected compose, got %s\n", label, step, slot_index,
                   error.c_str());
            return capture_check(label, false);
        }
        composer.wait_for_capture_gpu();

        std::vector<uint8_t> got;
        if (!read_texture_bgra(context.Get(), composer.slot_texture(slot_index), staging.Get(), width, height,
                               got, error)) {
            printf("  %s: step %d slot %d: expected readback, got %s\n", label, step, slot_index,
                   error.c_str());
            return capture_check(label, false);
        }
        std::vector<uint8_t> expected = desktop_cpu;
        if (cursor.visible && cursor.has_shape) {
            composite_cursor_bgra(expected, width * 4, 0, 0, width, height, cursor.shape, cursor.x, cursor.y);
        }
        for (size_t i = 0; i < expected.size(); ++i) {
            if (expected[i] == got[i]) continue;
            size_t pixel = i / 4;
            size_t offset = pixel * 4;
            printf("  %s: step %d slot %d cursor kind=%d visible=%d pos=(%d,%d): pixel (%zu,%zu) "
                   "expected BGRA %u,%u,%u,%u, got %u,%u,%u,%u\n",
                   label, step, slot_index, static_cast<int>(cursor.shape.kind), cursor.visible ? 1 : 0,
                   cursor.x, cursor.y, pixel % width, pixel / width, expected[offset], expected[offset + 1],
                   expected[offset + 2], expected[offset + 3], got[offset], got[offset + 1],
                   got[offset + 2], got[offset + 3]);
            return capture_check(label, false);
        }
    }
    return capture_check(label, true);
}

// ---- (d) Desktop Duplication probe -------------------------------------------------------------

static std::string wide_to_utf8(const wchar_t *text, size_t cap) {
    size_t len = 0;
    while (len < cap && text[len]) ++len;
    if (len == 0) return std::string();
    int needed = WideCharToMultiByte(CP_UTF8, 0, text, static_cast<int>(len), nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return std::string();
    std::string out(static_cast<size_t>(needed), '\0');
    WideCharToMultiByte(CP_UTF8, 0, text, static_cast<int>(len), &out[0], needed, nullptr, nullptr);
    return out;
}

static void exercise_duplication_probe(void) {
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) {
        printf("capture_duplication_probe: no DXGI factory (0x%08lX)\n", static_cast<unsigned long>(hr));
        return;
    }
    ComPtr<IDXGIAdapter1> chosen_adapter;
    ComPtr<IDXGIOutput1> chosen_output;
    std::string adapter_name;
    for (UINT adapter_index = 0;; ++adapter_index) {
        ComPtr<IDXGIAdapter1> adapter;
        if (FAILED(factory->EnumAdapters1(adapter_index, adapter.GetAddressOf())) || !adapter) break;
        for (UINT output_index = 0;; ++output_index) {
            ComPtr<IDXGIOutput> output;
            if (FAILED(adapter->EnumOutputs(output_index, output.GetAddressOf())) || !output) break;
            ComPtr<IDXGIOutput1> output1;
            if (SUCCEEDED(output.As(&output1)) && output1) {
                DXGI_ADAPTER_DESC1 adapter_desc{};
                if (SUCCEEDED(adapter->GetDesc1(&adapter_desc))) {
                    adapter_name = wide_to_utf8(adapter_desc.Description, 128);
                }
                chosen_adapter = adapter;
                chosen_output = output1;
                break;
            }
        }
        if (chosen_output) break;
    }
    if (!chosen_output || !chosen_adapter) {
        printf("capture_duplication_probe: no DXGI output on this desktop\n");
        return;
    }
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    if (!win_create_d3d11_device(chosen_adapter.Get(), device, context)) {
        printf("capture_duplication_probe: Desktop Duplication unavailable (device creation failed)\n");
        return;
    }
    ComPtr<IDXGIOutputDuplication> duplication;
    HRESULT dup_hr = E_FAIL;
    ComPtr<IDXGIOutput5> output5;
    if (SUCCEEDED(chosen_output.As(&output5)) && output5) {
        DXGI_FORMAT formats[1] = {DXGI_FORMAT_B8G8R8A8_UNORM};
        dup_hr = output5->DuplicateOutput1(device.Get(), 0, 1, formats, duplication.GetAddressOf());
        if (FAILED(dup_hr)) {
            duplication.Reset();
            dup_hr = chosen_output->DuplicateOutput(device.Get(), duplication.GetAddressOf());
        }
    } else {
        dup_hr = chosen_output->DuplicateOutput(device.Get(), duplication.GetAddressOf());
    }
    if (FAILED(dup_hr) || !duplication) {
        printf("capture_duplication_probe: Desktop Duplication unavailable on '%s' (0x%08lX)\n",
               adapter_name.c_str(), static_cast<unsigned long>(dup_hr));
        return;
    }
    DXGI_OUTDUPL_DESC desc{};
    duplication->GetDesc(&desc);
    printf("capture_duplication_probe: Desktop Duplication available on '%s' (%ux%u)\n",
           adapter_name.c_str(), desc.ModeDesc.Width, desc.ModeDesc.Height);

    auto start = std::chrono::steady_clock::now();
    uint64_t frames = 0;
    uint64_t image_frames = 0;
    uint64_t dirty_frames = 0;
    uint64_t total_rects = 0;
    uint64_t pointer_updates = 0;
    uint32_t max_metadata = 0;
    for (;;) {
        double elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();
        if (elapsed >= 2.0) break;
        DXGI_OUTDUPL_FRAME_INFO info{};
        ComPtr<IDXGIResource> resource;
        hr = duplication->AcquireNextFrame(20, &info, resource.GetAddressOf());
        if (hr == DXGI_ERROR_WAIT_TIMEOUT) continue;
        if (FAILED(hr)) {
            printf("capture_duplication_probe: AcquireNextFrame failed: 0x%08lX\n",
                   static_cast<unsigned long>(hr));
            break;
        }
        frames += 1;
        if (info.LastPresentTime.QuadPart != 0) image_frames += 1;
        if (info.TotalMetadataBufferSize > max_metadata) max_metadata = info.TotalMetadataBufferSize;
        if (info.TotalMetadataBufferSize > 0) {
            dirty_frames += 1;
            size_t move_cap = (static_cast<size_t>(info.TotalMetadataBufferSize) +
                               sizeof(DXGI_OUTDUPL_MOVE_RECT) - 1) /
                              sizeof(DXGI_OUTDUPL_MOVE_RECT);
            std::vector<DXGI_OUTDUPL_MOVE_RECT> moves(move_cap);
            UINT got = 0;
            if (SUCCEEDED(duplication->GetFrameMoveRects(static_cast<UINT>(moves.size() * sizeof(moves[0])),
                                                         moves.data(), &got))) {
                total_rects += got / sizeof(DXGI_OUTDUPL_MOVE_RECT);
            }
            size_t rect_cap =
                (static_cast<size_t>(info.TotalMetadataBufferSize) + sizeof(RECT) - 1) / sizeof(RECT);
            std::vector<RECT> rects(rect_cap);
            got = 0;
            if (SUCCEEDED(duplication->GetFrameDirtyRects(static_cast<UINT>(rects.size() * sizeof(rects[0])),
                                                          rects.data(), &got))) {
                total_rects += got / sizeof(RECT);
            }
        }
        if (info.LastMouseUpdateTime.QuadPart != 0) pointer_updates += 1;
        duplication->ReleaseFrame();
    }
    double elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();
    printf("capture_duplication_probe: %.2fs frames=%llu image=%llu fps=%.1f dirty_frames=%llu "
           "rects=%llu pointer_updates=%llu max_metadata=%u\n",
           elapsed, static_cast<unsigned long long>(frames), static_cast<unsigned long long>(image_frames),
           elapsed > 0.0 ? static_cast<double>(frames) / elapsed : 0.0,
           static_cast<unsigned long long>(dirty_frames), static_cast<unsigned long long>(total_rects),
           static_cast<unsigned long long>(pointer_updates), max_metadata);
}

// ---- Capture benchmark -------------------------------------------------------------------------

struct LegacyCursor {
    ComPtr<ID3D11Texture2D> staging;
    uint32_t staging_w = 0;
    uint32_t staging_h = 0;
    std::vector<uint8_t> patch;
};

static bool legacy_cpu_cursor(ID3D11Device *device, ID3D11DeviceContext *context, ID3D11Texture2D *desktop,
                              ID3D11Texture2D *slot, const CursorShape &shape, int32_t pos_x, int32_t pos_y,
                              uint32_t width, uint32_t height, LegacyCursor &scratch, std::string &error) {
    StaleRect rect;
    rect.x = pos_x;
    rect.y = pos_y;
    rect.width = static_cast<int32_t>(shape.width);
    rect.height = static_cast<int32_t>(shape.visible_height());
    if (!clip_stale_rect(rect, static_cast<int32_t>(width), static_cast<int32_t>(height))) return true;
    uint32_t rw = static_cast<uint32_t>(rect.width);
    uint32_t rh = static_cast<uint32_t>(rect.height);
    if (!scratch.staging || scratch.staging_w < rw || scratch.staging_h < rh) {
        uint32_t sw = rw > 64 ? rw : 64;
        uint32_t sh = rh > 64 ? rh : 64;
        if (!create_bgra_texture(device, sw, sh, 0, D3D11_USAGE_STAGING, D3D11_CPU_ACCESS_READ, scratch.staging,
                                 error)) {
            return false;
        }
        scratch.staging_w = sw;
        scratch.staging_h = sh;
    }
    D3D11_BOX box{};
    box.left = static_cast<UINT>(rect.x);
    box.top = static_cast<UINT>(rect.y);
    box.front = 0;
    box.right = static_cast<UINT>(static_cast<int64_t>(rect.x) + rw);
    box.bottom = static_cast<UINT>(static_cast<int64_t>(rect.y) + rh);
    box.back = 1;
    size_t stride = static_cast<size_t>(rw) * 4;
    size_t size = stride * rh;
    scratch.patch.resize(size);
    context->CopySubresourceRegion(scratch.staging.Get(), 0, 0, 0, 0, desktop, 0, &box);
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = context->Map(scratch.staging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        error = "Map(cursor staging) failed";
        return false;
    }
    if (mapped.RowPitch < stride) {
        context->Unmap(scratch.staging.Get(), 0);
        error = "cursor staging pitch too small";
        return false;
    }
    const uint8_t *src = static_cast<const uint8_t *>(mapped.pData);
    for (uint32_t row = 0; row < rh; ++row) {
        std::memcpy(scratch.patch.data() + static_cast<size_t>(row) * stride,
                    src + static_cast<size_t>(row) * mapped.RowPitch, stride);
    }
    context->Unmap(scratch.staging.Get(), 0);
    composite_cursor_bgra(scratch.patch, stride, rect.x, rect.y, rw, rh, shape, pos_x, pos_y);
    context->UpdateSubresource(slot, 0, &box, scratch.patch.data(), static_cast<UINT>(stride), 0);
    return true;
}

static void legacy_wait_gpu(ID3D11DeviceContext *context, ID3D11Query *query) {
    context->End(query);
    context->Flush();
    auto start = std::chrono::steady_clock::now();
    for (;;) {
        BOOL done = FALSE;
        if (FAILED(context->GetData(query, &done, sizeof(BOOL), 0))) break;
        if (done) break;
        if (std::chrono::steady_clock::now() - start > std::chrono::milliseconds(100)) break;
        std::this_thread::yield();
    }
}

static double bench_percentile_ms(std::vector<double> &times, double percentile) {
    if (times.empty()) return 0.0;
    std::sort(times.begin(), times.end());
    double position = (static_cast<double>(times.size()) - 1.0) * percentile;
    size_t index = static_cast<size_t>(position + 0.5);
    if (index >= times.size()) index = times.size() - 1;
    return times[index] / 1000.0;
}

struct BenchScenario {
    const char *name;
    bool desktop_changes;
    StaleRect rect;
    bool cursor_moves;
};

static bool run_capture_benchmark(ID3D11Device *device, ID3D11DeviceContext *context, const char *label,
                                  int frames) {
    const uint32_t width = 2400;
    const uint32_t height = 1600;
    std::string error;
    ComPtr<ID3D11Texture2D> acquired;
    ComPtr<ID3D11Texture2D> old_desktop;
    ComPtr<ID3D11Texture2D> old_slot;
    if (!create_bgra_texture(device, width, height, 0, D3D11_USAGE_DEFAULT, 0, acquired, error) ||
        !create_bgra_texture(device, width, height, 0, D3D11_USAGE_DEFAULT, 0, old_desktop, error) ||
        !create_bgra_texture(device, width, height, 0, D3D11_USAGE_DEFAULT, 0, old_slot, error)) {
        printf("  capture_bench: expected textures, got %s\n", error.c_str());
        return false;
    }
    D3D11_QUERY_DESC query_desc{};
    query_desc.Query = D3D11_QUERY_EVENT;
    ComPtr<ID3D11Query> old_query;
    HRESULT hr = device->CreateQuery(&query_desc, old_query.GetAddressOf());
    if (FAILED(hr) || !old_query) {
        printf("  capture_bench: expected event query, got 0x%08lX\n", static_cast<unsigned long>(hr));
        return false;
    }
    LegacyCursor legacy;
    CursorShape cursor_shape = make_color_shape(32, 32, 32 * 4, 77);
    const int32_t cursor_base_x = 1000;
    const int32_t cursor_base_y = 800;

    BenchScenario scenarios[4];
    scenarios[0].name = "typed letter";
    scenarios[0].desktop_changes = true;
    scenarios[0].rect = StaleRect{100, 100, 24, 28};
    scenarios[0].cursor_moves = false;
    scenarios[1].name = "25% change";
    scenarios[1].desktop_changes = true;
    scenarios[1].rect = StaleRect{0, 0, static_cast<int32_t>(width / 2), static_cast<int32_t>(height / 2)};
    scenarios[1].cursor_moves = false;
    scenarios[2].name = "full change";
    scenarios[2].desktop_changes = true;
    scenarios[2].rect = StaleRect{0, 0, static_cast<int32_t>(width), static_cast<int32_t>(height)};
    scenarios[2].cursor_moves = false;
    scenarios[3].name = "cursor move";
    scenarios[3].desktop_changes = false;
    scenarios[3].rect = StaleRect{0, 0, 0, 0};
    scenarios[3].cursor_moves = true;

    CaptureComposer composer;
    std::shared_ptr<WinReleaseGate> gate;
    if (!composer.init(device, context, nullptr, nullptr, gate, true, error)) {
        printf("  capture_bench: expected composer init, got %s\n", error.c_str());
        return false;
    }
    context->CopyResource(old_desktop.Get(), acquired.Get());
    context->CopyResource(old_slot.Get(), old_desktop.Get());
    printf("capture_bench (%s) 2400x1600, %d frames%s:\n", label, frames,
           composer.cursor_shader_ready() ? "" : " [cursor shader unavailable, CPU cursor]");
    bool ok = true;
    for (int s = 0; s < 4; ++s) {
        const BenchScenario &scenario = scenarios[s];
        composer.set_cursor_shader_enabled(true);
        if (!composer.reset(width, height, error)) {
            printf("  capture_bench %s: expected reset, got %s\n", scenario.name, error.c_str());
            return false;
        }
        composer.cursor() = CursorState();
        CursorState &cursor = composer.cursor();
        cursor.has_shape = true;
        cursor.shape = cursor_shape;
        cursor.visible = true;
        cursor.x = cursor_base_x;
        cursor.y = cursor_base_y;
        if (!composer.update_desktop(acquired.Get(), nullptr, 0, true, error)) {
            printf("  capture_bench %s: expected initial desktop, got %s\n", scenario.name, error.c_str());
            return false;
        }

        const int warmup = 5;
        std::vector<double> old_times;
        std::vector<double> new_times;
        old_times.reserve(static_cast<size_t>(frames));
        new_times.reserve(static_cast<size_t>(frames));

        for (int i = 0; i < warmup + frames; ++i) {
            bool measure = i >= warmup;
            int32_t cx = cursor_base_x;
            int32_t cy = cursor_base_y;
            if (scenario.cursor_moves) {
                cx = cursor_base_x + (i * 2) % 200;
                cy = cursor_base_y + (i * 3) % 150;
            }

            auto old_start = std::chrono::steady_clock::now();
            if (scenario.desktop_changes) context->CopyResource(old_desktop.Get(), acquired.Get());
            context->CopyResource(old_slot.Get(), old_desktop.Get());
            if (!legacy_cpu_cursor(device, context, old_desktop.Get(), old_slot.Get(), cursor_shape, cx, cy,
                                   width, height, legacy, error)) {
                printf("  capture_bench %s: expected legacy cursor, got %s\n", scenario.name, error.c_str());
                return false;
            }
            legacy_wait_gpu(context, old_query.Get());
            auto old_end = std::chrono::steady_clock::now();
            if (measure) {
                old_times.push_back(
                    std::chrono::duration<double, std::micro>(old_end - old_start).count());
            }

            auto new_start = std::chrono::steady_clock::now();
            if (scenario.desktop_changes) {
                if (!composer.update_desktop(acquired.Get(), &scenario.rect, 1, false, error)) {
                    printf("  capture_bench %s: expected desktop update, got %s\n", scenario.name,
                           error.c_str());
                    return false;
                }
            }
            if (scenario.cursor_moves) {
                cursor.x = cx;
                cursor.y = cy;
                std::vector<StaleRect> cursor_dirty;
                composer.take_cursor_dirty_rects(false, cursor_dirty);
            }
            int slot_index = -1;
            CaptureComposer::SlotPick pick = composer.pick_slot(slot_index, error);
            if (pick != CaptureComposer::SlotPick::Ok) {
                printf("  capture_bench %s: expected ring slot, got %s\n", scenario.name,
                       pick == CaptureComposer::SlotPick::Wait ? "wait" : error.c_str());
                return false;
            }
            if (!composer.compose_slot(slot_index, error)) {
                printf("  capture_bench %s: expected compose, got %s\n", scenario.name, error.c_str());
                return false;
            }
            composer.wait_for_capture_gpu();
            auto new_end = std::chrono::steady_clock::now();
            if (measure) {
                new_times.push_back(
                    std::chrono::duration<double, std::micro>(new_end - new_start).count());
            }
        }
        printf("  %-12s old p50 %.2f p95 %.2f ms | new p50 %.2f p95 %.2f ms\n", scenario.name,
               bench_percentile_ms(old_times, 0.50), bench_percentile_ms(old_times, 0.95),
               bench_percentile_ms(new_times, 0.50), bench_percentile_ms(new_times, 0.95));
    }
    return ok;
}

int capture_bench_main(void) {
    std::string error;
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) {
        printf("capture_bench: expected DXGI factory, got 0x%08lX\n", static_cast<unsigned long>(hr));
        return 1;
    }
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    std::string adapter_name;
    for (UINT index = 0;; ++index) {
        ComPtr<IDXGIAdapter1> adapter;
        if (FAILED(factory->EnumAdapters1(index, adapter.GetAddressOf())) || !adapter) break;
        DXGI_ADAPTER_DESC1 desc{};
        if (SUCCEEDED(adapter->GetDesc1(&desc)) && (desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0) continue;
        if (win_create_d3d11_device(adapter.Get(), device, context)) {
            if (SUCCEEDED(adapter->GetDesc1(&desc))) adapter_name = wide_to_utf8(desc.Description, 128);
            break;
        }
    }
    if (!device || !context) {
        printf("capture_bench: expected a hardware D3D11 adapter, got none\n");
        return 1;
    }
    printf("capture_bench: hardware adapter '%s'\n", adapter_name.c_str());
    bool ok = run_capture_benchmark(device.Get(), context.Get(), "hardware", 200);
    return ok ? 0 : 1;
}

bool exercise_capture(void) {
    bool ok = true;
    capture_begin("capture_stale_rects");
    ok = exercise_stale_rects() && ok;
    capture_begin("capture_cursor_shader");
    ok = exercise_cursor_shader() && ok;
    capture_begin("capture_compose_gpu");
    ok = exercise_compose_path(true, "capture_compose_gpu", 0x1234u) && ok;
    capture_begin("capture_compose_cpu");
    ok = exercise_compose_path(false, "capture_compose_cpu", 0x5678u) && ok;
    capture_begin("capture_duplication_probe");
    exercise_duplication_probe();

    std::string error;
    ComPtr<ID3D11Device> warp_device;
    ComPtr<ID3D11DeviceContext> warp_context;
    capture_begin("capture_bench_software_warp");
    if (create_warp_device(warp_device, warp_context, error)) {
        ok = run_capture_benchmark(warp_device.Get(), warp_context.Get(), "software WARP", 24) && ok;
    } else {
        printf("capture_bench (software WARP): expected device, got %s\n", error.c_str());
        ok = false;
    }
    return ok;
}
