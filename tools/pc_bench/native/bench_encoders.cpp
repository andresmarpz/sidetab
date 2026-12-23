// Hardware H.264 encoder benchmark: direct NVENC, Media Foundation hardware/software MFT.
#include "bench_common.h"

#include "encoder.h"

#include <dxgi1_2.h>

#include <algorithm>
#include <atomic>
#include <functional>
#include <memory>
#include <thread>

namespace bench {

namespace {

const uint8_t kFont[16][7] = {
    {0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E}, {0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x1F},
    {0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F}, {0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F},
    {0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04}, {0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11},
    {0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10}, {0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10},
    {0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11}, {0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E},
    {0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E}, {0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11},
    {0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11}, {0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11},
    {0x0E, 0x13, 0x15, 0x15, 0x15, 0x19, 0x0E}, {0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11},
};

void fill_bench_frame(std::vector<uint8_t> &pixels, uint32_t width, uint32_t height,
                      uint32_t frame_index) {
    pixels.resize(static_cast<size_t>(width) * height * 4);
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
            const uint8_t *glyph = kFont[code & 15u];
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
}

bool pick_adapter(ComPtr<IDXGIAdapter1> &out, std::string &name, bool &has_nvidia) {
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1),
                                    reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) return false;
    ComPtr<IDXGIAdapter1> first_hw;
    std::string first_name;
    for (UINT index = 0;; ++index) {
        ComPtr<IDXGIAdapter1> adapter;
        if (FAILED(factory->EnumAdapters1(index, adapter.GetAddressOf())) || !adapter) break;
        DXGI_ADAPTER_DESC1 desc{};
        if (FAILED(adapter->GetDesc1(&desc))) continue;
        if ((desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0) continue;
        if (desc.VendorId == 0x1414 && desc.DeviceId == 0x008c) continue;
        std::string dname = wide_to_utf8(desc.Description, wcsnlen(desc.Description, 128));
        if (!first_hw) {
            first_hw = adapter;
            first_name = dname;
        }
        if (desc.VendorId == 0x10DE) {
            out = adapter;
            name = dname;
            has_nvidia = true;
            return true;
        }
    }
    if (first_hw) {
        out = first_hw;
        name = first_name;
        has_nvidia = false;
        return true;
    }
    return false;
}

struct FrameSet {
    uint32_t width = 0, height = 0;
    bool gpu = false;
    std::vector<std::vector<uint8_t>> bgra;
    std::vector<std::unique_ptr<WinFrame>> frames;
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    std::vector<ComPtr<ID3D11Texture2D>> textures;

    ~FrameSet() {
        frames.clear();
        textures.clear();
    }
};

bool make_frame_set(FrameSet &fs, uint32_t width, uint32_t height, int count,
                    ID3D11Device *device, ID3D11DeviceContext *context) {
    fs.width = width;
    fs.height = height;
    if (device && context) {
        fs.device = device;
        fs.context = context;
        fs.gpu = true;
    }
    for (int i = 0; i < count; ++i) {
        std::unique_ptr<WinFrame> frame(new WinFrame());
        frame->width = width;
        frame->height = height;
        std::vector<uint8_t> pixels;
        fill_bench_frame(pixels, width, height, static_cast<uint32_t>(i));
        if (fs.gpu) {
            D3D11_TEXTURE2D_DESC desc{};
            desc.Width = width;
            desc.Height = height;
            desc.MipLevels = 1;
            desc.ArraySize = 1;
            desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
            desc.SampleDesc.Count = 1;
            desc.Usage = D3D11_USAGE_DEFAULT;
            desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
            desc.MiscFlags = D3D11_RESOURCE_MISC_SHARED;
            ComPtr<ID3D11Texture2D> texture;
            HRESULT hr = device->CreateTexture2D(&desc, nullptr, texture.GetAddressOf());
            if (FAILED(hr) || !texture) return false;
            context->UpdateSubresource(texture.Get(), 0, nullptr, pixels.data(), width * 4, 0);
            D3D11_QUERY_DESC qd{};
            qd.Query = D3D11_QUERY_EVENT;
            ComPtr<ID3D11Query> query;
            if (SUCCEEDED(device->CreateQuery(&qd, query.GetAddressOf())) && query) {
                context->End(query.Get());
                context->Flush();
                uint64_t deadline = st_now_us() + 500000;
                for (;;) {
                    BOOL done = FALSE;
                    HRESULT dhr = context->GetData(query.Get(), &done, sizeof(done), 0);
                    if (FAILED(dhr) || done != FALSE || st_now_us() > deadline) break;
                    Sleep(0);
                }
            }
            ComPtr<IDXGIResource> resource;
            hr = texture.As(&resource);
            if (FAILED(hr) || !resource) return false;
            HANDLE shared = nullptr;
            hr = resource->GetSharedHandle(&shared);
            if (FAILED(hr) || !shared) return false;
            frame->device = fs.device;
            frame->context = fs.context;
            frame->texture = texture;
            frame->shared_handle = shared;
            fs.textures.push_back(texture);
        } else {
            frame->pixels = pixels;
        }
        fs.bgra.push_back(std::move(pixels));
        fs.frames.push_back(std::move(frame));
    }
    return true;
}

void write_reference_rgb(const FrameSet &fs, size_t frame_index, const StEncoderConfig &cfg,
                         std::vector<uint8_t> &rgb, uint32_t &out_w, uint32_t &out_h) {
    out_w = cfg.crop.width ? cfg.crop.width : fs.width;
    out_h = cfg.crop.height ? cfg.crop.height : fs.height;
    uint32_t sx = cfg.crop.width ? cfg.crop.x : 0;
    uint32_t sy = cfg.crop.height ? cfg.crop.y : 0;
    const std::vector<uint8_t> &bgra = fs.bgra[frame_index % fs.bgra.size()];
    rgb.resize(static_cast<size_t>(out_w) * out_h * 3);
    for (uint32_t y = 0; y < out_h; ++y) {
        const uint8_t *src = bgra.data() + (static_cast<size_t>(sy + y) * fs.width + sx) * 4;
        uint8_t *dst = rgb.data() + static_cast<size_t>(y) * out_w * 3;
        for (uint32_t x = 0; x < out_w; ++x) {
            dst[x * 3] = src[x * 4 + 2];
            dst[x * 3 + 1] = src[x * 4 + 1];
            dst[x * 3 + 2] = src[x * 4];
        }
    }
}

H264Encoder *create_test_encoder(int kind, const StEncoderConfig &cfg, ID3D11Device *device,
                                 std::string &error) {
    if (kind == 0) return create_nvenc_encoder(cfg, device, error);
    if (kind == 1) return create_mf_encoder(cfg, true, device, error);
    return create_mf_encoder(cfg, false, nullptr, error);
}

struct EncodeSequence {
    bool ok = true;
    std::string error;
    std::vector<double> encode_ms;
    std::vector<double> keyframe_ms;
    std::vector<uint64_t> byte_counts;
    std::vector<uint8_t> stream;
    std::vector<bool> keyframes;
    int drops = 0;
    size_t last_frame_slot = 0;

    double avg_bytes() const {
        if (byte_counts.empty()) return 0.0;
        double sum = 0.0;
        for (uint64_t b : byte_counts) sum += static_cast<double>(b);
        return sum / static_cast<double>(byte_counts.size());
    }
};

bool encode_frames(H264Encoder *encoder, const FrameSet &fs, const StEncoderConfig &cfg,
                   uint32_t total_frames, uint64_t &pts,
                   std::function<bool(uint32_t, uint32_t &, bool &)> frame_index_of,
                   EncodeSequence &out, bool keep_stream) {
    out.ok = true;
    for (uint32_t i = 0; i < total_frames; ++i) {
        uint32_t frame_slot = 0;
        bool force_key = false;
        bool high_quality = false;
        if (!frame_index_of(i, frame_slot, force_key)) {
            out.ok = false;
            out.error = "frame callback failed";
            return false;
        }
        if (i == 0) force_key = true;
        EncodeRequest req;
        req.frame = fs.frames[frame_slot].get();
        req.out_width = cfg.width;
        req.out_height = cfg.height;
        if (cfg.crop.width != 0) {
            req.has_crop = true;
            req.crop_x = cfg.crop.x;
            req.crop_y = cfg.crop.y;
            req.crop_w = cfg.crop.width;
            req.crop_h = cfg.crop.height;
        }
        req.pts_us = pts;
        pts += static_cast<uint64_t>(1000000 / (cfg.fps ? cfg.fps : 60));
        req.force_keyframe = force_key;
        req.high_quality = high_quality;
        EncodeOutcome outcome;
        std::string err;
        uint64_t t0 = st_now_us();
        bool encoded = encoder->encode(req, outcome, err);
        double ms = static_cast<double>(st_now_us() - t0) / 1000.0;
        if (!encoded) {
            out.ok = false;
            out.error = err.empty() ? "encode failed" : err;
            return false;
        }
        if (!outcome.has_sample) {
            out.drops++;
            out.ok = false;
            out.error = "encoder dropped a frame";
            return false;
        }
        size_t len = 0;
        if (outcome.sample.bytes) {
            len = st_bytes_len(outcome.sample.bytes);
            if (keep_stream) {
                size_t at = out.stream.size();
                out.stream.resize(at + len);
                if (len) st_bytes_read(outcome.sample.bytes, out.stream.data() + at, len);
            }
            st_bytes_free(outcome.sample.bytes);
        }
        out.encode_ms.push_back(ms);
        if (outcome.sample.keyframe) out.keyframe_ms.push_back(ms);
        out.byte_counts.push_back(static_cast<uint64_t>(len));
        out.keyframes.push_back(outcome.sample.keyframe);
        out.last_frame_slot = frame_slot;
    }
    return true;
}

std::string join_wide(const std::wstring &dir, const std::string &name) {
    std::wstring wname = utf8_to_wide(name.c_str());
    if (dir.empty()) return wide_to_utf8(wname);
    wchar_t last = dir.back();
    return wide_to_utf8(dir + (last == L'\\' || last == L'/' ? L"" : L"\\") + wname);
}

StEncoderConfig make_cfg(uint32_t width, uint32_t height, uint32_t fps, uint32_t bitrate) {
    StEncoderConfig cfg{};
    cfg.width = width;
    cfg.height = height;
    cfg.fps = fps;
    cfg.bitrate = bitrate;
    cfg.high_bitrate = bitrate;
    cfg.max_qp = 40;
    cfg.software = 0;
    return cfg;
}

std::string summary_or_empty(const EncodeSequence &seq) {
    if (!seq.ok && seq.encode_ms.empty()) return "null";
    return json_summary(seq.encode_ms, true);
}

bool save_stream(const std::wstring &work_dir, const std::string &base, const FrameSet &fs,
                 const StEncoderConfig &cfg, const EncodeSequence &seq, std::string &file,
                 std::string &ref_file, uint32_t &ref_w, uint32_t &ref_h, std::string &error) {
    if (work_dir.empty()) {
        error = "missing --work directory";
        return false;
    }
    file = base + ".h264";
    ref_file = base + ".rgb";
    std::wstring wfile = utf8_to_wide(join_wide(work_dir, file).c_str());
    std::wstring wref = utf8_to_wide(join_wide(work_dir, ref_file).c_str());
    if (!write_file_double(wfile.c_str(), std::string(reinterpret_cast<const char *>(seq.stream.data()),
                                                      seq.stream.size()))) {
        error = "could not write h264";
        return false;
    }
    std::vector<uint8_t> rgb;
    write_reference_rgb(fs, seq.last_frame_slot, cfg, rgb, ref_w, ref_h);
    if (!write_file_double(wref.c_str(), std::string(reinterpret_cast<const char *>(rgb.data()),
                                                     rgb.size()))) {
        error = "could not write reference";
        return false;
    }
    return true;
}

std::string test_json(const EncodeSequence &seq, double create_ms, uint32_t width, uint32_t height,
                      uint32_t fps, const StEncoderConfig &cfg, const std::string &base,
                      bool saved) {
    std::string out = "{";
    out += "\"ok\":" + json_bool(seq.ok);
    if (!seq.ok) out += ",\"error\":" + json_string(seq.error);
    out += ",\"width\":" + json_int(width) + ",\"height\":" + json_int(height) +
           ",\"fps\":" + json_int(fps);
    out += ",\"create_ms\":" + json_num(create_ms);
    out += ",\"frames\":" + json_int(static_cast<long long>(seq.encode_ms.size()));
    out += ",\"encode_ms\":" + summary_or_empty(seq);
    out += ",\"keyframe_ms\":" + (seq.keyframe_ms.empty() ? "null" : json_summary(seq.keyframe_ms, true));
    out += ",\"bytes_avg\":" + json_num(seq.avg_bytes(), 1);
    uint64_t total = 0;
    for (uint64_t b : seq.byte_counts) total += b;
    out += ",\"bytes_total\":" + json_u64(total);
    out += ",\"drops\":" + json_int(seq.drops);
    if (saved && !base.empty()) {
        out += ",\"file\":" + json_string(base + ".h264");
        out += ",\"ref\":" + json_string(base + ".rgb");
        uint32_t rw = cfg.crop.width ? cfg.crop.width : width;
        uint32_t rh = cfg.crop.height ? cfg.crop.height : height;
        out += ",\"ref_width\":" + json_int(rw) + ",\"ref_height\":" + json_int(rh);
    }
    out += "}";
    return out;
}

}  // namespace

std::string run_encoders_bench(const Args &args) {
    const std::wstring work = args.option(L"--work", L"");
    ComPtr<IDXGIAdapter1> adapter;
    std::string adapter_name;
    bool has_nvidia = false;
    bool have_adapter = pick_adapter(adapter, adapter_name, has_nvidia);
    ComPtr<ID3D11Device> parent_device;
    ComPtr<ID3D11DeviceContext> parent_context;
    bool parent_ok = false;
    if (have_adapter) {
        parent_ok = win_create_d3d11_device(adapter.Get(), parent_device, parent_context);
    }
    std::string result = "{\"ok\":true";
    result += ",\"adapter\":" + json_string(adapter_name);
    result += ",\"nvidia_adapter\":" + json_bool(has_nvidia);
    result += ",\"gpu_parent_device\":" + json_bool(parent_ok);
    result += ",\"backends\":[";

    struct Backend {
        int kind;
        const char *key;
        const char *label;
    };
    Backend backends[3] = {
        {0, "nvenc", "NVENC direct"},
        {1, "mf_hardware", "Media Foundation hardware MFT"},
        {2, "mf_software", "Media Foundation software MFT (fallback check)"},
    };
    bool first_backend = true;
    for (const Backend &backend : backends) {
        if (!first_backend) result += ",";
        first_backend = false;
        result += "{\"key\":" + json_string(backend.key) + ",\"label\":" + json_string(backend.label);
        result += ",\"tests\":{";
        bool first_test = true;
        std::string first_error;
        auto begin_test = [&](const char *name) {
            if (!first_test) result += ",";
            first_test = false;
            result += json_string(name) + ":";
        };
        auto fail_test = [&](const char *name, double create_ms, const std::string &err,
                             uint32_t w, uint32_t h, uint32_t fps) {
            begin_test(name);
            result += "{\"ok\":false,\"error\":" + json_string(err) +
                      ",\"width\":" + json_int(w) + ",\"height\":" + json_int(h) +
                      ",\"fps\":" + json_int(fps) + ",\"create_ms\":" + json_num(create_ms) + "}";
            if (first_error.empty()) first_error = err;
        };
        bool software_small = backend.kind == 2;

        // Per-size encode tests.
        struct SizeCase {
            const char *name;
            uint32_t w, h, fps, frames;
            uint32_t bitrate;
        };
        SizeCase sizes[3] = {
            {"size_640x400", 640, 400, 60, 40, 8'000'000},
            {"size_1200x800", 1200, 800, 60, 40, 12'000'000},
            {"size_2400x1600", 2400, 1600, 60, 30, 20'000'000},
        };
        int size_count = software_small ? 1 : 3;
        for (int si = 0; si < size_count; ++si) {
            const SizeCase &sc = sizes[si];
            StEncoderConfig cfg = make_cfg(sc.w, sc.h, sc.fps, sc.bitrate);
            cfg.id = 100 + static_cast<uint32_t>(si);
            std::string err;
            uint32_t frames = software_small ? 20 : sc.frames;
            FrameSet fs;
            bool frames_ok = make_frame_set(fs, sc.w, sc.h, 4,
                                            backend.kind == 2 ? nullptr : parent_device.Get(),
                                            backend.kind == 2 ? nullptr : parent_context.Get());
            if (!frames_ok) {
                fail_test(sc.name, 0.0, "could not create GPU frames", sc.w, sc.h, sc.fps);
                continue;
            }
            uint64_t t0 = st_now_us();
            H264Encoder *enc = create_test_encoder(backend.kind, cfg, backend.kind == 2 ? nullptr : parent_device.Get(), err);
            double create_ms = static_cast<double>(st_now_us() - t0) / 1000.0;
            if (!enc) {
                fail_test(sc.name, create_ms, err.empty() ? "encoder creation failed" : err, sc.w, sc.h, sc.fps);
                continue;
            }
            EncodeSequence seq;
            seq.ok = true;
            uint64_t pts = 1000000;
            auto frame_cb = [&](uint32_t i, uint32_t &slot, bool &) { slot = i % 4; return true; };
            encode_frames(enc, fs, cfg, frames, pts, frame_cb, seq, true);
            std::string base = std::string(backend.key) + "_" + sc.name;
            std::string file, ref;
            uint32_t rw = 0, rh = 0;
            std::string save_err;
            bool saved = seq.ok && save_stream(work, base, fs, cfg, seq, file, ref, rw, rh, save_err);
            if (seq.ok && !saved) {
                seq.ok = false;
                seq.error = save_err;
            }
            delete enc;
            begin_test(sc.name);
            result += test_json(seq, create_ms, sc.w, sc.h, sc.fps, cfg, base, saved);
            if (!seq.ok && first_error.empty()) first_error = seq.error;
        }

        // 120 fps encode.
        {
            const uint32_t w = 1200, h = 800, fps = 120, frames = 60;
            StEncoderConfig cfg = make_cfg(w, h, fps, 12'000'000);
            cfg.id = 110;
            std::string err;
            FrameSet fs;
            bool frames_ok = make_frame_set(fs, w, h, 4, backend.kind == 2 ? nullptr : parent_device.Get(),
                                            backend.kind == 2 ? nullptr : parent_context.Get());
            if (!frames_ok) {
                fail_test("fps_1200x800_120", 0.0, "could not create GPU frames", w, h, fps);
            } else {
                uint64_t t0 = st_now_us();
                H264Encoder *enc = create_test_encoder(backend.kind, cfg, backend.kind == 2 ? nullptr : parent_device.Get(), err);
                double create_ms = static_cast<double>(st_now_us() - t0) / 1000.0;
                if (!enc) {
                    fail_test("fps_1200x800_120", create_ms, err.empty() ? "encoder creation failed" : err, w, h, fps);
                } else {
                    EncodeSequence seq;
                    uint64_t pts = 1000000;
                    uint32_t count = software_small ? 24 : frames;
                    auto frame_cb = [&](uint32_t i, uint32_t &slot, bool &) { slot = i % 4; return true; };
                    encode_frames(enc, fs, cfg, count, pts, frame_cb, seq, true);
                    std::string base = std::string(backend.key) + "_fps120";
                    std::string file, ref, save_err;
                    uint32_t rw = 0, rh = 0;
                    bool saved = seq.ok && save_stream(work, base, fs, cfg, seq, file, ref, rw, rh, save_err);
                    if (seq.ok && !saved) {
                        seq.ok = false;
                        seq.error = save_err;
                    }
                    delete enc;
                    begin_test("fps_1200x800_120");
                    result += test_json(seq, create_ms, w, h, fps, cfg, base, saved);
                    if (!seq.ok && first_error.empty()) first_error = seq.error;
                }
            }
        }

        // Keyframe forcing.
        {
            const uint32_t w = 1200, h = 800, fps = 60, frames = 12;
            StEncoderConfig cfg = make_cfg(w, h, fps, 12'000'000);
            cfg.id = 111;
            std::string err;
            FrameSet fs;
            bool frames_ok = make_frame_set(fs, w, h, 4, backend.kind == 2 ? nullptr : parent_device.Get(),
                                            backend.kind == 2 ? nullptr : parent_context.Get());
            if (!frames_ok) {
                fail_test("keyframe", 0.0, "could not create GPU frames", w, h, fps);
            } else {
                uint64_t t0 = st_now_us();
                H264Encoder *enc = create_test_encoder(backend.kind, cfg, backend.kind == 2 ? nullptr : parent_device.Get(), err);
                double create_ms = static_cast<double>(st_now_us() - t0) / 1000.0;
                if (!enc) {
                    fail_test("keyframe", create_ms, err.empty() ? "encoder creation failed" : err, w, h, fps);
                } else {
                    EncodeSequence seq;
                    uint64_t pts = 1000000;
                    auto frame_cb = [&](uint32_t i, uint32_t &slot, bool &force) {
                        slot = i % 4;
                        force = (i == 6);
                        return true;
                    };
                    encode_frames(enc, fs, cfg, frames, pts, frame_cb, seq, true);
                    bool flags_ok = seq.keyframes.size() == frames && seq.keyframes[0] && seq.keyframes[6];
                    for (size_t i = 0; i < seq.keyframes.size(); ++i) {
                        if (i != 0 && i != 6 && seq.keyframes[i]) flags_ok = false;
                    }
                    if (seq.ok && !flags_ok) {
                        seq.ok = false;
                        seq.error = "forced keyframe flags did not match frame 0 and 6";
                    }
                    std::string base = std::string(backend.key) + "_keyframe";
                    std::string file, ref, save_err;
                    uint32_t rw = 0, rh = 0;
                    bool saved = seq.ok && save_stream(work, base, fs, cfg, seq, file, ref, rw, rh, save_err);
                    if (seq.ok && !saved) {
                        seq.ok = false;
                        seq.error = save_err;
                    }
                    delete enc;
                    begin_test("keyframe");
                    std::string tj = test_json(seq, create_ms, w, h, fps, cfg, base, saved);
                    if (!tj.empty()) tj.pop_back();
                    tj += ",\"frames\":" + json_int(frames);
                    tj += ",\"keyframe_flags_ok\":" + json_bool(flags_ok);
                    tj += ",\"keyframes_seen\":" + json_int(static_cast<long long>(seq.keyframe_ms.size()));
                    tj += "}";
                    result += tj;
                    if (!seq.ok && first_error.empty()) first_error = seq.error;
                }
            }
        }

        // Bitrate change.
        {
            const uint32_t w = 1200, h = 800, fps = 60;
            const uint32_t phase_frames = 60;
            const uint32_t skip_frames = 30;
            StEncoderConfig cfg = make_cfg(w, h, fps, 1'000'000);
            cfg.id = 112;
            std::string err;
            FrameSet fs;
            bool frames_ok = make_frame_set(fs, w, h, 4, backend.kind == 2 ? nullptr : parent_device.Get(),
                                            backend.kind == 2 ? nullptr : parent_context.Get());
            if (!frames_ok) {
                fail_test("bitrate_change", 0.0, "could not create GPU frames", w, h, fps);
            } else {
                uint64_t t0 = st_now_us();
                H264Encoder *enc = create_test_encoder(backend.kind, cfg, backend.kind == 2 ? nullptr : parent_device.Get(), err);
                double create_ms = static_cast<double>(st_now_us() - t0) / 1000.0;
                if (!enc) {
                    fail_test("bitrate_change", create_ms, err.empty() ? "encoder creation failed" : err, w, h, fps);
                } else {
                    struct Phase {
                        EncodeSequence seq;
                        double set_ms = 0.0;
                        double avg_bytes = 0.0;
                    };
                    Phase phases[3];
                    uint64_t pts = 1000000;
                    bool ok = true;
                    std::string phase_error;
                    for (int p = 0; p < 3 && ok; ++p) {
                        uint32_t target = (p == 0) ? 1'000'000u : (p == 1 ? 8'000'000u : 1'000'000u);
                        if (p > 0) {
                            uint64_t s0 = st_now_us();
                            enc->set_bitrate(target, target);
                            phases[p].set_ms = static_cast<double>(st_now_us() - s0) / 1000.0;
                        }
                        StEncoderConfig phase_cfg = cfg;
                        phase_cfg.bitrate = target;
                        phase_cfg.high_bitrate = target;
                        auto frame_cb = [&](uint32_t i, uint32_t &slot, bool &) {
                            slot = (static_cast<uint32_t>(p * phase_frames) + i) % 4;
                            return true;
                        };
                        EncodeSequence seq;
                        encode_frames(enc, fs, phase_cfg, phase_frames, pts, frame_cb, seq, p == 2);
                        phases[p].seq = std::move(seq);
                        double measured_sum = 0.0;
                        uint32_t measured_count = 0;
                        for (uint32_t k = skip_frames; k < phases[p].seq.byte_counts.size(); ++k) {
                            measured_sum += static_cast<double>(phases[p].seq.byte_counts[k]);
                            measured_count++;
                        }
                        phases[p].avg_bytes = measured_count ? measured_sum / measured_count : 0.0;
                        if (!phases[p].seq.ok) {
                            ok = false;
                            phase_error = phases[p].seq.error;
                        }
                    }
                    bool direction_ok = ok && phases[1].avg_bytes > phases[0].avg_bytes * 1.15 &&
                                        phases[2].avg_bytes < phases[1].avg_bytes * 0.9;
                    std::string base = std::string(backend.key) + "_bitrate";
                    std::string file, ref, save_err;
                    uint32_t rw = 0, rh = 0;
                    bool saved = ok && save_stream(work, base, fs, cfg, phases[2].seq, file, ref, rw, rh, save_err);
                    delete enc;
                    begin_test("bitrate_change");
                    std::string tj = "{";
                    tj += "\"ok\":" + json_bool(ok && saved && direction_ok);
                    if (!ok || !saved) tj += ",\"error\":" + json_string(phase_error.empty() ? save_err : phase_error);
                    else if (!direction_ok) tj += ",\"error\":\"bitrate did not move the average frame size\"";
                    tj += ",\"width\":" + json_int(w) + ",\"height\":" + json_int(h) +
                          ",\"fps\":" + json_int(fps);
                    tj += ",\"create_ms\":" + json_num(create_ms);
                    tj += ",\"avg_bytes_1mbps\":" + json_num(phases[0].avg_bytes, 1);
                    tj += ",\"avg_bytes_8mbps\":" + json_num(phases[1].avg_bytes, 1);
                    tj += ",\"avg_bytes_back_1mbps\":" + json_num(phases[2].avg_bytes, 1);
                    tj += ",\"set_bitrate_ms\":" + json_num(phases[1].set_ms);
                    tj += ",\"direction_ok\":" + json_bool(direction_ok);
                    if (saved) {
                        tj += ",\"file\":" + json_string(base + ".h264");
                        tj += ",\"ref\":" + json_string(base + ".rgb");
                        tj += ",\"ref_width\":" + json_int(w) + ",\"ref_height\":" + json_int(h);
                    }
                    tj += "}";
                    result += tj;
                    if (!ok && first_error.empty()) first_error = phase_error;
                }
            }
        }

        // Four encoders at the same time (one 1200x800 tile each from a 2400x1600 canvas).
        if (!software_small) {
            const uint32_t full_w = 2400, full_h = 1600, tile_w = 1200, tile_h = 800, fps = 60;
            const uint32_t frames_each = 60;
            FrameSet fs;
            bool frames_ok = make_frame_set(fs, full_w, full_h, 4, parent_device.Get(), parent_context.Get());
            if (!frames_ok) {
                fail_test("concurrent_4", 0.0, "could not create GPU frames", tile_w, tile_h, fps);
            } else {
                H264Encoder *encoders[4] = {nullptr, nullptr, nullptr, nullptr};
                double create_ms[4] = {0, 0, 0, 0};
                bool all_created = true;
                std::string create_error;
                for (int t = 0; t < 4; ++t) {
                    StEncoderConfig cfg = make_cfg(tile_w, tile_h, fps, 12'000'000);
                    cfg.id = 120 + static_cast<uint32_t>(t);
                    cfg.crop.x = (static_cast<uint32_t>(t) % 2) * tile_w;
                    cfg.crop.y = (static_cast<uint32_t>(t) / 2) * tile_h;
                    cfg.crop.width = tile_w;
                    cfg.crop.height = tile_h;
                    std::string err;
                    uint64_t t0 = st_now_us();
                    encoders[t] = create_test_encoder(backend.kind, cfg, parent_device.Get(), err);
                    create_ms[t] = static_cast<double>(st_now_us() - t0) / 1000.0;
                    if (!encoders[t]) {
                        all_created = false;
                        if (create_error.empty()) create_error = err.empty() ? "encoder creation failed" : err;
                        break;
                    }
                }
                if (!all_created) {
                    for (int t = 0; t < 4; ++t) delete encoders[t];
                    fail_test("concurrent_4", create_ms[0], create_error, tile_w, tile_h, fps);
                } else {
                    EncodeSequence seqs[4];
                    std::thread threads[4];
                    uint64_t wall_start = st_now_us();
                    for (int t = 0; t < 4; ++t) {
                        threads[t] = std::thread([&, t]() {
                            StEncoderConfig cfg = make_cfg(tile_w, tile_h, fps, 12'000'000);
                            cfg.id = 120 + static_cast<uint32_t>(t);
                            cfg.crop.x = (static_cast<uint32_t>(t) % 2) * tile_w;
                            cfg.crop.y = (static_cast<uint32_t>(t) / 2) * tile_h;
                            cfg.crop.width = tile_w;
                            cfg.crop.height = tile_h;
                            uint64_t pts = 1000000;
                            auto frame_cb = [&](uint32_t i, uint32_t &slot, bool &) {
                                slot = i % 4;
                                return true;
                            };
                            seqs[t].ok = true;
                            encode_frames(encoders[t], fs, cfg, frames_each, pts, frame_cb, seqs[t], t == 0);
                        });
                    }
                    for (int t = 0; t < 4; ++t) threads[t].join();
                    double wall_ms = static_cast<double>(st_now_us() - wall_start) / 1000.0;
                    for (int t = 0; t < 4; ++t) delete encoders[t];
                    bool ok = true;
                    std::string err;
                    std::vector<double> all;
                    uint64_t total_bytes = 0;
                    for (int t = 0; t < 4; ++t) {
                        if (!seqs[t].ok) {
                            ok = false;
                            err = seqs[t].error;
                        }
                        all.insert(all.end(), seqs[t].encode_ms.begin(), seqs[t].encode_ms.end());
                        for (uint64_t b : seqs[t].byte_counts) total_bytes += b;
                    }
                    StEncoderConfig tile_cfg = make_cfg(tile_w, tile_h, fps, 12'000'000);
                    tile_cfg.crop.x = 0;
                    tile_cfg.crop.y = 0;
                    tile_cfg.crop.width = tile_w;
                    tile_cfg.crop.height = tile_h;
                    std::string base = std::string(backend.key) + "_concurrent";
                    std::string file, ref, save_err;
                    uint32_t rw = 0, rh = 0;
                    bool saved = ok && save_stream(work, base, fs, tile_cfg, seqs[0], file, ref, rw, rh, save_err);
                    if (ok && !saved) {
                        ok = false;
                        err = save_err;
                    }
                    begin_test("concurrent_4");
                    std::string tj = "{";
                    tj += "\"ok\":" + json_bool(ok);
                    if (!ok) tj += ",\"error\":" + json_string(err);
                    tj += ",\"encoders\":4,\"frames_per_encoder\":" + json_int(frames_each);
                    tj += ",\"width\":" + json_int(tile_w) + ",\"height\":" + json_int(tile_h);
                    tj += ",\"wall_ms\":" + json_num(wall_ms);
                    tj += ",\"encode_ms\":" + json_summary(all, true);
                    tj += ",\"encode_ms_per_encoder\":[";
                    for (int t = 0; t < 4; ++t) {
                        if (t) tj += ",";
                        tj += json_summary(seqs[t].encode_ms, false);
                    }
                    tj += "]";
                    tj += ",\"create_ms\":[";
                    for (int t = 0; t < 4; ++t) {
                        if (t) tj += ",";
                        tj += json_num(create_ms[t]);
                    }
                    tj += "]";
                    tj += ",\"bytes_total\":" + json_u64(total_bytes);
                    if (saved) {
                        tj += ",\"file\":" + json_string(base + ".h264");
                        tj += ",\"ref\":" + json_string(base + ".rgb");
                        tj += ",\"ref_width\":" + json_int(tile_w) + ",\"ref_height\":" + json_int(tile_h);
                    }
                    tj += "}";
                    result += tj;
                    if (!ok && first_error.empty()) first_error = err;
                }
            }
        }
        result += "},\"error\":";
        result += first_error.empty() ? "null" : json_string(first_error);
        result += "}";
    }
    result += "]}";
    return result;
}

}  // namespace bench
