// Runs the Windows bindings that need no display, driver or pointer. CI builds and runs it.
#include "../platform.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <dbghelp.h>

#include <cstdio>
#include <cstring>
#include <string>
#include <utility>
#include <vector>

static void begin_test(const char *name) {
    printf("[test] %s\n", name);
    fflush(stdout);
}

static void format_address(char *out, size_t cap, uintptr_t address) {
    HMODULE module = nullptr;
    if (GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                           reinterpret_cast<LPCWSTR>(address), &module) &&
        module) {
        wchar_t path[MAX_PATH];
        DWORD len = GetModuleFileNameW(module, path, MAX_PATH);
        if (len > 0 && len < MAX_PATH) {
            const wchar_t *base = path;
            for (DWORD i = 0; i < len; ++i) {
                if (path[i] == L'\\' || path[i] == L'/') base = path + i + 1;
            }
            char name[MAX_PATH * 3];
            if (WideCharToMultiByte(CP_UTF8, 0, base, -1, name, sizeof(name), nullptr, nullptr) > 0) {
                snprintf(out, cap, "%s+0x%llX", name,
                         static_cast<unsigned long long>(address - reinterpret_cast<uintptr_t>(module)));
                return;
            }
        }
    }
    snprintf(out, cap, "0x%llX", static_cast<unsigned long long>(address));
}

static void print_symbol(uintptr_t address) {
    static bool tried = false;
    static bool ready = false;
    if (!tried) {
        tried = true;
        SymSetOptions(SYMOPT_UNDNAME | SYMOPT_DEFERRED_LOADS | SYMOPT_LOAD_LINES);
        ready = SymInitialize(GetCurrentProcess(), nullptr, TRUE) != FALSE;
    }
    if (!ready) return;
    struct SymBuffer {
        SYMBOL_INFO info;
        char name[256];
    };
    SymBuffer buffer;
    memset(&buffer, 0, sizeof(buffer));
    buffer.info.SizeOfStruct = sizeof(SYMBOL_INFO);
    buffer.info.MaxNameLen = sizeof(buffer.name) - 1;
    DWORD64 displacement = 0;
    if (SymFromAddr(GetCurrentProcess(), static_cast<DWORD64>(address), &displacement, &buffer.info)) {
        fprintf(stderr, " (%s+0x%llX)", buffer.info.Name,
                static_cast<unsigned long long>(displacement));
    }
    IMAGEHLP_LINE64 line;
    memset(&line, 0, sizeof(line));
    line.SizeOfStruct = sizeof(line);
    DWORD line_displacement = 0;
    if (SymGetLineFromAddr64(GetCurrentProcess(), static_cast<DWORD64>(address), &line_displacement, &line)) {
        fprintf(stderr, " [%s:%lu]", line.FileName, static_cast<unsigned long>(line.LineNumber));
    }
}

static LONG WINAPI crash_handler(EXCEPTION_POINTERS *info) {
    fflush(stdout);
    DWORD code = 0;
    uintptr_t fault = 0;
    if (info && info->ExceptionRecord) {
        code = info->ExceptionRecord->ExceptionCode;
        fault = reinterpret_cast<uintptr_t>(info->ExceptionRecord->ExceptionAddress);
        if (info->ExceptionRecord->NumberParameters >= 2 &&
            code == EXCEPTION_ACCESS_VIOLATION) {
            fprintf(stderr, "[crash] access violation %s at 0x%llX\n",
                    info->ExceptionRecord->ExceptionInformation[0] == 0 ? "read" : "write",
                    static_cast<unsigned long long>(info->ExceptionRecord->ExceptionInformation[1]));
        }
    }
    char buffer[512];
    format_address(buffer, sizeof(buffer), fault);
    fprintf(stderr, "[crash] exception=0x%08lX fault=%s", static_cast<unsigned long>(code), buffer);
    print_symbol(fault);
    fprintf(stderr, "\n");
    void *frames[16];
    USHORT count = CaptureStackBackTrace(0, 16, frames, nullptr);
    for (USHORT i = 0; i < count && i < 12; ++i) {
        uintptr_t address = reinterpret_cast<uintptr_t>(frames[i]);
        format_address(buffer, sizeof(buffer), address);
        fprintf(stderr, "[crash] stack[%u]=%s", static_cast<unsigned>(i), buffer);
        print_symbol(address);
        fprintf(stderr, "\n");
    }
    fflush(stderr);
    return EXCEPTION_EXECUTE_HANDLER;
}

// Defined in selftest_regions.cpp. Returns -1 for normal mode, or the bench exit code.
int selftest_regions(int argc, char **argv, bool *ok);

static bool check(const char *name, bool ok) {
    printf("%s: %s\n", name, ok ? "ok" : "FAIL");
    return ok;
}

static bool expect_u64(const char *name, uint64_t expected, uint64_t actual) {
    if (expected == actual) return true;
    printf("  %s: expected %llu, got %llu\n", name, static_cast<unsigned long long>(expected),
           static_cast<unsigned long long>(actual));
    return false;
}

static bool exercise_crypto(void) {
    uint8_t random_bytes[32];
    if (!st_random(random_bytes, sizeof(random_bytes))) return false;
    uint8_t private_a[32], public_a[65];
    uint8_t private_b[32], public_b[65];
    if (!st_p256_generate(private_a, sizeof(private_a), public_a, sizeof(public_a))) return false;
    if (!st_p256_generate(private_b, sizeof(private_b), public_b, sizeof(public_b))) return false;
    uint8_t derived_b[65];
    if (!st_p256_public(private_b, sizeof(private_b), derived_b, sizeof(derived_b))) return false;
    if (memcmp(derived_b, public_b, 65) != 0) return false;

    uint8_t scalar_one[32] = {0};
    scalar_one[31] = 1;
    static const uint8_t generator[65] = {
        0x04, 0x6b, 0x17, 0xd1, 0xf2, 0xe1, 0x2c, 0x42, 0x47, 0xf8, 0xbc, 0xe6, 0xe5, 0x63, 0xa4, 0x40,
        0xf2, 0x77, 0x03, 0x7d, 0x81, 0x2d, 0xeb, 0x33, 0xa0, 0xf4, 0xa1, 0x39, 0x45, 0xd8, 0x98, 0xc2,
        0x96, 0x4f, 0xe3, 0x42, 0xe2, 0xfe, 0x1a, 0x7f, 0x9b, 0x8e, 0xe7, 0xeb, 0x4a, 0x7c, 0x0f, 0x9e,
        0x16, 0x2b, 0xce, 0x33, 0x57, 0x6b, 0x31, 0x5e, 0xce, 0xcb, 0xb6, 0x40, 0x68, 0x37, 0xbf, 0x51,
        0xf5};
    uint8_t public_one[65];
    if (!st_p256_public(scalar_one, sizeof(scalar_one), public_one, sizeof(public_one))) return false;
    if (memcmp(public_one, generator, 65) != 0) return false;

    uint8_t secret_ab[32], secret_ba[32], secret_one_two[32];
    if (!st_p256_shared(private_a, 32, public_b, 65, secret_ab, 32)) return false;
    if (!st_p256_shared(private_b, 32, public_a, 65, secret_ba, 32)) return false;
    if (memcmp(secret_ab, secret_ba, 32) != 0) return false;
    if (!st_p256_shared(scalar_one, 32, public_b, 65, secret_one_two, 32)) return false;
    if (memcmp(secret_one_two, secret_ab, 32) == 0) return false;

    uint8_t key[32];
    if (!st_random(key, sizeof(key))) return false;
    StHandle cipher = st_cipher_new(key, sizeof(key));
    if (!cipher) return false;
    static const uint8_t nonce[12] = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12};
    static const uint8_t aad[5] = {0x11, 0, 0, 0, 0};
    static const uint8_t plain[] = "hello sidetab";
    uint8_t sealed[sizeof(plain) - 1 + 16];
    uint8_t opened[sizeof(plain) - 1];
    bool ok = st_cipher_seal(cipher, nonce, sizeof(nonce), aad, sizeof(aad), plain, sizeof(plain) - 1,
        sealed, sizeof(sealed)) != 0;
    ok = ok && st_cipher_open(cipher, nonce, sizeof(nonce), aad, sizeof(aad), sealed, sizeof(sealed),
        opened, sizeof(opened)) != 0;
    ok = ok && memcmp(opened, plain, sizeof(plain) - 1) == 0;
    sealed[0] ^= 1;
    ok = ok && st_cipher_open(cipher, nonce, sizeof(nonce), aad, sizeof(aad), sealed, sizeof(sealed),
        opened, sizeof(opened)) == 0;
    st_cipher_free(cipher);
    return ok;
}

static int exercise_frames(void) {
    uint8_t pixels[4 * 3 * 4];
    for (size_t i = 0; i < sizeof(pixels); ++i) pixels[i] = static_cast<uint8_t>(i);
    StRect dirty{};
    dirty.x = 1;
    dirty.y = 1;
    dirty.width = 2;
    dirty.height = 2;
    StHandle frame = st_frame_from_bgra(pixels, sizeof(pixels), 4, 3, &dirty, 1);
    if (!frame) return 1;
    StFrameInfo info{};
    if (!st_frame_info(frame, &info)) return 2;
    if (info.width != 4 || info.height != 3 || info.format != ST_FORMAT_BGRA || info.dirty_count != 1) return 3;
    StRect got{};
    if (st_frame_dirty(frame, &got, 1) != 1 || got.x != 1 || got.width != 2) return 4;
    uint8_t read[2 * 2 * 4];
    StPixelRect rect{1, 1, 2, 2};
    if (!st_frame_read(frame, 0, &rect, read, sizeof(read))) return 5;
    if (std::memcmp(read, pixels + (1 * 4 + 1) * 4, 2 * 4) != 0) return 6;
    if (std::memcmp(read + 2 * 4, pixels + (2 * 4 + 1) * 4, 2 * 4) != 0) return 7;
    uint32_t xs[2] = {0, 3};
    uint32_t ys[2] = {0, 2};
    uint8_t sample[2 * 2 * 4];
    if (!st_frame_sample(frame, xs, 2, ys, 2, sample, sizeof(sample))) return 8;
    if (std::memcmp(sample, pixels, 4) != 0) return 9;
    if (std::memcmp(sample + 12, pixels + 2 * 16 + 3 * 4, 4) != 0) return 10;
    StHandle other = st_frame_from_bgra(pixels, sizeof(pixels), 4, 3, nullptr, 0);
    if (!other) return 11;
    if (!st_frame_rect_equal(frame, other, &rect)) return 12;
    if (!st_frame_info(other, &info) || info.dirty_count != 0) return 13;
    pixels[(1 * 4 + 1) * 4] ^= 0xff;
    StHandle changed = st_frame_from_bgra(pixels, sizeof(pixels), 4, 3, nullptr, 0);
    if (!changed) return 14;
    if (st_frame_rect_equal(frame, changed, &rect)) return 15;
    st_frame_retain(frame);
    st_frame_release(frame);
    st_frame_release(frame);
    st_frame_release(other);
    st_frame_release(changed);

    StCaptureConfig bad{};
    if (st_capture_start(0, 0, nullptr) != 0) return 16;
    if (st_capture_start(0, 0, &bad) != 0) return 17;
    st_capture_still(0, 7);
    st_capture_stop(0);
    return 0;
}

// ---- Encoder tests -----------------------------------------------------------------------------

struct TestEvent {
    uint32_t kind = 0;
    uint32_t source = 0;
    uint64_t a = 0;
    uint64_t b = 0;
    uint64_t c = 0;
    std::vector<uint8_t> bytes;
};

static StHandle make_test_frame(uint32_t width, uint32_t height, uint32_t seed) {
    size_t bytes = static_cast<size_t>(width) * height * 4;
    std::vector<uint8_t> pixels(bytes);
    uint32_t state = seed * 2654435761u + 12345u;
    for (size_t i = 0; i + 3 < bytes; i += 4) {
        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;
        pixels[i] = static_cast<uint8_t>(state);
        pixels[i + 1] = static_cast<uint8_t>(state >> 8);
        pixels[i + 2] = static_cast<uint8_t>(state >> 16);
        pixels[i + 3] = 255;
    }
    return st_frame_from_bgra(pixels.data(), pixels.size(), width, height, nullptr, 0);
}

static bool read_event(StHandle queue, int64_t timeout_us, TestEvent &event) {
    StEvent raw;
    if (!st_queue_wait(queue, &raw, timeout_us)) return false;
    event = TestEvent{};
    event.kind = raw.kind;
    event.source = raw.source;
    event.a = raw.a;
    event.b = raw.b;
    event.c = raw.c;
    if (raw.handle) {
        if (raw.kind == ST_EVENT_SAMPLE) {
            size_t len = st_bytes_len(raw.handle);
            event.bytes.resize(len);
            if (len) st_bytes_read(raw.handle, event.bytes.data(), len);
        }
        st_bytes_free(raw.handle);
    }
    return true;
}

static void drain_events(StHandle queue, std::vector<TestEvent> &events) {
    TestEvent event;
    while (read_event(queue, 0, event)) events.push_back(std::move(event));
}

static void split_nals(const std::vector<uint8_t> &data, std::vector<std::pair<size_t, size_t>> &nals) {
    nals.clear();
    std::vector<std::pair<size_t, size_t>> starts;
    size_t i = 0;
    while (i + 2 < data.size()) {
        if (data[i] == 0 && data[i + 1] == 0) {
            if (data[i + 2] == 1) {
                starts.push_back(std::make_pair(i, i + 3));
                i += 3;
                continue;
            } else if (i + 3 < data.size() && data[i + 2] == 0 && data[i + 3] == 1) {
                starts.push_back(std::make_pair(i, i + 4));
                i += 4;
                continue;
            }
        }
        i++;
    }
    for (size_t idx = 0; idx < starts.size(); idx++) {
        size_t start = starts[idx].second;
        size_t end = idx + 1 < starts.size() ? starts[idx + 1].first : data.size();
        if (start < end) nals.push_back(std::make_pair(start, end));
    }
}

static std::string nal_types_string(const std::vector<uint8_t> &data) {
    std::vector<std::pair<size_t, size_t>> nals;
    split_nals(data, nals);
    std::string out;
    char part[16];
    for (size_t i = 0; i < nals.size(); i++) {
        if (i) out += ",";
        snprintf(part, sizeof(part), "%u", static_cast<unsigned>(data[nals[i].first] & 0x1f));
        out += part;
    }
    return out;
}

static bool keyframe_starts_sps_pps(const std::vector<uint8_t> &data) {
    std::vector<std::pair<size_t, size_t>> nals;
    split_nals(data, nals);
    if (nals.size() < 3) return false;
    if ((data[nals[0].first] & 0x1f) != 7) return false;
    if ((data[nals[1].first] & 0x1f) != 8) return false;
    for (size_t i = 0; i < nals.size(); i++) {
        if ((data[nals[i].first] & 0x1f) == 5) return true;
    }
    return false;
}

struct BitReader {
    const uint8_t *data = nullptr;
    size_t len = 0;
    size_t bit = 0;
};

static bool read_bits(BitReader &br, int count, uint32_t &out) {
    out = 0;
    for (int i = 0; i < count; i++) {
        if (br.bit >= br.len * 8) return false;
        uint8_t byte = br.data[br.bit / 8];
        int shift = 7 - static_cast<int>(br.bit % 8);
        out = (out << 1) | ((byte >> shift) & 1u);
        br.bit++;
    }
    return true;
}

static bool read_ue(BitReader &br, uint32_t &out) {
    uint32_t zeros = 0;
    for (;;) {
        uint32_t bit = 0;
        if (!read_bits(br, 1, bit)) return false;
        if (bit) break;
        zeros++;
        if (zeros > 31) return false;
    }
    uint32_t suffix = 0;
    for (uint32_t i = 0; i < zeros; i++) {
        uint32_t bit = 0;
        if (!read_bits(br, 1, bit)) return false;
        suffix = (suffix << 1) | bit;
    }
    out = (zeros == 0) ? 0 : ((1u << zeros) - 1u) + suffix;
    return true;
}

static bool read_se(BitReader &br, int32_t &out) {
    uint32_t code = 0;
    if (!read_ue(br, code)) return false;
    if (code & 1u) {
        out = static_cast<int32_t>((code + 1u) / 2u);
    } else {
        out = -static_cast<int32_t>(code / 2u);
    }
    return true;
}

static bool parse_sps_dimensions(const std::vector<uint8_t> &annexb, uint32_t &width, uint32_t &height,
                                 std::string &error) {
    std::vector<std::pair<size_t, size_t>> nals;
    split_nals(annexb, nals);
    const uint8_t *sps = nullptr;
    size_t sps_len = 0;
    for (size_t i = 0; i < nals.size(); i++) {
        if ((annexb[nals[i].first] & 0x1f) == 7) {
            sps = annexb.data() + nals[i].first;
            sps_len = nals[i].second - nals[i].first;
            break;
        }
    }
    if (!sps || sps_len < 4) {
        error = "no SPS NAL";
        return false;
    }
    std::vector<uint8_t> rbsp;
    rbsp.reserve(sps_len);
    int zeros = 0;
    for (size_t i = 1; i < sps_len; i++) {
        uint8_t b = sps[i];
        if (zeros >= 2 && b == 3) {
            zeros = 0;
            continue;
        }
        rbsp.push_back(b);
        zeros = b == 0 ? zeros + 1 : 0;
    }
    BitReader br;
    br.data = rbsp.data();
    br.len = rbsp.size();
    uint32_t profile_idc = 0, constraints = 0, level_idc = 0, sps_id = 0;
    if (!read_bits(br, 8, profile_idc) || !read_bits(br, 8, constraints) || !read_bits(br, 8, level_idc) ||
        !read_ue(br, sps_id)) {
        error = "truncated SPS header";
        return false;
    }
    bool high = profile_idc == 100 || profile_idc == 110 || profile_idc == 122 || profile_idc == 244 ||
                profile_idc == 44 || profile_idc == 83 || profile_idc == 86 || profile_idc == 118 ||
                profile_idc == 128 || profile_idc == 138 || profile_idc == 139 || profile_idc == 134 ||
                profile_idc == 135;
    uint32_t chroma_format_idc = 1;
    if (high) {
        if (!read_ue(br, chroma_format_idc)) {
            error = "truncated SPS chroma";
            return false;
        }
        if (chroma_format_idc == 3) {
            uint32_t separate = 0;
            if (!read_bits(br, 1, separate)) {
                error = "truncated SPS separate colour plane";
                return false;
            }
        }
        uint32_t value = 0;
        if (!read_ue(br, value) || !read_ue(br, value)) {
            error = "truncated SPS bit depth";
            return false;
        }
        uint32_t flag = 0;
        if (!read_bits(br, 1, flag)) {
            error = "truncated SPS bypass flag";
            return false;
        }
        if (!read_bits(br, 1, flag)) {
            error = "truncated SPS scaling flag";
            return false;
        }
        if (flag) {
            error = "SPS scaling matrix not supported";
            return false;
        }
    }
    uint32_t value = 0;
    if (!read_ue(br, value)) {
        error = "truncated SPS frame_num";
        return false;
    }
    uint32_t poc_type = 0;
    if (!read_ue(br, poc_type)) {
        error = "truncated SPS poc type";
        return false;
    }
    if (poc_type == 0) {
        if (!read_ue(br, value)) {
            error = "truncated SPS poc lsb";
            return false;
        }
    } else if (poc_type == 1) {
        uint32_t flag = 0;
        int32_t offset = 0;
        uint32_t cycle = 0;
        if (!read_bits(br, 1, flag) || !read_se(br, offset) || !read_se(br, offset) || !read_ue(br, cycle)) {
            error = "truncated SPS poc type 1";
            return false;
        }
        for (uint32_t i = 0; i < cycle; i++) {
            if (!read_se(br, offset)) {
                error = "truncated SPS poc cycle";
                return false;
            }
        }
    }
    if (!read_ue(br, value)) {
        error = "truncated SPS reference frames";
        return false;
    }
    if (!read_bits(br, 1, value)) {
        error = "truncated SPS gaps flag";
        return false;
    }
    uint32_t pic_width_in_mbs_minus1 = 0;
    uint32_t pic_height_in_map_units_minus1 = 0;
    if (!read_ue(br, pic_width_in_mbs_minus1) || !read_ue(br, pic_height_in_map_units_minus1)) {
        error = "truncated SPS dimensions";
        return false;
    }
    uint32_t frame_mbs_only_flag = 0;
    if (!read_bits(br, 1, frame_mbs_only_flag)) {
        error = "truncated SPS frame_mbs_only";
        return false;
    }
    if (!frame_mbs_only_flag) {
        if (!read_bits(br, 1, value)) {
            error = "truncated SPS mb_adaptive";
            return false;
        }
    }
    uint32_t crop_left = 0, crop_right = 0, crop_top = 0, crop_bottom = 0;
    if (!read_bits(br, 1, value)) {
        error = "truncated SPS direct_8x8";
        return false;
    }
    uint32_t crop_flag = 0;
    if (!read_bits(br, 1, crop_flag)) {
        error = "truncated SPS crop flag";
        return false;
    }
    if (crop_flag) {
        if (!read_ue(br, crop_left) || !read_ue(br, crop_right) || !read_ue(br, crop_top) ||
            !read_ue(br, crop_bottom)) {
            error = "truncated SPS crop offsets";
            return false;
        }
    }
    uint32_t sub_width = 1, sub_height = 1;
    if (chroma_format_idc == 1) {
        sub_width = 2;
        sub_height = 2;
    } else if (chroma_format_idc == 2) {
        sub_width = 2;
        sub_height = 1;
    }
    uint32_t crop_unit_x = chroma_format_idc == 0 ? 1 : sub_width;
    uint32_t crop_unit_y = chroma_format_idc == 0 ? (2 - frame_mbs_only_flag) : sub_height * (2 - frame_mbs_only_flag);
    width = (pic_width_in_mbs_minus1 + 1) * 16 - crop_unit_x * (crop_left + crop_right);
    height = (2 - frame_mbs_only_flag) * (pic_height_in_map_units_minus1 + 1) * 16 -
             crop_unit_y * (crop_top + crop_bottom);
    return true;
}

static bool check_sample_event(const char *label, uint32_t index, const TestEvent &event, uint32_t source,
                               uint64_t pts) {
    if (event.kind != ST_EVENT_SAMPLE) {
        printf("  %s event %u: expected kind %u (SAMPLE), got %u\n", label, index, (unsigned)ST_EVENT_SAMPLE,
               (unsigned)event.kind);
        return false;
    }
    bool ok = true;
    ok = expect_u64("source", source, event.source) && ok;
    ok = expect_u64("pts", pts, event.a) && ok;
    return ok;
}

static bool run_simple_encoder(const char *label, const StEncoderConfig &config, uint32_t source_w,
                               uint32_t source_h, uint32_t frame_count, uint32_t expected_w, uint32_t expected_h) {
    StHandle queue = st_queue_new();
    if (!queue) {
        printf("  %s: expected queue handle, got 0\n", label);
        return false;
    }
    uint64_t started = st_now_us();
    StHandle encoder = st_encoder_new(queue, &config);
    if (!encoder) {
        printf("  %s: expected st_encoder_new to succeed, got 0\n", label);
        st_queue_free(queue);
        return false;
    }
    std::vector<uint64_t> pts;
    for (uint32_t i = 0; i < frame_count; i++) {
        StHandle frame = make_test_frame(source_w, source_h, i);
        if (!frame) {
            printf("  %s: frame %u creation expected non-zero, got 0\n", label, i);
            st_encoder_free(encoder);
            st_queue_free(queue);
            return false;
        }
        uint64_t p = 1000000ull + static_cast<uint64_t>(i) * 16667ull;
        pts.push_back(p);
        st_encoder_submit(encoder, frame, p, i == 0 ? ST_ENCODE_KEYFRAME : 0);
        st_frame_release(frame);
    }
    st_encoder_free(encoder);
    uint64_t finished = st_now_us();
    std::vector<TestEvent> events;
    drain_events(queue, events);
    double elapsed_ms = static_cast<double>(finished - started) / 1000.0;
    printf("encoder %s %ux%u -> %ux%u, %u frames: %.1f ms (%.2f ms/frame)\n", label, source_w, source_h,
           config.width, config.height, frame_count, elapsed_ms, elapsed_ms / frame_count);

    bool ok = true;
    if (!expect_u64("event count", frame_count, events.size())) ok = false;
    size_t limit = events.size() < frame_count ? events.size() : frame_count;
    for (size_t i = 0; i < limit; i++) {
        if (!check_sample_event(label, static_cast<uint32_t>(i), events[i], config.id, pts[i])) ok = false;
    }
    if (events.empty()) {
        printf("  %s: expected at least 1 event, got 0\n", label);
        ok = false;
    } else if (events[0].kind == ST_EVENT_SAMPLE) {
        if (events[0].b != 1) {
            printf("  %s first sample: expected keyframe flag 1, got %llu\n", label,
                   static_cast<unsigned long long>(events[0].b));
            ok = false;
        }
        if (!keyframe_starts_sps_pps(events[0].bytes)) {
            printf("  %s first sample: expected SPS,PPS,IDR start, got NAL types %s\n", label,
                   nal_types_string(events[0].bytes).c_str());
            ok = false;
        }
        uint32_t width = 0, height = 0;
        std::string parse_error;
        if (!parse_sps_dimensions(events[0].bytes, width, height, parse_error)) {
            printf("  %s SPS: expected %ux%u, parse failed: %s\n", label, expected_w, expected_h,
                   parse_error.c_str());
            ok = false;
        } else {
            if (width != expected_w || height != expected_h) {
                printf("  %s SPS: expected %ux%u, got %ux%u\n", label, expected_w, expected_h, width, height);
                ok = false;
            }
        }
    }
    st_queue_free(queue);
    return check(label, ok);
}

static bool exercise_encoder_1280x800(void) {
    const char *label = "encoder_1280x800_60";
    StHandle queue = st_queue_new();
    if (!queue) {
        printf("  %s: expected queue handle, got 0\n", label);
        return false;
    }
    StEncoderConfig config{};
    config.id = 10;
    config.width = 1280;
    config.height = 800;
    config.fps = 60;
    config.bitrate = 200000;
    config.high_bitrate = 200000;
    config.max_qp = 51;
    config.software = 1;
    uint64_t started = st_now_us();
    StHandle encoder = st_encoder_new(queue, &config);
    if (!encoder) {
        printf("  %s: expected st_encoder_new to succeed, got 0\n", label);
        st_queue_free(queue);
        return false;
    }
    const uint32_t frame_count = 60;
    std::vector<uint64_t> pts;
    for (uint32_t i = 0; i < frame_count; i++) {
        if (i == 30) {
            // 30 frames are already queued asynchronously while the caller keeps submitting.
            st_encoder_set_bitrate(encoder, 200000, 12000000);
        }
        StHandle frame = make_test_frame(1280, 800, i);
        if (!frame) {
            printf("  %s: frame %u creation expected non-zero, got 0\n", label, i);
            st_encoder_free(encoder);
            st_queue_free(queue);
            return false;
        }
        uint64_t p = 1000000ull + static_cast<uint64_t>(i) * 16667ull;
        pts.push_back(p);
        uint32_t flags = 0;
        if (i == 0 || i == 40) flags |= ST_ENCODE_KEYFRAME;
        if (i >= 30) flags |= ST_ENCODE_HIGH_BITRATE;
        st_encoder_submit(encoder, frame, p, flags);
        st_frame_release(frame);
    }
    st_encoder_free(encoder);
    uint64_t finished = st_now_us();
    std::vector<TestEvent> events;
    drain_events(queue, events);
    double elapsed_ms = static_cast<double>(finished - started) / 1000.0;
    printf("encoder %s 1280x800, %u frames: %.1f ms (%.2f ms/frame)\n", label, frame_count, elapsed_ms,
           elapsed_ms / frame_count);

    bool ok = true;
    if (!expect_u64("event count", frame_count, events.size())) ok = false;
    size_t limit = events.size() < frame_count ? events.size() : frame_count;
    for (size_t i = 0; i < limit; i++) {
        if (!check_sample_event(label, static_cast<uint32_t>(i), events[i], config.id, pts[i])) ok = false;
        if (events[i].kind == ST_EVENT_SAMPLE) {
            bool key = events[i].b != 0;
            if (key && !keyframe_starts_sps_pps(events[i].bytes)) {
                printf("  %s event %zu: keyframe expected SPS,PPS,IDR start, got NAL types %s\n", label, i,
                       nal_types_string(events[i].bytes).c_str());
                ok = false;
            }
        }
    }
    if (events.empty() || events[0].kind != ST_EVENT_SAMPLE) {
        printf("  %s first sample: expected SAMPLE, got %s\n", label,
               events.empty() ? "no event" : (events[0].kind == ST_EVENT_SAMPLE_DROPPED ? "DROPPED" : "other"));
        ok = false;
    } else {
        if (events[0].b != 1) {
            printf("  %s first sample: expected keyframe flag 1, got %llu\n", label,
                   static_cast<unsigned long long>(events[0].b));
            ok = false;
        }
        if (!keyframe_starts_sps_pps(events[0].bytes)) {
            printf("  %s first sample: expected SPS,PPS,IDR start, got NAL types %s\n", label,
                   nal_types_string(events[0].bytes).c_str());
            ok = false;
        }
        uint32_t width = 0, height = 0;
        std::string parse_error;
        if (!parse_sps_dimensions(events[0].bytes, width, height, parse_error)) {
            printf("  %s SPS: expected 1280x800, parse failed: %s\n", label, parse_error.c_str());
            ok = false;
        } else if (width != 1280 || height != 800) {
            printf("  %s SPS: expected 1280x800, got %ux%u\n", label, width, height);
            ok = false;
        }
    }
    if (events.size() > 40 && events[40].kind == ST_EVENT_SAMPLE) {
        if (events[40].b != 1) {
            printf("  %s event 40: expected forced keyframe flag 1, got %llu\n", label,
                   static_cast<unsigned long long>(events[40].b));
            ok = false;
        }
        if (!keyframe_starts_sps_pps(events[40].bytes)) {
            printf("  %s event 40: expected SPS,PPS,IDR start, got NAL types %s\n", label,
                   nal_types_string(events[40].bytes).c_str());
            ok = false;
        }
    } else {
        printf("  %s event 40: expected SAMPLE, got %s\n", label,
               events.size() > 40 ? "DROPPED/other" : "missing");
        ok = false;
    }
    st_queue_free(queue);
    return check(label, ok);
}

static bool exercise_encoder_bad_configs(void) {
    StHandle queue = st_queue_new();
    if (!queue) {
        printf("  bad configs: expected queue handle, got 0\n");
        return false;
    }
    StEncoderConfig base{};
    base.id = 20;
    base.width = 640;
    base.height = 400;
    base.fps = 60;
    base.bitrate = 1000000;
    base.high_bitrate = 4000000;
    base.max_qp = 51;
    base.software = 1;
    bool ok = true;
    struct BadCase {
        const char *name;
        StHandle queue;
        StEncoderConfig config;
        bool null_config;
    };
    std::vector<BadCase> cases;
    BadCase c;
    c.name = "null_config";
    c.queue = queue;
    c.null_config = true;
    cases.push_back(c);
    c.null_config = false;
    c.name = "missing_queue";
    c.queue = 0;
    c.config = base;
    cases.push_back(c);
    c.queue = queue;
    c.name = "zero_width";
    c.config = base;
    c.config.width = 0;
    cases.push_back(c);
    c.name = "zero_height";
    c.config = base;
    c.config.height = 0;
    cases.push_back(c);
    c.name = "width_1";
    c.config = base;
    c.config.width = 1;
    cases.push_back(c);
    c.name = "height_1";
    c.config = base;
    c.config.height = 1;
    cases.push_back(c);
    c.name = "odd_width";
    c.config = base;
    c.config.width = 639;
    cases.push_back(c);
    c.name = "odd_height";
    c.config = base;
    c.config.height = 399;
    cases.push_back(c);
    c.name = "huge_width";
    c.config = base;
    c.config.width = 2147483648u;
    cases.push_back(c);
    c.name = "odd_crop_width";
    c.config = base;
    c.config.crop.x = 0;
    c.config.crop.y = 0;
    c.config.crop.width = 639;
    c.config.crop.height = 400;
    cases.push_back(c);
    c.name = "zero_crop_height";
    c.config = base;
    c.config.crop.x = 0;
    c.config.crop.y = 0;
    c.config.crop.width = 640;
    c.config.crop.height = 0;
    cases.push_back(c);
    for (size_t i = 0; i < cases.size(); i++) {
        StHandle handle = st_encoder_new(cases[i].queue, cases[i].null_config ? nullptr : &cases[i].config);
        if (handle) {
            printf("  bad config %s: expected st_encoder_new 0, got non-zero\n", cases[i].name);
            st_encoder_free(handle);
            ok = false;
        }
    }
    st_queue_free(queue);
    return check("encoder_bad_configs", ok);
}

static bool exercise_encoder_free_queued(void) {
    const char *label = "encoder_free_queued";
    StHandle queue = st_queue_new();
    if (!queue) {
        printf("  %s: expected queue handle, got 0\n", label);
        return false;
    }
    StEncoderConfig config{};
    config.id = 21;
    config.width = 640;
    config.height = 400;
    config.fps = 60;
    config.bitrate = 1000000;
    config.high_bitrate = 4000000;
    config.max_qp = 51;
    config.software = 1;
    StHandle encoder = st_encoder_new(queue, &config);
    if (!encoder) {
        printf("  %s: expected st_encoder_new to succeed, got 0\n", label);
        st_queue_free(queue);
        return false;
    }
    const uint32_t frame_count = 8;
    std::vector<uint64_t> pts;
    for (uint32_t i = 0; i < frame_count; i++) {
        StHandle frame = make_test_frame(640, 400, i);
        if (!frame) {
            printf("  %s: frame %u creation expected non-zero, got 0\n", label, i);
            st_encoder_free(encoder);
            st_queue_free(queue);
            return false;
        }
        uint64_t p = 2000000ull + static_cast<uint64_t>(i) * 16667ull;
        pts.push_back(p);
        st_encoder_submit(encoder, frame, p, i == 0 ? ST_ENCODE_KEYFRAME : 0);
        st_frame_release(frame);
    }
    uint64_t started = st_now_us();
    st_encoder_free(encoder);
    uint64_t finished = st_now_us();
    std::vector<TestEvent> events;
    drain_events(queue, events);
    double elapsed_ms = static_cast<double>(finished - started) / 1000.0;
    printf("encoder %s %u queued frames freed: %.1f ms\n", label, frame_count, elapsed_ms);
    bool ok = true;
    if (!expect_u64("event count", frame_count, events.size())) ok = false;
    for (size_t i = 0; i < events.size() && i < frame_count; i++) {
        if (events[i].kind != ST_EVENT_SAMPLE && events[i].kind != ST_EVENT_SAMPLE_DROPPED) {
            printf("  %s event %zu: expected SAMPLE or SAMPLE_DROPPED, got %u\n", label, i,
                   static_cast<unsigned>(events[i].kind));
            ok = false;
        }
        ok = expect_u64("source", config.id, events[i].source) && ok;
        ok = expect_u64("pts", pts[i], events[i].a) && ok;
    }
    StEvent extra;
    memset(&extra, 0, sizeof(extra));
    int32_t waited = st_queue_wait(queue, &extra, 150000);
    if (waited != 0) {
        printf("  %s after free: expected no event, got wait=%d kind=%u\n", label, static_cast<int>(waited),
               static_cast<unsigned>(extra.kind));
        if (extra.handle) st_bytes_free(extra.handle);
        ok = false;
    }
    st_queue_free(queue);
    return check(label, ok);
}

static const uint8_t REALISTIC_FONT[16][7] = {
    {0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E}, {0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x1F},
    {0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F}, {0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F},
    {0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04}, {0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11},
    {0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10}, {0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10},
    {0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11}, {0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E},
    {0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E}, {0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11},
    {0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11}, {0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11},
    {0x0E, 0x13, 0x15, 0x15, 0x15, 0x19, 0x0E}, {0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11},
};

// Moderate screen-like content: a slowly moving gradient with dense text-like glyph blocks.
static StHandle make_realistic_frame(uint32_t width, uint32_t height, uint32_t frame_index) {
    size_t bytes = static_cast<size_t>(width) * height * 4;
    std::vector<uint8_t> pixels(bytes);
    int shift = static_cast<int>((frame_index * 2u) & 511u);
    for (uint32_t y = 0; y < height; y++) {
        int gy = (static_cast<int>(y) * 2 + shift) & 511;
        int ty = gy < 256 ? gy : 511 - gy;
        int gx = (shift * 2) & 511;
        uint8_t *row = pixels.data() + static_cast<size_t>(y) * width * 4;
        for (uint32_t x = 0; x < width; x++) {
            int tx = gx < 256 ? gx : 511 - gx;
            int r = (tx + ty) >> 1;
            int g = (255 - tx + ty) >> 1;
            int b = (tx + 255 - ty) >> 1;
            row[x * 4] = static_cast<uint8_t>(b);
            row[x * 4 + 1] = static_cast<uint8_t>(g);
            row[x * 4 + 2] = static_cast<uint8_t>(r);
            row[x * 4 + 3] = 255;
            gx += 2;
            if (gx >= 512) gx -= 512;
        }
    }
    const uint32_t margin = 16;
    uint32_t cols = (width - 32) / 8;
    uint32_t rows = (height - 32) / 8;
    for (uint32_t cy = 0; cy < rows; cy++) {
        for (uint32_t cx = 0; cx < cols; cx++) {
            uint32_t phase = (cx * 7u + cy * 11u + frame_index) % 8u;
            uint32_t last = frame_index >= phase ? frame_index - phase : 0u;
            uint32_t code = (cx * 2654435761u) ^ (cy * 40503u) ^ (last * 2246822519u);
            const uint8_t *glyph = REALISTIC_FONT[code & 15u];
            bool light = ((code >> 4) & 1u) != 0;
            uint8_t ink = light ? 235 : 25;
            uint32_t x0 = margin + cx * 8 + 1;
            uint32_t y0 = margin + cy * 8;
            for (uint32_t gy = 0; gy < 7; gy++) {
                uint8_t bits = glyph[gy];
                uint8_t *row = pixels.data() + (static_cast<size_t>(y0 + gy) * width + x0) * 4;
                for (uint32_t gx = 0; gx < 5; gx++) {
                    if (bits & (1u << (4 - gx))) {
                        uint8_t *p = row + gx * 4;
                        p[0] = ink;
                        p[1] = ink;
                        p[2] = ink;
                    }
                }
            }
        }
    }
    return st_frame_from_bgra(pixels.data(), pixels.size(), width, height, nullptr, 0);
}

struct DiagRow {
    std::string scenario;
    double avg_bytes = 0.0;
};

static StHandle diag_create_encoder(StHandle queue, uint32_t id, uint32_t max_qp, uint32_t bitrate,
                                    const char *label) {
    StEncoderConfig config{};
    config.id = id;
    config.width = 1280;
    config.height = 800;
    config.fps = 60;
    config.bitrate = bitrate;
    config.high_bitrate = bitrate;
    config.max_qp = max_qp;
    config.software = 1;
    StHandle encoder = st_encoder_new(queue, &config);
    if (!encoder) {
        printf("  %s: expected st_encoder_new to succeed, got 0\n", label);
    }
    return encoder;
}

static bool run_diag_segment(const char *scenario, StHandle encoder, StHandle queue, uint32_t source_id,
                             uint32_t total_frames, uint32_t skip_frames, uint64_t &pts_counter, DiagRow &row) {
    std::vector<uint64_t> pts;
    pts.reserve(total_frames);
    for (uint32_t i = 0; i < total_frames; i++) {
        StHandle frame = make_realistic_frame(1280, 800, i);
        if (!frame) {
            printf("  %s: frame %u creation expected non-zero, got 0\n", scenario, i);
            return false;
        }
        uint64_t p = pts_counter;
        pts_counter += 16667ull;
        pts.push_back(p);
        st_encoder_submit(encoder, frame, p, 0);
        st_frame_release(frame);
    }
    bool ok = true;
    double sum = 0.0;
    uint32_t measured = 0;
    for (uint32_t i = 0; i < total_frames; i++) {
        TestEvent event;
        if (!read_event(queue, 5000000, event)) {
            printf("  %s frame %u: expected an event within 5 s, got timeout\n", scenario, i);
            return false;
        }
        if (event.kind != ST_EVENT_SAMPLE) {
            printf("  %s frame %u: expected SAMPLE, got %u\n", scenario, i, static_cast<unsigned>(event.kind));
            ok = false;
            continue;
        }
        if (!expect_u64("source", source_id, event.source)) ok = false;
        if (!expect_u64("pts", pts[i], event.a)) ok = false;
        if (i >= skip_frames) {
            sum += static_cast<double>(event.bytes.size());
            measured++;
        }
    }
    if (measured != total_frames - skip_frames) {
        printf("  %s: expected %u measured samples, got %u\n", scenario, total_frames - skip_frames, measured);
        ok = false;
    }
    row.scenario = scenario;
    row.avg_bytes = measured ? sum / static_cast<double>(measured) : 0.0;
    return ok;
}

static bool within_about_factor(const char *label, double actual, double reference) {
    if (reference > 0.0 && actual >= reference * 0.5 && actual <= reference * 2.0) return true;
    printf("  %s: expected within 0.5x..2.0x of %.0f B/frame, got %.0f B/frame\n", label, reference, actual);
    return false;
}

static bool exercise_encoder_bitrate_diag(void) {
    const uint32_t total = 60;
    const uint32_t skip = 30;
    bool ok = true;
    std::vector<DiagRow> rows;
    for (int cap_case = 0; cap_case < 2; cap_case++) {
        const bool qp_cap = cap_case == 0;
        const uint32_t max_qp = qp_cap ? 40 : 0;
        const char *cap_name = qp_cap ? "qp40" : "qp0";
        double created1 = 0.0, created8 = 0.0, switch1a = 0.0, switch8 = 0.0, switch1b = 0.0;
        char name[128];

        {
            StHandle queue = st_queue_new();
            snprintf(name, sizeof(name), "%s created 1 Mbps", cap_name);
            StHandle encoder = queue ? diag_create_encoder(queue, 31, max_qp, 1000000, name) : 0;
            if (!encoder) {
                ok = false;
            } else {
                uint64_t pts = 1000000;
                DiagRow row;
                if (!run_diag_segment(name, encoder, queue, 31, total, skip, pts, row)) ok = false;
                created1 = row.avg_bytes;
                rows.push_back(row);
                st_encoder_free(encoder);
            }
            st_queue_free(queue);
        }
        {
            StHandle queue = st_queue_new();
            snprintf(name, sizeof(name), "%s created 8 Mbps", cap_name);
            StHandle encoder = queue ? diag_create_encoder(queue, 32, max_qp, 8000000, name) : 0;
            if (!encoder) {
                ok = false;
            } else {
                uint64_t pts = 1000000;
                DiagRow row;
                if (!run_diag_segment(name, encoder, queue, 32, total, skip, pts, row)) ok = false;
                created8 = row.avg_bytes;
                rows.push_back(row);
                st_encoder_free(encoder);
            }
            st_queue_free(queue);
        }
        {
            StHandle queue = st_queue_new();
            snprintf(name, sizeof(name), "%s switched encoder", cap_name);
            StHandle encoder = queue ? diag_create_encoder(queue, 33, max_qp, 1000000, name) : 0;
            if (!encoder) {
                ok = false;
            } else {
                uint64_t pts = 1000000;
                DiagRow row;
                snprintf(name, sizeof(name), "%s switched 1 Mbps (start)", cap_name);
                if (!run_diag_segment(name, encoder, queue, 33, total, skip, pts, row)) ok = false;
                switch1a = row.avg_bytes;
                rows.push_back(row);

                st_encoder_set_bitrate(encoder, 8000000, 8000000);
                snprintf(name, sizeof(name), "%s switched 1 -> 8 Mbps", cap_name);
                if (!run_diag_segment(name, encoder, queue, 33, total, skip, pts, row)) ok = false;
                switch8 = row.avg_bytes;
                rows.push_back(row);

                st_encoder_set_bitrate(encoder, 1000000, 1000000);
                snprintf(name, sizeof(name), "%s switched 8 -> 1 Mbps", cap_name);
                if (!run_diag_segment(name, encoder, queue, 33, total, skip, pts, row)) ok = false;
                switch1b = row.avg_bytes;
                rows.push_back(row);
                st_encoder_free(encoder);
            }
            st_queue_free(queue);
        }
        if (!(created8 > created1 * 1.5)) {
            printf("  %s created-at-8: expected > 1.5 * created-at-1, got %.1f vs %.1f B/frame\n", cap_name,
                   created8, created1);
            ok = false;
        }
        snprintf(name, sizeof(name), "%s switch 1->8", cap_name);
        if (!within_about_factor(name, switch8, created8)) ok = false;
        snprintf(name, sizeof(name), "%s switch 8->1", cap_name);
        if (!within_about_factor(name, switch1b, created1)) ok = false;
        (void)switch1a;
    }
    printf("bitrate diagnostic table (software, GitHub runner):\n");
    for (size_t i = 0; i < rows.size(); i++) {
        printf("%-32s %8.0f B/frame\n", rows[i].scenario.c_str(), rows[i].avg_bytes);
    }
    return check("encoder_bitrate_diag", ok);
}

static bool exercise_encoders(void) {
    bool ok = true;
    begin_test("encoder_bad_configs");
    ok = exercise_encoder_bad_configs() && ok;
    begin_test("encoder_1280x800_60");
    ok = exercise_encoder_1280x800() && ok;

    StEncoderConfig native_640{};
    native_640.id = 11;
    native_640.width = 640;
    native_640.height = 400;
    native_640.fps = 60;
    native_640.bitrate = 1000000;
    native_640.high_bitrate = 4000000;
    native_640.max_qp = 51;
    native_640.software = 1;
    begin_test("encoder_640x400");
    ok = run_simple_encoder("encoder_640x400", native_640, 640, 400, 4, 640, 400) && ok;

    StEncoderConfig scaled{};
    scaled.id = 12;
    scaled.width = 640;
    scaled.height = 400;
    scaled.fps = 60;
    scaled.bitrate = 1000000;
    scaled.high_bitrate = 4000000;
    scaled.max_qp = 51;
    scaled.software = 1;
    begin_test("encoder_scaled");
    ok = run_simple_encoder("encoder_scaled", scaled, 1280, 800, 4, 640, 400) && ok;

    StEncoderConfig cropped{};
    cropped.id = 13;
    cropped.width = 640;
    cropped.height = 400;
    cropped.fps = 60;
    cropped.crop.x = 320;
    cropped.crop.y = 200;
    cropped.crop.width = 640;
    cropped.crop.height = 400;
    cropped.bitrate = 1000000;
    cropped.high_bitrate = 4000000;
    cropped.max_qp = 51;
    cropped.software = 1;
    begin_test("encoder_crop");
    ok = run_simple_encoder("encoder_crop", cropped, 1280, 800, 4, 640, 400) && ok;

    StEncoderConfig fallback{};
    fallback.id = 14;
    fallback.width = 640;
    fallback.height = 400;
    fallback.fps = 60;
    fallback.bitrate = 1000000;
    fallback.high_bitrate = 4000000;
    fallback.max_qp = 51;
    fallback.software = 0;
    begin_test("encoder_software0_fallback");
    ok = run_simple_encoder("encoder_software0_fallback", fallback, 640, 400, 4, 640, 400) && ok;

    begin_test("encoder_free_queued");
    ok = exercise_encoder_free_queued() && ok;
    begin_test("encoder_bitrate_diag");
    ok = exercise_encoder_bitrate_diag() && ok;
    return ok;
}

bool exercise_capture(void);
int capture_bench_main(void);

extern "C" size_t st_test_cursor_shape_from_info(const CURSORINFO *cursor, double scale, StCursorShape *info,
                                                uint8_t *rgba, size_t cap);
extern "C" size_t st_test_cursor_shape_icon(void *hcursor, double scale, StCursorShape *info, uint8_t *rgba,
                                           size_t cap);

static HICON make_mono_cursor_icon(int width, int height, int hot_x, int hot_y, uint8_t and_byte,
                                   uint8_t xor_byte) {
    size_t stride = (((size_t)width + 31) / 32) * 4;
    size_t total = stride * (size_t)(height * 2);
    std::vector<uint8_t> rows(total, 0);
    for (int y = 0; y < height; ++y) {
        memset(rows.data() + (size_t)y * stride, and_byte, 1);
        memset(rows.data() + (size_t)(y + height) * stride, xor_byte, 1);
    }
    struct {
        BITMAPINFO info;
        RGBQUAD extra;
    } bmi;
    memset(&bmi, 0, sizeof(bmi));
    bmi.info.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bmi.info.bmiHeader.biWidth = width;
    bmi.info.bmiHeader.biHeight = -(LONG)(height * 2);
    bmi.info.bmiHeader.biPlanes = 1;
    bmi.info.bmiHeader.biBitCount = 1;
    bmi.info.bmiHeader.biCompression = BI_RGB;
    bmi.info.bmiColors[0].rgbRed = 0;
    bmi.info.bmiColors[0].rgbGreen = 0;
    bmi.info.bmiColors[0].rgbBlue = 0;
    bmi.extra.rgbRed = 255;
    bmi.extra.rgbGreen = 255;
    bmi.extra.rgbBlue = 255;
    void *bits = nullptr;
    HDC hdc = GetDC(NULL);
    HBITMAP mask = CreateDIBSection(hdc, &bmi.info, DIB_RGB_COLORS, &bits, nullptr, 0);
    ReleaseDC(NULL, hdc);
    if (!mask || !bits) return nullptr;
    memcpy(bits, rows.data(), total);
    ICONINFO icon;
    memset(&icon, 0, sizeof(icon));
    icon.fIcon = TRUE;
    icon.xHotspot = (DWORD)hot_x;
    icon.yHotspot = (DWORD)hot_y;
    icon.hbmMask = mask;
    icon.hbmColor = nullptr;
    HICON handle = CreateIconIndirect(&icon);
    DeleteObject(mask);
    return handle;
}

static HICON make_color_cursor_icon(int width, int height, int hot_x, int hot_y,
                                    const std::vector<uint32_t> &bgra, uint8_t mask_byte, bool use_mask) {
    BITMAPINFO info;
    memset(&info, 0, sizeof(info));
    info.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    info.bmiHeader.biWidth = width;
    info.bmiHeader.biHeight = -height;
    info.bmiHeader.biPlanes = 1;
    info.bmiHeader.biBitCount = 32;
    info.bmiHeader.biCompression = BI_RGB;
    void *bits = nullptr;
    HDC hdc = GetDC(NULL);
    HBITMAP color = CreateDIBSection(hdc, &info, DIB_RGB_COLORS, &bits, nullptr, 0);
    ReleaseDC(NULL, hdc);
    if (!color || !bits) return nullptr;
    memcpy(bits, bgra.data(), bgra.size() * sizeof(uint32_t));
    HBITMAP mask = nullptr;
    if (use_mask) {
        size_t stride = (((size_t)width + 31) / 32) * 4;
        std::vector<uint8_t> rows(stride * (size_t)height, 0);
        for (int y = 0; y < height; ++y) memset(rows.data() + (size_t)y * stride, mask_byte, 1);
        struct {
            BITMAPINFO info;
            RGBQUAD extra;
        } mask_bmi;
        memset(&mask_bmi, 0, sizeof(mask_bmi));
        mask_bmi.info.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        mask_bmi.info.bmiHeader.biWidth = width;
        mask_bmi.info.bmiHeader.biHeight = -height;
        mask_bmi.info.bmiHeader.biPlanes = 1;
        mask_bmi.info.bmiHeader.biBitCount = 1;
        mask_bmi.info.bmiHeader.biCompression = BI_RGB;
        mask_bmi.extra.rgbRed = 255;
        mask_bmi.extra.rgbGreen = 255;
        mask_bmi.extra.rgbBlue = 255;
        void *mask_bits = nullptr;
        HDC hdc2 = GetDC(NULL);
        mask = CreateDIBSection(hdc2, &mask_bmi.info, DIB_RGB_COLORS, &mask_bits, nullptr, 0);
        ReleaseDC(NULL, hdc2);
        if (!mask || !mask_bits) {
            DeleteObject(color);
            if (mask) DeleteObject(mask);
            return nullptr;
        }
        memcpy(mask_bits, rows.data(), rows.size());
    }
    ICONINFO icon;
    memset(&icon, 0, sizeof(icon));
    icon.fIcon = TRUE;
    icon.xHotspot = (DWORD)hot_x;
    icon.yHotspot = (DWORD)hot_y;
    icon.hbmColor = color;
    icon.hbmMask = mask;
    HICON handle = CreateIconIndirect(&icon);
    DeleteObject(color);
    if (mask) DeleteObject(mask);
    return handle;
}

static bool exercise_cursor_shapes() {
    bool ok = true;
    std::vector<uint8_t> rgba(512 * 512 * 4);
    StCursorShape info;
    memset(&info, 0, sizeof(info));

    HICON arrow = (HICON)LoadCursor(nullptr, IDC_ARROW);
    ok = check("cursor_shape_arrow", arrow != nullptr) && ok;
    if (arrow) {
        size_t len1 = st_test_cursor_shape_icon(arrow, 1.0, &info, rgba.data(), rgba.size());
        uint32_t w1 = info.width, h1 = info.height, hx1 = info.hot_x, hy1 = info.hot_y;
        ok = check("cursor_arrow_pixels", len1 == (size_t)w1 * h1 * 4 && len1 > 0) && ok;
        size_t len2 = st_test_cursor_shape_icon(arrow, 2.0, &info, rgba.data(), rgba.size());
        ok = check("cursor_arrow_scale2",
                   len2 == (size_t)info.width * info.height * 4 && info.width == w1 * 2 &&
                       info.height == h1 * 2 && info.hot_x == hx1 * 2 && info.hot_y == hy1 * 2) &&
             ok;
    }

    HICON ibeam = (HICON)LoadCursor(nullptr, IDC_IBEAM);
    if (ibeam) {
        size_t len = st_test_cursor_shape_icon(ibeam, 1.0, &info, rgba.data(), rgba.size());
        uint32_t visible = 0, clear = 0;
        for (size_t i = 3; i < len; i += 4) {
            if (rgba[i] == 0) clear += 1;
            else if (rgba[i] == 255) visible += 1;
        }
        ok = check("cursor_text_shape", len > 0 && visible > 0 && clear > 0) && ok;
    }

    // Monochrome cursor with all four AND/XOR combinations in every row.
    // Columns 0..7 repeat [black, white, transparent, inverted] twice.
    HICON mono = make_mono_cursor_icon(8, 4, 2, 1, 0xCC, 0xAA);
    ok = check("cursor_mono_created", mono != nullptr) && ok;
    if (mono) {
        size_t len = st_test_cursor_shape_icon(mono, 1.0, &info, rgba.data(), rgba.size());
        ok = check("cursor_mono_size", len > 0 && info.width == 8 && info.height == 4 && info.hot_x == 2 && info.hot_y == 1) && ok;
        int black = 0, white = 0, transparent = 0, gray = 0;
        for (size_t i = 0; i + 3 < len; i += 4) {
            uint8_t r = rgba[i], g = rgba[i + 1], b = rgba[i + 2], a = rgba[i + 3];
            if (a == 0) transparent += 1;
            else if (r == 0 && g == 0 && b == 0) black += 1;
            else if (r == 255 && g == 255 && b == 255) white += 1;
            else if (r == 128 && g == 128 && b == 128) gray += 1;
        }
        ok = check("cursor_mono_four_kinds", black == 8 && white == 8 && transparent == 8 && gray == 8) && ok;
        size_t len2 = st_test_cursor_shape_icon(mono, 1.5, &info, rgba.data(), rgba.size());
        ok = check("cursor_mono_scale_hotspot",
                   len2 > 0 && info.width == 12 && info.height == 6 && info.hot_x == 3 && info.hot_y == 2) &&
             ok;
        // Transparent pixels must be fully zeroed so PNG unpremultiplication stays clean.
        bool clean = true;
        for (size_t i = 0; i + 3 < len; i += 4) {
            if (rgba[i + 3] == 0 && (rgba[i] != 0 || rgba[i + 1] != 0 || rgba[i + 2] != 0)) clean = false;
        }
        ok = check("cursor_mono_transparent_zero", clean) && ok;
        DestroyIcon(mono);
    }

    // 32-bit color cursor with real alpha: premultiplied output that the engine unpremultiplies.
    {
        std::vector<uint32_t> pixels = {0xFFFF0000u, 0x8000FF00u, 0x000000FFu};
        HICON color = make_color_cursor_icon(3, 1, 2, 0, pixels, 0, false);
        ok = check("cursor_color_created", color != nullptr) && ok;
        if (color) {
            size_t len = st_test_cursor_shape_icon(color, 1.0, &info, rgba.data(), rgba.size());
            ok = check("cursor_color_alpha",
                       len == 12 && info.width == 3 && info.height == 1 &&
                           rgba[0] == 255 && rgba[1] == 0 && rgba[2] == 0 && rgba[3] == 255 &&
                           rgba[4] == 0 && rgba[5] == 128 && rgba[6] == 0 && rgba[7] == 128 &&
                           rgba[8] == 0 && rgba[9] == 0 && rgba[10] == 0 && rgba[11] == 0) &&
                 ok;
            DestroyIcon(color);
        }
    }

    // Legacy 32-bit color cursor with no alpha channel: the AND mask decides transparency.
    {
        std::vector<uint32_t> pixels = {0x000000FFu, 0x000000FFu};
        HICON masked = make_color_cursor_icon(2, 1, 0, 0, pixels, 0x40, true);  // bit 1 of MSB first: x=1 transparent
        ok = check("cursor_masked_created", masked != nullptr) && ok;
        if (masked) {
            size_t len = st_test_cursor_shape_icon(masked, 1.0, &info, rgba.data(), rgba.size());
            ok = check("cursor_masked_pixels",
                       len == 8 && rgba[0] == 0 && rgba[1] == 0 && rgba[2] == 255 && rgba[3] == 255 &&
                           rgba[7] == 0) &&
                 ok;
            DestroyIcon(masked);
        }
    }

    // Hidden pointer: CURSOR_SHOWING clear or no cursor handle yields no shape.
    {
        CURSORINFO hidden;
        memset(&hidden, 0, sizeof(hidden));
        hidden.cbSize = sizeof(hidden);
        hidden.hCursor = arrow;
        hidden.flags = 0;
        size_t len = st_test_cursor_shape_from_info(&hidden, 1.0, &info, rgba.data(), rgba.size());
        ok = check("cursor_hidden_flags", len == 0) && ok;
        hidden.flags = CURSOR_SHOWING;
        hidden.hCursor = nullptr;
        len = st_test_cursor_shape_from_info(&hidden, 1.0, &info, rgba.data(), rgba.size());
        ok = check("cursor_hidden_handle", len == 0) && ok;
        hidden.hCursor = arrow;
        len = st_test_cursor_shape_from_info(&hidden, 1.0, &info, rgba.data(), rgba.size());
        ok = check("cursor_visible_info", arrow != nullptr && len > 0) && ok;
    }

    // Animated cursor resource, when this Windows install has one.
    {
        WIN32_FIND_DATAW found;
        HANDLE search = FindFirstFileW(L"C:\\Windows\\Cursors\\*.ani", &found);
        if (search != INVALID_HANDLE_VALUE) {
            wchar_t path[MAX_PATH];
            wsprintfW(path, L"C:\\Windows\\Cursors\\%s", found.cFileName);
            FindClose(search);
            HICON animated = (HICON)LoadCursorFromFileW(path);
            if (animated) {
                size_t len = st_test_cursor_shape_icon(animated, 1.0, &info, rgba.data(), rgba.size());
                ok = check("cursor_animated_shape", len > 0 && info.width > 0 && info.height > 0) && ok;
                DestroyCursor(animated);
            } else {
                ok = check("cursor_animated_load", false) && ok;
            }
        } else {
            printf("  cursor_animated_shape: no .ani cursor installed, skipped\n");
        }
    }
    return ok;
}


bool exercise_system(void);
bool exercise_encoder_perf(void);
int encoder_bench_main(void);

int main(int argc, char **argv) {
    setvbuf(stdout, nullptr, _IONBF, 0);
    setvbuf(stderr, nullptr, _IONBF, 0);
    SetUnhandledExceptionFilter(crash_handler);
    if (argc > 1 && std::strcmp(argv[1], "bench-capture") == 0) return capture_bench_main();
    if (argc > 1 && std::strcmp(argv[1], "bench-encode") == 0) return encoder_bench_main();
    bool ok = true;
    begin_test("regions");
    int regions_exit = selftest_regions(argc, argv, &ok);
    if (regions_exit >= 0) return regions_exit;
    begin_test("host_name");
    uint8_t host[256];
    size_t host_len = st_host_name(host, sizeof(host));
    ok = check("host_name", host_len > 0 && host_len < sizeof(host)) && ok;
    begin_test("data_dir");
    uint8_t dir[512];
    size_t dir_len = st_data_dir(dir, sizeof(dir));
    ok = check("data_dir", dir_len > 0 && dir_len < sizeof(dir)) && ok;
    begin_test("interfaces");
    uint8_t interfaces[4096];
    size_t interfaces_len = st_interfaces(interfaces, sizeof(interfaces));
    ok = check("interfaces", interfaces_len < sizeof(interfaces)) && ok;
    begin_test("permissions");
    uint32_t perms = st_permissions(0);
    ok = check("permissions", perms == (ST_CAN_CAPTURE | ST_CAN_INPUT)) && ok;
    begin_test("now_us");
    uint64_t t0 = st_now_us();
    uint64_t t1 = st_now_us();
    ok = check("now_us", t1 >= t0) && ok;
    begin_test("display_driver");
    uint8_t detail[256];
    size_t detail_len = 0;
    int32_t driver = st_display_driver(detail, sizeof(detail), &detail_len);
    ok = check("display_driver", driver == 0 || driver == 1) && ok;
    begin_test("display_driver_dir");
    uint8_t driver_dir[512];
    size_t driver_dir_len = st_display_driver_dir(driver_dir, sizeof(driver_dir));
    ok = check("display_driver_dir", driver_dir_len > 0) && ok;
    begin_test("crypto");
    ok = check("crypto", exercise_crypto()) && ok;
    begin_test("frames");
    int frames = exercise_frames();
    if (frames) printf("frame step %d failed\n", frames);
    ok = check("frames", frames == 0) && ok;
    begin_test("capture");
    ok = exercise_capture() && ok;
    begin_test("encoders");
    ok = exercise_encoders() && ok;
    begin_test("encoder speed");
    ok = exercise_encoder_perf() && ok;
    begin_test("cursor shapes");
    ok = exercise_cursor_shapes() && ok;
    begin_test("system");
    ok = exercise_system() && ok;
    begin_test("streaming");
    st_streaming(1);
    st_streaming(0);
    st_log((const uint8_t *)"test log line", 13);
    printf("%s\n", ok ? "ALL OK" : "FAILURES");
    return ok ? 0 : 1;
}
