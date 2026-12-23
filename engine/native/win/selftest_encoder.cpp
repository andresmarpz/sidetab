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

}  // namespace

bool exercise_encoder_perf(void) {
    bool ok = true;
    ok = test_simd() && ok;
    printf("%s\n", ok ? "encoder simd tests ok" : "encoder simd tests FAIL");
    return ok;
}
