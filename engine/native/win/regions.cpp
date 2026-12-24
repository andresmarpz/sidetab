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
    uint gProbes;
    uint gOriginX;
    uint gOriginY;
    uint gAreaW;
    uint gAreaH;
    int gCenterX;
    int gCenterY;
    int gRadius;
    int gReach;
    uint gRectCount;
    uint gPackedBytes;
    uint gPad0;
    uint gPad1;
};

uint RegionPixel(Texture2D<float4> tex, uint2 p) {
    float4 c = tex.Load(int3(int(p.x), int(p.y), 0));
    uint r = (uint)(c.r * 255.0 + 0.5);
    uint g = (uint)(c.g * 255.0 + 0.5);
    uint b = (uint)(c.b * 255.0 + 0.5);
    uint a = (uint)(c.a * 255.0 + 0.5);
    return b | (g << 8) | (r << 16) | (a << 24);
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

// The shift search is the Metal one in ../mac/regions.m: change both together.
//
// Per probe block, one thread per pixel row: gRows keeps, of the rows that differ from the row
// above (scaled content repeats rows, and a repeated row matches several shifts), the one with the
// most changes of colour, as (changes << 12 | row << 6 | first change).
static const char kProbePickHlsl[] = R"HLSL(
Texture2D<float4> gCurrent : register(t0);
StructuredBuffer<uint2> gBlocks : register(t2);
RWStructuredBuffer<uint> gRows : register(u1);

[numthreads(1, 64, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID) {
    if (tid.x >= gProbes) return;
    uint2 o = gBlocks[tid.x];
    uint y = o.y + tid.y;
    if (y == 0u || y >= gHeight) return;
    uint w = min(64u, gWidth - o.x);
    uint last = RegionPixel(gCurrent, uint2(o.x, y));
    uint changes = 0u;
    uint first = 0u;
    bool edge = last != RegionPixel(gCurrent, uint2(o.x, y - 1u));
    [loop] for (uint x = 1u; x < w; ++x) {
        uint v = RegionPixel(gCurrent, uint2(o.x + x, y));
        if (v != last) {
            if (changes == 0u) first = x;
            changes++;
        }
        if (v != RegionPixel(gCurrent, uint2(o.x + x, y - 1u))) edge = true;
        last = v;
    }
    if (edge && changes >= 4u) InterlockedMax(gRows[tid.x], (changes << 12) | (tid.y << 6) | first);
}
)HLSL";

// The shifts tried: a square around the centre, then dy = 0 and dx = 0 out to gReach for fast
// scrolls. Every run of 16 indices from a multiple of 16 lies on one line.
static const char kSearchShiftHlsl[] = R"HLSL(
int2 SearchShift(uint index) {
    uint side = uint(2 * gRadius);
    if (index < side * side) return int2(gCenterX, gCenterY) + int2(index % side, index / side) - gRadius;
    int k = int(index - side * side);
    int size = 2 * gReach;
    return k < size ? int2(k - gReach, 0) : int2(0, k - size - gReach);
}
)HLSL";

// One thread per (probe, 16 shifts). Only a reference pixel that looks like the probe's first
// change of colour is compared further, so a wrong shift costs one read. A probe row found in the
// reference votes for that shift; gBest keeps (votes << 20 | shift index) of the most voted one.
static const char kSearchHlsl[] = R"HLSL(
Texture2D<float4> gCurrent : register(t0);
Texture2D<float4> gReference : register(t1);
StructuredBuffer<uint2> gBlocks : register(t2);
RWStructuredBuffer<uint> gRows : register(u1);
RWStructuredBuffer<uint> gVotes : register(u2);
RWStructuredBuffer<uint> gBest : register(u3);

[numthreads(1, 64, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID) {
    int side = 2 * gRadius;
    uint lines = uint(side * side + 4 * gReach) / 16u;
    if (tid.x >= gProbes || tid.y >= lines) return;
    uint row = gRows[tid.x];
    if (row == 0u) return;
    uint2 o = gBlocks[tid.x];
    int w = int(min(64u, gWidth - o.x));
    int2 p = int2(int(o.x), int(o.y + ((row >> 6) & 63u)));
    int first = int(row & 63u);
    uint key = RegionPixel(gCurrent, uint2(p + int2(first, 0)));
    int2 last = int2(int(gWidth) - w, int(gHeight) - 1);
    [loop] for (uint index = tid.y * 16u; index < tid.y * 16u + 16u; ++index) {
        int2 d = SearchShift(index);
        int2 s = p - d;
        if (s.x < 0 || s.y < 1 || any(s > last) || all(d == int2(0, 0))) continue;
        if (RegionPixel(gReference, uint2(s + int2(first, 0))) != key) continue;
        // On from the change of colour, so the flat lead-in that many shifts share comes last.
        int j = 1;
        int k = first + 1;
        [loop] for (; j < w; ++j, ++k) {
            if (k == w) k = 0;
            if (RegionPixel(gCurrent, uint2(p.x + k, p.y)) != RegionPixel(gReference, uint2(s.x + k, s.y))) break;
        }
        // The row above pins the shift to the pixel.
        [loop] for (int x = 0; j == w && x < w; ++x) {
            if (RegionPixel(gCurrent, uint2(p.x + x, p.y - 1)) != RegionPixel(gReference, uint2(s.x + x, s.y - 1))) j = 0;
        }
        if (j < w) continue;
        uint before = 0u;
        InterlockedAdd(gVotes[index], 1u, before);
        InterlockedMax(gBest[0], ((before + 1u) << 20) | index);
    }
}
)HLSL";

// Segments of the area that are not the reference moved by the shift the search found.
static const char kMismatchHlsl[] = R"HLSL(
Texture2D<float4> gCurrent : register(t0);
Texture2D<float4> gReference : register(t1);
RWStructuredBuffer<uint> gBest : register(u3);
RWStructuredBuffer<uint> gMismatch : register(u4);

[numthreads(32, 8, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID) {
    if (tid.x >= gAreaW || tid.y >= gAreaH) return;
    uint best = gBest[0];
    if (best == 0u) return;
    uint2 p = uint2(gOriginX, gOriginY) + tid.xy;
    int2 s = int2(p) - SearchShift(best & 0xfffffu);
    bool mismatch = s.x < 0 || s.y < 0 || s.x >= int(gWidth) || s.y >= int(gHeight);
    if (!mismatch) mismatch = RegionPixel(gCurrent, p) != RegionPixel(gReference, uint2(s));
    if (mismatch) {
        uint index = p.y * gBlocksX + (p.x >> 6);
        InterlockedOr(gMismatch[index >> 5], 1u << (index & 31u));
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
    ShaderBlob pick;
    ShaderBlob search;
    ShaderBlob mismatch;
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
    std::string search = std::string(kSearchShiftHlsl) + kSearchHlsl;
    std::string mismatch = std::string(kSearchShiftHlsl) + kMismatchHlsl;
    bool ok = compile_entry(compile, kDiffHlsl, "CSMain", g_shaders.diff, error) &&
              compile_entry(compile, kProbePickHlsl, "CSMain", g_shaders.pick, error) &&
              compile_entry(compile, search.c_str(), "CSMain", g_shaders.search, error) &&
              compile_entry(compile, mismatch.c_str(), "CSMain", g_shaders.mismatch, error) &&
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
    uint32_t width, height, blocksX, probes;
    uint32_t originX, originY, areaW, areaH;
    int32_t centerX, centerY, radius, reach;
    uint32_t rectCount, packedBytes, pad0, pad1;
};
static_assert(sizeof(RegionParams) == 64, "constant buffer layout");

// The caller picks how far around its centre to search; the axes are searched further out.
constexpr int32_t kSearchMaxRadius = 128;
constexpr int32_t kSearchReach = 256;
constexpr uint32_t kSearchProbes = 32;
// Both radii and the reach are multiples of 8, so a thread's 16 shifts stay on one line.
constexpr uint32_t search_shift_count(int32_t radius) {
    return static_cast<uint32_t>(4 * radius * radius + 4 * kSearchReach);
}

struct PackRectGpu {
    uint32_t x, y, w, h;
    uint32_t start, pad0, pad1, pad2;
};
static_assert(sizeof(PackRectGpu) == 32, "pack rect layout");

struct Search {
    const StPoint *blocks;
    size_t count;
    int32_t centerX, centerY, radius;
    StPixelRect area;
    int32_t *shift;  // dx, dy, votes
    uint32_t *mismatch;
};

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
    ComPtr<ID3D11ComputeShader> csPick;
    ComPtr<ID3D11ComputeShader> csSearch;
    ComPtr<ID3D11ComputeShader> csMismatch;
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

    ComPtr<ID3D11Buffer> probeBlocks;
    ComPtr<ID3D11ShaderResourceView> probeBlocksSrv;
    ComPtr<ID3D11Buffer> probeRows;
    ComPtr<ID3D11UnorderedAccessView> probeRowsUav;
    ComPtr<ID3D11Buffer> shiftVotes;
    ComPtr<ID3D11UnorderedAccessView> shiftVotesUav;
    ComPtr<ID3D11Buffer> bestShift;
    ComPtr<ID3D11UnorderedAccessView> bestShiftUav;
    ComPtr<ID3D11Buffer> mismatchGpu;
    ComPtr<ID3D11UnorderedAccessView> mismatchUav;
    // The mismatch words, then the best shift.
    ComPtr<ID3D11Buffer> searchStaging;

    ComPtr<ID3D11Buffer> rectTable;
    ComPtr<ID3D11ShaderResourceView> rectTableSrv;

    ComPtr<ID3D11Buffer> packOut;
    ComPtr<ID3D11UnorderedAccessView> packOutUav;
    ComPtr<ID3D11Buffer> packStaging;

    ComPtr<ID3D11Buffer> params;
    ComPtr<ID3D11Query> eventQuery;
    // Set by win_regions_time_gpu, for the PC benchmark.
    ComPtr<ID3D11Query> gpuStart;
    ComPtr<ID3D11Query> gpuEnd;
    ComPtr<ID3D11Query> gpuDisjoint;
    double gpuMs = -1.0;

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

void time_gpu_begin(Regions *r) {
    r->gpuMs = -1.0;
    if (!r->gpuDisjoint) return;
    r->context->Begin(r->gpuDisjoint.Get());
    r->context->End(r->gpuStart.Get());
}

void time_gpu_end(Regions *r) {
    if (!r->gpuDisjoint) return;
    r->context->End(r->gpuEnd.Get());
    r->context->End(r->gpuDisjoint.Get());
}

void time_gpu_read(Regions *r) {
    if (!r->gpuDisjoint) return;
    D3D11_QUERY_DATA_TIMESTAMP_DISJOINT disjoint{};
    UINT64 start = 0, end = 0;
    for (int tries = 0; tries < 1000; ++tries) {
        if (r->context->GetData(r->gpuDisjoint.Get(), &disjoint, sizeof(disjoint), 0) == S_OK &&
            r->context->GetData(r->gpuStart.Get(), &start, sizeof(start), 0) == S_OK &&
            r->context->GetData(r->gpuEnd.Get(), &end, sizeof(end), 0) == S_OK) {
            if (!disjoint.Disjoint && disjoint.Frequency != 0) {
                r->gpuMs = static_cast<double>(end - start) * 1000.0 / static_cast<double>(disjoint.Frequency);
            }
            return;
        }
        std::this_thread::yield();
    }
}

void clear_cs_state(Regions *r) {
    ID3D11ShaderResourceView *nullSrvs[3] = {nullptr, nullptr, nullptr};
    ID3D11UnorderedAccessView *nullUavs[5] = {nullptr, nullptr, nullptr, nullptr, nullptr};
    r->context->CSSetShaderResources(0, 3, nullSrvs);
    r->context->CSSetUnorderedAccessViews(0, 5, nullUavs, nullptr);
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

bool create_words(Regions *r, uint32_t words, ComPtr<ID3D11Buffer> &buffer,
                  ComPtr<ID3D11UnorderedAccessView> &uav) {
    return create_structured_buffer(r, words * 4u, 4, D3D11_USAGE_DEFAULT, D3D11_BIND_UNORDERED_ACCESS,
                                    static_cast<D3D11_CPU_ACCESS_FLAG>(0), buffer) &&
           create_structured_uav(r, buffer.Get(), words, uav);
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

// Encodes the search after the diff. D3D11 orders the dispatches that share a buffer, so each one
// sees what the one before it wrote.
void encode_search(Regions *r, const Search &search) {
    const UINT zero[4] = {0, 0, 0, 0};
    r->context->ClearUnorderedAccessViewUint(r->probeRowsUav.Get(), zero);
    r->context->ClearUnorderedAccessViewUint(r->shiftVotesUav.Get(), zero);
    r->context->ClearUnorderedAccessViewUint(r->bestShiftUav.Get(), zero);
    r->context->ClearUnorderedAccessViewUint(r->mismatchUav.Get(), zero);
    ID3D11ShaderResourceView *blocks = r->probeBlocksSrv.Get();
    r->context->CSSetShaderResources(2, 1, &blocks);
    ID3D11UnorderedAccessView *uavs[4] = {r->probeRowsUav.Get(), r->shiftVotesUav.Get(), r->bestShiftUav.Get(),
                                          r->mismatchUav.Get()};
    r->context->CSSetUnorderedAccessViews(1, 4, uavs, nullptr);
    uint32_t probes = static_cast<uint32_t>(search.count);
    r->context->CSSetShader(r->csPick.Get(), nullptr, 0);
    r->context->Dispatch(probes, 1, 1);
    r->context->CSSetShader(r->csSearch.Get(), nullptr, 0);
    r->context->Dispatch(probes, (search_shift_count(search.radius) / 16u + 63u) / 64u, 1);
    r->context->CSSetShader(r->csMismatch.Get(), nullptr, 0);
    r->context->Dispatch((search.area.width + 31u) / 32u, (search.area.height + 7u) / 8u, 1);
}

// False when the search cannot run; the diff still does.
bool prepare_search(Regions *r, const Search &search) {
    const StPixelRect &area = search.area;
    if (search.radius < 8 || search.radius > kSearchMaxRadius || search.radius % 8 != 0) return false;
    if (!search.blocks || search.count == 0 || search.count > kSearchProbes || area.width == 0 || area.height == 0 ||
        static_cast<uint64_t>(area.x) + area.width > r->width ||
        static_cast<uint64_t>(area.y) + area.height > r->height) {
        return false;
    }
    for (size_t i = 0; i < search.count; ++i) {
        if (search.blocks[i].x >= r->width || search.blocks[i].y >= r->height) return false;
    }
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = r->context->Map(r->probeBlocks.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        map_failed(r, hr, "Map(probe blocks)");
        return false;
    }
    std::memcpy(mapped.pData, search.blocks, search.count * sizeof(StPoint));
    r->context->Unmap(r->probeBlocks.Get(), 0);
    return true;
}

// Leaves `shift` and `mismatch` alone when nothing matched.
bool read_search(Regions *r, const Search &search) {
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = r->context->Map(r->searchStaging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        map_failed(r, hr, "Map(search staging)");
        return false;
    }
    const uint32_t *words = static_cast<const uint32_t *>(mapped.pData);
    uint32_t best = words[r->paddedWords];
    if (best != 0) {
        int32_t index = static_cast<int32_t>(best & 0xfffffu);
        int32_t side = 2 * search.radius;
        int32_t line = 2 * kSearchReach;
        int32_t beyond = index - side * side;
        if (beyond < 0) {
            search.shift[0] = search.centerX + index % side - search.radius;
            search.shift[1] = search.centerY + index / side - search.radius;
        } else {
            search.shift[0] = beyond < line ? beyond - kSearchReach : 0;
            search.shift[1] = beyond < line ? 0 : beyond - line - kSearchReach;
        }
        search.shift[2] = static_cast<int32_t>(best >> 20);
        std::memcpy(search.mismatch, words, r->segmentWords * sizeof(uint32_t));
        mask_bits(r, search.mismatch, r->segmentWords);
    }
    r->context->Unmap(r->searchStaging.Get(), 0);
    return true;
}

// The segment diff and, with a search, the search, in one GPU submission.
int32_t changed_frame(Regions *r, StHandle frame, uint32_t *bits, const Search *search) {
    uint32_t needed = r->segmentWords;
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
    bool searching = search && prepare_search(r, *search);
    if (r->dead) return 0;
    RegionParams p{};
    p.width = r->width;
    p.height = r->height;
    p.blocksX = r->blocksX;
    if (searching) {
        p.probes = static_cast<uint32_t>(search->count);
        p.originX = search->area.x;
        p.originY = search->area.y;
        p.areaW = search->area.width;
        p.areaH = search->area.height;
        p.centerX = search->centerX;
        p.centerY = search->centerY;
        p.radius = search->radius;
        p.reach = kSearchReach;
    }
    if (!update_params(r, p)) {
        if (r->dead) return 0;
        write_all_bits(r, bits, needed);
        return static_cast<int32_t>(needed);
    }
    time_gpu_begin(r);
    r->context->UpdateSubresource(r->bitsGpu.Get(), 0, nullptr, r->bitsZeros.data(), 0, 0);
    r->context->CSSetShader(r->csDiff.Get(), nullptr, 0);
    r->context->CSSetConstantBuffers(0, 1, r->params.GetAddressOf());
    ID3D11ShaderResourceView *srvs[2] = {sourceSrv, r->referenceSrv.Get()};
    r->context->CSSetShaderResources(0, 2, srvs);
    ID3D11UnorderedAccessView *bitsUav = r->bitsUav.Get();
    r->context->CSSetUnorderedAccessViews(0, 1, &bitsUav, nullptr);
    r->context->Dispatch((r->width + 31u) / 32u, (r->height + 7u) / 8u, 1);
    if (searching) encode_search(r, *search);
    clear_cs_state(r);
    time_gpu_end(r);
    uint32_t bytes = r->paddedWords * 4u;
    copy_buffer_region(r, r->bitsStaging.Get(), 0, r->bitsGpu.Get(), 0, bytes);
    if (searching) {
        copy_buffer_region(r, r->searchStaging.Get(), 0, r->mismatchGpu.Get(), 0, bytes);
        copy_buffer_region(r, r->searchStaging.Get(), bytes, r->bestShift.Get(), 0, 16);
    }
    GpuWait waited = wait_gpu(r);
    D3D11_MAPPED_SUBRESOURCE mapped{};
    bool read = waited == GpuWait::Ok;
    if (read) {
        HRESULT hr = r->context->Map(r->bitsStaging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
        if (FAILED(hr) || !mapped.pData) {
            map_failed(r, hr, "Map(bits staging)");
            read = false;
        } else {
            std::memcpy(bits, mapped.pData, needed * sizeof(uint32_t));
            r->context->Unmap(r->bitsStaging.Get(), 0);
            mask_bits(r, bits, needed);
        }
    }
    if (read && searching) read = read_search(r, *search);
    if (!read) {
        if (r->dead) return 0;
        reg_log("[regions] changed failed");
        write_all_bits(r, bits, needed);
        return static_cast<int32_t>(needed);
    }
    time_gpu_read(r);
    return static_cast<int32_t>(needed);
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

bool win_regions_time_gpu(StHandle handle) {
    if (!handle) return false;
    Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
    std::lock_guard<std::mutex> lock(r->mutex);
    D3D11_QUERY_DESC stamp{D3D11_QUERY_TIMESTAMP, 0};
    D3D11_QUERY_DESC disjoint{D3D11_QUERY_TIMESTAMP_DISJOINT, 0};
    return SUCCEEDED(r->device->CreateQuery(&stamp, r->gpuStart.ReleaseAndGetAddressOf())) &&
           SUCCEEDED(r->device->CreateQuery(&stamp, r->gpuEnd.ReleaseAndGetAddressOf())) &&
           SUCCEEDED(r->device->CreateQuery(&disjoint, r->gpuDisjoint.ReleaseAndGetAddressOf()));
}

double win_regions_gpu_ms(StHandle handle) {
    if (!handle) return -1.0;
    Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
    std::lock_guard<std::mutex> lock(r->mutex);
    return r->gpuMs;
}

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
            !create_compute_shader(regions.get(), g_shaders.pick, regions->csPick) ||
            !create_compute_shader(regions.get(), g_shaders.search, regions->csSearch) ||
            !create_compute_shader(regions.get(), g_shaders.mismatch, regions->csMismatch) ||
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

        uint32_t votes = search_shift_count(kSearchMaxRadius);
        if (!create_structured_buffer(regions.get(), kSearchProbes * 8u, 8, D3D11_USAGE_DYNAMIC,
                                      D3D11_BIND_SHADER_RESOURCE, D3D11_CPU_ACCESS_WRITE, regions->probeBlocks) ||
            !create_structured_srv(regions.get(), regions->probeBlocks.Get(), kSearchProbes,
                                   regions->probeBlocksSrv) ||
            !create_words(regions.get(), kSearchProbes, regions->probeRows, regions->probeRowsUav) ||
            !create_words(regions.get(), votes, regions->shiftVotes, regions->shiftVotesUav) ||
            !create_words(regions.get(), 4u, regions->bestShift, regions->bestShiftUav) ||
            !create_words(regions.get(), regions->paddedWords, regions->mismatchGpu, regions->mismatchUav) ||
            !create_staging_buffer(regions.get(), bitsBytes + 16u, regions->searchStaging)) {
            return 0;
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

int32_t st_regions_changed_search(StHandle handle, StHandle frame, uint32_t *bits, size_t words, const StPoint *blocks,
                                  size_t count, int32_t center_x, int32_t center_y, int32_t radius,
                                  const StPixelRect *area, int32_t *shift, size_t shift_len, uint32_t *mismatch,
                                  size_t mismatch_words) {
    try {
        if (shift && shift_len >= 3) shift[2] = 0;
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
        Search search{blocks, count, center_x, center_y, radius, area ? *area : StPixelRect{0, 0, 0, 0}, shift, mismatch};
        bool wanted = area && shift && shift_len >= 3 && mismatch && mismatch_words >= needed;
        return changed_frame(r, frame, bits, wanted ? &search : nullptr);
    } catch (...) {
        reg_log("[regions] st_regions_changed failed");
        return 0;
    }
}

int32_t st_regions_changed(StHandle handle, StHandle frame, uint32_t *bits, size_t words) {
    return st_regions_changed_search(handle, frame, bits, words, nullptr, 0, 0, 0, 0, nullptr, nullptr, 0, nullptr, 0);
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

int32_t st_regions_changed_blocks(StHandle handle, StHandle frame, uint32_t *bits, size_t words) {
    try {
        if (!handle) {
            reg_log("[regions] changed_blocks with null handle");
            return 0;
        }
        Regions *r = reinterpret_cast<Regions *>(static_cast<uintptr_t>(handle));
        uint32_t blocksX = r->blocksX;
        uint32_t blocksY = r->blocksY;
        uint64_t cells = static_cast<uint64_t>(blocksX) * blocksY;
        uint32_t needed = static_cast<uint32_t>((cells + 31u) / 32u);
        if (!bits) {
            reg_log("[regions] changed_blocks with null bits");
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
        for (uint32_t row = 0; row < blocksY; ++row) {
            for (uint32_t col = 0; col < blocksX; ++col) {
                bool changed = false;
                uint32_t y0 = row * 64u;
                uint32_t y1 = std::min(r->height, y0 + 64u);
                for (uint32_t y = y0; y < y1; ++y) {
                    uint32_t idx = y * blocksX + col;
                    if (segments[idx >> 5] & (1u << (idx & 31u))) { changed = true; break; }
                }
                if (!changed) continue;
                uint32_t block = row * blocksX + col;
                bits[block >> 5] |= 1u << (block & 31u);
            }
        }
        return static_cast<int32_t>(needed);
    } catch (...) {
        reg_log("[regions] st_regions_changed_blocks failed");
        return 0;
    }
}
}  // extern "C"
