// H.264 encoder worker: owns one backend on its own serial thread and posts one event per submit.
#include "encoder.h"
#include "win_internal.h"
#include "color.h"

#include <d3d11_4.h>

#include <cstdarg>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <exception>
#include <mutex>
#include <new>
#include <process.h>
#include <utility>

namespace {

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

std::string fmt(const char *format, ...) {
    char buffer[512];
    va_list args;
    va_start(args, format);
    vsnprintf(buffer, sizeof(buffer), format, args);
    va_end(args);
    return std::string(buffer);
}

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

    bool has_adapter = false;
    LUID adapter_luid{};
    bool logged_other_adapter = false;
    ComPtr<ID3D11Device> frame_adapter_device;
    LUID frame_adapter_luid{};
    bool frame_adapter_valid = false;
    ComPtr<ID3D11Device> readback_device;
    ComPtr<ID3D11Texture2D> readback_staging;
    uint32_t readback_width = 0;
    uint32_t readback_height = 0;
};

bool same_luid_value(LUID a, LUID b) {
    return a.LowPart == b.LowPart && a.HighPart == b.HighPart;
}

bool adapter_luid_of(IDXGIAdapter1 *adapter, LUID &out) {
    if (!adapter) return false;
    DXGI_ADAPTER_DESC1 desc{};
    if (FAILED(adapter->GetDesc1(&desc))) return false;
    out = desc.AdapterLuid;
    return true;
}

bool device_adapter_luid(ID3D11Device *device, LUID &out) {
    if (!device) return false;
    ComPtr<IDXGIDevice> dxgi_device;
    if (FAILED(device->QueryInterface(__uuidof(IDXGIDevice),
                                      reinterpret_cast<void **>(dxgi_device.GetAddressOf()))) ||
        !dxgi_device) {
        return false;
    }
    ComPtr<IDXGIAdapter> adapter;
    if (FAILED(dxgi_device->GetAdapter(adapter.GetAddressOf())) || !adapter) return false;
    ComPtr<IDXGIAdapter1> adapter1;
    if (FAILED(adapter.As(&adapter1)) || !adapter1) return false;
    return adapter_luid_of(adapter1.Get(), out);
}

ComPtr<IDXGIAdapter1> default_adapter() {
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) {
        win_log("[encoder] CreateDXGIFactory1 failed: 0x%08lX", static_cast<unsigned long>(hr));
        return nullptr;
    }
    ComPtr<IDXGIAdapter1> adapter;
    hr = factory->EnumAdapters1(0, adapter.GetAddressOf());
    if (FAILED(hr) || !adapter) {
        win_log("[encoder] EnumAdapters1(0) failed: 0x%08lX", static_cast<unsigned long>(hr));
        return nullptr;
    }
    return adapter;
}

bool adapter_is_software(IDXGIAdapter1 *adapter) {
    if (!adapter) return false;
    DXGI_ADAPTER_DESC1 desc{};
    if (FAILED(adapter->GetDesc1(&desc))) return false;
    if ((desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0) return true;
    return desc.Description[0] == L'M' && desc.Description[1] == L'i' &&
           desc.Description[2] == L'c' && desc.Description[3] == L'r' &&
           desc.Description[4] == L'o' && desc.Description[5] == L's' &&
           desc.Description[6] == L'o' && desc.Description[7] == L'f' &&
           desc.Description[8] == L't';
}

struct ParentDeviceEntry {
    LUID luid{};
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
};

std::mutex g_parent_cache_mutex;
std::vector<ParentDeviceEntry> g_parent_cache;

bool parent_device_for(const LUID &luid, IDXGIAdapter1 *adapter, ComPtr<ID3D11Device> &device,
                       ComPtr<ID3D11DeviceContext> &context) {
    std::lock_guard<std::mutex> lock(g_parent_cache_mutex);
    for (size_t i = 0; i < g_parent_cache.size();) {
        ParentDeviceEntry &entry = g_parent_cache[i];
        HRESULT removed = entry.device ? entry.device->GetDeviceRemovedReason() : E_FAIL;
        if (FAILED(removed) || !entry.device || !entry.context) {
            win_log("[encoder] cached D3D11 device removed (0x%08lX); recreating",
                    static_cast<unsigned long>(removed));
            g_parent_cache.erase(g_parent_cache.begin() + static_cast<ptrdiff_t>(i));
            continue;
        }
        if (same_luid_value(entry.luid, luid)) {
            device = entry.device;
            context = entry.context;
            return true;
        }
        i++;
    }
    ComPtr<ID3D11Device> created;
    ComPtr<ID3D11DeviceContext> created_context;
    if (!win_create_d3d11_device(adapter, created, created_context)) return false;
    ParentDeviceEntry entry;
    entry.luid = luid;
    entry.device = created;
    entry.context = created_context;
    g_parent_cache.push_back(entry);
    device = created;
    context = created_context;
    return true;
}

bool frame_is_other_adapter(Encoder *encoder, const WinFrame *frame) {
    if (!encoder->has_adapter || !frame->texture.Get() || !frame->device.Get()) return false;
    LUID luid{};
    if (encoder->frame_adapter_device.Get() == frame->device.Get() && encoder->frame_adapter_valid) {
        luid = encoder->frame_adapter_luid;
    } else {
        encoder->frame_adapter_device = frame->device;
        encoder->frame_adapter_valid = device_adapter_luid(frame->device.Get(), luid);
        if (encoder->frame_adapter_valid) encoder->frame_adapter_luid = luid;
    }
    return encoder->frame_adapter_valid && !same_luid_value(luid, encoder->adapter_luid);
}

bool read_frame_to_cpu(Encoder *encoder, const WinFrame *frame, std::vector<uint8_t> &pixels, std::string &error) {
    if (!frame->device || !frame->context || !frame->texture) {
        error = "GPU frame has no device, context or texture";
        return false;
    }
    size_t bytes = 0;
    if (!win_bgra_size(frame->width, frame->height, bytes)) {
        error = "GPU frame has an invalid size";
        return false;
    }
    if (encoder->readback_device.Get() != frame->device.Get() || !encoder->readback_staging ||
        encoder->readback_width != frame->width || encoder->readback_height != frame->height) {
        D3D11_TEXTURE2D_DESC desc{};
        desc.Width = frame->width;
        desc.Height = frame->height;
        desc.MipLevels = 1;
        desc.ArraySize = 1;
        desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        desc.SampleDesc.Count = 1;
        desc.SampleDesc.Quality = 0;
        desc.Usage = D3D11_USAGE_STAGING;
        desc.BindFlags = 0;
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        desc.MiscFlags = 0;
        ComPtr<ID3D11Texture2D> staging;
        HRESULT hr = frame->device->CreateTexture2D(&desc, nullptr, staging.GetAddressOf());
        if (FAILED(hr) || !staging) {
            error = fmt("CreateTexture2D(readback) failed: 0x%08lX", static_cast<unsigned long>(hr));
            return false;
        }
        encoder->readback_device = frame->device;
        encoder->readback_staging = staging;
        encoder->readback_width = frame->width;
        encoder->readback_height = frame->height;
    }
    frame->context->CopyResource(encoder->readback_staging.Get(), frame->texture.Get());
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = frame->context->Map(encoder->readback_staging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        error = fmt("Map(readback) failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    size_t row_bytes = static_cast<size_t>(frame->width) * 4;
    if (mapped.RowPitch < row_bytes) {
        frame->context->Unmap(encoder->readback_staging.Get(), 0);
        error = "readback row pitch is too small";
        return false;
    }
    pixels.resize(bytes);
    const uint8_t *src = static_cast<const uint8_t *>(mapped.pData);
    for (uint32_t row = 0; row < frame->height; row++) {
        memcpy(pixels.data() + static_cast<size_t>(row) * row_bytes,
               src + static_cast<size_t>(row) * mapped.RowPitch, row_bytes);
    }
    frame->context->Unmap(encoder->readback_staging.Get(), 0);
    return true;
}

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
    if (!sample.bytes) {
        win_log("[encoder %u] sample has no bytes handle", encoder->config.id);
        post_dropped(encoder, pts_us);
        return;
    }
    StEvent event{};
    event.kind = ST_EVENT_SAMPLE;
    event.source = encoder->config.id;
    event.handle = sample.bytes;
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
        size_t needed = 0;
        if (!win_bgra_size(frame->width, frame->height, needed) || frame->pixels.size() < needed) {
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
            WinFrame cpu_frame;
            bool proceed = true;
            if (frame_is_other_adapter(encoder, frame)) {
                if (!encoder->logged_other_adapter) {
                    encoder->logged_other_adapter = true;
                    win_log("[encoder %u] frame texture is on another DXGI adapter; reading back to CPU",
                            encoder->config.id);
                }
                std::vector<uint8_t> pixels;
                if (!read_frame_to_cpu(encoder, frame, pixels, error)) {
                    win_log("[encoder %u] readback failed: %s", encoder->config.id, error.c_str());
                    post_dropped(encoder, job.pts_us);
                    proceed = false;
                } else {
                    cpu_frame.width = frame->width;
                    cpu_frame.height = frame->height;
                    cpu_frame.pixels = std::move(pixels);
                    request.frame = &cpu_frame;
                }
            }
            if (proceed) {
                EncodeOutcome outcome;
                uint64_t encode_start = st_now_us();
                bool encoded = encoder->backend->encode(request, outcome, error);
                uint64_t encode_elapsed = st_now_us() - encode_start;
                uint64_t total_us = outcome.total_us != 0 ? outcome.total_us : encode_elapsed;
                st_perf_record(ST_PERF_TOTAL, encoder->config.id, total_us);
                if (!encoded) {
                    win_log("[encoder %u] encode error: %s", encoder->config.id, error.c_str());
                    post_dropped(encoder, job.pts_us);
                } else {
                    st_perf_record(ST_PERF_VP, encoder->config.id, outcome.scale_us);
                    if (outcome.has_wait_in) {
                        st_perf_record(ST_PERF_WAIT_IN, encoder->config.id, outcome.wait_in_us);
                    }
                    uint64_t overhead = outcome.scale_us + outcome.wait_in_us;
                    uint64_t mft_us = outcome.mft_us != 0 ? outcome.mft_us : (total_us > overhead ? total_us - overhead : 0);
                    if (!outcome.has_sample) {
                        st_perf_record(ST_PERF_MFT_NOOUT, encoder->config.id, mft_us);
                        post_dropped(encoder, job.pts_us);
                    } else {
                        st_perf_record(ST_PERF_MFT, encoder->config.id, mft_us);
                        post_sample(encoder, job.pts_us, outcome.sample, outcome.scale_us);
                    }
                }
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

H264Encoder *create_backend(const StEncoderConfig &config, LUID &adapter_luid_out, bool &has_adapter_out,
                            std::string &error) {
    has_adapter_out = false;
    if (config.software != 1) {
        ComPtr<IDXGIAdapter1> adapter;
        if (!win_display_adapter(adapter) || !adapter) adapter = default_adapter();
        // A software adapter has no hardware encoder; creating a D3D11 device for the
        // hardware probe only adds working set to software streams.
        bool hardware_possible = adapter && !adapter_is_software(adapter.Get());
        if (!hardware_possible) {
            win_log("[encoder] no hardware adapter; using software Media Foundation H.264 MFT");
        }
        LUID luid{};
        ComPtr<ID3D11Device> parent_device;
        ComPtr<ID3D11DeviceContext> parent_context;
        bool parent_ok = false;
        if (hardware_possible && adapter_luid_of(adapter.Get(), luid)) {
            parent_ok = parent_device_for(luid, adapter.Get(), parent_device, parent_context);
        } else if (hardware_possible) {
            win_log("[encoder] could not read the DXGI adapter LUID");
        }
        ID3D11Device *device = parent_ok ? parent_device.Get() : nullptr;

        if (hardware_possible) {
            std::string nv_error;
            H264Encoder *nv = nullptr;
            try {
                nv = create_nvenc_encoder(config, device, nv_error);
            } catch (const std::exception &e) {
                nv_error = e.what();
            } catch (...) {
                nv_error = "unknown error";
            }
            if (nv) {
                if (parent_ok) {
                    adapter_luid_out = luid;
                    has_adapter_out = true;
                }
                return nv;
            }
            if (device) {
                win_log("[encoder] direct NVENC unavailable (%s); trying Media Foundation MFT", nv_error.c_str());
            }

            std::string hw_error;
            H264Encoder *hw = nullptr;
            try {
                hw = create_mf_encoder(config, true, device, hw_error);
            } catch (const std::exception &e) {
                hw_error = e.what();
            } catch (...) {
                hw_error = "unknown error";
            }
            if (hw) {
                if (parent_ok) {
                    adapter_luid_out = luid;
                    has_adapter_out = true;
                }
                return hw;
            }
            win_log("[encoder] hardware H.264 MFT unavailable (%s); falling back to software CMSH264EncoderMFT",
                    hw_error.c_str());
        }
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
    WinThreadRole role(ST_THREAD_ROLE_CAPTURE);
    Encoder *encoder = static_cast<Encoder *>(parameter);
    H264Encoder *backend = nullptr;
    {
        std::string create_error;
        LUID adapter_luid{};
        bool has_adapter = false;
        try {
            backend = create_backend(encoder->config, adapter_luid, has_adapter, create_error);
        } catch (const std::exception &e) {
            create_error = e.what();
        } catch (...) {
            create_error = "unknown error";
        }
        encoder->adapter_luid = adapter_luid;
        encoder->has_adapter = has_adapter;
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
    encoder->readback_staging.Reset();
    encoder->readback_device.Reset();
    encoder->frame_adapter_device.Reset();
    encoder_thread_com_cleanup();
    return 0;
}

}  // namespace

bool win_color_bench_force_scalar = false;
bool win_encoder_bench_baseline_enabled = false;

void win_encoder_bench_set_baseline(bool enabled) {
    win_color_bench_force_scalar = enabled;
    win_encoder_bench_baseline_enabled = enabled;
}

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

bool AnnexBNormalizer::normalize(const uint8_t *raw, size_t raw_len, bool hinted_keyframe, const uint8_t *&out_data,
                                 size_t &out_len, bool &is_keyframe, std::vector<uint8_t> &scratch) {
    std::vector<NalRange> nals = split_annex_b(raw, raw_len);
    if (nals.empty()) return false;

    bool has_idr = false;
    std::vector<NalRange> frame_sps;
    std::vector<NalRange> frame_pps;
    std::vector<NalRange> other_nals;
    bool has_aud = false;
    bool order_ok = true;
    int phase = 0;
    bool all_four_byte = true;
    size_t expected_start = 0;

    for (const NalRange &range : nals) {
        if (range.start < 4 || range.start - 4 != expected_start || raw[range.start - 4] != 0 ||
            raw[range.start - 3] != 0 || raw[range.start - 2] != 0 || raw[range.start - 1] != 1) {
            all_four_byte = false;
        }
        expected_start = range.end;
        size_t len = range.end - range.start;
        if (len == 0) continue;
        const uint8_t *nal = raw + range.start;
        uint8_t type = nal[0] & 0x1f;
        switch (type) {
            case 7:
                observe_param_set(nal, len);
                frame_sps.push_back(range);
                if (phase > 1) order_ok = false;
                phase = 1;
                break;
            case 8:
                observe_param_set(nal, len);
                frame_pps.push_back(range);
                if (phase > 2) order_ok = false;
                phase = 2;
                break;
            case 9:
                has_aud = true;
                break;
            case 5:
                has_idr = true;
                other_nals.push_back(range);
                phase = 3;
                break;
            default:
                other_nals.push_back(range);
                phase = 3;
                break;
        }
    }

    if (other_nals.empty()) return false;
    is_keyframe = hinted_keyframe || has_idr;

    // Fast path: the normalized stream is byte-identical to the source buffer.
    bool identity = all_four_byte && !has_aud && order_ok && (raw_len > 0);
    if (identity) {
        if (is_keyframe) {
            identity = !frame_sps.empty() && !frame_pps.empty();
        } else {
            identity = frame_sps.empty() && frame_pps.empty();
        }
    }
    if (identity) {
        out_data = raw;
        out_len = raw_len;
        return true;
    }

    scratch.clear();
    scratch.reserve(raw_len + 64);
    if (is_keyframe) {
        if (!frame_sps.empty()) {
            for (const NalRange &range : frame_sps) push_nal(scratch, raw + range.start, range.end - range.start);
        } else {
            for (const auto &s : sps) push_nal(scratch, s.data(), s.size());
        }
        if (!frame_pps.empty()) {
            for (const NalRange &range : frame_pps) push_nal(scratch, raw + range.start, range.end - range.start);
        } else {
            for (const auto &p : pps) push_nal(scratch, p.data(), p.size());
        }
    }
    for (const NalRange &range : other_nals) push_nal(scratch, raw + range.start, range.end - range.start);
    out_data = scratch.data();
    out_len = scratch.size();
    return true;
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
