// Encoder performance and SIMD self-tests, plus the bench-encode mode for a real Windows PC.
#include "encoder.h"
#include "color.h"

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <memory>
#include <string>
#include <thread>
#include <utility>
#include <vector>

namespace {

static const uint8_t BENCH_FONT[16][7] = {
    {0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E}, {0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x1F},
    {0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F}, {0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F},
    {0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04}, {0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11},
    {0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10}, {0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10},
    {0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11}, {0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E},
    {0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E}, {0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11},
    {0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11}, {0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11},
    {0x0E, 0x13, 0x15, 0x15, 0x15, 0x19, 0x0E}, {0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11},
};

static void fill_bench_frame(std::vector<uint8_t> &pixels, uint32_t width, uint32_t height, uint32_t frame_index) {
    pixels.resize(static_cast<size_t>(width) * height * 4);
    int shift = static_cast<int>((frame_index * 2u) & 511u);
    for (uint32_t y = 0; y < height; y++) {
        int gy = (static_cast<int>(y) * 2 + shift) & 511;
        int ty = gy < 256 ? gy : 511 - gy;
        int gx = (shift * 2) & 511;
        uint8_t *row = pixels.data() + static_cast<size_t>(y) * width * 4;
        for (uint32_t x = 0; x < width; x++) {
            int tx = gx < 256 ? gx : 511 - gx;
            int r = (tx + ty) >> 1;
            int g = (255 - tx + ty) >> 1;
            int b = (tx + 255 - ty) >> 1;
            row[x * 4] = static_cast<uint8_t>(b);
            row[x * 4 + 1] = static_cast<uint8_t>(g);
            row[x * 4 + 2] = static_cast<uint8_t>(r);
            row[x * 4 + 3] = 255;
            gx += 2;
            if (gx >= 512) gx -= 512;
        }
    }
    const uint32_t margin = 16;
    uint32_t cols = (width - 32) / 8;
    uint32_t rows = (height - 32) / 8;
    for (uint32_t cy = 0; cy < rows; cy++) {
        for (uint32_t cx = 0; cx < cols; cx++) {
            uint32_t phase = (cx * 7u + cy * 11u + frame_index) % 8u;
            uint32_t last = frame_index >= phase ? frame_index - phase : 0u;
            uint32_t code = (cx * 2654435761u) ^ (cy * 40503u) ^ (last * 2246822519u);
            const uint8_t *glyph = BENCH_FONT[code & 15u];
            bool light = ((code >> 4) & 1u) != 0;
            uint8_t ink = light ? 235 : 25;
            uint32_t x0 = margin + cx * 8 + 1;
            uint32_t y0 = margin + cy * 8;
            for (uint32_t gy = 0; gy < 7; gy++) {
                uint8_t bits = glyph[gy];
                uint8_t *row = pixels.data() + (static_cast<size_t>(y0 + gy) * width + x0) * 4;
                for (uint32_t gx = 0; gx < 5; gx++) {
                    if (bits & (1u << (4 - gx))) {
                        uint8_t *p = row + gx * 4;
                        p[0] = ink;
                        p[1] = ink;
                        p[2] = ink;
                    }
                }
            }
        }
    }
}

static bool check(const char *name, bool ok) {
    printf("%s: %s\n", name, ok ? "ok" : "FAIL");
    return ok;
}

static double percentile_ms(std::vector<double> values, double p) {
    if (values.empty()) return 0.0;
    std::sort(values.begin(), values.end());
    double rank = (static_cast<double>(values.size()) - 1.0) * p;
    size_t lo = static_cast<size_t>(std::floor(rank));
    size_t hi = static_cast<size_t>(std::ceil(rank));
    double frac = rank - static_cast<double>(lo);
    return values[lo] * (1.0 - frac) + values[hi] * frac;
}

// ---- SIMD equivalence tests ------------------------------------------------------------------

static const uint32_t TEST_SIZES[][2] = {
    {1, 1}, {2, 2}, {3, 5}, {4, 2}, {5, 7}, {8, 8}, {17, 9}, {63, 47}, {64, 48}, {127, 93}, {320, 200},
};

static void fill_random_bgra(std::vector<uint8_t> &pixels, size_t len, uint32_t seed) {
    pixels.resize(len);
    uint32_t state = seed * 747796405u + 2891336453u;
    for (size_t i = 0; i < len; i++) {
        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;
        pixels[i] = static_cast<uint8_t>(state >> 24);
    }
}

// Previous double-precision bilinear resize, kept here only as the accuracy reference.
static std::vector<uint8_t> resize_double_reference(const uint8_t *src, size_t src_stride, uint32_t src_w,
                                                    uint32_t src_h, uint32_t dst_w, uint32_t dst_h) {
    if (src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0) return {};
    if (src_w == dst_w && src_h == dst_h && src_stride == static_cast<size_t>(src_w) * 4) {
        return std::vector<uint8_t>(src, src + static_cast<size_t>(src_w) * src_h * 4);
    }
    size_t dst_size = 0;
    if (!win_bgra_size(dst_w, dst_h, dst_size)) return {};
    std::vector<uint8_t> dst(dst_size, 0);
    size_t sw = src_w, sh = src_h, dw = dst_w, dh = dst_h;
    for (size_t y = 0; y < dh; y++) {
        double sy = (static_cast<double>(y) + 0.5) * static_cast<double>(sh) / static_cast<double>(dh) - 0.5;
        if (sy < 0.0) sy = 0.0;
        double max_y = static_cast<double>(sh > 0 ? sh - 1 : 0);
        if (sy > max_y) sy = max_y;
        size_t y0 = static_cast<size_t>(std::floor(sy));
        size_t y1 = y0 + 1 < sh ? y0 + 1 : sh - 1;
        double fy = sy - static_cast<double>(y0);
        for (size_t x = 0; x < dw; x++) {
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
            for (size_t c = 0; c < 4; c++) {
                double top = static_cast<double>(src[i00 + c]) * (1.0 - fx) +
                             static_cast<double>(src[i10 + c]) * fx;
                double bot = static_cast<double>(src[i01 + c]) * (1.0 - fx) +
                             static_cast<double>(src[i11 + c]) * fx;
                long rounded = std::lround(top * (1.0 - fy) + bot * fy);
                if (rounded < 0) rounded = 0;
                if (rounded > 255) rounded = 255;
                dst[out + c] = static_cast<uint8_t>(rounded);
            }
        }
    }
    return dst;
}

static bool test_simd(void) {
    win_encoder_bench_set_baseline(false);
    bool ok = true;
    bool simd = win_color_sse41_available();
    printf("simd: SSE4.1 %s\n", simd ? "available" : "unavailable (scalar path only)");
    for (size_t s = 0; s < sizeof(TEST_SIZES) / sizeof(TEST_SIZES[0]); s++) {
        uint32_t w = TEST_SIZES[s][0];
        uint32_t h = TEST_SIZES[s][1];
        std::vector<uint8_t> pixels;
        fill_random_bgra(pixels, static_cast<size_t>(w) * h * 4, static_cast<uint32_t>(s + 1));
        std::vector<uint8_t> scalar_out, simd_out;
        win_bgra_to_nv12_crop_scalar(pixels.data(), static_cast<size_t>(w) * 4, 0, 0, w, h, scalar_out);
        win_bgra_to_nv12(pixels.data(), static_cast<size_t>(w) * 4, w, h, simd_out);
        if (scalar_out != simd_out) {
            printf("  nv12 %ux%u: expected byte-identical scalar/SIMD, got difference\n", w, h);
            ok = false;
        }
        if (w >= 5 && h >= 5) {
            uint32_t cx = w / 5, cy = h / 7;
            uint32_t cw = (w - cx) & ~1u;
            uint32_t ch = (h - cy) & ~1u;
            if (cw >= 2 && ch >= 2) {
                std::vector<uint8_t> scalar_crop, simd_crop;
                win_bgra_to_nv12_crop_scalar(pixels.data(), static_cast<size_t>(w) * 4, cx, cy, cw, ch, scalar_crop);
                win_bgra_region_to_nv12(pixels.data(), static_cast<size_t>(w) * 4, cx, cy, cw, ch, simd_crop);
                if (scalar_crop != simd_crop) {
                    printf("  nv12 crop %ux%u at %u,%u: expected byte-identical scalar/SIMD, got difference\n", w, h,
                           cx, cy);
                    ok = false;
                }
            }
        }
        // Resize checks: scalar fixed-point vs SIMD fixed-point byte-identical, and fixed-point
        // against the old double result within 1.
        uint32_t dw = (w * 2) / 3;
        uint32_t dh = (h * 3) / 4;
        if (dw < 1) dw = 1;
        if (dh < 1) dh = 1;
        std::vector<uint8_t> fixed_scalar, fixed_simd;
        win_resize_bgra_scalar(pixels.data(), static_cast<size_t>(w) * 4, w, h, dw, dh, fixed_scalar);
        win_resize_bgra(pixels.data(), static_cast<size_t>(w) * 4, w, h, dw, dh, fixed_simd);
        if (fixed_scalar != fixed_simd) {
            printf("  resize %ux%u -> %ux%u: expected byte-identical scalar/SIMD, got difference\n", w, h, dw, dh);
            ok = false;
        }
        for (int force_scalar = 0; force_scalar < 2; force_scalar++) {
            win_color_bench_force_scalar = force_scalar != 0;
            std::vector<uint8_t> resized, expected, direct;
            win_resize_bgra(pixels.data(), static_cast<size_t>(w) * 4, w, h, dw, dh, resized);
            win_bgra_to_nv12(resized.data(), static_cast<size_t>(dw) * 4, dw, dh, expected);
            win_resize_bgra_region_to_nv12(pixels.data(), static_cast<size_t>(w) * 4, w, h, 0, 0, w, h, dw, dh,
                                           direct);
            if (expected != direct) {
                printf("  resize region %ux%u -> %ux%u%s: expected same NV12 as resize and convert\n", w, h, dw,
                       dh, force_scalar ? " scalar" : "");
                ok = false;
            }
            if (w >= 5 && h >= 5) {
                uint32_t cx = w / 5, cy = h / 7;
                uint32_t cw = (w - cx) & ~1u;
                uint32_t ch = (h - cy) & ~1u;
                if (cw >= 2 && ch >= 2) {
                    uint32_t rdw = (cw * 5) / 4, rdh = (ch * 3) / 2;
                    if (rdw == cw) rdw++;
                    if (rdh == ch) rdh++;
                    if (rdh < 2) rdh = 2;
                    std::vector<uint8_t> cropped(static_cast<size_t>(cw) * ch * 4);
                    for (uint32_t row = 0; row < ch; row++) {
                        std::memcpy(cropped.data() + static_cast<size_t>(row) * cw * 4,
                                    pixels.data() + (static_cast<size_t>(cy) + row) * w * 4 + static_cast<size_t>(cx) * 4,
                                    static_cast<size_t>(cw) * 4);
                    }
                    std::vector<uint8_t> crop_resized, crop_expected, crop_direct;
                    win_resize_bgra(cropped.data(), static_cast<size_t>(cw) * 4, cw, ch, rdw, rdh, crop_resized);
                    win_bgra_to_nv12(crop_resized.data(), static_cast<size_t>(rdw) * 4, rdw, rdh, crop_expected);
                    win_resize_bgra_region_to_nv12(pixels.data(), static_cast<size_t>(w) * 4, w, h, cx, cy, cw, ch, rdw,
                                                   rdh, crop_direct);
                    if (crop_expected != crop_direct) {
                        printf("  resize region crop %ux%u at %u,%u -> %ux%u%s: expected same NV12\n", cw, ch, cx,
                               cy, rdw, rdh, force_scalar ? " scalar" : "");
                        ok = false;
                    }
                }
            }
        }
        win_color_bench_force_scalar = false;
        std::vector<uint8_t> reference = resize_double_reference(pixels.data(), static_cast<size_t>(w) * 4, w, h, dw, dh);
        if (reference.size() != fixed_scalar.size()) {
            printf("  resize %ux%u -> %ux%u: expected %zu bytes, got %zu\n", w, h, dw, dh, reference.size(),
                   fixed_scalar.size());
            ok = false;
        } else {
            int max_diff = 0;
            for (size_t i = 0; i < reference.size(); i++) {
                int diff = static_cast<int>(fixed_scalar[i]) - static_cast<int>(reference[i]);
                if (diff < 0) diff = -diff;
                if (diff > max_diff) max_diff = diff;
            }
            if (max_diff > 1) {
                printf("  resize %ux%u -> %ux%u: expected fixed-point within 1 of double, got max diff %d\n", w, h, dw,
                       dh, max_diff);
                ok = false;
            }
        }
    }
    return check("simd_byte_identical", ok);
}

// ---- Software encode table (before/after) ----------------------------------------------------

struct TableRow {
    std::string mode;
    uint32_t width = 0;
    uint32_t height = 0;
    double conv_p50 = 0.0, conv_p95 = 0.0;
    double enc_p50 = 0.0, enc_p95 = 0.0;
    double copy_p50 = 0.0, copy_p95 = 0.0;
    double total_p50 = 0.0, total_p95 = 0.0;
};

static bool bench_software_mode(const char *mode, uint32_t width, uint32_t height,
                                const std::vector<std::unique_ptr<WinFrame>> &frames, bool baseline,
                                TableRow &row) {
    win_encoder_bench_set_baseline(baseline);
    StEncoderConfig config{};
    config.id = 1;
    config.width = width;
    config.height = height;
    config.fps = 60;
    config.bitrate = 8000000;
    config.high_bitrate = 32000000;
    config.max_qp = 40;
    config.software = 1;
    std::string error;
    std::unique_ptr<H264Encoder> encoder(create_mf_encoder(config, false, nullptr, error));
    if (!encoder) {
        win_encoder_bench_set_baseline(false);
        printf("  %s %ux%u: expected software encoder, got failure: %s\n", mode, width, height, error.c_str());
        return false;
    }
    std::vector<double> conv, enc, copies, total;
    const uint32_t frame_count = 20;
    for (uint32_t i = 0; i < frame_count; i++) {
        EncodeRequest req;
        req.frame = frames[i % frames.size()].get();
        req.out_width = width;
        req.out_height = height;
        req.pts_us = 1000000ull + static_cast<uint64_t>(i) * 16667ull;
        EncodeOutcome outcome;
        if (!encoder->encode(req, outcome, error)) {
            printf("  %s %ux%u frame %u: expected encode, got failure: %s\n", mode, width, height, i, error.c_str());
            win_encoder_bench_set_baseline(false);
            return false;
        }
        if (!outcome.has_sample) {
            printf("  %s %ux%u frame %u: expected SAMPLE, got dropped\n", mode, width, height, i);
            win_encoder_bench_set_baseline(false);
            return false;
        }
        if (outcome.sample.bytes) st_bytes_free(outcome.sample.bytes);
        conv.push_back(static_cast<double>(outcome.convert_us) / 1000.0);
        enc.push_back(static_cast<double>(outcome.process_input_us + outcome.process_output_us) / 1000.0);
        copies.push_back(static_cast<double>(outcome.copy_us) / 1000.0);
        total.push_back(static_cast<double>(outcome.total_us) / 1000.0);
    }
    encoder.reset();
    win_encoder_bench_set_baseline(false);
    row.mode = mode;
    row.width = width;
    row.height = height;
    row.conv_p50 = percentile_ms(conv, 0.50);
    row.conv_p95 = percentile_ms(conv, 0.95);
    row.enc_p50 = percentile_ms(enc, 0.50);
    row.enc_p95 = percentile_ms(enc, 0.95);
    row.copy_p50 = percentile_ms(copies, 0.50);
    row.copy_p95 = percentile_ms(copies, 0.95);
    row.total_p50 = percentile_ms(total, 0.50);
    row.total_p95 = percentile_ms(total, 0.95);
    return true;
}

static bool print_software_table(void) {
    const uint32_t sizes[][2] = {{640, 400}, {1280, 800}, {2400, 1600}};
    std::vector<TableRow> rows;
    bool ok = true;
    for (size_t s = 0; s < sizeof(sizes) / sizeof(sizes[0]); s++) {
        uint32_t w = sizes[s][0];
        uint32_t h = sizes[s][1];
        std::vector<std::unique_ptr<WinFrame>> frames;
        for (uint32_t i = 0; i < 4; i++) {
            std::unique_ptr<WinFrame> frame(new (std::nothrow) WinFrame());
            if (!frame) {
                printf("  %ux%u: out of memory making frame %u\n", w, h, i);
                return false;
            }
            frame->width = w;
            frame->height = h;
            fill_bench_frame(frame->pixels, w, h, i);
            frames.push_back(std::move(frame));
        }
        TableRow before, after;
        if (!bench_software_mode("before", w, h, frames, true, before)) ok = false;
        if (!bench_software_mode("after", w, h, frames, false, after)) ok = false;
        rows.push_back(before);
        rows.push_back(after);
    }
    printf("software encode timings (ms), software, GitHub runner:\n");
    printf("%-8s %-10s | conversion p50/p95 | encode p50/p95 | copies p50/p95 | total p50/p95\n", "mode", "size");
    for (size_t i = 0; i < rows.size(); i++) {
        const TableRow &r = rows[i];
        printf("%-8s %4ux%-5u | %6.2f / %6.2f     | %6.2f / %6.2f | %6.2f / %6.2f | %6.2f / %6.2f\n",
               r.mode.c_str(), r.width, r.height, r.conv_p50, r.conv_p95, r.enc_p50, r.enc_p95, r.copy_p50,
               r.copy_p95, r.total_p50, r.total_p95);
    }
    return ok;
}

// ---- bench-encode mode -----------------------------------------------------------------------

struct BenchTimes {
    std::vector<double> frames;
    std::vector<double> keyframes;
    bool ok = true;
    std::string error;
};

static void encode_bench_sequence(H264Encoder *encoder, WinFrame *const *frames, uint32_t frame_count,
                                  uint32_t out_w, uint32_t out_h, int tile_index, BenchTimes &times) {
    const uint32_t iterations = 40;
    for (uint32_t i = 0; i < iterations; i++) {
        EncodeRequest req;
        req.frame = frames[i % frame_count];
        req.out_width = out_w;
        req.out_height = out_h;
        if (tile_index >= 0) {
            req.has_crop = true;
            req.crop_x = static_cast<uint32_t>(tile_index % 2) * 1200u;
            req.crop_y = static_cast<uint32_t>(tile_index / 2) * 800u;
            req.crop_w = 1200;
            req.crop_h = 800;
        }
        req.pts_us = 1000000ull + static_cast<uint64_t>(i) * 16667ull;
        req.force_keyframe = (i % 8) == 0;
        EncodeOutcome outcome;
        uint64_t start = st_now_us();
        bool encoded = encoder->encode(req, outcome, times.error);
        double ms = static_cast<double>(st_now_us() - start) / 1000.0;
        if (!encoded) {
            times.ok = false;
            return;
        }
        if (!outcome.has_sample) {
            times.ok = false;
            times.error = "encode dropped a frame";
            return;
        }
        if (outcome.sample.bytes) st_bytes_free(outcome.sample.bytes);
        if (req.force_keyframe) {
            times.keyframes.push_back(ms);
        } else {
            times.frames.push_back(ms);
        }
    }
}

static void print_bench_line(const char *backend, const char *shape, const BenchTimes &times) {
    if (!times.ok) {
        printf("%-28s %-22s FAILED: %s\n", backend, shape, times.error.c_str());
        return;
    }
    printf("%-28s %-22s frames p50=%.2f p95=%.2f ms (n=%zu) | keyframes p50=%.2f p95=%.2f ms (n=%zu)\n", backend,
           shape, percentile_ms(times.frames, 0.50), percentile_ms(times.frames, 0.95), times.frames.size(),
           percentile_ms(times.keyframes, 0.50), percentile_ms(times.keyframes, 0.95), times.keyframes.size());
}

static bool make_bench_gpu_frame(ComPtr<ID3D11Device> device, ComPtr<ID3D11DeviceContext> context, uint32_t width,
                                 uint32_t height, uint32_t seed, std::unique_ptr<WinFrame> &out) {
    std::vector<uint8_t> pixels;
    fill_bench_frame(pixels, width, height, seed);
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = width;
    desc.Height = height;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.SampleDesc.Quality = 0;
    desc.Usage = D3D11_USAGE_DEFAULT;
    desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
    desc.CPUAccessFlags = 0;
    desc.MiscFlags = D3D11_RESOURCE_MISC_SHARED;
    ComPtr<ID3D11Texture2D> texture;
    HRESULT hr = device->CreateTexture2D(&desc, nullptr, texture.GetAddressOf());
    if (FAILED(hr) || !texture) {
        win_log("[bench-encode] CreateTexture2D failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    ComPtr<IDXGIResource> resource;
    hr = texture.As(&resource);
    if (FAILED(hr) || !resource) {
        win_log("[bench-encode] QI IDXGIResource failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    HANDLE shared = nullptr;
    hr = resource->GetSharedHandle(&shared);
    if (FAILED(hr) || !shared) {
        win_log("[bench-encode] GetSharedHandle failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    context->UpdateSubresource(texture.Get(), 0, nullptr, pixels.data(), width * 4, 0);
    D3D11_QUERY_DESC query_desc{};
    query_desc.Query = D3D11_QUERY_EVENT;
    query_desc.MiscFlags = 0;
    ComPtr<ID3D11Query> query;
    if (SUCCEEDED(device->CreateQuery(&query_desc, query.GetAddressOf())) && query) {
        context->End(query.Get());
        context->Flush();
        uint64_t deadline = st_now_us() + 500000;
        for (;;) {
            BOOL done = FALSE;
            HRESULT data_hr = context->GetData(query.Get(), &done, sizeof(done), 0);
            if (FAILED(data_hr) || done != FALSE || st_now_us() > deadline) break;
            Sleep(0);
        }
    }
    std::unique_ptr<WinFrame> frame(new (std::nothrow) WinFrame());
    if (!frame) return false;
    frame->width = width;
    frame->height = height;
    frame->device = device;
    frame->context = context;
    frame->texture = texture;
    frame->shared_handle = shared;
    out = std::move(frame);
    return true;
}

static bool create_bench_gpu_device(ComPtr<ID3D11Device> &device, ComPtr<ID3D11DeviceContext> &context) {
    ComPtr<IDXGIAdapter1> adapter;
    if (!win_display_adapter(adapter) || !adapter) {
        ComPtr<IDXGIFactory1> factory;
        HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
        if (FAILED(hr) || !factory) return false;
        hr = factory->EnumAdapters1(0, adapter.GetAddressOf());
        if (FAILED(hr) || !adapter) return false;
    }
    return win_create_d3d11_device(adapter.Get(), device, context);
}

static int bench_encode(void) {
    const uint32_t full_w = 2400;
    const uint32_t full_h = 1600;
    std::vector<std::unique_ptr<WinFrame>> cpu_frames;
    for (uint32_t i = 0; i < 4; i++) {
        std::unique_ptr<WinFrame> frame(new (std::nothrow) WinFrame());
        if (!frame) {
            printf("bench-encode: out of memory making CPU frames\n");
            return 1;
        }
        frame->width = full_w;
        frame->height = full_h;
        fill_bench_frame(frame->pixels, full_w, full_h, i);
        cpu_frames.push_back(std::move(frame));
    }
    ComPtr<ID3D11Device> gpu_device;
    ComPtr<ID3D11DeviceContext> gpu_context;
    bool have_gpu_device = create_bench_gpu_device(gpu_device, gpu_context);
    std::vector<std::unique_ptr<WinFrame>> gpu_frames;
    if (have_gpu_device) {
        for (uint32_t i = 0; i < 2; i++) {
            std::unique_ptr<WinFrame> frame;
            if (make_bench_gpu_frame(gpu_device, gpu_context, full_w, full_h, i, frame)) {
                gpu_frames.push_back(std::move(frame));
            }
        }
    }
    const std::vector<std::unique_ptr<WinFrame>> *hw_frames =
        gpu_frames.empty() ? &cpu_frames : &gpu_frames;
    printf("bench-encode: GPU frames %s\n", gpu_frames.empty() ? "unavailable (CPU input)" : "ready");
    struct BackendDef {
        const char *name;
        int kind;  // 0 NVENC, 1 hardware MF, 2 software MF
    };
    const BackendDef backends[] = {
        {"NVENC", 0},
        {"hardware MFT", 1},
        {"software MFT", 2},
    };
    for (size_t b = 0; b < sizeof(backends) / sizeof(backends[0]); b++) {
        StEncoderConfig tile_cfg{};
        tile_cfg.id = static_cast<uint32_t>(b);
        tile_cfg.width = 1200;
        tile_cfg.height = 800;
        tile_cfg.fps = 60;
        tile_cfg.bitrate = 12500000;
        tile_cfg.high_bitrate = 50000000;
        tile_cfg.max_qp = 40;
        tile_cfg.software = 0;
        StEncoderConfig scaled_cfg = tile_cfg;
        scaled_cfg.bitrate = 50000000;
        scaled_cfg.high_bitrate = 200000000;
        const std::vector<std::unique_ptr<WinFrame>> &frames = backends[b].kind == 2 ? cpu_frames : *hw_frames;
        std::vector<WinFrame *> raw_frames;
        for (size_t i = 0; i < frames.size(); i++) raw_frames.push_back(frames[i].get());
        auto create = [&](const StEncoderConfig &cfg, std::string &error) -> H264Encoder * {
            if (backends[b].kind == 0) return create_nvenc_encoder(cfg, gpu_device.Get(), error);
            if (backends[b].kind == 1) return create_mf_encoder(cfg, true, gpu_device.Get(), error);
            return create_mf_encoder(cfg, false, nullptr, error);
        };
        std::vector<std::unique_ptr<H264Encoder>> tile_encoders;
        std::string error;
        bool tiles_ok = true;
        for (int t = 0; t < 4; t++) {
            std::unique_ptr<H264Encoder> enc(create(tile_cfg, error));
            if (!enc) {
                tiles_ok = false;
                break;
            }
            tile_encoders.push_back(std::move(enc));
        }
        if (!tiles_ok) {
            printf("%-28s %-22s skipped: %s\n", backends[b].name, "4x1200x800 tiles", error.c_str());
        } else {
            BenchTimes tiles[4];
            std::vector<std::thread> threads;
            for (int t = 0; t < 4; t++) {
                threads.emplace_back([&, t]() {
                    encode_bench_sequence(tile_encoders[static_cast<size_t>(t)].get(), raw_frames.data(),
                                          static_cast<uint32_t>(raw_frames.size()), 1200, 800, t, tiles[t]);
                });
            }
            for (size_t t = 0; t < threads.size(); t++) threads[t].join();
            BenchTimes merged;
            for (int t = 0; t < 4; t++) {
                if (!tiles[t].ok) {
                    merged.ok = false;
                    merged.error = tiles[t].error;
                }
                merged.frames.insert(merged.frames.end(), tiles[t].frames.begin(), tiles[t].frames.end());
                merged.keyframes.insert(merged.keyframes.end(), tiles[t].keyframes.begin(), tiles[t].keyframes.end());
            }
            print_bench_line(backends[b].name, "4x1200x800 tiles", merged);
        }
        {
            std::unique_ptr<H264Encoder> scaled_enc(create(scaled_cfg, error));
            if (!scaled_enc) {
                printf("%-28s %-22s skipped: %s\n", backends[b].name, "1x1200x800 scaled", error.c_str());
            } else {
                BenchTimes times;
                encode_bench_sequence(scaled_enc.get(), raw_frames.data(), static_cast<uint32_t>(raw_frames.size()),
                                      1200, 800, -1, times);
                print_bench_line(backends[b].name, "1x1200x800 scaled", times);
            }
        }
    }
    return 0;
}

}  // namespace

bool exercise_encoder_perf(void) {
    bool ok = true;
    ok = test_simd() && ok;
    ok = print_software_table() && ok;
    printf("%s\n", ok ? "encoder perf tests ok" : "encoder perf tests FAIL");
    return ok;
}

int encoder_bench_main(void) { return bench_encode(); }
