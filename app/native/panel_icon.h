// The three menu-bar / notification-area glyphs, straight from app/src/tray.rs.
// The alpha mask is the glyph; RGB stays black for the macOS template tint.
#pragma once
#include <math.h>
#include <stddef.h>
#include <stdint.h>

enum { SP_ICON_SAMPLES = 4 };

static inline float sp_icon_circle(float x, float y, float cx, float cy, float radius) {
    float dx = x - cx;
    float dy = y - cy;
    return sqrtf(dx * dx + dy * dy) - radius;
}

static inline int sp_icon_display(float x, float y) {
    if (!(y >= 10.0f && y < 41.0f) || x < 4.0f) return 0;
    float clamped = y < 18.0f ? 18.0f : (y > 33.0f ? 33.0f : y);
    if (x < 12.0f && sp_icon_circle(x, y, 12.0f, clamped, 8.0f) > 0.0f) return 0;
    // Follow the two quadratic curves on the inside edge of brand/app-icon.svg.
    float edge;
    if (y < 18.0f) {
        edge = 42.0f;
    } else if (y < 26.0f) {
        float t = 1.0f - sqrtf((y - 18.0f) / 8.0f);
        edge = 16.0f + 11.0f * t * t;
    } else {
        float t = (y - 26.0f) / 15.0f;
        edge = 16.0f + 16.0f * t * t;
    }
    return x <= edge;
}

static inline int sp_icon_ink(uint32_t state, float x, float y) {
    if (state == 2u && sp_icon_circle(x, y, 17.0f, 5.6f, 3.3f) <= 0.0f) {
        return sp_icon_circle(x, y, 17.0f, 5.6f, 2.3f) <= 0.0f;
    }
    // Mirror the upper display through the centre to form the lower half of the S.
    float scale = state == 1u ? 0.32f : 0.27f;
    float sx = (x - 11.0f) / scale + 32.0f;
    float sy = (y - 11.0f) / scale + 32.0f;
    return sp_icon_display(sx, sy) || sp_icon_display(64.0f - sx, 64.0f - sy);
}

// Writes size * size * 4 straight RGBA bytes into `out`.
static inline void sp_icon_rgba(uint32_t state, uint32_t size, uint8_t *out) {
    float scale = (float)size / 22.0f;
    for (uint32_t y = 0; y < size; y++) {
        for (uint32_t x = 0; x < size; x++) {
            uint32_t inside = 0;
            for (uint32_t sy = 0; sy < (uint32_t)SP_ICON_SAMPLES; sy++) {
                for (uint32_t sx = 0; sx < (uint32_t)SP_ICON_SAMPLES; sx++) {
                    float px = ((float)x + ((float)sx + 0.5f) / (float)SP_ICON_SAMPLES) / scale;
                    float py = ((float)y + ((float)sy + 0.5f) / (float)SP_ICON_SAMPLES) / scale;
                    if (sp_icon_ink(state, px, py)) inside++;
                }
            }
            uint8_t alpha = (uint8_t)(inside * 255u / ((uint32_t)SP_ICON_SAMPLES * (uint32_t)SP_ICON_SAMPLES));
            size_t index = ((size_t)y * size + x) * 4u;
            out[index] = 0;
            out[index + 1] = 0;
            out[index + 2] = 0;
            out[index + 3] = alpha;
        }
    }
}
