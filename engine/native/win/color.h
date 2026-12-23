// Shared BGRA helpers: size checks, bilinear resize and BT.709 studio-range NV12 conversion.
#pragma once
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <vector>

extern bool win_color_bench_force_scalar;

#if defined(_M_X64) || defined(_M_IX86) || defined(__x86_64__) || defined(__i386__)
#define WIN_COLOR_X86 1
#include <intrin.h>
#include <smmintrin.h>
#endif

static inline bool win_bgra_size(uint32_t width, uint32_t height, size_t &bytes) {
    if (width == 0 || height == 0) return false;
    size_t w = static_cast<size_t>(width);
    size_t h = static_cast<size_t>(height);
    if (w > SIZE_MAX / h) return false;
    size_t pixels = w * h;
    if (pixels > SIZE_MAX / 4) return false;
    bytes = pixels * 4;
    return true;
}

static inline int win_color_clamp(int value, int low, int high) {
    if (value < low) return low;
    if (value > high) return high;
    return value;
}

static inline bool win_color_sse41_available() {
#if defined(WIN_COLOR_X86) && (defined(__clang__) || defined(__GNUC__) || defined(_MSC_VER))
    static const bool available = []() {
        int info[4] = {0, 0, 0, 0};
        __cpuidex(info, 1, 0);
        return (info[2] & (1 << 19)) != 0;
    }();
    return available;
#else
    return false;
#endif
}

// The only NV12 conversion loop: scalar reference and SSE4.1 variant share the same formulas
// and differ only in how rows are processed. Output is byte-identical (tested in self-test).
static inline void win_bgra_to_nv12_crop_scalar(const uint8_t *bgra, size_t stride, uint32_t x, uint32_t y,
                                                uint32_t width, uint32_t height, std::vector<uint8_t> &dst) {
    size_t w = width;
    size_t h = height;
    if (w == 0 || h == 0) {
        dst.clear();
        return;
    }
    size_t ox = x;
    size_t oy = y;
    size_t y_len = w * h;
    size_t uv_len = w * (h / 2);
    dst.resize(y_len + uv_len, 0);
    uint8_t *y_plane = dst.data();
    uint8_t *uv_plane = dst.data() + y_len;

    // BT.709 studio-range fixed-point coefficients (>> 8):
    // Y  = (( 47*R + 157*G +  16*B + 128) >> 8) + 16
    // Cb = ((-26*R -  87*G + 112*B + 128) >> 8) + 128
    // Cr = ((112*R - 102*G -  10*B + 128) >> 8) + 128
    for (size_t row = 0; row + 1 < h; row += 2) {
        const uint8_t *row0 = bgra + (oy + row) * stride + ox * 4;
        const uint8_t *row1 = bgra + (oy + row + 1) * stride + ox * 4;
        uint8_t *y0_out = y_plane + row * w;
        uint8_t *y1_out = y0_out + w;
        uint8_t *uv_out = uv_plane + (row / 2) * w;
        for (size_t col = 0; col + 1 < w; col += 2) {
            size_t i0 = col * 4;
            size_t i1 = i0 + 4;
            int b00 = row0[i0], g00 = row0[i0 + 1], r00 = row0[i0 + 2];
            int b01 = row0[i1], g01 = row0[i1 + 1], r01 = row0[i1 + 2];
            int b10 = row1[i0], g10 = row1[i0 + 1], r10 = row1[i0 + 2];
            int b11 = row1[i1], g11 = row1[i1 + 1], r11 = row1[i1 + 2];

            y0_out[col] = static_cast<uint8_t>(
                win_color_clamp(((47 * r00 + 157 * g00 + 16 * b00 + 128) >> 8) + 16, 16, 235));
            y0_out[col + 1] = static_cast<uint8_t>(
                win_color_clamp(((47 * r01 + 157 * g01 + 16 * b01 + 128) >> 8) + 16, 16, 235));
            y1_out[col] = static_cast<uint8_t>(
                win_color_clamp(((47 * r10 + 157 * g10 + 16 * b10 + 128) >> 8) + 16, 16, 235));
            y1_out[col + 1] = static_cast<uint8_t>(
                win_color_clamp(((47 * r11 + 157 * g11 + 16 * b11 + 128) >> 8) + 16, 16, 235));

            int r_avg = (r00 + r01 + r10 + r11 + 2) >> 2;
            int g_avg = (g00 + g01 + g10 + g11 + 2) >> 2;
            int b_avg = (b00 + b01 + b10 + b11 + 2) >> 2;
            int u = win_color_clamp(((-26 * r_avg - 87 * g_avg + 112 * b_avg + 128) >> 8) + 128, 16, 240);
            int v = win_color_clamp(((112 * r_avg - 102 * g_avg - 10 * b_avg + 128) >> 8) + 128, 16, 240);
            uv_out[col] = static_cast<uint8_t>(u);
            uv_out[col + 1] = static_cast<uint8_t>(v);
        }
    }
}

#if defined(WIN_COLOR_X86) && (defined(__clang__) || defined(__GNUC__))
__attribute__((target("sse4.1,ssse3")))
static void win_bgra_to_nv12_crop_sse41(const uint8_t *bgra, size_t stride, uint32_t x, uint32_t y,
                                        uint32_t width, uint32_t height, std::vector<uint8_t> &dst) {
    size_t w = width;
    size_t h = height;
    if (w == 0 || h == 0) {
        dst.clear();
        return;
    }
    size_t ox = x;
    size_t oy = y;
    size_t y_len = w * h;
    size_t uv_len = w * (h / 2);
    dst.resize(y_len + uv_len, 0);
    uint8_t *y_plane = dst.data();
    uint8_t *uv_plane = dst.data() + y_len;
    const __m128i zero = _mm_setzero_si128();
    const __m128i mask_b = _mm_setr_epi8(0, 4, 8, 12, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1);
    const __m128i mask_g = _mm_setr_epi8(1, 5, 9, 13, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1);
    const __m128i mask_r = _mm_setr_epi8(2, 6, 10, 14, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1);
    const __m128i c16 = _mm_set1_epi32(16);
    const __m128i c128 = _mm_set1_epi32(128);
    const __m128i c47 = _mm_set1_epi32(47);
    const __m128i c157 = _mm_set1_epi32(157);
    const __m128i c16w = _mm_set1_epi32(16);
    const __m128i cneg26 = _mm_set1_epi32(-26);
    const __m128i cneg87 = _mm_set1_epi32(-87);
    const __m128i c112 = _mm_set1_epi32(112);
    const __m128i cneg102 = _mm_set1_epi32(-102);
    const __m128i cneg10 = _mm_set1_epi32(-10);
    const __m128i c240 = _mm_set1_epi32(240);
    for (size_t row = 0; row + 1 < h; row += 2) {
        const uint8_t *row0 = bgra + (oy + row) * stride + ox * 4;
        const uint8_t *row1 = bgra + (oy + row + 1) * stride + ox * 4;
        uint8_t *y0_out = y_plane + row * w;
        uint8_t *y1_out = y0_out + w;
        uint8_t *uv_out = uv_plane + (row / 2) * w;
        size_t col = 0;
        for (; col + 3 < w; col += 4) {
            __m128i v0 = _mm_loadu_si128(reinterpret_cast<const __m128i *>(row0 + col * 4));
            __m128i v1 = _mm_loadu_si128(reinterpret_cast<const __m128i *>(row1 + col * 4));
            __m128i b0 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v0, mask_b));
            __m128i g0 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v0, mask_g));
            __m128i r0 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v0, mask_r));
            __m128i b1 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v1, mask_b));
            __m128i g1 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v1, mask_g));
            __m128i r1 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v1, mask_r));
            __m128i y0sum = _mm_add_epi32(
                _mm_add_epi32(_mm_mullo_epi32(r0, c47), _mm_mullo_epi32(g0, c157)),
                _mm_add_epi32(_mm_mullo_epi32(b0, c16w), c128));
            __m128i y1sum = _mm_add_epi32(
                _mm_add_epi32(_mm_mullo_epi32(r1, c47), _mm_mullo_epi32(g1, c157)),
                _mm_add_epi32(_mm_mullo_epi32(b1, c16w), c128));
            __m128i y0 = _mm_add_epi32(_mm_srai_epi32(y0sum, 8), c16);
            __m128i y1 = _mm_add_epi32(_mm_srai_epi32(y1sum, 8), c16);
            __m128i y0_16 = _mm_packus_epi32(y0, zero);
            __m128i y1_16 = _mm_packus_epi32(y1, zero);
            __m128i y0_8 = _mm_packus_epi16(y0_16, zero);
            __m128i y1_8 = _mm_packus_epi16(y1_16, zero);
            uint32_t y0bits = static_cast<uint32_t>(_mm_cvtsi128_si32(y0_8));
            uint32_t y1bits = static_cast<uint32_t>(_mm_cvtsi128_si32(y1_8));
            std::memcpy(y0_out + col, &y0bits, 4);
            std::memcpy(y1_out + col, &y1bits, 4);

            __m128i sr = _mm_add_epi32(r0, r1);
            __m128i sg = _mm_add_epi32(g0, g1);
            __m128i sb = _mm_add_epi32(b0, b1);
            __m128i pr = _mm_add_epi32(sr, _mm_shuffle_epi32(sr, _MM_SHUFFLE(2, 3, 0, 1)));
            __m128i pg = _mm_add_epi32(sg, _mm_shuffle_epi32(sg, _MM_SHUFFLE(2, 3, 0, 1)));
            __m128i pb = _mm_add_epi32(sb, _mm_shuffle_epi32(sb, _MM_SHUFFLE(2, 3, 0, 1)));
            __m128i two = _mm_set1_epi32(2);
            pr = _mm_srai_epi32(_mm_add_epi32(pr, two), 2);
            pg = _mm_srai_epi32(_mm_add_epi32(pg, two), 2);
            pb = _mm_srai_epi32(_mm_add_epi32(pb, two), 2);
            __m128i u = _mm_add_epi32(
                _mm_srai_epi32(_mm_add_epi32(
                    _mm_add_epi32(_mm_mullo_epi32(pr, cneg26), _mm_mullo_epi32(pg, cneg87)),
                    _mm_add_epi32(_mm_mullo_epi32(pb, c112), c128)), 8), c128);
            __m128i v = _mm_add_epi32(
                _mm_srai_epi32(_mm_add_epi32(
                    _mm_add_epi32(_mm_mullo_epi32(pr, c112), _mm_mullo_epi32(pg, cneg102)),
                    _mm_add_epi32(_mm_mullo_epi32(pb, cneg10), c128)), 8), c128);
            u = _mm_min_epi32(_mm_max_epi32(u, c16), c240);
            v = _mm_min_epi32(_mm_max_epi32(v, c16), c240);
            uint32_t out_u0 = static_cast<uint32_t>(_mm_cvtsi128_si32(u));
            uint32_t out_v0 = static_cast<uint32_t>(_mm_cvtsi128_si32(v));
            uint32_t out_u1 = static_cast<uint32_t>(_mm_extract_epi32(u, 2));
            uint32_t out_v1 = static_cast<uint32_t>(_mm_extract_epi32(v, 2));
            uv_out[col] = static_cast<uint8_t>(out_u0);
            uv_out[col + 1] = static_cast<uint8_t>(out_v0);
            uv_out[col + 2] = static_cast<uint8_t>(out_u1);
            uv_out[col + 3] = static_cast<uint8_t>(out_v1);
        }
        for (; col + 1 < w; col += 2) {
            size_t i0 = col * 4;
            size_t i1 = i0 + 4;
            int b00 = row0[i0], g00 = row0[i0 + 1], r00 = row0[i0 + 2];
            int b01 = row0[i1], g01 = row0[i1 + 1], r01 = row0[i1 + 2];
            int b10 = row1[i0], g10 = row1[i0 + 1], r10 = row1[i0 + 2];
            int b11 = row1[i1], g11 = row1[i1 + 1], r11 = row1[i1 + 2];
            y0_out[col] = static_cast<uint8_t>(
                win_color_clamp(((47 * r00 + 157 * g00 + 16 * b00 + 128) >> 8) + 16, 16, 235));
            y0_out[col + 1] = static_cast<uint8_t>(
                win_color_clamp(((47 * r01 + 157 * g01 + 16 * b01 + 128) >> 8) + 16, 16, 235));
            y1_out[col] = static_cast<uint8_t>(
                win_color_clamp(((47 * r10 + 157 * g10 + 16 * b10 + 128) >> 8) + 16, 16, 235));
            y1_out[col + 1] = static_cast<uint8_t>(
                win_color_clamp(((47 * r11 + 157 * g11 + 16 * b11 + 128) >> 8) + 16, 16, 235));
            int r_avg = (r00 + r01 + r10 + r11 + 2) >> 2;
            int g_avg = (g00 + g01 + g10 + g11 + 2) >> 2;
            int b_avg = (b00 + b01 + b10 + b11 + 2) >> 2;
            int u = win_color_clamp(((-26 * r_avg - 87 * g_avg + 112 * b_avg + 128) >> 8) + 128, 16, 240);
            int v = win_color_clamp(((112 * r_avg - 102 * g_avg - 10 * b_avg + 128) >> 8) + 128, 16, 240);
            uv_out[col] = static_cast<uint8_t>(u);
            uv_out[col + 1] = static_cast<uint8_t>(v);
        }
    }
}
#endif

static inline void win_bgra_to_nv12_crop(const uint8_t *bgra, size_t stride, uint32_t x, uint32_t y, uint32_t width,
                                         uint32_t height, std::vector<uint8_t> &dst, bool allow_simd) {
#if defined(WIN_COLOR_X86) && (defined(__clang__) || defined(__GNUC__))
    if (allow_simd && !win_color_bench_force_scalar && win_color_sse41_available()) {
        win_bgra_to_nv12_crop_sse41(bgra, stride, x, y, width, height, dst);
        return;
    }
#else
    (void)allow_simd;
#endif
    win_bgra_to_nv12_crop_scalar(bgra, stride, x, y, width, height, dst);
}

static inline void win_bgra_to_nv12(const uint8_t *bgra, size_t stride, uint32_t width, uint32_t height,
                                    std::vector<uint8_t> &dst) {
    win_bgra_to_nv12_crop(bgra, stride, 0, 0, width, height, dst, true);
}

static inline void win_bgra_region_to_nv12(const uint8_t *bgra, size_t stride, uint32_t x, uint32_t y,
                                           uint32_t tile_w, uint32_t tile_h, std::vector<uint8_t> &dst) {
    win_bgra_to_nv12_crop(bgra, stride, x, y, tile_w, tile_h, dst, true);
}

static inline void win_resize_bgra_weights(size_t index, size_t dst_size, size_t src_size, size_t &i0, size_t &i1,
                                           uint32_t &frac) {
    double s = (static_cast<double>(index) + 0.5) * static_cast<double>(src_size) /
                   static_cast<double>(dst_size) -
               0.5;
    if (s < 0.0) s = 0.0;
    double max_s = static_cast<double>(src_size > 0 ? src_size - 1 : 0);
    if (s > max_s) s = max_s;
    i0 = static_cast<size_t>(std::floor(s));
    i1 = i0 + 1 < src_size ? i0 + 1 : src_size - 1;
    double f = s - static_cast<double>(i0);
    long q = std::lround(f * 4096.0);
    if (q < 0) q = 0;
    if (q > 4096) q = 4096;
    frac = static_cast<uint32_t>(q);
}

static inline void win_resize_bgra_scalar(const uint8_t *src, size_t src_stride, uint32_t src_w, uint32_t src_h,
                                          uint32_t dst_w, uint32_t dst_h, std::vector<uint8_t> &dst) {
    if (src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0 || !src ||
        src_stride < static_cast<size_t>(src_w) * 4) {
        dst.clear();
        return;
    }
    size_t dw = dst_w;
    size_t dh = dst_h;
    if (src_w == dst_w && src_h == dst_h && src_stride == static_cast<size_t>(src_w) * 4) {
        dst.assign(src, src + static_cast<size_t>(src_w) * src_h * 4);
        return;
    }
    size_t dst_size = 0;
    if (!win_bgra_size(dst_w, dst_h, dst_size)) {
        dst.clear();
        return;
    }
    dst.assign(dst_size, 0);
    size_t sw = src_w;
    size_t sh = src_h;
    std::vector<size_t> x0(dw), x1(dw);
    std::vector<uint32_t> fx(dw);
    for (size_t x = 0; x < dw; x++) win_resize_bgra_weights(x, dw, sw, x0[x], x1[x], fx[x]);
    for (size_t y = 0; y < dh; y++) {
        size_t y0 = 0, y1 = 0;
        uint32_t fy = 0;
        win_resize_bgra_weights(y, dh, sh, y0, y1, fy);
        uint32_t wy0 = 4096u - fy;
        uint32_t wy1 = fy;
        const uint8_t *row0 = src + y0 * src_stride;
        const uint8_t *row1 = src + y1 * src_stride;
        for (size_t x = 0; x < dw; x++) {
            uint32_t wx0 = 4096u - fx[x];
            uint32_t wx1 = fx[x];
            size_t i00 = x0[x] * 4;
            size_t i10 = x1[x] * 4;
            size_t out = (y * dw + x) * 4;
            for (size_t c = 0; c < 4; c++) {
                uint32_t h0 = static_cast<uint32_t>(row0[i00 + c]) * wx0 +
                              static_cast<uint32_t>(row0[i10 + c]) * wx1;
                uint32_t h1 = static_cast<uint32_t>(row1[i00 + c]) * wx0 +
                              static_cast<uint32_t>(row1[i10 + c]) * wx1;
                uint32_t value = (h0 * wy0 + h1 * wy1 + (1u << 23)) >> 24;
                dst[out + c] = static_cast<uint8_t>(value);
            }
        }
    }
}

#if defined(WIN_COLOR_X86) && (defined(__clang__) || defined(__GNUC__))
__attribute__((target("sse4.1")))
static void win_resize_bgra_sse41(const uint8_t *src, size_t src_stride, uint32_t src_w, uint32_t src_h,
                                  uint32_t dst_w, uint32_t dst_h, std::vector<uint8_t> &dst) {
    if (src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0 || !src ||
        src_stride < static_cast<size_t>(src_w) * 4) {
        dst.clear();
        return;
    }
    size_t dw = dst_w;
    size_t dh = dst_h;
    if (src_w == dst_w && src_h == dst_h && src_stride == static_cast<size_t>(src_w) * 4) {
        dst.assign(src, src + static_cast<size_t>(src_w) * src_h * 4);
        return;
    }
    size_t dst_size = 0;
    if (!win_bgra_size(dst_w, dst_h, dst_size)) {
        dst.clear();
        return;
    }
    dst.assign(dst_size, 0);
    size_t sw = src_w;
    size_t sh = src_h;
    std::vector<size_t> x0(dw), x1(dw);
    std::vector<uint32_t> fx(dw);
    for (size_t x = 0; x < dw; x++) win_resize_bgra_weights(x, dw, sw, x0[x], x1[x], fx[x]);
    const __m128i rounding = _mm_set1_epi32(1 << 23);
    for (size_t y = 0; y < dh; y++) {
        size_t y0 = 0, y1 = 0;
        uint32_t fy = 0;
        win_resize_bgra_weights(y, dh, sh, y0, y1, fy);
        __m128i wy0 = _mm_set1_epi32(static_cast<int>(4096u - fy));
        __m128i wy1 = _mm_set1_epi32(static_cast<int>(fy));
        const uint8_t *row0 = src + y0 * src_stride;
        const uint8_t *row1 = src + y1 * src_stride;
        for (size_t x = 0; x < dw; x++) {
            uint32_t wx0s = 4096u - fx[x];
            uint32_t wx1s = fx[x];
            __m128i wx0 = _mm_set1_epi32(static_cast<int>(wx0s));
            __m128i wx1 = _mm_set1_epi32(static_cast<int>(wx1s));
            uint32_t p00, p10, p01, p11;
            std::memcpy(&p00, row0 + x0[x] * 4, 4);
            std::memcpy(&p10, row0 + x1[x] * 4, 4);
            std::memcpy(&p01, row1 + x0[x] * 4, 4);
            std::memcpy(&p11, row1 + x1[x] * 4, 4);
            __m128i v00 = _mm_cvtepu8_epi32(_mm_cvtsi32_si128(static_cast<int>(p00)));
            __m128i v10 = _mm_cvtepu8_epi32(_mm_cvtsi32_si128(static_cast<int>(p10)));
            __m128i v01 = _mm_cvtepu8_epi32(_mm_cvtsi32_si128(static_cast<int>(p01)));
            __m128i v11 = _mm_cvtepu8_epi32(_mm_cvtsi32_si128(static_cast<int>(p11)));
            __m128i h0 = _mm_add_epi32(_mm_mullo_epi32(v00, wx0), _mm_mullo_epi32(v10, wx1));
            __m128i h1 = _mm_add_epi32(_mm_mullo_epi32(v01, wx0), _mm_mullo_epi32(v11, wx1));
            __m128i total = _mm_add_epi32(_mm_add_epi32(_mm_mullo_epi32(h0, wy0), _mm_mullo_epi32(h1, wy1)),
                                          rounding);
            __m128i value = _mm_srli_epi32(total, 24);
            __m128i packed = _mm_packus_epi16(_mm_packus_epi32(value, value), _mm_setzero_si128());
            uint32_t out_bits = static_cast<uint32_t>(_mm_cvtsi128_si32(packed));
            std::memcpy(dst.data() + (y * dw + x) * 4, &out_bits, 4);
        }
    }
}
#endif

// Bilinear BGRA resize used on CPU paths when the source size differs from the output. Fixed point
// with 12-bit weights matches the old double result within 1 and the SIMD path is byte-identical.
static inline void win_resize_bgra(const uint8_t *src, size_t src_stride, uint32_t src_w, uint32_t src_h,
                                   uint32_t dst_w, uint32_t dst_h, std::vector<uint8_t> &dst) {
#if defined(WIN_COLOR_X86) && (defined(__clang__) || defined(__GNUC__))
    if (!win_color_bench_force_scalar && win_color_sse41_available()) {
        win_resize_bgra_sse41(src, src_stride, src_w, src_h, dst_w, dst_h, dst);
        return;
    }
#endif
    win_resize_bgra_scalar(src, src_stride, src_w, src_h, dst_w, dst_h, dst);
}
// One resized BGRA row from two source rows at fixed-point bilinear weights. The source rows point
// at the top-left corner of the source region, so cropping needs no copy.
static inline void win_resize_row_scalar(const uint8_t *row0, const uint8_t *row1, const size_t *x0,
                                         const size_t *x1, const uint32_t *fx, size_t dw, uint32_t wy0,
                                         uint32_t wy1, uint8_t *out) {
    for (size_t x = 0; x < dw; x++) {
        uint32_t wx0 = 4096u - fx[x];
        uint32_t wx1 = fx[x];
        size_t i00 = x0[x] * 4;
        size_t i10 = x1[x] * 4;
        size_t o = x * 4;
        for (size_t c = 0; c < 4; c++) {
            uint32_t h0 = static_cast<uint32_t>(row0[i00 + c]) * wx0 +
                          static_cast<uint32_t>(row0[i10 + c]) * wx1;
            uint32_t h1 = static_cast<uint32_t>(row1[i00 + c]) * wx0 +
                          static_cast<uint32_t>(row1[i10 + c]) * wx1;
            uint32_t value = (h0 * wy0 + h1 * wy1 + (1u << 23)) >> 24;
            out[o + c] = static_cast<uint8_t>(value);
        }
    }
}

#if defined(WIN_COLOR_X86) && (defined(__clang__) || defined(__GNUC__))
__attribute__((target("sse4.1")))
static void win_resize_row_sse41(const uint8_t *row0, const uint8_t *row1, const size_t *x0,
                                 const size_t *x1, const uint32_t *fx, size_t dw, uint32_t wy0,
                                 uint32_t wy1, uint8_t *out) {
    const __m128i rounding = _mm_set1_epi32(1 << 23);
    __m128i wy0v = _mm_set1_epi32(static_cast<int>(wy0));
    __m128i wy1v = _mm_set1_epi32(static_cast<int>(wy1));
    for (size_t x = 0; x < dw; x++) {
        __m128i wx0 = _mm_set1_epi32(static_cast<int>(4096u - fx[x]));
        __m128i wx1 = _mm_set1_epi32(static_cast<int>(fx[x]));
        uint32_t p00, p10, p01, p11;
        std::memcpy(&p00, row0 + x0[x] * 4, 4);
        std::memcpy(&p10, row0 + x1[x] * 4, 4);
        std::memcpy(&p01, row1 + x0[x] * 4, 4);
        std::memcpy(&p11, row1 + x1[x] * 4, 4);
        __m128i v00 = _mm_cvtepu8_epi32(_mm_cvtsi32_si128(static_cast<int>(p00)));
        __m128i v10 = _mm_cvtepu8_epi32(_mm_cvtsi32_si128(static_cast<int>(p10)));
        __m128i v01 = _mm_cvtepu8_epi32(_mm_cvtsi32_si128(static_cast<int>(p01)));
        __m128i v11 = _mm_cvtepu8_epi32(_mm_cvtsi32_si128(static_cast<int>(p11)));
        __m128i h0 = _mm_add_epi32(_mm_mullo_epi32(v00, wx0), _mm_mullo_epi32(v10, wx1));
        __m128i h1 = _mm_add_epi32(_mm_mullo_epi32(v01, wx0), _mm_mullo_epi32(v11, wx1));
        __m128i total = _mm_add_epi32(_mm_add_epi32(_mm_mullo_epi32(h0, wy0v), _mm_mullo_epi32(h1, wy1v)),
                                      rounding);
        __m128i value = _mm_srli_epi32(total, 24);
        __m128i packed = _mm_packus_epi16(_mm_packus_epi32(value, value), _mm_setzero_si128());
        uint32_t out_bits = static_cast<uint32_t>(_mm_cvtsi128_si32(packed));
        std::memcpy(out + x * 4, &out_bits, 4);
    }
}
#endif

static inline void win_bgra_pair_to_nv12_scalar(const uint8_t *row0, const uint8_t *row1, size_t w,
                                                uint8_t *y0_out, uint8_t *y1_out, uint8_t *uv_out) {
    for (size_t col = 0; col + 1 < w; col += 2) {
        size_t i0 = col * 4;
        size_t i1 = i0 + 4;
        int b00 = row0[i0], g00 = row0[i0 + 1], r00 = row0[i0 + 2];
        int b01 = row0[i1], g01 = row0[i1 + 1], r01 = row0[i1 + 2];
        int b10 = row1[i0], g10 = row1[i0 + 1], r10 = row1[i0 + 2];
        int b11 = row1[i1], g11 = row1[i1 + 1], r11 = row1[i1 + 2];
        y0_out[col] = static_cast<uint8_t>(
            win_color_clamp(((47 * r00 + 157 * g00 + 16 * b00 + 128) >> 8) + 16, 16, 235));
        y0_out[col + 1] = static_cast<uint8_t>(
            win_color_clamp(((47 * r01 + 157 * g01 + 16 * b01 + 128) >> 8) + 16, 16, 235));
        y1_out[col] = static_cast<uint8_t>(
            win_color_clamp(((47 * r10 + 157 * g10 + 16 * b10 + 128) >> 8) + 16, 16, 235));
        y1_out[col + 1] = static_cast<uint8_t>(
            win_color_clamp(((47 * r11 + 157 * g11 + 16 * b11 + 128) >> 8) + 16, 16, 235));
        int r_avg = (r00 + r01 + r10 + r11 + 2) >> 2;
        int g_avg = (g00 + g01 + g10 + g11 + 2) >> 2;
        int b_avg = (b00 + b01 + b10 + b11 + 2) >> 2;
        int u = win_color_clamp(((-26 * r_avg - 87 * g_avg + 112 * b_avg + 128) >> 8) + 128, 16, 240);
        int v = win_color_clamp(((112 * r_avg - 102 * g_avg - 10 * b_avg + 128) >> 8) + 128, 16, 240);
        uv_out[col] = static_cast<uint8_t>(u);
        uv_out[col + 1] = static_cast<uint8_t>(v);
    }
}

#if defined(WIN_COLOR_X86) && (defined(__clang__) || defined(__GNUC__))
__attribute__((target("sse4.1,ssse3")))
static void win_bgra_pair_to_nv12_sse41(const uint8_t *row0, const uint8_t *row1, size_t w,
                                        uint8_t *y0_out, uint8_t *y1_out, uint8_t *uv_out) {
    const __m128i zero = _mm_setzero_si128();
    const __m128i mask_b = _mm_setr_epi8(0, 4, 8, 12, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1);
    const __m128i mask_g = _mm_setr_epi8(1, 5, 9, 13, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1);
    const __m128i mask_r = _mm_setr_epi8(2, 6, 10, 14, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1);
    const __m128i c16 = _mm_set1_epi32(16);
    const __m128i c128 = _mm_set1_epi32(128);
    const __m128i c47 = _mm_set1_epi32(47);
    const __m128i c157 = _mm_set1_epi32(157);
    const __m128i c16w = _mm_set1_epi32(16);
    const __m128i cneg26 = _mm_set1_epi32(-26);
    const __m128i cneg87 = _mm_set1_epi32(-87);
    const __m128i c112 = _mm_set1_epi32(112);
    const __m128i cneg102 = _mm_set1_epi32(-102);
    const __m128i cneg10 = _mm_set1_epi32(-10);
    const __m128i c240 = _mm_set1_epi32(240);
    size_t col = 0;
    for (; col + 3 < w; col += 4) {
        __m128i v0 = _mm_loadu_si128(reinterpret_cast<const __m128i *>(row0 + col * 4));
        __m128i v1 = _mm_loadu_si128(reinterpret_cast<const __m128i *>(row1 + col * 4));
        __m128i b0 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v0, mask_b));
        __m128i g0 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v0, mask_g));
        __m128i r0 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v0, mask_r));
        __m128i b1 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v1, mask_b));
        __m128i g1 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v1, mask_g));
        __m128i r1 = _mm_cvtepu8_epi32(_mm_shuffle_epi8(v1, mask_r));
        __m128i y0sum = _mm_add_epi32(
            _mm_add_epi32(_mm_mullo_epi32(r0, c47), _mm_mullo_epi32(g0, c157)),
            _mm_add_epi32(_mm_mullo_epi32(b0, c16w), c128));
        __m128i y1sum = _mm_add_epi32(
            _mm_add_epi32(_mm_mullo_epi32(r1, c47), _mm_mullo_epi32(g1, c157)),
            _mm_add_epi32(_mm_mullo_epi32(b1, c16w), c128));
        __m128i y0 = _mm_add_epi32(_mm_srai_epi32(y0sum, 8), c16);
        __m128i y1 = _mm_add_epi32(_mm_srai_epi32(y1sum, 8), c16);
        __m128i y0_16 = _mm_packus_epi32(y0, zero);
        __m128i y1_16 = _mm_packus_epi32(y1, zero);
        __m128i y0_8 = _mm_packus_epi16(y0_16, zero);
        __m128i y1_8 = _mm_packus_epi16(y1_16, zero);
        uint32_t y0bits = static_cast<uint32_t>(_mm_cvtsi128_si32(y0_8));
        uint32_t y1bits = static_cast<uint32_t>(_mm_cvtsi128_si32(y1_8));
        std::memcpy(y0_out + col, &y0bits, 4);
        std::memcpy(y1_out + col, &y1bits, 4);

        __m128i sr = _mm_add_epi32(r0, r1);
        __m128i sg = _mm_add_epi32(g0, g1);
        __m128i sb = _mm_add_epi32(b0, b1);
        __m128i pr = _mm_add_epi32(sr, _mm_shuffle_epi32(sr, _MM_SHUFFLE(2, 3, 0, 1)));
        __m128i pg = _mm_add_epi32(sg, _mm_shuffle_epi32(sg, _MM_SHUFFLE(2, 3, 0, 1)));
        __m128i pb = _mm_add_epi32(sb, _mm_shuffle_epi32(sb, _MM_SHUFFLE(2, 3, 0, 1)));
        __m128i two = _mm_set1_epi32(2);
        pr = _mm_srai_epi32(_mm_add_epi32(pr, two), 2);
        pg = _mm_srai_epi32(_mm_add_epi32(pg, two), 2);
        pb = _mm_srai_epi32(_mm_add_epi32(pb, two), 2);
        __m128i u = _mm_add_epi32(
            _mm_srai_epi32(_mm_add_epi32(
                _mm_add_epi32(_mm_mullo_epi32(pr, cneg26), _mm_mullo_epi32(pg, cneg87)),
                _mm_add_epi32(_mm_mullo_epi32(pb, c112), c128)), 8), c128);
        __m128i v = _mm_add_epi32(
            _mm_srai_epi32(_mm_add_epi32(
                _mm_add_epi32(_mm_mullo_epi32(pr, c112), _mm_mullo_epi32(pg, cneg102)),
                _mm_add_epi32(_mm_mullo_epi32(pb, cneg10), c128)), 8), c128);
        u = _mm_min_epi32(_mm_max_epi32(u, c16), c240);
        v = _mm_min_epi32(_mm_max_epi32(v, c16), c240);
        uint32_t out_u0 = static_cast<uint32_t>(_mm_cvtsi128_si32(u));
        uint32_t out_v0 = static_cast<uint32_t>(_mm_cvtsi128_si32(v));
        uint32_t out_u1 = static_cast<uint32_t>(_mm_extract_epi32(u, 2));
        uint32_t out_v1 = static_cast<uint32_t>(_mm_extract_epi32(v, 2));
        uv_out[col] = static_cast<uint8_t>(out_u0);
        uv_out[col + 1] = static_cast<uint8_t>(out_v0);
        uv_out[col + 2] = static_cast<uint8_t>(out_u1);
        uv_out[col + 3] = static_cast<uint8_t>(out_v1);
    }
    for (; col + 1 < w; col += 2) {
        size_t i0 = col * 4;
        size_t i1 = i0 + 4;
        int b00 = row0[i0], g00 = row0[i0 + 1], r00 = row0[i0 + 2];
        int b01 = row0[i1], g01 = row0[i1 + 1], r01 = row0[i1 + 2];
        int b10 = row1[i0], g10 = row1[i0 + 1], r10 = row1[i0 + 2];
        int b11 = row1[i1], g11 = row1[i1 + 1], r11 = row1[i1 + 2];
        y0_out[col] = static_cast<uint8_t>(
            win_color_clamp(((47 * r00 + 157 * g00 + 16 * b00 + 128) >> 8) + 16, 16, 235));
        y0_out[col + 1] = static_cast<uint8_t>(
            win_color_clamp(((47 * r01 + 157 * g01 + 16 * b01 + 128) >> 8) + 16, 16, 235));
        y1_out[col] = static_cast<uint8_t>(
            win_color_clamp(((47 * r10 + 157 * g10 + 16 * b10 + 128) >> 8) + 16, 16, 235));
        y1_out[col + 1] = static_cast<uint8_t>(
            win_color_clamp(((47 * r11 + 157 * g11 + 16 * b11 + 128) >> 8) + 16, 16, 235));
        int r_avg = (r00 + r01 + r10 + r11 + 2) >> 2;
        int g_avg = (g00 + g01 + g10 + g11 + 2) >> 2;
        int b_avg = (b00 + b01 + b10 + b11 + 2) >> 2;
        int u = win_color_clamp(((-26 * r_avg - 87 * g_avg + 112 * b_avg + 128) >> 8) + 128, 16, 240);
        int v = win_color_clamp(((112 * r_avg - 102 * g_avg - 10 * b_avg + 128) >> 8) + 128, 16, 240);
        uv_out[col] = static_cast<uint8_t>(u);
        uv_out[col + 1] = static_cast<uint8_t>(v);
    }
}
#endif

// Resizes a source region straight to NV12 through two cache-resident BGRA rows, so no per-frame
// full-size resize/crop buffers are kept or allocated. Output matches resize then conversion.
static inline void win_resize_bgra_region_to_nv12(const uint8_t *src, size_t src_stride, uint32_t src_w,
                                                 uint32_t src_h, uint32_t sx, uint32_t sy, uint32_t sw,
                                                 uint32_t sh, uint32_t dst_w, uint32_t dst_h,
                                                 std::vector<uint8_t> &dst) {
    if (!src || src_w == 0 || src_h == 0 || sw == 0 || sh == 0 || dst_w == 0 || dst_h == 0 ||
        src_stride < static_cast<size_t>(src_w) * 4 || sx > src_w || sy > src_h ||
        sw > src_w - sx || sh > src_h - sy) {
        dst.clear();
        return;
    }
    if (dst_w == sw && dst_h == sh) {
        win_bgra_to_nv12_crop(src, src_stride, sx, sy, dst_w, dst_h, dst, true);
        return;
    }
    size_t dw = dst_w;
    size_t dh = dst_h;
    if (dw > (SIZE_MAX / dh) || dw * dh > SIZE_MAX - dw * (dh / 2)) {
        dst.clear();
        return;
    }
    size_t y_len = dw * dh;
    dst.resize(y_len + dw * (dh / 2), 0);
    if (dh < 2) return;
    std::vector<size_t> x0(dw), x1(dw);
    std::vector<uint32_t> fx(dw);
    for (size_t x = 0; x < dw; x++) win_resize_bgra_weights(x, dw, sw, x0[x], x1[x], fx[x]);
    std::vector<uint8_t> rows(dw * 8);
    uint8_t *row_a = rows.data();
    uint8_t *row_b = rows.data() + dw * 4;
    uint8_t *y_plane = dst.data();
    uint8_t *uv_plane = dst.data() + y_len;
    bool simd = false;
#if defined(WIN_COLOR_X86) && (defined(__clang__) || defined(__GNUC__))
    simd = !win_color_bench_force_scalar && win_color_sse41_available();
#endif
    for (size_t row = 0; row + 1 < dh; row += 2) {
        size_t y_out0 = 0, y_out1 = 0;
        uint32_t fy = 0;
        win_resize_bgra_weights(row, dh, sh, y_out0, y_out1, fy);
        uint32_t wy0 = 4096u - fy;
        uint32_t wy1 = fy;
        const uint8_t *in0 = src + (static_cast<size_t>(sy) + y_out0) * src_stride + static_cast<size_t>(sx) * 4;
        const uint8_t *in1 = src + (static_cast<size_t>(sy) + y_out1) * src_stride + static_cast<size_t>(sx) * 4;
        size_t y_out2 = 0, y_out3 = 0;
        uint32_t fy2 = 0;
        win_resize_bgra_weights(row + 1, dh, sh, y_out2, y_out3, fy2);
        uint32_t wy0b = 4096u - fy2;
        uint32_t wy1b = fy2;
        const uint8_t *in2 = src + (static_cast<size_t>(sy) + y_out2) * src_stride + static_cast<size_t>(sx) * 4;
        const uint8_t *in3 = src + (static_cast<size_t>(sy) + y_out3) * src_stride + static_cast<size_t>(sx) * 4;
#if defined(WIN_COLOR_X86) && (defined(__clang__) || defined(__GNUC__))
        if (simd) {
            win_resize_row_sse41(in0, in1, x0.data(), x1.data(), fx.data(), dw, wy0, wy1, row_a);
            win_resize_row_sse41(in2, in3, x0.data(), x1.data(), fx.data(), dw, wy0b, wy1b, row_b);
            win_bgra_pair_to_nv12_sse41(row_a, row_b, dw, y_plane + row * dw, y_plane + (row + 1) * dw,
                                        uv_plane + (row / 2) * dw);
            continue;
        }
#endif
        win_resize_row_scalar(in0, in1, x0.data(), x1.data(), fx.data(), dw, wy0, wy1, row_a);
        win_resize_row_scalar(in2, in3, x0.data(), x1.data(), fx.data(), dw, wy0b, wy1b, row_b);
        win_bgra_pair_to_nv12_scalar(row_a, row_b, dw, y_plane + row * dw, y_plane + (row + 1) * dw,
                                     uv_plane + (row / 2) * dw);
    }
}
