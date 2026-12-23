// Lossless region GPU path on Direct3D 11 compute (feature level 11_0).
#include "win.h"
#include "color.h"

#include <d3dcompiler.h>

#include <algorithm>
#include <atomic>
#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace {

static void reg_log(const char *format, ...) {
    char text[1024];
    va_list args;
    va_start(args, format);
    int written = std::vsnprintf(text, sizeof(text), format, args);
    va_end(args);
    if (written <= 0) return;
    size_t len = static_cast<size_t>(written) < sizeof(text) ? static_cast<size_t>(written) : sizeof(text) - 1;
    st_log(reinterpret_cast<const uint8_t *>(text), len);
}

static void reg_log_text(const char *label, const char *text, size_t len) {
    if (!text || len == 0) return;
    size_t pos = 0;
    while (pos < len) {
        size_t end = pos;
        while (end < len && text[end] != '\n' && text[end] != '\r' && end - pos < 900) end++;
        size_t chunk = end - pos;
        if (chunk > 0) {
            char line[1024];
            int prefix = std::snprintf(line, sizeof(line), "%s", label);
            if (prefix < 0) prefix = 0;
            if (prefix > 900) prefix = 900;
            size_t copy = chunk < sizeof(line) - static_cast<size_t>(prefix) - 1
                              ? chunk
                              : sizeof(line) - static_cast<size_t>(prefix) - 1;
            std::memcpy(line + prefix, text + pos, copy);
            line[prefix + copy] = 0;
            st_log(reinterpret_cast<const uint8_t *>(line), static_cast<size_t>(prefix) + copy);
        }
        while (end < len && (text[end] == '\n' || text[end] == '\r')) end++;
        if (end == pos) break;
        pos = end;
    }
}

// ---- Shaders --------------------------------------------------------------------------------

static const char kCommonHlsl[] = R"HLSL(
cbuffer RegionParams : register(b0) {
    uint gWidth;
    uint gHeight;
    uint gBlocksX;
    uint gDispatchW;
    uint gDispatchH;
    uint gOriginX;
    uint gOriginY;
    uint gCount;
    int gShiftX;
    int gShiftY;
    uint gLimit;
    uint gRectCount;
    uint gAreaW;
    uint gAreaH;
    uint gPackedBytes;
    uint gPad;
};

static const uint kHashPrimeLo = 0x000001B3u;
static const uint kHashPrimeHi = 0x00000100u;

uint RegionMulHi(uint a, uint b) {
    uint a0 = a & 65535u;
    uint a1 = a >> 16;
    uint b0 = b & 65535u;
    uint b1 = b >> 16;
    uint p0 = a0 * b0;
    uint p1 = a0 * b1;
    uint p2 = a1 * b0;
    uint p3 = a1 * b1;
    uint mid = (p0 >> 16) + (p1 & 65535u) + (p2 & 65535u);
    return p3 + (p1 >> 16) + (p2 >> 16) + (mid >> 16);
}

uint2 RegionHashStep(uint2 h, uint v) {
    uint lo = h.x * kHashPrimeLo;
    uint hi = RegionMulHi(h.x, kHashPrimeLo) + h.x * kHashPrimeHi + h.y * kHashPrimeLo;
    uint next = lo + v;
    uint carry = next < lo ? 1u : 0u;
    return uint2(next, hi + carry);
}

uint RegionPixel(Texture2D<float4> tex, uint2 p) {
    float4 c = tex.Load(int3(int(p.x), int(p.y), 0));
    uint r = (uint)(c.r * 255.0 + 0.5);
    uint g = (uint)(c.g * 255.0 + 0.5);
    uint b = (uint)(c.b * 255.0 + 0.5);
    uint a = (uint)(c.a * 255.0 + 0.5);
    return b | (g << 8) | (r << 16) | (a << 24);
}

uint2 RegionWindowHash(Texture2D<float4> tex, uint2 p) {
    uint first = RegionPixel(tex, p);
    uint2 h = uint2(first, 0u);
    for (uint k = 1u; k < 64u; ++k) {
        uint v = RegionPixel(tex, uint2(p.x + k, p.y));
        h = RegionHashStep(h, v);
    }
    return h;
}
)HLSL";

static const char kDiffHlsl[] = R"HLSL(
Texture2D<float4> gCurrent : register(t0);
Texture2D<float4> gReference : register(t1);
RWStructuredBuffer<uint> gBits : register(u0);

[numthreads(32, 8, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID) {
    uint2 gid = tid.xy;
    if (gid.x >= gWidth || gid.y >= gHeight) return;
    if (RegionPixel(gCurrent, gid) != RegionPixel(gReference, gid)) {
        uint index = gid.y * gBlocksX + (gid.x >> 6);
        InterlockedOr(gBits[index >> 5], 1u << (index & 31u));
    }
}
)HLSL";

static const char kShiftHlsl[] = R"HLSL(
Texture2D<float4> gCurrent : register(t0);
Texture2D<float4> gReference : register(t1);
RWStructuredBuffer<uint> gBits : register(u0);

[numthreads(32, 8, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID) {
    uint2 gid = tid.xy;
    if (gid.x >= gDispatchW || gid.y >= gDispatchH) return;
    uint2 p = uint2(gOriginX, gOriginY) + gid;
    if (p.x >= gWidth || p.y >= gHeight) return;
    int2 s = int2(int(p.x) - gShiftX, int(p.y) - gShiftY);
    bool mismatch = s.x < 0 || s.y < 0 || s.x >= int(gWidth) || s.y >= int(gHeight);
    if (!mismatch) {
        mismatch = RegionPixel(gCurrent, p) != RegionPixel(gReference, uint2((uint)s.x, (uint)s.y));
    }
    if (mismatch) {
        uint index = p.y * gBlocksX + (p.x >> 6);
        InterlockedOr(gBits[index >> 5], 1u << (index & 31u));
    }
}
)HLSL";

static const char kProbeHlsl[] = R"HLSL(
Texture2D<float4> gCurrent : register(t0);
StructuredBuffer<uint2> gPositions : register(t1);
RWStructuredBuffer<uint2> gHashes : register(u0);
RWStructuredBuffer<uint> gUniforms : register(u1);

[numthreads(64, 1, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID) {
    uint i = tid.x;
    if (i >= gCount) return;
    uint2 p = gPositions[i];
    uint first = RegionPixel(gCurrent, p);
    uint isUniform = 1u;
    uint2 h = uint2(first, 0u);
    for (uint k = 1u; k < 64u; ++k) {
        uint v = RegionPixel(gCurrent, uint2(p.x + k, p.y));
        if (v != first) isUniform = 0u;
        h = RegionHashStep(h, v);
    }
    gHashes[i] = h;
    gUniforms[i] = isUniform;
}
)HLSL";

static const char kMatchHlsl[] = R"HLSL(
Texture2D<float4> gReference : register(t0);
StructuredBuffer<uint2> gSortedHashes : register(t1);
RWStructuredBuffer<uint> gOut : register(u0);

bool HashLess(uint2 a, uint2 b) {
    return a.y < b.y || (a.y == b.y && a.x < b.x);
}

[numthreads(32, 8, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID) {
    uint2 gid = tid.xy;
    if (gid.x + 64u > gAreaW || gid.y >= gAreaH) return;
    uint2 p = uint2(gOriginX + gid.x, gOriginY + gid.y);
    uint2 h = RegionWindowHash(gReference, p);
    uint lo = 0u;
    uint hi = gCount;
    while (lo < hi) {
        uint mid = (lo + hi) >> 1;
        if (HashLess(gSortedHashes[mid], h)) {
            lo = mid + 1u;
        } else {
            hi = mid;
        }
    }
    if (lo >= gCount) return;
    uint2 found = gSortedHashes[lo];
    if (found.x != h.x || found.y != h.y) return;
    uint slot = 0u;
    InterlockedAdd(gOut[0], 1u, slot);
    if (slot < gLimit) {
        uint base = 1u + slot * 3u;
        gOut[base] = p.x;
        gOut[base + 1u] = p.y;
        gOut[base + 2u] = lo;
    }
}
)HLSL";

static const char kPackHlsl[] = R"HLSL(
Texture2D<float4> gCurrent : register(t0);

struct PackRect {
    uint x;
    uint y;
    uint w;
    uint h;
    uint start;
    uint pad0;
    uint pad1;
    uint pad2;
};

StructuredBuffer<PackRect> gRects : register(t1);
RWStructuredBuffer<uint> gOut : register(u0);

uint RegionPackedByte(uint byteIndex) {
    uint pixelIndex = byteIndex / 3u;
    uint channel = byteIndex - pixelIndex * 3u;
    uint lo = 0u;
    uint hi = gRectCount;
    while (lo < hi) {
        uint mid = (lo + hi) >> 1;
        if (gRects[mid].start <= pixelIndex) {
            lo = mid + 1u;
        } else {
            hi = mid;
        }
    }
    uint ri = lo - 1u;
    PackRect r = gRects[ri];
    uint local = pixelIndex - r.start;
    uint row = local / r.w;
    uint col = local - row * r.w;
    uint v = RegionPixel(gCurrent, uint2(r.x + col, r.y + row));
    if (channel == 0u) return (v >> 16) & 255u;
    if (channel == 1u) return (v >> 8) & 255u;
    return v & 255u;
}

[numthreads(64, 1, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID) {
    uint word = tid.x;
    uint base = word * 4u;
    if (base >= gPackedBytes) return;
    uint value = 0u;
    for (uint j = 0u; j < 4u; ++j) {
        uint idx = base + j;
        uint b = idx < gPackedBytes ? RegionPackedByte(idx) : 0u;
        value |= b << (j * 8u);
    }
    gOut[word] = value;
}
)HLSL";

struct ShaderBlob {
    std::vector<uint8_t> bytes;
};

struct CompiledShaders {
    bool ok = false;
    std::string error;
    ShaderBlob diff;
    ShaderBlob shift;
    ShaderBlob probe;
    ShaderBlob match;
    ShaderBlob pack;
};

std::once_flag g_shader_once;
CompiledShaders g_shaders;

bool compile_entry(pD3DCompile compile, const char *body, const char *entry, ShaderBlob &out,
                   std::string &error) {
    std::string source = std::string(kCommonHlsl) + body;
    ComPtr<ID3DBlob> code;
    ComPtr<ID3DBlob> messages;
    HRESULT hr = compile(source.data(), source.size(), "regions.hlsl", nullptr, nullptr, entry, "cs_5_0",
                         D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, code.GetAddressOf(), messages.GetAddressOf());
    std::string log;
    if (messages && messages->GetBufferPointer()) {
        const char *text = static_cast<const char *>(messages->GetBufferPointer());
        size_t len = messages->GetBufferSize();
        while (len > 0 && text[len - 1] == '\0') len--;
        log.assign(text, len);
    }
    if (FAILED(hr) || !code) {
        char head[200];
        std::snprintf(head, sizeof(head), "D3DCompile(%s, cs_5_0) failed: 0x%08lX\n", entry,
                      static_cast<unsigned long>(hr));
        error = std::string(head) + log;
        if (log.empty()) error += "no compiler message";
        return false;
    }
    const uint8_t *ptr = static_cast<const uint8_t *>(code->GetBufferPointer());
    out.bytes.assign(ptr, ptr + code->GetBufferSize());
    if (!log.empty()) {
        reg_log("[regions] shader compiler note for %s:", entry);
        reg_log_text("[regions] ", log.c_str(), log.size());
    }
    return true;
}

void init_shaders_once() {
    HMODULE module = LoadLibraryExW(L"d3dcompiler_47.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!module) {
        char buffer[200];
        std::snprintf(buffer, sizeof(buffer), "LoadLibraryExW(d3dcompiler_47.dll) failed: error %lu",
                      static_cast<unsigned long>(GetLastError()));
        g_shaders.error = buffer;
        return;
    }
    FARPROC symbol = GetProcAddress(module, "D3DCompile");
    if (!symbol) {
        g_shaders.error = "GetProcAddress(d3dcompiler_47.dll, D3DCompile) failed";
        FreeLibrary(module);
        return;
    }
    pD3DCompile compile = reinterpret_cast<pD3DCompile>(symbol);
    std::string error;
    bool ok = compile_entry(compile, kDiffHlsl, "CSMain", g_shaders.diff, error) &&
              compile_entry(compile, kShiftHlsl, "CSMain", g_shaders.shift, error) &&
              compile_entry(compile, kProbeHlsl, "CSMain", g_shaders.probe, error) &&
              compile_entry(compile, kMatchHlsl, "CSMain", g_shaders.match, error) &&
              compile_entry(compile, kPackHlsl, "CSMain", g_shaders.pack, error);
    if (!ok) {
        g_shaders.error = error;
        g_shaders.ok = false;
        FreeLibrary(module);
        return;
    }
    g_shaders.ok = true;
}

bool ensure_shaders() {
    std::call_once(g_shader_once, init_shaders_once);
    if (!g_shaders.ok) {
        reg_log("[regions] shader compilation failed:");
        reg_log_text("[regions] ", g_shaders.error.c_str(), g_shaders.error.size());
        return false;
    }
    return true;
}

// ---- Device state ---------------------------------------------------------------------------

std::atomic<bool> g_device_lost_logged{false};

void mark_device_lost(HRESULT hr) {
    if (!g_device_lost_logged.exchange(true)) {
        reg_log("[regions] device removed (0x%08lX); region path disabled", static_cast<unsigned long>(hr));
    }
}

bool dev_warp_enabled() {
    char value[32] = {};
    DWORD n = GetEnvironmentVariableA("SIDETAB_REGIONS_WARP", value, sizeof(value));
    return n == 1 && value[0] == '1';
}

bool adapter_software(IDXGIAdapter1 *adapter) {
    if (!adapter) return true;
    DXGI_ADAPTER_DESC1 desc{};
    if (FAILED(adapter->GetDesc1(&desc))) return true;
    if ((desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0) return true;
    if (desc.VendorId == 0x1414 && desc.DeviceId == 0x008c) return true;
    return false;
}

bool create_device_on_adapter(IDXGIAdapter1 *adapter, ComPtr<ID3D11Device> &device,
                              ComPtr<ID3D11DeviceContext> &context, const char *label) {
    static const D3D_FEATURE_LEVEL levels[1] = {D3D_FEATURE_LEVEL_11_0};
    D3D_FEATURE_LEVEL got = D3D_FEATURE_LEVEL_11_0;
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
    HRESULT hr = D3D11CreateDevice(adapter, D3D_DRIVER_TYPE_UNKNOWN, nullptr, flags, levels, 1,
                                   D3D11_SDK_VERSION, device.ReleaseAndGetAddressOf(), &got,
                                   context.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !device || !context) {
        reg_log("[regions] D3D11CreateDevice(%s) failed: 0x%08lX", label, static_cast<unsigned long>(hr));
        device.Reset();
        context.Reset();
        return false;
    }
    if (got != D3D_FEATURE_LEVEL_11_0) {
        reg_log("[regions] D3D11CreateDevice(%s): wanted feature level 11_0, got 0x%04X", label,
                static_cast<unsigned>(got));
        device.Reset();
        context.Reset();
        return false;
    }
    return true;
}

bool create_warp_device(ComPtr<ID3D11Device> &device, ComPtr<ID3D11DeviceContext> &context) {
    static const D3D_FEATURE_LEVEL levels[1] = {D3D_FEATURE_LEVEL_11_0};
    D3D_FEATURE_LEVEL got = D3D_FEATURE_LEVEL_11_0;
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
    HRESULT hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, flags, levels, 1,
                                   D3D11_SDK_VERSION, device.ReleaseAndGetAddressOf(), &got,
                                   context.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !device || !context) {
        reg_log("[regions] D3D11CreateDevice(WARP) failed: 0x%08lX", static_cast<unsigned long>(hr));
        device.Reset();
        context.Reset();
        return false;
    }
    if (got != D3D_FEATURE_LEVEL_11_0) {
        reg_log("[regions] D3D11CreateDevice(WARP): wanted feature level 11_0, got 0x%04X", static_cast<unsigned>(got));
        device.Reset();
        context.Reset();
        return false;
    }
    return true;
}

bool create_regions_device(ComPtr<ID3D11Device> &device, ComPtr<ID3D11DeviceContext> &context) {
    bool allow_warp = dev_warp_enabled();
    ComPtr<IDXGIAdapter1> display_adapter;
    if (win_display_adapter(display_adapter) && display_adapter) {
        if (!adapter_software(display_adapter.Get())) {
            if (create_device_on_adapter(display_adapter.Get(), device, context, "display adapter")) return true;
        } else if (!allow_warp) {
            reg_log("[regions] display adapter is software; set SIDETAB_REGIONS_WARP=1 to allow WARP");
            return false;
        }
    } else {
        ComPtr<IDXGIFactory1> factory;
        HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
        if (SUCCEEDED(hr) && factory) {
            for (UINT index = 0;; ++index) {
                ComPtr<IDXGIAdapter1> adapter;
                hr = factory->EnumAdapters1(index, adapter.GetAddressOf());
                if (FAILED(hr) || !adapter) break;
                if (adapter_software(adapter.Get())) continue;
                if (create_device_on_adapter(adapter.Get(), device, context, "default hardware adapter")) return true;
                if (!allow_warp) return false;
            }
        } else if (!allow_warp) {
            reg_log("[regions] CreateDXGIFactory1 failed: 0x%08lX", static_cast<unsigned long>(hr));
            return false;
        }
    }
    if (!allow_warp) {
        reg_log("[regions] no hardware adapter available; set SIDETAB_REGIONS_WARP=1 to allow WARP");
        return false;
    }
    if (!create_warp_device(device, context)) return false;
    // A new device works again.
    g_device_lost_logged.store(false);
    return true;
}

// ---- Resources ------------------------------------------------------------------------------

struct OpenedTexture {
    HANDLE handle = nullptr;
    ComPtr<ID3D11Texture2D> texture;
    ComPtr<ID3D11ShaderResourceView> srv;
    uint32_t width = 0;
    uint32_t height = 0;
};

struct RegionParams {
    uint32_t width, height, blocksX, dispatchW;
    uint32_t dispatchH, originX, originY, count;
    int32_t shiftX, shiftY;
    uint32_t limit, rectCount;
    uint32_t areaW, areaH, packedBytes, pad;
};
static_assert(sizeof(RegionParams) == 64, "constant buffer layout");

struct PackRectGpu {
    uint32_t x, y, w, h;
    uint32_t start, pad0, pad1, pad2;
};
static_assert(sizeof(PackRectGpu) == 32, "pack rect layout");

struct Regions {
    uint32_t width = 0;
    uint32_t height = 0;
    uint32_t blocksX = 0;
    uint32_t blocksY = 0;
    uint32_t segmentWords = 0;
    uint32_t paddedWords = 0;
    uint64_t stagingLength = 0;

    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11ComputeShader> csDiff;
    ComPtr<ID3D11ComputeShader> csShift;
    ComPtr<ID3D11ComputeShader> csProbe;
    ComPtr<ID3D11ComputeShader> csMatch;
    ComPtr<ID3D11ComputeShader> csPack;

    ComPtr<ID3D11Texture2D> reference;
    ComPtr<ID3D11ShaderResourceView> referenceSrv;
    ComPtr<ID3D11Texture2D> upload;
    ComPtr<ID3D11ShaderResourceView> uploadSrv;
    ComPtr<ID3D11Texture2D> scratch;
    ComPtr<ID3D11Texture2D> frameStaging;
    uint32_t frameStagingW = 0;
    uint32_t frameStagingH = 0;
    std::vector<uint8_t> resizeBuf;
    std::vector<OpenedTexture> opened;

    ComPtr<ID3D11Buffer> bitsGpu;
    ComPtr<ID3D11Buffer> bitsStaging;
    ComPtr<ID3D11UnorderedAccessView> bitsUav;
    std::vector<uint8_t> bitsZeros;

    ComPtr<ID3D11Buffer> positionsGpu;
    ComPtr<ID3D11ShaderResourceView> positionsSrv;
    ComPtr<ID3D11Buffer> hashesGpu;
    ComPtr<ID3D11UnorderedAccessView> hashesUav;
    ComPtr<ID3D11Buffer> uniformsGpu;
    ComPtr<ID3D11UnorderedAccessView> uniformsUav;
    ComPtr<ID3D11Buffer> probeStaging;

    ComPtr<ID3D11Buffer> sortedGpu;
    ComPtr<ID3D11ShaderResourceView> sortedSrv;

    ComPtr<ID3D11Buffer> matchOut;
    ComPtr<ID3D11UnorderedAccessView> matchOutUav;
    ComPtr<ID3D11Buffer> matchStaging;
    ComPtr<ID3D11Buffer> zero16;

    ComPtr<ID3D11Buffer> rectTable;
    ComPtr<ID3D11ShaderResourceView> rectTableSrv;

    ComPtr<ID3D11Buffer> packOut;
    ComPtr<ID3D11UnorderedAccessView> packOutUav;
    ComPtr<ID3D11Buffer> packStaging;

    ComPtr<ID3D11Buffer> params;
    ComPtr<ID3D11Query> eventQuery;

    bool dead = false;
    std::mutex mutex;
};

enum class GpuWait { Ok, DeviceLost, Error };
enum class FrameResult { Ok, Missing, Unusable, DeviceLost };

bool check_alive(Regions *r) {
    if (r->dead) return false;
    HRESULT reason = r->device->GetDeviceRemovedReason();
    if (FAILED(reason)) {
        r->dead = true;
        mark_device_lost(reason);
        return false;
    }
    return true;
}

bool map_failed(Regions *r, HRESULT hr, const char *what) {
    HRESULT reason = r->device->GetDeviceRemovedReason();
    if (FAILED(reason)) {
        r->dead = true;
        mark_device_lost(reason);
        return false;
    }
    if (hr == DXGI_ERROR_DEVICE_REMOVED || hr == DXGI_ERROR_DEVICE_RESET || hr == DXGI_ERROR_DEVICE_HUNG) {
        r->dead = true;
        mark_device_lost(hr);
        return false;
    }
    reg_log("[regions] %s failed: 0x%08lX", what, static_cast<unsigned long>(hr));
    return false;
}

GpuWait wait_gpu(Regions *r) {
    if (!r->eventQuery) return GpuWait::Error;
    r->context->End(r->eventQuery.Get());
    r->context->Flush();
    uint64_t start = st_now_us();
    for (;;) {
        BOOL done = FALSE;
        HRESULT hr = r->context->GetData(r->eventQuery.Get(), &done, sizeof(done), 0);
        if (FAILED(hr)) {
            HRESULT reason = r->device->GetDeviceRemovedReason();
            if (FAILED(reason)) {
                r->dead = true;
                mark_device_lost(reason);
                return GpuWait::DeviceLost;
            }
            r->dead = true;
            mark_device_lost(hr);
            return GpuWait::DeviceLost;
        }
        if (done) {
            HRESULT reason = r->device->GetDeviceRemovedReason();
            if (FAILED(reason)) {
                r->dead = true;
                mark_device_lost(reason);
                return GpuWait::DeviceLost;
            }
            return GpuWait::Ok;
        }
        uint64_t elapsed = st_now_us() - start;
        if (elapsed > 5000000ull) {
            reg_log("[regions] GPU wait timed out after %llu us", static_cast<unsigned long long>(elapsed));
            return GpuWait::Error;
        }
        if (elapsed >= 200ull) std::this_thread::yield();
    }
}

void clear_cs_state(Regions *r) {
    ID3D11ShaderResourceView *nullSrvs[3] = {nullptr, nullptr, nullptr};
    ID3D11UnorderedAccessView *nullUavs[3] = {nullptr, nullptr, nullptr};
    r->context->CSSetShaderResources(0, 3, nullSrvs);
    r->context->CSSetUnorderedAccessViews(0, 3, nullUavs, nullptr);
    r->context->CSSetShader(nullptr, nullptr, 0);
}

bool update_params(Regions *r, const RegionParams &p) {
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = r->context->Map(r->params.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        map_failed(r, hr, "Map(params)");
        return false;
    }
    std::memcpy(mapped.pData, &p, sizeof(p));
    r->context->Unmap(r->params.Get(), 0);
    return true;
}

bool create_structured_buffer(Regions *r, uint32_t bytes, uint32_t stride, D3D11_USAGE usage, UINT bind,
                              D3D11_CPU_ACCESS_FLAG cpu, ComPtr<ID3D11Buffer> &out, const void *initial = nullptr) {
    if (bytes == 0 || stride == 0 || bytes % stride != 0 || bytes % 16 != 0) {
        reg_log("[regions] invalid structured buffer size %u stride %u", bytes, stride);
        return false;
    }
    D3D11_BUFFER_DESC desc{};
    desc.ByteWidth = bytes;
    desc.Usage = usage;
    desc.BindFlags = bind;
    desc.CPUAccessFlags = cpu;
    desc.MiscFlags = D3D11_RESOURCE_MISC_BUFFER_STRUCTURED;
    desc.StructureByteStride = stride;
    D3D11_SUBRESOURCE_DATA data{};
    data.pSysMem = initial;
    HRESULT hr = r->device->CreateBuffer(&desc, initial ? &data : nullptr, out.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !out) {
        reg_log("[regions] CreateBuffer(%u bytes stride %u) failed: 0x%08lX", bytes, stride,
                static_cast<unsigned long>(hr));
        return false;
    }
    return true;
}

bool create_structured_srv(Regions *r, ID3D11Buffer *buffer, uint32_t elements, ComPtr<ID3D11ShaderResourceView> &out) {
    D3D11_SHADER_RESOURCE_VIEW_DESC desc{};
    desc.Format = DXGI_FORMAT_UNKNOWN;
    desc.ViewDimension = D3D11_SRV_DIMENSION_BUFFER;
    desc.Buffer.FirstElement = 0;
    desc.Buffer.NumElements = elements;
    HRESULT hr = r->device->CreateShaderResourceView(buffer, &desc, out.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !out) {
        reg_log("[regions] CreateShaderResourceView(buffer) failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    return true;
}

bool create_structured_uav(Regions *r, ID3D11Buffer *buffer, uint32_t elements, ComPtr<ID3D11UnorderedAccessView> &out) {
    D3D11_UNORDERED_ACCESS_VIEW_DESC desc{};
    desc.Format = DXGI_FORMAT_UNKNOWN;
    desc.ViewDimension = D3D11_UAV_DIMENSION_BUFFER;
    desc.Buffer.FirstElement = 0;
    desc.Buffer.NumElements = elements;
    desc.Buffer.Flags = 0;
    HRESULT hr = r->device->CreateUnorderedAccessView(buffer, &desc, out.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !out) {
        reg_log("[regions] CreateUnorderedAccessView(buffer) failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    return true;
}

bool create_staging_buffer(Regions *r, uint32_t bytes, ComPtr<ID3D11Buffer> &out) {
    D3D11_BUFFER_DESC desc{};
    desc.ByteWidth = bytes;
    desc.Usage = D3D11_USAGE_STAGING;
    desc.BindFlags = 0;
    desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
    desc.MiscFlags = 0;
    HRESULT hr = r->device->CreateBuffer(&desc, nullptr, out.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !out) {
        reg_log("[regions] CreateBuffer(staging %u bytes) failed: 0x%08lX", bytes, static_cast<unsigned long>(hr));
        return false;
    }
    return true;
}

bool create_compute_shader(Regions *r, const ShaderBlob &blob, ComPtr<ID3D11ComputeShader> &out) {
    HRESULT hr = r->device->CreateComputeShader(blob.bytes.data(), blob.bytes.size(), nullptr,
                                                out.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !out) {
        reg_log("[regions] CreateComputeShader failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    return true;
}

bool ensure_scratch(Regions *r) {
    if (r->scratch) return true;
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = r->width;
    desc.Height = r->height;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.Usage = D3D11_USAGE_DEFAULT;
    HRESULT hr = r->device->CreateTexture2D(&desc, nullptr, r->scratch.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !r->scratch) {
        reg_log("[regions] CreateTexture2D(scratch %ux%u) failed: 0x%08lX", r->width, r->height,
                static_cast<unsigned long>(hr));
        return false;
    }
    return true;
}

bool ensure_frame_staging(Regions *r, uint32_t width, uint32_t height) {
    if (r->frameStaging && r->frameStagingW >= width && r->frameStagingH >= height) return true;
    uint32_t w = width > r->frameStagingW ? width : r->frameStagingW;
    uint32_t h = height > r->frameStagingH ? height : r->frameStagingH;
    if (w == 0 || h == 0) return false;
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = w;
    desc.Height = h;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.Usage = D3D11_USAGE_STAGING;
    desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
    HRESULT hr = r->device->CreateTexture2D(&desc, nullptr, r->frameStaging.ReleaseAndGetAddressOf());
    if (FAILED(hr) || !r->frameStaging) {
        reg_log("[regions] CreateTexture2D(frame staging %ux%u) failed: 0x%08lX", w, h,
                static_cast<unsigned long>(hr));
        return false;
    }
    r->frameStagingW = w;
    r->frameStagingH = h;
    return true;
}

bool upload_canvas(Regions *r, const uint8_t *pixels, size_t stride, FrameResult &result) {
    result = FrameResult::Unusable;
    if (!pixels || stride < static_cast<size_t>(r->width) * 4) {
        reg_log("[regions] frame upload stride is too small");
        return false;
    }
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = r->context->Map(r->upload.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        map_failed(r, hr, "Map(upload)");
        result = r->dead ? FrameResult::DeviceLost : FrameResult::Unusable;
        return false;
    }
    size_t rowBytes = static_cast<size_t>(r->width) * 4;
    if (mapped.RowPitch < rowBytes) {
        r->context->Unmap(r->upload.Get(), 0);
        reg_log("[regions] upload texture pitch %u is smaller than %zu", mapped.RowPitch, rowBytes);
        return false;
    }
    uint8_t *dst = static_cast<uint8_t *>(mapped.pData);
    for (uint32_t row = 0; row < r->height; ++row) {
        std::memcpy(dst + static_cast<size_t>(row) * mapped.RowPitch,
                    pixels + static_cast<size_t>(row) * stride, rowBytes);
    }
    r->context->Unmap(r->upload.Get(), 0);
    result = FrameResult::Ok;
    return true;
}

FrameResult resolve_source(Regions *r, StHandle frame_handle, ID3D11ShaderResourceView **out_srv,
                           ID3D11Texture2D **out_tex) {
    *out_srv = nullptr;
    *out_tex = nullptr;
    WinFrame *frame = win_frame(frame_handle);
    if (!frame) return FrameResult::Missing;
    if (frame->width == 0 || frame->height == 0) {
        reg_log("[regions] frame has zero size");
        return FrameResult::Unusable;
    }
    size_t frameBytes = 0;
    if (!win_bgra_size(frame->width, frame->height, frameBytes)) {
        reg_log("[regions] frame size %ux%u overflows", frame->width, frame->height);
        return FrameResult::Unusable;
    }
    if (frame->texture) {
        if (!frame->shared_handle) {
            reg_log("[regions] frame texture is not shareable");
            return FrameResult::Unusable;
        }
        OpenedTexture *cached = nullptr;
        for (size_t i = 0; i < r->opened.size(); ++i) {
            if (r->opened[i].handle == frame->shared_handle) {
                cached = &r->opened[i];
                break;
            }
        }
        if (!cached) {
            ComPtr<ID3D11Texture2D> texture;
            HRESULT hr = r->device->OpenSharedResource(frame->shared_handle, __uuidof(ID3D11Texture2D),
                                                       reinterpret_cast<void **>(texture.GetAddressOf()));
            if (FAILED(hr) || !texture) {
                r->opened.clear();
                hr = r->device->OpenSharedResource(frame->shared_handle, __uuidof(ID3D11Texture2D),
                                                   reinterpret_cast<void **>(texture.GetAddressOf()));
            }
            if (FAILED(hr) || !texture) {
                HRESULT reason = r->device->GetDeviceRemovedReason();
                if (FAILED(reason)) {
                    r->dead = true;
                    mark_device_lost(reason);
                    return FrameResult::DeviceLost;
                }
                reg_log("[regions] OpenSharedResource failed: 0x%08lX", static_cast<unsigned long>(hr));
                return FrameResult::Unusable;
            }
            D3D11_TEXTURE2D_DESC desc{};
            texture->GetDesc(&desc);
            if (desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM) {
                reg_log("[regions] shared texture format is %u, expected B8G8R8A8_UNORM", static_cast<unsigned>(desc.Format));
                return FrameResult::Unusable;
            }
            if (desc.Width == 0 || desc.Height == 0) {
                reg_log("[regions] shared texture has zero size");
                return FrameResult::Unusable;
            }
            ComPtr<ID3D11ShaderResourceView> srv;
            hr = r->device->CreateShaderResourceView(texture.Get(), nullptr, srv.GetAddressOf());
            if (FAILED(hr) || !srv) {
                reg_log("[regions] CreateShaderResourceView(shared frame) failed: 0x%08lX",
                        static_cast<unsigned long>(hr));
                return FrameResult::Unusable;
            }
            if (r->opened.size() >= 16) r->opened.clear();
            OpenedTexture entry;
            entry.handle = frame->shared_handle;
            entry.texture = texture;
            entry.srv = srv;
            entry.width = desc.Width;
            entry.height = desc.Height;
            r->opened.push_back(entry);
            cached = &r->opened.back();
        }
        if (cached->width == r->width && cached->height == r->height) {
            *out_srv = cached->srv.Get();
            *out_tex = cached->texture.Get();
            return FrameResult::Ok;
        }
        if (!ensure_frame_staging(r, cached->width, cached->height)) {
            HRESULT reason = r->device->GetDeviceRemovedReason();
            if (FAILED(reason)) {
                r->dead = true;
                mark_device_lost(reason);
                return FrameResult::DeviceLost;
            }
            return FrameResult::Unusable;
        }
        D3D11_BOX box{};
        box.left = 0;
        box.top = 0;
        box.front = 0;
        box.right = cached->width;
        box.bottom = cached->height;
        box.back = 1;
        r->context->CopySubresourceRegion(r->frameStaging.Get(), 0, 0, 0, 0, cached->texture.Get(), 0, &box);
        D3D11_MAPPED_SUBRESOURCE mapped{};
        HRESULT hr = r->context->Map(r->frameStaging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
        if (FAILED(hr) || !mapped.pData) {
            map_failed(r, hr, "Map(frame staging)");
            return r->dead ? FrameResult::DeviceLost : FrameResult::Unusable;
        }
        if (mapped.RowPitch < static_cast<size_t>(cached->width) * 4) {
            r->context->Unmap(r->frameStaging.Get(), 0);
            reg_log("[regions] frame staging pitch %u is too small", mapped.RowPitch);
            return FrameResult::Unusable;
        }
        win_resize_bgra(static_cast<const uint8_t *>(mapped.pData), mapped.RowPitch, cached->width,
                        cached->height, r->width, r->height, r->resizeBuf);
        r->context->Unmap(r->frameStaging.Get(), 0);
        size_t expected = static_cast<size_t>(r->width) * static_cast<size_t>(r->height) * 4;
        if (r->resizeBuf.size() != expected) {
            reg_log("[regions] resize %ux%u -> %ux%u failed", cached->width, cached->height, r->width,
                    r->height);
            return FrameResult::Unusable;
        }
        FrameResult upload = FrameResult::Unusable;
        if (!upload_canvas(r, r->resizeBuf.data(), static_cast<size_t>(r->width) * 4, upload)) return upload;
        *out_srv = r->uploadSrv.Get();
        *out_tex = r->upload.Get();
        return FrameResult::Ok;
    }
    if (frame->pixels.size() < frameBytes) {
        reg_log("[regions] CPU frame has %zu bytes, expected %zu", frame->pixels.size(), frameBytes);
        return FrameResult::Unusable;
    }
    FrameResult upload = FrameResult::Unusable;
    if (frame->width == r->width && frame->height == r->height) {
        if (!upload_canvas(r, frame->pixels.data(), static_cast<size_t>(r->width) * 4, upload)) return upload;
    } else {
        win_resize_bgra(frame->pixels.data(), static_cast<size_t>(frame->width) * 4, frame->width, frame->height,
                        r->width, r->height, r->resizeBuf);
        size_t expected = static_cast<size_t>(r->width) * static_cast<size_t>(r->height) * 4;
        if (r->resizeBuf.size() != expected) {
            reg_log("[regions] CPU frame resize %ux%u -> %ux%u failed", frame->width, frame->height, r->width,
                    r->height);
            return FrameResult::Unusable;
        }
        if (!upload_canvas(r, r->resizeBuf.data(), static_cast<size_t>(r->width) * 4, upload)) return upload;
    }
    *out_srv = r->uploadSrv.Get();
    *out_tex = r->upload.Get();
    return FrameResult::Ok;
}

uint32_t segment_mask_remainder(const Regions *r) {
    uint64_t segments = static_cast<uint64_t>(r->height) * static_cast<uint64_t>(r->blocksX);
    return static_cast<uint32_t>(segments & 31u);
}

void write_all_bits(const Regions *r, uint32_t *bits, size_t words) {
    for (size_t i = 0; i < words; ++i) bits[i] = 0xffffffffu;
    uint32_t remainder = segment_mask_remainder(r);
    if (remainder != 0 && words > 0) bits[words - 1] = (1u << remainder) - 1u;
}

void write_zero_bits(uint32_t *bits, size_t words) {
    if (words > 0) std::memset(bits, 0, words * sizeof(uint32_t));
}

void mask_bits(const Regions *r, uint32_t *bits, size_t words) {
    uint32_t remainder = segment_mask_remainder(r);
    if (remainder != 0 && words > 0) bits[words - 1] &= (1u << remainder) - 1u;
}

void copy_buffer_region(Regions *r, ID3D11Buffer *dst, uint32_t dst_offset, ID3D11Buffer *src,
                        uint32_t src_offset, uint32_t bytes) {
    D3D11_BOX box{};
    box.left = src_offset;
    box.top = 0;
    box.front = 0;
    box.right = src_offset + bytes;
    box.bottom = 1;
    box.back = 1;
    r->context->CopySubresourceRegion(dst, 0, dst_offset, 0, 0, src, 0, &box);
}

bool read_bits(Regions *r, uint32_t *out, size_t words) {
    uint32_t bytes = r->paddedWords * 4u;
    copy_buffer_region(r, r->bitsStaging.Get(), 0, r->bitsGpu.Get(), 0, bytes);
    GpuWait waited = wait_gpu(r);
    if (waited != GpuWait::Ok) return false;
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = r->context->Map(r->bitsStaging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        map_failed(r, hr, "Map(bits staging)");
        return false;
    }
    std::memcpy(out, mapped.pData, words * sizeof(uint32_t));
    r->context->Unmap(r->bitsStaging.Get(), 0);
    mask_bits(r, out, words);
    return true;
}

bool validate_copy(const Regions *r, const StBlockCopy *copy) {
    if (!copy || copy->width == 0 || copy->height == 0) return false;
    uint64_t sx = static_cast<uint64_t>(copy->sx) + copy->width;
    uint64_t sy = static_cast<uint64_t>(copy->sy) + copy->height;
    uint64_t dx = static_cast<uint64_t>(copy->dx) + copy->width;
    uint64_t dy = static_cast<uint64_t>(copy->dy) + copy->height;
    return sx <= r->width && sy <= r->height && dx <= r->width && dy <= r->height;
}

bool validate_rect(const Regions *r, const StPixelRect *rect) {
    if (!rect || rect->width == 0 || rect->height == 0) return false;
    uint64_t right = static_cast<uint64_t>(rect->x) + rect->width;
    uint64_t bottom = static_cast<uint64_t>(rect->y) + rect->height;
    return right <= r->width && bottom <= r->height;
}

void copy_rect_to_reference(Regions *r, ID3D11Texture2D *source, const StPixelRect *rect) {
    D3D11_BOX box{};
    box.left = rect->x;
    box.top = rect->y;
    box.front = 0;
    box.right = rect->x + rect->width;
    box.bottom = rect->y + rect->height;
    box.back = 1;
    r->context->CopySubresourceRegion(r->reference.Get(), 0, rect->x, rect->y, 0, source, 0, &box);
}

// CPU frames are already tightly packed BGRA; packing and committing them directly avoids
// emulating the compute shader on WARP, which takes about 200 ms at 2400x1600.
bool pack_cpu_frame(Regions *r, const WinFrame *frame, const StPixelRect *rects, size_t count,
                    const StPixelRect *also_commit, size_t also_count, uint8_t *out, size_t copyLength) {
    const size_t row_bytes = static_cast<size_t>(r->width) * 4u;
    const uint8_t *pixels = frame->pixels.data();
    size_t at = 0;
    for (size_t i = 0; i < count; ++i) {
        const StPixelRect &rect = rects[i];
        for (uint32_t row = 0; row < rect.height; ++row) {
            const uint8_t *src = pixels + static_cast<size_t>(rect.y + row) * row_bytes +
                                 static_cast<size_t>(rect.x) * 4u;
            const size_t bytes = static_cast<size_t>(rect.width) * 3u;
            if (out && copyLength > at) {
                const size_t room = copyLength - at;
                const size_t take = bytes < room ? bytes : room;
                uint8_t *dst = out + at;
                for (size_t col = 0; col < static_cast<size_t>(rect.width); ++col) {
                    const size_t request = col * 3u;
                    if (request >= take) break;
                    if (request < take) dst[request] = src[col * 4u + 2u];
                    if (request + 1u < take) dst[request + 1u] = src[col * 4u + 1u];
                    if (request + 2u < take) dst[request + 2u] = src[col * 4u];
                }
            }
            at += bytes;
        }
    }
    FrameResult upload = FrameResult::Unusable;
    if (!upload_canvas(r, pixels, row_bytes, upload)) return false;
    for (size_t i = 0; i < count; ++i) copy_rect_to_reference(r, r->upload.Get(), &rects[i]);
    for (size_t i = 0; i < also_count; ++i) copy_rect_to_reference(r, r->upload.Get(), &also_commit[i]);
    GpuWait waited = wait_gpu(r);
    if (waited != GpuWait::Ok) {
        if (!r->dead) reg_log("[regions] pack commit failed");
        return false;
    }
    return true;
}

}  // namespace

extern "C" {

StHandle st_regions_new(uint32_t width, uint32_t height) {
    try {
        if (width <= 1 || height <= 1) {
            reg_log("[regions] invalid size %ux%u", width, height);
            return 0;
        }
        uint32_t blocksX = static_cast<uint32_t>((static_cast<uint64_t>(width) + 63u) / 64u);
        uint32_t blocksY = static_cast<uint32_t>((static_cast<uint64_t>(height) + 63u) / 64u);
        uint64_t segments = static_cast<uint64_t>(height) * static_cast<uint64_t>(blocksX);
        uint64_t words = (segments + 31u) / 32u;
        if (words == 0 || words > 0xffffffffull || words > SIZE_MAX / 4u) {
            reg_log("[regions] invalid segment count for %ux%u", width, height);
            return 0;
        }
        uint64_t stagingLength = static_cast<uint64_t>(width) * static_cast<uint64_t>(height) * 3u;
        if (stagingLength == 0 || stagingLength > SIZE_MAX || width > D3D11_REQ_TEXTURE2D_U_OR_V_DIMENSION ||
            height > D3D11_REQ_TEXTURE2D_U_OR_V_DIMENSION) {
            reg_log("[regions] invalid size %ux%u for D3D11", width, height);
            return 0;
        }
        if (stagingLength > 0xffffffffull) {
            reg_log("[regions] staging length %llu is too large", static_cast<unsigned long long>(stagingLength));
            return 0;
        }
        uint64_t segmentBitsLength = words * 4u;
        if (segmentBitsLength < 16u) segmentBitsLength = 16u;
        if (segmentBitsLength > SIZE_MAX) {
            reg_log("[regions] segment bits too large for %ux%u", width, height);
            return 0;
        }
        if (!ensure_shaders()) return 0;

        ComPtr<ID3D11Device> device;
        ComPtr<ID3D11DeviceContext> context;
        if (!create_regions_device(device, context)) return 0;

        std::unique_ptr<Regions> regions(new Regions());
        regions->width = width;
        regions->height = height;
        regions->blocksX = blocksX;
        regions->blocksY = blocksY;
        regions->segmentWords = static_cast<uint32_t>(words);
        regions->paddedWords = static_cast<uint32_t>(words);
        while ((regions->paddedWords * 4u) % 16u != 0) regions->paddedWords++;
        if (regions->paddedWords < 4) regions->paddedWords = 4;
        regions->stagingLength = stagingLength;
        regions->device = device;
        regions->context = context;

        if (!create_compute_shader(regions.get(), g_shaders.diff, regions->csDiff) ||
            !create_compute_shader(regions.get(), g_shaders.shift, regions->csShift) ||
            !create_compute_shader(regions.get(), g_shaders.probe, regions->csProbe) ||
            !create_compute_shader(regions.get(), g_shaders.match, regions->csMatch) ||
            !create_compute_shader(regions.get(), g_shaders.pack, regions->csPack)) {
            return 0;
        }

        D3D11_TEXTURE2D_DESC tex{};
        tex.Width = width;
        tex.Height = height;
        tex.MipLevels = 1;
        tex.ArraySize = 1;
        tex.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        tex.SampleDesc.Count = 1;
        tex.Usage = D3D11_USAGE_DEFAULT;
        tex.BindFlags = D3D11_BIND_SHADER_RESOURCE | D3D11_BIND_RENDER_TARGET;
        HRESULT hr = device->CreateTexture2D(&tex, nullptr, regions->reference.ReleaseAndGetAddressOf());
        if (FAILED(hr) || !regions->reference) {
            reg_log("[regions] CreateTexture2D(reference %ux%u) failed: 0x%08lX", width, height,
                    static_cast<unsigned long>(hr));
            return 0;
        }
        hr = device->CreateShaderResourceView(regions->reference.Get(), nullptr, regions->referenceSrv.GetAddressOf());
        if (FAILED(hr) || !regions->referenceSrv) {
            reg_log("[regions] CreateShaderResourceView(reference) failed: 0x%08lX", static_cast<unsigned long>(hr));
            return 0;
        }
        ComPtr<ID3D11RenderTargetView> rtv;
        hr = device->CreateRenderTargetView(regions->reference.Get(), nullptr, rtv.GetAddressOf());
        if (FAILED(hr) || !rtv) {
            reg_log("[regions] CreateRenderTargetView(reference) failed: 0x%08lX", static_cast<unsigned long>(hr));
            return 0;
        }
        float black[4] = {0.0f, 0.0f, 0.0f, 0.0f};
        context->ClearRenderTargetView(rtv.Get(), black);

        D3D11_TEXTURE2D_DESC uploadDesc = tex;
        uploadDesc.Usage = D3D11_USAGE_DYNAMIC;
        uploadDesc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        uploadDesc.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
        hr = device->CreateTexture2D(&uploadDesc, nullptr, regions->upload.ReleaseAndGetAddressOf());
        if (FAILED(hr) || !regions->upload) {
            reg_log("[regions] CreateTexture2D(upload %ux%u) failed: 0x%08lX", width, height,
                    static_cast<unsigned long>(hr));
            return 0;
        }
        hr = device->CreateShaderResourceView(regions->upload.Get(), nullptr, regions->uploadSrv.GetAddressOf());
        if (FAILED(hr) || !regions->uploadSrv) {
            reg_log("[regions] CreateShaderResourceView(upload) failed: 0x%08lX", static_cast<unsigned long>(hr));
            return 0;
        }

        uint32_t bitsBytes = regions->paddedWords * 4u;
        regions->bitsZeros.assign(bitsBytes, 0);
        if (!create_structured_buffer(regions.get(), bitsBytes, 4, D3D11_USAGE_DEFAULT,
                                      D3D11_BIND_UNORDERED_ACCESS, static_cast<D3D11_CPU_ACCESS_FLAG>(0),
                                      regions->bitsGpu, regions->bitsZeros.data()) ||
            !create_structured_uav(regions.get(), regions->bitsGpu.Get(), regions->paddedWords, regions->bitsUav) ||
            !create_staging_buffer(regions.get(), bitsBytes, regions->bitsStaging)) {
            return 0;
        }

        if (!create_structured_buffer(regions.get(), 512u * 8u, 8, D3D11_USAGE_DYNAMIC,
                                      D3D11_BIND_SHADER_RESOURCE, D3D11_CPU_ACCESS_WRITE,
                                      regions->positionsGpu) ||
            !create_structured_srv(regions.get(), regions->positionsGpu.Get(), 512u, regions->positionsSrv) ||
            !create_structured_buffer(regions.get(), 512u * 8u, 8, D3D11_USAGE_DEFAULT,
                                      D3D11_BIND_UNORDERED_ACCESS, static_cast<D3D11_CPU_ACCESS_FLAG>(0),
                                      regions->hashesGpu) ||
            !create_structured_uav(regions.get(), regions->hashesGpu.Get(), 512u, regions->hashesUav) ||
            !create_structured_buffer(regions.get(), 512u * 4u, 4, D3D11_USAGE_DEFAULT,
                                      D3D11_BIND_UNORDERED_ACCESS, static_cast<D3D11_CPU_ACCESS_FLAG>(0),
                                      regions->uniformsGpu) ||
            !create_structured_uav(regions.get(), regions->uniformsGpu.Get(), 512u, regions->uniformsUav) ||
            !create_staging_buffer(regions.get(), 512u * 8u + 512u * 4u, regions->probeStaging)) {
            return 0;
        }

        if (!create_structured_buffer(regions.get(), 512u * 8u, 8, D3D11_USAGE_DYNAMIC,
                                      D3D11_BIND_SHADER_RESOURCE, D3D11_CPU_ACCESS_WRITE,
                                      regions->sortedGpu) ||
            !create_structured_srv(regions.get(), regions->sortedGpu.Get(), 512u, regions->sortedSrv)) {
            return 0;
        }

        uint32_t matchBytes = (4u + 12u * 65536u + 15u) & ~15u;
        uint32_t matchElements = matchBytes / 4u;
        if (!create_structured_buffer(regions.get(), matchBytes, 4, D3D11_USAGE_DEFAULT,
                                      D3D11_BIND_UNORDERED_ACCESS, static_cast<D3D11_CPU_ACCESS_FLAG>(0),
                                      regions->matchOut) ||
            !create_structured_uav(regions.get(), regions->matchOut.Get(), matchElements, regions->matchOutUav) ||
            !create_staging_buffer(regions.get(), matchBytes, regions->matchStaging)) {
            return 0;
        }
        {
            D3D11_BUFFER_DESC zd{};
            zd.ByteWidth = 16;
            zd.Usage = D3D11_USAGE_DEFAULT;
            zd.BindFlags = 0;
            uint8_t zeros[16] = {};
            D3D11_SUBRESOURCE_DATA zdata{};
            zdata.pSysMem = zeros;
            hr = device->CreateBuffer(&zd, &zdata, regions->zero16.ReleaseAndGetAddressOf());
            if (FAILED(hr) || !regions->zero16) {
                reg_log("[regions] CreateBuffer(zero16) failed: 0x%08lX", static_cast<unsigned long>(hr));
                return 0;
            }
        }

        if (!create_structured_buffer(regions.get(), 65536u * 32u, 32, D3D11_USAGE_DYNAMIC,
                                      D3D11_BIND_SHADER_RESOURCE, D3D11_CPU_ACCESS_WRITE,
                                      regions->rectTable) ||
            !create_structured_srv(regions.get(), regions->rectTable.Get(), 65536u, regions->rectTableSrv)) {
            return 0;
        }

        uint32_t packBytes = static_cast<uint32_t>((stagingLength + 15u) & ~15ull);
        if (!create_structured_buffer(regions.get(), packBytes, 4, D3D11_USAGE_DEFAULT,
                                      D3D11_BIND_UNORDERED_ACCESS, static_cast<D3D11_CPU_ACCESS_FLAG>(0),
                                      regions->packOut) ||
            !create_structured_uav(regions.get(), regions->packOut.Get(), packBytes / 4u, regions->packOutUav) ||
            !create_staging_buffer(regions.get(), packBytes, regions->packStaging)) {
            return 0;
        }

        {
            D3D11_BUFFER_DESC cd{};
            cd.ByteWidth = sizeof(RegionParams);
            cd.Usage = D3D11_USAGE_DYNAMIC;
            cd.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
            cd.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
            hr = device->CreateBuffer(&cd, nullptr, regions->params.ReleaseAndGetAddressOf());
            if (FAILED(hr) || !regions->params) {
                reg_log("[regions] CreateBuffer(params) failed: 0x%08lX", static_cast<unsigned long>(hr));
                return 0;
            }
            D3D11_QUERY_DESC qd{};
            qd.Query = D3D11_QUERY_EVENT;
            hr = device->CreateQuery(&qd, regions->eventQuery.ReleaseAndGetAddressOf());
            if (FAILED(hr) || !regions->eventQuery) {
                reg_log("[regions] CreateQuery(event) failed: 0x%08lX", static_cast<unsigned long>(hr));
                return 0;
            }
        }

        g_device_lost_logged.store(false);
        return static_cast<StHandle>(reinterpret_cast<uintptr_t>(regions.release()));
    } catch (const std::bad_alloc &) {
        reg_log("[regions] st_regions_new: out of memory");
        return 0;
    } catch (...) {
        reg_log("[regions] st_regions_new failed");
        return 0;
    }
}

void st_regions_free(StHandle handle) {
    if (!handle) return;
    Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
    delete r;
}

int32_t st_regions_changed(StHandle handle, StHandle frame, uint32_t *bits, size_t words) {
    try {
        if (!handle) {
            reg_log("[regions] changed with null handle");
            return 0;
        }
        Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
        std::lock_guard<std::mutex> lock(r->mutex);
        uint32_t needed = r->segmentWords;
        if (!bits) {
            reg_log("[regions] changed with null bits");
            return 0;
        }
        if (words < needed) return static_cast<int32_t>(needed);
        if (!check_alive(r)) return 0;
        if (!frame) {
            reg_log("[regions] changed with null frame");
            write_all_bits(r, bits, needed);
            return static_cast<int32_t>(needed);
        }
        ID3D11ShaderResourceView *sourceSrv = nullptr;
        ID3D11Texture2D *sourceTex = nullptr;
        FrameResult resolved = resolve_source(r, frame, &sourceSrv, &sourceTex);
        if (resolved == FrameResult::DeviceLost) return 0;
        if (resolved != FrameResult::Ok) {
            reg_log("[regions] frame has no usable texture for %ux%u", r->width, r->height);
            write_all_bits(r, bits, needed);
            return static_cast<int32_t>(needed);
        }
        r->context->UpdateSubresource(r->bitsGpu.Get(), 0, nullptr, r->bitsZeros.data(), 0, 0);
        RegionParams p{};
        p.width = r->width;
        p.height = r->height;
        p.blocksX = r->blocksX;
        if (!update_params(r, p)) {
            if (r->dead) return 0;
            write_all_bits(r, bits, needed);
            return static_cast<int32_t>(needed);
        }
        r->context->CSSetShader(r->csDiff.Get(), nullptr, 0);
        r->context->CSSetConstantBuffers(0, 1, r->params.GetAddressOf());
        r->context->CSSetShaderResources(0, 1, &sourceSrv);
        ID3D11ShaderResourceView *refSrv = r->referenceSrv.Get();
        r->context->CSSetShaderResources(1, 1, &refSrv);
        ID3D11UnorderedAccessView *bitsUav = r->bitsUav.Get();
        r->context->CSSetUnorderedAccessViews(0, 1, &bitsUav, nullptr);
        r->context->Dispatch((r->width + 31u) / 32u, (r->height + 7u) / 8u, 1);
        clear_cs_state(r);
        if (!read_bits(r, bits, needed)) {
            if (r->dead) return 0;
            reg_log("[regions] changed failed");
            write_all_bits(r, bits, needed);
            return static_cast<int32_t>(needed);
        }
        return static_cast<int32_t>(needed);
    } catch (...) {
        reg_log("[regions] st_regions_changed failed");
        return 0;
    }
}

int32_t st_regions_shift_mismatch(StHandle handle, StHandle frame, int32_t dx, int32_t dy,
                                 const StPixelRect *area, uint32_t *bits, size_t words) {
    try {
        if (!handle) {
            reg_log("[regions] shift_mismatch with null handle");
            return 0;
        }
        Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
        std::lock_guard<std::mutex> lock(r->mutex);
        uint32_t needed = r->segmentWords;
        if (!bits) {
            reg_log("[regions] shift_mismatch with null bits");
            return 0;
        }
        if (!area) {
            reg_log("[regions] shift_mismatch with null area");
            return 0;
        }
        if (words < needed) return static_cast<int32_t>(needed);
        if (area->width == 0 || area->height == 0) {
            write_zero_bits(bits, needed);
            return static_cast<int32_t>(needed);
        }
        if (!check_alive(r)) return 0;
        ID3D11ShaderResourceView *sourceSrv = nullptr;
        ID3D11Texture2D *sourceTex = nullptr;
        FrameResult resolved = resolve_source(r, frame, &sourceSrv, &sourceTex);
        if (resolved == FrameResult::DeviceLost) return 0;
        if (resolved != FrameResult::Ok) {
            reg_log("[regions] frame has no usable texture for %ux%u", r->width, r->height);
            write_all_bits(r, bits, needed);
            return static_cast<int32_t>(needed);
        }
        uint32_t dispatchWidth = 0;
        uint32_t dispatchHeight = 0;
        if (area->x < r->width && area->y < r->height) {
            uint64_t availableWidth = static_cast<uint64_t>(r->width) - area->x;
            uint64_t availableHeight = static_cast<uint64_t>(r->height) - area->y;
            dispatchWidth = area->width < availableWidth ? area->width : static_cast<uint32_t>(availableWidth);
            dispatchHeight = area->height < availableHeight ? area->height : static_cast<uint32_t>(availableHeight);
        }
        if (dispatchWidth == 0 || dispatchHeight == 0) {
            write_zero_bits(bits, needed);
            return static_cast<int32_t>(needed);
        }
        r->context->UpdateSubresource(r->bitsGpu.Get(), 0, nullptr, r->bitsZeros.data(), 0, 0);
        RegionParams p{};
        p.width = r->width;
        p.height = r->height;
        p.blocksX = r->blocksX;
        p.dispatchW = dispatchWidth;
        p.dispatchH = dispatchHeight;
        p.originX = area->x;
        p.originY = area->y;
        p.shiftX = dx;
        p.shiftY = dy;
        if (!update_params(r, p)) {
            if (r->dead) return 0;
            write_all_bits(r, bits, needed);
            return static_cast<int32_t>(needed);
        }
        r->context->CSSetShader(r->csShift.Get(), nullptr, 0);
        r->context->CSSetConstantBuffers(0, 1, r->params.GetAddressOf());
        r->context->CSSetShaderResources(0, 1, &sourceSrv);
        ID3D11ShaderResourceView *refSrv = r->referenceSrv.Get();
        r->context->CSSetShaderResources(1, 1, &refSrv);
        ID3D11UnorderedAccessView *bitsUav = r->bitsUav.Get();
        r->context->CSSetUnorderedAccessViews(0, 1, &bitsUav, nullptr);
        r->context->Dispatch((dispatchWidth + 31u) / 32u, (dispatchHeight + 7u) / 8u, 1);
        clear_cs_state(r);
        copy_buffer_region(r, r->bitsStaging.Get(), 0, r->bitsGpu.Get(), 0, r->paddedWords * 4u);
        GpuWait waited = wait_gpu(r);
        if (waited != GpuWait::Ok) {
            if (waited == GpuWait::DeviceLost || r->dead) return 0;
            reg_log("[regions] shift_mismatch failed");
            write_all_bits(r, bits, needed);
            return static_cast<int32_t>(needed);
        }
        D3D11_MAPPED_SUBRESOURCE mapped{};
        HRESULT hr = r->context->Map(r->bitsStaging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
        if (FAILED(hr) || !mapped.pData) {
            map_failed(r, hr, "Map(bits staging)");
            if (r->dead) return 0;
            write_all_bits(r, bits, needed);
            return static_cast<int32_t>(needed);
        }
        std::memcpy(bits, mapped.pData, needed * sizeof(uint32_t));
        r->context->Unmap(r->bitsStaging.Get(), 0);
        mask_bits(r, bits, needed);
        return static_cast<int32_t>(needed);
    } catch (...) {
        reg_log("[regions] st_regions_shift_mismatch failed");
        return 0;
    }
}

int32_t st_regions_probe_hashes(StHandle handle, StHandle frame, const StPoint *points, size_t count,
                                uint64_t *hashes, size_t hash_cap, uint32_t *uniform, size_t uniform_cap) {
    try {
        if (!handle) {
            reg_log("[regions] probe_hashes with null handle");
            return 0;
        }
        Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
        std::lock_guard<std::mutex> lock(r->mutex);
        if (count == 0) return 0;
        if (count > 512) {
            reg_log("[regions] probe count %zu exceeds 512", count);
            return 0;
        }
        if (hash_cap < count || uniform_cap < count) return static_cast<int32_t>(count);
        if (!points || !hashes || !uniform) {
            reg_log("[regions] probe_hashes with null buffer");
            return 0;
        }
        for (size_t i = 0; i < count; ++i) {
            uint64_t x = points[i].x;
            if (x + 64u > r->width || points[i].y >= r->height) {
                reg_log("[regions] probe %zu at %u,%u outside %ux%u", i, points[i].x, points[i].y, r->width,
                        r->height);
                return 0;
            }
        }
        if (!check_alive(r)) return 0;
        ID3D11ShaderResourceView *sourceSrv = nullptr;
        ID3D11Texture2D *sourceTex = nullptr;
        FrameResult resolved = resolve_source(r, frame, &sourceSrv, &sourceTex);
        if (resolved != FrameResult::Ok) {
            if (resolved != FrameResult::DeviceLost) {
                reg_log("[regions] frame has no usable texture for %ux%u", r->width, r->height);
            }
            return 0;
        }
        D3D11_MAPPED_SUBRESOURCE mapped{};
        HRESULT hr = r->context->Map(r->positionsGpu.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &mapped);
        if (FAILED(hr) || !mapped.pData) {
            map_failed(r, hr, "Map(positions)");
            return 0;
        }
        uint8_t *positions = static_cast<uint8_t *>(mapped.pData);
        for (size_t i = 0; i < count; ++i) {
            uint32_t pair[2] = {points[i].x, points[i].y};
            std::memcpy(positions + i * 8, pair, sizeof(pair));
        }
        r->context->Unmap(r->positionsGpu.Get(), 0);
        RegionParams p{};
        p.count = static_cast<uint32_t>(count);
        if (!update_params(r, p)) return 0;
        r->context->CSSetShader(r->csProbe.Get(), nullptr, 0);
        r->context->CSSetConstantBuffers(0, 1, r->params.GetAddressOf());
        r->context->CSSetShaderResources(0, 1, &sourceSrv);
        ID3D11ShaderResourceView *positionsSrv = r->positionsSrv.Get();
        r->context->CSSetShaderResources(1, 1, &positionsSrv);
        ID3D11UnorderedAccessView *uavs[2] = {r->hashesUav.Get(), r->uniformsUav.Get()};
        r->context->CSSetUnorderedAccessViews(0, 2, uavs, nullptr);
        r->context->Dispatch((static_cast<uint32_t>(count) + 63u) / 64u, 1, 1);
        clear_cs_state(r);
        uint32_t hashBytes = static_cast<uint32_t>((count * 8u + 15u) & ~15ull);
        uint32_t uniformOffset = hashBytes;
        uint32_t uniformBytes = static_cast<uint32_t>((count * 4u + 15u) & ~15ull);
        copy_buffer_region(r, r->probeStaging.Get(), 0, r->hashesGpu.Get(), 0, hashBytes);
        copy_buffer_region(r, r->probeStaging.Get(), uniformOffset, r->uniformsGpu.Get(), 0, uniformBytes);
        GpuWait waited = wait_gpu(r);
        if (waited != GpuWait::Ok) return 0;
        hr = r->context->Map(r->probeStaging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
        if (FAILED(hr) || !mapped.pData) {
            map_failed(r, hr, "Map(probe staging)");
            return 0;
        }
        const uint8_t *bytes = static_cast<const uint8_t *>(mapped.pData);
        std::memcpy(hashes, bytes, count * sizeof(uint64_t));
        std::memcpy(uniform, bytes + uniformOffset, count * sizeof(uint32_t));
        r->context->Unmap(r->probeStaging.Get(), 0);
        return static_cast<int32_t>(count);
    } catch (...) {
        reg_log("[regions] st_regions_probe_hashes failed");
        return 0;
    }
}

int64_t st_regions_reference_matches(StHandle handle, const uint64_t *sorted_hashes, size_t count,
                                     const StPixelRect *area, StMatch *out, size_t cap) {
    try {
        if (!handle) {
            reg_log("[regions] reference_matches with null handle");
            return -1;
        }
        Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
        std::lock_guard<std::mutex> lock(r->mutex);
        if (!area) {
            reg_log("[regions] reference_matches with null area");
            return -1;
        }
        if (count > 0 && !sorted_hashes) {
            reg_log("[regions] reference_matches with null hashes");
            return -1;
        }
        if (cap > 0 && !out) {
            reg_log("[regions] reference_matches with null output");
            return -1;
        }
        if (count > 512) {
            reg_log("[regions] reference_matches hash count %zu exceeds 512", count);
            return -1;
        }
        if (count == 0 || area->width < 64 || area->height == 0) return 0;
        if (area->x >= r->width || area->y >= r->height) return 0;
        uint64_t availableWidth = static_cast<uint64_t>(r->width) - area->x;
        uint64_t availableHeight = static_cast<uint64_t>(r->height) - area->y;
        uint32_t areaWidth = area->width < availableWidth ? area->width : static_cast<uint32_t>(availableWidth);
        uint32_t areaHeight = area->height < availableHeight ? area->height : static_cast<uint32_t>(availableHeight);
        if (areaWidth < 64 || areaHeight == 0) return 0;
        if (!check_alive(r)) return -1;

        D3D11_MAPPED_SUBRESOURCE mapped{};
        HRESULT hr = r->context->Map(r->sortedGpu.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &mapped);
        if (FAILED(hr) || !mapped.pData) {
            map_failed(r, hr, "Map(sorted hashes)");
            return -1;
        }
        uint8_t *sorted = static_cast<uint8_t *>(mapped.pData);
        for (size_t i = 0; i < count; ++i) {
            uint32_t pair[2] = {static_cast<uint32_t>(sorted_hashes[i] & 0xffffffffu),
                                static_cast<uint32_t>(sorted_hashes[i] >> 32)};
            std::memcpy(sorted + i * 8, pair, sizeof(pair));
        }
        r->context->Unmap(r->sortedGpu.Get(), 0);
        copy_buffer_region(r, r->matchOut.Get(), 0, r->zero16.Get(), 0, 16);
        uint32_t limit = cap > 65536 ? 65536u : static_cast<uint32_t>(cap);
        RegionParams p{};
        p.count = static_cast<uint32_t>(count);
        p.originX = area->x;
        p.originY = area->y;
        p.areaW = areaWidth;
        p.areaH = areaHeight;
        p.limit = limit;
        if (!update_params(r, p)) return -1;
        r->context->CSSetShader(r->csMatch.Get(), nullptr, 0);
        r->context->CSSetConstantBuffers(0, 1, r->params.GetAddressOf());
        ID3D11ShaderResourceView *refSrv = r->referenceSrv.Get();
        r->context->CSSetShaderResources(0, 1, &refSrv);
        ID3D11ShaderResourceView *sortedSrv = r->sortedSrv.Get();
        r->context->CSSetShaderResources(1, 1, &sortedSrv);
        ID3D11UnorderedAccessView *matchUav = r->matchOutUav.Get();
        r->context->CSSetUnorderedAccessViews(0, 1, &matchUav, nullptr);
        r->context->Dispatch((areaWidth + 31u) / 32u, (areaHeight + 7u) / 8u, 1);
        clear_cs_state(r);
        uint32_t copyBytes = (4u + 12u * limit + 15u) & ~15u;
        copy_buffer_region(r, r->matchStaging.Get(), 0, r->matchOut.Get(), 0, copyBytes);
        GpuWait waited = wait_gpu(r);
        if (waited != GpuWait::Ok) return -1;
        hr = r->context->Map(r->matchStaging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
        if (FAILED(hr) || !mapped.pData) {
            map_failed(r, hr, "Map(match staging)");
            return -1;
        }
        const uint32_t *values = static_cast<const uint32_t *>(mapped.pData);
        uint32_t total = values[0];
        uint32_t stored = total < limit ? total : limit;
        for (uint32_t i = 0; i < stored; ++i) {
            out[i].x = static_cast<int32_t>(values[1u + 3u * i]);
            out[i].y = static_cast<int32_t>(values[1u + 3u * i + 1u]);
            out[i].probe = static_cast<int32_t>(values[1u + 3u * i + 2u]);
        }
        r->context->Unmap(r->matchStaging.Get(), 0);
        return static_cast<int64_t>(total);
    } catch (...) {
        reg_log("[regions] st_regions_reference_matches failed");
        return -1;
    }
}

int32_t st_regions_apply_copies(StHandle handle, const StBlockCopy *copies, size_t count) {
    try {
        if (!handle) {
            reg_log("[regions] apply_copies with null handle");
            return 0;
        }
        Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
        std::lock_guard<std::mutex> lock(r->mutex);
        if (count == 0) return 1;
        if (!copies) {
            reg_log("[regions] apply_copies with null copies");
            return 0;
        }
        if (count > 65536) {
            reg_log("[regions] apply_copies count %zu too large", count);
            return 0;
        }
        for (size_t i = 0; i < count; ++i) {
            if (!validate_copy(r, &copies[i])) {
                if (copies[i].width == 0 || copies[i].height == 0) {
                    reg_log("[regions] copy %zu has zero size", i);
                } else {
                    reg_log("[regions] copy %zu outside %ux%u", i, r->width, r->height);
                }
                return 0;
            }
        }
        if (!check_alive(r)) return 0;
        if (!ensure_scratch(r)) return 0;
        for (size_t i = 0; i < count; ++i) {
            const StBlockCopy *c = &copies[i];
            D3D11_BOX box{};
            box.left = c->sx;
            box.top = c->sy;
            box.front = 0;
            box.right = c->sx + c->width;
            box.bottom = c->sy + c->height;
            box.back = 1;
            r->context->CopySubresourceRegion(r->scratch.Get(), 0, c->sx, c->sy, 0, r->reference.Get(), 0, &box);
        }
        for (size_t i = 0; i < count; ++i) {
            const StBlockCopy *c = &copies[i];
            D3D11_BOX box{};
            box.left = c->sx;
            box.top = c->sy;
            box.front = 0;
            box.right = c->sx + c->width;
            box.bottom = c->sy + c->height;
            box.back = 1;
            r->context->CopySubresourceRegion(r->reference.Get(), 0, c->dx, c->dy, 0, r->scratch.Get(), 0, &box);
        }
        GpuWait waited = wait_gpu(r);
        if (waited != GpuWait::Ok) {
            if (!r->dead) reg_log("[regions] apply_copies failed");
            return 0;
        }
        return 1;
    } catch (...) {
        reg_log("[regions] st_regions_apply_copies failed");
        return 0;
    }
}

size_t st_regions_pack(StHandle handle, StHandle frame, const StPixelRect *rects, size_t count,
                       const StPixelRect *also_commit, size_t also_count, uint8_t *out, size_t cap) {
    try {
        if (!handle) {
            reg_log("[regions] pack with null handle");
            return 0;
        }
        Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
        std::lock_guard<std::mutex> lock(r->mutex);
        if (!frame) {
            reg_log("[regions] pack with null frame");
            return 0;
        }
        if ((count > 0 && !rects) || (also_count > 0 && !also_commit)) {
            reg_log("[regions] pack with null rects");
            return 0;
        }
        if (cap > 0 && !out) {
            reg_log("[regions] pack with null output");
            return 0;
        }
        if (count > 65536 || also_count > 65536) {
            reg_log("[regions] pack rect count too large");
            return 0;
        }
        uint64_t packedBytes = 0;
        for (size_t i = 0; i < count; ++i) {
            if (!validate_rect(r, &rects[i])) {
                reg_log("[regions] pack rect %zu outside %ux%u", i, r->width, r->height);
                return 0;
            }
            uint64_t bytes = static_cast<uint64_t>(rects[i].width) * rects[i].height * 3u;
            if (bytes > 0xffffffffull || packedBytes > 0xffffffffull - bytes ||
                packedBytes + bytes > r->stagingLength) {
                reg_log("[regions] packed bytes exceed staging buffer");
                return 0;
            }
            packedBytes += bytes;
        }
        for (size_t i = 0; i < also_count; ++i) {
            if (!validate_rect(r, &also_commit[i])) {
                reg_log("[regions] pack also_commit rect %zu outside %ux%u", i, r->width, r->height);
                return 0;
            }
        }
        if (!check_alive(r)) return 0;
        WinFrame *source_frame = win_frame(frame);
        if (source_frame && !source_frame->texture &&
            source_frame->width == r->width && source_frame->height == r->height &&
            source_frame->pixels.size() >= static_cast<size_t>(r->width) * r->height * 4u) {
            size_t copyLength = 0;
            if (packedBytes > 0 && out && cap > 0) {
                copyLength = static_cast<size_t>(packedBytes < cap ? packedBytes : cap);
            }
            if (!pack_cpu_frame(r, source_frame, rects, count, also_commit, also_count, out, copyLength)) {
                return 0;
            }
            return static_cast<size_t>(packedBytes);
        }
        ID3D11ShaderResourceView *sourceSrv = nullptr;
        ID3D11Texture2D *sourceTex = nullptr;
        FrameResult resolved = resolve_source(r, frame, &sourceSrv, &sourceTex);
        if (resolved != FrameResult::Ok) {
            if (resolved != FrameResult::DeviceLost) {
                reg_log("[regions] frame has no usable texture for %ux%u", r->width, r->height);
            }
            return 0;
        }
        size_t copyLength = 0;
        if (packedBytes > 0 && out && cap > 0) {
            copyLength = static_cast<size_t>(packedBytes < cap ? packedBytes : cap);
        }
        if (count > 0) {
            D3D11_MAPPED_SUBRESOURCE mapped{};
            HRESULT hr = r->context->Map(r->rectTable.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &mapped);
            if (FAILED(hr) || !mapped.pData) {
                map_failed(r, hr, "Map(rect table)");
                return 0;
            }
            PackRectGpu *table = static_cast<PackRectGpu *>(mapped.pData);
            uint32_t startPixel = 0;
            for (size_t i = 0; i < count; ++i) {
                PackRectGpu &entry = table[i];
                entry.x = rects[i].x;
                entry.y = rects[i].y;
                entry.w = rects[i].width;
                entry.h = rects[i].height;
                entry.start = startPixel;
                entry.pad0 = 0;
                entry.pad1 = 0;
                entry.pad2 = 0;
                startPixel += rects[i].width * rects[i].height;
            }
            r->context->Unmap(r->rectTable.Get(), 0);
            RegionParams p{};
            p.packedBytes = static_cast<uint32_t>(packedBytes);
            p.rectCount = static_cast<uint32_t>(count);
            if (!update_params(r, p)) return 0;
            r->context->CSSetShader(r->csPack.Get(), nullptr, 0);
            r->context->CSSetConstantBuffers(0, 1, r->params.GetAddressOf());
            r->context->CSSetShaderResources(0, 1, &sourceSrv);
            ID3D11ShaderResourceView *rectSrv = r->rectTableSrv.Get();
            r->context->CSSetShaderResources(1, 1, &rectSrv);
            ID3D11UnorderedAccessView *packUav = r->packOutUav.Get();
            r->context->CSSetUnorderedAccessViews(0, 1, &packUav, nullptr);
            uint32_t wordCount = static_cast<uint32_t>((packedBytes + 3u) / 4u);
            r->context->Dispatch((wordCount + 63u) / 64u, 1, 1);
            clear_cs_state(r);
        }
        for (size_t i = 0; i < count; ++i) copy_rect_to_reference(r, sourceTex, &rects[i]);
        for (size_t i = 0; i < also_count; ++i) copy_rect_to_reference(r, sourceTex, &also_commit[i]);
        uint32_t copyBytes = 0;
        if (copyLength > 0) {
            copyBytes = static_cast<uint32_t>((copyLength + 15u) & ~15ull);
            copy_buffer_region(r, r->packStaging.Get(), 0, r->packOut.Get(), 0, copyBytes);
        }
        GpuWait waited = wait_gpu(r);
        if (waited != GpuWait::Ok) {
            if (!r->dead) reg_log("[regions] pack failed");
            return 0;
        }
        if (copyLength > 0) {
            D3D11_MAPPED_SUBRESOURCE mapped{};
            HRESULT hr = r->context->Map(r->packStaging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
            if (FAILED(hr) || !mapped.pData) {
                map_failed(r, hr, "Map(pack staging)");
                return 0;
            }
            std::memcpy(out, mapped.pData, copyLength);
            r->context->Unmap(r->packStaging.Get(), 0);
        }
        return static_cast<size_t>(packedBytes);
    } catch (...) {
        reg_log("[regions] st_regions_pack failed");
        return 0;
    }
}

int32_t st_regions_commit(StHandle handle, StHandle frame, const StPixelRect *rects, size_t count) {
    try {
        if (!handle) {
            reg_log("[regions] commit with null handle");
            return 0;
        }
        Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
        std::lock_guard<std::mutex> lock(r->mutex);
        if (count == 0) return 1;
        if (!frame) {
            reg_log("[regions] commit with null frame");
            return 0;
        }
        if (!rects) {
            reg_log("[regions] commit with null rects");
            return 0;
        }
        if (count > 65536) {
            reg_log("[regions] commit rect count too large");
            return 0;
        }
        for (size_t i = 0; i < count; ++i) {
            if (!validate_rect(r, &rects[i])) {
                reg_log("[regions] commit rect %zu outside %ux%u", i, r->width, r->height);
                return 0;
            }
        }
        if (!check_alive(r)) return 0;
        ID3D11ShaderResourceView *sourceSrv = nullptr;
        ID3D11Texture2D *sourceTex = nullptr;
        FrameResult resolved = resolve_source(r, frame, &sourceSrv, &sourceTex);
        if (resolved != FrameResult::Ok) {
            if (resolved != FrameResult::DeviceLost) {
                reg_log("[regions] frame has no usable texture for %ux%u", r->width, r->height);
            }
            return 0;
        }
        for (size_t i = 0; i < count; ++i) copy_rect_to_reference(r, sourceTex, &rects[i]);
        GpuWait waited = wait_gpu(r);
        if (waited != GpuWait::Ok) {
            if (!r->dead) reg_log("[regions] commit failed");
            return 0;
        }
        return 1;
    } catch (...) {
        reg_log("[regions] st_regions_commit failed");
        return 0;
    }
}

int32_t st_regions_changed_commit(StHandle handle, StHandle frame, uint32_t *bits, size_t words) {
    try {
        if (!handle) {
            reg_log("[regions] changed_commit with null handle");
            return 0;
        }
        Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
        uint32_t blocksX = r->blocksX;
        uint32_t blocksY = r->blocksY;
        uint32_t width = r->width;
        uint32_t height = r->height;
        uint64_t cells = static_cast<uint64_t>(blocksX) * blocksY;
        uint32_t needed = static_cast<uint32_t>((cells + 31u) / 32u);
        if (!bits) {
            reg_log("[regions] changed_commit with null bits");
            return 0;
        }
        if (words < needed) return static_cast<int32_t>(needed);
        std::vector<uint32_t> segments(r->segmentWords);
        int32_t got = st_regions_changed(handle, frame, segments.data(), segments.size());
        if (got != static_cast<int32_t>(segments.size())) {
            for (uint32_t i = 0; i < needed; ++i) bits[i] = UINT32_MAX;
            return static_cast<int32_t>(needed);
        }
        for (uint32_t i = 0; i < needed; ++i) bits[i] = 0;
        std::vector<StPixelRect> rects;
        for (uint32_t row = 0; row < blocksY; ++row) {
            for (uint32_t col = 0; col < blocksX; ++col) {
                bool changed = false;
                uint32_t y0 = row * 64u;
                uint32_t y1 = std::min(height, y0 + 64u);
                for (uint32_t y = y0; y < y1; ++y) {
                    uint32_t idx = y * blocksX + col;
                    if (segments[idx >> 5] & (1u << (idx & 31u))) { changed = true; break; }
                }
                if (!changed) continue;
                uint32_t block = row * blocksX + col;
                bits[block >> 5] |= 1u << (block & 31u);
                StPixelRect rect{};
                rect.x = col * 64u;
                rect.y = row * 64u;
                rect.width = std::min(64u, width - rect.x);
                rect.height = std::min(64u, height - rect.y);
                rects.push_back(rect);
            }
        }
        if (!rects.empty()) {
            if (st_regions_commit(handle, frame, rects.data(), rects.size()) != 1) return 0;
        }
        return static_cast<int32_t>(needed);
    } catch (...) {
        reg_log("[regions] st_regions_changed_commit failed");
        return 0;
    }
}

}  // extern "C"
