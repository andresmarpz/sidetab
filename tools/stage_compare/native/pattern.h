#pragma once
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// Deterministic screen-like patterns shared by the Swift and Blood stage harnesses.
// variant 0 is the base picture; variant > 0 adds a small changed box. shift moves content down.
// Every buffer argument is followed by its byte length so Blood's FFI slices map directly.
void sc_fill_bgra(uint8_t *base, size_t base_len, size_t stride, uint32_t w, uint32_t h,
                  uint32_t variant, uint32_t shift, uint32_t seed);
void sc_fill_rgb24(uint8_t *base, size_t base_len, size_t stride, uint32_t w, uint32_t h,
                   uint32_t variant, uint32_t seed);
void sc_fill_nv12(uint8_t *y, size_t y_len, size_t y_stride,
                  uint8_t *uv, size_t uv_len, size_t uv_stride,
                  uint32_t w, uint32_t h, uint32_t variant, uint32_t shift, uint32_t seed);
void sc_fill_bytes(uint8_t *out, size_t len, uint32_t seed);

#ifdef __cplusplus
}
#endif
