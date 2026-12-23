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

bool exercise_capture(void) {
    return exercise_stale_rects();
}
