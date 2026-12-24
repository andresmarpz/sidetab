// BGRA frames: CPU pixels or a shared GPU texture, read back through a separate D3D11 device.
#include "win.h"
#include "color.h"

#include <cstring>
#include <memory>
#include <mutex>
#include <new>
#include <string>

namespace {

bool pixel_bytes(uint32_t width, uint32_t height, size_t &bytes) {
    if (width == 0 || height == 0) {
        bytes = 0;
        return true;
    }
    return win_bgra_size(width, height, bytes);
}

bool cpu_pixels_valid(const WinFrame *frame) {
    size_t bytes = 0;
    return pixel_bytes(frame->width, frame->height, bytes) && frame->pixels.size() >= bytes;
}

struct StillReader {
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11Texture2D> staging;
    uint32_t staging_width = 0;
    uint32_t staging_height = 0;
    struct Opened {
        HANDLE handle;
        ComPtr<ID3D11Texture2D> texture;
    };
    std::vector<Opened> opened;
};

std::mutex g_reader_mutex;
StillReader g_reader;

// SIDETAB_FAKE_GPU_FRAMES=1 makes frames from CPU pixels GPU textures, as capture delivers them, so
// that the PC benchmark measures the GPU paths with the fake source.
struct FakeGpu {
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11Query> done;
    bool tried = false;
};

std::mutex g_fake_mutex;
FakeGpu g_fake;

bool fake_gpu_frames() {
    static const bool enabled = [] {
        char value[4] = {};
        return GetEnvironmentVariableA("SIDETAB_FAKE_GPU_FRAMES", value, sizeof(value)) == 1 && value[0] == '1';
    }();
    return enabled;
}

// Holds g_fake_mutex.
bool fake_device() {
    if (g_fake.tried) return static_cast<bool>(g_fake.done);
    g_fake.tried = true;
    // The first hardware adapter, as the regions path picks; without one, the software renderer.
    ComPtr<IDXGIFactory1> factory;
    ComPtr<IDXGIAdapter1> adapter;
    if (SUCCEEDED(CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf())))) {
        for (UINT index = 0; factory->EnumAdapters1(index, adapter.ReleaseAndGetAddressOf()) == S_OK; ++index) {
            DXGI_ADAPTER_DESC1 desc{};
            if (SUCCEEDED(adapter->GetDesc1(&desc)) && !(desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) &&
                !(desc.VendorId == 0x1414 && desc.DeviceId == 0x008c)) {
                break;
            }
            adapter.Reset();
        }
    }
    bool made = adapter ? win_create_d3d11_device(adapter.Get(), g_fake.device, g_fake.context)
                        : SUCCEEDED(D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr,
                                                      D3D11_CREATE_DEVICE_BGRA_SUPPORT, nullptr, 0, D3D11_SDK_VERSION,
                                                      g_fake.device.GetAddressOf(), nullptr,
                                                      g_fake.context.GetAddressOf()));
    if (!made) return false;
    // The encoder may read a frame back through this context from its own thread.
    ComPtr<ID3D11Multithread> threads;
    if (SUCCEEDED(g_fake.context.As(&threads)) && threads) threads->SetMultithreadProtected(TRUE);
    D3D11_QUERY_DESC query{D3D11_QUERY_EVENT, 0};
    return SUCCEEDED(g_fake.device->CreateQuery(&query, g_fake.done.GetAddressOf()));
}

// Holds g_fake_mutex. Other devices may read the texture, so wait until the upload is done.
bool fake_wait() {
    g_fake.context->End(g_fake.done.Get());
    g_fake.context->Flush();
    uint64_t start = st_now_us();
    BOOL done = FALSE;
    while (g_fake.context->GetData(g_fake.done.Get(), &done, sizeof(done), 0) != S_OK || !done) {
        if (st_now_us() - start > 1000000) return false;
        SwitchToThread();
    }
    return true;
}

bool fake_texture(WinFrame *frame, const uint8_t *pixels) {
    std::lock_guard<std::mutex> lock(g_fake_mutex);
    if (!fake_device()) return false;
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = frame->width;
    desc.Height = frame->height;
    desc.MipLevels = 1;
    desc.ArraySize = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.SampleDesc.Count = 1;
    desc.Usage = D3D11_USAGE_DEFAULT;
    desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
    desc.MiscFlags = D3D11_RESOURCE_MISC_SHARED;
    ComPtr<ID3D11Texture2D> texture;
    D3D11_SUBRESOURCE_DATA data{pixels, frame->width * 4, 0};
    ComPtr<IDXGIResource> resource;
    HANDLE handle = nullptr;
    if (FAILED(g_fake.device->CreateTexture2D(&desc, &data, texture.GetAddressOf())) ||
        FAILED(texture.As(&resource)) || FAILED(resource->GetSharedHandle(&handle)) || !handle || !fake_wait()) {
        return false;
    }
    frame->device = g_fake.device;
    frame->context = g_fake.context;
    frame->texture = texture;
    frame->shared_handle = handle;
    return true;
}

bool ensure_reader(const WinFrame *frame) {
    if (g_reader.device && g_reader.context) return true;
    ComPtr<IDXGIDevice> dxgi_device;
    HRESULT hr = frame->device->QueryInterface(__uuidof(IDXGIDevice),
                                               reinterpret_cast<void **>(dxgi_device.GetAddressOf()));
    if (FAILED(hr) || !dxgi_device) {
        win_log("[frame] still reader adapter lookup failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    ComPtr<IDXGIAdapter> adapter;
    hr = dxgi_device->GetAdapter(adapter.GetAddressOf());
    if (FAILED(hr) || !adapter) {
        win_log("[frame] still reader GetAdapter failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    ComPtr<IDXGIAdapter1> adapter1;
    hr = adapter.As(&adapter1);
    if (FAILED(hr) || !adapter1) {
        win_log("[frame] still reader IDXGIAdapter1 failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    if (!win_create_d3d11_device(adapter1.Get(), device, context)) return false;
    g_reader.device = device;
    g_reader.context = context;
    return true;
}

bool ensure_staging(const WinFrame *frame, uint32_t width, uint32_t height) {
    if (g_reader.staging && g_reader.staging_width >= width && g_reader.staging_height >= height) {
        return true;
    }
    uint32_t staging_width = width > frame->width ? width : frame->width;
    uint32_t staging_height = height > frame->height ? height : frame->height;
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
    HRESULT hr = g_reader.device->CreateTexture2D(&desc, nullptr, staging.GetAddressOf());
    if (FAILED(hr) || !staging) {
        win_log("[frame] CreateTexture2D(still staging) failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    g_reader.staging = staging;
    g_reader.staging_width = staging_width;
    g_reader.staging_height = staging_height;
    return true;
}

bool open_shared_texture(const WinFrame *frame, ComPtr<ID3D11Texture2D> &out) {
    for (const auto &entry : g_reader.opened) {
        if (entry.handle == frame->shared_handle) {
            out = entry.texture;
            return true;
        }
    }
    ComPtr<ID3D11Texture2D> texture;
    HRESULT hr = g_reader.device->OpenSharedResource(frame->shared_handle, __uuidof(ID3D11Texture2D),
                                                     reinterpret_cast<void **>(texture.GetAddressOf()));
    if (FAILED(hr) || !texture) {
        win_log("[frame] OpenSharedResource(still) failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    if (g_reader.opened.size() >= 16) g_reader.opened.clear();
    StillReader::Opened entry;
    entry.handle = frame->shared_handle;
    entry.texture = texture;
    g_reader.opened.push_back(entry);
    out = texture;
    return true;
}

// Copies one BGRA region out of a GPU frame through the still-reader device.
bool read_gpu_region(const WinFrame *frame, uint32_t x, uint32_t y, uint32_t width, uint32_t height,
                     uint8_t *out, size_t out_stride) {
    if (!frame->device || !frame->texture) {
        win_log("[frame] GPU frame has no texture or device");
        return false;
    }
    if (!frame->shared_handle) {
        win_log("[frame] frame texture is not shareable");
        return false;
    }
    std::lock_guard<std::mutex> lock(g_reader_mutex);
    if (!ensure_reader(frame)) return false;
    ComPtr<ID3D11Texture2D> source;
    if (!open_shared_texture(frame, source)) {
        // The display may have moved to another GPU, or the reader's device was lost: start over once.
        g_reader = StillReader();
        if (!ensure_reader(frame) || !open_shared_texture(frame, source)) return false;
    }
    if (!ensure_staging(frame, width, height)) return false;

    D3D11_BOX box{};
    box.left = x;
    box.top = y;
    box.front = 0;
    box.right = x + width;
    box.bottom = y + height;
    box.back = 1;
    // Always a boxed copy: the staging texture only grows and may be larger than this frame.
    g_reader.context->CopySubresourceRegion(g_reader.staging.Get(), 0, 0, 0, 0, source.Get(), 0, &box);
    D3D11_MAPPED_SUBRESOURCE mapped{};
    HRESULT hr = g_reader.context->Map(g_reader.staging.Get(), 0, D3D11_MAP_READ, 0, &mapped);
    if (FAILED(hr) || !mapped.pData) {
        win_log("[frame] Map(still staging) failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    const uint8_t *source_bytes = static_cast<const uint8_t *>(mapped.pData);
    size_t row_bytes = static_cast<size_t>(width) * 4;
    if (static_cast<size_t>(mapped.RowPitch) < row_bytes) {
        g_reader.context->Unmap(g_reader.staging.Get(), 0);
        win_log("[frame] still staging pitch %u is smaller than %zu", mapped.RowPitch, row_bytes);
        return false;
    }
    for (uint32_t row = 0; row < height; ++row) {
        std::memcpy(out + static_cast<size_t>(row) * out_stride,
                    source_bytes + static_cast<size_t>(row) * mapped.RowPitch, row_bytes);
    }
    g_reader.context->Unmap(g_reader.staging.Get(), 0);
    return true;
}

bool read_region(const WinFrame *frame, uint32_t x, uint32_t y, uint32_t width, uint32_t height,
                 uint8_t *out, size_t out_stride) {
    if (frame->texture) return read_gpu_region(frame, x, y, width, height, out, out_stride);
    if (!cpu_pixels_valid(frame)) {
        win_log("[frame] CPU frame pixel buffer is smaller than its dimensions");
        return false;
    }
    size_t source_stride = static_cast<size_t>(frame->width) * 4;
    size_t row_bytes = static_cast<size_t>(width) * 4;
    for (uint32_t row = 0; row < height; ++row) {
        const uint8_t *src = frame->pixels.data() + static_cast<size_t>(y + row) * source_stride +
                             static_cast<size_t>(x) * 4;
        std::memcpy(out + static_cast<size_t>(row) * out_stride, src, row_bytes);
    }
    return true;
}

}  // namespace

extern "C" {

StHandle st_frame_from_bgra(const uint8_t *pixels, size_t len, uint32_t width, uint32_t height,
                            const StRect *dirty, size_t dirty_count) {
    try {
        if (width == 0 || height == 0) {
            win_log("[frame] invalid frame size %ux%u", width, height);
            return 0;
        }
        size_t needed = 0;
        if (!pixel_bytes(width, height, needed)) {
            win_log("[frame] invalid frame size %ux%u", width, height);
            return 0;
        }
        if (len < needed) {
            win_log("[frame] BGRA length %zu is less than %zu", len, needed);
            return 0;
        }
        if (dirty_count > SIZE_MAX / sizeof(StRect)) {
            win_log("[frame] dirty rect count %zu is too large", dirty_count);
            return 0;
        }
        if (!pixels || (dirty_count && !dirty)) {
            win_log("[frame] missing pixel or dirty buffer");
            return 0;
        }
        std::unique_ptr<WinFrame> frame(new WinFrame());
        frame->width = width;
        frame->height = height;
        if (dirty_count) frame->dirty.assign(dirty, dirty + dirty_count);
        if (fake_gpu_frames()) {
            if (!fake_texture(frame.get(), pixels)) {
                win_log("[frame] no GPU texture for a fake frame");
                return 0;
            }
        } else {
            frame->pixels.assign(pixels, pixels + needed);
        }
        return win_frame_handle(frame.release());
    } catch (const std::bad_alloc &) {
        win_log("[frame] st_frame_from_bgra: out of memory");
        return 0;
    } catch (...) {
        win_log("[frame] st_frame_from_bgra failed");
        return 0;
    }
}

StHandle st_frame_from_bgra_unbacked(const uint8_t *pixels, size_t len, uint32_t width, uint32_t height,
                                     const StRect *dirty, size_t dirty_count) {
    return st_frame_from_bgra(pixels, len, width, height, dirty, dirty_count);
}

uint32_t st_frame_refs(StHandle handle) {
    WinFrame *frame = win_frame(handle);
    if (!frame) return 0;
    return (uint32_t)frame->refs.load(std::memory_order_acquire);
}

int32_t st_frame_update_bgra(StHandle handle, const uint8_t *pixels, size_t len, uint32_t width,
                             uint32_t height, const StRect *copy_rects, size_t copy_count,
                             const StRect *dirty_rects, size_t dirty_count) {
    try {
        WinFrame *frame = win_frame(handle);
        if (!frame || !pixels || width == 0 || height == 0) return 0;
        size_t needed = 0;
        if (!pixel_bytes(width, height, needed) || len < needed) return 0;
        if (copy_count > 0 && !copy_rects) return 0;
        if (dirty_count > 0 && !dirty_rects) return 0;
        if (frame->refs.load(std::memory_order_acquire) != 1) return 0;
        bool gpu = fake_gpu_frames() && frame->texture;
        if ((!gpu && (frame->texture || frame->pixels.size() < needed)) || frame->width != width ||
            frame->height != height) {
            return 0;
        }
        std::unique_lock<std::mutex> lock(g_fake_mutex, std::defer_lock);
        if (gpu) lock.lock();
        size_t src_stride = static_cast<size_t>(width) * 4;
        for (size_t i = 0; i < copy_count; i++) {
            double x0d = copy_rects[i].x, y0d = copy_rects[i].y;
            double x1d = x0d + copy_rects[i].width, y1d = y0d + copy_rects[i].height;
            if (!(x1d > 0 && y1d > 0 && x0d < (double)width && y0d < (double)height)) continue;
            if (x0d < 0) x0d = 0;
            if (y0d < 0) y0d = 0;
            if (x1d > (double)width) x1d = (double)width;
            if (y1d > (double)height) y1d = (double)height;
            size_t x0 = (size_t)x0d, y0 = (size_t)y0d;
            size_t x1 = (size_t)x1d, y1 = (size_t)y1d;
            if (x1 <= x0 || y1 <= y0) continue;
            size_t row_bytes = (x1 - x0) * 4;
            if (gpu) {
                D3D11_BOX box{static_cast<UINT>(x0), static_cast<UINT>(y0), 0, static_cast<UINT>(x1),
                              static_cast<UINT>(y1), 1};
                g_fake.context->UpdateSubresource(frame->texture.Get(), 0, &box, pixels + y0 * src_stride + x0 * 4,
                                                  static_cast<UINT>(src_stride), 0);
                continue;
            }
            for (size_t y = y0; y < y1; y++) {
                std::memcpy(frame->pixels.data() + y * src_stride + x0 * 4,
                            pixels + y * src_stride + x0 * 4, row_bytes);
            }
        }
        if (gpu && !fake_wait()) return 0;
        frame->dirty.clear();
        if (dirty_count > 0) frame->dirty.assign(dirty_rects, dirty_rects + dirty_count);
        return 1;
    } catch (...) {
        win_log("[frame] st_frame_update_bgra failed");
        return 0;
    }
}

int32_t st_frame_surface(StHandle handle) {
    try {
        WinFrame *frame = win_frame(handle);
        if (!frame) return 0;
        if (!frame->texture) return cpu_pixels_valid(frame) ? 1 : 0;
        return frame->shared_handle != 0 ? 1 : 0;
    } catch (...) {
        return 0;
    }
}

StHandle st_frame_resize_bgra(StHandle handle, uint32_t width, uint32_t height) {
    try {
        WinFrame *frame = win_frame(handle);
        if (!frame || width == 0 || height == 0) return 0;
        if (frame->width == width && frame->height == height) {
            st_frame_retain(handle);
            return handle;
        }
        size_t dst_bytes = 0;
        if (!pixel_bytes(width, height, dst_bytes)) return 0;
        std::vector<uint8_t> resized;
        if (frame->texture) {
            size_t src_bytes = 0;
            if (!pixel_bytes(frame->width, frame->height, src_bytes)) return 0;
            std::vector<uint8_t> source(src_bytes);
            if (!read_region(frame, 0, 0, frame->width, frame->height, source.data(),
                             static_cast<size_t>(frame->width) * 4)) {
                return 0;
            }
            win_resize_bgra(source.data(), static_cast<size_t>(frame->width) * 4, frame->width,
                            frame->height, width, height, resized);
        } else {
            if (!cpu_pixels_valid(frame)) return 0;
            win_resize_bgra(frame->pixels.data(), static_cast<size_t>(frame->width) * 4, frame->width,
                            frame->height, width, height, resized);
        }
        if (resized.size() != dst_bytes) return 0;
        std::unique_ptr<WinFrame> out(new WinFrame());
        out->width = width;
        out->height = height;
        out->pixels = std::move(resized);
        return win_frame_handle(out.release());
    } catch (...) {
        return 0;
    }
}

void st_frame_retain(StHandle handle) {
    WinFrame *frame = win_frame(handle);
    if (frame) frame->refs.fetch_add(1, std::memory_order_relaxed);
}

void st_frame_release(StHandle handle) {
    WinFrame *frame = win_frame(handle);
    if (!frame) return;
    int previous = frame->refs.fetch_sub(1, std::memory_order_acq_rel);
    if (previous == 1) {
        if (frame->gate) frame->gate->signal();
        delete frame;
    } else if (previous == 2 && frame->gate) {
        // A ring slot is free again once only the capture's base reference remains.
        frame->gate->signal();
    }
}

int32_t st_frame_info(StHandle handle, StFrameInfo *out) {
    try {
        WinFrame *frame = win_frame(handle);
        if (!frame || !out) {
            win_log("[frame] st_frame_info: invalid frame or output");
            return 0;
        }
        out->width = frame->width;
        out->height = frame->height;
        out->format = ST_FORMAT_BGRA;
        out->dirty_count = static_cast<uint32_t>(frame->dirty.size());
        return 1;
    } catch (...) {
        win_log("[frame] st_frame_info failed");
        return 0;
    }
}

size_t st_frame_dirty(StHandle handle, StRect *out, size_t cap) {
    try {
        WinFrame *frame = win_frame(handle);
        if (!frame) {
            win_log("[frame] st_frame_dirty: invalid frame");
            return 0;
        }
        if (cap && !out) {
            win_log("[frame] st_frame_dirty: missing output buffer");
            return 0;
        }
        size_t count = frame->dirty.size();
        size_t copy = count < cap ? count : cap;
        for (size_t i = 0; i < copy; ++i) out[i] = frame->dirty[i];
        return count;
    } catch (...) {
        win_log("[frame] st_frame_dirty failed");
        return 0;
    }
}

int32_t st_frame_read(StHandle handle, uint32_t plane, const StPixelRect *rect, uint8_t *out, size_t cap) {
    try {
        WinFrame *frame = win_frame(handle);
        if (!frame || !rect) {
            win_log("[frame] st_frame_read: invalid frame or rect");
            return 0;
        }
        if (plane != 0) {
            win_log("[frame] st_frame_read: BGRA has only plane 0, got %u", plane);
            return 0;
        }
        uint64_t right = static_cast<uint64_t>(rect->x) + rect->width;
        uint64_t bottom = static_cast<uint64_t>(rect->y) + rect->height;
        if (right > frame->width || bottom > frame->height) {
            win_log("[frame] st_frame_read: rect %u,%u %ux%u outside %ux%u", rect->x, rect->y, rect->width,
                    rect->height, frame->width, frame->height);
            return 0;
        }
        size_t bytes = 0;
        if (!pixel_bytes(rect->width, rect->height, bytes)) {
            win_log("[frame] st_frame_read: rect size overflow");
            return 0;
        }
        if (cap < bytes) {
            win_log("[frame] st_frame_read: buffer too small (%zu < %zu)", cap, bytes);
            return 0;
        }
        if (bytes == 0) return 1;
        if (!out) {
            win_log("[frame] st_frame_read: missing output buffer");
            return 0;
        }
        if (!read_region(frame, rect->x, rect->y, rect->width, rect->height, out,
                         static_cast<size_t>(rect->width) * 4)) {
            return 0;
        }
        return 1;
    } catch (const std::bad_alloc &) {
        win_log("[frame] st_frame_read: out of memory");
        return 0;
    } catch (...) {
        win_log("[frame] st_frame_read failed");
        return 0;
    }
}

int32_t st_frame_sample(StHandle handle, const uint32_t *xs, size_t x_count, const uint32_t *ys, size_t y_count,
                        uint8_t *out, size_t cap) {
    try {
        WinFrame *frame = win_frame(handle);
        if (!frame) {
            win_log("[frame] st_frame_sample: invalid frame");
            return 0;
        }
        if ((x_count && !xs) || (y_count && !ys)) {
            win_log("[frame] st_frame_sample: missing coordinate array");
            return 0;
        }
        if (x_count && y_count > SIZE_MAX / x_count / 4) {
            win_log("[frame] st_frame_sample: sample count overflow");
            return 0;
        }
        size_t bytes = x_count * y_count * 4;
        if (cap < bytes) {
            win_log("[frame] st_frame_sample: buffer too small (%zu < %zu)", cap, bytes);
            return 0;
        }
        uint32_t min_x = frame->width;
        uint32_t max_x = 0;
        uint32_t min_y = frame->height;
        uint32_t max_y = 0;
        for (size_t i = 0; i < x_count; ++i) {
            if (xs[i] >= frame->width) {
                win_log("[frame] st_frame_sample: x=%u outside width %u", xs[i], frame->width);
                return 0;
            }
            if (xs[i] < min_x) min_x = xs[i];
            if (xs[i] > max_x) max_x = xs[i];
        }
        for (size_t j = 0; j < y_count; ++j) {
            if (ys[j] >= frame->height) {
                win_log("[frame] st_frame_sample: y=%u outside height %u", ys[j], frame->height);
                return 0;
            }
            if (ys[j] < min_y) min_y = ys[j];
            if (ys[j] > max_y) max_y = ys[j];
        }
        if (bytes == 0) return 1;
        if (!out) {
            win_log("[frame] st_frame_sample: missing output buffer");
            return 0;
        }
        if (!frame->texture) {
            if (!cpu_pixels_valid(frame)) {
                win_log("[frame] st_frame_sample: CPU frame pixel buffer too small");
                return 0;
            }
            size_t stride = static_cast<size_t>(frame->width) * 4;
            size_t offset = 0;
            for (size_t j = 0; j < y_count; ++j) {
                const uint8_t *row = frame->pixels.data() + static_cast<size_t>(ys[j]) * stride;
                for (size_t i = 0; i < x_count; ++i) {
                    std::memcpy(out + offset, row + static_cast<size_t>(xs[i]) * 4, 4);
                    offset += 4;
                }
            }
            return 1;
        }
        uint32_t box_width = max_x - min_x + 1;
        uint32_t box_height = max_y - min_y + 1;
        size_t box_bytes = 0;
        if (!pixel_bytes(box_width, box_height, box_bytes)) {
            win_log("[frame] st_frame_sample: bounding box overflow");
            return 0;
        }
        std::vector<uint8_t> box(box_bytes);
        size_t box_stride = static_cast<size_t>(box_width) * 4;
        if (!read_gpu_region(frame, min_x, min_y, box_width, box_height, box.data(), box_stride)) return 0;
        size_t offset = 0;
        for (size_t j = 0; j < y_count; ++j) {
            const uint8_t *row = box.data() + static_cast<size_t>(ys[j] - min_y) * box_stride;
            for (size_t i = 0; i < x_count; ++i) {
                std::memcpy(out + offset, row + static_cast<size_t>(xs[i] - min_x) * 4, 4);
                offset += 4;
            }
        }
        return 1;
    } catch (const std::bad_alloc &) {
        win_log("[frame] st_frame_sample: out of memory");
        return 0;
    } catch (...) {
        win_log("[frame] st_frame_sample failed");
        return 0;
    }
}

int32_t st_frame_rect_equal(StHandle a_handle, StHandle b_handle, const StPixelRect *rect) {
    try {
        WinFrame *a = win_frame(a_handle);
        WinFrame *b = win_frame(b_handle);
        if (!a || !b || !rect) {
            win_log("[frame] st_frame_rect_equal: invalid frame or rect");
            return 0;
        }
        if (a->width != b->width || a->height != b->height) return 0;
        uint64_t a_right = static_cast<uint64_t>(rect->x) + rect->width;
        uint64_t a_bottom = static_cast<uint64_t>(rect->y) + rect->height;
        if (a_right > a->width || a_bottom > a->height || a_right > b->width || a_bottom > b->height) {
            win_log("[frame] st_frame_rect_equal: rect outside frame");
            return 0;
        }
        size_t bytes = 0;
        if (!pixel_bytes(rect->width, rect->height, bytes)) {
            win_log("[frame] st_frame_rect_equal: rect size overflow");
            return 0;
        }
        if (bytes == 0 || a == b) return 1;
        if (!a->texture && !b->texture) {
            if (!cpu_pixels_valid(a) || !cpu_pixels_valid(b)) {
                win_log("[frame] st_frame_rect_equal: CPU frame pixel buffer too small");
                return 0;
            }
            size_t a_stride = static_cast<size_t>(a->width) * 4;
            size_t b_stride = static_cast<size_t>(b->width) * 4;
            size_t row_bytes = static_cast<size_t>(rect->width) * 4;
            for (uint32_t row = 0; row < rect->height; ++row) {
                const uint8_t *pa = a->pixels.data() + static_cast<size_t>(rect->y + row) * a_stride +
                                    static_cast<size_t>(rect->x) * 4;
                const uint8_t *pb = b->pixels.data() + static_cast<size_t>(rect->y + row) * b_stride +
                                    static_cast<size_t>(rect->x) * 4;
                if (std::memcmp(pa, pb, row_bytes) != 0) return 0;
            }
            return 1;
        }
        size_t stride = static_cast<size_t>(rect->width) * 4;
        std::vector<uint8_t> a_bytes(bytes);
        std::vector<uint8_t> b_bytes(bytes);
        if (!read_region(a, rect->x, rect->y, rect->width, rect->height, a_bytes.data(), stride)) return 0;
        if (!read_region(b, rect->x, rect->y, rect->width, rect->height, b_bytes.data(), stride)) return 0;
        return std::memcmp(a_bytes.data(), b_bytes.data(), bytes) == 0 ? 1 : 0;
    } catch (const std::bad_alloc &) {
        win_log("[frame] st_frame_rect_equal: out of memory");
        return 0;
    } catch (...) {
        win_log("[frame] st_frame_rect_equal failed");
        return 0;
    }
}


int64_t st_frame_rects_differ(StHandle a, StHandle b, const StPixelRect *rects, size_t count) {
    if (!a || !b || (count > 0 && !rects) || count > 63) return -1;
    int64_t bits = 0;
    for (size_t index = 0; index < count; index++) {
        if (st_frame_rect_equal(a, b, &rects[index]) == 0) bits |= (int64_t)1 << index;
    }
    return bits;
}

}  // extern "C"
