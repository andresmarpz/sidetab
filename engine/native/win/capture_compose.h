// Capture composition without a DXGI duplication: desktop image, stale ring slots and cursor.
#pragma once

#include "win.h"
#include "cursor.h"
#include "stale_rects.h"

#include <memory>
#include <string>
#include <vector>

// A capture with no new desktop image is only emitted for a cursor dirty rect (client-side
// cursor off). With the tablet-drawn pointer, pointer-only motion must not produce a frame.
inline bool capture_should_emit(bool has_desktop, bool had_image, size_t cursor_dirty_count) {
    return has_desktop && (had_image || cursor_dirty_count > 0);
}

// GPU cursor compositing: one quad and a pixel shader matching composite_cursor_bgra.
class CursorGpu {
public:
    // Compiles the shaders once from System32's d3dcompiler_47.dll.
    bool init_shaders(ID3D11Device *device, ID3D11DeviceContext *context, std::string &error);
    // Creates the desktop shader view. Safe to call again after a mode change.
    bool set_desktop(ID3D11Texture2D *desktop, std::string &error);
    bool ready() const { return ready_; }

    // Draws the cursor into `rtv` over `clip` (already clipped to the screen), reading the
    // un-cursored pixels from the desktop texture.
    bool draw(ID3D11RenderTargetView *rtv, const CursorShape &shape, int32_t x, int32_t y,
              const StaleRect &clip, uint32_t screen_w, uint32_t screen_h, std::string &error);

private:
    bool upload_shape(const CursorShape &shape, std::string &error);

    ComPtr<ID3D11Device> device_;
    ComPtr<ID3D11DeviceContext> context_;
    ComPtr<ID3D11VertexShader> vertex_shader_;
    ComPtr<ID3D11PixelShader> pixel_shader_;
    ComPtr<ID3D11Buffer> constants_;
    ComPtr<ID3D11RasterizerState> rasterizer_;
    ComPtr<ID3D11ShaderResourceView> desktop_srv_;
    ComPtr<ID3D11Texture2D> shape_tex_;
    ComPtr<ID3D11ShaderResourceView> shape_srv_;
    CursorShape cached_shape_;
    bool have_cached_shape_ = false;
    bool ready_ = false;
};

struct ComposeSlot {
    ComPtr<ID3D11Texture2D> capture_tex;
    ComPtr<ID3D11RenderTargetView> rtv;
    WinFrame *frame = nullptr;
    StaleRects stale;
};

class CaptureComposer {
public:
    static constexpr int MAX_SLOTS = 8;

    CaptureComposer();
    ~CaptureComposer();

    // Stores the devices and compiles the cursor shader before the first frame.
    bool init(ID3D11Device *device, ID3D11DeviceContext *context, ID3D11Device *enc_device,
              ID3D11DeviceContext *enc_context, const std::shared_ptr<WinReleaseGate> &gate,
              bool use_cursor_shader, std::string &error);
    // Creates the desktop texture and clears the ring for a (possibly new) duplication mode.
    bool reset(uint32_t width, uint32_t height, std::string &error);
    void clear_slots();

    ID3D11Device *device() const { return device_.Get(); }
    ID3D11DeviceContext *context() const { return context_.Get(); }
    uint32_t width() const { return width_; }
    uint32_t height() const { return height_; }
    ID3D11Texture2D *desktop() const { return desktop_.Get(); }
    int slot_count() const { return slot_count_; }
    int last_slot() const { return last_slot_; }
    void set_last_slot(int slot) { last_slot_ = slot; }
    ID3D11Texture2D *slot_texture(int index) const {
        return index >= 0 && index < slot_count_ ? slots_[index].capture_tex.Get() : nullptr;
    }
    WinFrame *slot_frame(int index) const {
        return index >= 0 && index < slot_count_ ? slots_[index].frame : nullptr;
    }
    CursorState &cursor() { return cursor_; }
    const CursorState &cursor() const { return cursor_; }
    bool has_desktop_frame() const { return has_desktop_frame_; }
    bool cursor_shader_ready() const { return cursor_gpu_.ready(); }
    void set_cursor_shader_enabled(bool enabled) { use_cursor_shader_ = enabled; }
    void set_full_copies(bool full) { full_copies_ = full; }

    // Copies changed areas of `acquired` into desktop_bgra and marks them stale in every slot.
    // `unknown` or an unusable rect list does one full copy.
    bool update_desktop(ID3D11Texture2D *acquired, const StaleRect *rects, size_t rect_count,
                        bool unknown, std::string &error);
    // Marks the old cursor rect stale in every slot and appends the changed rects for reporting.
    bool take_cursor_dirty_rects(bool shape_changed, std::vector<StaleRect> &out);

    enum class SlotPick { Ok, Wait, Failed };
    // Returns a free ring slot, creating one if the ring is not full.
    SlotPick pick_slot(int &slot_index, std::string &error);
    // Brings the slot up to date with desktop_bgra.
    bool update_slot(int slot_index, std::string &error);
    // Draws the cursor into an up-to-date slot, using the GPU when `use_gpu` is set.
    bool draw_cursor(int slot_index, bool use_gpu, std::string &error);
    // Brings the slot up to date with desktop_bgra and draws the cursor into it.
    bool compose_slot(int slot_index, std::string &error);
    bool submit_capture_gpu();
    bool wait_capture_gpu_query();
    bool wait_for_capture_gpu();

private:
    bool create_slot(int &slot_index, std::string &error);
    bool ensure_event_query();
    bool ensure_cursor_staging(uint32_t width, uint32_t height, std::string &error);
    bool composite_cursor_cpu(int slot_index, const StaleRect &rect, std::string &error);

    ComPtr<ID3D11Device> device_;
    ComPtr<ID3D11DeviceContext> context_;
    ComPtr<ID3D11Device> enc_device_;
    ComPtr<ID3D11DeviceContext> enc_context_;
    std::shared_ptr<WinReleaseGate> gate_;
    uint32_t width_ = 0;
    uint32_t height_ = 0;
    bool use_cursor_shader_ = true;
    bool full_copies_ = false;

    ComPtr<ID3D11Texture2D> desktop_;
    ComposeSlot slots_[MAX_SLOTS];
    int slot_count_ = 0;
    int last_slot_ = -1;
    ComPtr<ID3D11Query> event_query_;
    ComPtr<ID3D11Texture2D> cursor_staging_;
    uint32_t cursor_staging_width_ = 0;
    uint32_t cursor_staging_height_ = 0;
    CursorState cursor_;
    CursorGpu cursor_gpu_;
    StaleRects desktop_plan_;
    std::vector<uint8_t> cursor_patch_;
    bool has_desktop_frame_ = false;
};
