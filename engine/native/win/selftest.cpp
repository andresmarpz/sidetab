// Runs the Windows bindings that need no display, driver or pointer. CI builds and runs it.
#include "../platform.h"

#include <cstdio>
#include <cstring>

static bool check(const char *name, bool ok) {
    printf("%s: %s\n", name, ok ? "ok" : "FAIL");
    return ok;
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

int main(void) {
    bool ok = true;
    uint8_t host[256];
    size_t host_len = st_host_name(host, sizeof(host));
    ok = check("host_name", host_len > 0 && host_len < sizeof(host)) && ok;
    uint8_t dir[512];
    size_t dir_len = st_data_dir(dir, sizeof(dir));
    ok = check("data_dir", dir_len > 0 && dir_len < sizeof(dir)) && ok;
    uint8_t interfaces[4096];
    size_t interfaces_len = st_interfaces(interfaces, sizeof(interfaces));
    ok = check("interfaces", interfaces_len < sizeof(interfaces)) && ok;
    uint32_t perms = st_permissions(0);
    ok = check("permissions", perms == (ST_CAN_CAPTURE | ST_CAN_INPUT)) && ok;
    uint64_t t0 = st_now_us();
    uint64_t t1 = st_now_us();
    ok = check("now_us", t1 >= t0) && ok;
    uint8_t detail[256];
    size_t detail_len = 0;
    int32_t driver = st_display_driver(detail, sizeof(detail), &detail_len);
    ok = check("display_driver", driver == 0 || driver == 1) && ok;
    uint8_t driver_dir[512];
    size_t driver_dir_len = st_display_driver_dir(driver_dir, sizeof(driver_dir));
    ok = check("display_driver_dir", driver_dir_len > 0) && ok;
    ok = check("crypto", exercise_crypto()) && ok;
    int frames = exercise_frames();
    if (frames) printf("frame step %d failed\n", frames);
    ok = check("frames", frames == 0) && ok;
    st_streaming(1);
    st_streaming(0);
    st_log((const uint8_t *)"test log line", 13);
    printf("%s\n", ok ? "ALL OK" : "FAILURES");
    return ok ? 0 : 1;
}
