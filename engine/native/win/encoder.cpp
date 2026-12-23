// H.264 encoder worker: owns one backend on its own serial thread and posts one event per submit.
#include "encoder.h"

#include <d3d11_4.h>

#include <cmath>
#include <cstdio>
#include <cstring>
#include <exception>
#include <mutex>
#include <new>
#include <process.h>
#include <utility>

namespace {

int clamp_int(int value, int low, int high) {
    if (value < low) return low;
    if (value > high) return high;
    return value;
}

void push_nal(std::vector<uint8_t> &out, const uint8_t *nal, size_t len) {
    static const uint8_t start_code[4] = {0, 0, 0, 1};
    out.insert(out.end(), start_code, start_code + 4);
    out.insert(out.end(), nal, nal + len);
}

struct NalRange {
    size_t start;
    size_t end;
};

std::vector<NalRange> split_annex_b(const uint8_t *data, size_t len) {
    std::vector<std::pair<size_t, size_t>> starts;
    size_t i = 0;
    while (i + 2 < len) {
        if (data[i] == 0 && data[i + 1] == 0) {
            if (data[i + 2] == 1) {
                starts.emplace_back(i, i + 3);
                i += 3;
                continue;
            } else if (i + 3 < len && data[i + 2] == 0 && data[i + 3] == 1) {
                starts.emplace_back(i, i + 4);
                i += 4;
                continue;
            }
        }
        i += 1;
    }
    std::vector<NalRange> nals;
    nals.reserve(starts.size());
    for (size_t idx = 0; idx < starts.size(); idx++) {
        size_t payload_start = starts[idx].second;
        size_t payload_end = idx + 1 < starts.size() ? starts[idx + 1].first : len;
        if (payload_start < payload_end) nals.push_back({payload_start, payload_end});
    }
    return nals;
}

using Microsoft::WRL::ComPtr;

bool same_bytes(const std::vector<uint8_t> &a, const uint8_t *b, size_t len) {
    return a.size() == len && (len == 0 || std::memcmp(a.data(), b, len) == 0);
}

// ---- Jobs and encoder object -----------------------------------------------------------------

enum JobKind : uint32_t { JOB_SUBMIT = 1, JOB_SET_BITRATE = 2 };

struct Job {
    uint32_t kind = 0;
    StHandle frame = 0;
    uint64_t pts_us = 0;
    uint32_t flags = 0;
    uint32_t bitrate = 0;
    uint32_t high_bitrate = 0;
};

struct Encoder {
    StHandle queue = 0;
    StEncoderConfig config{};

    CRITICAL_SECTION lock{};
    CONDITION_VARIABLE ready{};
    bool init_done = false;
    bool init_ok = false;

    std::vector<Job> jobs;
    size_t job_head = 0;
    size_t job_count = 0;
    bool closing = false;

    HANDLE thread = nullptr;
    H264Encoder *backend = nullptr;
};

bool push_job_locked(Encoder *encoder, const Job &job) {
    if (encoder->job_count == encoder->jobs.size()) {
        size_t capacity = encoder->jobs.empty() ? 64 : encoder->jobs.size() * 2;
        std::vector<Job> grown(capacity);
        for (size_t i = 0; i < encoder->job_count; i++) {
            grown[i] = encoder->jobs[(encoder->job_head + i) % encoder->jobs.size()];
        }
        encoder->jobs.swap(grown);
        encoder->job_head = 0;
    }
    encoder->jobs[(encoder->job_head + encoder->job_count) % encoder->jobs.size()] = job;
    encoder->job_count++;
    return true;
}

void post_dropped(Encoder *encoder, uint64_t pts_us) {
    StEvent event{};
    event.kind = ST_EVENT_SAMPLE_DROPPED;
    event.source = encoder->config.id;
    event.a = pts_us;
    st_queue_post(encoder->queue, &event);
}

void post_sample(Encoder *encoder, uint64_t pts_us, const EncodedSample &sample, uint64_t scale_us) {
    StHandle bytes = st_bytes_new(sample.annex_b.data(), sample.annex_b.size());
    if (!bytes) {
        win_log("[encoder %u] st_bytes_new failed for %llu byte sample", encoder->config.id,
                (unsigned long long)sample.annex_b.size());
        post_dropped(encoder, pts_us);
        return;
    }
    StEvent event{};
    event.kind = ST_EVENT_SAMPLE;
    event.source = encoder->config.id;
    event.handle = bytes;
    event.a = pts_us;
    event.b = sample.keyframe ? 1 : 0;
    event.c = scale_us;
    st_queue_post(encoder->queue, &event);
}

bool validate_request(const Encoder *encoder, WinFrame *frame, EncodeRequest &request, std::string &error) {
    if (!frame) {
        error = "frame handle is invalid";
        return false;
    }
    if (!frame->width || !frame->height) {
        error = "frame has zero size";
        return false;
    }
    if (frame->width > 0x7FFFFFFFu || frame->height > 0x7FFFFFFFu) {
        error = "frame is too large";
        return false;
    }
    bool gpu = frame->texture.Get() != nullptr;
    if (!gpu) {
        uint64_t needed = (uint64_t)frame->width * (uint64_t)frame->height * 4u;
        if (frame->pixels.size() < needed) {
            error = "CPU frame buffer is smaller than its dimensions";
            return false;
        }
    }
    request.frame = frame;
    request.out_width = encoder->config.width;
    request.out_height = encoder->config.height;
    if (encoder->config.crop.width != 0) {
        uint64_t x = encoder->config.crop.x;
        uint64_t y = encoder->config.crop.y;
        uint64_t w = encoder->config.crop.width;
        uint64_t h = encoder->config.crop.height;
        if (h == 0 || x + w > frame->width || y + h > frame->height || x > 0x7FFFFFFFu ||
            y > 0x7FFFFFFFu || w > 0x7FFFFFFFu || h > 0x7FFFFFFFu) {
            error = "crop rectangle is outside the frame";
            return false;
        }
        request.has_crop = true;
        request.crop_x = encoder->config.crop.x;
        request.crop_y = encoder->config.crop.y;
        request.crop_w = encoder->config.crop.width;
        request.crop_h = encoder->config.crop.height;
    }
    return true;
}

void process_job(Encoder *encoder, const Job &job) {
    if (job.kind == JOB_SET_BITRATE) {
        try {
            encoder->backend->set_bitrate(job.bitrate, job.high_bitrate);
        } catch (const std::exception &e) {
            win_log("[encoder %u] set_bitrate failed: %s", encoder->config.id, e.what());
        } catch (...) {
            win_log("[encoder %u] set_bitrate failed: unknown error", encoder->config.id);
        }
        return;
    }

    WinFrame *frame = job.frame ? win_frame(job.frame) : nullptr;
    try {
        EncodeRequest request;
        std::string error;
        if (!validate_request(encoder, frame, request, error)) {
            win_log("[encoder %u] %s", encoder->config.id, error.c_str());
            post_dropped(encoder, job.pts_us);
        } else {
            request.pts_us = job.pts_us;
            request.force_keyframe = (job.flags & ST_ENCODE_KEYFRAME) != 0;
            request.high_quality = (job.flags & ST_ENCODE_HIGH_BITRATE) != 0;
            EncodeOutcome outcome;
            if (!encoder->backend->encode(request, outcome, error)) {
                win_log("[encoder %u] encode error: %s", encoder->config.id, error.c_str());
                post_dropped(encoder, job.pts_us);
            } else if (!outcome.has_sample) {
                post_dropped(encoder, job.pts_us);
            } else {
                post_sample(encoder, job.pts_us, outcome.sample, outcome.scale_us);
            }
        }
    } catch (const std::exception &e) {
        win_log("[encoder %u] encode error: %s", encoder->config.id, e.what());
        post_dropped(encoder, job.pts_us);
    } catch (...) {
        win_log("[encoder %u] encode error: unknown error", encoder->config.id);
        post_dropped(encoder, job.pts_us);
    }
    if (job.frame) st_frame_release(job.frame);
}

// ---- Backend creation ------------------------------------------------------------------------

HRESULT create_default_d3d_device(ComPtr<ID3D11Device> &device, ComPtr<ID3D11DeviceContext> &context) {
    static const D3D_FEATURE_LEVEL levels[2] = {D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0};
    HRESULT hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr,
                                   D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT, levels, 2,
                                   D3D11_SDK_VERSION, device.GetAddressOf(), nullptr, context.GetAddressOf());
    if (FAILED(hr)) {
        device.Reset();
        context.Reset();
        hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, D3D11_CREATE_DEVICE_BGRA_SUPPORT, levels, 2,
                               D3D11_SDK_VERSION, device.GetAddressOf(), nullptr, context.GetAddressOf());
    }
    if (FAILED(hr)) return hr;
    if (!device || !context) return E_FAIL;
    ComPtr<ID3D11Multithread> multithread;
    if (SUCCEEDED(device.As(&multithread))) multithread->SetMultithreadProtected(TRUE);
    return S_OK;
}

std::once_flag g_parent_once;
ComPtr<ID3D11Device> g_parent_device;
ComPtr<ID3D11DeviceContext> g_parent_context;

void init_parent_device() {
    HRESULT hr = create_default_d3d_device(g_parent_device, g_parent_context);
    if (FAILED(hr)) {
        win_log("[encoder] D3D11CreateDevice (default adapter) failed (0x%08x); hardware encoders unchecked",
                (unsigned)hr);
    }
}

H264Encoder *create_backend(const StEncoderConfig &config, std::string &error) {
    if (config.software != 1) {
        std::call_once(g_parent_once, init_parent_device);
        ID3D11Device *device = g_parent_device.Get();

        std::string nv_error;
        H264Encoder *nv = nullptr;
        try {
            nv = create_nvenc_encoder(config, device, nv_error);
        } catch (const std::exception &e) {
            nv_error = e.what();
        } catch (...) {
            nv_error = "unknown error";
        }
        if (nv) return nv;
        win_log("[encoder] direct NVENC unavailable (%s); trying Media Foundation MFT", nv_error.c_str());

        std::string hw_error;
        H264Encoder *hw = nullptr;
        try {
            hw = create_mf_encoder(config, true, device, hw_error);
        } catch (const std::exception &e) {
            hw_error = e.what();
        } catch (...) {
            hw_error = "unknown error";
        }
        if (hw) return hw;
        win_log("[encoder] hardware H.264 MFT unavailable (%s); falling back to software CMSH264EncoderMFT",
                hw_error.c_str());
    }

    std::string sw_error;
    H264Encoder *sw = nullptr;
    try {
        sw = create_mf_encoder(config, false, nullptr, sw_error);
    } catch (const std::exception &e) {
        sw_error = e.what();
    } catch (...) {
        sw_error = "unknown error";
    }
    if (!sw) {
        error = sw_error.empty() ? "software H.264 encoder unavailable" : sw_error;
        return nullptr;
    }
    return sw;
}

unsigned __stdcall encoder_thread_main(void *parameter) {
    Encoder *encoder = static_cast<Encoder *>(parameter);
    H264Encoder *backend = nullptr;
    {
        std::string create_error;
        try {
            backend = create_backend(encoder->config, create_error);
        } catch (const std::exception &e) {
            create_error = e.what();
        } catch (...) {
            create_error = "unknown error";
        }
        EnterCriticalSection(&encoder->lock);
        encoder->backend = backend;
        encoder->init_ok = backend != nullptr;
        encoder->init_done = true;
        WakeAllConditionVariable(&encoder->ready);
        LeaveCriticalSection(&encoder->lock);
        if (!backend) {
            if (!create_error.empty()) {
                win_log("[encoder %u] creation failed: %s", encoder->config.id, create_error.c_str());
            }
            encoder_thread_com_cleanup();
            return 0;
        }
    }

    try {
        for (;;) {
            Job job;
            bool have_job = false;
            bool closing = false;
            EnterCriticalSection(&encoder->lock);
            for (;;) {
                if (encoder->job_count > 0) {
                    job = encoder->jobs[encoder->job_head];
                    encoder->job_head = (encoder->job_head + 1) % encoder->jobs.size();
                    encoder->job_count--;
                    have_job = true;
                    break;
                }
                if (encoder->closing) {
                    closing = true;
                    break;
                }
                SleepConditionVariableCS(&encoder->ready, &encoder->lock, INFINITE);
            }
            LeaveCriticalSection(&encoder->lock);
            if (!have_job) {
                if (closing) break;
                continue;
            }
            process_job(encoder, job);
        }
    } catch (const std::exception &e) {
        win_log("[encoder %u] worker failed: %s", encoder->config.id, e.what());
    } catch (...) {
        win_log("[encoder %u] worker failed: unknown error", encoder->config.id);
    }
    delete backend;
    encoder_thread_com_cleanup();
    return 0;
}

}  // namespace

// ---- Annex-B normalizer ----------------------------------------------------------------------

void AnnexBNormalizer::observe_param_set(const uint8_t *nal, size_t len) {
    if (len == 0) return;
    switch (nal[0] & 0x1f) {
        case 7: {
            bool present = false;
            for (const auto &s : sps) {
                if (same_bytes(s, nal, len)) {
                    present = true;
                    break;
                }
            }
            if (!present) {
                sps.clear();
                sps.emplace_back(nal, nal + len);
            }
            break;
        }
        case 8: {
            bool present = false;
            for (const auto &p : pps) {
                if (same_bytes(p, nal, len)) {
                    present = true;
                    break;
                }
            }
            if (!present) {
                pps.clear();
                pps.emplace_back(nal, nal + len);
            }
            break;
        }
        default:
            break;
    }
}

void AnnexBNormalizer::seed_parameter_sets(const uint8_t *data, size_t len) {
    for (const NalRange &range : split_annex_b(data, len)) {
        observe_param_set(data + range.start, range.end - range.start);
    }
}

bool AnnexBNormalizer::normalize(const uint8_t *raw, size_t raw_len, bool hinted_keyframe, std::vector<uint8_t> &out,
                                 bool &is_keyframe) {
    std::vector<NalRange> nals = split_annex_b(raw, raw_len);
    if (nals.empty()) return false;

    bool has_idr = false;
    std::vector<NalRange> frame_sps;
    std::vector<NalRange> frame_pps;
    std::vector<NalRange> other_nals;

    for (const NalRange &range : nals) {
        size_t len = range.end - range.start;
        if (len == 0) continue;
        const uint8_t *nal = raw + range.start;
        switch (nal[0] & 0x1f) {
            case 7:
                observe_param_set(nal, len);
                frame_sps.push_back(range);
                break;
            case 8:
                observe_param_set(nal, len);
                frame_pps.push_back(range);
                break;
            case 9:
                // Drop Access Unit Delimiters so keyframes start directly with SPS + PPS.
                break;
            case 5:
                has_idr = true;
                other_nals.push_back(range);
                break;
            default:
                other_nals.push_back(range);
                break;
        }
    }

    if (other_nals.empty()) return false;

    is_keyframe = hinted_keyframe || has_idr;
    out.clear();
    out.reserve(raw_len + 64);

    if (is_keyframe) {
        if (!frame_sps.empty()) {
            for (const NalRange &range : frame_sps) push_nal(out, raw + range.start, range.end - range.start);
        } else {
            for (const auto &s : sps) push_nal(out, s.data(), s.size());
        }
        if (!frame_pps.empty()) {
            for (const NalRange &range : frame_pps) push_nal(out, raw + range.start, range.end - range.start);
        } else {
            for (const auto &p : pps) push_nal(out, p.data(), p.size());
        }
    }

    for (const NalRange &range : other_nals) push_nal(out, raw + range.start, range.end - range.start);
    return true;
}

// ---- Color conversion ------------------------------------------------------------------------

void bgra_to_nv12(const uint8_t *bgra, size_t stride, uint32_t width, uint32_t height, std::vector<uint8_t> &dst) {
    size_t w = width;
    size_t h = height;
    if (w == 0 || h == 0) {
        dst.clear();
        return;
    }
    size_t y_len = w * h;
    size_t uv_len = w * (h / 2);
    dst.resize(y_len + uv_len, 0);
    uint8_t *y_plane = dst.data();
    uint8_t *uv_plane = dst.data() + y_len;

    // BT.709 studio-range fixed-point coefficients (>> 8):
    // Y  = (( 47*R + 157*G +  16*B + 128) >> 8) + 16
    // Cb = ((-26*R -  87*G + 112*B + 128) >> 8) + 128
    // Cr = ((112*R - 102*G -  10*B + 128) >> 8) + 128
    for (size_t row = 0; row + 1 < h; row += 2) {
        const uint8_t *row0 = bgra + row * stride;
        const uint8_t *row1 = bgra + (row + 1) * stride;
        uint8_t *y0_out = y_plane + row * w;
        uint8_t *y1_out = y0_out + w;
        uint8_t *uv_out = uv_plane + (row / 2) * w;
        for (size_t col = 0; col + 1 < w; col += 2) {
            size_t i0 = col * 4;
            size_t i1 = i0 + 4;
            int b00 = row0[i0], g00 = row0[i0 + 1], r00 = row0[i0 + 2];
            int b01 = row0[i1], g01 = row0[i1 + 1], r01 = row0[i1 + 2];
            int b10 = row1[i0], g10 = row1[i0 + 1], r10 = row1[i0 + 2];
            int b11 = row1[i1], g11 = row1[i1 + 1], r11 = row1[i1 + 2];

            y0_out[col] = (uint8_t)clamp_int(((47 * r00 + 157 * g00 + 16 * b00 + 128) >> 8) + 16, 16, 235);
            y0_out[col + 1] = (uint8_t)clamp_int(((47 * r01 + 157 * g01 + 16 * b01 + 128) >> 8) + 16, 16, 235);
            y1_out[col] = (uint8_t)clamp_int(((47 * r10 + 157 * g10 + 16 * b10 + 128) >> 8) + 16, 16, 235);
            y1_out[col + 1] = (uint8_t)clamp_int(((47 * r11 + 157 * g11 + 16 * b11 + 128) >> 8) + 16, 16, 235);

            int r_avg = (r00 + r01 + r10 + r11 + 2) >> 2;
            int g_avg = (g00 + g01 + g10 + g11 + 2) >> 2;
            int b_avg = (b00 + b01 + b10 + b11 + 2) >> 2;
            int u = clamp_int(((-26 * r_avg - 87 * g_avg + 112 * b_avg + 128) >> 8) + 128, 16, 240);
            int v = clamp_int(((112 * r_avg - 102 * g_avg - 10 * b_avg + 128) >> 8) + 128, 16, 240);
            uv_out[col] = (uint8_t)u;
            uv_out[col + 1] = (uint8_t)v;
        }
    }
}

void bgra_region_to_nv12(const uint8_t *bgra, size_t stride, uint32_t x, uint32_t y, uint32_t tile_w,
                         uint32_t tile_h, std::vector<uint8_t> &dst) {
    size_t w = tile_w;
    size_t h = tile_h;
    if (w == 0 || h == 0) {
        dst.clear();
        return;
    }
    size_t ox = x;
    size_t oy = y;
    size_t y_len = w * h;
    size_t uv_len = w * (h / 2);
    dst.resize(y_len + uv_len, 0);
    uint8_t *y_plane = dst.data();
    uint8_t *uv_plane = dst.data() + y_len;

    for (size_t row = 0; row + 1 < h; row += 2) {
        const uint8_t *row0 = bgra + (oy + row) * stride + ox * 4;
        const uint8_t *row1 = bgra + (oy + row + 1) * stride + ox * 4;
        uint8_t *y0_out = y_plane + row * w;
        uint8_t *y1_out = y0_out + w;
        uint8_t *uv_out = uv_plane + (row / 2) * w;
        for (size_t col = 0; col + 1 < w; col += 2) {
            size_t i0 = col * 4;
            size_t i1 = i0 + 4;
            int b00 = row0[i0], g00 = row0[i0 + 1], r00 = row0[i0 + 2];
            int b01 = row0[i1], g01 = row0[i1 + 1], r01 = row0[i1 + 2];
            int b10 = row1[i0], g10 = row1[i0 + 1], r10 = row1[i0 + 2];
            int b11 = row1[i1], g11 = row1[i1 + 1], r11 = row1[i1 + 2];

            y0_out[col] = (uint8_t)clamp_int(((47 * r00 + 157 * g00 + 16 * b00 + 128) >> 8) + 16, 16, 235);
            y0_out[col + 1] = (uint8_t)clamp_int(((47 * r01 + 157 * g01 + 16 * b01 + 128) >> 8) + 16, 16, 235);
            y1_out[col] = (uint8_t)clamp_int(((47 * r10 + 157 * g10 + 16 * b10 + 128) >> 8) + 16, 16, 235);
            y1_out[col + 1] = (uint8_t)clamp_int(((47 * r11 + 157 * g11 + 16 * b11 + 128) >> 8) + 16, 16, 235);

            int r_avg = (r00 + r01 + r10 + r11 + 2) >> 2;
            int g_avg = (g00 + g01 + g10 + g11 + 2) >> 2;
            int b_avg = (b00 + b01 + b10 + b11 + 2) >> 2;
            int u = clamp_int(((-26 * r_avg - 87 * g_avg + 112 * b_avg + 128) >> 8) + 128, 16, 240);
            int v = clamp_int(((112 * r_avg - 102 * g_avg - 10 * b_avg + 128) >> 8) + 128, 16, 240);
            uv_out[col] = (uint8_t)u;
            uv_out[col + 1] = (uint8_t)v;
        }
    }
}

void resize_bgra(const uint8_t *src, size_t src_stride, uint32_t src_w, uint32_t src_h, uint32_t dst_w,
                 uint32_t dst_h, std::vector<uint8_t> &dst) {
    if (src_w == dst_w && src_h == dst_h && src_stride == (size_t)src_w * 4) {
        dst.assign(src, src + (size_t)src_w * src_h * 4);
        return;
    }
    if (src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0) {
        dst.clear();
        return;
    }
    dst.assign((size_t)dst_w * dst_h * 4, 0);
    size_t sw = src_w;
    size_t sh = src_h;
    size_t dw = dst_w;
    size_t dh = dst_h;
    for (size_t y = 0; y < dh; y++) {
        double sy = ((double)y + 0.5) * (double)sh / (double)dh - 0.5;
        if (sy < 0.0) sy = 0.0;
        double max_sy = (double)(sh - 1);
        if (sy > max_sy) sy = max_sy;
        size_t y0 = (size_t)std::floor(sy);
        size_t y1 = y0 + 1 < sh ? y0 + 1 : sh - 1;
        double fy = sy - (double)y0;
        for (size_t x = 0; x < dw; x++) {
            double sx = ((double)x + 0.5) * (double)sw / (double)dw - 0.5;
            if (sx < 0.0) sx = 0.0;
            double max_sx = (double)(sw - 1);
            if (sx > max_sx) sx = max_sx;
            size_t x0 = (size_t)std::floor(sx);
            size_t x1 = x0 + 1 < sw ? x0 + 1 : sw - 1;
            double fx = sx - (double)x0;
            size_t i00 = y0 * src_stride + x0 * 4;
            size_t i10 = y0 * src_stride + x1 * 4;
            size_t i01 = y1 * src_stride + x0 * 4;
            size_t i11 = y1 * src_stride + x1 * 4;
            size_t out = (y * dw + x) * 4;
            for (size_t c = 0; c < 4; c++) {
                double top = (double)src[i00 + c] * (1.0 - fx) + (double)src[i10 + c] * fx;
                double bot = (double)src[i01 + c] * (1.0 - fx) + (double)src[i11 + c] * fx;
                double value = std::round(top * (1.0 - fy) + bot * fy);
                if (value < 0.0) value = 0.0;
                if (value > 255.0) value = 255.0;
                dst[out + c] = (uint8_t)value;
            }
        }
    }
}

// ---- Platform API ----------------------------------------------------------------------------

extern "C" {

StHandle st_encoder_new(StHandle queue, const StEncoderConfig *config) {
    try {
        if (!config) {
            win_log("[encoder] st_encoder_new called without a config");
            return 0;
        }
        if (config->width <= 1 || config->height <= 1 || (config->width & 1) != 0 ||
            (config->height & 1) != 0 || config->width > 0x7FFFFFFFu || config->height > 0x7FFFFFFFu) {
            win_log("[encoder %u] invalid size %ux%u", config->id, config->width, config->height);
            return 0;
        }
        if (config->crop.width != 0 &&
            ((config->crop.width & 1) != 0 || (config->crop.height & 1) != 0 || (config->crop.height == 0) ||
             config->crop.width > 0x7FFFFFFFu || config->crop.height > 0x7FFFFFFFu)) {
            win_log("[encoder %u] invalid crop %ux%u", config->id, config->crop.width, config->crop.height);
            return 0;
        }
        if (!queue) {
            win_log("[encoder %u] missing event queue", config->id);
            return 0;
        }
        std::unique_ptr<Encoder> holder(new Encoder());
        Encoder *encoder = holder.get();
        encoder->queue = queue;
        encoder->config = *config;
        InitializeCriticalSection(&encoder->lock);
        InitializeConditionVariable(&encoder->ready);
        encoder->jobs.resize(64);
        encoder->thread = (HANDLE)_beginthreadex(nullptr, 0, encoder_thread_main, encoder, 0, nullptr);
        if (!encoder->thread) {
            DWORD last_error = GetLastError();
            win_log("[encoder %u] _beginthreadex failed (error %lu)", config->id, (unsigned long)last_error);
            DeleteCriticalSection(&encoder->lock);
            return 0;
        }
        EnterCriticalSection(&encoder->lock);
        while (!encoder->init_done) SleepConditionVariableCS(&encoder->ready, &encoder->lock, INFINITE);
        bool ok = encoder->init_ok;
        LeaveCriticalSection(&encoder->lock);
        if (!ok) {
            WaitForSingleObject(encoder->thread, INFINITE);
            CloseHandle(encoder->thread);
            DeleteCriticalSection(&encoder->lock);
            return 0;
        }
        return (StHandle)(uintptr_t)holder.release();
    } catch (const std::exception &e) {
        win_log("[encoder] st_encoder_new failed: %s", e.what());
        return 0;
    } catch (...) {
        win_log("[encoder] st_encoder_new failed: unknown error");
        return 0;
    }
}

void st_encoder_submit(StHandle handle, StHandle frame, uint64_t pts_us, uint32_t flags) {
    Encoder *encoder = (Encoder *)(uintptr_t)handle;
    if (!encoder) return;
    try {
        if (frame) st_frame_retain(frame);
        Job job;
        job.kind = JOB_SUBMIT;
        job.frame = frame;
        job.pts_us = pts_us;
        job.flags = flags;
        bool pushed = false;
        EnterCriticalSection(&encoder->lock);
        try {
            pushed = push_job_locked(encoder, job);
        } catch (...) {
            pushed = false;
        }
        if (pushed) WakeConditionVariable(&encoder->ready);
        LeaveCriticalSection(&encoder->lock);
        if (!pushed) {
            if (frame) st_frame_release(frame);
            win_log("[encoder %u] job queue allocation failed", encoder->config.id);
            post_dropped(encoder, pts_us);
        }
    } catch (const std::exception &e) {
        win_log("[encoder %u] submit failed: %s", encoder->config.id, e.what());
        post_dropped(encoder, pts_us);
    } catch (...) {
        win_log("[encoder %u] submit failed: unknown error", encoder->config.id);
        post_dropped(encoder, pts_us);
    }
}

void st_encoder_set_bitrate(StHandle handle, uint32_t bitrate, uint32_t high_bitrate) {
    Encoder *encoder = (Encoder *)(uintptr_t)handle;
    if (!encoder) return;
    try {
        Job job;
        job.kind = JOB_SET_BITRATE;
        job.bitrate = bitrate;
        job.high_bitrate = high_bitrate;
        bool pushed = false;
        EnterCriticalSection(&encoder->lock);
        try {
            pushed = push_job_locked(encoder, job);
        } catch (...) {
            pushed = false;
        }
        if (pushed) WakeConditionVariable(&encoder->ready);
        LeaveCriticalSection(&encoder->lock);
        if (!pushed) win_log("[encoder %u] set_bitrate queue allocation failed", encoder->config.id);
    } catch (const std::exception &e) {
        win_log("[encoder %u] set_bitrate failed: %s", encoder->config.id, e.what());
    } catch (...) {
        win_log("[encoder %u] set_bitrate failed: unknown error", encoder->config.id);
    }
}

void st_encoder_free(StHandle handle) {
    Encoder *encoder = (Encoder *)(uintptr_t)handle;
    if (!encoder) return;
    try {
        EnterCriticalSection(&encoder->lock);
        encoder->closing = true;
        WakeAllConditionVariable(&encoder->ready);
        LeaveCriticalSection(&encoder->lock);
        WaitForSingleObject(encoder->thread, INFINITE);
        CloseHandle(encoder->thread);
        encoder->thread = nullptr;
        DeleteCriticalSection(&encoder->lock);
        delete encoder;
    } catch (...) {
        win_log("[encoder] st_encoder_free failed");
    }
}

}  // extern "C"
