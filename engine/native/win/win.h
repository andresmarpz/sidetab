// Private declarations shared by the Windows native bindings.
#pragma once
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <d3d11.h>
#include <d3d11_4.h>
#include <dxgi.h>

#include <atomic>
#include <cstdarg>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <memory>
#include <vector>

#include "../platform.h"

namespace Microsoft {
namespace WRL {

// Minimal ComPtr: the Windows SDK in this build has no wrl/client.h on the include path.
template <typename T>
class ComPtr {
public:
    ComPtr() noexcept : ptr_(nullptr) {}
    ComPtr(std::nullptr_t) noexcept : ptr_(nullptr) {}
    ComPtr(T *ptr) noexcept : ptr_(ptr) {
        if (ptr_) ptr_->AddRef();
    }
    ComPtr(const ComPtr &other) noexcept : ptr_(other.ptr_) {
        if (ptr_) ptr_->AddRef();
    }
    ComPtr(ComPtr &&other) noexcept : ptr_(other.ptr_) { other.ptr_ = nullptr; }
    ~ComPtr() { Reset(); }

    ComPtr &operator=(const ComPtr &other) noexcept {
        if (this != std::addressof(other)) {
            T *old = ptr_;
            ptr_ = other.ptr_;
            if (ptr_) ptr_->AddRef();
            if (old) old->Release();
        }
        return *this;
    }
    ComPtr &operator=(ComPtr &&other) noexcept {
        if (this != std::addressof(other)) {
            Reset();
            ptr_ = other.ptr_;
            other.ptr_ = nullptr;
        }
        return *this;
    }
    ComPtr &operator=(std::nullptr_t) noexcept {
        Reset();
        return *this;
    }
    ComPtr &operator=(T *other) noexcept {
        if (ptr_ != other) {
            if (other) other->AddRef();
            T *old = ptr_;
            ptr_ = other;
            if (old) old->Release();
        }
        return *this;
    }

    void Reset() noexcept {
        if (ptr_) {
            T *old = ptr_;
            ptr_ = nullptr;
            old->Release();
        }
    }
    T *Get() const noexcept { return ptr_; }
    T *operator->() const noexcept { return ptr_; }
    T **GetAddressOf() noexcept { return &ptr_; }
    T **ReleaseAndGetAddressOf() noexcept {
        Reset();
        return &ptr_;
    }
    T **operator&() noexcept { return &ptr_; }
    explicit operator bool() const noexcept { return ptr_ != nullptr; }
    bool operator!() const noexcept { return ptr_ == nullptr; }
    bool operator==(std::nullptr_t) const noexcept { return ptr_ == nullptr; }
    bool operator!=(std::nullptr_t) const noexcept { return ptr_ != nullptr; }

    void Attach(T *other) noexcept {
        Reset();
        ptr_ = other;
    }
    T *Detach() noexcept {
        T *p = ptr_;
        ptr_ = nullptr;
        return p;
    }
    void Swap(ComPtr &other) noexcept {
        T *tmp = ptr_;
        ptr_ = other.ptr_;
        other.ptr_ = tmp;
    }

    template <typename U>
    HRESULT As(ComPtr<U> *out) const noexcept {
        if (!out || !ptr_) return E_POINTER;
        return ptr_->QueryInterface(__uuidof(U), reinterpret_cast<void **>(out->ReleaseAndGetAddressOf()));
    }
    template <typename U>
    HRESULT As(U **out) const noexcept {
        if (!out || !ptr_) return E_POINTER;
        return ptr_->QueryInterface(__uuidof(U), reinterpret_cast<void **>(out));
    }
    template <typename U>
    HRESULT AsIID(REFIID riid, ComPtr<U> *out) const noexcept {
        if (!out || !ptr_) return E_POINTER;
        return ptr_->QueryInterface(riid, reinterpret_cast<void **>(out->ReleaseAndGetAddressOf()));
    }
    template <typename U>
    HRESULT CopyTo(U **out) const noexcept {
        if (!out) return E_POINTER;
        if (!ptr_) {
            *out = nullptr;
            return S_OK;
        }
        return ptr_->QueryInterface(__uuidof(U), reinterpret_cast<void **>(out));
    }

private:
    T *ptr_;
};

}  // namespace WRL
}  // namespace Microsoft

using Microsoft::WRL::ComPtr;

// One auto-reset event shared by the capture thread and the ring frames it posts.
struct WinReleaseGate {
    HANDLE event = nullptr;

    WinReleaseGate() { event = CreateEventW(nullptr, FALSE, FALSE, nullptr); }
    ~WinReleaseGate() {
        if (event) CloseHandle(event);
    }
    WinReleaseGate(const WinReleaseGate &) = delete;
    WinReleaseGate &operator=(const WinReleaseGate &) = delete;

    bool ok() const { return event != nullptr; }
    void signal() const {
        if (event) SetEvent(event);
    }
};

// A refcounted BGRA frame: CPU pixels or a GPU texture (opened on the encode device).
struct WinFrame {
    std::atomic<int> refs{1};
    uint32_t width = 0;
    uint32_t height = 0;
    std::vector<uint8_t> pixels;  // CPU BGRA, tightly packed
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11Texture2D> texture;
    HANDLE shared_handle = nullptr;  // legacy DXGI shared handle, or 0
    std::vector<StRect> dirty;       // stream pixels
    std::shared_ptr<WinReleaseGate> gate;
};

inline WinFrame *win_frame(StHandle handle) {
    return handle ? reinterpret_cast<WinFrame *>(static_cast<uintptr_t>(handle)) : nullptr;
}

inline StHandle win_frame_handle(WinFrame *frame) {
    return static_cast<StHandle>(reinterpret_cast<uintptr_t>(frame));
}

inline void win_log(const char *format, ...) {
    char buffer[1024];
    va_list args;
    va_start(args, format);
    int written = std::vsnprintf(buffer, sizeof(buffer), format, args);
    va_end(args);
    if (written < 0) {
        static const char fallback[] = "native: could not format log line";
        st_log(reinterpret_cast<const uint8_t *>(fallback), sizeof(fallback) - 1);
        return;
    }
    size_t n = static_cast<size_t>(written);
    if (n >= sizeof(buffer)) n = sizeof(buffer) - 1;
    for (size_t i = 0; i < n; ++i) {
        if (buffer[i] == '\n' || buffer[i] == '\r') buffer[i] = ' ';
    }
    st_log(reinterpret_cast<const uint8_t *>(buffer), n);
}

// The display worker implements these.
bool win_display_device_name(StHandle display, wchar_t out[32]);
// The DXGI adapter owning the active virtual display output; false when there is no display.
bool win_display_adapter(ComPtr<IDXGIAdapter1> &out);

// Diagnostic snapshot of the encoder's Media Foundation bitrate properties, for the self-test.
struct WinEncoderBitrateDiag {
    int has_codec_api;
    uint32_t normal_bitrate;
    uint32_t high_bitrate;
    int bitrate_raised;
    int max_qp_set;
    long set_mean_hr;
    long get_mean_hr;
    uint32_t mean_bitrate;
    long set_max_hr;
    long get_max_hr;
    uint32_t max_bitrate;
    long set_rc_hr;
    long get_rc_hr;
    uint32_t rate_control_mode;
    long get_output_avg_hr;
    uint32_t output_avg_bitrate;
    long set_max_qp_hr;
    long get_max_qp_hr;
    uint32_t max_qp;
};

bool win_encoder_bitrate_diag(StHandle encoder, WinEncoderBitrateDiag *out);

// Creates a D3D11 device on `adapter`, with the video flag when supported.
inline bool win_create_d3d11_device(IDXGIAdapter *adapter, ComPtr<ID3D11Device> &device,
                                    ComPtr<ID3D11DeviceContext> &context) {
    static const D3D_FEATURE_LEVEL levels[2] = {D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0};
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT;
    HRESULT hr = D3D11CreateDevice(adapter, D3D_DRIVER_TYPE_UNKNOWN, nullptr, flags, levels, 2,
                                   D3D11_SDK_VERSION, device.ReleaseAndGetAddressOf(), nullptr,
                                   context.ReleaseAndGetAddressOf());
    if (FAILED(hr)) {
        device.Reset();
        context.Reset();
        hr = D3D11CreateDevice(adapter, D3D_DRIVER_TYPE_UNKNOWN, nullptr,
                               D3D11_CREATE_DEVICE_BGRA_SUPPORT, levels, 2, D3D11_SDK_VERSION,
                               device.ReleaseAndGetAddressOf(), nullptr,
                               context.ReleaseAndGetAddressOf());
    }
    if (FAILED(hr) || !device || !context) {
        win_log("[d3d11] D3D11CreateDevice failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    ComPtr<ID3D11Multithread> multithread;
    if (SUCCEEDED(device.As(&multithread)) && multithread) {
        multithread->SetMultithreadProtected(TRUE);
    }
    return true;
}
