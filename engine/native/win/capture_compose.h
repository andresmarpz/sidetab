// Capture composition without a DXGI duplication: desktop image, stale ring slots and cursor.
#pragma once

#include "win.h"
#include "cursor.h"
#include "stale_rects.h"

#include <memory>
#include <string>
#include <vector>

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

    // Stores the devices before the first frame.
    bool init(ID3D11Device *device, ID3D11DeviceContext *context, ID3D11Device *enc_device,
              ID3D11DeviceContext *enc_context, const std::shared_ptr<WinReleaseGate> &gate,
              std::string &error);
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
    ID3D11Texture2D *slot_texture(int index) const {
        return index >= 0 && index < slot_count_ ? slots_[index].capture_tex.Get() : nullptr;
    }
    WinFrame *slot_frame(int index) const {
        return index >= 0 && index < slot_count_ ? slots_[index].frame : nullptr;
    }
    CursorState &cursor() { return cursor_; }
    const CursorState &cursor() const { return cursor_; }
    bool has_desktop_frame() const { return has_desktop_frame_; }

    // Copies changed areas of `acquired` into desktop_bgra and marks them stale in every slot.
    // `unknown` or an unusable rect list does one full copy.
    bool update_desktop(ID3D11Texture2D *acquired, const StaleRect *rects, size_t rect_count,
                        bool unknown, std::string &error);
    // Marks the old cursor rect stale in every slot and appends the changed rects for reporting.
    bool take_cursor_dirty_rects(bool shape_changed, std::vector<StaleRect> &out);

    enum class SlotPick { Ok, Wait, Failed };
    // Returns a free ring slot, creating one if the ring is not full.
    SlotPick pick_slot(int &slot_index, std::string &error);
    // Brings the slot up to date with desktop_bgra and draws the cursor into it.
    bool compose_slot(int slot_index, std::string &error);
    bool wait_for_capture_gpu();

private:
    bool create_slot(int &slot_index, std::string &error);
    bool ensure_cursor_staging(uint32_t width, uint32_t height, std::string &error);
    bool composite_cursor_cpu(int slot_index, const StaleRect &rect, std::string &error);

    ComPtr<ID3D11Device> device_;
    ComPtr<ID3D11DeviceContext> context_;
    ComPtr<ID3D11Device> enc_device_;
    ComPtr<ID3D11DeviceContext> enc_context_;
    std::shared_ptr<WinReleaseGate> gate_;
    uint32_t width_ = 0;
    uint32_t height_ = 0;

    ComPtr<ID3D11Texture2D> desktop_;
    ComposeSlot slots_[MAX_SLOTS];
    int slot_count_ = 0;
    int last_slot_ = -1;
    ComPtr<ID3D11Query> event_query_;
    ComPtr<ID3D11Texture2D> cursor_staging_;
    uint32_t cursor_staging_width_ = 0;
    uint32_t cursor_staging_height_ = 0;
    CursorState cursor_;
    StaleRects desktop_plan_;
    std::vector<uint8_t> cursor_patch_;
    bool has_desktop_frame_ = false;
};
