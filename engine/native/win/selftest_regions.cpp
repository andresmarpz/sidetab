// Correctness and bench checks for the Windows D3D11 lossless region binding.
#include "win.h"

#include <cstdlib>
#include <algorithm>
#include <cmath>
#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <functional>
#include <new>
#include <string>
#include <vector>

namespace {

int g_failures = 0;

void failf(const char *format, ...) {
    char text[1024];
    va_list args;
    va_start(args, format);
    std::vsnprintf(text, sizeof(text), format, args);
    va_end(args);
    printf("  FAIL: %s\n", text);
    g_failures++;
}

bool expect_i64(const char *what, int64_t expected, int64_t actual) {
    if (expected == actual) return true;
    printf("  %s: expected %lld, got %lld\n", what, static_cast<long long>(expected),
           static_cast<long long>(actual));
    g_failures++;
    return false;
}

bool expect_u64(const char *what, uint64_t expected, uint64_t actual) {
    if (expected == actual) return true;
    printf("  %s: expected %llu (0x%llx), got %llu (0x%llx)\n", what,
           static_cast<unsigned long long>(expected), static_cast<unsigned long long>(expected),
           static_cast<unsigned long long>(actual), static_cast<unsigned long long>(actual));
    g_failures++;
    return false;
}

struct Rng {
    uint32_t state;
    explicit Rng(uint32_t seed) : state(seed ? seed : 1u) {}
    uint32_t next() {
        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;
        return state;
    }
};

inline uint32_t pack_bgra(uint8_t b, uint8_t g, uint8_t r, uint8_t a) {
    return static_cast<uint32_t>(b) | (static_cast<uint32_t>(g) << 8) |
           (static_cast<uint32_t>(r) << 16) | (static_cast<uint32_t>(a) << 24);
}

inline uint32_t value_from_rng(Rng &rng) {
    uint32_t v = rng.next();
    return pack_bgra(static_cast<uint8_t>(v), static_cast<uint8_t>(v >> 8),
                     static_cast<uint8_t>(v >> 16), 255);
}

struct Canvas {
    uint32_t width = 0;
    uint32_t height = 0;
    std::vector<uint32_t> px;

    Canvas() {}
    Canvas(uint32_t w, uint32_t h) : width(w), height(h), px(static_cast<size_t>(w) * h, 0) {}

    uint32_t &at(uint32_t x, uint32_t y) { return px[static_cast<size_t>(y) * width + x]; }
    uint32_t at(uint32_t x, uint32_t y) const { return px[static_cast<size_t>(y) * width + x]; }
};

std::vector<uint8_t> bgra_bytes(const Canvas &c) {
    std::vector<uint8_t> bytes(c.px.size() * 4);
    for (size_t i = 0; i < c.px.size(); ++i) {
        uint32_t v = c.px[i];
        bytes[4 * i] = static_cast<uint8_t>(v);
        bytes[4 * i + 1] = static_cast<uint8_t>(v >> 8);
        bytes[4 * i + 2] = static_cast<uint8_t>(v >> 16);
        bytes[4 * i + 3] = static_cast<uint8_t>(v >> 24);
    }
    return bytes;
}

StHandle frame_from_canvas(const Canvas &c) {
    std::vector<uint8_t> bytes = bgra_bytes(c);
    return st_frame_from_bgra(bytes.data(), bytes.size(), c.width, c.height, nullptr, 0);
}

uint32_t blocks_x_of(uint32_t width) {
    return static_cast<uint32_t>((static_cast<uint64_t>(width) + 63u) / 64u);
}

uint32_t segment_words_of(uint32_t width, uint32_t height) {
    uint64_t segments = static_cast<uint64_t>(height) * blocks_x_of(width);
    return static_cast<uint32_t>((segments + 31u) / 32u);
}

int32_t wrap_i32(uint32_t value) {
    int32_t out;
    std::memcpy(&out, &value, sizeof(out));
    return out;
}

void set_segment_bit(uint32_t width, uint32_t height, std::vector<uint32_t> &bits, uint32_t px,
                     uint32_t py) {
    (void)height;
    uint64_t index = static_cast<uint64_t>(py) * blocks_x_of(width) + (px >> 6);
    bits[static_cast<size_t>(index >> 5)] |= 1u << (index & 31u);
}

void mask_segment_words(uint32_t width, uint32_t height, std::vector<uint32_t> &bits) {
    uint64_t segments = static_cast<uint64_t>(height) * blocks_x_of(width);
    uint32_t remainder = static_cast<uint32_t>(segments & 31u);
    if (remainder != 0 && !bits.empty()) bits.back() &= (1u << remainder) - 1u;
}

std::vector<uint32_t> cpu_changed(const Canvas &reference, const Canvas &current) {
    std::vector<uint32_t> bits(segment_words_of(current.width, current.height), 0);
    for (uint32_t y = 0; y < current.height; ++y) {
        for (uint32_t x = 0; x < current.width; ++x) {
            if (reference.at(x, y) != current.at(x, y)) {
                set_segment_bit(current.width, current.height, bits, x, y);
            }
        }
    }
    mask_segment_words(current.width, current.height, bits);
    return bits;
}

std::vector<uint32_t> cpu_shift_mismatch(const Canvas &reference, const Canvas &current, int32_t dx,
                                         int32_t dy, const StPixelRect &area) {
    std::vector<uint32_t> bits(segment_words_of(current.width, current.height), 0);
    uint32_t dispatch_width = 0;
    uint32_t dispatch_height = 0;
    if (area.x < current.width && area.y < current.height) {
        uint64_t available_w = static_cast<uint64_t>(current.width) - area.x;
        uint64_t available_h = static_cast<uint64_t>(current.height) - area.y;
        dispatch_width =
            area.width < available_w ? area.width : static_cast<uint32_t>(available_w);
        dispatch_height =
            area.height < available_h ? area.height : static_cast<uint32_t>(available_h);
    }
    for (uint32_t gy = 0; gy < dispatch_height; ++gy) {
        for (uint32_t gx = 0; gx < dispatch_width; ++gx) {
            uint32_t px = area.x + gx;
            uint32_t py = area.y + gy;
            int32_t sx = wrap_i32(static_cast<uint32_t>(px) - static_cast<uint32_t>(dx));
            int32_t sy = wrap_i32(static_cast<uint32_t>(py) - static_cast<uint32_t>(dy));
            bool mismatch = sx < 0 || sy < 0 || static_cast<uint32_t>(sx) >= current.width ||
                            static_cast<uint32_t>(sy) >= current.height;
            if (!mismatch) {
                mismatch = current.at(px, py) != reference.at(static_cast<uint32_t>(sx),
                                                              static_cast<uint32_t>(sy));
            }
            if (mismatch) {
                set_segment_bit(current.width, current.height, bits, px, py);
            }
        }
    }
    mask_segment_words(current.width, current.height, bits);
    return bits;
}

// The shift search on the CPU, written from the Metal shaders in ../mac/regions.m.
const int32_t kReach = 256;

void shift_at(uint32_t index, int32_t cx, int32_t cy, int32_t radius, int32_t &dx, int32_t &dy) {
    int32_t side = 2 * radius;
    int32_t i = static_cast<int32_t>(index);
    if (i < side * side) {
        dx = cx + i % side - radius;
        dy = cy + i / side - radius;
    } else {
        int32_t k = i - side * side;
        dx = k < 2 * kReach ? k - kReach : 0;
        dy = k < 2 * kReach ? 0 : k - 2 * kReach - kReach;
    }
}

// (changes << 12 | row << 6 | first change) of the probe's most varied row that differs from the one above.
uint32_t cpu_probe_row(const Canvas &c, const StPoint &o) {
    uint32_t w = std::min(64u, c.width - o.x);
    uint32_t best = 0;
    for (uint32_t row = 0; row < 64; ++row) {
        uint32_t y = o.y + row;
        if (y == 0 || y >= c.height) continue;
        uint32_t changes = 0, first = 0;
        bool edge = c.at(o.x, y) != c.at(o.x, y - 1);
        for (uint32_t x = 1; x < w; ++x) {
            if (c.at(o.x + x, y) != c.at(o.x + x - 1, y) && changes++ == 0) first = x;
            if (c.at(o.x + x, y) != c.at(o.x + x, y - 1)) edge = true;
        }
        if (edge && changes >= 4) best = std::max(best, (changes << 12) | (row << 6) | first);
    }
    return best;
}

struct Shift {
    int32_t dx = 0, dy = 0, votes = 0;
};

Shift cpu_search(const Canvas &reference, const Canvas &current, const std::vector<StPoint> &blocks, int32_t cx,
                 int32_t cy, int32_t radius) {
    uint32_t count = static_cast<uint32_t>(4 * radius * radius + 4 * kReach);
    std::vector<uint32_t> votes(count, 0);
    for (const StPoint &o : blocks) {
        uint32_t row = cpu_probe_row(current, o);
        if (row == 0) continue;
        int32_t w = static_cast<int32_t>(std::min(64u, current.width - o.x));
        int32_t px = static_cast<int32_t>(o.x), py = static_cast<int32_t>(o.y + ((row >> 6) & 63));
        for (uint32_t index = 0; index < count; ++index) {
            int32_t dx = 0, dy = 0;
            shift_at(index, cx, cy, radius, dx, dy);
            int32_t sx = px - dx, sy = py - dy;
            if ((dx == 0 && dy == 0) || sx < 0 || sy < 1 || sx > static_cast<int32_t>(current.width) - w ||
                sy > static_cast<int32_t>(current.height) - 1) {
                continue;
            }
            bool same = true;
            for (int32_t y = 0; same && y < 2; ++y) {
                for (int32_t k = 0; same && k < w; ++k) {
                    same = current.at(px + k, py - y) == reference.at(sx + k, sy - y);
                }
            }
            if (same) votes[index]++;
        }
    }
    uint32_t best = 0;
    for (uint32_t index = 0; index < count; ++index) {
        if (votes[index] != 0) best = std::max(best, (votes[index] << 20) | index);
    }
    Shift out;
    if (best != 0) {
        shift_at(best & 0xfffff, cx, cy, radius, out.dx, out.dy);
        out.votes = static_cast<int32_t>(best >> 20);
    }
    return out;
}

// Up to 32 blocks spread over `area`, its corner blocks included.
std::vector<StPoint> probes_in(const StPixelRect &area) {
    uint32_t cols = std::max(1u, area.width / 64), rows = std::max(1u, area.height / 64);
    std::vector<StPoint> out;
    uint32_t total = cols * rows;
    uint32_t take = std::min(total, 30u);
    for (uint32_t i = 0; i < take; ++i) {
        uint32_t block = i * total / take;
        out.push_back(StPoint{(area.x / 64 + block % cols) * 64, (area.y / 64 + block / cols) * 64});
    }
    out.push_back(StPoint{(area.x + area.width - 1) / 64 * 64, (area.y + area.height - 1) / 64 * 64});
    out.push_back(StPoint{area.x / 64 * 64, (area.y + area.height - 1) / 64 * 64});
    return out;
}

// `current` is `reference` moved by (dx, dy) inside `area`, with marker pixels where nothing moved in.
Canvas moved(const Canvas &reference, int32_t dx, int32_t dy, const StPixelRect &area) {
    Canvas out = reference;
    for (uint32_t y = area.y; y < area.y + area.height; ++y) {
        for (uint32_t x = area.x; x < area.x + area.width; ++x) {
            int64_t sx = static_cast<int64_t>(x) - dx, sy = static_cast<int64_t>(y) - dy;
            if (sx >= area.x && sy >= area.y && sx < static_cast<int64_t>(area.x + area.width) &&
                sy < static_cast<int64_t>(area.y + area.height)) {
                out.at(x, y) = reference.at(static_cast<uint32_t>(sx), static_cast<uint32_t>(sy));
            } else {
                out.at(x, y) = pack_bgra(static_cast<uint8_t>(x * 7), static_cast<uint8_t>(y * 13),
                                         static_cast<uint8_t>(x ^ y), 255);
            }
        }
    }
    return out;
}

void cpu_apply_copies(Canvas &reference, const std::vector<StBlockCopy> &copies) {
    Canvas snapshot = reference;
    for (size_t i = 0; i < copies.size(); ++i) {
        const StBlockCopy &c = copies[i];
        for (uint32_t row = 0; row < c.height; ++row) {
            for (uint32_t col = 0; col < c.width; ++col) {
                reference.at(c.dx + col, c.dy + row) = snapshot.at(c.sx + col, c.sy + row);
            }
        }
    }
}

void cpu_copy_rect(Canvas &reference, const Canvas &current, const StPixelRect &rect) {
    for (uint32_t row = 0; row < rect.height; ++row) {
        for (uint32_t col = 0; col < rect.width; ++col) {
            reference.at(rect.x + col, rect.y + row) = current.at(rect.x + col, rect.y + row);
        }
    }
}

std::vector<uint8_t> cpu_pack(const Canvas &current, const std::vector<StPixelRect> &rects,
                              Canvas &reference, const std::vector<StPixelRect> &also_commit) {
    std::vector<uint8_t> out;
    for (size_t i = 0; i < rects.size(); ++i) {
        const StPixelRect &r = rects[i];
        for (uint32_t row = 0; row < r.height; ++row) {
            for (uint32_t col = 0; col < r.width; ++col) {
                uint32_t v = current.at(r.x + col, r.y + row);
                out.push_back(static_cast<uint8_t>(v >> 16));
                out.push_back(static_cast<uint8_t>(v >> 8));
                out.push_back(static_cast<uint8_t>(v));
            }
        }
        cpu_copy_rect(reference, current, r);
    }
    for (size_t i = 0; i < also_commit.size(); ++i) {
        cpu_copy_rect(reference, current, also_commit[i]);
    }
    return out;
}

void cpu_commit(Canvas &reference, const Canvas &current, const std::vector<StPixelRect> &rects) {
    for (size_t i = 0; i < rects.size(); ++i) {
        cpu_copy_rect(reference, current, rects[i]);
    }
}

// Bilinear BGRA resize, matching color.h win_resize_bgra.
Canvas cpu_resize_bilinear(const Canvas &src, uint32_t dst_w, uint32_t dst_h) {
    Canvas out(dst_w, dst_h);
    for (uint32_t dy = 0; dy < dst_h; ++dy) {
        double sy = (static_cast<double>(dy) + 0.5) * static_cast<double>(src.height) /
                        static_cast<double>(dst_h) -
                    0.5;
        if (sy < 0.0) sy = 0.0;
        double max_y = static_cast<double>(src.height - 1);
        if (sy > max_y) sy = max_y;
        uint32_t y0 = static_cast<uint32_t>(sy);
        uint32_t y1 = y0 + 1 < src.height ? y0 + 1 : src.height - 1;
        double fy = sy - static_cast<double>(y0);
        for (uint32_t dx = 0; dx < dst_w; ++dx) {
            double sx = (static_cast<double>(dx) + 0.5) * static_cast<double>(src.width) /
                            static_cast<double>(dst_w) -
                        0.5;
            if (sx < 0.0) sx = 0.0;
            double max_x = static_cast<double>(src.width - 1);
            if (sx > max_x) sx = max_x;
            uint32_t x0 = static_cast<uint32_t>(sx);
            uint32_t x1 = x0 + 1 < src.width ? x0 + 1 : src.width - 1;
            double fx = sx - static_cast<double>(x0);
            uint32_t c00 = src.at(x0, y0);
            uint32_t c10 = src.at(x1, y0);
            uint32_t c01 = src.at(x0, y1);
            uint32_t c11 = src.at(x1, y1);
            uint32_t channels[4] = {0, 0, 0, 0};
            for (int c = 0; c < 4; ++c) {
                double a = static_cast<double>((c00 >> (8 * c)) & 255u);
                double b = static_cast<double>((c10 >> (8 * c)) & 255u);
                double d = static_cast<double>((c01 >> (8 * c)) & 255u);
                double e = static_cast<double>((c11 >> (8 * c)) & 255u);
                double top = a * (1.0 - fx) + b * fx;
                double bot = d * (1.0 - fx) + e * fx;
                long rounded = std::lround(top * (1.0 - fy) + bot * fy);
                if (rounded < 0) rounded = 0;
                if (rounded > 255) rounded = 255;
                channels[c] = static_cast<uint32_t>(rounded);
            }
            out.at(dx, dy) = channels[0] | (channels[1] << 8) | (channels[2] << 16) |
                             (channels[3] << 24);
        }
    }
    return out;
}

bool compare_bits(const char *what, const std::vector<uint32_t> &expected,
                  const std::vector<uint32_t> &actual) {
    if (expected.size() != actual.size()) {
        failf("%s: expected %zu words, got %zu words", what, expected.size(), actual.size());
        return false;
    }
    for (size_t i = 0; i < expected.size(); ++i) {
        if (expected[i] != actual[i]) {
            failf("%s: word %zu expected 0x%08x, got 0x%08x (xor 0x%08x)", what, i,
                  expected[i], actual[i], expected[i] ^ actual[i]);
            return false;
        }
    }
    return true;
}

struct Timings {
    uint64_t changed_us = 0, changed_calls = 0;
    uint64_t search_us = 0, search_calls = 0;
    uint64_t copies_us = 0, copies_calls = 0;
    uint64_t pack_us = 0, pack_calls = 0;
    uint64_t commit_us = 0, commit_calls = 0;
};

void add_timing(uint64_t &total, uint64_t &calls, uint64_t elapsed) {
    total += elapsed;
    calls++;
}

bool run_changed(StHandle regions, const Canvas &reference, const Canvas &current, const char *what,
                 Timings &timing) {
    std::vector<uint32_t> expected = cpu_changed(reference, current);
    std::vector<uint32_t> actual(expected.size(), 0xdeadbeefu);
    StHandle frame = frame_from_canvas(current);
    if (!frame) {
        failf("%s: st_frame_from_bgra expected non-zero, got 0", what);
        return false;
    }
    uint64_t t0 = st_now_us();
    int32_t rc = st_regions_changed(regions, frame, actual.data(), actual.size());
    uint64_t elapsed = st_now_us() - t0;
    add_timing(timing.changed_us, timing.changed_calls, elapsed);
    st_frame_release(frame);
    bool ok = expect_i64(what, static_cast<int64_t>(expected.size()), rc);
    ok = compare_bits(what, expected, actual) && ok;
    return ok;
}

// Runs the search and compares its diff, shift, votes and mismatch bits with the CPU ones. `known`
// is the shift the content was moved by, checked too when given.
void run_search(StHandle regions, const Canvas &reference, const Canvas &current, const std::vector<StPoint> &blocks,
                int32_t cx, int32_t cy, int32_t radius, const StPixelRect &area, const char *what, Timings &timing,
                const Shift *known = nullptr) {
    std::vector<uint32_t> changed = cpu_changed(reference, current);
    std::vector<uint32_t> bits(changed.size(), 0xdeadbeefu);
    std::vector<uint32_t> mismatch(changed.size(), 0xdeadbeefu);
    int32_t shift[3] = {0, 0, -1};
    StHandle frame = frame_from_canvas(current);
    uint64_t t0 = st_now_us();
    int32_t rc = st_regions_changed_search(regions, frame, bits.data(), bits.size(), blocks.data(), blocks.size(), cx,
                                           cy, radius, &area, shift, 3, mismatch.data(), mismatch.size());
    add_timing(timing.search_us, timing.search_calls, st_now_us() - t0);
    st_frame_release(frame);
    expect_i64(what, static_cast<int64_t>(changed.size()), rc);
    compare_bits(what, changed, bits);
    Shift expected = cpu_search(reference, current, blocks, cx, cy, radius);
    if (shift[2] != expected.votes || shift[0] != expected.dx || shift[1] != expected.dy) {
        failf("%s: shift expected (%d,%d) %d votes, got (%d,%d) %d votes", what, expected.dx, expected.dy,
              expected.votes, shift[0], shift[1], shift[2]);
        return;
    }
    compare_bits(what,
                 expected.votes ? cpu_shift_mismatch(reference, current, expected.dx, expected.dy, area)
                                : std::vector<uint32_t>(changed.size(), 0xdeadbeefu),
                 mismatch);
    if (known && (expected.votes < 4 || expected.dx != known->dx || expected.dy != known->dy)) {
        failf("%s: content moved by (%d,%d), search found (%d,%d) with %d votes", what, known->dx, known->dy,
              expected.dx, expected.dy, expected.votes);
    }
}

void commit_canvas(StHandle regions, const Canvas &c, Timings &timing) {
    StHandle frame = frame_from_canvas(c);
    StPixelRect full{0, 0, c.width, c.height};
    uint64_t t0 = st_now_us();
    int32_t rc = st_regions_commit(regions, frame, &full, 1);
    add_timing(timing.commit_us, timing.commit_calls, st_now_us() - t0);
    expect_i64("search reference commit", 1, rc);
    st_frame_release(frame);
}

void test_search(StHandle regions, const Canvas &reference, Timings &timing) {
    uint32_t width = reference.width, height = reference.height;
    StPixelRect full{0, 0, width, height};
    std::vector<StPoint> blocks = probes_in(full);
    char what[96];

    // Known shifts in both axes: near, far along an axis, near an off-centre guess, and a wide search.
    const int32_t cases[][5] = {
        {0, 37, 0, 0, 32},     {0, -37, 0, 0, 32},   {29, 0, 0, 0, 32},       {-29, 0, 0, 0, 32},
        {13, -17, 0, 0, 32},   {-32, -32, 0, 0, 32}, {31, 31, 0, 0, 32},      {0, 200, 0, 0, 32},
        {0, -200, 0, 0, 32},   {200, 0, 0, 0, 32},   {-200, 0, 0, 0, 32},     {70, 50, 64, 48, 32},
        {-100, 90, 0, 0, 128}, {127, -128, 0, 0, 128},
    };
    for (const auto &c : cases) {
        Canvas current = moved(reference, c[0], c[1], full);
        std::snprintf(what, sizeof(what), "search (%d,%d) centre (%d,%d) radius %d", c[0], c[1], c[2], c[3], c[4]);
        Shift known{c[0], c[1], 0};
        bool fits = std::abs(c[0]) < static_cast<int32_t>(width) / 2 && std::abs(c[1]) < static_cast<int32_t>(height) / 2;
        run_search(regions, reference, current, blocks, c[2], c[3], c[4], full, what, timing, fits ? &known : nullptr);
    }
    // Outside the square and off the axes: not found.
    run_search(regions, reference, moved(reference, 40, 45, full), blocks, 0, 0, 32, full, "search out of reach",
               timing);

    // No match.
    {
        Canvas other(width, height);
        Rng rng(0x0badf00du + width);
        for (size_t i = 0; i < other.px.size(); ++i) other.px[i] = value_from_rng(rng);
        run_search(regions, reference, other, blocks, 0, 0, 32, full, "search unrelated content", timing);
        run_search(regions, reference, reference, blocks, 0, 0, 32, full, "search unchanged content", timing);
        Canvas solid(width, height);
        run_search(regions, reference, solid, blocks, 0, 0, 32, full, "search solid content", timing);
    }

    // Edges: an area that ends at the right and bottom, with probes in its last column and row.
    if (width > 200 && height > 160) {
        StPixelRect corner{(width - 200) / 64 * 64, height - 160, width - (width - 200) / 64 * 64, 160};
        std::vector<StPoint> near_edge = probes_in(corner);
        run_search(regions, reference, moved(reference, -5, -9, corner), near_edge, 0, 0, 32, corner,
                   "search bottom right corner", timing);
        StPixelRect odd{3, 1, width - 7, height - 5};
        run_search(regions, reference, moved(reference, 7, 3, full), blocks, 0, 0, 32, odd, "search odd area", timing);
    }

    // Repeated rows, as scaled content has: the row above must pin the shift to the pixel.
    {
        Canvas scaled = reference;
        for (uint32_t y = 0; y < height; ++y) {
            for (uint32_t x = 0; x < width; ++x) scaled.at(x, y) = reference.at(x, y / 4 * 4);
        }
        commit_canvas(regions, scaled, timing);
        Shift known{0, 6, 0};
        run_search(regions, scaled, moved(scaled, 0, 6, full), blocks, 0, 0, 32, full, "search repeated rows", timing,
                   height > 64 ? &known : nullptr);

        // Content that repeats matches many shifts with equal votes: the tie must break as on the CPU.
        Canvas tiled = reference;
        for (uint32_t y = 0; y < height; ++y) {
            for (uint32_t x = 0; x < width; ++x) tiled.at(x, y) = reference.at(x % 24, y % 16);
        }
        commit_canvas(regions, tiled, timing);
        run_search(regions, tiled, moved(tiled, 5, 3, full), blocks, 0, 0, 32, full, "search tied shifts", timing);
    }

    // A moved window over a still background, with rows inside it that the move does not change.
    if (width > 256 && height > 192) {
        Canvas page = reference;
        StPixelRect window{64, 32, width - 128, height - 64};
        for (uint32_t y = window.y + window.height / 3; y < window.y + window.height / 2; ++y) {
            for (uint32_t x = window.x; x < window.x + window.width; ++x) page.at(x, y) = pack_bgra(250, 250, 250, 255);
        }
        commit_canvas(regions, page, timing);
        Shift known{0, 20, 0};
        run_search(regions, page, moved(page, 0, 20, window), probes_in(window), 0, 0, 32, window,
                   "search moved window with unchanged rows", timing, &known);
    }
    commit_canvas(regions, reference, timing);

    // What cannot be searched still gets the diff, and no votes.
    {
        Canvas current = moved(reference, 0, 9, full);
        std::vector<uint32_t> changed = cpu_changed(reference, current);
        std::vector<StPoint> outside{StPoint{width, 0}};
        std::vector<StPoint> many(33, StPoint{0, 0});
        StPixelRect wide{0, 0, width + 1, height};
        StPixelRect empty{0, 0, 0, height};
        struct Bad {
            const char *what;
            const std::vector<StPoint> *blocks;
            int32_t radius;
            const StPixelRect *area;
        };
        std::vector<StPoint> none;
        const Bad bad[] = {
            {"radius too small", &blocks, 0, &full}, {"radius not a multiple of 8", &blocks, 12, &full},
            {"radius too large", &blocks, 136, &full}, {"no probes", &none, 32, &full},
            {"too many probes", &many, 32, &full}, {"probe outside", &outside, 32, &full},
            {"area outside", &blocks, 32, &wide}, {"empty area", &blocks, 32, &empty},
            {"null area", &blocks, 32, nullptr},
        };
        StHandle frame = frame_from_canvas(current);
        for (const Bad &b : bad) {
            std::vector<uint32_t> bits(changed.size(), 0xdeadbeefu), mismatch(changed.size(), 0);
            int32_t shift[3] = {0, 0, -1};
            int32_t rc = st_regions_changed_search(regions, frame, bits.data(), bits.size(), b.blocks->data(),
                                                   b.blocks->size(), 0, 0, b.radius, b.area, shift, 3, mismatch.data(),
                                                   mismatch.size());
            expect_i64(b.what, static_cast<int64_t>(changed.size()), rc);
            expect_i64(b.what, 0, shift[2]);
            compare_bits(b.what, changed, bits);
        }
        st_frame_release(frame);
    }
}

bool verify_reference(StHandle regions, const Canvas &expected_reference, const char *what,
                      Timings &timing) {
    // Call changed with a frame equal to the expected reference: no segments may differ.
    std::vector<uint32_t> actual(segment_words_of(expected_reference.width, expected_reference.height),
                                 0xdeadbeefu);
    StHandle frame = frame_from_canvas(expected_reference);
    if (!frame) {
        failf("%s: st_frame_from_bgra expected non-zero, got 0", what);
        return false;
    }
    uint64_t t0 = st_now_us();
    int32_t rc = st_regions_changed(regions, frame, actual.data(), actual.size());
    uint64_t elapsed = st_now_us() - t0;
    add_timing(timing.changed_us, timing.changed_calls, elapsed);
    st_frame_release(frame);
    bool ok = expect_i64(what, static_cast<int64_t>(actual.size()), rc);
    std::vector<uint32_t> zero(actual.size(), 0);
    ok = compare_bits(what, zero, actual) && ok;
    return ok;
}

bool test_canvas(uint32_t width, uint32_t height, const char *label) {
    printf("regions %s (%ux%u)\n", label, width, height);
    Timings timing;
    StHandle regions = st_regions_new(width, height);
    if (!regions) {
        failf("%s: st_regions_new expected non-zero handle, got 0 (set SIDETAB_REGIONS_WARP=1 to allow WARP)", label);
        return false;
    }
    uint32_t words = segment_words_of(width, height);
    Canvas reference(width, height);  // black
    Canvas current(width, height);

    // First use: the reference starts black.
    run_changed(regions, reference, current, "first black changed", timing);
    current.at(0, 0) = pack_bgra(1, 2, 3, 255);
    run_changed(regions, reference, current, "one pixel changed from black", timing);
    current = Canvas(width, height);
    run_changed(regions, reference, current, "back to black changed", timing);

    // One changed pixel in each corner (and an alpha-only change).
    const uint32_t corner_x[4] = {0, width - 1, 0, width - 1};
    const uint32_t corner_y[4] = {0, 0, height - 1, height - 1};
    for (int i = 0; i < 4; ++i) {
        Canvas corner = reference;
        corner.at(corner_x[i], corner_y[i]) = pack_bgra(0x20 + static_cast<uint8_t>(i), 0x40, 0x80, 255);
        char what[128];
        std::snprintf(what, sizeof(what), "corner %d at %u,%u", i, corner_x[i], corner_y[i]);
        run_changed(regions, reference, corner, what, timing);
    }
    {
        Canvas alpha = reference;
        uint32_t old = alpha.at(width - 1, height - 1);
        alpha.at(width - 1, height - 1) = (old & 0x00ffffffu) | 0x7f000000u;
        run_changed(regions, reference, alpha, "alpha-only corner change", timing);
    }

    // Commit a full randomized reference, then check random changes.
    Rng rng(0x1234567u + width * 31u + height);
    for (uint32_t y = 0; y < height; ++y) {
        for (uint32_t x = 0; x < width; ++x) {
            reference.at(x, y) = value_from_rng(rng);
        }
    }
    StHandle base_frame = frame_from_canvas(reference);
    if (!base_frame) {
        failf("base frame: expected non-zero, got 0");
        st_regions_free(regions);
        return false;
    }
    StPixelRect full{0, 0, width, height};
    uint64_t t0 = st_now_us();
    int32_t commit_rc = st_regions_commit(regions, base_frame, &full, 1);
    add_timing(timing.commit_us, timing.commit_calls, st_now_us() - t0);
    expect_i64("initial full commit", 1, commit_rc);
    run_changed(regions, reference, reference, "committed reference equals frame", timing);

    current = reference;
    {
        Rng change_rng(0x89abcdefu + width);
        for (int round = 0; round < 3; ++round) {
            size_t count = round == 0 ? 7 : (round == 1 ? (static_cast<size_t>(width) * height) / 97 + 1
                                                        : (static_cast<size_t>(width) * height) / 7 + 1);
            for (size_t i = 0; i < count; ++i) {
                uint32_t x = change_rng.next() % width;
                uint32_t y = change_rng.next() % height;
                current.at(x, y) ^= 0x01010101u;
            }
            char what[64];
            std::snprintf(what, sizeof(what), "random changes round %d", round);
            run_changed(regions, reference, current, what, timing);
            t0 = st_now_us();
            int32_t rc = st_regions_commit(regions, base_frame, &full, 1);
            add_timing(timing.commit_us, timing.commit_calls, st_now_us() - t0);
            expect_i64("reset reference commit", 1, rc);
        }
        // Also try one changed pixel in the rightmost/bottommost partial block.
        Canvas edge = reference;
        edge.at(width - 1, height - 1) = reference.at(width - 1, height - 1) ^ 0x00ffffffu;
        run_changed(regions, reference, edge, "partial block edge change", timing);
    }

    test_search(regions, reference, timing);

    // Snapshot copies with overlapping sources and destinations.
    {
        std::vector<StBlockCopy> copies;
        StBlockCopy c1{};
        c1.sx = 0;
        c1.sy = height > 41 ? 41 : 0;
        c1.dx = 0;
        c1.dy = 0;
        c1.width = width;
        c1.height = height > 41 ? height - 41 : 1;
        if (c1.sx + c1.width <= width && c1.sy + c1.height <= height && c1.dy + c1.height <= height) {
            copies.push_back(c1);
        }
        StBlockCopy c2{};
        c2.sx = 0;
        c2.sy = 0;
        c2.dx = width > 97 ? width - 97 : 0;
        c2.dy = height > 53 ? height - 53 : 0;
        c2.width = width > 97 ? 97 : width;
        c2.height = height > 53 ? 53 : height;
        if (c2.dx + c2.width <= width && c2.dy + c2.height <= height) copies.push_back(c2);
        StBlockCopy c3{};
        c3.sx = width > 63 ? width - 63 : 0;
        c3.sy = 5 % height;
        c3.dx = 0;
        c3.dy = 0;
        c3.width = width > 63 ? 63 : width;
        c3.height = height > 79 ? 79 : height;
        if (c3.sx + c3.width <= width && c3.sy + c3.height <= height &&
            c3.dx + c3.width <= width && c3.dy + c3.height <= height) {
            copies.push_back(c3);
        }
        StBlockCopy c4{};
        c4.sx = 7 % width;
        c4.sy = 0;
        c4.dx = 0;
        c4.dy = height > 23 ? height - 23 : 0;
        c4.width = width > 43 ? 43 : width;
        c4.height = height > 23 ? 23 : height;
        if (c4.sx + c4.width <= width && c4.sy + c4.height <= height &&
            c4.dx + c4.width <= width && c4.dy + c4.height <= height) {
            copies.push_back(c4);
        }
        Canvas expected = reference;
        cpu_apply_copies(expected, copies);
        t0 = st_now_us();
        int32_t rc = st_regions_apply_copies(regions, copies.data(), copies.size());
        add_timing(timing.copies_us, timing.copies_calls, st_now_us() - t0);
        expect_i64("apply_copies overlapping snapshot", 1, rc);
        // The frame built from the expected reference must compare equal.
        StHandle verify = frame_from_canvas(expected);
        if (!verify) {
            failf("verify frame after copies: expected non-zero, got 0");
        } else {
            std::vector<uint32_t> actual(words, 0xdeadbeefu);
            t0 = st_now_us();
            int32_t c_rc = st_regions_changed(regions, verify, actual.data(), actual.size());
            add_timing(timing.changed_us, timing.changed_calls, st_now_us() - t0);
            expect_i64("changed after apply_copies", static_cast<int64_t>(words), c_rc);
            compare_bits("reference after apply_copies", std::vector<uint32_t>(words, 0), actual);
            st_frame_release(verify);
        }
        // Restore reference to the patterned frame.
        t0 = st_now_us();
        rc = st_regions_commit(regions, base_frame, &full, 1);
        add_timing(timing.commit_us, timing.commit_calls, st_now_us() - t0);
        expect_i64("restore reference after copies", 1, rc);
    }

    // Pack rectangles at the right and bottom edges, plus also_commit.
    {
        current = reference;
        Rng prng(0x2468ace0u + width);
        std::vector<StPixelRect> rects;
        StPixelRect r{};
        r.x = 0;
        r.y = 0;
        r.width = 1;
        r.height = 1;
        rects.push_back(r);
        r.x = width - 1;
        r.y = height - 1;
        r.width = 1;
        r.height = 1;
        rects.push_back(r);
        r.x = width - 64;
        r.y = 0;
        r.width = 64;
        r.height = height > 129 ? 129 : height;
        rects.push_back(r);
        r.x = width - 64;
        r.y = height - 1;
        r.width = 64;
        r.height = 1;
        rects.push_back(r);
        r.x = 0;
        r.y = height - 1;
        r.width = width;
        r.height = 1;
        rects.push_back(r);
        r.x = 17;
        r.y = 9;
        r.width = width > 217 ? 200 : width - 17;
        r.height = height > 109 ? 100 : height - 9;
        rects.push_back(r);
        // Make the covered pixels different from the reference so pack is observable.
        for (size_t i = 0; i < rects.size(); ++i) {
            const StPixelRect &rr = rects[i];
            for (uint32_t yy = 0; yy < rr.height; ++yy) {
                for (uint32_t xx = 0; xx < rr.width; ++xx) {
                    current.at(rr.x + xx, rr.y + yy) = value_from_rng(prng);
                }
            }
        }
        std::vector<StPixelRect> also;
        StPixelRect a{};
        a.x = width / 2 + 11;
        a.y = height - 59;
        a.width = 40;
        a.height = 40;
        also.push_back(a);
        a.x = 0;
        a.y = height - 70;
        a.width = 30;
        a.height = 30;
        also.push_back(a);
        Canvas expected_ref = reference;
        std::vector<uint8_t> expected_raw = cpu_pack(current, rects, expected_ref, also);
        StHandle frame = frame_from_canvas(current);
        std::vector<uint8_t> out(expected_raw.size(), 0xee);
        t0 = st_now_us();
        size_t packed = st_regions_pack(regions, frame, rects.data(), rects.size(), also.data(),
                                        also.size(), out.data(), out.size());
        add_timing(timing.pack_us, timing.pack_calls, st_now_us() - t0);
        bool ok = expect_u64("pack length", expected_raw.size(), packed);
        if (packed == expected_raw.size() && out != expected_raw) {
            for (size_t i = 0; i < out.size(); ++i) {
                if (out[i] != expected_raw[i]) {
                    failf("pack byte %zu expected 0x%02x, got 0x%02x", i, expected_raw[i], out[i]);
                    break;
                }
                ok = false;
            }
        }
        // Small cap: full length returned, prefix copied.
        if (expected_raw.size() > 13) {
            std::vector<uint8_t> capped(13, 0xaa);
            t0 = st_now_us();
            size_t small_len = st_regions_pack(regions, frame, rects.data(), rects.size(), also.data(),
                                               also.size(), capped.data(), capped.size());
            add_timing(timing.pack_us, timing.pack_calls, st_now_us() - t0);
            ok = expect_u64("pack small cap length", expected_raw.size(), small_len) && ok;
            if (std::memcmp(capped.data(), expected_raw.data(), capped.size()) != 0) {
                failf("pack small cap prefix does not match expected bytes");
                ok = false;
            }
        }
        // No output buffer, cap 0: full length returned.
        {
            t0 = st_now_us();
            size_t null_len = st_regions_pack(regions, frame, rects.data(), rects.size(), also.data(),
                                              also.size(), nullptr, 0);
            add_timing(timing.pack_us, timing.pack_calls, st_now_us() - t0);
            ok = expect_u64("pack null output length", expected_raw.size(), null_len) && ok;
        }
        // also_commit only: count 0 returns 0 but commits also_commit.
        {
            t0 = st_now_us();
            size_t zero_len = st_regions_pack(regions, frame, nullptr, 0, also.data(), also.size(),
                                              nullptr, 0);
            add_timing(timing.pack_us, timing.pack_calls, st_now_us() - t0);
            expect_u64("pack count 0 return", 0, zero_len);
            // Restore so the full pack below starts from the patterned reference.
            t0 = st_now_us();
            int32_t rc = st_regions_commit(regions, base_frame, &full, 1);
            add_timing(timing.commit_us, timing.commit_calls, st_now_us() - t0);
            expect_i64("restore after also-only pack", 1, rc);
        }
        st_frame_release(frame);
        // Verify the reference after full pack + also_commit matches the CPU reference.
        // (The previous block restored base; run a full pack again and verify.)
        expected_ref = reference;
        expected_raw = cpu_pack(current, rects, expected_ref, also);
        frame = frame_from_canvas(current);
        out.assign(expected_raw.size(), 0);
        t0 = st_now_us();
        packed = st_regions_pack(regions, frame, rects.data(), rects.size(), also.data(), also.size(),
                                 out.data(), out.size());
        add_timing(timing.pack_us, timing.pack_calls, st_now_us() - t0);
        ok = expect_u64("pack repeat length", expected_raw.size(), packed) && ok;
        st_frame_release(frame);
        verify_reference(regions, expected_ref, "reference after pack", timing);
        reference = expected_ref;
    }

    // Commit selected rects and check error paths.
    {
        Canvas changed = reference;
        Rng crng(0x13579bdfu + width);
        for (size_t i = 0; i < changed.px.size() / 23 + 1; ++i) {
            uint32_t x = crng.next() % width;
            uint32_t y = crng.next() % height;
            changed.at(x, y) = value_from_rng(crng);
        }
        StHandle frame = frame_from_canvas(changed);
        StPixelRect edges[3];
        edges[0].x = width - 64;
        edges[0].y = height - 1;
        edges[0].width = 64;
        edges[0].height = 1;
        edges[1].x = width - 1;
        edges[1].y = 0;
        edges[1].width = 1;
        edges[1].height = height > 97 ? 97 : height;
        edges[2].x = 0;
        edges[2].y = 0;
        edges[2].width = width > 127 ? 127 : width;
        edges[2].height = height > 83 ? 83 : height;
        t0 = st_now_us();
        int32_t rc = st_regions_commit(regions, frame, edges, 3);
        add_timing(timing.commit_us, timing.commit_calls, st_now_us() - t0);
        expect_i64("commit edges", 1, rc);
        cpu_commit(reference, changed, std::vector<StPixelRect>(edges, edges + 3));
        // changed against the updated reference should match CPU.
        std::vector<uint32_t> expected_bits = cpu_changed(reference, changed);
        std::vector<uint32_t> actual_bits(words, 0xdeadbeefu);
        t0 = st_now_us();
        int32_t c_rc = st_regions_changed(regions, frame, actual_bits.data(), actual_bits.size());
        add_timing(timing.changed_us, timing.changed_calls, st_now_us() - t0);
        expect_i64("changed after commit", static_cast<int64_t>(words), c_rc);
        compare_bits("reference after commit", expected_bits, actual_bits);
        st_frame_release(frame);
    }

    // Bad arguments.
    {
        uint32_t needed = words;
        std::vector<uint32_t> bits(needed, 0x11223344u);
        StHandle black_frame = frame_from_canvas(Canvas(width, height));
        expect_i64("null handle changed", 0, st_regions_changed(0, black_frame, bits.data(), bits.size()));
        expect_i64("null handle search", 0,
                   st_regions_changed_search(0, black_frame, bits.data(), bits.size(), nullptr, 0, 0, 0, 32, &full,
                                             nullptr, 0, nullptr, 0));
        StBlockCopy copy{0, 0, 0, 0, 1, 1};
        expect_i64("null handle copies", 0, st_regions_apply_copies(0, &copy, 1));
        expect_i64("null handle pack", 0,
                   st_regions_pack(0, black_frame, nullptr, 0, nullptr, 0, nullptr, 0));
        expect_i64("null handle commit", 0, st_regions_commit(0, black_frame, nullptr, 0));

        expect_i64("changed null bits", 0, st_regions_changed(regions, black_frame, nullptr, needed));
        std::vector<uint32_t> short_bits(needed > 1 ? needed - 1 : 0, 0x55667788u);
        expect_i64("changed short words", static_cast<int64_t>(needed),
                   st_regions_changed(regions, black_frame, short_bits.data(), short_bits.size()));
        if (!short_bits.empty() && short_bits[0] != 0x55667788u) {
            failf("changed short words overwrote bits: expected 0x55667788, got 0x%08x", short_bits[0]);
        }
        bits.assign(needed + 2, 0xa1b2c3d4u);
        expect_i64("changed null frame", static_cast<int64_t>(needed),
                   st_regions_changed(regions, 0, bits.data(), needed + 2));
        std::vector<uint32_t> expected_all(needed, 0xffffffffu);
        mask_segment_words(width, height, expected_all);
        compare_bits("changed null frame bits", expected_all,
                     std::vector<uint32_t>(bits.begin(), bits.begin() + needed));
        expect_u64("changed extra words untouched", 0xa1b2c3d4u, bits[needed]);

        expect_i64("copies count 0", 1, st_regions_apply_copies(regions, nullptr, 0));
        expect_i64("copies null", 0, st_regions_apply_copies(regions, nullptr, 1));
        StBlockCopy bad_copy{0, 0, 0, 0, 0, 1};
        expect_i64("copies zero width", 0, st_regions_apply_copies(regions, &bad_copy, 1));
        bad_copy.width = width + 1;
        expect_i64("copies outside", 0, st_regions_apply_copies(regions, &bad_copy, 1));
        std::vector<StBlockCopy> huge_copies(1);
        expect_i64("copies count too large", 0, st_regions_apply_copies(regions, huge_copies.data(), 65537));

        expect_i64("pack null frame", 0,
                   st_regions_pack(regions, 0, nullptr, 0, nullptr, 0, nullptr, 0));
        StPixelRect good_rect{0, 0, 1, 1};
        expect_i64("pack null rects", 0,
                   st_regions_pack(regions, black_frame, nullptr, 1, nullptr, 0, nullptr, 0));
        expect_i64("pack null also", 0,
                   st_regions_pack(regions, black_frame, &good_rect, 1, nullptr, 1, nullptr, 0));
        std::vector<uint8_t> one_byte;
        expect_i64("pack null out", 0,
                   st_regions_pack(regions, black_frame, &good_rect, 1, nullptr, 0, nullptr, 10));
        StPixelRect bad_rects[5];
        for (int i = 0; i < 5; ++i) bad_rects[i] = good_rect;
        bad_rects[0].width = 0;
        bad_rects[1].x = width;
        bad_rects[2].y = height;
        bad_rects[3].x = 0xffffffffu;
        bad_rects[3].width = 2;
        bad_rects[4].x = width - 1;
        bad_rects[4].width = 2;
        for (int i = 0; i < 5; ++i) {
            expect_i64("pack bad rect", 0,
                       st_regions_pack(regions, black_frame, &bad_rects[i], 1, nullptr, 0, nullptr, 0));
        }
        StPixelRect also_bad = bad_rects[1];
        expect_i64("pack bad also rect", 0,
                   st_regions_pack(regions, black_frame, &good_rect, 1, &also_bad, 1, nullptr, 0));
        StPixelRect too_big[2];
        too_big[0] = full;
        too_big[1] = full;
        expect_i64("pack exceeds staging", 0,
                   st_regions_pack(regions, black_frame, too_big, 2, nullptr, 0, nullptr, 0));
        expect_i64("pack count too large", 0,
                   st_regions_pack(regions, black_frame, &good_rect, 65537, nullptr, 0, nullptr, 0));
        expect_i64("pack also count too large", 0,
                   st_regions_pack(regions, black_frame, &good_rect, 1, &good_rect, 65537, nullptr, 0));

        expect_i64("commit count 0 null frame", 1, st_regions_commit(regions, 0, nullptr, 0));
        expect_i64("commit null frame", 0, st_regions_commit(regions, 0, &good_rect, 1));
        expect_i64("commit null rects", 0, st_regions_commit(regions, black_frame, nullptr, 1));
        for (int i = 0; i < 5; ++i) {
            expect_i64("commit bad rect", 0, st_regions_commit(regions, black_frame, &bad_rects[i], 1));
        }
        expect_i64("commit count too large", 0,
                   st_regions_commit(regions, black_frame, &good_rect, 65537));

        st_frame_release(black_frame);
    }

    // Frame size different from the canvas is scaled to the canvas (bilinear, like other Windows paths).
    {
        uint32_t sw = width > 97 ? width - 37 : width + 11;
        uint32_t sh = height > 53 ? height - 29 : height + 7;
        Canvas source_canvas(sw, sh);
        Rng srng(0xfeedfaceu + width);
        for (size_t i = 0; i < source_canvas.px.size(); ++i) source_canvas.px[i] = value_from_rng(srng);
        std::vector<uint8_t> source_bytes = bgra_bytes(source_canvas);
        StHandle small_frame = st_frame_from_bgra(source_bytes.data(), source_bytes.size(), sw, sh, nullptr, 0);
        // Verify through a fresh Regions instance with a black reference: pack one tiny rect
        // compares against the CPU bilinear reference (same formula as color.h win_resize_bgra).
        StHandle fresh = st_regions_new(width, height);
        if (!fresh) {
            failf("scaled frame: st_regions_new expected non-zero, got 0");
        } else {
            Canvas resized = cpu_resize_bilinear(source_canvas, width, height);
            StPixelRect rect{0, 0, width > 129 ? 129u : width, height > 97 ? 97u : height};
            Canvas ref_black(width, height);
            std::vector<uint8_t> expected_raw;
            Canvas ignored = ref_black;
            expected_raw = cpu_pack(resized, std::vector<StPixelRect>{rect}, ignored, {});
            std::vector<uint8_t> out(expected_raw.size(), 0);
            t0 = st_now_us();
            size_t packed = st_regions_pack(fresh, small_frame, &rect, 1, nullptr, 0, out.data(), out.size());
            add_timing(timing.pack_us, timing.pack_calls, st_now_us() - t0);
            expect_u64("scaled frame pack length", expected_raw.size(), packed);
            if (packed == expected_raw.size() && out != expected_raw) {
                for (size_t i = 0; i < out.size(); ++i) {
                    // The fixed-point resize may round one level away from this double reference.
                    if (std::abs(int(out[i]) - int(expected_raw[i])) > 1) {
                        failf("scaled frame pack byte %zu expected 0x%02x, got 0x%02x", i,
                              expected_raw[i], out[i]);
                        break;
                    }
                }
            }
            st_regions_free(fresh);
        }
        st_frame_release(small_frame);
    }

    st_frame_release(base_frame);
    st_regions_free(regions);

    printf("[regions] %s timings:", label);
    if (timing.changed_calls) printf(" changed %.1f us/call (%llu)", static_cast<double>(timing.changed_us) / timing.changed_calls, static_cast<unsigned long long>(timing.changed_calls));
    if (timing.search_calls) printf(" search %.1f us/call (%llu)", static_cast<double>(timing.search_us) / timing.search_calls, static_cast<unsigned long long>(timing.search_calls));
    if (timing.copies_calls) printf(" copies %.1f us/call (%llu)", static_cast<double>(timing.copies_us) / timing.copies_calls, static_cast<unsigned long long>(timing.copies_calls));
    if (timing.pack_calls) printf(" pack %.1f us/call (%llu)", static_cast<double>(timing.pack_us) / timing.pack_calls, static_cast<unsigned long long>(timing.pack_calls));
    if (timing.commit_calls) printf(" commit %.1f us/call (%llu)", static_cast<double>(timing.commit_us) / timing.commit_calls, static_cast<unsigned long long>(timing.commit_calls));
    printf("\n");
    return g_failures == 0;
}

// ---- Bench ----------------------------------------------------------------------------------

struct GpuFrame {
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11Texture2D> texture;
    WinFrame *frame = nullptr;
    HANDLE handle = nullptr;

    ~GpuFrame() { release(); }

    void release() {
        if (frame) {
            st_frame_release(win_frame_handle(frame));
            frame = nullptr;
        }
    }
};

bool pick_hardware_adapter(ComPtr<IDXGIAdapter1> &out) {
    ComPtr<IDXGIAdapter1> display_adapter;
    if (win_display_adapter(display_adapter) && display_adapter) {
        DXGI_ADAPTER_DESC1 desc{};
        if (SUCCEEDED(display_adapter->GetDesc1(&desc)) &&
            (desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) == 0 && !(desc.VendorId == 0x1414 && desc.DeviceId == 0x008c)) {
            out = display_adapter;
            return true;
        }
    }
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) return false;
    for (UINT index = 0;; ++index) {
        ComPtr<IDXGIAdapter1> adapter;
        hr = factory->EnumAdapters1(index, adapter.GetAddressOf());
        if (FAILED(hr) || !adapter) break;
        DXGI_ADAPTER_DESC1 desc{};
        if (FAILED(adapter->GetDesc1(&desc))) continue;
        if ((desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0) continue;
        if (desc.VendorId == 0x1414 && desc.DeviceId == 0x008c) continue;
        out = adapter;
        return true;
    }
    return false;
}

bool create_shared_frame(IDXGIAdapter1 *adapter, const Canvas &c, GpuFrame &holder, std::string &error) {
    static const D3D_FEATURE_LEVEL levels[1] = {D3D_FEATURE_LEVEL_11_0};
    D3D_FEATURE_LEVEL got = D3D_FEATURE_LEVEL_11_0;
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
    HRESULT hr = D3D11CreateDevice(adapter, D3D_DRIVER_TYPE_UNKNOWN, nullptr, flags, levels, 1,
                                   D3D11_SDK_VERSION, holder.device.ReleaseAndGetAddressOf(), &got,
                                   holder.context.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !holder.device || !holder.context) {
        char buffer[160];
        std::snprintf(buffer, sizeof(buffer), "D3D11CreateDevice(hardware) failed: 0x%08lX",
                      static_cast<unsigned long>(hr));
        error = buffer;
        return false;
    }
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = c.width;
    desc.Height = c.height;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.Usage = D3D11_USAGE_DEFAULT;
    desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
    desc.MiscFlags = D3D11_RESOURCE_MISC_SHARED;
    hr = holder.device->CreateTexture2D(&desc, nullptr, holder.texture.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !holder.texture) {
        char buffer[160];
        std::snprintf(buffer, sizeof(buffer), "CreateTexture2D(shared) failed: 0x%08lX",
                      static_cast<unsigned long>(hr));
        error = buffer;
        return false;
    }
    std::vector<uint8_t> bytes = bgra_bytes(c);
    holder.context->UpdateSubresource(holder.texture.Get(), 0, nullptr, bytes.data(),
                                      c.width * 4, 0);
    ComPtr<IDXGIResource> resource;
    hr = holder.texture.As(&resource);
    if (FAILED(hr) || !resource) {
        error = "IDXGIResource cast failed";
        return false;
    }
    hr = resource->GetSharedHandle(&holder.handle);
    if (FAILED(hr) || !holder.handle) {
        error = "GetSharedHandle failed";
        return false;
    }
    WinFrame *frame = new (std::nothrow) WinFrame();
    if (!frame) {
        error = "out of memory for WinFrame";
        return false;
    }
    frame->width = c.width;
    frame->height = c.height;
    frame->device = holder.device;
    frame->context = holder.context;
    frame->texture = holder.texture;
    frame->shared_handle = holder.handle;
    holder.frame = frame;
    return true;
}

uint64_t percentile(std::vector<uint64_t> &values, int p) {
    if (values.empty()) return 0;
    std::sort(values.begin(), values.end());
    size_t idx = static_cast<size_t>((static_cast<uint64_t>(p) * (values.size() - 1)) / 100);
    return values[idx];
}

bool bench_run(const char *name, int warmup, int iterations, const std::function<bool()> &op) {
    for (int i = 0; i < warmup; ++i) {
        if (!op()) {
            printf("bench-regions %s: warmup call %d failed\n", name, i);
            return false;
        }
    }
    std::vector<uint64_t> times;
    times.reserve(static_cast<size_t>(iterations));
    for (int i = 0; i < iterations; ++i) {
        uint64_t t0 = st_now_us();
        bool ok = op();
        uint64_t dt = st_now_us() - t0;
        if (!ok) {
            printf("bench-regions %s: call %d failed\n", name, i);
            return false;
        }
        times.push_back(dt);
    }
    uint64_t p50 = percentile(times, 50);
    uint64_t p95 = percentile(times, 95);
    printf("bench-regions %s: p50 %llu us, p95 %llu us (n=%d)\n", name,
           static_cast<unsigned long long>(p50), static_cast<unsigned long long>(p95), iterations);
    return true;
}

int run_bench(void) {
    const uint32_t W = 2400;
    const uint32_t H = 1600;
    printf("bench-regions %ux%u\n", W, H);
    ComPtr<IDXGIAdapter1> adapter;
    if (!pick_hardware_adapter(adapter)) {
        printf("bench-regions: expected a hardware DXGI adapter, got none (set SIDETAB_REGIONS_WARP=1 only for tests)\n");
        return 1;
    }
    DXGI_ADAPTER_DESC1 desc{};
    if (adapter && SUCCEEDED(adapter->GetDesc1(&desc))) {
        char name[256];
        int n = WideCharToMultiByte(CP_UTF8, 0, desc.Description, -1, name, sizeof(name), nullptr, nullptr);
        if (n > 0) printf("bench-regions adapter: %s\n", name);
    }
    Rng rng(0xc0ffeeu);
    Canvas base(W, H);
    for (uint32_t y = 0; y < H; ++y) {
        for (uint32_t x = 0; x < W; ++x) base.at(x, y) = value_from_rng(rng);
    }
    Canvas modified = base;
    for (int i = 0; i < 32; ++i) {
        uint32_t x = rng.next() % W;
        uint32_t y = rng.next() % H;
        modified.at(x, y) ^= 0x00204080u;
    }
    Canvas shifted(W, H);
    const int32_t shift_dy = 37;
    for (uint32_t y = 0; y < H; ++y) {
        for (uint32_t x = 0; x < W; ++x) {
            if (y >= static_cast<uint32_t>(shift_dy)) {
                shifted.at(x, y) = base.at(x, y - shift_dy);
            } else {
                shifted.at(x, y) = value_from_rng(rng);
            }
        }
    }
    GpuFrame base_gpu, modified_gpu, shifted_gpu;
    std::string error;
    bool shared_ok = create_shared_frame(adapter.Get(), base, base_gpu, error) &&
                     create_shared_frame(adapter.Get(), modified, modified_gpu, error) &&
                     create_shared_frame(adapter.Get(), shifted, shifted_gpu, error);
    StHandle base_cpu = 0, modified_cpu = 0, shifted_cpu = 0;
    if (!shared_ok) {
        printf("bench-regions: shared texture setup failed (%s); falling back to CPU upload frames\n",
               error.c_str());
        base_cpu = frame_from_canvas(base);
        modified_cpu = frame_from_canvas(modified);
        shifted_cpu = frame_from_canvas(shifted);
    }
    StHandle base_frame = shared_ok ? win_frame_handle(base_gpu.frame) : base_cpu;
    StHandle modified_frame = shared_ok ? win_frame_handle(modified_gpu.frame) : modified_cpu;
    StHandle shifted_frame = shared_ok ? win_frame_handle(shifted_gpu.frame) : shifted_cpu;
    if (!base_frame || !modified_frame || !shifted_frame) {
        printf("bench-regions: could not create frame handles\n");
        if (base_cpu) st_frame_release(base_cpu);
        if (modified_cpu) st_frame_release(modified_cpu);
        if (shifted_cpu) st_frame_release(shifted_cpu);
        return 1;
    }
    StHandle regions = st_regions_new(W, H);
    if (!regions) {
        printf("bench-regions: st_regions_new(%u,%u) expected a hardware device, got 0\n", W, H);
        if (base_cpu) st_frame_release(base_cpu);
        if (modified_cpu) st_frame_release(modified_cpu);
        if (shifted_cpu) st_frame_release(shifted_cpu);
        return 1;
    }
    StPixelRect full{0, 0, W, H};
    std::vector<uint32_t> bits(segment_words_of(W, H), 0);
    bool ok = true;
    uint64_t t0 = st_now_us();
    int32_t rc = st_regions_commit(regions, base_frame, &full, 1);
    (void)t0;
    if (rc != 1) {
        printf("bench-regions: initial commit expected 1, got %d\n", rc);
        ok = false;
    }

    std::vector<StPoint> probes = probes_in(full);
    std::vector<uint32_t> mismatch(bits.size(), 0);
    std::vector<StBlockCopy> copies;
    for (uint32_t i = 0; i < 8; ++i) {
        StBlockCopy c{};
        c.sx = 0;
        c.sy = i * 200;
        c.dx = 0;
        c.dy = i * 200;
        c.width = W;
        c.height = 200;
        copies.push_back(c);
    }
    std::vector<StPixelRect> pack_rects;
    for (uint32_t y = 0; y < H; y += 64) {
        StPixelRect r{};
        r.x = 0;
        r.y = y;
        r.width = W;
        r.height = (H - y) < 64 ? (H - y) : 64;
        pack_rects.push_back(r);
    }
    std::vector<uint8_t> packed(W * H * 3, 0);

    if (ok) {
        ok = bench_run("changed", 3, 40, [&]() -> bool {
            int32_t r = st_regions_changed(regions, modified_frame, bits.data(), bits.size());
            return r == static_cast<int32_t>(bits.size());
        }) && ok;
        ok = bench_run("changed_search", 3, 40, [&]() -> bool {
            int32_t shift[3] = {0, 0, 0};
            int32_t r = st_regions_changed_search(regions, shifted_frame, bits.data(), bits.size(), probes.data(),
                                                  probes.size(), 0, 0, 32, &full, shift, 3, mismatch.data(),
                                                  mismatch.size());
            return r == static_cast<int32_t>(bits.size()) && shift[1] == shift_dy;
        }) && ok;
        ok = bench_run("pack_full_canvas", 2, 10, [&]() -> bool {
            size_t r = st_regions_pack(regions, base_frame, pack_rects.data(), pack_rects.size(), nullptr, 0,
                                       packed.data(), packed.size());
            return r == packed.size();
        }) && ok;
        ok = bench_run("commit_full_canvas", 3, 20, [&]() -> bool {
            return st_regions_commit(regions, base_frame, &full, 1) == 1;
        }) && ok;
        ok = bench_run("apply_copies", 3, 20, [&]() -> bool {
            return st_regions_apply_copies(regions, copies.data(), copies.size()) == 1;
        }) && ok;
    }
    st_regions_free(regions);
    if (base_cpu) st_frame_release(base_cpu);
    if (modified_cpu) st_frame_release(modified_cpu);
    if (shifted_cpu) st_frame_release(shifted_cpu);
    return ok ? 0 : 1;
}

void test_shared_texture() {
    const uint32_t W = 321;
    const uint32_t H = 217;
    ComPtr<IDXGIAdapter1> adapter;
    bool have_adapter = pick_hardware_adapter(adapter);
    char env[8] = {};
    DWORD env_len = GetEnvironmentVariableA("SIDETAB_REGIONS_WARP", env, sizeof(env));
    bool allow_warp = env_len == 1 && env[0] == '1';
    if (!have_adapter && !allow_warp) {
        printf("[regions] shared texture test skipped: no hardware adapter and SIDETAB_REGIONS_WARP is not 1\n");
        return;
    }
    static const D3D_FEATURE_LEVEL levels[1] = {D3D_FEATURE_LEVEL_11_0};
    D3D_FEATURE_LEVEL got = D3D_FEATURE_LEVEL_11_0;
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    HRESULT hr;
    if (have_adapter) {
        hr = D3D11CreateDevice(adapter.Get(), D3D_DRIVER_TYPE_UNKNOWN, nullptr, flags, levels, 1,
                               D3D11_SDK_VERSION, device.GetAddressOf(), &got, context.GetAddressOf());
    } else {
        hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, flags, levels, 1,
                               D3D11_SDK_VERSION, device.GetAddressOf(), &got, context.GetAddressOf());
    }
    if (FAILED(hr) || !device || !context) {
        printf("[regions] shared texture test skipped: D3D11CreateDevice failed 0x%08lX\n",
               static_cast<unsigned long>(hr));
        return;
    }
    Canvas source(W, H);
    Rng rng(0x51f15e11u);
    for (size_t i = 0; i < source.px.size(); ++i) source.px[i] = value_from_rng(rng);
    std::vector<uint8_t> bytes = bgra_bytes(source);
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = W;
    desc.Height = H;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.Usage = D3D11_USAGE_DEFAULT;
    desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
    desc.MiscFlags = D3D11_RESOURCE_MISC_SHARED;
    ComPtr<ID3D11Texture2D> texture;
    hr = device->CreateTexture2D(&desc, nullptr, texture.GetAddressOf());
    if (FAILED(hr) || !texture) {
        printf("[regions] shared texture test skipped: CreateTexture2D(shared) failed 0x%08lX\n",
               static_cast<unsigned long>(hr));
        return;
    }
    context->UpdateSubresource(texture.Get(), 0, nullptr, bytes.data(), W * 4, 0);
    ComPtr<IDXGIResource> resource;
    hr = texture.As(&resource);
    HANDLE shared = nullptr;
    if (FAILED(hr) || !resource) {
        printf("[regions] shared texture test skipped: IDXGIResource cast failed 0x%08lX\n",
               static_cast<unsigned long>(hr));
        return;
    }
    hr = resource->GetSharedHandle(&shared);
    if (FAILED(hr) || !shared) {
        printf("[regions] shared texture test skipped: GetSharedHandle failed 0x%08lX\n",
               static_cast<unsigned long>(hr));
        return;
    }
    WinFrame *frame = new (std::nothrow) WinFrame();
    if (!frame) {
        failf("shared texture test: out of memory for WinFrame");
        return;
    }
    frame->width = W;
    frame->height = H;
    frame->device = device;
    frame->context = context;
    frame->texture = texture;
    frame->shared_handle = shared;
    StHandle regions = st_regions_new(W, H);
    if (!regions) {
        failf("shared texture test: st_regions_new expected non-zero, got 0");
        st_frame_release(win_frame_handle(frame));
        return;
    }
    Canvas black(W, H);
    std::vector<uint32_t> expected = cpu_changed(black, source);
    std::vector<uint32_t> actual(expected.size(), 0);
    uint64_t t0 = st_now_us();
    int32_t rc = st_regions_changed(regions, win_frame_handle(frame), actual.data(), actual.size());
    uint64_t elapsed = st_now_us() - t0;
    printf("[regions] shared texture changed %ux%u: %llu us\n", W, H,
           static_cast<unsigned long long>(elapsed));
    expect_i64("shared texture changed", static_cast<int64_t>(expected.size()), rc);
    compare_bits("shared texture changed bits", expected, actual);

    // Shared frame whose size differs from the canvas: the binding scales it to the canvas.
    const uint32_t SW = W - 37;
    const uint32_t SH = H - 29;
    Canvas smaller(SW, SH);
    for (size_t i = 0; i < smaller.px.size(); ++i) smaller.px[i] = value_from_rng(rng);
    std::vector<uint8_t> small_bytes = bgra_bytes(smaller);
    D3D11_TEXTURE2D_DESC small_desc = desc;
    small_desc.Width = SW;
    small_desc.Height = SH;
    ComPtr<ID3D11Texture2D> small_texture;
    hr = device->CreateTexture2D(&small_desc, nullptr, small_texture.GetAddressOf());
    if (FAILED(hr) || !small_texture) {
        printf("[regions] scaled shared texture test skipped: CreateTexture2D failed 0x%08lX\n",
               static_cast<unsigned long>(hr));
    } else {
        context->UpdateSubresource(small_texture.Get(), 0, nullptr, small_bytes.data(), SW * 4, 0);
        ComPtr<IDXGIResource> small_resource;
        hr = small_texture.As(&small_resource);
        HANDLE small_shared = nullptr;
        if (SUCCEEDED(hr) && small_resource) hr = small_resource->GetSharedHandle(&small_shared);
        if (FAILED(hr) || !small_shared) {
            printf("[regions] scaled shared texture test skipped: GetSharedHandle failed 0x%08lX\n",
                   static_cast<unsigned long>(hr));
        } else {
            WinFrame *small_frame = new (std::nothrow) WinFrame();
            if (!small_frame) {
                failf("scaled shared texture test: out of memory for WinFrame");
            } else {
                small_frame->width = SW;
                small_frame->height = SH;
                small_frame->device = device;
                small_frame->context = context;
                small_frame->texture = small_texture;
                small_frame->shared_handle = small_shared;
                Canvas resized = cpu_resize_bilinear(smaller, W, H);
                std::vector<uint32_t> small_expected = cpu_changed(black, resized);
                std::vector<uint32_t> small_actual(small_expected.size(), 0);
                t0 = st_now_us();
                int32_t small_rc = st_regions_changed(regions, win_frame_handle(small_frame),
                                                      small_actual.data(), small_actual.size());
                elapsed = st_now_us() - t0;
                printf("[regions] scaled shared texture changed %ux%u -> %ux%u: %llu us\n", SW, SH, W, H,
                       static_cast<unsigned long long>(elapsed));
                expect_i64("scaled shared texture changed", static_cast<int64_t>(small_expected.size()),
                           small_rc);
                compare_bits("scaled shared texture changed bits", small_expected, small_actual);
                st_frame_release(win_frame_handle(small_frame));
            }
        }
    }
    st_regions_free(regions);
    st_frame_release(win_frame_handle(frame));
    // Keep the texture and shared handle alive until the WinFrame is gone.
    (void)shared;
    (void)texture;
}

}  // namespace

// Called from main. Runs the correctness tests unless argv[1] is "bench-regions", in which case it
// runs the hardware bench and returns its exit code. Returns -1 to continue the normal self-test.
int selftest_regions(int argc, char **argv, bool *ok) {
    if (argc > 1 && argv[1] && std::strcmp(argv[1], "bench-regions") == 0) {
        return run_bench();
    }
    g_failures = 0;
    test_canvas(2400, 1600, "2400x1600");
    test_canvas(1280, 800, "1280x800");
    test_canvas(321, 217, "321x217");
    test_shared_texture();
    {
        // Bad sizes for st_regions_new.
        const uint32_t bad_w[4] = {0, 1, 100, 1};
        const uint32_t bad_h[4] = {0, 100, 1, 1};
        for (int i = 0; i < 4; ++i) {
            StHandle h = st_regions_new(bad_w[i], bad_h[i]);
            char what[64];
            std::snprintf(what, sizeof(what), "new %ux%u", bad_w[i], bad_h[i]);
            expect_i64(what, 0, h != 0 ? 1 : 0);
            if (h) st_regions_free(h);
        }
        st_regions_free(0);
    }
    if (g_failures == 0) printf("regions: ok\n");
    if (ok) *ok = (*ok && g_failures == 0);
    return -1;
}
