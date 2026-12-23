#include "pattern.h"
#include <string.h>

static void text_rgb(uint32_t x, uint32_t y, uint32_t variant, uint32_t shift, uint32_t seed,
                     uint8_t *r, uint8_t *g, uint8_t *b) {
    int sy = (int)y - (int)shift;
    uint8_t cr = 246, cg = 246, cb = 246;
    if (sy < 0) {
        // New rows entering at the top of a scroll.
        cr = 36; cg = 72; cb = 120;
    } else {
        int line = sy / 20;
        int row = sy % 20;
        int cell = (int)x / 12;
        int gx = (int)x % 12;
        int ink = 0;
        if (sy < 56) {
            ink = row >= 6 && row < 14 && (x % 97) < 63;
            if (ink) { cr = 230; cg = 230; cb = 230; }
            else { cr = 36; cg = 72; cb = 120; }
        } else {
            int in_cell = gx < 9 && row >= 4 && row < 16;
            int id = (line * 17 + cell * 7 + (int)seed) % 16;
            if (in_cell) {
                int col = gx;
                int gr = row - 4;
                ink = ((id * 13 + gr * 7 + col * 11 + (gr * col) * 3) % 11) < 4;
            }
            if (ink) {
                if ((line % 37 == 11) && (cell % 23 == 5)) { cr = 40; cg = 70; cb = 190; }
                else { cr = 32; cg = 32; cb = 32; }
            }
        }
    }
    (void)variant;
    *r = cr; *g = cg; *b = cb;
}

static uint32_t overlay_x(uint32_t w, uint32_t seed) {
    uint32_t span = w > 128 ? w - 128 : 1;
    return (seed * 37 + 64) % span;
}
static uint32_t overlay_y(uint32_t h, uint32_t seed) {
    uint32_t span = h > 128 ? h - 128 : 1;
    return (seed * 53 + 96) % span;
}

static void apply_overlay(uint32_t x, uint32_t y, uint32_t w, uint32_t h,
                          uint32_t variant, uint32_t seed, uint8_t *r, uint8_t *g, uint8_t *b) {
    if (variant == 0) return;
    uint32_t x0 = overlay_x(w, seed);
    uint32_t y0 = overlay_y(h, seed);
    if (x >= x0 && x < x0 + 64 && y >= y0 && y < y0 + 64) {
        uint32_t check = (((x - x0) / 8) + ((y - y0) / 8) + variant) & 1u;
        *r = check ? 235 : 30;
        *g = check ? 60 : 180;
        *b = check ? 40 : 90;
    }
}

void sc_fill_bgra(uint8_t *base, size_t base_len, size_t stride, uint32_t w, uint32_t h,
                  uint32_t variant, uint32_t shift, uint32_t seed) {
    (void)base_len;
    for (uint32_t y = 0; y < h; y++) {
        uint8_t *row = base + (size_t)y * stride;
        for (uint32_t x = 0; x < w; x++) {
            uint8_t r, g, b;
            text_rgb(x, y, 0, shift, seed, &r, &g, &b);
            apply_overlay(x, y, w, h, variant, seed, &r, &g, &b);
            uint8_t *p = row + (size_t)x * 4;
            p[0] = b; p[1] = g; p[2] = r; p[3] = 255;
        }
    }
}

void sc_fill_rgb24(uint8_t *base, size_t base_len, size_t stride, uint32_t w, uint32_t h,
                   uint32_t variant, uint32_t seed) {
    (void)base_len;
    for (uint32_t y = 0; y < h; y++) {
        uint8_t *row = base + (size_t)y * stride;
        for (uint32_t x = 0; x < w; x++) {
            uint8_t r, g, b;
            text_rgb(x, y, 0, 0, seed, &r, &g, &b);
            apply_overlay(x, y, w, h, variant, seed, &r, &g, &b);
            uint8_t *p = row + (size_t)x * 3;
            p[0] = r; p[1] = g; p[2] = b;
        }
    }
}

void sc_fill_nv12(uint8_t *ybase, size_t y_len, size_t y_stride,
                  uint8_t *uvbase, size_t uv_len, size_t uv_stride,
                  uint32_t w, uint32_t h, uint32_t variant, uint32_t shift, uint32_t seed) {
    (void)y_len; (void)uv_len;
    for (uint32_t y = 0; y < h; y++) {
        uint8_t *row = ybase + (size_t)y * y_stride;
        for (uint32_t x = 0; x < w; x++) {
            uint8_t r, g, b;
            text_rgb(x, y, 0, shift, seed, &r, &g, &b);
            apply_overlay(x, y, w, h, variant, seed, &r, &g, &b);
            int luma = (47 * (int)r + 157 * (int)g + 16 * (int)b + 128) >> 8;
            luma += 16;
            if (luma < 16) luma = 16;
            if (luma > 235) luma = 235;
            row[x] = (uint8_t)luma;
        }
    }
    uint32_t cw = w / 2, ch = h / 2;
    for (uint32_t y = 0; y < ch; y++) {
        uint8_t *row = uvbase + (size_t)y * uv_stride;
        for (uint32_t x = 0; x < cw; x++) {
            row[x * 2] = 128;
            row[x * 2 + 1] = 128;
        }
    }
}

void sc_fill_bytes(uint8_t *out, size_t len, uint32_t seed) {
    for (size_t i = 0; i < len; i++) {
        out[i] = (uint8_t)((i * 37u + (size_t)seed * 17u + 11u) & 255u);
    }
}
