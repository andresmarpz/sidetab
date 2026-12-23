// Private interface between the encoder worker and its H.264 backends.
#pragma once

#include "win.h"

#include <cstdint>
#include <cstddef>
#include <string>
#include <vector>

struct EncodedSample {
    std::vector<uint8_t> annex_b;
    bool keyframe = false;
    uint64_t pts_us = 0;
};

struct EncodeRequest {
    const WinFrame *frame = nullptr;
    bool has_crop = false;
    uint32_t crop_x = 0, crop_y = 0, crop_w = 0, crop_h = 0;
    uint32_t out_width = 0, out_height = 0;
    uint64_t pts_us = 0;
    bool force_keyframe = false;
    bool high_quality = false;
};

struct EncodeOutcome {
    bool has_sample = false;
    EncodedSample sample;
    uint64_t scale_us = 0;
};

class H264Encoder {
public:
    virtual ~H264Encoder() = default;
    // Returns false with a reason on error; true with has_sample false means dropped.
    virtual bool encode(const EncodeRequest &request, EncodeOutcome &outcome, std::string &error) = 0;
    virtual void set_bitrate(uint32_t bitrate, uint32_t high_bitrate) = 0;
    virtual const char *backend_name() const = 0;
};

H264Encoder *create_nvenc_encoder(const StEncoderConfig &config, ID3D11Device *device, std::string &error);
H264Encoder *create_mf_encoder(const StEncoderConfig &config, bool hardware, ID3D11Device *device, std::string &error);
void encoder_thread_com_cleanup();

// Annex-B normalizer shared by both backends.
struct AnnexBNormalizer {
    std::vector<std::vector<uint8_t>> sps;
    std::vector<std::vector<uint8_t>> pps;

    void seed_parameter_sets(const uint8_t *data, size_t len);
    bool normalize(const uint8_t *raw, size_t raw_len, bool hinted_keyframe, std::vector<uint8_t> &out,
                   bool &is_keyframe);

private:
    void observe_param_set(const uint8_t *nal, size_t len);
};

// BGRA -> NV12 (BT.709 studio range) and CPU bilinear scaling shared by the backends.
void bgra_to_nv12(const uint8_t *bgra, size_t stride, uint32_t width, uint32_t height, std::vector<uint8_t> &dst);
void bgra_region_to_nv12(const uint8_t *bgra, size_t stride, uint32_t x, uint32_t y, uint32_t tile_w,
                         uint32_t tile_h, std::vector<uint8_t> &dst);
void resize_bgra(const uint8_t *src, size_t src_stride, uint32_t src_w, uint32_t src_h, uint32_t dst_w,
                 uint32_t dst_h, std::vector<uint8_t> &dst);
