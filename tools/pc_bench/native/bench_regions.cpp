// Lossless region GPU benchmark: compute pass, packing, copy-back and whole-frame totals.
#include "bench_common.h"

#include <dxgi1_2.h>

#include <functional>

namespace bench {

namespace {

const uint32_t kWidth = 2400;
const uint32_t kHeight = 1600;
const uint64_t kHashPrime = 0x100000001B3ull;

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

struct Canvas {
    uint32_t width = 0, height = 0;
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

bool pick_hardware_adapter(ComPtr<IDXGIAdapter1> &out, std::string &name) {
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1),
                                    reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) return false;
    for (UINT index = 0;; ++index) {
        ComPtr<IDXGIAdapter1> adapter;
        if (FAILED(factory->EnumAdapters1(index, adapter.GetAddressOf())) || !adapter) break;
        DXGI_ADAPTER_DESC1 desc{};
        if (FAILED(adapter->GetDesc1(&desc))) continue;
        if ((desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0) continue;
        if (desc.VendorId == 0x1414 && desc.DeviceId == 0x008c) continue;
        out = adapter;
        name = wide_to_utf8(desc.Description, wcsnlen(desc.Description, 128));
        return true;
    }
    return false;
}

struct GpuFrames {
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11Texture2D> textures[4];
    HANDLE handles[4] = {nullptr, nullptr, nullptr, nullptr};
    WinFrame *frames[4] = {nullptr, nullptr, nullptr, nullptr};
    std::vector<uint8_t> hold;

    ~GpuFrames() {
        for (WinFrame *frame : frames) {
            if (frame) st_frame_release(win_frame_handle(frame));
        }
    }
};

bool create_device(IDXGIAdapter1 *adapter, ComPtr<ID3D11Device> &device,
                   ComPtr<ID3D11DeviceContext> &context) {
    static const D3D_FEATURE_LEVEL levels[1] = {D3D_FEATURE_LEVEL_11_0};
    D3D_FEATURE_LEVEL got = D3D_FEATURE_LEVEL_11_0;
    D3D_DRIVER_TYPE driver = adapter ? D3D_DRIVER_TYPE_UNKNOWN : D3D_DRIVER_TYPE_WARP;
    HRESULT hr = D3D11CreateDevice(adapter, driver, nullptr,
                                   D3D11_CREATE_DEVICE_BGRA_SUPPORT, levels, 1, D3D11_SDK_VERSION,
                                   device.ReleaseAndGetAddressOf(), &got,
                                   context.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !device || !context) {
        device.Reset();
        context.Reset();
        return false;
    }
    return true;
}

bool create_gpu_frames(IDXGIAdapter1 *adapter, GpuFrames &out, const Canvas *canvases[4],
                       std::string &error) {
    if (!create_device(adapter, out.device, out.context)) {
        error = "D3D11CreateDevice failed on the hardware adapter";
        return false;
    }
    for (int i = 0; i < 4; ++i) {
        if (!canvases[i]) continue;
        D3D11_TEXTURE2D_DESC desc{};
        desc.Width = kWidth;
        desc.Height = kHeight;
        desc.MipLevels = 1;
        desc.ArraySize = 1;
        desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        desc.SampleDesc.Count = 1;
        desc.Usage = D3D11_USAGE_DEFAULT;
        desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        desc.MiscFlags = D3D11_RESOURCE_MISC_SHARED;
        HRESULT hr = out.device->CreateTexture2D(&desc, nullptr, out.textures[i].ReleaseAndGetAddressOf());
        if (FAILED(hr) || !out.textures[i]) {
            error = "CreateTexture2D(shared) failed: " + format_hresult(hr);
            return false;
        }
        out.hold = bgra_bytes(*canvases[i]);
        out.context->UpdateSubresource(out.textures[i].Get(), 0, nullptr, out.hold.data(), kWidth * 4, 0);
        ComPtr<IDXGIResource> resource;
        hr = out.textures[i].As(&resource);
        if (FAILED(hr) || !resource) {
            error = "IDXGIResource cast failed";
            return false;
        }
        hr = resource->GetSharedHandle(&out.handles[i]);
        if (FAILED(hr) || !out.handles[i]) {
            error = "GetSharedHandle failed";
            return false;
        }
        WinFrame *frame = new (std::nothrow) WinFrame();
        if (!frame) {
            error = "out of memory building WinFrame";
            return false;
        }
        frame->width = kWidth;
        frame->height = kHeight;
        frame->device = out.device;
        frame->context = out.context;
        frame->texture = out.textures[i];
        frame->shared_handle = out.handles[i];
        out.frames[i] = frame;
    }
    return true;
}

struct OpResult {
    std::vector<double> samples_ms;
    double cpu_ms_per_call = 0.0;
};

OpResult run_op(const std::function<bool()> &op, int warmup, int iterations, bool measure_cpu) {
    OpResult r;
    for (int i = 0; i < warmup; ++i) {
        if (!op()) {
            r.samples_ms.clear();
            return r;
        }
    }
    r.samples_ms.reserve(static_cast<size_t>(iterations));
    uint64_t cpu_start = process_cpu_us();
    for (int i = 0; i < iterations; ++i) {
        uint64_t t0 = st_now_us();
        bool ok = op();
        uint64_t dt = st_now_us() - t0;
        if (!ok) {
            r.samples_ms.clear();
            return r;
        }
        r.samples_ms.push_back(static_cast<double>(dt) / 1000.0);
    }
    if (measure_cpu && !r.samples_ms.empty()) {
        double cpu_ms = static_cast<double>(process_cpu_us() - cpu_start) / 1000.0;
        r.cpu_ms_per_call = cpu_ms / static_cast<double>(r.samples_ms.size());
    }
    return r;
}

std::string op_json(const OpResult &r) {
    if (r.samples_ms.empty()) return "{\"ok\":false}";
    std::string out = "{\"ok\":true,\"ms\":" + json_summary(r.samples_ms, true);
    out += ",\"cpu_ms_per_call\":" + json_num(r.cpu_ms_per_call) + "}";
    return out;
}

std::string case_json(const std::vector<double> *diff, const std::vector<double> *pack,
                      const std::vector<double> *total, bool has_pack) {
    std::string out = "{";
    out += "\"diff_ms\":" + json_summary(*diff, true);
    if (has_pack && pack) out += ",\"pack_ms\":" + json_summary(*pack, true);
    if (total) out += ",\"total_ms\":" + json_summary(*total, true);
    out += "}";
    return out;
}

}  // namespace

std::string run_regions_bench() {
    std::string result = "{\"ok\":false";
    ComPtr<IDXGIAdapter1> adapter;
    std::string adapter_name;
    bool hardware = pick_hardware_adapter(adapter, adapter_name);
    char env[8] = {};
    DWORD env_len = GetEnvironmentVariableA("SIDETAB_REGIONS_WARP", env, sizeof(env));
    bool allow_warp = env_len == 1 && env[0] == '1';
    if (!hardware && !allow_warp) {
        result += ",\"error\":\"no hardware DXGI adapter available for regions\"}";
        return result;
    }
    if (!hardware) {
        adapter.Reset();
        adapter_name = "Microsoft Basic Render Driver (WARP)";
    }
    result = "{\"ok\":true,\"adapter\":" + json_string(adapter_name) +
             ",\"hardware\":" + json_bool(hardware) +
             ",\"canvas\":{\"width\":" + json_int(kWidth) + ",\"height\":" + json_int(kHeight) + "}";

    Rng rng(0xc0ffeeu);
    Canvas base(kWidth, kHeight);
    for (size_t i = 0; i < base.px.size(); ++i) {
        uint32_t v = rng.next();
        base.px[i] = (v & 0xFF000000u) | ((v & 0x000000FFu) << 16) |
                     (v & 0x0000FF00u) | ((v & 0x00FF0000u) >> 16);
        base.px[i] |= 0xFF000000u;
    }
    Canvas small_canvas = base;
    const uint32_t block_x = 64 * 5;
    const uint32_t block_y = 64 * 7;
    for (uint32_t y = 0; y < 64; ++y) {
        for (uint32_t x = 0; x < 64; ++x) {
            small_canvas.at(block_x + x, block_y + y) ^= 0x003080C0u;
        }
    }
    Canvas full(kWidth, kHeight);
    for (size_t i = 0; i < full.px.size(); ++i) {
        uint32_t v = rng.next();
        full.px[i] = 0xFF000000u | (v & 0x00FFFFFFu);
    }
    Canvas shifted(kWidth, kHeight);
    const int32_t shift_dy = 37;
    for (uint32_t y = 0; y < kHeight; ++y) {
        for (uint32_t x = 0; x < kWidth; ++x) {
            if (y >= static_cast<uint32_t>(shift_dy))
                shifted.at(x, y) = base.at(x, y - shift_dy);
            else
                shifted.at(x, y) = rng.next() | 0xFF000000u;
        }
    }

    const Canvas *canvases[4] = {&base, &small_canvas, &full, &shifted};
    GpuFrames gpu;
    std::string error;
    if (!create_gpu_frames(adapter.Get(), gpu, canvases, error)) {
        return result + ",\"ok\":false,\"error\":" + json_string(error) + "}";
    }
    StHandle regions = st_regions_new(kWidth, kHeight);
    if (!regions) {
        return result + ",\"ok\":false,\"error\":\"st_regions_new failed\"}";
    }
    const uint32_t words = static_cast<uint32_t>(((uint64_t)kHeight * ((kWidth + 63) / 64) + 31) / 32);
    std::vector<uint32_t> bits(words, 0);
    StPixelRect full_rect{0, 0, kWidth, kHeight};
    StPixelRect small_rect{block_x, block_y, 64, 64};
    std::vector<uint8_t> small_out(64 * 64 * 3, 0);
    std::vector<uint8_t> full_out(static_cast<size_t>(kWidth) * kHeight * 3, 0);

    // WARP is only a path check; keep it short so WARP CI finishes.
    const int small_iterations = hardware ? 40 : 2;
    const int full_iterations = hardware ? 20 : 1;
    const int split_iterations = hardware ? 20 : 1;
    const int op_warmup = hardware ? 3 : 1;

    // Establish a clean reference.
    bool init_ok = st_regions_commit(regions, win_frame_handle(gpu.frames[0]), &full_rect, 1) == 1;
    if (!init_ok) {
        st_regions_free(regions);
        return result + ",\"ok\":false,\"error\":\"initial regions commit failed\"}";
    }

    // Small change: change one 64x64 block, diff + pack + copy back.
    std::vector<double> small_diff, small_pack, small_total;
    {
        bool ok = true;
        const int iterations = small_iterations;
        for (int i = -(hardware ? 3 : 1); i < iterations && ok; ++i) {
            uint64_t t0 = st_now_us();
            int32_t rc = st_regions_changed(regions, win_frame_handle(gpu.frames[i & 1 ? 1 : 0]), bits.data(),
                                            bits.size());
            uint64_t t1 = st_now_us();
            size_t packed = st_regions_pack(regions, win_frame_handle(gpu.frames[i & 1 ? 1 : 0]), &small_rect, 1,
                                            nullptr, 0, small_out.data(), small_out.size());
            uint64_t t2 = st_now_us();
            if (rc != static_cast<int32_t>(words) || packed != small_out.size()) {
                ok = false;
                break;
            }
            if (i >= 0) {
                small_diff.push_back(static_cast<double>(t1 - t0) / 1000.0);
                small_pack.push_back(static_cast<double>(t2 - t1) / 1000.0);
                small_total.push_back(static_cast<double>(t2 - t0) / 1000.0);
            }
        }
        if (!ok) result += ",\"small_error\":\"small case failed\"";
        result += ",\"small\":" + case_json(&small_diff, &small_pack, &small_total, true);
    }

    // Full canvas: every pixel differs, diff + full pack + copy back.
    std::vector<double> full_diff, full_pack, full_total;
    {
        (void)st_regions_commit(regions, win_frame_handle(gpu.frames[0]), &full_rect, 1);
        bool ok = true;
        const int iterations = full_iterations;
        for (int i = -(hardware ? 2 : 0); i < iterations && ok; ++i) {
            int frame_index = (i & 1) ? 2 : 0;  // full, base
            uint64_t t0 = st_now_us();
            int32_t rc = st_regions_changed(regions, win_frame_handle(gpu.frames[frame_index]),
                                            bits.data(), bits.size());
            uint64_t t1 = st_now_us();
            size_t packed = st_regions_pack(regions, win_frame_handle(gpu.frames[frame_index]), &full_rect, 1,
                                            nullptr, 0, full_out.data(), full_out.size());
            uint64_t t2 = st_now_us();
            if (rc != static_cast<int32_t>(words) || packed != full_out.size()) {
                ok = false;
                break;
            }
            if (i >= 0) {
                full_diff.push_back(static_cast<double>(t1 - t0) / 1000.0);
                full_pack.push_back(static_cast<double>(t2 - t1) / 1000.0);
                full_total.push_back(static_cast<double>(t2 - t0) / 1000.0);
            }
        }
        if (!ok) result += ",\"full_error\":\"full case failed\"";
        result += ",\"full_canvas\":" + case_json(&full_diff, &full_pack, &full_total, true);
    }

    // Pack split: compute + reference commit only (out=null) against pack with copy-back.
    std::vector<double> pack_compute, pack_copyback, pack_with_copy;
    {
        bool ok = true;
        const int iterations = split_iterations;
        for (int i = -(hardware ? 2 : 0); i < iterations && ok; ++i) {
            int frame_index = (i & 1) ? 2 : 0;
            uint64_t t0 = st_now_us();
            size_t len0 = st_regions_pack(regions, win_frame_handle(gpu.frames[frame_index]), &full_rect, 1,
                                          nullptr, 0, nullptr, 0);
            uint64_t t1 = st_now_us();
            size_t len1 = st_regions_pack(regions, win_frame_handle(gpu.frames[frame_index]), &full_rect, 1,
                                          nullptr, 0, full_out.data(), full_out.size());
            uint64_t t2 = st_now_us();
            if (len0 != full_out.size() || len1 != full_out.size()) {
                ok = false;
                break;
            }
            if (i >= 0) {
                double compute = static_cast<double>(t1 - t0) / 1000.0;
                double total = static_cast<double>(t2 - t1) / 1000.0;
                pack_compute.push_back(compute);
                pack_with_copy.push_back(total);
                pack_copyback.push_back(total - compute);
            }
        }
        if (!ok) result += ",\"pack_split_error\":\"pack split failed\"";
        result += ",\"pack_split\":{\"compute_ms\":" + json_summary(pack_compute, true) +
                  ",\"copyback_ms\":" + json_summary(pack_copyback, true) +
                  ",\"with_copy_ms\":" + json_summary(pack_with_copy, true) + "}";
    }

    // Other GPU stages measured for completeness.
    const int shift_dy_i = shift_dy;
    StPixelRect shift_area{0, 0, kWidth, kHeight};
    StPixelRect match_area = hardware ? full_rect : StPixelRect{0, 0, 256, 256};
    OpResult changed_only = run_op(
        [&]() {
            return st_regions_changed(regions, win_frame_handle(gpu.frames[1]), bits.data(), bits.size()) ==
                   static_cast<int32_t>(words);
        },
        op_warmup, hardware ? 40 : 3, true);
    OpResult shift_res = run_op(
        [&]() {
            return st_regions_shift_mismatch(regions, win_frame_handle(gpu.frames[3]), 0, shift_dy_i,
                                             &shift_area, bits.data(), bits.size()) ==
                   static_cast<int32_t>(words);
        },
        op_warmup, hardware ? 20 : 2, true);
    std::vector<StPoint> points;
    for (int i = 0; i < 512; ++i) {
        StPoint p{};
        p.x = rng.next() % (kWidth - 63);
        p.y = rng.next() % kHeight;
        points.push_back(p);
    }
    std::vector<uint64_t> hashes(512, 0);
    std::vector<uint32_t> uniforms(512, 0);
    OpResult probe_res = run_op(
        [&]() {
            return st_regions_probe_hashes(regions, win_frame_handle(gpu.frames[0]), points.data(),
                                           points.size(), hashes.data(), hashes.size(),
                                           uniforms.data(), uniforms.size()) ==
                   static_cast<int32_t>(points.size());
        },
        op_warmup, hardware ? 40 : 3, true);
    auto cpu_window_hash = [&](const Canvas &c, uint32_t x, uint32_t y) {
        uint64_t h = 0;
        for (uint32_t k = 0; k < 64; ++k) h = h * kHashPrime + static_cast<uint64_t>(c.at(x + k, y));
        return h;
    };
    std::vector<uint64_t> sorted;
    for (int i = 0; i < 32; ++i) {
        sorted.push_back(cpu_window_hash(base, rng.next() % (kWidth - 63), rng.next() % kHeight));
    }
    std::sort(sorted.begin(), sorted.end());
    sorted.erase(std::unique(sorted.begin(), sorted.end()), sorted.end());
    std::vector<StMatch> matches(4096);
    OpResult match_res = run_op(
        [&]() {
            int64_t r = st_regions_reference_matches(regions, sorted.data(), sorted.size(), &match_area,
                                                     matches.data(), matches.size());
            return r >= 0;
        },
        hardware ? 2 : 1, hardware ? 10 : 2, true);
    std::vector<StBlockCopy> copies;
    for (uint32_t i = 0; i < 8; ++i) {
        StBlockCopy c{};
        c.sx = 0;
        c.sy = i * 200;
        c.dx = 0;
        c.dy = i * 200;
        c.width = kWidth;
        c.height = 200;
        copies.push_back(c);
    }
    OpResult copies_res = run_op(
        [&]() { return st_regions_apply_copies(regions, copies.data(), copies.size()) == 1; },
        op_warmup, hardware ? 20 : 3, true);
    OpResult commit_res = run_op(
        [&]() {
            return st_regions_commit(regions, win_frame_handle(gpu.frames[0]), &full_rect, 1) == 1;
        },
        op_warmup, hardware ? 20 : 3, true);

    result += ",\"ops\":{";
    result += "\"changed\":" + op_json(changed_only);
    result += ",\"shift_mismatch\":" + op_json(shift_res);
    result += ",\"probe_hashes\":" + op_json(probe_res);
    result += ",\"reference_matches\":" + op_json(match_res);
    result += ",\"apply_copies\":" + op_json(copies_res);
    result += ",\"commit\":" + op_json(commit_res);
    result += "}";

    st_regions_free(regions);
    result += "}";
    return result;
}

}  // namespace bench
