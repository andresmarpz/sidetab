// Private interface between the encoder worker and its H.264 backends.
#pragma once

#include "win.h"

#include <cstdint>
#include <cstddef>
#include <string>
#include <vector>

struct EncodedSample {
    StHandle bytes = 0;  // event-owned st_bytes_new handle, written directly from the source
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
    uint64_t convert_us = 0;
    uint64_t copy_us = 0;
    uint64_t wait_in_us = 0;
    uint64_t mft_us = 0;
    uint64_t process_input_us = 0;
    uint64_t process_output_us = 0;
    uint64_t total_us = 0;
    bool has_wait_in = false;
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

// Benchmark control: forces the pre-optimisation scalar path and skips the new software MFT
// properties so the self-test can print before/after numbers in one run.
extern bool win_encoder_bench_baseline_enabled;
void win_encoder_bench_set_baseline(bool enabled);

// Annex-B normalizer shared by both backends.
struct AnnexBNormalizer {
    std::vector<std::vector<uint8_t>> sps;
    std::vector<std::vector<uint8_t>> pps;

    void seed_parameter_sets(const uint8_t *data, size_t len);
    // Writes the normalized stream either as a view of raw (zero-copy identity) or in scratch.
    bool normalize(const uint8_t *raw, size_t raw_len, bool hinted_keyframe, const uint8_t *&out_data,
                   size_t &out_len, bool &is_keyframe, std::vector<uint8_t> &scratch);

private:
    void observe_param_set(const uint8_t *nal, size_t len);
};
