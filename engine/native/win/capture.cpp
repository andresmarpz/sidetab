// DXGI Desktop Duplication capture with cursor compositing and lossless stills.
#include "win.h"
#include "win_internal.h"
#include "color.h"
#include "capture_compose.h"
#include "cursor.h"
#include "stale_rects.h"

#include <d3dcompiler.h>
#include <dxgi1_2.h>
#include <dxgi1_5.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstring>
#include <cwchar>
#include <exception>
#include <memory>
#include <mutex>
#include <new>
#include <string>
#include <thread>
#include <vector>

namespace {

constexpr UINT ACQUIRE_TIMEOUT_MS = 20;
constexpr UINT STILL_ACQUIRE_TIMEOUT_MS = 4;
constexpr uint64_t STILL_ACTIVE_US = 1000000;

static int32_t sat_i32(int64_t value) {
    if (value > INT32_MAX) return INT32_MAX;
    if (value < INT32_MIN) return INT32_MIN;
    return static_cast<int32_t>(value);
}

static int32_t clamp_i32(double value) {
    if (value >= static_cast<double>(INT32_MAX)) return INT32_MAX;
    if (value <= static_cast<double>(INT32_MIN)) return INT32_MIN;
    return static_cast<int32_t>(value);
}

static bool dirty_clip(const StaleRect &rect, uint32_t max_w, uint32_t max_h, StaleRect &out) {
    int64_t x0 = rect.x > 0 ? rect.x : 0;
    int64_t y0 = rect.y > 0 ? rect.y : 0;
    int64_t x1 = static_cast<int64_t>(rect.x) + rect.width;
    int64_t y1 = static_cast<int64_t>(rect.y) + rect.height;
    if (x1 > static_cast<int64_t>(max_w)) x1 = static_cast<int64_t>(max_w);
    if (y1 > static_cast<int64_t>(max_h)) y1 = static_cast<int64_t>(max_h);
    if (x1 > x0 && y1 > y0) {
        out.x = sat_i32(x0);
        out.y = sat_i32(y0);
        out.width = sat_i32(x1 - x0);
        out.height = sat_i32(y1 - y0);
        return true;
    }
    return false;
}

static StaleRect dirty_from_rect(const RECT &r) {
    StaleRect out;
    out.x = sat_i32(r.left);
    out.y = sat_i32(r.top);
    out.width = sat_i32(static_cast<int64_t>(r.right) - r.left);
    out.height = sat_i32(static_cast<int64_t>(r.bottom) - r.top);
    return out;
}

static bool dirty_scale(const StaleRect &r, uint32_t src_w, uint32_t src_h, uint32_t dst_w,
                        uint32_t dst_h, StaleRect &out) {
    if (src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0 || r.width <= 0 || r.height <= 0) {
        return false;
    }
    if (src_w == dst_w && src_h == dst_h) return dirty_clip(r, dst_w, dst_h, out);
    double sx = static_cast<double>(dst_w) / static_cast<double>(src_w);
    double sy = static_cast<double>(dst_h) / static_cast<double>(src_h);
    int32_t x0 = clamp_i32(std::floor(static_cast<double>(r.x) * sx));
    int32_t y0 = clamp_i32(std::floor(static_cast<double>(r.y) * sy));
    int32_t x1 = clamp_i32(std::ceil(static_cast<double>(static_cast<int64_t>(r.x) + r.width) * sx));
    int32_t y1 = clamp_i32(std::ceil(static_cast<double>(static_cast<int64_t>(r.y) + r.height) * sy));
    StaleRect scaled;
    scaled.x = x0;
    scaled.y = y0;
    scaled.width = sat_i32(static_cast<int64_t>(x1) - x0);
    scaled.height = sat_i32(static_cast<int64_t>(y1) - y0);
    return dirty_clip(scaled, dst_w, dst_h, out);
}

static std::string narrow_wstring(const wchar_t *text) {
    int len = WideCharToMultiByte(CP_UTF8, 0, text, -1, nullptr, 0, nullptr, nullptr);
    if (len <= 1) return std::string();
    std::string out(static_cast<size_t>(len), '\0');
    WideCharToMultiByte(CP_UTF8, 0, text, -1, &out[0], len, nullptr, nullptr);
    out.resize(static_cast<size_t>(len - 1));
    return out;
}

static std::wstring fixed_wstring(const wchar_t *text, size_t cap) {
    size_t len = 0;
    while (len < cap && text[len]) ++len;
    return std::wstring(text, len);
}

static bool wide_equal_ignore_case(const wchar_t *a, const wchar_t *b) {
    for (;;) {
        wchar_t ca = *a++;
        wchar_t cb = *b++;
        if (ca >= L'A' && ca <= L'Z') ca = static_cast<wchar_t>(ca - L'A' + L'a');
        if (cb >= L'A' && cb <= L'Z') cb = static_cast<wchar_t>(cb - L'A' + L'a');
        if (ca != cb) return false;
        if (!ca) return true;
    }
}

static std::string make_error(const char *what, HRESULT hr) {
    char buffer[256];
    std::snprintf(buffer, sizeof(buffer), "%s: 0x%08lX", what, static_cast<unsigned long>(hr));
    return std::string(buffer);
}

static bool adapter_is_software(IDXGIAdapter1 *adapter, const std::string &name) {
    DXGI_ADAPTER_DESC1 desc{};
    if (adapter && SUCCEEDED(adapter->GetDesc1(&desc)) &&
        (desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0) {
        return true;
    }
    std::string lower = name;
    for (size_t i = 0; i < lower.size(); ++i) {
        if (lower[i] >= 'A' && lower[i] <= 'Z') lower[i] = static_cast<char>(lower[i] - 'A' + 'a');
    }
    return lower.find("basic render driver") != std::string::npos ||
           lower.find("warp") != std::string::npos;
}

static std::string capture_variant_env() {
    char buffer[64];
    DWORD len = GetEnvironmentVariableA("SIDETAB_CAPTURE_VARIANT", buffer, sizeof(buffer));
    if (len == 0 || len >= sizeof(buffer)) return std::string();
    return std::string(buffer, len);
}

}  // namespace

typedef HRESULT(WINAPI *D3DCompileFn)(LPCVOID, SIZE_T, LPCSTR, const D3D_SHADER_MACRO *, ID3DInclude *,
                                      LPCSTR, LPCSTR, UINT, UINT, ID3DBlob **, ID3DBlob **);

static const char CURSOR_SHADER_SOURCE[] =
    "cbuffer Params : register(b0) {\n"
    "    float4 rect;\n"
    "    float4 screen_cursor;\n"
    "    uint4 info;\n"
    "};\n"
    "struct VSOut { float4 pos : SV_Position; };\n"
    "VSOut VSMain(uint vid : SV_VertexID) {\n"
    "    float2 corner = float2((float)(vid & 1u), (float)((vid >> 1) & 1u));\n"
    "    float2 px = rect.xy + corner * rect.zw;\n"
    "    VSOut o;\n"
    "    o.pos = float4(px.x / screen_cursor.x * 2.0 - 1.0,\n"
    "                   1.0 - px.y / screen_cursor.y * 2.0, 0.0, 1.0);\n"
    "    return o;\n"
    "}\n"
    "Texture2D<float4> desktop_tex : register(t0);\n"
    "Texture2D<uint4> shape_tex : register(t1);\n"
    "uint to8(float v) { return (uint)(v * 255.0 + 0.5); }\n"
    "float4 PSMain(VSOut input) : SV_Target {\n"
    "    int2 p = int2((int)floor(input.pos.xy.x), (int)floor(input.pos.xy.y));\n"
    "    int2 local = p - int2((int)screen_cursor.z, (int)screen_cursor.w);\n"
    "    float4 d = desktop_tex.Load(int3(p.x, p.y, 0));\n"
    "    uint4 s = shape_tex.Load(int3(local.x, local.y, 0));\n"
    "    uint db = to8(d.b);\n"
    "    uint dg = to8(d.g);\n"
    "    uint dr = to8(d.r);\n"
    "    uint da = to8(d.a);\n"
    "    uint out_r = dr;\n"
    "    uint out_g = dg;\n"
    "    uint out_b = db;\n"
    "    uint out_a = da;\n"
    "    uint kind = info.x;\n"
    "    if (kind == 0u) {\n"
    "        if (s.z == 0u) return d;\n"
    "        uint and_bit = s.x;\n"
    "        uint xor_bit = s.y;\n"
    "        if (and_bit == 0u && xor_bit == 0u) {\n"
    "            out_r = 0u; out_g = 0u; out_b = 0u; out_a = 255u;\n"
    "        } else if (and_bit == 0u && xor_bit != 0u) {\n"
    "            out_r = 255u; out_g = 255u; out_b = 255u; out_a = 255u;\n"
    "        } else if (and_bit != 0u && xor_bit == 0u) {\n"
    "            return d;\n"
    "        } else {\n"
    "            out_r = 255u - dr; out_g = 255u - dg; out_b = 255u - db; out_a = 255u;\n"
    "        }\n"
    "    } else if (kind == 1u) {\n"
    "        if ((s.w & 0x100u) == 0u) return d;\n"
    "        uint sa = s.w & 0xFFu;\n"
    "        if (sa == 0u) return d;\n"
    "        if (sa == 255u) {\n"
    "            out_r = s.x; out_g = s.y; out_b = s.z; out_a = 255u;\n"
    "        } else {\n"
    "            uint inv = 255u - sa;\n"
    "            out_b = (s.z * sa + db * inv + 127u) / 255u;\n"
    "            out_g = (s.y * sa + dg * inv + 127u) / 255u;\n"
    "            out_r = (s.x * sa + dr * inv + 127u) / 255u;\n"
    "            out_a = 255u;\n"
    "        }\n"
    "    } else {\n"
    "        if ((s.w & 0x100u) == 0u) return d;\n"
    "        uint mask = s.w & 0xFFu;\n"
    "        if (mask == 0u) {\n"
    "            out_r = s.x; out_g = s.y; out_b = s.z; out_a = 255u;\n"
    "        } else {\n"
    "            out_r = dr ^ s.x; out_g = dg ^ s.y; out_b = db ^ s.z; out_a = 255u;\n"
    "        }\n"
    "    }\n"
    "    return float4((float)out_r, (float)out_g, (float)out_b, (float)out_a) / 255.0;\n"
    "}\n";

struct CursorConstants {
    float rect[4];
    float screen_cursor[4];
    uint32_t info[4];
};
static_assert(sizeof(CursorConstants) == 48, "cursor constant buffer layout");

static bool compile_cursor_shader(D3DCompileFn compile, const char *entry, const char *target,
                                  ComPtr<ID3DBlob> &blob, std::string &error) {
    ComPtr<ID3DBlob> errors;
    HRESULT hr = compile(CURSOR_SHADER_SOURCE, sizeof(CURSOR_SHADER_SOURCE) - 1, "cursor", nullptr,
                         nullptr, entry, target, D3DCOMPILE_OPTIMIZATION_LEVEL3, 0,
                         blob.GetAddressOf(), errors.GetAddressOf());
    if (FAILED(hr) || !blob) {
        error = make_error("D3DCompile failed", hr);
        if (errors) {
            const char *text = static_cast<const char *>(errors->GetBufferPointer());
            size_t len = errors->GetBufferSize();
            if (text && len) {
                error += ": ";
                error.append(text, len);
            }
        }
        return false;
    }
    return true;
}

bool CursorGpu::init_shaders(ID3D11Device *device, ID3D11DeviceContext *context, std::string &error) {
    device_ = device;
    context_ = context;
    ready_ = false;
    if (!device_ || !context_) {
        error = "cursor shader has no device";
        return false;
    }
    HMODULE module = LoadLibraryExW(L"d3dcompiler_47.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!module) {
        error = make_error("LoadLibraryExW(d3dcompiler_47.dll) failed",
                           HRESULT_FROM_WIN32(GetLastError()));
        return false;
    }
    FARPROC symbol = GetProcAddress(module, "D3DCompile");
    if (!symbol) {
        FreeLibrary(module);
        error = "D3DCompile symbol not found in d3dcompiler_47.dll";
        return false;
    }
    D3DCompileFn compile = reinterpret_cast<D3DCompileFn>(symbol);
    ComPtr<ID3DBlob> vs_blob;
    ComPtr<ID3DBlob> ps_blob;
    bool ok = compile_cursor_shader(compile, "VSMain", "vs_5_0", vs_blob, error) &&
              compile_cursor_shader(compile, "PSMain", "ps_5_0", ps_blob, error);
    if (!ok) {
        FreeLibrary(module);
        return false;
    }
    HRESULT hr = device_->CreateVertexShader(vs_blob->GetBufferPointer(), vs_blob->GetBufferSize(),
                                             nullptr, vertex_shader_.GetAddressOf());
    if (FAILED(hr) || !vertex_shader_) {
        error = make_error("CreateVertexShader(cursor) failed", hr);
        vs_blob.Reset();
        ps_blob.Reset();
        FreeLibrary(module);
        return false;
    }
    hr = device_->CreatePixelShader(ps_blob->GetBufferPointer(), ps_blob->GetBufferSize(), nullptr,
                                    pixel_shader_.GetAddressOf());
    if (FAILED(hr) || !pixel_shader_) {
        error = make_error("CreatePixelShader(cursor) failed", hr);
        vs_blob.Reset();
        ps_blob.Reset();
        FreeLibrary(module);
        return false;
    }
    // The blobs and their Release calls live in d3dcompiler_47.dll, so unload it only after they are gone.
    vs_blob.Reset();
    ps_blob.Reset();
    FreeLibrary(module);
    D3D11_BUFFER_DESC buffer_desc{};
    buffer_desc.ByteWidth = sizeof(CursorConstants);
    buffer_desc.Usage = D3D11_USAGE_DYNAMIC;
    buffer_desc.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
    buffer_desc.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
    buffer_desc.MiscFlags = 0;
    hr = device_->CreateBuffer(&buffer_desc, nullptr, constants_.GetAddressOf());
    if (FAILED(hr) || !constants_) {
        error = make_error("CreateBuffer(cursor constants) failed", hr);
        return false;
    }
    D3D11_RASTERIZER_DESC raster_desc{};
    raster_desc.FillMode = D3D11_FILL_SOLID;
    raster_desc.CullMode = D3D11_CULL_NONE;
    raster_desc.FrontCounterClockwise = FALSE;
    raster_desc.DepthClipEnable = TRUE;
    raster_desc.ScissorEnable = FALSE;
    raster_desc.MultisampleEnable = FALSE;
    raster_desc.AntialiasedLineEnable = FALSE;
    hr = device_->CreateRasterizerState(&raster_desc, rasterizer_.GetAddressOf());
    if (FAILED(hr) || !rasterizer_) {
        error = make_error("CreateRasterizerState(cursor) failed", hr);
        return false;
    }
    ready_ = true;
    return true;
}

bool CursorGpu::set_desktop(ID3D11Texture2D *desktop, std::string &error) {
    desktop_srv_.Reset();
    if (!ready_ || !desktop) return true;
    D3D11_SHADER_RESOURCE_VIEW_DESC srv_desc{};
    srv_desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    srv_desc.ViewDimension = D3D11_SRV_DIMENSION_TEXTURE2D;
    srv_desc.Texture2D.MostDetailedMip = 0;
    srv_desc.Texture2D.MipLevels = 1;
    HRESULT hr = device_->CreateShaderResourceView(desktop, &srv_desc, desktop_srv_.GetAddressOf());
    if (FAILED(hr) || !desktop_srv_) {
        error = make_error("CreateShaderResourceView(desktop) failed", hr);
        return false;
    }
    return true;
}

bool CursorGpu::upload_shape(const CursorShape &shape, std::string &error) {
    uint32_t visible_h = shape.visible_height();
    if (shape.width == 0 || visible_h == 0) {
        error = "cursor shape is empty";
        return false;
    }
    size_t pixels = static_cast<size_t>(shape.width) * visible_h;
    if (pixels > SIZE_MAX / 8) {
        error = "cursor shape is too large";
        return false;
    }
    std::vector<uint16_t> texels(pixels * 4, 0);
    for (uint32_t sy = 0; sy < visible_h; ++sy) {
        for (uint32_t sx = 0; sx < shape.width; ++sx) {
            size_t out = (static_cast<size_t>(sy) * shape.width + sx) * 4;
            uint16_t *dst = &texels[out];
            if (shape.kind == CursorShapeKind::Monochrome) {
                size_t byte_col = static_cast<size_t>(sx) / 8;
                uint8_t mask = static_cast<uint8_t>(0x80u >> (static_cast<size_t>(sx) & 7));
                size_t and_off = static_cast<size_t>(sy) * shape.pitch + byte_col;
                size_t xor_off = (static_cast<size_t>(sy) + visible_h) * shape.pitch + byte_col;
                if (and_off < shape.data.size() && xor_off < shape.data.size()) {
                    dst[0] = (shape.data[and_off] & mask) != 0 ? 1 : 0;
                    dst[1] = (shape.data[xor_off] & mask) != 0 ? 1 : 0;
                    dst[2] = 1;
                    dst[3] = 0;
                }
            } else {
                size_t src_idx = static_cast<size_t>(sy) * shape.pitch + static_cast<size_t>(sx) * 4;
                if (src_idx + 4 <= shape.data.size()) {
                    dst[0] = shape.data[src_idx + 2];
                    dst[1] = shape.data[src_idx + 1];
                    dst[2] = shape.data[src_idx];
                    dst[3] = static_cast<uint16_t>(shape.data[src_idx + 3] | 0x100u);
                }
            }
        }
    }
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = shape.width;
    desc.Height = visible_h;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_R16G16B16A16_UINT;
    desc.SampleDesc.Count = 1;
    desc.SampleDesc.Quality = 0;
    desc.Usage = D3D11_USAGE_DEFAULT;
    desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
    desc.CPUAccessFlags = 0;
    desc.MiscFlags = 0;
    D3D11_SUBRESOURCE_DATA data{};
    data.pSysMem = texels.data();
    data.SysMemPitch = shape.width * 8;
    data.SysMemSlicePitch = 0;
    ComPtr<ID3D11Texture2D> texture;
    HRESULT hr = device_->CreateTexture2D(&desc, &data, texture.GetAddressOf());
    if (FAILED(hr) || !texture) {
        error = make_error("CreateTexture2D(cursor shape) failed", hr);
        return false;
    }
    D3D11_SHADER_RESOURCE_VIEW_DESC srv_desc{};
    srv_desc.Format = DXGI_FORMAT_R16G16B16A16_UINT;
    srv_desc.ViewDimension = D3D11_SRV_DIMENSION_TEXTURE2D;
    srv_desc.Texture2D.MostDetailedMip = 0;
    srv_desc.Texture2D.MipLevels = 1;
    ComPtr<ID3D11ShaderResourceView> srv;
    hr = device_->CreateShaderResourceView(texture.Get(), &srv_desc, srv.GetAddressOf());
    if (FAILED(hr) || !srv) {
        error = make_error("CreateShaderResourceView(cursor shape) failed", hr);
        return false;
    }
    shape_tex_ = texture;
    shape_srv_ = srv;
    cached_shape_ = shape;
    have_cached_shape_ = true;
    return true;
}

bool CursorGpu::draw(ID3D11RenderTargetView *rtv, const CursorShape &shape, int32_t x, int32_t y,
                     const StaleRect &clip, uint32_t screen_w, uint32_t screen_h, std::string &error) {
    if (!ready_ || !desktop_srv_) {
        error = "cursor shader is not ready";
        return false;
    }
    if (!rtv) {
        error = "cursor draw has no render target";
        return false;
    }
    if (clip.width <= 0 || clip.height <= 0) return true;
    if (!have_cached_shape_ || cached_shape_.kind != shape.kind ||
        cached_shape_.width != shape.width || cached_shape_.height != shape.height ||
        cached_shape_.pitch != shape.pitch || cached_shape_.data != shape.data) {
        if (!upload_shape(shape, error)) return false;
    }
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = context_->Map(constants_.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        error = make_error("Map(cursor constants) failed", hr);
        return false;
    }
    CursorConstants constants{};
    constants.rect[0] = static_cast<float>(clip.x);
    constants.rect[1] = static_cast<float>(clip.y);
    constants.rect[2] = static_cast<float>(clip.width);
    constants.rect[3] = static_cast<float>(clip.height);
    constants.screen_cursor[0] = static_cast<float>(screen_w);
    constants.screen_cursor[1] = static_cast<float>(screen_h);
    constants.screen_cursor[2] = static_cast<float>(x);
    constants.screen_cursor[3] = static_cast<float>(y);
    uint32_t kind = shape.kind == CursorShapeKind::Monochrome
                        ? 0u
                        : (shape.kind == CursorShapeKind::Color ? 1u : 2u);
    constants.info[0] = kind;
    constants.info[1] = shape.width;
    constants.info[2] = shape.visible_height();
    constants.info[3] = 0;
    std::memcpy(mapped.pData, &constants, sizeof(constants));
    context_->Unmap(constants_.Get(), 0);

    D3D11_VIEWPORT viewport{};
    viewport.TopLeftX = 0.0f;
    viewport.TopLeftY = 0.0f;
    viewport.Width = static_cast<float>(screen_w);
    viewport.Height = static_cast<float>(screen_h);
    viewport.MinDepth = 0.0f;
    viewport.MaxDepth = 1.0f;
    context_->RSSetViewports(1, &viewport);
    context_->RSSetState(rasterizer_.Get());
    context_->IASetInputLayout(nullptr);
    context_->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLESTRIP);
    context_->VSSetShader(vertex_shader_.Get(), nullptr, 0);
    context_->PSSetShader(pixel_shader_.Get(), nullptr, 0);
    ID3D11Buffer *cb = constants_.Get();
    context_->VSSetConstantBuffers(0, 1, &cb);
    context_->PSSetConstantBuffers(0, 1, &cb);
    ID3D11ShaderResourceView *srvs[2] = {desktop_srv_.Get(), shape_srv_.Get()};
    context_->PSSetShaderResources(0, 2, srvs);
    ID3D11RenderTargetView *targets[1] = {rtv};
    context_->OMSetRenderTargets(1, targets, nullptr);
    context_->Draw(4, 0);
    ID3D11RenderTargetView *no_target = nullptr;
    context_->OMSetRenderTargets(1, &no_target, nullptr);
    ID3D11ShaderResourceView *no_srvs[2] = {nullptr, nullptr};
    context_->PSSetShaderResources(0, 2, no_srvs);
    return true;
}

static void copy_stale_rect(ID3D11DeviceContext *context, ID3D11Texture2D *dst, ID3D11Texture2D *src,
                            const StaleRect &rect) {
    D3D11_BOX box{};
    box.left = static_cast<UINT>(rect.x);
    box.top = static_cast<UINT>(rect.y);
    box.front = 0;
    box.right = static_cast<UINT>(static_cast<int64_t>(rect.x) + rect.width);
    box.bottom = static_cast<UINT>(static_cast<int64_t>(rect.y) + rect.height);
    box.back = 1;
    context->CopySubresourceRegion(dst, 0, box.left, box.top, 0, src, 0, &box);
}

CaptureComposer::CaptureComposer() {}

CaptureComposer::~CaptureComposer() { clear_slots(); }

bool CaptureComposer::init(ID3D11Device *device, ID3D11DeviceContext *context, ID3D11Device *enc_device,
                           ID3D11DeviceContext *enc_context, const std::shared_ptr<WinReleaseGate> &gate,
                           bool use_cursor_shader, std::string &error) {
    if (!device || !context) {
        error = "composer has no D3D11 device";
        return false;
    }
    device_ = device;
    context_ = context;
    enc_device_ = enc_device;
    enc_context_ = enc_context;
    gate_ = gate;
    use_cursor_shader_ = use_cursor_shader;
    if (use_cursor_shader_) {
        std::string shader_error;
        if (!cursor_gpu_.init_shaders(device_.Get(), context_.Get(), shader_error)) {
            win_log("[capture] cursor shader unavailable, using CPU cursor: %s", shader_error.c_str());
        }
    }
    return true;
}

void CaptureComposer::clear_slots() {
    for (int i = 0; i < slot_count_; ++i) {
        if (slots_[i].frame) {
            st_frame_release(win_frame_handle(slots_[i].frame));
            slots_[i].frame = nullptr;
        }
        slots_[i].capture_tex.Reset();
        slots_[i].rtv.Reset();
        slots_[i].stale.clear();
    }
    slot_count_ = 0;
    last_slot_ = -1;
}

bool CaptureComposer::reset(uint32_t width, uint32_t height, std::string &error) {
    clear_slots();
    desktop_.Reset();
    width_ = width;
    height_ = height;
    has_desktop_frame_ = false;
    desktop_plan_.set_bounds(static_cast<int32_t>(width_), static_cast<int32_t>(height_));
    if (width_ == 0 || height_ == 0) {
        error = "desktop texture has zero size";
        return false;
    }
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = width_;
    desc.Height = height_;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.SampleDesc.Quality = 0;
    desc.Usage = D3D11_USAGE_DEFAULT;
    desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
    desc.CPUAccessFlags = 0;
    desc.MiscFlags = 0;
    HRESULT hr = device_->CreateTexture2D(&desc, nullptr, desktop_.GetAddressOf());
    if (FAILED(hr) || !desktop_) {
        error = make_error("CreateTexture2D(desktop) failed", hr);
        return false;
    }
    if (use_cursor_shader_ && cursor_gpu_.ready()) {
        std::string view_error;
        if (!cursor_gpu_.set_desktop(desktop_.Get(), view_error)) {
            win_log("[capture] cursor shader desktop view failed, using CPU cursor: %s",
                    view_error.c_str());
            use_cursor_shader_ = false;
        }
    }
    return true;
}

bool CaptureComposer::update_desktop(ID3D11Texture2D *acquired, const StaleRect *rects, size_t rect_count,
                                     bool unknown, std::string &error) {
    if (!desktop_ || !acquired) {
        error = "desktop copy has no texture";
        return false;
    }
    bool full = full_copies_ || unknown || rect_count == 0 || !rects;
    if (!full && rect_count == 1) {
        StaleRect clipped = rects[0];
        if (clip_stale_rect(clipped, static_cast<int32_t>(width_), static_cast<int32_t>(height_)) &&
            clipped.x == 0 && clipped.y == 0 && clipped.width == static_cast<int32_t>(width_) &&
            clipped.height == static_cast<int32_t>(height_)) {
            full = true;
        }
    }
    if (!full) {
        desktop_plan_.clear();
        for (size_t i = 0; i < rect_count; ++i) desktop_plan_.mark_rect(rects[i]);
        if (desktop_plan_.is_full() || desktop_plan_.empty()) full = true;
    }
    if (full) {
        context_->CopyResource(desktop_.Get(), acquired);
        for (int i = 0; i < slot_count_; ++i) slots_[i].stale.mark_all();
    } else {
        for (size_t i = 0; i < desktop_plan_.count(); ++i) {
            const StaleRect &rect = desktop_plan_.at(i);
            copy_stale_rect(context_.Get(), desktop_.Get(), acquired, rect);
            for (int slot = 0; slot < slot_count_; ++slot) slots_[slot].stale.mark_rect(rect);
        }
    }
    has_desktop_frame_ = true;
    return true;
}

bool CaptureComposer::take_cursor_dirty_rects(bool shape_changed, std::vector<StaleRect> &out) {
    bool had_old = cursor_.has_last;
    StaleRect old_rect = cursor_.last_drawn;
    bool changed = cursor_.take_dirty_rects(width_, height_, shape_changed, out);
    if (changed && had_old) {
        for (int i = 0; i < slot_count_; ++i) slots_[i].stale.mark_rect(old_rect);
    }
    return changed;
}

CaptureComposer::SlotPick CaptureComposer::pick_slot(int &slot_index, std::string &error) {
    for (int i = 0; i < slot_count_; ++i) {
        if (i == last_slot_) continue;
        WinFrame *frame = slots_[i].frame;
        if (!frame || frame->refs.load(std::memory_order_acquire) == 1) {
            slot_index = i;
            return SlotPick::Ok;
        }
    }
    if (slot_count_ < MAX_SLOTS) {
        if (!create_slot(slot_index, error)) return SlotPick::Failed;
        return SlotPick::Ok;
    }
    return SlotPick::Wait;
}

bool CaptureComposer::create_slot(int &slot_index, std::string &error) {
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = width_;
    desc.Height = height_;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.SampleDesc.Quality = 0;
    desc.Usage = D3D11_USAGE_DEFAULT;
    desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
    desc.CPUAccessFlags = 0;
    desc.MiscFlags = enc_device_ ? D3D11_RESOURCE_MISC_SHARED : 0;
    ComPtr<ID3D11Texture2D> capture_tex;
    HRESULT hr = device_->CreateTexture2D(&desc, nullptr, capture_tex.GetAddressOf());
    if (FAILED(hr) || !capture_tex) {
        error = make_error("CreateTexture2D(shared frame) failed", hr);
        return false;
    }
    ComPtr<ID3D11RenderTargetView> rtv;
    hr = device_->CreateRenderTargetView(capture_tex.Get(), nullptr, rtv.GetAddressOf());
    if (FAILED(hr) || !rtv) {
        error = make_error("CreateRenderTargetView(frame) failed", hr);
        return false;
    }
    std::unique_ptr<WinFrame> frame(new (std::nothrow) WinFrame());
    if (!frame) {
        error = "out of memory allocating frame";
        return false;
    }
    frame->width = width_;
    frame->height = height_;
    frame->gate = gate_;
    if (enc_device_) {
        ComPtr<IDXGIResource> resource;
        hr = capture_tex.As(&resource);
        if (FAILED(hr) || !resource) {
            error = make_error("QI IDXGIResource failed", hr);
            return false;
        }
        HANDLE handle = nullptr;
        hr = resource->GetSharedHandle(&handle);
        if (FAILED(hr)) {
            error = make_error("GetSharedHandle failed", hr);
            return false;
        }
        if (!handle) {
            error = "GetSharedHandle returned null";
            return false;
        }
        ComPtr<ID3D11Texture2D> opened;
        hr = enc_device_->OpenSharedResource(handle, __uuidof(ID3D11Texture2D),
                                             reinterpret_cast<void **>(opened.GetAddressOf()));
        if (FAILED(hr) || !opened) {
            error = make_error("OpenSharedResource(frame) failed", hr);
            return false;
        }
        frame->device = enc_device_;
        frame->context = enc_context_;
        frame->texture = opened;
        frame->shared_handle = handle;
    }
    ComposeSlot &slot = slots_[slot_count_];
    slot.capture_tex = capture_tex;
    slot.rtv = rtv;
    slot.frame = frame.release();
    slot.stale.set_bounds(static_cast<int32_t>(width_), static_cast<int32_t>(height_));
    slot.stale.mark_all();
    slot_index = slot_count_;
    slot_count_ += 1;
    return true;
}

bool CaptureComposer::ensure_cursor_staging(uint32_t width, uint32_t height, std::string &error) {
    if (cursor_staging_ && cursor_staging_width_ >= width && cursor_staging_height_ >= height) {
        return true;
    }
    uint32_t staging_width = width > 64 ? width : 64;
    uint32_t staging_height = height > 64 ? height : 64;
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = staging_width;
    desc.Height = staging_height;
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
    HRESULT hr = device_->CreateTexture2D(&desc, nullptr, staging.GetAddressOf());
    if (FAILED(hr) || !staging) {
        error = make_error("CreateTexture2D(cursor staging) failed", hr);
        return false;
    }
    cursor_staging_ = staging;
    cursor_staging_width_ = staging_width;
    cursor_staging_height_ = staging_height;
    return true;
}

bool CaptureComposer::composite_cursor_cpu(int slot_index, const StaleRect &rect, std::string &error) {
    uint32_t rw = static_cast<uint32_t>(rect.width);
    uint32_t rh = static_cast<uint32_t>(rect.height);
    if (!ensure_cursor_staging(rw, rh, error)) return false;
    D3D11_BOX src_box{};
    src_box.left = static_cast<UINT>(rect.x);
    src_box.top = static_cast<UINT>(rect.y);
    src_box.front = 0;
    src_box.right = static_cast<UINT>(static_cast<int64_t>(rect.x) + rw);
    src_box.bottom = static_cast<UINT>(static_cast<int64_t>(rect.y) + rh);
    src_box.back = 1;
    size_t patch_stride = static_cast<size_t>(rw) * 4;
    if (patch_stride > UINT_MAX || (rh && patch_stride > SIZE_MAX / rh)) {
        error = "cursor patch is too large";
        return false;
    }
    size_t patch_size = patch_stride * rh;
    cursor_patch_.resize(patch_size);
    context_->CopySubresourceRegion(cursor_staging_.Get(), 0, 0, 0, 0, desktop_.Get(), 0, &src_box);
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = context_->Map(cursor_staging_.Get(), 0, D3D11_MAP_READ, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        error = make_error("Map(cursor staging) failed", hr);
        return false;
    }
    if (mapped.RowPitch < patch_stride) {
        context_->Unmap(cursor_staging_.Get(), 0);
        error = "cursor staging pitch too small";
        return false;
    }
    const uint8_t *src = static_cast<const uint8_t *>(mapped.pData);
    for (uint32_t row = 0; row < rh; ++row) {
        std::memcpy(cursor_patch_.data() + static_cast<size_t>(row) * patch_stride,
                    src + static_cast<size_t>(row) * mapped.RowPitch, patch_stride);
    }
    context_->Unmap(cursor_staging_.Get(), 0);
    composite_cursor_bgra(cursor_patch_, patch_stride, rect.x, rect.y, rw, rh, cursor_.shape,
                          cursor_.x, cursor_.y);
    context_->UpdateSubresource(slots_[slot_index].capture_tex.Get(), 0, &src_box,
                                cursor_patch_.data(), static_cast<UINT>(patch_stride), 0);
    return true;
}

bool CaptureComposer::update_slot(int slot_index, std::string &error) {
    if (slot_index < 0 || slot_index >= slot_count_) {
        error = "compose slot index is out of range";
        return false;
    }
    ComposeSlot &slot = slots_[slot_index];
    if (full_copies_ || slot.stale.is_full()) {
        context_->CopyResource(slot.capture_tex.Get(), desktop_.Get());
    } else {
        for (size_t i = 0; i < slot.stale.count(); ++i) {
            copy_stale_rect(context_.Get(), slot.capture_tex.Get(), desktop_.Get(), slot.stale.at(i));
        }
    }
    slot.stale.clear();
    return true;
}

bool CaptureComposer::draw_cursor(int slot_index, bool use_gpu, std::string &error) {
    if (slot_index < 0 || slot_index >= slot_count_) {
        error = "cursor slot index is out of range";
        return false;
    }
    ComposeSlot &slot = slots_[slot_index];
    StaleRect rect;
    if (!cursor_.current_rect(width_, height_, rect)) return true;
    bool drawn = false;
    if (use_gpu && cursor_gpu_.ready()) {
        std::string gpu_error;
        if (cursor_gpu_.draw(slot.rtv.Get(), cursor_.shape, cursor_.x, cursor_.y, rect, width_, height_,
                             gpu_error)) {
            drawn = true;
        } else {
            win_log("[capture] GPU cursor failed, using CPU cursor: %s", gpu_error.c_str());
            if (use_cursor_shader_) use_cursor_shader_ = false;
        }
    }
    if (!drawn && !composite_cursor_cpu(slot_index, rect, error)) return false;
    slot.stale.mark_rect(rect);
    return true;
}

bool CaptureComposer::compose_slot(int slot_index, std::string &error) {
    if (!update_slot(slot_index, error)) return false;
    if (!draw_cursor(slot_index, use_cursor_shader_, error)) return false;
    last_slot_ = slot_index;
    return true;
}

bool CaptureComposer::ensure_event_query() {
    if (event_query_) return true;
    D3D11_QUERY_DESC desc{};
    desc.Query = D3D11_QUERY_EVENT;
    desc.MiscFlags = 0;
    ComPtr<ID3D11Query> query;
    HRESULT hr = device_->CreateQuery(&desc, query.GetAddressOf());
    if (FAILED(hr) || !query) {
        win_log("[capture] CreateQuery(event) failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    event_query_ = query;
    return true;
}

bool CaptureComposer::submit_capture_gpu() {
    if (!ensure_event_query()) {
        context_->Flush();
        return true;
    }
    context_->End(event_query_.Get());
    context_->Flush();
    return true;
}

bool CaptureComposer::wait_capture_gpu_query() {
    if (!event_query_) return true;
    auto start = std::chrono::steady_clock::now();
    for (;;) {
        BOOL done = FALSE;
        HRESULT hr = context_->GetData(event_query_.Get(), &done, sizeof(BOOL), 0);
        if (FAILED(hr)) {
            win_log("[capture] GetData(event query) failed: 0x%08lX", static_cast<unsigned long>(hr));
            break;
        }
        if (done) break;
        if (std::chrono::steady_clock::now() - start > std::chrono::milliseconds(100)) {
            win_log("[capture] GPU query still pending after 100 ms; posting the frame anyway");
            break;
        }
        std::this_thread::yield();
    }
    return true;
}

bool CaptureComposer::wait_for_capture_gpu() {
    submit_capture_gpu();
    return wait_capture_gpu_query();
}

namespace {

static bool find_output_by_name(const std::wstring &device_name, ComPtr<IDXGIAdapter1> &out_adapter,
                                ComPtr<IDXGIOutput1> &out_output, std::string &adapter_name, std::string &error) {
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) {
        error = make_error("CreateDXGIFactory1 failed", hr);
        return false;
    }
    for (UINT adapter_index = 0;; ++adapter_index) {
        ComPtr<IDXGIAdapter1> adapter;
        hr = factory->EnumAdapters1(adapter_index, adapter.GetAddressOf());
        if (FAILED(hr) || !adapter) break;
        for (UINT output_index = 0;; ++output_index) {
            ComPtr<IDXGIOutput> output;
            hr = adapter->EnumOutputs(output_index, output.GetAddressOf());
            if (FAILED(hr) || !output) break;
            DXGI_OUTPUT_DESC desc{};
            if (SUCCEEDED(output->GetDesc(&desc))) {
                std::wstring name = fixed_wstring(desc.DeviceName, 32);
                if (wide_equal_ignore_case(name.c_str(), device_name.c_str())) {
                    ComPtr<IDXGIOutput1> output1;
                    hr = output.As(&output1);
                    if (FAILED(hr) || !output1) {
                        error = make_error("QI IDXGIOutput1 failed", hr);
                        return false;
                    }
                    DXGI_ADAPTER_DESC1 adapter_desc{};
                    if (SUCCEEDED(adapter->GetDesc1(&adapter_desc))) {
                        std::wstring description = fixed_wstring(adapter_desc.Description, 128);
                        adapter_name = narrow_wstring(description.c_str());
                    }
                    out_adapter = adapter;
                    out_output = output1;
                    return true;
                }
            }
        }
    }
    error = "DXGI output " + narrow_wstring(device_name.c_str()) + " not found";
    return false;
}

struct Capture {
    StHandle queue = 0;
    uint32_t stream_width = 0;
    uint32_t stream_height = 0;
    uint32_t fps = 0;
    bool shows_cursor = true;
    std::wstring device_name;
    std::shared_ptr<WinReleaseGate> gate;
    std::atomic<bool> stop{false};
    std::atomic<uint64_t> last_still_us{0};
    std::mutex still_mutex;
    std::vector<uint32_t> still_requests;
    std::vector<uint32_t> still_scratch;
    std::vector<uint8_t> pointer_shape_buffer;
    std::vector<DXGI_OUTDUPL_MOVE_RECT> move_rects;
    std::vector<RECT> dirty_rects;
    std::vector<StaleRect> raw_dirty;
    std::vector<StaleRect> cursor_dirty;
    std::thread thread;
    std::mutex init_mutex;
    std::condition_variable init_cv;
    bool init_done = false;
    bool init_ok = false;

    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11Device> enc_device;
    ComPtr<ID3D11DeviceContext> enc_context;
    ComPtr<IDXGIOutputDuplication> duplication;
    uint32_t capture_width = 0;
    uint32_t capture_height = 0;
    CaptureComposer composer;
    ComPtr<ID3D11Texture2D> still_staging;
    uint32_t still_staging_width = 0;
    uint32_t still_staging_height = 0;
    bool logged_access_lost = false;
    uint64_t last_present_us = 0;

    Capture(StHandle q, const StCaptureConfig &config, std::wstring name)
        : queue(q),
          stream_width(config.width),
          stream_height(config.height),
          fps(config.fps),
          shows_cursor(config.shows_cursor != 0),
          device_name(std::move(name)),
          gate(std::make_shared<WinReleaseGate>()) {}

    UINT acquire_timeout_ms() const {
        uint64_t last = last_still_us.load(std::memory_order_relaxed);
        if (last != 0) {
            uint64_t now = st_now_us();
            if (now >= last && now - last < STILL_ACTIVE_US) return STILL_ACQUIRE_TIMEOUT_MS;
        }
        return ACQUIRE_TIMEOUT_MS;
    }

    void wait_interruptible(uint32_t milliseconds) const {
        if (gate && gate->event) {
            WaitForSingleObject(gate->event, milliseconds);
        } else {
            Sleep(milliseconds);
        }
    }

    static void try_attach_input_desktop() {
        HDESK desktop = OpenInputDesktop(DF_ALLOWOTHERACCOUNTHOOK, FALSE, GENERIC_READ);
        if (!desktop) {
            win_log("[capture] OpenInputDesktop failed: %lu", static_cast<unsigned long>(GetLastError()));
            return;
        }
        if (!SetThreadDesktop(desktop)) {
            win_log("[capture] SetThreadDesktop failed: %lu", static_cast<unsigned long>(GetLastError()));
        }
        if (!CloseDesktop(desktop)) {
            win_log("[capture] CloseDesktop failed: %lu", static_cast<unsigned long>(GetLastError()));
        }
    }

    // LastPresentTime is 0 when only the pointer changed.
    void record_present(LARGE_INTEGER present, uint64_t acquired_us) {
        if (present.QuadPart <= 0) return;
        uint64_t present_us = win_qpc_to_us(static_cast<uint64_t>(present.QuadPart));
        if (acquired_us >= present_us) st_perf_record(ST_PERF_CAP_PRESENT, 0, acquired_us - present_us);
        if (last_present_us != 0 && present_us > last_present_us) {
            st_perf_record(ST_PERF_CAP_INTERVAL, 0, present_us - last_present_us);
        }
        last_present_us = present_us;
    }

    bool recreate_duplication(std::string &error) {
        duplication.Reset();
        last_present_us = 0;
        still_staging.Reset();
        still_staging_width = 0;
        still_staging_height = 0;

        try_attach_input_desktop();

        ComPtr<IDXGIAdapter1> adapter;
        ComPtr<IDXGIOutput1> output1;
        std::string adapter_name;
        if (!find_output_by_name(device_name, adapter, output1, adapter_name, error)) return false;

        ComPtr<IDXGIOutputDuplication> duplicate;
        HRESULT hr = E_FAIL;
        ComPtr<IDXGIOutput5> output5;
        if (SUCCEEDED(output1.As(&output5)) && output5) {
            DXGI_FORMAT formats[1] = {DXGI_FORMAT_B8G8R8A8_UNORM};
            hr = output5->DuplicateOutput1(device.Get(), 0, 1, formats, duplicate.GetAddressOf());
            if (FAILED(hr)) {
                duplicate.Reset();
                hr = output1->DuplicateOutput(device.Get(), duplicate.GetAddressOf());
            }
        } else {
            hr = output1->DuplicateOutput(device.Get(), duplicate.GetAddressOf());
        }
        if (FAILED(hr) || !duplicate) {
            char buffer[160];
            std::snprintf(buffer, sizeof(buffer), "DuplicateOutput failed for %s",
                          narrow_wstring(device_name.c_str()).c_str());
            error = make_error(buffer, hr);
            return false;
        }

        DXGI_OUTDUPL_DESC desc{};
        duplicate->GetDesc(&desc);
        uint32_t width = desc.ModeDesc.Width;
        uint32_t height = desc.ModeDesc.Height;
        if (width == 0 || height == 0) {
            error = "duplication mode has zero size";
            return false;
        }
        // Frames still held by the session stay alive through their refcount; new frames use a
        // fresh ring sized for the (possibly new) mode.
        if (!composer.reset(width, height, error)) return false;

        duplication = duplicate;
        capture_width = width;
        capture_height = height;
        logged_access_lost = false;
        win_log("[capture] DXGI duplication active on %s via '%s' (%ux%u -> stream %ux%u)",
                narrow_wstring(device_name.c_str()).c_str(), adapter_name.c_str(), capture_width,
                capture_height, stream_width, stream_height);
        return true;
    }

    bool init() {
        ComPtr<IDXGIFactory1> factory;
        HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
        if (FAILED(hr) || !factory) {
            win_log("[capture] CreateDXGIFactory1 failed: 0x%08lX", static_cast<unsigned long>(hr));
            return false;
        }
        std::string error;
        ComPtr<IDXGIAdapter1> adapter;
        ComPtr<IDXGIOutput1> output1;
        std::string adapter_name;
        if (!find_output_by_name(device_name, adapter, output1, adapter_name, error)) {
            win_log("[capture] %s", error.c_str());
            return false;
        }
        if (!win_create_d3d11_device(adapter.Get(), device, context)) return false;
        if (!win_create_d3d11_device(adapter.Get(), enc_device, enc_context)) return false;
        bool software_adapter = adapter_is_software(adapter.Get(), adapter_name);
        bool use_gpu_cursor = !software_adapter;
        bool full_copies = false;
        std::string variant = capture_variant_env();
        if (variant == "stale-gpu") {
            use_gpu_cursor = true;
            full_copies = false;
        } else if (variant == "stale-cpu") {
            use_gpu_cursor = false;
            full_copies = false;
        } else if (variant == "full-gpu") {
            use_gpu_cursor = true;
            full_copies = true;
        } else if (variant == "full-cpu") {
            use_gpu_cursor = false;
            full_copies = true;
        } else if (!variant.empty() && variant != "all") {
            win_log("[capture] ignoring unknown SIDETAB_CAPTURE_VARIANT '%s'", variant.c_str());
        }
        if (!composer.init(device.Get(), context.Get(), enc_device.Get(), enc_context.Get(), gate,
                           use_gpu_cursor, error)) {
            win_log("[capture] %s", error.c_str());
            return false;
        }
        composer.set_full_copies(full_copies);
        composer.set_cursor_shader_enabled(use_gpu_cursor);
        win_log("[capture] variant: %s copies, %s cursor%s", full_copies ? "full" : "stale",
                use_gpu_cursor ? "GPU" : "CPU", software_adapter ? " (software adapter)" : "");
        if (!recreate_duplication(error)) {
            win_log("[capture] %s", error.c_str());
            return false;
        }
        return true;
    }

    enum class SlotStatus { Ok, Stopped, Failed };

    SlotStatus acquire_ring_slot(int &slot_index, std::string &error) {
        for (;;) {
            if (stop.load()) return SlotStatus::Stopped;
            CaptureComposer::SlotPick pick = composer.pick_slot(slot_index, error);
            if (pick == CaptureComposer::SlotPick::Ok) return SlotStatus::Ok;
            if (pick == CaptureComposer::SlotPick::Failed) return SlotStatus::Failed;
            // Hold the frame until a released ring slot is available; do not drop its dirty data.
            wait_interruptible(acquire_timeout_ms());
            if (stop.load()) return SlotStatus::Stopped;
            process_pending_stills();
        }
    }

    bool update_pointer(IDXGIOutputDuplication *dupl, const DXGI_OUTDUPL_FRAME_INFO &info) {
        bool shape_changed = false;
        CursorState &cursor = composer.cursor();
        if (info.LastMouseUpdateTime.QuadPart != 0) {
            cursor.visible = info.PointerPosition.Visible != FALSE;
            cursor.x = info.PointerPosition.Position.x;
            cursor.y = info.PointerPosition.Position.y;
        }
        if (info.PointerShapeBufferSize > 0) {
            pointer_shape_buffer.resize(info.PointerShapeBufferSize);
            UINT required = 0;
            DXGI_OUTDUPL_POINTER_SHAPE_INFO shape_info{};
            HRESULT hr = dupl->GetFramePointerShape(info.PointerShapeBufferSize, pointer_shape_buffer.data(),
                                                    &required, &shape_info);
            if (SUCCEEDED(hr)) {
                bool known = true;
                CursorShapeKind kind = CursorShapeKind::Color;
                if (shape_info.Type == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MONOCHROME) {
                    kind = CursorShapeKind::Monochrome;
                } else if (shape_info.Type == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_COLOR) {
                    kind = CursorShapeKind::Color;
                } else if (shape_info.Type == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MASKED_COLOR) {
                    kind = CursorShapeKind::MaskedColor;
                } else {
                    known = false;
                }
                if (known) {
                    cursor.has_shape = true;
                    cursor.shape.kind = kind;
                    cursor.shape.width = shape_info.Width;
                    cursor.shape.height = shape_info.Height;
                    cursor.shape.pitch = shape_info.Pitch;
                    cursor.shape.data.assign(pointer_shape_buffer.begin(), pointer_shape_buffer.end());
                    shape_changed = true;
                }
            } else {
                win_log("[capture] GetFramePointerShape failed: 0x%08lX", static_cast<unsigned long>(hr));
            }
        }
        return shape_changed;
    }

    // Buffers are sized from TotalMetadataBufferSize, like Microsoft's DesktopDuplication sample.
    // Probing with a null buffer fails without returning the required size.
    bool read_dirty_and_move_rects(IDXGIOutputDuplication *dupl, UINT metadata_bytes,
                                   std::vector<StaleRect> &out) {
        out.clear();
        if (metadata_bytes == 0) return true;
        size_t move_capacity =
            (static_cast<size_t>(metadata_bytes) + sizeof(DXGI_OUTDUPL_MOVE_RECT) - 1) /
            sizeof(DXGI_OUTDUPL_MOVE_RECT);
        size_t move_bytes = move_capacity * sizeof(DXGI_OUTDUPL_MOVE_RECT);
        if (move_bytes > UINT_MAX) {
            win_log("[capture] move rect metadata %u is too large", metadata_bytes);
            return false;
        }
        move_rects.resize(move_capacity);
        UINT got = 0;
        HRESULT hr = dupl->GetFrameMoveRects(static_cast<UINT>(move_bytes), move_rects.data(), &got);
        if (FAILED(hr)) {
            win_log("[capture] GetFrameMoveRects failed: 0x%08lX", static_cast<unsigned long>(hr));
            return false;
        }
        size_t move_count = static_cast<size_t>(got) / sizeof(DXGI_OUTDUPL_MOVE_RECT);
        if (move_count > move_capacity) move_count = move_capacity;
        for (size_t i = 0; i < move_count; ++i) {
            const RECT &r = move_rects[i].DestinationRect;
            out.push_back(dirty_from_rect(r));
        }

        size_t rect_capacity = (static_cast<size_t>(metadata_bytes) + sizeof(RECT) - 1) / sizeof(RECT);
        size_t rect_bytes = rect_capacity * sizeof(RECT);
        if (rect_bytes > UINT_MAX) {
            win_log("[capture] dirty rect metadata %u is too large", metadata_bytes);
            return false;
        }
        dirty_rects.resize(rect_capacity);
        got = 0;
        hr = dupl->GetFrameDirtyRects(static_cast<UINT>(rect_bytes), dirty_rects.data(), &got);
        if (FAILED(hr)) {
            win_log("[capture] GetFrameDirtyRects failed: 0x%08lX", static_cast<unsigned long>(hr));
            return false;
        }
        size_t rect_count = static_cast<size_t>(got) / sizeof(RECT);
        if (rect_count > rect_capacity) rect_count = rect_capacity;
        for (size_t i = 0; i < rect_count; ++i) out.push_back(dirty_from_rect(dirty_rects[i]));
        return true;
    }

    void post_capture_failed(const std::string &reason) {
        if (stop.load()) return;
        StHandle bytes = st_bytes_new(reinterpret_cast<const uint8_t *>(reason.data()), reason.size());
        if (!bytes) win_log("[capture] could not allocate capture failure message");
        StEvent event{};
        event.kind = ST_EVENT_CAPTURE_FAILED;
        event.handle = bytes;
        st_queue_post(queue, &event);
    }

    void post_still_failed(uint32_t request_id) {
        StEvent event{};
        event.kind = ST_EVENT_STILL;
        event.source = request_id;
        event.handle = 0;
        st_queue_post(queue, &event);
    }

    void handle_still(uint32_t request_id) {
        try {
            if (!composer.has_desktop_frame()) {
                win_log("[capture] still %u requested before first frame", request_id);
                post_still_failed(request_id);
                return;
            }
            ID3D11Texture2D *composited = nullptr;
            int last_slot = composer.last_slot();
            if (last_slot >= 0 && last_slot < composer.slot_count()) {
                composited = composer.slot_texture(last_slot);
            }
            if (!composited) {
                win_log("[capture] no captured frame available for still %u", request_id);
                post_still_failed(request_id);
                return;
            }
            if (!still_staging || still_staging_width != capture_width || still_staging_height != capture_height) {
                D3D11_TEXTURE2D_DESC desc{};
                desc.Width = capture_width;
                desc.Height = capture_height;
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
                HRESULT hr = device->CreateTexture2D(&desc, nullptr, staging.GetAddressOf());
                if (FAILED(hr) || !staging) {
                    win_log("[capture] CreateTexture2D(still staging) failed: 0x%08lX",
                            static_cast<unsigned long>(hr));
                    post_still_failed(request_id);
                    return;
                }
                still_staging = staging;
                still_staging_width = capture_width;
                still_staging_height = capture_height;
            }
            context->CopyResource(still_staging.Get(), composited);
            D3D11_MAPPED_SUBRESOURCE mapped{};
            HRESULT hr = context->Map(still_staging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
            if (FAILED(hr) || !mapped.pData) {
                win_log("[capture] Map(still staging) failed: 0x%08lX", static_cast<unsigned long>(hr));
                post_still_failed(request_id);
                return;
            }
            size_t row_bytes = static_cast<size_t>(capture_width) * 4;
            size_t raw_size = 0;
            if (!win_bgra_size(capture_width, capture_height, raw_size) ||
                static_cast<size_t>(mapped.RowPitch) < row_bytes) {
                context->Unmap(still_staging.Get(), 0);
                win_log("[capture] still staging map size mismatch");
                post_still_failed(request_id);
                return;
            }
            std::vector<uint8_t> raw(raw_size);
            const uint8_t *src = static_cast<const uint8_t *>(mapped.pData);
            for (uint32_t row = 0; row < capture_height; ++row) {
                std::memcpy(raw.data() + static_cast<size_t>(row) * row_bytes,
                            src + static_cast<size_t>(row) * mapped.RowPitch, row_bytes);
            }
            context->Unmap(still_staging.Get(), 0);

            size_t stream_size = 0;
            if (!win_bgra_size(stream_width, stream_height, stream_size)) {
                win_log("[capture] invalid stream size %ux%u for still", stream_width, stream_height);
                post_still_failed(request_id);
                return;
            }
            std::vector<uint8_t> pixels;
            if (capture_width == stream_width && capture_height == stream_height) {
                pixels = std::move(raw);
            } else {
                win_resize_bgra(raw.data(), row_bytes, capture_width, capture_height, stream_width, stream_height,
                                pixels);
            }
            if (pixels.size() != stream_size) {
                win_log("[capture] still resize size mismatch");
                post_still_failed(request_id);
                return;
            }
            if (stop.load()) return;
            std::unique_ptr<WinFrame> frame(new WinFrame());
            frame->width = stream_width;
            frame->height = stream_height;
            frame->pixels = std::move(pixels);
            StHandle handle = win_frame_handle(frame.get());
            frame.release();
            StEvent event{};
            event.kind = ST_EVENT_STILL;
            event.source = request_id;
            event.handle = handle;
            st_queue_post(queue, &event);
        } catch (const std::bad_alloc &) {
            win_log("[capture] still %u: out of memory", request_id);
            post_still_failed(request_id);
        } catch (...) {
            win_log("[capture] still %u failed", request_id);
            post_still_failed(request_id);
        }
    }

    void process_pending_stills() {
        {
            std::lock_guard<std::mutex> lock(still_mutex);
            still_scratch.swap(still_requests);
            still_requests.clear();
        }
        for (uint32_t request_id : still_scratch) {
            if (stop.load()) break;
            uint64_t still_start = st_now_us();
            handle_still(request_id);
            st_perf_record(ST_PERF_CAP_STILL, 0, st_now_us() - still_start);
        }
        still_scratch.clear();
    }

    // 0: keep looping, -1: exit the capture thread.
    int next_frame_step() {
        if (stop.load()) return -1;
        if (!duplication) {
            std::string error;
            if (!recreate_duplication(error)) {
                if (!logged_access_lost) {
                    win_log("[capture] waiting to reacquire desktop duplication: %s", error.c_str());
                    logged_access_lost = true;
                }
                wait_interruptible(ACQUIRE_TIMEOUT_MS);
                return 0;
            }
        }

        ComPtr<IDXGIOutputDuplication> dupl = duplication;
        DXGI_OUTDUPL_FRAME_INFO frame_info{};
        ComPtr<IDXGIResource> resource;
        uint64_t acquire_start = st_now_us();
        HRESULT acquire = dupl->AcquireNextFrame(acquire_timeout_ms(), &frame_info, resource.GetAddressOf());
        if (SUCCEEDED(acquire)) {
            uint64_t acquired_us = st_now_us();
            st_perf_record(ST_PERF_CAP_ACQUIRE, 0, acquired_us - acquire_start);
            record_present(frame_info.LastPresentTime, acquired_us);
        }
        if (FAILED(acquire)) {
            if (acquire == DXGI_ERROR_WAIT_TIMEOUT) return 0;
            if (acquire == DXGI_ERROR_ACCESS_LOST) {
                if (!logged_access_lost) {
                    win_log("[capture] DXGI_ERROR_ACCESS_LOST (mode switch / UAC / lock screen); holding last frame");
                    logged_access_lost = true;
                }
                duplication.Reset();
                wait_interruptible(120);
                return 0;
            }
            char buffer[160];
            std::snprintf(buffer, sizeof(buffer), "AcquireNextFrame failed: 0x%08lX",
                          static_cast<unsigned long>(acquire));
            win_log("[capture] %s", buffer);
            post_capture_failed(buffer);
            return -1;
        }

        uint64_t copy_start = st_now_us();
        raw_dirty.clear();
        cursor_dirty.clear();
        bool shape_changed = false;
        if (shows_cursor) shape_changed = update_pointer(dupl.Get(), frame_info);
        if (shows_cursor) composer.take_cursor_dirty_rects(shape_changed, cursor_dirty);

        bool had_image = frame_info.LastPresentTime.QuadPart != 0;
        bool first_frame = !composer.has_desktop_frame();
        bool image_copied = false;
        if (had_image) {
            if (!read_dirty_and_move_rects(dupl.Get(), frame_info.TotalMetadataBufferSize, raw_dirty)) {
                raw_dirty.clear();
            }
            if (resource && composer.desktop()) {
                ComPtr<ID3D11Texture2D> texture;
                HRESULT hr = resource.As(&texture);
                if (SUCCEEDED(hr) && texture) {
                    bool unknown_image = first_frame || raw_dirty.empty();
                    std::string copy_error;
                    if (composer.update_desktop(texture.Get(), raw_dirty.data(), raw_dirty.size(),
                                                unknown_image, copy_error)) {
                        image_copied = true;
                    } else {
                        win_log("[capture] %s", copy_error.c_str());
                    }
                } else {
                    win_log("[capture] resource cast to ID3D11Texture2D failed: 0x%08lX",
                            static_cast<unsigned long>(hr));
                }
            }
            if (!image_copied) raw_dirty.clear();
        }
        resource.Reset();
        HRESULT release_hr = dupl->ReleaseFrame();
        if (FAILED(release_hr)) {
            win_log("[capture] ReleaseFrame failed: 0x%08lX", static_cast<unsigned long>(release_hr));
        }

        if (!capture_should_emit(composer.has_desktop_frame(), had_image, cursor_dirty.size())) return 0;
        st_perf_record(ST_PERF_CAP_COPY, 0, st_now_us() - copy_start);
        // Decided before the cursor rects join, or a failed read would look like a cursor-only change.
        bool unknown_dirty = first_frame || (had_image && raw_dirty.empty());
        raw_dirty.insert(raw_dirty.end(), cursor_dirty.begin(), cursor_dirty.end());
        if (stop.load()) return -1;

        int slot_index = -1;
        std::string error;
        SlotStatus status = acquire_ring_slot(slot_index, error);
        if (status == SlotStatus::Stopped) return -1;
        if (status == SlotStatus::Failed) {
            win_log("[capture] %s", error.c_str());
            post_capture_failed(error);
            return -1;
        }

        uint64_t cursor_start = st_now_us();
        if (!composer.compose_slot(slot_index, error)) {
            win_log("[capture] %s", error.c_str());
            post_capture_failed(error);
            return -1;
        }
        st_perf_record(ST_PERF_CAP_CURSOR, 0, st_now_us() - cursor_start);
        uint64_t sync_start = st_now_us();
        composer.wait_for_capture_gpu();
        st_perf_record(ST_PERF_CAP_SYNC, 0, st_now_us() - sync_start);

        WinFrame *frame = composer.slot_frame(slot_index);
        if (!frame) {
            win_log("[capture] missing frame for ring slot %d", slot_index);
            post_capture_failed("missing ring frame");
            return -1;
        }
        frame->dirty.clear();
        if (!unknown_dirty) {
            for (const StaleRect &r : raw_dirty) {
                StaleRect scaled;
                if (!dirty_scale(r, capture_width, capture_height, stream_width, stream_height, scaled)) continue;
                StRect out{};
                out.x = scaled.x;
                out.y = scaled.y;
                out.width = scaled.width;
                out.height = scaled.height;
                frame->dirty.push_back(out);
            }
        }

        uint64_t capture_us = st_now_us();
        if (stop.load()) return -1;
        StEvent event{};
        event.kind = ST_EVENT_FRAME;
        event.handle = win_frame_handle(frame);
        event.a = 0;  // Desktop Duplication has no display time.
        event.b = capture_us;
        event.c = st_now_us();
        st_frame_retain(event.handle);
        st_queue_post(queue, &event);
        return 0;
    }

    void run() {
        while (!stop.load()) {
            process_pending_stills();
            if (stop.load()) break;
            if (next_frame_step() < 0) break;
        }
    }
};

static void capture_thread(Capture *capture) {
    WinThreadRole role(ST_THREAD_ROLE_CAPTURE);
    bool ok = false;
    try {
        ok = capture->init();
    } catch (const std::bad_alloc &) {
        win_log("[capture] init: out of memory");
    } catch (...) {
        win_log("[capture] init failed");
    }
    {
        std::lock_guard<std::mutex> lock(capture->init_mutex);
        capture->init_ok = ok;
        capture->init_done = true;
    }
    capture->init_cv.notify_all();
    if (!ok) return;
    try {
        capture->run();
    } catch (const std::bad_alloc &) {
        win_log("[capture] worker: out of memory");
        if (!capture->stop.load()) capture->post_capture_failed("capture worker out of memory");
    } catch (const std::exception &e) {
        win_log("[capture] worker failed: %s", e.what());
        if (!capture->stop.load()) capture->post_capture_failed(e.what());
    } catch (...) {
        win_log("[capture] worker failed");
        if (!capture->stop.load()) capture->post_capture_failed("capture worker failed");
    }
}

}  // namespace

extern "C" {

StHandle st_capture_start(StHandle queue, StHandle display, const StCaptureConfig *config) {
    try {
        if (!config) {
            win_log("[capture] st_capture_start: missing config");
            return 0;
        }
        if (!queue || !display) {
            win_log("[capture] st_capture_start: invalid queue or display");
            return 0;
        }
        if (config->fps == 0) {
            win_log("[capture] st_capture_start: invalid fps %u", config->fps);
            return 0;
        }
        if (config->format != ST_FORMAT_BGRA && config->format != ST_FORMAT_NV12) {
            win_log("[capture] st_capture_start: unsupported format %u", config->format);
            return 0;
        }
        size_t stream_size = 0;
        if (!win_bgra_size(config->width, config->height, stream_size)) {
            win_log("[capture] st_capture_start: invalid stream size %ux%u", config->width, config->height);
            return 0;
        }
        wchar_t name[32] = {};
        if (!win_display_device_name(display, name)) {
            win_log("[capture] st_capture_start: display %llu has no DXGI output name",
                    static_cast<unsigned long long>(display));
            return 0;
        }
        name[31] = 0;
        size_t name_len = 0;
        while (name_len < 32 && name[name_len]) ++name_len;
        if (name_len == 0) {
            win_log("[capture] st_capture_start: empty display device name");
            return 0;
        }
        Capture *capture = new Capture(queue, *config, std::wstring(name, name_len));
        if (!capture->gate || !capture->gate->ok()) {
            win_log("[capture] st_capture_start: CreateEvent failed: %lu",
                    static_cast<unsigned long>(GetLastError()));
            delete capture;
            return 0;
        }
        try {
            capture->thread = std::thread(capture_thread, capture);
        } catch (...) {
            win_log("[capture] st_capture_start: could not start capture thread");
            delete capture;
            return 0;
        }
        bool ok = false;
        {
            std::unique_lock<std::mutex> lock(capture->init_mutex);
            capture->init_cv.wait(lock, [capture] { return capture->init_done; });
            ok = capture->init_ok;
        }
        if (!ok) {
            if (capture->thread.joinable()) capture->thread.join();
            delete capture;
            return 0;
        }
        return static_cast<StHandle>(reinterpret_cast<uintptr_t>(capture));
    } catch (const std::bad_alloc &) {
        win_log("[capture] st_capture_start: out of memory");
        return 0;
    } catch (...) {
        win_log("[capture] st_capture_start failed");
        return 0;
    }
}

void st_capture_still(StHandle handle, uint32_t request_id) {
    Capture *capture = reinterpret_cast<Capture *>(static_cast<uintptr_t>(handle));
    if (!capture) return;
    try {
        {
            std::lock_guard<std::mutex> lock(capture->still_mutex);
            if (capture->stop.load()) return;
            capture->still_requests.push_back(request_id);
            capture->last_still_us.store(st_now_us(), std::memory_order_relaxed);
        }
        if (capture->gate) capture->gate->signal();
    } catch (const std::bad_alloc &) {
        win_log("[capture] st_capture_still: out of memory");
        StEvent event{};
        event.kind = ST_EVENT_STILL;
        event.source = request_id;
        st_queue_post(capture->queue, &event);
    } catch (...) {
        win_log("[capture] st_capture_still failed");
        StEvent event{};
        event.kind = ST_EVENT_STILL;
        event.source = request_id;
        st_queue_post(capture->queue, &event);
    }
}

void st_capture_stop(StHandle handle) {
    try {
        Capture *capture = reinterpret_cast<Capture *>(static_cast<uintptr_t>(handle));
        if (!capture) return;
        capture->stop.store(true);
        if (capture->gate) capture->gate->signal();
        if (capture->thread.joinable()) capture->thread.join();
        delete capture;
    } catch (...) {
        win_log("[capture] st_capture_stop failed");
    }
}

}  // extern "C"
