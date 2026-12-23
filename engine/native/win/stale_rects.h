// Stale-area bookkeeping for frame copies. No D3D or Windows dependencies.
#pragma once

#include <cstddef>
#include <cstdint>

struct StaleRect {
    int32_t x = 0;
    int32_t y = 0;
    int32_t width = 0;
    int32_t height = 0;
};

// Clips a rect to [0, max_w) x [0, max_h). Returns false when nothing remains.
inline bool clip_stale_rect(StaleRect &rect, int32_t max_w, int32_t max_h) {
    if (rect.width <= 0 || rect.height <= 0 || max_w <= 0 || max_h <= 0) return false;
    int64_t x0 = rect.x > 0 ? rect.x : 0;
    int64_t y0 = rect.y > 0 ? rect.y : 0;
    int64_t x1 = static_cast<int64_t>(rect.x) + rect.width;
    int64_t y1 = static_cast<int64_t>(rect.y) + rect.height;
    if (x1 > max_w) x1 = max_w;
    if (y1 > max_h) y1 = max_h;
    if (x1 <= x0 || y1 <= y0) return false;
    rect.x = static_cast<int32_t>(x0);
    rect.y = static_cast<int32_t>(y0);
    rect.width = static_cast<int32_t>(x1 - x0);
    rect.height = static_cast<int32_t>(y1 - y0);
    return true;
}

// Bounded list of areas that may differ from a source image. Once it grows past its cap or
// covers half the frame, it collapses to the whole frame so callers can do one full copy.
class StaleRects {
public:
    static constexpr size_t MAX_RECTS = 16;

    StaleRects() { set_bounds(0, 0); }

    void set_bounds(int32_t width, int32_t height) {
        width_ = width > 0 ? width : 0;
        height_ = height > 0 ? height : 0;
        clear();
    }

    // Every pixel is stale, as for a newly created ring slot.
    void mark_all() {
        full_ = width_ > 0 && height_ > 0;
        count_ = 0;
        area_ = 0;
    }

    void clear() {
        full_ = false;
        count_ = 0;
        area_ = 0;
    }

    bool is_full() const { return full_; }
    bool empty() const { return !full_ && count_ == 0; }
    size_t count() const { return count_; }
    const StaleRect &at(size_t index) const { return rects_[index]; }

    void mark_rect(const StaleRect &rect) {
        mark_rect(rect.x, rect.y, rect.width, rect.height);
    }

    void mark_rect(int32_t x, int32_t y, int32_t width, int32_t height) {
        if (full_ || width <= 0 || height <= 0 || width_ <= 0 || height_ <= 0) return;
        StaleRect rect;
        rect.x = x;
        rect.y = y;
        rect.width = width;
        rect.height = height;
        if (!clip_stale_rect(rect, width_, height_)) return;
        if (contained_in_existing(rect)) return;
        if (count_ >= MAX_RECTS) {
            mark_all();
            return;
        }
        rects_[count_] = rect;
        count_ += 1;
        area_ += static_cast<int64_t>(rect.width) * rect.height;
        int64_t total = static_cast<int64_t>(width_) * height_;
        if (area_ * 2 >= total) mark_all();
    }

private:
    bool contained_in_existing(const StaleRect &rect) const {
        for (size_t i = 0; i < count_; ++i) {
            const StaleRect &other = rects_[i];
            if (rect.x >= other.x && rect.y >= other.y &&
                static_cast<int64_t>(rect.x) + rect.width <=
                    static_cast<int64_t>(other.x) + other.width &&
                static_cast<int64_t>(rect.y) + rect.height <=
                    static_cast<int64_t>(other.y) + other.height) {
                return true;
            }
        }
        return false;
    }

    int32_t width_ = 0;
    int32_t height_ = 0;
    StaleRect rects_[MAX_RECTS];
    size_t count_ = 0;
    int64_t area_ = 0;
    bool full_ = false;
};
