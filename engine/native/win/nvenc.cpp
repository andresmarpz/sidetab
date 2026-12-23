// Direct NVIDIA NVENC hardware H.264 encoder via runtime-loaded `nvEncodeAPI64.dll`
// (NVENC API v11.1, supported on NVIDIA R470-R610+ drivers with zero SDK build deps).
//
// Bypasses both Media Foundation's async MFT wrapper and the D3D11 VideoProcessor BGRA->NV12
// pass: each tile encoder uses its own D3D11 device, crops its tile straight into a
// persistently registered `DXGI_FORMAT_B8G8R8A8_UNORM` texture (`NV_ENC_BUFFER_FORMAT_ARGB`)
// via `CopySubresourceRegion`, and encodes with `NV_ENC_PRESET_P1` +
// `NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY`. See `docs/windows-nvenc.md`.

#include "encoder.h"
#include "color.h"

#include <d3d11_1.h>
#include <d3d11_4.h>
#include <dxgi.h>

#include <algorithm>
#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <memory>
#include <mutex>

using Microsoft::WRL::ComPtr;

namespace {

std::string fmt(const char *format, ...) {
    char buffer[512];
    va_list args;
    va_start(args, format);
    _vsnprintf_s(buffer, sizeof(buffer), _TRUNCATE, format, args);
    va_end(args);
    return std::string(buffer);
}

// NVENC API v11.1 constants (verified against official nvEncodeAPI.h v11.1 on x86_64 MSVC).
const uint32_t NVENCAPI_VERSION = 11 | (1 << 24);
const uint32_t NV_ENCODE_API_FUNCTION_LIST_VER = 0x7102'000B;
const uint32_t NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER = 0x7101'000B;
const uint32_t NV_ENC_PRESET_CONFIG_VER = 0xF104'000B;
const uint32_t NV_ENC_CONFIG_VER = 0xF107'000B;
const uint32_t NV_ENC_INITIALIZE_PARAMS_VER = 0xF105'000B;
const uint32_t NV_ENC_RECONFIGURE_PARAMS_VER = 0xF101'000B;
const uint32_t NV_ENC_REGISTER_RESOURCE_VER = 0x7103'000B;
const uint32_t NV_ENC_MAP_INPUT_RESOURCE_VER = 0x7104'000B;
const uint32_t NV_ENC_CREATE_BITSTREAM_BUFFER_VER = 0x7101'000B;
const uint32_t NV_ENC_PIC_PARAMS_VER = 0xF104'000B;
const uint32_t NV_ENC_LOCK_BITSTREAM_VER = 0x7101'000B;

const uint32_t NV_ENC_SUCCESS = 0;
const uint32_t NV_ENC_DEVICE_TYPE_DIRECTX = 0;
const uint32_t NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX = 0;
const uint32_t NV_ENC_BUFFER_FORMAT_ARGB = 0x0100'0000;
const uint32_t NV_ENC_INPUT_IMAGE = 0;
const uint32_t NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY = 3;
const uint32_t NV_ENC_PARAMS_RC_CBR = 2;
const uint32_t NV_ENC_MULTI_PASS_DISABLED = 0;
const uint32_t NV_ENC_PIC_STRUCT_FRAME = 1;
const uint32_t NV_ENC_PIC_TYPE_I = 2;
const uint32_t NV_ENC_PIC_TYPE_IDR = 3;
const uint32_t NV_ENC_PIC_FLAG_FORCEIDR = 0x2;
const uint32_t NV_ENC_PIC_FLAG_OUTPUT_SPSPPS = 0x4;
const uint32_t NVENC_INFINITE_GOPLENGTH = 0xFFFF'FFFF;

const GUID NV_ENC_CODEC_H264_GUID = {0x6bc82762, 0x4e63, 0x4ca4, {0xaa, 0x85, 0x1e, 0x50, 0xf3, 0x21, 0xf6, 0xbf}};
const GUID NV_ENC_H264_PROFILE_HIGH_GUID = {0xe7cbc309, 0x4f7a, 0x4b89, {0xaf, 0x2a, 0xd5, 0x37, 0xc9, 0x2b, 0xe3, 0x10}};
const GUID NV_ENC_PRESET_P1_GUID = {0xfc0a8d3e, 0x45f8, 0x4cf8, {0x80, 0xc7, 0x29, 0x88, 0x71, 0x59, 0x0e, 0xbf}};

// Verified byte sizes for x86_64 MSVC nvEncodeAPI.h v11.1.
const size_t SZ_FUNC_LIST = 2552;
const size_t SZ_OPEN_SESSION = 1552;
const size_t SZ_PRESET_CONFIG = 5128;
const size_t SZ_CONFIG = 3584;
const size_t SZ_INIT_PARAMS = 1808;
const size_t SZ_RECONFIG_PARAMS = 1824;
const size_t SZ_REGISTER_RES = 1536;
const size_t SZ_MAP_RES = 1544;
const size_t SZ_CREATE_BS = 776;
const size_t SZ_PIC_PARAMS = 3344;
const size_t SZ_LOCK_BS = 1544;

// Verified byte offsets inside NV_ENCODE_API_FUNCTION_LIST.
const size_t FN_INITIALIZE_ENCODER = 96;
const size_t FN_CREATE_BITSTREAM_BUFFER = 120;
const size_t FN_DESTROY_BITSTREAM_BUFFER = 128;
const size_t FN_ENCODE_PICTURE = 136;
const size_t FN_LOCK_BITSTREAM = 144;
const size_t FN_UNLOCK_BITSTREAM = 152;
const size_t FN_MAP_INPUT_RESOURCE = 208;
const size_t FN_UNMAP_INPUT_RESOURCE = 216;
const size_t FN_DESTROY_ENCODER = 224;
const size_t FN_OPEN_ENCODE_SESSION_EX = 240;
const size_t FN_REGISTER_RESOURCE = 248;
const size_t FN_UNREGISTER_RESOURCE = 256;
const size_t FN_RECONFIGURE_ENCODER = 264;
const size_t FN_GET_ENCODE_PRESET_CONFIG_EX = 320;

template <size_t N>
struct alignas(8) RawBuf {
    uint8_t bytes[N];

    RawBuf() { std::memset(bytes, 0, N); }
    void write_u8(size_t off, uint8_t v) { bytes[off] = v; }
    void write_u32(size_t off, uint32_t v) { std::memcpy(bytes + off, &v, 4); }
    uint32_t read_u32(size_t off) const {
        uint32_t v;
        std::memcpy(&v, bytes + off, 4);
        return v;
    }
    void write_u64(size_t off, uint64_t v) { std::memcpy(bytes + off, &v, 8); }
    uint64_t read_u64(size_t off) const {
        uint64_t v;
        std::memcpy(&v, bytes + off, 8);
        return v;
    }
    void write_ptr(size_t off, const void *p) { write_u64(off, (uint64_t)(uintptr_t)p); }
    void *read_ptr(size_t off) const { return (void *)(uintptr_t)read_u64(off); }
    void write_guid(size_t off, const GUID &g) { std::memcpy(bytes + off, &g, 16); }
    void *ptr() { return bytes; }
    const void *ptr() const { return bytes; }
};

static_assert(sizeof(RawBuf<SZ_FUNC_LIST>) == SZ_FUNC_LIST, "function list size");
static_assert(sizeof(RawBuf<SZ_OPEN_SESSION>) == SZ_OPEN_SESSION, "open session size");
static_assert(sizeof(RawBuf<SZ_PRESET_CONFIG>) == SZ_PRESET_CONFIG, "preset config size");
static_assert(sizeof(RawBuf<SZ_CONFIG>) == SZ_CONFIG, "config size");
static_assert(sizeof(RawBuf<SZ_INIT_PARAMS>) == SZ_INIT_PARAMS, "init params size");
static_assert(sizeof(RawBuf<SZ_RECONFIG_PARAMS>) == SZ_RECONFIG_PARAMS, "reconfigure params size");
static_assert(sizeof(RawBuf<SZ_REGISTER_RES>) == SZ_REGISTER_RES, "register resource size");
static_assert(sizeof(RawBuf<SZ_MAP_RES>) == SZ_MAP_RES, "map resource size");
static_assert(sizeof(RawBuf<SZ_CREATE_BS>) == SZ_CREATE_BS, "create bitstream size");
static_assert(sizeof(RawBuf<SZ_PIC_PARAMS>) == SZ_PIC_PARAMS, "pic params size");
static_assert(sizeof(RawBuf<SZ_LOCK_BS>) == SZ_LOCK_BS, "lock bitstream size");
static_assert(sizeof(GUID) == 16, "GUID size");

typedef uint32_t(__stdcall *FnCreateInstance)(void *);
typedef uint32_t(__stdcall *FnOpenSessionEx)(void *, void **);
typedef uint32_t(__stdcall *FnGetPresetConfigEx)(void *, GUID, GUID, uint32_t, void *);
typedef uint32_t(__stdcall *FnUnary)(void *, void *);
typedef uint32_t(__stdcall *FnDestroy)(void *);

struct NvEncApi {
    HMODULE module;
    FnOpenSessionEx open_session_ex;
    FnGetPresetConfigEx get_preset_config_ex;
    FnUnary initialize_encoder;
    FnUnary reconfigure_encoder;
    FnUnary create_bitstream_buffer;
    FnUnary destroy_bitstream_buffer;
    FnUnary register_resource;
    FnUnary unregister_resource;
    FnUnary map_input_resource;
    FnUnary unmap_input_resource;
    FnUnary encode_picture;
    FnUnary lock_bitstream;
    FnUnary unlock_bitstream;
    FnDestroy destroy_encoder;
};

std::once_flag g_api_once;
NvEncApi g_api{};
bool g_api_ok = false;
std::string g_api_error;

void init_nvenc_api_once() {
    try {
        // System32 only: a bare name would search the exe directory first (DLL planting).
        HMODULE module = LoadLibraryExW(L"nvEncodeAPI64.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
        if (!module) {
            g_api_error = fmt("LoadLibraryExW(nvEncodeAPI64.dll) failed: error %lu", (unsigned long)GetLastError());
            return;
        }
        FARPROC create_sym = GetProcAddress(module, "NvEncodeAPICreateInstance");
        if (!create_sym) {
            FreeLibrary(module);
            g_api_error = "NvEncodeAPICreateInstance symbol not found";
            return;
        }
        FnCreateInstance create_fn = reinterpret_cast<FnCreateInstance>(create_sym);

        RawBuf<SZ_FUNC_LIST> fns;
        fns.write_u32(0, NV_ENCODE_API_FUNCTION_LIST_VER);
        uint32_t st = create_fn(fns.ptr());
        if (st != NV_ENC_SUCCESS) {
            FreeLibrary(module);
            g_api_error = fmt("NvEncodeAPICreateInstance failed (status=%u)", st);
            return;
        }
        std::string missing;
        auto get_fn = [&](size_t off) -> void * {
            void *p = fns.read_ptr(off);
            if (!p) missing = fmt("NVENC function pointer at offset %zu is null", off);
            return p;
        };
        NvEncApi api{};
        api.open_session_ex = reinterpret_cast<FnOpenSessionEx>(get_fn(FN_OPEN_ENCODE_SESSION_EX));
        if (missing.empty()) api.get_preset_config_ex = reinterpret_cast<FnGetPresetConfigEx>(get_fn(FN_GET_ENCODE_PRESET_CONFIG_EX));
        if (missing.empty()) api.initialize_encoder = reinterpret_cast<FnUnary>(get_fn(FN_INITIALIZE_ENCODER));
        if (missing.empty()) api.reconfigure_encoder = reinterpret_cast<FnUnary>(get_fn(FN_RECONFIGURE_ENCODER));
        if (missing.empty()) api.create_bitstream_buffer = reinterpret_cast<FnUnary>(get_fn(FN_CREATE_BITSTREAM_BUFFER));
        if (missing.empty()) api.destroy_bitstream_buffer = reinterpret_cast<FnUnary>(get_fn(FN_DESTROY_BITSTREAM_BUFFER));
        if (missing.empty()) api.register_resource = reinterpret_cast<FnUnary>(get_fn(FN_REGISTER_RESOURCE));
        if (missing.empty()) api.unregister_resource = reinterpret_cast<FnUnary>(get_fn(FN_UNREGISTER_RESOURCE));
        if (missing.empty()) api.map_input_resource = reinterpret_cast<FnUnary>(get_fn(FN_MAP_INPUT_RESOURCE));
        if (missing.empty()) api.unmap_input_resource = reinterpret_cast<FnUnary>(get_fn(FN_UNMAP_INPUT_RESOURCE));
        if (missing.empty()) api.encode_picture = reinterpret_cast<FnUnary>(get_fn(FN_ENCODE_PICTURE));
        if (missing.empty()) api.lock_bitstream = reinterpret_cast<FnUnary>(get_fn(FN_LOCK_BITSTREAM));
        if (missing.empty()) api.unlock_bitstream = reinterpret_cast<FnUnary>(get_fn(FN_UNLOCK_BITSTREAM));
        if (missing.empty()) api.destroy_encoder = reinterpret_cast<FnDestroy>(get_fn(FN_DESTROY_ENCODER));
        if (!missing.empty()) {
            FreeLibrary(module);
            g_api_error = missing;
            return;
        }
        api.module = module;
        g_api = api;
        g_api_ok = true;
    } catch (const std::exception &e) {
        g_api_error = e.what();
        g_api_ok = false;
    } catch (...) {
        g_api_error = "loading nvEncodeAPI64.dll failed";
        g_api_ok = false;
    }
}

const NvEncApi *load_nvenc_api(std::string &error) {
    std::call_once(g_api_once, init_nvenc_api_once);
    if (!g_api_ok) {
        error = g_api_error;
        return nullptr;
    }
    return &g_api;
}

ComPtr<IDXGIAdapter1> is_nvidia_adapter(ID3D11Device *device) {
    ComPtr<IDXGIDevice> dxgi_device;
    if (FAILED(device->QueryInterface(IID_PPV_ARGS(&dxgi_device)))) return nullptr;
    ComPtr<IDXGIAdapter> adapter;
    if (FAILED(dxgi_device->GetAdapter(&adapter))) return nullptr;
    ComPtr<IDXGIAdapter1> adapter1;
    if (FAILED(adapter.As(&adapter1))) return nullptr;
    DXGI_ADAPTER_DESC1 desc{};
    if (FAILED(adapter1->GetDesc1(&desc))) return nullptr;
    if (desc.VendorId == 0x10DE) return adapter1;
    return nullptr;
}

bool create_private_d3d11(IDXGIAdapter1 *adapter, ComPtr<ID3D11Device> &device, ComPtr<ID3D11DeviceContext> &context,
                          std::string &error) {
    static const D3D_FEATURE_LEVEL levels[2] = {D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0};
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT;
    HRESULT hr = D3D11CreateDevice(adapter, D3D_DRIVER_TYPE_UNKNOWN, nullptr, flags, levels, 2, D3D11_SDK_VERSION,
                                   device.GetAddressOf(), nullptr, context.GetAddressOf());
    if (FAILED(hr)) {
        error = fmt("D3D11CreateDevice(nvenc) failed: 0x%08x", (unsigned)hr);
        return false;
    }
    if (!device) {
        error = "D3D11CreateDevice returned null device";
        return false;
    }
    if (!context) {
        error = "D3D11CreateDevice returned null context";
        return false;
    }
    ComPtr<ID3D11Multithread> multithread;
    if (SUCCEEDED(device.As(&multithread))) multithread->SetMultithreadProtected(TRUE);
    win_apply_gpu_scheduling(device.Get());
    return true;
}

// Optional GPU scaler used only when source crop size != encoder size (hybrid scaled rungs).
struct BgraScaler {
    ComPtr<ID3D11VideoDevice> video_device;
    ComPtr<ID3D11VideoContext> video_context;
    ComPtr<ID3D11VideoProcessorEnumerator> enumerator;
    ComPtr<ID3D11VideoProcessor> processor;
    ComPtr<ID3D11VideoProcessorOutputView> out_views[2];
    uint32_t src_w = 0;
    uint32_t src_h = 0;

    bool init(ID3D11Device *device, ID3D11DeviceContext *context, uint32_t src_w_, uint32_t src_h_,
              uint32_t dst_w, uint32_t dst_h, ID3D11Texture2D *dst0, ID3D11Texture2D *dst1, std::string &error) {
        HRESULT hr = device->QueryInterface(IID_PPV_ARGS(&video_device));
        if (FAILED(hr)) {
            error = fmt("ID3D11VideoDevice(scaler): 0x%08x", (unsigned)hr);
            return false;
        }
        hr = context->QueryInterface(IID_PPV_ARGS(&video_context));
        if (FAILED(hr)) {
            error = fmt("ID3D11VideoContext(scaler): 0x%08x", (unsigned)hr);
            return false;
        }
        D3D11_VIDEO_PROCESSOR_CONTENT_DESC desc{};
        desc.InputFrameFormat = D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE;
        desc.InputWidth = src_w_;
        desc.InputHeight = src_h_;
        desc.OutputWidth = dst_w;
        desc.OutputHeight = dst_h;
        desc.Usage = D3D11_VIDEO_USAGE_PLAYBACK_NORMAL;
        hr = video_device->CreateVideoProcessorEnumerator(&desc, &enumerator);
        if (FAILED(hr)) {
            error = fmt("CreateVideoProcessorEnumerator(scaler): 0x%08x", (unsigned)hr);
            return false;
        }
        hr = video_device->CreateVideoProcessor(enumerator.Get(), 0, &processor);
        if (FAILED(hr)) {
            error = fmt("CreateVideoProcessor(scaler): 0x%08x", (unsigned)hr);
            return false;
        }
        RECT dst_rect{0, 0, (LONG)dst_w, (LONG)dst_h};
        video_context->VideoProcessorSetStreamAutoProcessingMode(processor.Get(), 0, FALSE);
        video_context->VideoProcessorSetStreamDestRect(processor.Get(), 0, TRUE, &dst_rect);
        video_context->VideoProcessorSetOutputTargetRect(processor.Get(), TRUE, &dst_rect);
        D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC ov_desc{};
        ov_desc.ViewDimension = D3D11_VPOV_DIMENSION_TEXTURE2D;
        ID3D11Texture2D *dst_texs[2] = {dst0, dst1};
        for (int i = 0; i < 2; i++) {
            hr = video_device->CreateVideoProcessorOutputView(dst_texs[i], enumerator.Get(), &ov_desc, &out_views[i]);
            if (FAILED(hr)) {
                error = fmt("CreateVideoProcessorOutputView(scaler): 0x%08x", (unsigned)hr);
                return false;
            }
            if (!out_views[i]) {
                error = "scaler output view null";
                return false;
            }
        }
        src_w = src_w_;
        src_h = src_h_;
        return true;
    }

    bool blit(ID3D11Texture2D *src_tex, const RECT &src_rect, size_t slot, std::string &error) {
        D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC iv_desc{};
        iv_desc.FourCC = 0;
        iv_desc.ViewDimension = D3D11_VPIV_DIMENSION_TEXTURE2D;
        ComPtr<ID3D11VideoProcessorInputView> iv;
        HRESULT hr = video_device->CreateVideoProcessorInputView(src_tex, enumerator.Get(), &iv_desc, &iv);
        if (FAILED(hr)) {
            error = fmt("CreateVideoProcessorInputView(scaler): 0x%08x", (unsigned)hr);
            return false;
        }
        if (!iv) {
            error = "scaler input view null";
            return false;
        }
        D3D11_VIDEO_PROCESSOR_STREAM stream{};
        stream.Enable = TRUE;
        stream.pInputSurface = iv.Get();
        video_context->VideoProcessorSetStreamSourceRect(processor.Get(), 0, TRUE, &src_rect);
        hr = video_context->VideoProcessorBlt(processor.Get(), out_views[slot].Get(), 0, 1, &stream);
        if (FAILED(hr)) {
            error = fmt("VideoProcessorBlt(scaler) failed: 0x%08x", (unsigned)hr);
            return false;
        }
        return true;
    }
};

struct RegisteredSlot {
    ComPtr<ID3D11Texture2D> tex;
    void *reg_handle = nullptr;
};

struct OpenedTexture {
    HANDLE shared_handle = 0;
    ComPtr<ID3D11Texture2D> texture;
};

}  // namespace

class NvEncH264Encoder : public H264Encoder {
public:
    const NvEncApi *api = nullptr;
    StEncoderConfig config{};
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    void *encoder = nullptr;
    RawBuf<SZ_INIT_PARAMS> init_params;
    std::unique_ptr<RawBuf<SZ_CONFIG>> enc_config;
    RegisteredSlot slots[2];
    size_t slot_idx = 0;
    void *bitstream = nullptr;
    std::vector<OpenedTexture> opened_cache;
    std::unique_ptr<BgraScaler> scaler;
    uint32_t normal_bitrate = 0;
    uint32_t high_bitrate = 0;
    bool bitrate_raised = false;
    bool bitrate_dirty = false;
    uint32_t frame_idx = 0;
    AnnexBNormalizer normalizer;
    std::vector<uint8_t> normalize_scratch;
    std::vector<uint8_t> cropped_scratch;
    std::vector<uint8_t> resized_scratch;

    ~NvEncH264Encoder() override {
        if (!api) return;
        if (bitstream) {
            api->destroy_bitstream_buffer(encoder, bitstream);
            bitstream = nullptr;
        }
        for (auto &slot : slots) {
            if (slot.reg_handle) {
                api->unregister_resource(encoder, slot.reg_handle);
                slot.reg_handle = nullptr;
            }
        }
        if (encoder) {
            api->destroy_encoder(encoder);
            encoder = nullptr;
        }
    }

    bool init_session(std::string &error) {
        // 2. Query NVIDIA's official P1 + ULTRA_LOW_LATENCY preset config.
        RawBuf<SZ_PRESET_CONFIG> preset_cfg;
        preset_cfg.write_u32(0, NV_ENC_PRESET_CONFIG_VER);
        preset_cfg.write_u32(8, NV_ENC_CONFIG_VER);  // presetCfg.version
        uint32_t st = api->get_preset_config_ex(encoder, NV_ENC_CODEC_H264_GUID, NV_ENC_PRESET_P1_GUID,
                                                NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY, preset_cfg.ptr());
        if (st != NV_ENC_SUCCESS) {
            error = fmt("nvEncGetEncodePresetConfigEx failed (status=%u)", st);
            return false;
        }

        // Copy presetCfg into a heap NV_ENC_CONFIG so its address stays pinned for reconfigure.
        enc_config.reset(new RawBuf<SZ_CONFIG>());
        std::memcpy(enc_config->bytes, preset_cfg.bytes + 8, SZ_CONFIG);

        normal_bitrate = config.bitrate < 100000 ? 100000 : config.bitrate;
        high_bitrate = config.high_bitrate < normal_bitrate ? normal_bitrate : config.high_bitrate;
        uint32_t fps = config.fps > 0 ? config.fps : 1;
        uint32_t vbv = normal_bitrate / fps;
        if (vbv < 65536) vbv = 65536;

        // Configure NV_ENC_CONFIG fields (exact offsets verified against nvEncodeAPI.h v11.1).
        enc_config->write_u32(0, NV_ENC_CONFIG_VER);
        enc_config->write_guid(4, NV_ENC_H264_PROFILE_HIGH_GUID);  // profileGUID
        enc_config->write_u32(20, NVENC_INFINITE_GOPLENGTH);       // gopLength (IDR on demand)
        enc_config->write_u32(24, 1);                              // frameIntervalP = 1 (IPPP, zero B-frames)

        // NV_ENC_RC_PARAMS at offset 40 inside NV_ENC_CONFIG:
        const size_t RC = 40;
        enc_config->write_u32(RC, 0x7101'000B);                 // NV_ENC_RC_PARAMS_VER
        enc_config->write_u32(RC + 4, NV_ENC_PARAMS_RC_CBR);    // rateControlMode
        enc_config->write_u32(RC + 20, normal_bitrate);         // averageBitRate
        enc_config->write_u32(RC + 24, normal_bitrate);         // maxBitRate
        enc_config->write_u32(RC + 28, vbv);                    // vbvBufferSize (1-frame VBV)
        enc_config->write_u32(RC + 32, vbv);                    // vbvInitialDelay
        // Bitfield at RC + 36: clear enableAQ (0x08) and enableLookahead (0x20),
        // set enableMaxQP (0x02) and zeroReorderDelay (0x200).
        uint32_t rc_flags = enc_config->read_u32(RC + 36);
        rc_flags &= ~(0x08u | 0x20u);
        rc_flags |= 0x02u | 0x200u;
        enc_config->write_u32(RC + 36, rc_flags);
        // maxQP (NV_ENC_QP: qpInterP, qpInterB, qpIntra) at RC + 52:
        uint32_t max_qp = config.max_qp;
        if (max_qp < 16) max_qp = 16;
        if (max_qp > 51) max_qp = 51;
        enc_config->write_u32(RC + 52, max_qp);
        enc_config->write_u32(RC + 56, max_qp);
        enc_config->write_u32(RC + 60, max_qp);
        // lowDelayKeyFrameScale (u8) at RC + 92:
        enc_config->write_u8(RC + 92, 1);
        // multiPass at RC + 100: disabled (single-pass fastest)
        enc_config->write_u32(RC + 100, NV_ENC_MULTI_PASS_DISABLED);

        // NV_ENC_CONFIG_H264 at offset 168 inside NV_ENC_CONFIG:
        const size_t H264 = 168;
        uint32_t h264_flags = enc_config->read_u32(H264);
        h264_flags |= 0x0000'1000u;                              // repeatSPSPPS = 1
        h264_flags &= ~(0x0000'0080u | 0x0000'0040u | 0x0000'0020u);  // disableSPSPPS=0, outputAUD=0, outputPictureTimingSEI=0
        enc_config->write_u32(H264, h264_flags);
        enc_config->write_u32(H264 + 8, NVENC_INFINITE_GOPLENGTH);  // idrPeriod
        enc_config->write_u32(H264 + 44, 2);                        // entropyCodingMode = CAVLC (~0.5-1 ms faster than CABAC)

        // NV_ENC_CONFIG_H264_VUI_PARAMETERS at H264 + 72 (BT.709 studio range matching color.rs & stills):
        const size_t VUI = H264 + 72;
        enc_config->write_u32(VUI + 8, 1);   // videoSignalTypePresentFlag = 1
        enc_config->write_u32(VUI + 12, 5);  // videoFormat = unspecified
        enc_config->write_u32(VUI + 16, 0);  // videoFullRangeFlag = 0 (studio 16..235)
        enc_config->write_u32(VUI + 20, 1);  // colourDescriptionPresentFlag = 1
        enc_config->write_u32(VUI + 24, 1);  // colourPrimaries = BT.709
        enc_config->write_u32(VUI + 28, 1);  // transferCharacteristics = BT.709
        enc_config->write_u32(VUI + 32, 1);  // colourMatrix = BT.709

        // 3. Initialize encoder.
        init_params.write_u32(0, NV_ENC_INITIALIZE_PARAMS_VER);
        init_params.write_guid(4, NV_ENC_CODEC_H264_GUID);
        init_params.write_guid(20, NV_ENC_PRESET_P1_GUID);
        init_params.write_u32(36, config.width);   // encodeWidth
        init_params.write_u32(40, config.height);  // encodeHeight
        init_params.write_u32(44, config.width);   // darWidth
        init_params.write_u32(48, config.height);  // darHeight
        init_params.write_u32(52, fps);            // frameRateNum
        init_params.write_u32(56, 1);              // frameRateDen
        init_params.write_u32(60, 0);              // enableEncodeAsync = 0 (direct synchronous lock)
        init_params.write_u32(64, 1);              // enablePTD = 1
        init_params.write_ptr(88, enc_config->ptr());  // encodeConfig
        init_params.write_u32(96, config.width);   // maxEncodeWidth
        init_params.write_u32(100, config.height); // maxEncodeHeight
        init_params.write_u32(136, NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY);  // tuningInfo

        st = api->initialize_encoder(encoder, init_params.ptr());
        if (st != NV_ENC_SUCCESS) {
            error = fmt("nvEncInitializeEncoder failed (status=%u)", st);
            return false;
        }

        // 4. Create 2 persistent BGRA input textures registered once with NVENC.
        D3D11_TEXTURE2D_DESC tex_desc{};
        tex_desc.Width = config.width;
        tex_desc.Height = config.height;
        tex_desc.MipLevels = 1;
        tex_desc.ArraySize = 1;
        tex_desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        tex_desc.SampleDesc.Count = 1;
        tex_desc.SampleDesc.Quality = 0;
        tex_desc.Usage = D3D11_USAGE_DEFAULT;
        tex_desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
        tex_desc.CPUAccessFlags = 0;
        tex_desc.MiscFlags = 0;
        for (int i = 0; i < 2; i++) {
            HRESULT hr = device->CreateTexture2D(&tex_desc, nullptr, &slots[i].tex);
            if (FAILED(hr)) {
                error = fmt("CreateTexture2D(nvenc input): 0x%08x", (unsigned)hr);
                return false;
            }
            if (!slots[i].tex) {
                error = "nvenc input texture null";
                return false;
            }
            RawBuf<SZ_REGISTER_RES> reg;
            reg.write_u32(0, NV_ENC_REGISTER_RESOURCE_VER);
            reg.write_u32(4, NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX);
            reg.write_u32(8, config.width);
            reg.write_u32(12, config.height);
            reg.write_u32(16, 0);  // pitch = 0 for DX11
            reg.write_u32(20, 0);  // subResourceIndex = 0
            reg.write_ptr(24, slots[i].tex.Get());
            reg.write_u32(40, NV_ENC_BUFFER_FORMAT_ARGB);
            reg.write_u32(44, NV_ENC_INPUT_IMAGE);
            st = api->register_resource(encoder, reg.ptr());
            if (st != NV_ENC_SUCCESS) {
                error = fmt("nvEncRegisterResource failed (status=%u)", st);
                return false;
            }
            slots[i].reg_handle = reg.read_ptr(32);
        }

        // 5. Create persistent output bitstream buffer.
        RawBuf<SZ_CREATE_BS> bs_req;
        bs_req.write_u32(0, NV_ENC_CREATE_BITSTREAM_BUFFER_VER);
        st = api->create_bitstream_buffer(encoder, bs_req.ptr());
        if (st != NV_ENC_SUCCESS) {
            error = fmt("nvEncCreateBitstreamBuffer failed (status=%u)", st);
            return false;
        }
        bitstream = bs_req.read_ptr(16);

        slot_idx = 0;
        bitrate_raised = false;
        bitrate_dirty = false;
        frame_idx = 0;
        return true;
    }

    bool open_shared_cached(const WinFrame *gpu, ComPtr<ID3D11Texture2D> &out, std::string &error) {
        if (gpu->shared_handle == 0) {
            error = "GPU frame is not shareable";
            return false;
        }
        for (const auto &entry : opened_cache) {
            if (entry.shared_handle == gpu->shared_handle) {
                out = entry.texture;
                return true;
            }
        }
        ComPtr<ID3D11Texture2D> opened;
        HRESULT hr = device->OpenSharedResource(gpu->shared_handle, IID_PPV_ARGS(&opened));
        if (FAILED(hr)) {
            error = fmt("OpenSharedResource(nvenc): 0x%08x", (unsigned)hr);
            return false;
        }
        if (!opened) {
            error = "opened nvenc shared texture null";
            return false;
        }
        if (opened_cache.size() >= 16) opened_cache.clear();
        OpenedTexture entry;
        entry.shared_handle = gpu->shared_handle;
        entry.texture = opened;
        opened_cache.push_back(entry);
        out = opened;
        return true;
    }

    void update_bitrate_if_needed(bool high_quality) {
        if (!bitrate_dirty && high_quality == bitrate_raised) return;
        uint32_t target = high_quality ? high_bitrate : normal_bitrate;
        uint32_t fps = config.fps > 0 ? config.fps : 1;
        uint32_t vbv = target / fps;
        if (vbv < 65536) vbv = 65536;
        const size_t RC = 40;
        enc_config->write_u32(RC + 20, target);
        enc_config->write_u32(RC + 24, target);
        enc_config->write_u32(RC + 28, vbv);
        enc_config->write_u32(RC + 32, vbv);

        RawBuf<SZ_RECONFIG_PARAMS> recfg;
        recfg.write_u32(0, NV_ENC_RECONFIGURE_PARAMS_VER);
        std::memcpy(recfg.bytes + 8, init_params.bytes, SZ_INIT_PARAMS);
        // Ensure reInitEncodeParams.encodeConfig points to our updated enc_config.
        recfg.write_ptr(8 + 88, enc_config->ptr());
        uint32_t st = api->reconfigure_encoder(encoder, recfg.ptr());
        if (st == NV_ENC_SUCCESS) {
            bitrate_raised = high_quality;
            bitrate_dirty = false;
        } else {
            win_log("[encoder %u] nvEncReconfigureEncoder failed (status=%u)", config.id, st);
        }
    }

    bool populate_slot(const EncodeRequest &req, size_t slot, std::string &error) {
        const WinFrame *frame = req.frame;
        if (frame->texture.Get() != nullptr) {
            ComPtr<ID3D11Texture2D> src_tex;
            if (!open_shared_cached(frame, src_tex, error)) return false;
            uint32_t left = 0, top = 0, right = frame->width, bottom = frame->height;
            if (req.has_crop) {
                left = req.crop_x;
                top = req.crop_y;
                right = left + req.crop_w;
                bottom = top + req.crop_h;
            }
            uint32_t crop_w = right > left ? right - left : 0;
            uint32_t crop_h = bottom > top ? bottom - top : 0;
            if (crop_w == config.width && crop_h == config.height) {
                // Fast path: 1:1 GPU tile crop directly into the registered ARGB texture.
                D3D11_BOX src_box{};
                src_box.left = left;
                src_box.top = top;
                src_box.front = 0;
                src_box.right = right;
                src_box.bottom = bottom;
                src_box.back = 1;
                context->CopySubresourceRegion(slots[slot].tex.Get(), 0, 0, 0, 0, src_tex.Get(), 0, &src_box);
            } else {
                bool need_scaler = !scaler || scaler->src_w != frame->width || scaler->src_h != frame->height;
                if (need_scaler) {
                    auto next = std::make_unique<BgraScaler>();
                    if (!next->init(device.Get(), context.Get(), frame->width, frame->height, config.width,
                                    config.height, slots[0].tex.Get(), slots[1].tex.Get(), error)) {
                        return false;
                    }
                    scaler = std::move(next);
                }
                RECT rect{};
                rect.left = (LONG)left;
                rect.top = (LONG)top;
                rect.right = (LONG)right;
                rect.bottom = (LONG)bottom;
                if (!scaler->blit(src_tex.Get(), rect, slot, error)) return false;
            }
            return true;
        }

        // CPU BGRA frame: tightly packed pixels.
        const uint8_t *pixels = frame->pixels.data();
        size_t fw = frame->width;
        size_t fh = frame->height;
        size_t stride = fw * 4;
        size_t out_w = config.width;
        size_t out_h = config.height;
        std::vector<uint8_t> &cropped = cropped_scratch;
        std::vector<uint8_t> &resized = resized_scratch;
        cropped.clear();
        resized.clear();
        const uint8_t *source = pixels;
        size_t buffer_stride = stride;
        uint32_t cx = 0, cy = 0;
        size_t source_w = fw;
        size_t source_h = fh;
        size_t source_size = frame->pixels.size();
        if (req.has_crop) {
            if (req.crop_w == config.width && req.crop_h == config.height) {
                cx = req.crop_x;
                cy = req.crop_y;
            } else {
                size_t cw = req.crop_w;
                size_t ch = req.crop_h;
                cropped.assign(cw * ch * 4, 0);
                for (size_t row = 0; row < ch; row++) {
                    const uint8_t *src_row =
                        pixels + ((size_t)req.crop_y + row) * stride + (size_t)req.crop_x * 4;
                    std::memcpy(cropped.data() + row * cw * 4, src_row, cw * 4);
                }
                win_resize_bgra(cropped.data(), cw * 4, (uint32_t)cw, (uint32_t)ch, config.width, config.height, resized);
                source = resized.data();
                buffer_stride = out_w * 4;
                source_w = out_w;
                source_h = out_h;
                source_size = resized.size();
            }
        } else if (fw != out_w || fh != out_h) {
            win_resize_bgra(pixels, stride, frame->width, frame->height, config.width, config.height, resized);
            source = resized.data();
            buffer_stride = out_w * 4;
            source_w = out_w;
            source_h = out_h;
            source_size = resized.size();
        }

        size_t w = out_w;
        size_t h = out_h;
        size_t offset = (size_t)cy * buffer_stride + (size_t)cx * 4;
        size_t row = w * 4;
        if (h == 0 || w == 0 || buffer_stride < row || (size_t)cx + w > source_w || (size_t)cy + h > source_h ||
            offset + (h - 1) * buffer_stride + row > source_size) {
            error = fmt("CPU frame too small for a %zux%zu tile at (%zu, %zu)", w, h, (size_t)cx, (size_t)cy);
            return false;
        }
        context->UpdateSubresource(slots[slot].tex.Get(), 0, nullptr, source + offset, (UINT)buffer_stride, 0);
        return true;
    }

    bool encode(const EncodeRequest &request, EncodeOutcome &outcome, std::string &error) override {
        outcome = {};
        uint64_t total_start = st_now_us();
        uint64_t vp_start = total_start;
        size_t slot = slot_idx;
        slot_idx ^= 1;
        if (!populate_slot(request, slot, error)) return false;
        update_bitrate_if_needed(request.high_quality);
        outcome.scale_us = st_now_us() - vp_start;
        uint64_t mft_start = st_now_us();

        RawBuf<SZ_MAP_RES> map;
        map.write_u32(0, NV_ENC_MAP_INPUT_RESOURCE_VER);
        map.write_ptr(16, slots[slot].reg_handle);
        uint32_t st = api->map_input_resource(encoder, map.ptr());
        if (st != NV_ENC_SUCCESS) {
            error = fmt("nvEncMapInputResource failed (status=%u)", st);
            return false;
        }
        void *mapped_res = map.read_ptr(24);
        uint32_t mapped_fmt = map.read_u32(32);

        RawBuf<SZ_PIC_PARAMS> pic;
        pic.write_u32(0, NV_ENC_PIC_PARAMS_VER);
        pic.write_u32(4, config.width);   // inputWidth
        pic.write_u32(8, config.height);  // inputHeight
        pic.write_u32(12, config.width);  // inputPitch
        uint32_t flags = request.force_keyframe ? (NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_OUTPUT_SPSPPS) : 0;
        pic.write_u32(16, flags);
        pic.write_u32(20, frame_idx);
        frame_idx = frame_idx + 1;
        pic.write_u64(24, request.pts_us);  // inputTimeStamp
        uint32_t fps = config.fps > 0 ? config.fps : 1;
        pic.write_u64(32, 1000000ull / (uint64_t)fps);  // inputDuration
        pic.write_ptr(40, mapped_res);                   // inputBuffer
        pic.write_ptr(48, bitstream);                    // outputBitstream
        pic.write_u32(64, mapped_fmt);                   // bufferFmt
        pic.write_u32(68, NV_ENC_PIC_STRUCT_FRAME);      // pictureStruct

        uint32_t enc_st = api->encode_picture(encoder, pic.ptr());
        if (enc_st != NV_ENC_SUCCESS) {
            api->unmap_input_resource(encoder, mapped_res);
            error = fmt("nvEncEncodePicture failed (status=%u)", enc_st);
            return false;
        }

        RawBuf<SZ_LOCK_BS> lock;
        lock.write_u32(0, NV_ENC_LOCK_BITSTREAM_VER);
        lock.write_ptr(8, bitstream);
        uint32_t lock_st = api->lock_bitstream(encoder, lock.ptr());
        if (lock_st != NV_ENC_SUCCESS) {
            api->unmap_input_resource(encoder, mapped_res);
            error = fmt("nvEncLockBitstream failed (status=%u)", lock_st);
            return false;
        }

        const uint8_t *bs_ptr = static_cast<const uint8_t *>(lock.read_ptr(56));
        size_t bs_len = lock.read_u32(36);
        uint64_t out_pts = lock.read_u64(40);
        uint32_t pic_type = lock.read_u32(64);
        bool is_key = pic_type == NV_ENC_PIC_TYPE_IDR || pic_type == NV_ENC_PIC_TYPE_I;
        const uint8_t *normalized_data = nullptr;
        size_t normalized_len = 0;
        bool keyframe = false;
        bool normalized = false;
        if (bs_ptr && bs_len > 0) {
            normalized = normalizer.normalize(bs_ptr, bs_len, is_key, normalized_data, normalized_len, keyframe,
                                              normalize_scratch);
        }
        StHandle event_bytes = 0;
        if (normalized) event_bytes = st_bytes_new(normalized_data, normalized_len);

        api->unlock_bitstream(encoder, bitstream);
        api->unmap_input_resource(encoder, mapped_res);

        outcome.mft_us = st_now_us() - mft_start;
        outcome.total_us = st_now_us() - total_start;
        if (!normalized) return true;
        if (!event_bytes) {
            error = "st_bytes_new failed";
            return false;
        }
        outcome.has_sample = true;
        outcome.sample.bytes = event_bytes;
        outcome.sample.keyframe = keyframe;
        outcome.sample.pts_us = out_pts > 0 ? out_pts : request.pts_us;
        return true;
    }

    void set_bitrate(uint32_t bitrate, uint32_t high) override {
        uint32_t normal = bitrate < 100000 ? 100000 : bitrate;
        uint32_t high_normalized = high < normal ? normal : high;
        normal_bitrate = normal;
        high_bitrate = high_normalized;
        bitrate_dirty = true;
        update_bitrate_if_needed(bitrate_raised);
    }

    const char *backend_name() const override { return "NVENC Direct H.264"; }
};

H264Encoder *create_nvenc_encoder(const StEncoderConfig &config, ID3D11Device *parent_device, std::string &error) {
    if (config.software == 1) {
        error = "software encoder forced";
        return nullptr;
    }
    if (!parent_device) {
        error = "no D3D11 device for direct NVENC";
        return nullptr;
    }
    ComPtr<IDXGIAdapter1> adapter = is_nvidia_adapter(parent_device);
    if (!adapter) {
        error = "adapter is not NVIDIA (0x10DE)";
        return nullptr;
    }
    const NvEncApi *api = load_nvenc_api(error);
    if (!api) return nullptr;
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    if (!create_private_d3d11(adapter.Get(), device, context, error)) return nullptr;

    // 1. Open NVENC session on our private D3D11 device.
    RawBuf<SZ_OPEN_SESSION> open_params;
    open_params.write_u32(0, NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER);
    open_params.write_u32(4, NV_ENC_DEVICE_TYPE_DIRECTX);
    open_params.write_ptr(8, device.Get());
    open_params.write_u32(24, NVENCAPI_VERSION);

    void *encoder = nullptr;
    uint32_t st = api->open_session_ex(open_params.ptr(), &encoder);
    if (st != NV_ENC_SUCCESS || !encoder) {
        if (encoder) api->destroy_encoder(encoder);
        error = fmt("nvEncOpenEncodeSessionEx failed (status=%u)", st);
        return nullptr;
    }

    std::unique_ptr<NvEncH264Encoder> self(new (std::nothrow) NvEncH264Encoder());
    if (!self) {
        api->destroy_encoder(encoder);
        error = "out of memory";
        return nullptr;
    }
    self->api = api;
    self->config = config;
    self->device = device;
    self->context = context;
    self->encoder = encoder;
    if (!self->init_session(error)) return nullptr;

    win_log("[encoder] using direct NVENC SDK (nvEncodeAPI64.dll P1 ULTRA_LOW_LATENCY ARGB, %ux%u@%ufps, %.1f Mbps)",
            config.width, config.height, config.fps, (double)config.bitrate / 1000000.0);
    return self.release();
}
