// Media Foundation H.264 encoder MFT (hardware-first via MFTEnumEx with
// MFT_ENUM_FLAG_HARDWARE, falling back to software CLSID_CMSH264EncoderMFT).
//
// Supports:
// - Both asynchronous hardware MFTs (MF_TRANSFORM_ASYNC + IMFMediaEventGenerator) and
//   synchronous MFTs (CMSH264EncoderMFT).
// - GPU BGRA -> NV12 conversion + tile cropping via ID3D11VideoProcessor feeding
//   MFCreateDXGISurfaceBuffer + IMFDXGIDeviceManager when the MFT is D3D11-aware.
// - CPU BGRA -> NV12 path for --fake-source and software-MFT fallback.
// - Low latency, zero B-frames, High profile, CBR, on-demand IDR (AVEncVideoForceKeyFrame),
//   quality floor (AVEncVideoMaxQP), and Annex-B SPS/PPS normalization on every keyframe.

#include "encoder.h"
#include "color.h"

#include <d3d11_1.h>
#include <d3d11_4.h>
#include <dxgi.h>
#include <mfapi.h>
#include <mferror.h>
#include <mfidl.h>
#include <mfobjects.h>
#include <mftransform.h>
#include <codecapi.h>
#include <objbase.h>
#include <oleauto.h>
#include <strmif.h>

#include <atomic>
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
    vsnprintf(buffer, sizeof(buffer), format, args);
    va_end(args);
    return std::string(buffer);
}

std::string ok_str(HRESULT hr) {
    if (SUCCEEDED(hr)) return "ok";
    return fmt("rejected(0x%08x)", (unsigned)hr);
}

// Standard Media Foundation H.264 CodecAPI GUIDs (from codecapi.h).
const GUID CODECAPI_AV_LOW_LATENCY_MODE = {0x9c27891a, 0xed7a, 0x40e1,
                                           {0x88, 0xe8, 0xb2, 0x27, 0x27, 0xa0, 0x24, 0xee}};
const GUID CODECAPI_AV_ENC_COMMON_RATE_CONTROL_MODE = {0x1c0608e9, 0x370c, 0x4710,
                                                       {0x8a, 0x58, 0xcb, 0x61, 0x81, 0xc4, 0x24, 0x23}};
const GUID CODECAPI_AV_ENC_COMMON_MEAN_BIT_RATE = {0xf7222374, 0x2144, 0x4815,
                                                   {0xb5, 0x50, 0xa3, 0x7f, 0x8e, 0x12, 0xee, 0x52}};
const GUID CODECAPI_AV_ENC_COMMON_MAX_BIT_RATE = {0x9651eae4, 0x39b9, 0x4ebf,
                                                  {0x85, 0xef, 0xd7, 0xf4, 0x44, 0xec, 0x74, 0x65}};
const GUID CODECAPI_AV_ENC_MPV_DEFAULT_B_PICTURE_COUNT = {0x8d390aac, 0xdc5c, 0x4200,
                                                         {0xb5, 0x7f, 0x81, 0x4d, 0x04, 0xba, 0xba, 0xb2}};
const GUID CODECAPI_AV_ENC_MPV_GOP_SIZE = {0x95f31b26, 0x95a4, 0x41aa,
                                           {0x93, 0x03, 0x24, 0x6a, 0x7f, 0xc6, 0xee, 0xf1}};
const GUID CODECAPI_AV_ENC_VIDEO_FORCE_KEY_FRAME = {0x398c1b98, 0x8353, 0x475a,
                                                    {0x9e, 0xf2, 0x8f, 0x26, 0x5d, 0x26, 0x03, 0x45}};
const GUID CODECAPI_AV_ENC_VIDEO_MAX_QP = {0x3daf6f66, 0xa6a7, 0x45e0,
                                           {0xa8, 0xe5, 0xf2, 0x74, 0x3f, 0x46, 0xa3, 0xa2}};
const GUID CODECAPI_AV_ENC_COMMON_QUALITY_VS_SPEED = {0x98332df8, 0x03cd, 0x476b,
                                                      {0x89, 0xfa, 0x3f, 0x9e, 0x44, 0x2d, 0xec, 0x9f}};
const GUID CODECAPI_AV_ENC_H264_CABAC_ENABLE = {0xee6cad62, 0xd305, 0x4248,
                                                {0xa5, 0x0e, 0xe1, 0xb2, 0x55, 0xf7, 0xca, 0xf8}};
const GUID CODECAPI_AV_ENC_COMMON_BUFFER_SIZE = {0x0db96574, 0xb6a4, 0x4c8b,
                                                 {0x81, 0x06, 0x37, 0x73, 0xde, 0x03, 0x10, 0xcd}};
const GUID CODECAPI_AV_ENC_NUM_WORKER_THREADS = {0xb0c8bf60, 0x16f7, 0x4951,
                                                 {0xa3, 0x0b, 0x1d, 0xb1, 0x60, 0x92, 0x93, 0xd6}};
const GUID CODECAPI_AV_ENC_SLICE_CONTROL_MODE = {0xe9e782ef, 0x5f18, 0x44c9,
                                                 {0xa9, 0x0b, 0xe9, 0xc3, 0xc2, 0xc1, 0x7b, 0x0b}};
const GUID CODECAPI_AV_ENC_SLICE_CONTROL_SIZE = {0x92f51df3, 0x07a5, 0x4172,
                                                 {0xae, 0xfe, 0xc6, 0x9c, 0xa3, 0xb6, 0x0e, 0x35}};

static_assert(sizeof(D3D11_VIDEO_PROCESSOR_COLOR_SPACE) == 4, "color space bitfield size");

std::atomic<bool> g_logged_max_qp_unsupported{false};
std::atomic<bool> g_logged_codec_api{false};
std::atomic<bool> g_logged_hw_codec_api{false};
std::atomic<bool> g_logged_mean_bitrate_failed{false};
std::atomic<bool> g_logged_max_bitrate_failed{false};
std::atomic<bool> g_logged_buffer_size_failed{false};
std::atomic<bool> g_logged_rate_control_failed{false};
std::atomic<bool> g_logged_cabac_failed{false};
std::atomic<bool> g_logged_worker_threads_failed{false};
std::atomic<bool> g_logged_slice_failed{false};
std::atomic<bool> g_logged_quality_speed_failed{false};
std::atomic<bool> g_logged_sw_codec_api{false};

void log_property_failed_once(std::atomic<bool> &flag, const char *property, HRESULT hr) {
    bool expected = false;
    if (flag.compare_exchange_strong(expected, true)) {
        win_log("[encoder] %s not accepted (0x%08x)", property, static_cast<unsigned>(hr));
    }
}

thread_local int tls_com_refs = 0;

std::once_flag g_mf_once;
HRESULT g_mf_start_hr = E_FAIL;

bool ensure_mf_started(std::string &error) {
    HRESULT co = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (SUCCEEDED(co)) tls_com_refs++;
    std::call_once(g_mf_once, [] { g_mf_start_hr = MFStartup(MF_VERSION, MFSTARTUP_NOSOCKET); });
    if (FAILED(g_mf_start_hr)) {
        error = fmt("MFStartup failed: 0x%08x", (unsigned)g_mf_start_hr);
        return false;
    }
    return true;
}

uint64_t pack_u64(uint32_t hi, uint32_t lo) { return ((uint64_t)hi << 32) | (uint64_t)lo; }

HRESULT set_bool_value(ICodecAPI *api, const GUID &key, bool value) {
    VARIANT var;
    VariantInit(&var);
    var.vt = VT_BOOL;
    var.boolVal = value ? VARIANT_TRUE : VARIANT_FALSE;
    return api->SetValue(&key, &var);
}

HRESULT set_u32_value(ICodecAPI *api, const GUID &key, uint32_t value) {
    VARIANT var;
    VariantInit(&var);
    var.vt = VT_UI4;
    var.ulVal = value;
    return api->SetValue(&key, &var);
}

uint32_t one_frame_budget_bytes(uint32_t bitrate_bps, uint32_t fps) {
    if (fps == 0) fps = 1;
    uint64_t bytes = static_cast<uint64_t>(bitrate_bps) / (8ull * static_cast<uint64_t>(fps));
    if (bytes < 1) bytes = 1;
    if (bytes > 0xFFFFFFFFull) bytes = 0xFFFFFFFFull;
    return static_cast<uint32_t>(bytes);
}

// Owns the three bitrate properties together: mean, peak (2x) and, for LowDelayVBR, the
// one-frame VBV buffer in bytes so frame sizes stay within the session budget.
bool apply_bitrate_properties(ICodecAPI *api, uint32_t bitrate_bps, bool low_delay_vbr, uint32_t fps) {
    HRESULT mean_hr = set_u32_value(api, CODECAPI_AV_ENC_COMMON_MEAN_BIT_RATE, bitrate_bps);
    if (FAILED(mean_hr)) log_property_failed_once(g_logged_mean_bitrate_failed, "AVEncCommonMeanBitRate", mean_hr);
    uint32_t max_bitrate = bitrate_bps > 0x7FFFFFFFu ? 0xFFFFFFFFu : bitrate_bps * 2u;
    HRESULT max_hr = set_u32_value(api, CODECAPI_AV_ENC_COMMON_MAX_BIT_RATE, max_bitrate);
    if (FAILED(max_hr)) log_property_failed_once(g_logged_max_bitrate_failed, "AVEncCommonMaxBitRate", max_hr);
    bool ok = SUCCEEDED(mean_hr) && SUCCEEDED(max_hr);
    if (low_delay_vbr) {
        uint32_t buffer_bytes = one_frame_budget_bytes(bitrate_bps, fps);
        HRESULT buffer_hr = set_u32_value(api, CODECAPI_AV_ENC_COMMON_BUFFER_SIZE, buffer_bytes);
        if (FAILED(buffer_hr)) {
            log_property_failed_once(g_logged_buffer_size_failed, "AVEncCommonBufferSize", buffer_hr);
        }
        ok = ok && SUCCEEDED(buffer_hr);
    }
    return ok;
}

struct CachedInput {
    HANDLE shared_handle = 0;
    ComPtr<ID3D11Texture2D> tex;
    ComPtr<ID3D11VideoProcessorInputView> view;
};

struct GpuNv12Converter {
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11VideoDevice> video_device;
    ComPtr<ID3D11VideoContext> video_context;
    ComPtr<ID3D11VideoProcessorEnumerator> enumerator;
    ComPtr<ID3D11VideoProcessor> processor;
    ComPtr<ID3D11Texture2D> nv12_tex[2];
    ComPtr<ID3D11VideoProcessorOutputView> nv12_view[2];
    size_t nv12_slot = 0;
    std::vector<CachedInput> input_cache;
    bool has_last_src_rect = false;
    RECT last_src_rect{};
    ComPtr<ID3D11Texture2D> staging_nv12;
    uint32_t src_w = 0;
    uint32_t src_h = 0;
    uint32_t dst_w = 0;
    uint32_t dst_h = 0;

    bool init(ID3D11Device *dev, ID3D11DeviceContext *ctx, uint32_t src_w_, uint32_t src_h_, uint32_t dst_w_,
              uint32_t dst_h_, std::string &error) {
        HRESULT hr = dev->QueryInterface(IID_PPV_ARGS(&video_device));
        if (FAILED(hr)) {
            error = fmt("ID3D11VideoDevice unavailable: 0x%08x", (unsigned)hr);
            return false;
        }
        hr = ctx->QueryInterface(IID_PPV_ARGS(&video_context));
        if (FAILED(hr)) {
            error = fmt("ID3D11VideoContext unavailable: 0x%08x", (unsigned)hr);
            return false;
        }
        device = dev;
        context = ctx;
        src_w = src_w_;
        src_h = src_h_;
        dst_w = dst_w_;
        dst_h = dst_h_;

        D3D11_VIDEO_PROCESSOR_CONTENT_DESC content_desc{};
        content_desc.InputFrameFormat = D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE;
        content_desc.InputWidth = src_w_;
        content_desc.InputHeight = src_h_;
        content_desc.OutputWidth = dst_w_;
        content_desc.OutputHeight = dst_h_;
        content_desc.Usage = D3D11_VIDEO_USAGE_PLAYBACK_NORMAL;
        hr = video_device->CreateVideoProcessorEnumerator(&content_desc, &enumerator);
        if (FAILED(hr)) {
            error = fmt("CreateVideoProcessorEnumerator failed: 0x%08x", (unsigned)hr);
            return false;
        }
        hr = video_device->CreateVideoProcessor(enumerator.Get(), 0, &processor);
        if (FAILED(hr)) {
            error = fmt("CreateVideoProcessor failed: 0x%08x", (unsigned)hr);
            return false;
        }

        // Disable automatic driver post-processing (noise reduction, edge enhancement, etc.)
        // and configure constant destination/output rects once.
        RECT dst_rect{0, 0, (LONG)dst_w_, (LONG)dst_h_};
        video_context->VideoProcessorSetStreamAutoProcessingMode(processor.Get(), 0, FALSE);
        video_context->VideoProcessorSetStreamDestRect(processor.Get(), 0, TRUE, &dst_rect);
        video_context->VideoProcessorSetOutputTargetRect(processor.Get(), TRUE, &dst_rect);

        // Configure explicit Full-range sRGB/BT.709 RGB input -> Studio-range BT.709 NV12 output,
        // matching color.rs and H.264 BT.709 VUI so video matches lossless PNG stills accurately.
        ComPtr<ID3D11VideoContext1> vc1;
        if (SUCCEEDED(video_context.As(&vc1))) {
            vc1->VideoProcessorSetStreamColorSpace1(processor.Get(), 0, DXGI_COLOR_SPACE_RGB_FULL_G22_NONE_P709);
            vc1->VideoProcessorSetOutputColorSpace1(processor.Get(), DXGI_COLOR_SPACE_YCBCR_STUDIO_G22_LEFT_P709);
        } else {
            // Fallback D3D11.0 color space bitfield:
            // Stream: RGB_Range=0 (full 0..255), YCbCr_Matrix=1 (BT.709), Nominal_Range=2 (0..255)
            // Output: RGB_Range=0, YCbCr_Matrix=1 (BT.709), Nominal_Range=1 (16..235)
            D3D11_VIDEO_PROCESSOR_COLOR_SPACE in_cs{};
            D3D11_VIDEO_PROCESSOR_COLOR_SPACE out_cs{};
            in_cs.Usage = 0;
            in_cs.RGB_Range = 0;
            in_cs.YCbCr_Matrix = 1;
            in_cs.YCbCr_xvYCC = 0;
            in_cs.Nominal_Range = 2;
            out_cs.Usage = 0;
            out_cs.RGB_Range = 0;
            out_cs.YCbCr_Matrix = 1;
            out_cs.YCbCr_xvYCC = 0;
            out_cs.Nominal_Range = 1;
            video_context->VideoProcessorSetStreamColorSpace(processor.Get(), 0, &in_cs);
            video_context->VideoProcessorSetOutputColorSpace(processor.Get(), &out_cs);
        }

        D3D11_TEXTURE2D_DESC nv12_desc{};
        nv12_desc.Width = dst_w_;
        nv12_desc.Height = dst_h_;
        nv12_desc.MipLevels = 1;
        nv12_desc.ArraySize = 1;
        nv12_desc.Format = DXGI_FORMAT_NV12;
        nv12_desc.SampleDesc.Count = 1;
        nv12_desc.SampleDesc.Quality = 0;
        nv12_desc.Usage = D3D11_USAGE_DEFAULT;
        nv12_desc.BindFlags = D3D11_BIND_RENDER_TARGET;
        nv12_desc.CPUAccessFlags = 0;
        nv12_desc.MiscFlags = 0;
        D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC ov_desc{};
        ov_desc.ViewDimension = D3D11_VPOV_DIMENSION_TEXTURE2D;
        for (int i = 0; i < 2; i++) {
            hr = device->CreateTexture2D(&nv12_desc, nullptr, &nv12_tex[i]);
            if (FAILED(hr)) {
                error = fmt("CreateTexture2D(NV12) failed: 0x%08x", (unsigned)hr);
                return false;
            }
            if (!nv12_tex[i]) {
                error = "NV12 texture null";
                return false;
            }
            hr = video_device->CreateVideoProcessorOutputView(nv12_tex[i].Get(), enumerator.Get(), &ov_desc,
                                                             &nv12_view[i]);
            if (FAILED(hr)) {
                error = fmt("CreateVideoProcessorOutputView failed: 0x%08x", (unsigned)hr);
                return false;
            }
            if (!nv12_view[i]) {
                error = "output view null";
                return false;
            }
        }
        return true;
    }

    bool input_view_for(const WinFrame *gpu, bool use_shared, ComPtr<ID3D11VideoProcessorInputView> &out,
                        std::string &error) {
        if (use_shared && gpu->shared_handle != 0) {
            for (const auto &entry : input_cache) {
                if (entry.shared_handle == gpu->shared_handle) {
                    out = entry.view;
                    return true;
                }
            }
            ComPtr<ID3D11Texture2D> opened;
            HRESULT hr = device->OpenSharedResource(gpu->shared_handle, IID_PPV_ARGS(&opened));
            if (FAILED(hr)) {
                error = fmt("OpenSharedResource(tile) failed: 0x%08x", (unsigned)hr);
                return false;
            }
            if (!opened) {
                error = "opened tile texture null";
                return false;
            }
            D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC iv_desc{};
            iv_desc.FourCC = 0;
            iv_desc.ViewDimension = D3D11_VPIV_DIMENSION_TEXTURE2D;
            ComPtr<ID3D11VideoProcessorInputView> iv;
            hr = video_device->CreateVideoProcessorInputView(opened.Get(), enumerator.Get(), &iv_desc, &iv);
            if (FAILED(hr)) {
                error = fmt("CreateVideoProcessorInputView failed: 0x%08x", (unsigned)hr);
                return false;
            }
            if (!iv) {
                error = "input view null";
                return false;
            }
            if (input_cache.size() >= 16) input_cache.clear();
            CachedInput entry;
            entry.shared_handle = gpu->shared_handle;
            entry.tex = opened;
            entry.view = iv;
            input_cache.push_back(entry);
            out = iv;
            return true;
        }

        D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC iv_desc{};
        iv_desc.FourCC = 0;
        iv_desc.ViewDimension = D3D11_VPIV_DIMENSION_TEXTURE2D;
        ComPtr<ID3D11VideoProcessorInputView> iv;
        HRESULT hr = video_device->CreateVideoProcessorInputView(gpu->texture.Get(), enumerator.Get(), &iv_desc, &iv);
        if (FAILED(hr)) {
            error = fmt("CreateVideoProcessorInputView failed: 0x%08x", (unsigned)hr);
            return false;
        }
        if (!iv) {
            error = "input view null";
            return false;
        }
        out = iv;
        return true;
    }

    bool convert(const WinFrame *gpu, const RECT &src_rect, bool use_shared, ComPtr<ID3D11Texture2D> &out,
                 std::string &error) {
        ComPtr<ID3D11VideoProcessorInputView> input_view;
        if (!input_view_for(gpu, use_shared, input_view, error)) return false;
        size_t slot = nv12_slot;
        nv12_slot ^= 1;
        D3D11_VIDEO_PROCESSOR_STREAM stream{};
        stream.Enable = TRUE;
        stream.pInputSurface = input_view.Get();
        if (!has_last_src_rect || last_src_rect.left != src_rect.left || last_src_rect.top != src_rect.top ||
            last_src_rect.right != src_rect.right || last_src_rect.bottom != src_rect.bottom) {
            video_context->VideoProcessorSetStreamSourceRect(processor.Get(), 0, TRUE, &src_rect);
            last_src_rect = src_rect;
            has_last_src_rect = true;
        }
        HRESULT hr = video_context->VideoProcessorBlt(processor.Get(), nv12_view[slot].Get(), 0, 1, &stream);
        if (FAILED(hr)) {
            error = fmt("VideoProcessorBlt failed: 0x%08x", (unsigned)hr);
            return false;
        }
        out = nv12_tex[slot];
        return true;
    }

    bool copy_nv12_to_cpu(ID3D11Texture2D *nv12_tex_in, std::vector<uint8_t> &dst, std::string &error) {
        if (!staging_nv12) {
            D3D11_TEXTURE2D_DESC desc{};
            desc.Width = dst_w;
            desc.Height = dst_h;
            desc.MipLevels = 1;
            desc.ArraySize = 1;
            desc.Format = DXGI_FORMAT_NV12;
            desc.SampleDesc.Count = 1;
            desc.SampleDesc.Quality = 0;
            desc.Usage = D3D11_USAGE_STAGING;
            desc.BindFlags = 0;
            desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
            desc.MiscFlags = 0;
            HRESULT hr = device->CreateTexture2D(&desc, nullptr, &staging_nv12);
            if (FAILED(hr) || !staging_nv12) {
                error = fmt("CreateTexture2D(NV12 staging) failed: 0x%08x", (unsigned)hr);
                return false;
            }
        }
        size_t w = dst_w;
        size_t h = dst_h;
        dst.resize(w * h + w * (h / 2), 0);
        context->CopyResource(staging_nv12.Get(), nv12_tex_in);
        D3D11_MAPPED_SUBRESOURCE mapped{};
        HRESULT hr = context->Map(staging_nv12.Get(), 0, D3D11_MAP_READ, 0, &mapped);
        if (FAILED(hr)) {
            error = fmt("Map(NV12 staging) failed: 0x%08x", (unsigned)hr);
            return false;
        }
        const uint8_t *src = static_cast<const uint8_t *>(mapped.pData);
        size_t pitch = mapped.RowPitch;
        size_t rows = h + h / 2;
        for (size_t row = 0; row < rows; row++) {
            if (src && w > 0) std::memcpy(dst.data() + row * w, src + row * pitch, w);
        }
        context->Unmap(staging_nv12.Get(), 0);
        return true;
    }
};

bool make_h264_output_type(uint32_t width, uint32_t height, uint32_t fps, uint32_t bitrate_bps,
                           ComPtr<IMFMediaType> &out, std::string &error) {
    ComPtr<IMFMediaType> mt;
    HRESULT hr = MFCreateMediaType(&mt);
    if (FAILED(hr)) {
        error = fmt("MFCreateMediaType: 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
    if (FAILED(hr)) {
        error = fmt("SetGUID(major): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_H264);
    if (FAILED(hr)) {
        error = fmt("SetGUID(H264): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetUINT32(MF_MT_AVG_BITRATE, bitrate_bps);
    if (FAILED(hr)) {
        error = fmt("SetUINT32(bitrate): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetUINT32(MF_MT_INTERLACE_MODE, (UINT32)MFVideoInterlace_Progressive);
    if (FAILED(hr)) {
        error = fmt("SetUINT32(interlace): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetUINT64(MF_MT_FRAME_SIZE, pack_u64(width, height));
    if (FAILED(hr)) {
        error = fmt("SetUINT64(size): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetUINT64(MF_MT_FRAME_RATE, pack_u64(fps > 0 ? fps : 1, 1));
    if (FAILED(hr)) {
        error = fmt("SetUINT64(fps): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetUINT64(MF_MT_PIXEL_ASPECT_RATIO, pack_u64(1, 1));
    if (FAILED(hr)) {
        error = fmt("SetUINT64(par): 0x%08x", (unsigned)hr);
        return false;
    }
    (void)mt->SetUINT32(MF_MT_MPEG2_PROFILE, (UINT32)eAVEncH264VProfile_High);
    (void)mt->SetUINT32(MF_MT_YUV_MATRIX, (UINT32)MFVideoTransferMatrix_BT709);
    (void)mt->SetUINT32(MF_MT_VIDEO_NOMINAL_RANGE, (UINT32)MFNominalRange_16_235);
    (void)mt->SetUINT32(MF_MT_VIDEO_PRIMARIES, (UINT32)MFVideoPrimaries_BT709);
    (void)mt->SetUINT32(MF_MT_TRANSFER_FUNCTION, (UINT32)MFVideoTransFunc_709);
    out = mt;
    return true;
}

bool make_nv12_input_type(uint32_t width, uint32_t height, uint32_t fps, ComPtr<IMFMediaType> &out,
                          std::string &error) {
    ComPtr<IMFMediaType> mt;
    HRESULT hr = MFCreateMediaType(&mt);
    if (FAILED(hr)) {
        error = fmt("MFCreateMediaType: 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
    if (FAILED(hr)) {
        error = fmt("SetGUID(major): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_NV12);
    if (FAILED(hr)) {
        error = fmt("SetGUID(NV12): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetUINT32(MF_MT_INTERLACE_MODE, (UINT32)MFVideoInterlace_Progressive);
    if (FAILED(hr)) {
        error = fmt("SetUINT32(interlace): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetUINT64(MF_MT_FRAME_SIZE, pack_u64(width, height));
    if (FAILED(hr)) {
        error = fmt("SetUINT64(size): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetUINT64(MF_MT_FRAME_RATE, pack_u64(fps > 0 ? fps : 1, 1));
    if (FAILED(hr)) {
        error = fmt("SetUINT64(fps): 0x%08x", (unsigned)hr);
        return false;
    }
    hr = mt->SetUINT64(MF_MT_PIXEL_ASPECT_RATIO, pack_u64(1, 1));
    if (FAILED(hr)) {
        error = fmt("SetUINT64(par): 0x%08x", (unsigned)hr);
        return false;
    }
    (void)mt->SetUINT32(MF_MT_YUV_MATRIX, (UINT32)MFVideoTransferMatrix_BT709);
    (void)mt->SetUINT32(MF_MT_VIDEO_NOMINAL_RANGE, (UINT32)MFNominalRange_16_235);
    (void)mt->SetUINT32(MF_MT_VIDEO_PRIMARIES, (UINT32)MFVideoPrimaries_BT709);
    (void)mt->SetUINT32(MF_MT_TRANSFER_FUNCTION, (UINT32)MFVideoTransFunc_709);
    out = mt;
    return true;
}

void set_codec_api_pre(ICodecAPI *api, const StEncoderConfig &config, uint32_t bitrate_bps, bool hardware,
                       bool &low_delay_vbr_out) {
    (void)set_bool_value(api, CODECAPI_AV_LOW_LATENCY_MODE, true);
    HRESULT bframes = set_u32_value(api, CODECAPI_AV_ENC_MPV_DEFAULT_B_PICTURE_COUNT, 0);
    HRESULT rc = E_FAIL;
    low_delay_vbr_out = false;
    if (hardware) {
        // Hardware MFTs are faster with peak-constrained LowDelayVBR (6.90 -> 5.75 ms on the
        // reference PC). Adopt it only when the one-frame VBV buffer is accepted too.
        rc = set_u32_value(api, CODECAPI_AV_ENC_COMMON_RATE_CONTROL_MODE,
                           (uint32_t)eAVEncCommonRateControlMode_LowDelayVBR);
        if (SUCCEEDED(rc)) {
            uint32_t fps = config.fps > 0 ? config.fps : 1;
            HRESULT buffer_res =
                set_u32_value(api, CODECAPI_AV_ENC_COMMON_BUFFER_SIZE, one_frame_budget_bytes(bitrate_bps, fps));
            if (SUCCEEDED(buffer_res)) {
                low_delay_vbr_out = true;
            } else {
                log_property_failed_once(g_logged_buffer_size_failed, "AVEncCommonBufferSize", buffer_res);
            }
        } else {
            log_property_failed_once(g_logged_rate_control_failed, "AVEncCommonRateControlMode(LowDelayVBR)", rc);
        }
    }
    if (!low_delay_vbr_out) {
        rc = set_u32_value(api, CODECAPI_AV_ENC_COMMON_RATE_CONTROL_MODE,
                           (uint32_t)eAVEncCommonRateControlMode_CBR);
        if (FAILED(rc)) {
            log_property_failed_once(g_logged_rate_control_failed, "AVEncCommonRateControlMode(CBR)", rc);
            rc = set_u32_value(api, CODECAPI_AV_ENC_COMMON_RATE_CONTROL_MODE,
                               (uint32_t)eAVEncCommonRateControlMode_LowDelayVBR);
            if (FAILED(rc)) {
                log_property_failed_once(g_logged_rate_control_failed, "AVEncCommonRateControlMode(LowDelayVBR)", rc);
            }
        }
    }
    uint32_t fps = config.fps > 0 ? config.fps : 1;
    (void)apply_bitrate_properties(api, bitrate_bps, low_delay_vbr_out, fps);
    uint32_t gop = fps > (0xFFFFFFFFu / 30u) ? 0xFFFFFFFFu : fps * 30u;
    (void)set_u32_value(api, CODECAPI_AV_ENC_MPV_GOP_SIZE, gop);
    bool cabac_off = false;
    if (hardware) {
        HRESULT cabac_res = set_bool_value(api, CODECAPI_AV_ENC_H264_CABAC_ENABLE, false);
        if (SUCCEEDED(cabac_res)) {
            cabac_off = true;
        } else {
            log_property_failed_once(g_logged_cabac_failed, "AVEncH264CABACEnable(off)", cabac_res);
            HRESULT on_res = set_bool_value(api, CODECAPI_AV_ENC_H264_CABAC_ENABLE, true);
            if (FAILED(on_res)) log_property_failed_once(g_logged_cabac_failed, "AVEncH264CABACEnable(on)", on_res);
        }
    } else {
        HRESULT cabac_res = set_bool_value(api, CODECAPI_AV_ENC_H264_CABAC_ENABLE, true);
        if (FAILED(cabac_res)) log_property_failed_once(g_logged_cabac_failed, "AVEncH264CABACEnable(on)", cabac_res);
    }
    // 0 = fastest preset. NVENC's default preset needed ~60% of the engine for four
    // 1200x800 tiles at ~45 fps on real desktop content; the fastest preset roughly halves
    // per-tile encode time (scroll set.encode 16 -> 9 ms p50) at the same bitrate.
    HRESULT qvs = set_u32_value(api, CODECAPI_AV_ENC_COMMON_QUALITY_VS_SPEED, 0);
    if (FAILED(qvs)) log_property_failed_once(g_logged_quality_speed_failed, "AVEncCommonQualityVsSpeed", qvs);
    static const uint64_t PARALLEL_MIN_PIXELS = 500000ull;
    bool parallel_software = static_cast<uint64_t>(config.width) * config.height >= PARALLEL_MIN_PIXELS;
    if (!hardware && !win_encoder_bench_baseline_enabled && parallel_software) {
        SYSTEM_INFO sys_info;
        GetSystemInfo(&sys_info);
        uint32_t workers = sys_info.dwNumberOfProcessors;
        if (workers < 1) workers = 1;
        if (workers > 16) workers = 16;
        HRESULT threads_res = set_u32_value(api, CODECAPI_AV_ENC_NUM_WORKER_THREADS, workers);
        if (FAILED(threads_res)) {
            log_property_failed_once(g_logged_worker_threads_failed, "AVEncNumWorkerThreads", threads_res);
        }
        uint32_t mb_rows = (config.height + 15u) / 16u;
        uint32_t rows_per_slice = 0;
        uint32_t slices = 0;
        HRESULT slice_res = E_FAIL;
        if (mb_rows > 1) {
            uint32_t target = workers < mb_rows ? workers : mb_rows;
            if (target >= 2) {
                rows_per_slice = (mb_rows + target - 1u) / target;
                HRESULT mode_res = set_u32_value(api, CODECAPI_AV_ENC_SLICE_CONTROL_MODE, 2);
                if (FAILED(mode_res)) {
                    log_property_failed_once(g_logged_slice_failed, "AVEncSliceControlMode", mode_res);
                    slice_res = mode_res;
                } else {
                    slice_res = set_u32_value(api, CODECAPI_AV_ENC_SLICE_CONTROL_SIZE, rows_per_slice);
                    if (FAILED(slice_res)) {
                        log_property_failed_once(g_logged_slice_failed, "AVEncSliceControlSize", slice_res);
                        (void)set_u32_value(api, CODECAPI_AV_ENC_SLICE_CONTROL_SIZE, mb_rows);
                    } else {
                        slices = (mb_rows + rows_per_slice - 1u) / rows_per_slice;
                    }
                }
            }
        }
        bool sw_expected = false;
        if (g_logged_sw_codec_api.compare_exchange_strong(sw_expected, true)) {
            win_log("[encoder] software codec api: workers=%u %s, slices=%u x %u rows %s, qualityVsSpeed=0 %s",
                    workers, ok_str(threads_res).c_str(), slices, rows_per_slice, ok_str(slice_res).c_str(),
                    ok_str(qvs).c_str());
        }
    }
    HRESULT low_latency = set_bool_value(api, CODECAPI_AV_LOW_LATENCY_MODE, true);
    bool expected = false;
    if (g_logged_codec_api.compare_exchange_strong(expected, true)) {
        win_log("[encoder] codec api: lowLatency=%s qualityVsSpeed=0 %s cbr=%s bframes=0 %s",
                ok_str(low_latency).c_str(), ok_str(qvs).c_str(), ok_str(rc).c_str(), ok_str(bframes).c_str());
    }
    if (hardware) {
        bool log_expected = false;
        if (g_logged_hw_codec_api.compare_exchange_strong(log_expected, true)) {
            win_log("[encoder] hardware codec api: rateControl=%s cabac=%s", low_delay_vbr_out ? "LowDelayVBR" : "fallback",
                    cabac_off ? "off" : "on");
        }
    }
}

void set_codec_api_post(ICodecAPI *api, const StEncoderConfig &config, uint32_t bitrate_bps, bool low_delay_vbr) {
    (void)set_bool_value(api, CODECAPI_AV_LOW_LATENCY_MODE, true);
    (void)set_u32_value(api, CODECAPI_AV_ENC_MPV_DEFAULT_B_PICTURE_COUNT, 0);
    uint32_t fps = config.fps > 0 ? config.fps : 1;
    (void)apply_bitrate_properties(api, bitrate_bps, low_delay_vbr, fps);
    if (config.max_qp != 0) {
        HRESULT qp_res = set_u32_value(api, CODECAPI_AV_ENC_VIDEO_MAX_QP, config.max_qp);
        if (FAILED(qp_res)) {
            log_property_failed_once(g_logged_max_qp_unsupported, "CODECAPI_AVEncVideoMaxQP", qp_res);
        }
    }
}

bool make_memory_buffer(const uint8_t *bytes, size_t len, ComPtr<IMFMediaBuffer> &out, std::string &error) {
    if (len > 0xFFFFFFFFull) {
        error = "NV12 buffer is too large";
        return false;
    }
    ComPtr<IMFMediaBuffer> buf;
    HRESULT hr = MFCreateMemoryBuffer((DWORD)len, &buf);
    if (FAILED(hr)) {
        error = fmt("MFCreateMemoryBuffer failed: 0x%08x", (unsigned)hr);
        return false;
    }
    uint8_t *ptr = nullptr;
    hr = buf->Lock(&ptr, nullptr, nullptr);
    if (FAILED(hr)) {
        error = fmt("IMFMediaBuffer::Lock failed: 0x%08x", (unsigned)hr);
        return false;
    }
    if (len > 0 && !ptr) {
        (void)buf->Unlock();
        error = "IMFMediaBuffer::Lock returned null buffer";
        return false;
    }
    if (len > 0) std::memcpy(ptr, bytes, len);
    hr = buf->Unlock();
    if (FAILED(hr)) {
        error = fmt("IMFMediaBuffer::Unlock failed: 0x%08x", (unsigned)hr);
        return false;
    }
    hr = buf->SetCurrentLength((DWORD)len);
    if (FAILED(hr)) {
        error = fmt("SetCurrentLength failed: 0x%08x", (unsigned)hr);
        return false;
    }
    out = buf;
    return true;
}

bool read_activate_name(IMFActivate *act, std::string &out) {
    UINT32 len = 0;
    if (FAILED(act->GetStringLength(MFT_FRIENDLY_NAME_Attribute, &len))) return false;
    std::vector<wchar_t> buf((size_t)len + 1, 0);
    if (FAILED(act->GetString(MFT_FRIENDLY_NAME_Attribute, buf.data(), (UINT32)buf.size(), nullptr))) return false;
    size_t end = 0;
    while (end < buf.size() && buf[end] != 0) end++;
    if (end == 0) {
        out.clear();
        return true;
    }
    int needed = WideCharToMultiByte(CP_UTF8, 0, buf.data(), (int)end, nullptr, 0, nullptr, nullptr);
    if (needed <= 0) {
        out.clear();
        return true;
    }
    out.resize((size_t)needed);
    WideCharToMultiByte(CP_UTF8, 0, buf.data(), (int)end, &out[0], needed, nullptr, nullptr);
    return true;
}

bool create_private_encoder_device(ID3D11Device *parent, ComPtr<ID3D11Device> &device,
                                   ComPtr<ID3D11DeviceContext> &context) {
    ComPtr<IDXGIDevice> dxgi_device;
    if (FAILED(parent->QueryInterface(IID_PPV_ARGS(&dxgi_device)))) return false;
    ComPtr<IDXGIAdapter> adapter;
    if (FAILED(dxgi_device->GetAdapter(&adapter))) return false;
    ComPtr<IDXGIAdapter1> adapter1;
    if (FAILED(adapter.As(&adapter1))) return false;
    static const D3D_FEATURE_LEVEL levels[2] = {D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0};
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT;
    HRESULT hr = D3D11CreateDevice(adapter1.Get(), D3D_DRIVER_TYPE_UNKNOWN, nullptr, flags, levels, 2,
                                   D3D11_SDK_VERSION, device.GetAddressOf(), nullptr, context.GetAddressOf());
    if (FAILED(hr)) return false;
    if (!device || !context) return false;
    ComPtr<ID3D11Multithread> multithread;
    if (SUCCEEDED(device.As(&multithread))) multithread->SetMultithreadProtected(TRUE);
    win_apply_gpu_scheduling(device.Get());
    return true;
}

}  // namespace

class MfH264Encoder : public H264Encoder {
public:
    StEncoderConfig config{};
    std::string backend_label;
    ComPtr<IMFTransform> transform;
    ComPtr<ICodecAPI> codec_api;
    ComPtr<IMFMediaEventGenerator> event_gen;
    bool is_async = false;
    bool uses_d3d_manager = false;
    ComPtr<ID3D11Device> private_device;
    ComPtr<ID3D11DeviceContext> private_context;
    ComPtr<IMFDXGIDeviceManager> dxgi_manager;
    DWORD input_stream_id = 0;
    DWORD output_stream_id = 0;
    bool provides_samples = false;
    DWORD output_buf_size = 0;
    uint32_t normal_bitrate = 0;
    uint32_t high_bitrate = 0;
    bool bitrate_raised = false;
    bool low_delay_vbr = false;
    AnnexBNormalizer normalizer;
    std::vector<uint8_t> normalize_scratch;
    std::vector<uint8_t> cropped_scratch;
    std::vector<uint8_t> resized_scratch;
    std::vector<uint8_t> nv12_scratch;
    std::unique_ptr<GpuNv12Converter> gpu_converter;
    size_t pending_need_input = 0;

    ~MfH264Encoder() override {
        if (transform) (void)transform->ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0);
        gpu_converter.reset();
        transform.Reset();
        codec_api.Reset();
        event_gen.Reset();
        dxgi_manager.Reset();
        private_device.Reset();
        private_context.Reset();
    }

    bool build_input_sample(const EncodeRequest &req, ComPtr<IMFSample> &sample, std::string &error,
                            uint64_t &convert_us, uint64_t &copy_us) {
        sample.Reset();
        HRESULT hr = MFCreateSample(&sample);
        if (FAILED(hr)) {
            error = fmt("MFCreateSample failed: 0x%08x", (unsigned)hr);
            return false;
        }
        LONGLONG duration_100ns = 10000000ll / (LONGLONG)(config.fps > 0 ? config.fps : 1);
        hr = sample->SetSampleTime((LONGLONG)req.pts_us * 10);
        if (FAILED(hr)) {
            error = fmt("SetSampleTime failed: 0x%08x", (unsigned)hr);
            return false;
        }
        hr = sample->SetSampleDuration(duration_100ns);
        if (FAILED(hr)) {
            error = fmt("SetSampleDuration failed: 0x%08x", (unsigned)hr);
            return false;
        }

        const WinFrame *frame = req.frame;
        if (frame->texture.Get() != nullptr) {
            return attach_gpu_frame(req, sample, error, convert_us, copy_us);
        }

        size_t fw = frame->width;
        size_t fh = frame->height;
        size_t stride = fw * 4;
        size_t out_w = config.width;
        size_t out_h = config.height;
        const uint8_t *pixels = frame->pixels.data();
        if (frame->pixels.size() < fw * fh * 4) {
            error = "CPU frame buffer is smaller than its dimensions";
            return false;
        }
        std::vector<uint8_t> &cropped = cropped_scratch;
        std::vector<uint8_t> &resized = resized_scratch;
        cropped.clear();
        resized.clear();
        uint64_t convert_start = st_now_us();
        if (req.has_crop) {
            if (req.crop_w == config.width && req.crop_h == config.height) {
                win_bgra_region_to_nv12(pixels, stride, req.crop_x, req.crop_y, req.crop_w, req.crop_h, nv12_scratch);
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
                win_bgra_to_nv12(resized.data(), out_w * 4, config.width, config.height, nv12_scratch);
            }
        } else if (fw == out_w && fh == out_h) {
            win_bgra_to_nv12(pixels, stride, config.width, config.height, nv12_scratch);
        } else {
            win_resize_bgra(pixels, stride, frame->width, frame->height, config.width, config.height, resized);
            win_bgra_to_nv12(resized.data(), out_w * 4, config.width, config.height, nv12_scratch);
        }
        convert_us += st_now_us() - convert_start;
        uint64_t copy_start = st_now_us();
        ComPtr<IMFMediaBuffer> mf_buf;
        if (!make_memory_buffer(nv12_scratch.data(), nv12_scratch.size(), mf_buf, error)) return false;
        hr = sample->AddBuffer(mf_buf.Get());
        if (FAILED(hr)) {
            error = fmt("AddBuffer(NV12) failed: 0x%08x", (unsigned)hr);
            return false;
        }
        copy_us += st_now_us() - copy_start;
        return true;
    }

    bool attach_gpu_frame(const EncodeRequest &req, ComPtr<IMFSample> &sample, std::string &error,
                          uint64_t &convert_us, uint64_t &copy_us) {
        const WinFrame *gpu = req.frame;
        bool use_shared = private_device.Get() != nullptr && gpu->shared_handle != 0;
        bool need_new = !gpu_converter || gpu_converter->src_w != gpu->width || gpu_converter->src_h != gpu->height ||
                        gpu_converter->dst_w != config.width || gpu_converter->dst_h != config.height;
        if (need_new) {
            ID3D11Device *dev = nullptr;
            ID3D11DeviceContext *ctx = nullptr;
            if (private_device && use_shared) {
                dev = private_device.Get();
                ctx = private_context.Get();
            } else {
                dev = gpu->device.Get();
                ctx = gpu->context.Get();
            }
            if (!dev || !ctx) {
                error = "GPU frame has no D3D11 device";
                return false;
            }
            auto conv = std::make_unique<GpuNv12Converter>();
            if (!conv->init(dev, ctx, gpu->width, gpu->height, config.width, config.height, error)) return false;
            gpu_converter = std::move(conv);
        }

        RECT src_rect{};
        if (req.has_crop) {
            src_rect.left = (LONG)req.crop_x;
            src_rect.top = (LONG)req.crop_y;
            src_rect.right = (LONG)(req.crop_x + req.crop_w);
            src_rect.bottom = (LONG)(req.crop_y + req.crop_h);
        } else {
            src_rect.left = 0;
            src_rect.top = 0;
            src_rect.right = (LONG)gpu->width;
            src_rect.bottom = (LONG)gpu->height;
        }

        ComPtr<ID3D11Texture2D> nv12_tex;
        uint64_t convert_start = st_now_us();
        if (!gpu_converter->convert(gpu, src_rect, use_shared, nv12_tex, error)) return false;
        convert_us += st_now_us() - convert_start;

        if (uses_d3d_manager) {
            ComPtr<IDXGISurface> surface;
            HRESULT hr = nv12_tex.As(&surface);
            if (FAILED(hr)) {
                error = fmt("QI IDXGISurface failed: 0x%08x", (unsigned)hr);
                return false;
            }
            uint64_t copy_start = st_now_us();
            ComPtr<IMFMediaBuffer> buf;
            hr = MFCreateDXGISurfaceBuffer(__uuidof(ID3D11Texture2D), surface.Get(), 0, FALSE, &buf);
            copy_us += st_now_us() - copy_start;
            if (FAILED(hr)) {
                error = fmt("MFCreateDXGISurfaceBuffer failed: 0x%08x", (unsigned)hr);
                return false;
            }
            hr = sample->AddBuffer(buf.Get());
            if (FAILED(hr)) {
                error = fmt("AddBuffer(DXGI) failed: 0x%08x", (unsigned)hr);
                return false;
            }
        } else {
            uint64_t copy_start = st_now_us();
            if (!gpu_converter->copy_nv12_to_cpu(nv12_tex.Get(), nv12_scratch, error)) return false;
            ComPtr<IMFMediaBuffer> buf;
            if (!make_memory_buffer(nv12_scratch.data(), nv12_scratch.size(), buf, error)) return false;
            copy_us += st_now_us() - copy_start;
            HRESULT hr = sample->AddBuffer(buf.Get());
            if (FAILED(hr)) {
                error = fmt("AddBuffer(NV12 CPU) failed: 0x%08x", (unsigned)hr);
                return false;
            }
        }
        return true;
    }

    bool pull_one_output(uint64_t fallback_pts, bool &has_sample, EncodedSample &out_sample_encoded,
                         std::string &error, uint64_t &process_output_us, uint64_t &copy_us) {
        has_sample = false;
        for (;;) {
            ComPtr<IMFSample> caller_sample;
            if (!provides_samples) {
                HRESULT hr = MFCreateSample(&caller_sample);
                if (FAILED(hr)) {
                    error = fmt("MFCreateSample(out) failed: 0x%08x", (unsigned)hr);
                    return false;
                }
                ComPtr<IMFMediaBuffer> b;
                hr = MFCreateMemoryBuffer(output_buf_size, &b);
                if (FAILED(hr)) {
                    error = fmt("MFCreateMemoryBuffer(out) failed: 0x%08x", (unsigned)hr);
                    return false;
                }
                hr = caller_sample->AddBuffer(b.Get());
                if (FAILED(hr)) {
                    error = fmt("AddBuffer(out) failed: 0x%08x", (unsigned)hr);
                    return false;
                }
            }
            MFT_OUTPUT_DATA_BUFFER out_buf{};
            out_buf.dwStreamID = output_stream_id;
            out_buf.dwStatus = 0;
            IMFSample *provided = caller_sample.Detach();
            out_buf.pSample = provided;
            out_buf.pEvents = nullptr;
            DWORD status = 0;
            uint64_t process_start = st_now_us();
            HRESULT hr = transform->ProcessOutput(0, 1, &out_buf, &status);
            process_output_us += st_now_us() - process_start;
            ComPtr<IMFSample> taken;
            if (out_buf.pSample) {
                taken.Attach(out_buf.pSample);
            } else if (provided) {
                taken.Attach(provided);
            }
            ComPtr<IMFCollection> taken_events;
            if (out_buf.pEvents) taken_events.Attach(out_buf.pEvents);

            if (SUCCEEDED(hr)) {
                if (!taken) {
                    has_sample = false;
                    return true;
                }
                ComPtr<IMFMediaBuffer> out_buffer;
                HRESULT buffer_hr = taken->ConvertToContiguousBuffer(&out_buffer);
                if (FAILED(buffer_hr) || !out_buffer) {
                    error = fmt("ConvertToContiguousBuffer failed: 0x%08x", (unsigned)buffer_hr);
                    return false;
                }
                uint8_t *locked = nullptr;
                DWORD locked_len = 0;
                uint64_t extract_start = st_now_us();
                buffer_hr = out_buffer->Lock(&locked, nullptr, &locked_len);
                copy_us += st_now_us() - extract_start;
                if (FAILED(buffer_hr)) {
                    error = fmt("Lock(out) failed: 0x%08x", (unsigned)buffer_hr);
                    return false;
                }
                if (locked_len > 0 && !locked) {
                    (void)out_buffer->Unlock();
                    error = "Lock(out) returned null buffer";
                    return false;
                }
                UINT32 clean_val = 0;
                if (FAILED(taken->GetUINT32(MFSampleExtension_CleanPoint, &clean_val))) clean_val = 0;
                bool clean_point = clean_val != 0;
                LONGLONG sample_time = 0;
                uint64_t sample_pts = fallback_pts;
                if (SUCCEEDED(taken->GetSampleTime(&sample_time)) && sample_time >= 0) {
                    sample_pts = (uint64_t)(sample_time / 10);
                }
                const uint8_t *normalized_data = nullptr;
                size_t normalized_len = 0;
                bool keyframe = false;
                bool normalized = false;
                uint64_t copy_start = st_now_us();
                StHandle event_bytes = 0;
                if (locked_len > 0) {
                    normalized = normalizer.normalize(locked, locked_len, clean_point, normalized_data, normalized_len,
                                                      keyframe, normalize_scratch);
                    if (normalized) event_bytes = st_bytes_new(normalized_data, normalized_len);
                }
                copy_us += st_now_us() - copy_start;
                (void)out_buffer->Unlock();
                if (normalized) {
                    if (!event_bytes) {
                        error = "st_bytes_new failed";
                        return false;
                    }
                    out_sample_encoded.bytes = event_bytes;
                    out_sample_encoded.keyframe = keyframe;
                    out_sample_encoded.pts_us = sample_pts;
                    has_sample = true;
                }
                return true;
            }
            if (hr == MF_E_TRANSFORM_NEED_MORE_INPUT) {
                has_sample = false;
                return true;
            }
            if (hr == MF_E_TRANSFORM_STREAM_CHANGE) {
                ComPtr<IMFMediaType> new_type;
                HRESULT type_hr = transform->GetOutputAvailableType(output_stream_id, 0, &new_type);
                if (SUCCEEDED(type_hr) && new_type) {
                    (void)transform->SetOutputType(output_stream_id, new_type.Get(), 0);
                    UINT32 len = 0;
                    if (SUCCEEDED(new_type->GetBlobSize(MF_MT_MPEG_SEQUENCE_HEADER, &len)) && len > 0 && len < 4096) {
                        std::vector<uint8_t> blob(len);
                        if (SUCCEEDED(new_type->GetBlob(MF_MT_MPEG_SEQUENCE_HEADER, blob.data(), len, nullptr))) {
                            normalizer.seed_parameter_sets(blob.data(), blob.size());
                        }
                    }
                }
                continue;
            }
            error = fmt("ProcessOutput failed: 0x%08x", (unsigned)hr);
            return false;
        }
    }

    void apply_per_frame_codec_api(bool force_keyframe, bool high_quality) {
        if (!codec_api) return;
        uint32_t fps = config.fps > 0 ? config.fps : 1;
        if (bitrate_raised && !high_quality) {
            (void)apply_bitrate_properties(codec_api.Get(), normal_bitrate, low_delay_vbr, fps);
            bitrate_raised = false;
        }
        if (high_quality && !bitrate_raised) {
            (void)apply_bitrate_properties(codec_api.Get(), high_bitrate, low_delay_vbr, fps);
            bitrate_raised = true;
        }
        if (force_keyframe) {
            (void)set_u32_value(codec_api.Get(), CODECAPI_AV_ENC_VIDEO_FORCE_KEY_FRAME, 1u);
        }
    }

    bool encode(const EncodeRequest &request, EncodeOutcome &outcome, std::string &error) override {
        outcome = {};
        uint64_t total_start = st_now_us();
        uint64_t vp_start = total_start;
        uint64_t copy_us = 0;
        ComPtr<IMFSample> sample;
        if (!build_input_sample(request, sample, error, outcome.convert_us, copy_us)) return false;
        apply_per_frame_codec_api(request.force_keyframe, request.high_quality);
        outcome.scale_us = st_now_us() - vp_start;
        outcome.copy_us = copy_us;

        if (is_async) {
            if (!event_gen) {
                error = "missing event generator";
                return false;
            }
            while (pending_need_input == 0) {
                ComPtr<IMFMediaEvent> ev;
                HRESULT hr = event_gen->GetEvent(0, &ev);
                if (FAILED(hr)) {
                    error = fmt("async MFT GetEvent failed: 0x%08x", (unsigned)hr);
                    return false;
                }
                MediaEventType et = MEUnknown;
                hr = ev->GetType(&et);
                if (FAILED(hr)) {
                    error = fmt("IMFMediaEvent::GetType failed: 0x%08x", (unsigned)hr);
                    return false;
                }
                if (et == METransformNeedInput) {
                    pending_need_input++;
                } else if (et == METransformHaveOutput) {
                    bool has = false;
                    EncodedSample ignored;
                    if (!pull_one_output(request.pts_us, has, ignored, error, outcome.process_output_us, copy_us)) {
                        return false;
                    }
                }
            }
            pending_need_input--;
            uint64_t input_start = st_now_us();
            HRESULT hr = transform->ProcessInput(input_stream_id, sample.Get(), 0);
            outcome.process_input_us += st_now_us() - input_start;
            if (FAILED(hr)) {
                error = fmt("async ProcessInput failed: 0x%08x", (unsigned)hr);
                return false;
            }
            for (int i = 0; i < 8; i++) {
                ComPtr<IMFMediaEvent> ev;
                hr = event_gen->GetEvent(0, &ev);
                if (FAILED(hr)) {
                    error = fmt("async MFT GetEvent(out) failed: 0x%08x", (unsigned)hr);
                    return false;
                }
                MediaEventType et = MEUnknown;
                hr = ev->GetType(&et);
                if (FAILED(hr)) {
                    error = fmt("IMFMediaEvent::GetType failed: 0x%08x", (unsigned)hr);
                    return false;
                }
                if (et == METransformNeedInput) {
                    pending_need_input++;
                } else if (et == METransformHaveOutput) {
                    bool has = false;
                    EncodedSample out;
                    if (!pull_one_output(request.pts_us, has, out, error, outcome.process_output_us, copy_us)) {
                        return false;
                    }
                    if (has) {
                        outcome.has_sample = true;
                        outcome.sample = std::move(out);
                        outcome.copy_us = copy_us;
                        outcome.total_us = st_now_us() - total_start;
                        return true;
                    }
                }
            }
            outcome.copy_us = copy_us;
            outcome.total_us = st_now_us() - total_start;
            return true;
        }

        uint64_t input_start = st_now_us();
        HRESULT hr = transform->ProcessInput(input_stream_id, sample.Get(), 0);
        outcome.process_input_us += st_now_us() - input_start;
        if (FAILED(hr)) {
            error = fmt("ProcessInput failed: 0x%08x", (unsigned)hr);
            return false;
        }
        bool have_latest = false;
        EncodedSample latest;
        for (;;) {
            bool has = false;
            EncodedSample out;
            if (!pull_one_output(request.pts_us, has, out, error, outcome.process_output_us, copy_us)) return false;
            if (!has) break;
            latest = std::move(out);
            have_latest = true;
        }
        if (have_latest) {
            outcome.has_sample = true;
            outcome.sample = std::move(latest);
        }
        outcome.copy_us = copy_us;
        outcome.total_us = st_now_us() - total_start;
        return true;
    }

    void set_bitrate(uint32_t bitrate, uint32_t high) override {
        uint32_t normal = bitrate < 100000 ? 100000 : bitrate;
        uint32_t high_normalized = high < normal ? normal : high;
        normal_bitrate = normal;
        high_bitrate = high_normalized;
        if (codec_api) {
            uint32_t target = bitrate_raised ? high_bitrate : normal_bitrate;
            uint32_t fps = config.fps > 0 ? config.fps : 1;
            (void)apply_bitrate_properties(codec_api.Get(), target, low_delay_vbr, fps);
        }
    }

    const char *backend_name() const override { return backend_label.c_str(); }
};

namespace {

MfH264Encoder *init_mf_transform(ComPtr<IMFTransform> transform, const std::string &backend_label,
                                 const StEncoderConfig &config, ID3D11Device *d3d_device, bool hardware,
                                 std::string &error) {
    bool is_async = false;
    bool d3d11_aware = false;
    ComPtr<IMFAttributes> attrs;
    if (SUCCEEDED(transform->GetAttributes(&attrs)) && attrs) {
        UINT32 value = 0;
        if (SUCCEEDED(attrs->GetUINT32(MF_TRANSFORM_ASYNC, &value)) && value != 0) {
            HRESULT hr = attrs->SetUINT32(MF_TRANSFORM_ASYNC_UNLOCK, 1);
            if (FAILED(hr)) {
                error = fmt("MF_TRANSFORM_ASYNC_UNLOCK failed: 0x%08x", (unsigned)hr);
                return nullptr;
            }
            is_async = true;
        }
        value = 0;
        if (SUCCEEDED(attrs->GetUINT32(MF_SA_D3D11_AWARE, &value)) && value != 0) d3d11_aware = true;
    }

    bool uses_d3d_manager = false;
    ComPtr<IMFDXGIDeviceManager> dxgi_manager;
    ComPtr<ID3D11Device> private_device;
    ComPtr<ID3D11DeviceContext> private_context;
    if (d3d11_aware && d3d_device) {
        ComPtr<ID3D11Device> enc_dev;
        ComPtr<ID3D11DeviceContext> enc_ctx;
        // Give each encoder its own D3D11 device + context on the same adapter so parallel
        // tile encoders do not serialize on a single ID3D11Multithread / DXGIDeviceManager lock.
        if (create_private_encoder_device(d3d_device, enc_dev, enc_ctx)) {
            private_device = enc_dev;
            private_context = enc_ctx;
        } else {
            enc_dev = d3d_device;
        }
        (void)enc_ctx;
        UINT reset_token = 0;
        ComPtr<IMFDXGIDeviceManager> mgr;
        HRESULT hr = MFCreateDXGIDeviceManager(&reset_token, &mgr);
        if (SUCCEEDED(hr) && mgr) {
            hr = mgr->ResetDevice(enc_dev.Get(), reset_token);
            if (SUCCEEDED(hr)) hr = transform->ProcessMessage(MFT_MESSAGE_SET_D3D_MANAGER, (ULONG_PTR)mgr.Get());
            if (SUCCEEDED(hr)) {
                uses_d3d_manager = true;
                dxgi_manager = mgr;
            }
        }
        if (!uses_d3d_manager) {
            private_device.Reset();
            private_context.Reset();
        }
    }

    DWORD in_ids[1] = {0};
    DWORD out_ids[1] = {0};
    DWORD input_stream_id = 0;
    DWORD output_stream_id = 0;
    if (SUCCEEDED(transform->GetStreamIDs(1, in_ids, 1, out_ids))) {
        input_stream_id = in_ids[0];
        output_stream_id = out_ids[0];
    }

    uint32_t normal_bitrate = config.bitrate < 100000 ? 100000 : config.bitrate;
    uint32_t high_bitrate = config.high_bitrate < normal_bitrate ? normal_bitrate : config.high_bitrate;

    bool low_delay_vbr = false;
    ComPtr<ICodecAPI> codec_api;
    (void)transform.As(&codec_api);
    if (codec_api) set_codec_api_pre(codec_api.Get(), config, normal_bitrate, hardware, low_delay_vbr);

    // Output type: H.264 High profile.
    ComPtr<IMFMediaType> out_type;
    if (!make_h264_output_type(config.width, config.height, config.fps, normal_bitrate, out_type, error))
        return nullptr;
    HRESULT hr = transform->SetOutputType(output_stream_id, out_type.Get(), 0);
    if (FAILED(hr)) {
        error = fmt("SetOutputType(H264) failed: 0x%08x", (unsigned)hr);
        return nullptr;
    }

    // Input type: NV12.
    ComPtr<IMFMediaType> in_type;
    if (!make_nv12_input_type(config.width, config.height, config.fps, in_type, error)) return nullptr;
    hr = transform->SetInputType(input_stream_id, in_type.Get(), 0);
    if (FAILED(hr)) {
        error = fmt("SetInputType(NV12) failed: 0x%08x", (unsigned)hr);
        return nullptr;
    }

    if (codec_api) set_codec_api_post(codec_api.Get(), config, normal_bitrate, low_delay_vbr);

    AnnexBNormalizer normalizer;
    ComPtr<IMFMediaType> actual_out;
    if (SUCCEEDED(transform->GetOutputCurrentType(output_stream_id, &actual_out)) && actual_out) {
        UINT32 len = 0;
        if (SUCCEEDED(actual_out->GetBlobSize(MF_MT_MPEG_SEQUENCE_HEADER, &len)) && len > 0 && len < 4096) {
            std::vector<uint8_t> blob(len);
            if (SUCCEEDED(actual_out->GetBlob(MF_MT_MPEG_SEQUENCE_HEADER, blob.data(), len, nullptr))) {
                normalizer.seed_parameter_sets(blob.data(), blob.size());
            }
        }
    }

    MFT_OUTPUT_STREAM_INFO out_info{};
    hr = transform->GetOutputStreamInfo(output_stream_id, &out_info);
    if (FAILED(hr)) {
        error = fmt("GetOutputStreamInfo failed: 0x%08x", (unsigned)hr);
        return nullptr;
    }
    bool provides_samples =
        (out_info.dwFlags & (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES)) != 0;
    DWORD output_buf_size = out_info.cbSize > 1024 * 1024 ? out_info.cbSize : 1024 * 1024;

    ComPtr<IMFMediaEventGenerator> event_gen;
    if (is_async) {
        hr = transform.As(&event_gen);
        if (FAILED(hr) || !event_gen) {
            error = fmt("async MFT missing IMFMediaEventGenerator: 0x%08x", (unsigned)hr);
            return nullptr;
        }
    }

    (void)transform->ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0);
    (void)transform->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);

    std::unique_ptr<MfH264Encoder> enc(new (std::nothrow) MfH264Encoder());
    if (!enc) {
        error = "out of memory";
        return nullptr;
    }
    enc->config = config;
    enc->backend_label = backend_label;
    enc->transform = transform;
    enc->codec_api = codec_api;
    enc->event_gen = event_gen;
    enc->is_async = is_async;
    enc->uses_d3d_manager = uses_d3d_manager;
    enc->private_device = private_device;
    enc->private_context = private_context;
    enc->dxgi_manager = dxgi_manager;
    enc->input_stream_id = input_stream_id;
    enc->output_stream_id = output_stream_id;
    enc->provides_samples = provides_samples;
    enc->output_buf_size = output_buf_size;
    enc->normal_bitrate = normal_bitrate;
    enc->high_bitrate = high_bitrate;
    enc->bitrate_raised = false;
    enc->low_delay_vbr = low_delay_vbr;
    enc->normalizer = std::move(normalizer);
    enc->pending_need_input = 0;
    return enc.release();
}

MfH264Encoder *try_hardware_mft(const StEncoderConfig &config, ID3D11Device *d3d_device, std::string &error) {
    MFT_REGISTER_TYPE_INFO in_type{MFMediaType_Video, MFVideoFormat_NV12};
    MFT_REGISTER_TYPE_INFO out_type{MFMediaType_Video, MFVideoFormat_H264};
    IMFActivate **activates = nullptr;
    UINT32 count = 0;
    HRESULT hr = MFTEnumEx(MFT_CATEGORY_VIDEO_ENCODER, MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_SORTANDFILTER, &in_type,
                           &out_type, &activates, &count);
    if (FAILED(hr)) {
        error = fmt("MFTEnumEx failed: 0x%08x", (unsigned)hr);
        return nullptr;
    }
    if (count == 0 || !activates) {
        if (activates) CoTaskMemFree(activates);
        error = "no hardware H.264 MFT found";
        return nullptr;
    }

    std::string last_err = "no hardware H.264 MFT could be initialized";
    MfH264Encoder *created = nullptr;
    for (UINT32 i = 0; i < count; i++) {
        IMFActivate *act = activates[i];
        if (!act) continue;
        std::string friendly;
        if (!read_activate_name(act, friendly)) friendly = "Hardware H.264 MFT";
        ComPtr<IMFTransform> transform;
        hr = act->ActivateObject(IID_PPV_ARGS(&transform));
        if (SUCCEEDED(hr) && transform) {
            std::string init_error;
            MfH264Encoder *enc = init_mf_transform(transform, friendly, config, d3d_device, true, init_error);
            if (enc) {
                created = enc;
                break;
            }
            last_err = init_error;
        } else {
            last_err = fmt("ActivateObject failed: 0x%08x", (unsigned)hr);
        }
    }
    for (UINT32 i = 0; i < count; i++) {
        if (activates[i]) activates[i]->Release();
    }
    CoTaskMemFree(activates);
    if (!created) error = last_err;
    return created;
}

MfH264Encoder *try_software_mft(const StEncoderConfig &config, std::string &error) {
    ComPtr<IMFTransform> transform;
    HRESULT hr = CoCreateInstance(CLSID_MSH264EncoderMFT, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&transform));
    if (FAILED(hr) || !transform) {
        error = fmt("CoCreateInstance(CLSID_MSH264EncoderMFT) failed: 0x%08x", (unsigned)hr);
        return nullptr;
    }
    return init_mf_transform(transform, "CMSH264EncoderMFT", config, nullptr, false, error);
}

}  // namespace

void encoder_thread_com_cleanup() {
    while (tls_com_refs > 0) {
        CoUninitialize();
        tls_com_refs--;
    }
}

H264Encoder *create_mf_encoder(const StEncoderConfig &config, bool hardware, ID3D11Device *d3d_device,
                               std::string &error) {
    if (!ensure_mf_started(error)) return nullptr;
    if (hardware) {
        if (config.software == 1) {
            error = "software encoder forced";
            return nullptr;
        }
        std::string hw_error;
        MfH264Encoder *enc = try_hardware_mft(config, d3d_device, hw_error);
        if (!enc) {
            error = hw_error;
            return nullptr;
        }
        win_log("[encoder] using hardware Media Foundation H.264 MFT: %s (%ux%u@%ufps, %.1f Mbps, d3d=%d)",
                enc->backend_label.c_str(), config.width, config.height, config.fps,
                (double)config.bitrate / 1000000.0, enc->uses_d3d_manager ? 1 : 0);
        return enc;
    }

    std::string sw_error;
    MfH264Encoder *enc = try_software_mft(config, sw_error);
    if (!enc) {
        error = sw_error;
        return nullptr;
    }
    win_log("[encoder] using software Media Foundation H.264 MFT: %s (%ux%u@%ufps, %.1f Mbps)",
            enc->backend_label.c_str(), config.width, config.height, config.fps,
            (double)config.bitrate / 1000000.0);
    return enc;
}
