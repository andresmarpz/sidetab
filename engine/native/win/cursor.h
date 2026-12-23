// Cursor shapes, state and the CPU reference compositor. No D3D dependencies.
#pragma once

#include "stale_rects.h"

#include <climits>
#include <cstddef>
#include <cstdint>
#include <vector>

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
    StaleRect last_drawn;

    bool current_rect(uint32_t frame_w, uint32_t frame_h, StaleRect &out) const {
        if (!visible || !has_shape) return false;
        uint32_t visible_h = shape.visible_height();
        if (shape.width == 0 || visible_h == 0) return false;
        StaleRect rect;
        rect.x = x;
        rect.y = y;
        int64_t width = shape.width > static_cast<uint32_t>(INT32_MAX) ? INT32_MAX : shape.width;
        int64_t height = visible_h > static_cast<uint32_t>(INT32_MAX) ? INT32_MAX : visible_h;
        rect.width = static_cast<int32_t>(width);
        rect.height = static_cast<int32_t>(height);
        if (!clip_stale_rect(rect, static_cast<int32_t>(frame_w > static_cast<uint32_t>(INT32_MAX)
                                                           ? INT32_MAX
                                                           : frame_w),
                             static_cast<int32_t>(frame_h > static_cast<uint32_t>(INT32_MAX)
                                                           ? INT32_MAX
                                                           : frame_h))) {
            return false;
        }
        out = rect;
        return true;
    }

    bool take_dirty_rects(uint32_t frame_w, uint32_t frame_h, bool shape_changed,
                          std::vector<StaleRect> &out) {
        StaleRect now;
        bool has_now = current_rect(frame_w, frame_h, now);
        bool same = has_now == has_last &&
                    (!has_now || (now.x == last_drawn.x && now.y == last_drawn.y &&
                                  now.width == last_drawn.width && now.height == last_drawn.height));
        if (!shape_changed && same) return false;
        if (has_last) out.push_back(last_drawn);
        if (has_now) out.push_back(now);
        has_last = has_now;
        if (has_now) last_drawn = now;
        return true;
    }
};

// Software cursor compositing: monochrome, color and masked-color pointer shapes.
inline void composite_cursor_bgra(std::vector<uint8_t> &dst, size_t dst_stride, int32_t buf_origin_x,
                                  int32_t buf_origin_y, uint32_t buf_w, uint32_t buf_h,
                                  const CursorShape &shape, int32_t pos_x, int32_t pos_y) {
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
                        dst[dst_idx] =
                            static_cast<uint8_t>((sb * sa + dst[dst_idx] * inv + 127) / 255);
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
