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

const uint64_t kHashPrime = 0x100000001B3ull;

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

uint64_t cpu_window_hash(const Canvas &c, uint32_t x, uint32_t y) {
    uint64_t h = 0;
    for (uint32_t k = 0; k < 64; ++k) {
        h = h * kHashPrime + static_cast<uint64_t>(c.at(x + k, y));
    }
    return h;
}

struct ProbeResult {
    std::vector<uint64_t> hashes;
    std::vector<uint32_t> uniform;
};

ProbeResult cpu_probe_hashes(const Canvas &c, const std::vector<StPoint> &points) {
    ProbeResult out;
    out.hashes.resize(points.size());
    out.uniform.resize(points.size());
    for (size_t i = 0; i < points.size(); ++i) {
        uint32_t x = points[i].x;
        uint32_t y = points[i].y;
        uint32_t first = c.at(x, y);
        uint64_t h = 0;
        uint32_t uniform = 1;
        for (uint32_t k = 0; k < 64; ++k) {
            uint32_t v = c.at(x + k, y);
            if (v != first) uniform = 0;
            h = h * kHashPrime + static_cast<uint64_t>(v);
        }
        out.hashes[i] = h;
        out.uniform[i] = uniform;
    }
    return out;
}

struct MatchList {
    int64_t total = 0;
    std::vector<StMatch> stored;
};

uint64_t lower_bound_u64(const std::vector<uint64_t> &sorted, uint64_t value) {
    size_t lo = 0;
    size_t hi = sorted.size();
    while (lo < hi) {
        size_t mid = (lo + hi) >> 1;
        if (sorted[mid] < value) {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    return static_cast<uint64_t>(lo);
}

MatchList cpu_reference_matches(const Canvas &reference, const std::vector<uint64_t> &sorted_hashes,
                                const StPixelRect &area, size_t cap) {
    MatchList result;
    if (sorted_hashes.empty() || area.width < 64 || area.height == 0) return result;
    if (area.x >= reference.width || area.y >= reference.height) return result;
    uint64_t available_w = static_cast<uint64_t>(reference.width) - area.x;
    uint64_t available_h = static_cast<uint64_t>(reference.height) - area.y;
    uint32_t area_w = area.width < available_w ? area.width : static_cast<uint32_t>(available_w);
    uint32_t area_h = area.height < available_h ? area.height : static_cast<uint32_t>(available_h);
    if (area_w < 64 || area_h == 0) return result;
    std::vector<StMatch> all;
    for (uint32_t gy = 0; gy < area_h; ++gy) {
        uint32_t y = area.y + gy;
        for (uint32_t gx = 0; gx + 64u <= area_w; ++gx) {
            uint32_t x = area.x + gx;
            uint64_t h = cpu_window_hash(reference, x, y);
            uint64_t pos = lower_bound_u64(sorted_hashes, h);
            if (pos < sorted_hashes.size() && sorted_hashes[pos] == h) {
                StMatch m{};
                m.x = static_cast<int32_t>(x);
                m.y = static_cast<int32_t>(y);
                m.probe = static_cast<int32_t>(pos);
                all.push_back(m);
            }
        }
    }
    result.total = static_cast<int64_t>(all.size());
    size_t limit = cap > 65536 ? 65536 : cap;
    result.stored.assign(all.begin(), all.begin() + std::min(all.size(), limit));
    return result;
}

bool match_less(const StMatch &a, const StMatch &b) {
    if (a.x != b.x) return a.x < b.x;
    if (a.y != b.y) return a.y < b.y;
    return a.probe < b.probe;
}

void sort_matches(std::vector<StMatch> &v) {
    std::sort(v.begin(), v.end(), match_less);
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
    uint64_t shift_us = 0, shift_calls = 0;
    uint64_t probe_us = 0, probe_calls = 0;
    uint64_t matches_us = 0, matches_calls = 0;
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

bool run_shift(StHandle regions, const Canvas &reference, const Canvas &current, int32_t dx,
               int32_t dy, const StPixelRect &area, const char *what, Timings &timing) {
    std::vector<uint32_t> expected = cpu_shift_mismatch(reference, current, dx, dy, area);
    std::vector<uint32_t> actual(expected.size(), 0xdeadbeefu);
    StHandle frame = frame_from_canvas(current);
    if (!frame) {
        failf("%s: st_frame_from_bgra expected non-zero, got 0", what);
        return false;
    }
    uint64_t t0 = st_now_us();
    int32_t rc = st_regions_shift_mismatch(regions, frame, dx, dy, &area, actual.data(), actual.size());
    uint64_t elapsed = st_now_us() - t0;
    add_timing(timing.shift_us, timing.shift_calls, elapsed);
    st_frame_release(frame);
    bool ok = expect_i64(what, static_cast<int64_t>(expected.size()), rc);
    ok = compare_bits(what, expected, actual) && ok;
    return ok;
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

    // Shifts in all four directions against the patterned reference.
    current = reference;
    const int32_t shifts[][2] = {{0, 37}, {0, -37}, {29, 0}, {-29, 0}, {13, -17}, {-11, 19}};
    for (size_t i = 0; i < sizeof(shifts) / sizeof(shifts[0]); ++i) {
        int32_t dx = shifts[i][0];
        int32_t dy = shifts[i][1];
        Canvas shifted(width, height);
        for (uint32_t y = 0; y < height; ++y) {
            for (uint32_t x = 0; x < width; ++x) {
                int64_t sx = static_cast<int64_t>(x) - dx;
                int64_t sy = static_cast<int64_t>(y) - dy;
                if (sx >= 0 && sy >= 0 && sx < static_cast<int64_t>(width) &&
                    sy < static_cast<int64_t>(height)) {
                    shifted.at(x, y) = reference.at(static_cast<uint32_t>(sx),
                                                   static_cast<uint32_t>(sy));
                } else {
                    uint32_t marker = pack_bgra(static_cast<uint8_t>(x), static_cast<uint8_t>(y),
                                                static_cast<uint8_t>(x ^ y), 255);
                    shifted.at(x, y) = marker;
                }
            }
        }
        char what[96];
        std::snprintf(what, sizeof(what), "shift (%d,%d) full", dx, dy);
        run_shift(regions, reference, shifted, dx, dy, full, what, timing);
        StPixelRect inner{17, 11, width > 140 ? static_cast<uint32_t>(width - 90) : width - 1,
                          height > 90 ? static_cast<uint32_t>(height - 70) : height - 1};
        if (inner.x < width && inner.y < height) {
            if (inner.x + inner.width > width) inner.width = width - inner.x;
            if (inner.y + inner.height > height) inner.height = height - inner.y;
            std::snprintf(what, sizeof(what), "shift (%d,%d) inner", dx, dy);
            run_shift(regions, reference, shifted, dx, dy, inner, what, timing);
        }
    }
    // Area clipping at the right and bottom edges.
    {
        StPixelRect clipped{width - 40, height - 30, 200, 100};
        run_shift(regions, reference, reference, 5, -7, clipped, "shift clipped area", timing);
        StPixelRect outside{width, height, 64, 64};
        run_shift(regions, reference, reference, 0, 0, outside, "shift outside area", timing);
        StPixelRect empty{0, 0, 0, 50};
        run_shift(regions, reference, reference, 0, 0, empty, "shift zero width area", timing);
    }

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

    // Probe hashes, including uniform rows.
    {
        Canvas probe_canvas = reference;
        uint32_t uniform_x = width > 70 ? 1 : 0;
        uint32_t uniform_y = height / 2;
        uint32_t uniform_value = pack_bgra(9, 8, 7, 6);
        for (uint32_t k = 0; k < 64 && uniform_x + k < width; ++k) {
            probe_canvas.at(uniform_x + k, uniform_y) = uniform_value;
        }
        std::vector<StPoint> points;
        StPoint p{};
        p.x = 0;
        p.y = 0;
        points.push_back(p);
        p.x = width - 64;
        p.y = 0;
        points.push_back(p);
        p.x = 0;
        p.y = height - 1;
        points.push_back(p);
        p.x = width - 64;
        p.y = height - 1;
        points.push_back(p);
        p.x = uniform_x;
        p.y = uniform_y;
        points.push_back(p);
        Rng prng(0x55aa1234u + width);
        for (int i = 0; i < 27; ++i) {
            StPoint q{};
            q.x = prng.next() % (width - 63);
            q.y = prng.next() % height;
            points.push_back(q);
        }
        ProbeResult expected = cpu_probe_hashes(probe_canvas, points);
        std::vector<uint64_t> hashes(points.size(), 0);
        std::vector<uint32_t> uniform(points.size(), 0);
        StHandle frame = frame_from_canvas(probe_canvas);
        t0 = st_now_us();
        int32_t rc = st_regions_probe_hashes(regions, frame, points.data(), points.size(),
                                             hashes.data(), hashes.size(), uniform.data(),
                                             uniform.size());
        add_timing(timing.probe_us, timing.probe_calls, st_now_us() - t0);
        st_frame_release(frame);
        expect_i64("probe_hashes", static_cast<int64_t>(points.size()), rc);
        for (size_t i = 0; i < points.size(); ++i) {
            if (hashes[i] != expected.hashes[i]) {
                printf("  probe hash %zu at %u,%u: expected 0x%016llx, got 0x%016llx\n", i,
                       points[i].x, points[i].y,
                       static_cast<unsigned long long>(expected.hashes[i]),
                       static_cast<unsigned long long>(hashes[i]));
                g_failures++;
            }
            if (uniform[i] != expected.uniform[i]) {
                printf("  probe uniform %zu at %u,%u: expected %u, got %u\n", i, points[i].x,
                       points[i].y, expected.uniform[i], uniform[i]);
                g_failures++;
            }
        }
        if (expected.uniform[4] != 1) {
            failf("test setup: uniform probe expected 1, got %u", expected.uniform[4]);
        }
        expect_u64("uniform probe flag", 1, uniform[4]);

        // CPU hash independent check for a single 64-pixel window: FNV-1a with h0=0.
        uint64_t direct = 0;
        for (uint32_t k = 0; k < 64; ++k) {
            direct = direct * kHashPrime + static_cast<uint64_t>(probe_canvas.at(k, 0));
        }
        expect_u64("cpu hash of first window", direct, expected.hashes[0]);
    }

    // Reference matches, matching hashes, clipping, and truncation.
    {
        StPixelRect area{0, 0, width > 384 ? 384u : width, height > 256 ? 256u : height};
        StPixelRect clipped{width > 110 ? width - 110 : 0, height > 70 ? height - 70 : 0, 300, 200};
        // Build sorted hashes from windows inside the tested areas so matches are present.
        std::vector<uint64_t> sorted;
        uint32_t area_h = area.height < height - area.y ? area.height : height - area.y;
        for (uint32_t i = 0; i < 12; ++i) {
            uint32_t x = area.x + (i * 37u) % (area.width - 63);
            uint32_t y = area.y + (i * 53u) % area_h;
            sorted.push_back(cpu_window_hash(reference, x, y));
        }
        for (uint32_t i = 0; i < 4; ++i) {
            uint32_t x = clipped.x + (i * 11u) % 47u;
            uint32_t y = clipped.y + (i * 17u) % (clipped.height < height - clipped.y ? clipped.height : height - clipped.y);
            sorted.push_back(cpu_window_hash(reference, x, y));
        }
        sorted.push_back(0x0123456789abcdefull);
        std::sort(sorted.begin(), sorted.end());
        sorted.erase(std::unique(sorted.begin(), sorted.end()), sorted.end());
        MatchList expected = cpu_reference_matches(reference, sorted, area, 1024);
        if (expected.total == 0) failf("test setup: expected at least one reference match in main area");
        std::vector<StMatch> out(1024);
        t0 = st_now_us();
        int64_t total = st_regions_reference_matches(regions, sorted.data(), sorted.size(), &area,
                                                     out.data(), out.size());
        add_timing(timing.matches_us, timing.matches_calls, st_now_us() - t0);
        expect_i64("reference_matches total", expected.total, total);
        if (total >= 0) {
            size_t stored = static_cast<size_t>(std::min<int64_t>(total, static_cast<int64_t>(out.size())));
            out.resize(stored);
            std::vector<StMatch> exp_sorted = expected.stored;
            exp_sorted.resize(stored);
            sort_matches(exp_sorted);
            sort_matches(out);
            if (exp_sorted.size() != out.size()) {
                failf("reference_matches stored: expected %zu, got %zu", exp_sorted.size(), out.size());
            } else {
                for (size_t i = 0; i < out.size(); ++i) {
                    if (match_less(exp_sorted[i], out[i]) || match_less(out[i], exp_sorted[i])) {
                        failf("reference_matches entry %zu: expected (%d,%d,probe %d), got (%d,%d,probe %d)",
                              i, exp_sorted[i].x, exp_sorted[i].y, exp_sorted[i].probe, out[i].x,
                              out[i].y, out[i].probe);
                        break;
                    }
                }
            }
        }
        // Clipped area near the right/bottom edge.
        MatchList clipped_expected = cpu_reference_matches(reference, sorted, clipped, 1024);
        if (clipped_expected.total == 0) failf("test setup: expected at least one reference match in clipped area");
        std::vector<StMatch> clipped_out(1024);
        t0 = st_now_us();
        int64_t clipped_total = st_regions_reference_matches(regions, sorted.data(), sorted.size(),
                                                             &clipped, clipped_out.data(),
                                                             clipped_out.size());
        add_timing(timing.matches_us, timing.matches_calls, st_now_us() - t0);
        expect_i64("reference_matches clipped total", clipped_expected.total, clipped_total);

        // More matches than the output holds: a constant reference gives many matches.
        Canvas uniform_ref(width, height);
        for (size_t i = 0; i < uniform_ref.px.size(); ++i) uniform_ref.px[i] = pack_bgra(3, 4, 5, 6);
        StHandle uniform_frame = frame_from_canvas(uniform_ref);
        t0 = st_now_us();
        int32_t u_rc = st_regions_commit(regions, uniform_frame, &full, 1);
        add_timing(timing.commit_us, timing.commit_calls, st_now_us() - t0);
        st_frame_release(uniform_frame);
        expect_i64("uniform reference commit", 1, u_rc);
        uint64_t uniform_hash = cpu_window_hash(uniform_ref, 0, 0);
        std::vector<uint64_t> one{uniform_hash};
        StPixelRect small_area{0, 0, width > 130 ? 130u : width, height > 20 ? 20u : height};
        MatchList many_expected = cpu_reference_matches(uniform_ref, one, small_area, 5);
        std::vector<StMatch> many_out(5);
        t0 = st_now_us();
        int64_t many_total = st_regions_reference_matches(regions, one.data(), 1, &small_area,
                                                          many_out.data(), many_out.size());
        add_timing(timing.matches_us, timing.matches_calls, st_now_us() - t0);
        expect_i64("reference_matches many total", many_expected.total, many_total);
        if (many_total > 5) {
            MatchList all_expected =
                cpu_reference_matches(uniform_ref, one, small_area, static_cast<size_t>(many_expected.total));
            for (size_t i = 0; i < many_out.size(); ++i) {
                bool found = false;
                for (size_t j = 0; j < all_expected.stored.size(); ++j) {
                    if (many_out[i].x == all_expected.stored[j].x &&
                        many_out[i].y == all_expected.stored[j].y &&
                        many_out[i].probe == all_expected.stored[j].probe) {
                        found = true;
                        break;
                    }
                }
                if (!found) {
                    failf("reference_matches truncated entry %zu (%d,%d,%d) is not in the full expected match set (%lld entries)",
                          i, many_out[i].x, many_out[i].y, many_out[i].probe,
                          static_cast<long long>(all_expected.total));
                    break;
                }
            }
            for (size_t i = 0; i < many_out.size(); ++i) {
                for (size_t j = i + 1; j < many_out.size(); ++j) {
                    if (many_out[i].x == many_out[j].x && many_out[i].y == many_out[j].y &&
                        many_out[i].probe == many_out[j].probe) {
                        failf("reference_matches truncated entries %zu and %zu duplicate (%d,%d,%d)", i, j,
                              many_out[i].x, many_out[i].y, many_out[i].probe);
                    }
                }
            }
        } else {
            failf("test setup: expected more matches than 5, got %lld", static_cast<long long>(many_total));
        }
        // cap 0 with null output still reports the total.
        t0 = st_now_us();
        int64_t zero_cap = st_regions_reference_matches(regions, one.data(), 1, &small_area, nullptr, 0);
        add_timing(timing.matches_us, timing.matches_calls, st_now_us() - t0);
        expect_i64("reference_matches cap 0 total", many_expected.total, zero_cap);

        // Restore patterned reference for pack/commit.
        t0 = st_now_us();
        u_rc = st_regions_commit(regions, base_frame, &full, 1);
        add_timing(timing.commit_us, timing.commit_calls, st_now_us() - t0);
        expect_i64("restore patterned reference", 1, u_rc);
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
        expect_i64("null handle shift", 0,
                   st_regions_shift_mismatch(0, black_frame, 0, 0, &full, bits.data(), bits.size()));
        StPoint point{0, 0};
        uint64_t hash = 0;
        uint32_t uniform = 0;
        expect_i64("null handle probe", 0,
                   st_regions_probe_hashes(0, black_frame, &point, 1, &hash, 1, &uniform, 1));
        expect_i64("null handle matches", -1,
                   st_regions_reference_matches(0, nullptr, 0, &full, nullptr, 0));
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

        expect_i64("shift null bits", 0,
                   st_regions_shift_mismatch(regions, black_frame, 0, 0, &full, nullptr, needed));
        expect_i64("shift null area", 0,
                   st_regions_shift_mismatch(regions, black_frame, 0, 0, nullptr, bits.data(), needed));
        StPixelRect zero_area{0, 0, 0, 10};
        bits.assign(needed, 0xa1b2c3d4u);
        expect_i64("shift zero area", static_cast<int64_t>(needed),
                   st_regions_shift_mismatch(regions, black_frame, 0, 0, &zero_area, bits.data(), needed));
        compare_bits("shift zero area bits", std::vector<uint32_t>(needed, 0), bits);
        bits.assign(needed, 0xa1b2c3d4u);
        expect_i64("shift null frame", static_cast<int64_t>(needed),
                   st_regions_shift_mismatch(regions, 0, 0, 0, &full, bits.data(), needed));
        compare_bits("shift null frame bits", expected_all, bits);
        // Extreme shift must not read outside the reference.
        {
            StHandle ref_frame = frame_from_canvas(Canvas(width, height));
            std::vector<uint32_t> extreme_expected(needed, 0xffffffffu);
            mask_segment_words(width, height, extreme_expected);
            bits.assign(needed, 0xa1b2c3d4u);
            int32_t dx = -2147483647;
            expect_i64("shift extreme", static_cast<int64_t>(needed),
                       st_regions_shift_mismatch(regions, ref_frame, dx, 0, &full, bits.data(), needed));
            compare_bits("shift extreme bits", extreme_expected, bits);
            st_frame_release(ref_frame);
        }

        expect_i64("probe count 0", 0,
                   st_regions_probe_hashes(regions, black_frame, nullptr, 0, nullptr, 0, nullptr, 0));
        std::vector<StPoint> too_many(513, StPoint{0, 0});
        expect_i64("probe count 513", 0,
                   st_regions_probe_hashes(regions, black_frame, too_many.data(), too_many.size(),
                                           nullptr, 0, nullptr, 0));
        expect_i64("probe small caps", 1,
                   st_regions_probe_hashes(regions, black_frame, &point, 1, nullptr, 0, nullptr, 0));
        expect_i64("probe null points", 0,
                   st_regions_probe_hashes(regions, black_frame, nullptr, 1, &hash, 1, &uniform, 1));
        StPoint bad_point{width - 63, 0};
        expect_i64("probe point outside", 0,
                   st_regions_probe_hashes(regions, black_frame, &bad_point, 1, &hash, 1, &uniform, 1));
        bad_point.x = 0;
        bad_point.y = height;
        expect_i64("probe point y outside", 0,
                   st_regions_probe_hashes(regions, black_frame, &bad_point, 1, &hash, 1, &uniform, 1));
        expect_i64("probe null frame", 0,
                   st_regions_probe_hashes(regions, 0, &point, 1, &hash, 1, &uniform, 1));

        expect_i64("matches null area", -1,
                   st_regions_reference_matches(regions, nullptr, 0, nullptr, nullptr, 0));
        uint64_t one_hash = 0;
        expect_i64("matches null hashes", -1,
                   st_regions_reference_matches(regions, nullptr, 1, &full, nullptr, 0));
        StMatch match_out{};
        expect_i64("matches null out", -1,
                   st_regions_reference_matches(regions, &one_hash, 1, &full, nullptr, 1));
        std::vector<uint64_t> too_many_hashes(513, 0);
        expect_i64("matches count 513", -1,
                   st_regions_reference_matches(regions, too_many_hashes.data(),
                                                too_many_hashes.size(), &full, &match_out, 1));
        expect_i64("matches zero count", 0,
                   st_regions_reference_matches(regions, nullptr, 0, &full, nullptr, 0));
        StPixelRect narrow{0, 0, 63, 64};
        expect_i64("matches narrow area", 0,
                   st_regions_reference_matches(regions, &one_hash, 1, &narrow, &match_out, 1));
        StPixelRect outside_area{width, height, 64, 64};
        expect_i64("matches outside area", 0,
                   st_regions_reference_matches(regions, &one_hash, 1, &outside_area, &match_out, 1));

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
    if (timing.shift_calls) printf(" shift %.1f us/call (%llu)", static_cast<double>(timing.shift_us) / timing.shift_calls, static_cast<unsigned long long>(timing.shift_calls));
    if (timing.probe_calls) printf(" probe %.1f us/call (%llu)", static_cast<double>(timing.probe_us) / timing.probe_calls, static_cast<unsigned long long>(timing.probe_calls));
    if (timing.matches_calls) printf(" matches %.1f us/call (%llu)", static_cast<double>(timing.matches_us) / timing.matches_calls, static_cast<unsigned long long>(timing.matches_calls));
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

    std::vector<StPoint> points;
    for (int i = 0; i < 512; ++i) {
        StPoint p{};
        p.x = rng.next() % (W - 63);
        p.y = rng.next() % H;
        points.push_back(p);
    }
    std::vector<uint64_t> hashes(512);
    std::vector<uint32_t> uniforms(512);
    std::vector<uint64_t> sorted;
    for (int i = 0; i < 32; ++i) {
        uint32_t x = rng.next() % (W - 63);
        uint32_t y = rng.next() % H;
        sorted.push_back(cpu_window_hash(base, x, y));
    }
    std::sort(sorted.begin(), sorted.end());
    sorted.erase(std::unique(sorted.begin(), sorted.end()), sorted.end());
    std::vector<StMatch> matches(4096);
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
        ok = bench_run("shift_mismatch", 3, 20, [&]() -> bool {
            int32_t r = st_regions_shift_mismatch(regions, shifted_frame, 0, shift_dy, &full, bits.data(),
                                                  bits.size());
            return r == static_cast<int32_t>(bits.size());
        }) && ok;
        ok = bench_run("probe_hashes", 3, 40, [&]() -> bool {
            int32_t r = st_regions_probe_hashes(regions, base_frame, points.data(), points.size(),
                                                hashes.data(), hashes.size(), uniforms.data(), uniforms.size());
            return r == static_cast<int32_t>(points.size());
        }) && ok;
        ok = bench_run("reference_matches", 2, 10, [&]() -> bool {
            int64_t r = st_regions_reference_matches(regions, sorted.data(), sorted.size(), &full,
                                                     matches.data(), matches.size());
            return r >= 0;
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
