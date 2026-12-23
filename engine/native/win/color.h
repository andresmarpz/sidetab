// Shared BGRA helpers: size checks, bilinear resize and BT.709 studio-range NV12 conversion.
#pragma once
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <vector>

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

static inline void win_bgra_to_nv12(const uint8_t *bgra, size_t stride, uint32_t width, uint32_t height,
                                    std::vector<uint8_t> &dst) {
    size_t w = width;
    size_t h = height;
    if (w == 0 || h == 0) {
        dst.clear();
        return;
    }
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
        const uint8_t *row0 = bgra + row * stride;
        const uint8_t *row1 = bgra + (row + 1) * stride;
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

static inline void win_bgra_region_to_nv12(const uint8_t *bgra, size_t stride, uint32_t x, uint32_t y,
                                           uint32_t tile_w, uint32_t tile_h, std::vector<uint8_t> &dst) {
    size_t w = tile_w;
    size_t h = tile_h;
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

// Bilinear BGRA resize used on CPU paths when the source size differs from the output.
static inline void win_resize_bgra(const uint8_t *src, size_t src_stride, uint32_t src_w, uint32_t src_h,
                                   uint32_t dst_w, uint32_t dst_h, std::vector<uint8_t> &dst) {
    if (src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0 || !src ||
        src_stride < static_cast<size_t>(src_w) * 4) {
        dst.clear();
        return;
    }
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
    size_t dw = dst_w;
    size_t dh = dst_h;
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
}
