//! DXGI Desktop Duplication capture for the virtual monitor output, with
//! dirty/move rect forwarding, software cursor compositing (monochrome, color,
//! masked-color), `DXGI_ERROR_ACCESS_LOST` recovery (mode switch / UAC / lock screen),
//! and full-color BGRA stills readback.

use std::mem::size_of;
use std::sync::Arc;
use std::time::{Duration, Instant};

use windows::core::Interface;
use windows::Win32::Foundation::{GENERIC_READ, RECT};
use windows::Win32::Graphics::Direct3D::{
    D3D_DRIVER_TYPE_UNKNOWN, D3D_FEATURE_LEVEL_11_0, D3D_FEATURE_LEVEL_11_1,
};
use windows::Win32::Foundation::BOOL;
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Multithread, ID3D11Query,
    ID3D11Texture2D, D3D11_BIND_RENDER_TARGET, D3D11_BIND_SHADER_RESOURCE, D3D11_BOX,
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_CREATE_DEVICE_VIDEO_SUPPORT,
    D3D11_MAPPED_SUBRESOURCE, D3D11_MAP_READ, D3D11_QUERY_DESC, D3D11_QUERY_EVENT,
    D3D11_RESOURCE_MISC_SHARED, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_DEFAULT,
    D3D11_USAGE_STAGING,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};
use windows::Win32::Graphics::Dxgi::{
    CreateDXGIFactory1, IDXGIAdapter1, IDXGIDevice, IDXGIFactory1, IDXGIOutput1, IDXGIOutput5,
    IDXGIResource,
    IDXGIOutputDuplication, DXGI_ERROR_ACCESS_LOST, DXGI_ERROR_WAIT_TIMEOUT,
    DXGI_OUTDUPL_FRAME_INFO, DXGI_OUTDUPL_MOVE_RECT, DXGI_OUTDUPL_POINTER_SHAPE_INFO,
    DXGI_OUTDUPL_POINTER_SHAPE_TYPE_COLOR, DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MASKED_COLOR,
    DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MONOCHROME,
};
use windows::Win32::System::StationsAndDesktops::{
    CloseDesktop, OpenInputDesktop, SetThreadDesktop, DESKTOP_ACCESS_FLAGS,
    DF_ALLOWOTHERACCOUNTHOOK,
};

use crate::color::resize_bgra;
use crate::cursor::{composite_cursor_bgra, CursorShape, CursorShapeKind, CursorState};
use crate::perf;
use crate::platform::{BgraImage, CaptureSource, CapturedFrame, FrameSurface, GpuBgraFrame};
use crate::slog;
use crate::tiles::DirtyRect;

/// Most frames that can be in use at once: one being captured, the latest-frame slot, the
/// session's `last_surface` (idle refresh / keyframe retries) and up to two tile sets in flight.
/// The ring grows on demand up to this many; past that a frame is held back (dirty carried over).
const MAX_RING_SLOTS: usize = 8;

/// One shared BGRA texture: written on the capture device, read on the encode device.
struct RingSlot {
    /// The texture as seen by the capture device.
    capture_tex: ID3D11Texture2D,
    /// The same texture opened on the encode device. The ring keeps one reference, so the slot is
    /// free for reuse once every encoder / session clone has been dropped (`strong_count == 1`).
    frame: Arc<GpuBgraFrame>,
}

pub struct DxgiCapture {
    device_name: String,
    stream_width: u32,
    stream_height: u32,
    start_instant: Instant,

    /// Capture device: owns the desktop duplication. `AcquireNextFrame` holds this device's
    /// (multithread-protected) lock for its whole wait, so nothing on the encode path may share
    /// it: when the VideoProcessor and the MFTs used it, every Blt / ProcessInput stalled for up
    /// to a full frame interval behind the capture thread (encode 80-420 ms on real capture).
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    /// Encode device (same adapter): VideoProcessor + MFT encoders, handed out by `gpu_device()`.
    enc_device: ID3D11Device,
    enc_context: ID3D11DeviceContext,
    duplication: Option<IDXGIOutputDuplication>,
    capture_width: u32,
    capture_height: u32,

    /// Clean desktop without cursor (pure GPU).
    desktop_bgra: Option<ID3D11Texture2D>,
    /// Desktop + cursor, shared with the encode device. Each captured frame gets its own slot, so
    /// encoders never read a texture the capture thread is overwriting.
    ring: Vec<RingSlot>,
    /// Ring slot holding the most recent composited frame (source for stills).
    last_slot: Option<usize>,
    /// Event query used to wait until the capture device's copies are complete before the
    /// encode device reads a slot.
    event_query: Option<ID3D11Query>,
    /// Dirty rects of frames held back because every ring slot was busy.
    carry_dirty: Vec<DirtyRect>,
    carry_unknown: bool,
    /// Small reusable staging texture for cursor patch readback.
    cursor_staging: Option<(ID3D11Texture2D, u32, u32)>,
    /// Full-frame staging texture allocated lazily for lossless stills.
    still_staging: Option<ID3D11Texture2D>,

    cursor: CursorState,
    has_desktop_frame: bool,
    stopped: bool,
    logged_access_lost: bool,
}

unsafe impl Send for DxgiCapture {}

impl DxgiCapture {
    pub fn new(device_name: String, stream_width: u32, stream_height: u32) -> Result<Self, String> {
        let (adapter, _output) = find_output_by_name(&device_name)?;
        let (device, context) = create_d3d11_device(&adapter)?;
        let (enc_device, enc_context) = create_d3d11_device(&adapter)?;

        let mut cap = Self {
            device_name,
            stream_width,
            stream_height,
            start_instant: Instant::now(),
            device,
            context,
            enc_device,
            enc_context,
            duplication: None,
            capture_width: 0,
            capture_height: 0,
            desktop_bgra: None,
            ring: Vec::new(),
            last_slot: None,
            event_query: None,
            carry_dirty: Vec::new(),
            carry_unknown: false,
            cursor_staging: None,
            still_staging: None,
            cursor: CursorState::default(),
            has_desktop_frame: false,
            stopped: false,
            logged_access_lost: false,
        };
        cap.recreate_duplication()?;
        Ok(cap)
    }

    fn recreate_duplication(&mut self) -> Result<(), String> {
        self.duplication = None;
        self.desktop_bgra = None;
        // Slots still referenced by the session stay alive through their Arc; new frames use a
        // fresh ring sized for the (possibly new) mode.
        self.ring.clear();
        self.last_slot = None;
        self.carry_unknown = true;
        self.still_staging = None;
        self.has_desktop_frame = false;

        try_attach_input_desktop();

        let (adapter, output1) = find_output_by_name(&self.device_name)?;
        let adapter_name = unsafe { adapter.GetDesc1() }
            .map(|d| {
                let end = d.Description.iter().position(|&c| c == 0).unwrap_or(d.Description.len());
                String::from_utf16_lossy(&d.Description[..end])
            })
            .unwrap_or_default();
        let duplication = unsafe {
            if let Ok(output5) = output1.cast::<IDXGIOutput5>() {
                let formats = [DXGI_FORMAT_B8G8R8A8_UNORM];
                output5
                    .DuplicateOutput1(&self.device, 0, &formats)
                    .or_else(|_| output1.DuplicateOutput(&self.device))
            } else {
                output1.DuplicateOutput(&self.device)
            }
        }
        .map_err(|e| format!("DuplicateOutput failed for {}: {}", self.device_name, e))?;

        let desc = unsafe { duplication.GetDesc() };
        self.capture_width = desc.ModeDesc.Width;
        self.capture_height = desc.ModeDesc.Height;

        let tex_desc = D3D11_TEXTURE2D_DESC {
            Width: self.capture_width,
            Height: self.capture_height,
            MipLevels: 1,
            ArraySize: 1,
            Format: DXGI_FORMAT_B8G8R8A8_UNORM,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            Usage: D3D11_USAGE_DEFAULT,
            BindFlags: (D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE).0 as u32,
            CPUAccessFlags: 0,
            MiscFlags: 0,
        };
        let mut desktop_tex = None;
        unsafe {
            self.device
                .CreateTexture2D(&tex_desc, None, Some(&mut desktop_tex))
                .map_err(|e| format!("CreateTexture2D(desktop) failed: {}", e))?;
        }

        self.desktop_bgra = desktop_tex;
        self.duplication = Some(duplication);
        self.logged_access_lost = false;
        slog!(
            "[capture] DXGI duplication active on {} via '{}' ({}x{} -> stream {}x{})",
            self.device_name,
            adapter_name,
            self.capture_width,
            self.capture_height,
            self.stream_width,
            self.stream_height
        );
        Ok(())
    }

    fn ensure_cursor_staging(&mut self, w: u32, h: u32) -> Result<ID3D11Texture2D, String> {
        let need_new = match &self.cursor_staging {
            Some((_, cw, ch)) => *cw < w || *ch < h,
            None => true,
        };
        if need_new {
            let sw = w.max(64);
            let sh = h.max(64);
            let desc = D3D11_TEXTURE2D_DESC {
                Width: sw,
                Height: sh,
                MipLevels: 1,
                ArraySize: 1,
                Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                SampleDesc: DXGI_SAMPLE_DESC {
                    Count: 1,
                    Quality: 0,
                },
                Usage: D3D11_USAGE_STAGING,
                BindFlags: 0,
                CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
                MiscFlags: 0,
            };
            let mut tex = None;
            unsafe {
                self.device
                    .CreateTexture2D(&desc, None, Some(&mut tex))
                    .map_err(|e| format!("CreateTexture2D(cursor staging) failed: {}", e))?;
            }
            let tex = tex.ok_or_else(|| "cursor staging texture null".to_string())?;
            self.cursor_staging = Some((tex.clone(), sw, sh));
            return Ok(tex);
        }
        Ok(self.cursor_staging.as_ref().unwrap().0.clone())
    }

    /// Allocates a shared texture on the capture device and opens it on the encode device.
    fn new_ring_slot(&self) -> Result<RingSlot, String> {
        let desc = D3D11_TEXTURE2D_DESC {
            Width: self.capture_width,
            Height: self.capture_height,
            MipLevels: 1,
            ArraySize: 1,
            Format: DXGI_FORMAT_B8G8R8A8_UNORM,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            Usage: D3D11_USAGE_DEFAULT,
            BindFlags: (D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE).0 as u32,
            CPUAccessFlags: 0,
            MiscFlags: D3D11_RESOURCE_MISC_SHARED.0 as u32,
        };
        let mut tex = None;
        unsafe {
            self.device
                .CreateTexture2D(&desc, None, Some(&mut tex))
                .map_err(|e| format!("CreateTexture2D(shared frame) failed: {}", e))?;
        }
        let capture_tex = tex.ok_or_else(|| "shared frame texture null".to_string())?;
        let handle = unsafe {
            capture_tex
                .cast::<IDXGIResource>()
                .and_then(|r| r.GetSharedHandle())
        }
        .map_err(|e| format!("GetSharedHandle failed: {}", e))?;
        let mut opened: Option<ID3D11Texture2D> = None;
        unsafe {
            self.enc_device
                .OpenSharedResource(handle, &mut opened)
                .map_err(|e| format!("OpenSharedResource(frame) failed: {}", e))?;
        }
        let enc_tex = opened.ok_or_else(|| "opened shared frame texture null".to_string())?;
        Ok(RingSlot {
            capture_tex,
            frame: Arc::new(GpuBgraFrame {
                device: self.enc_device.clone(),
                context: self.enc_context.clone(),
                texture: enc_tex,
                width: self.capture_width,
                height: self.capture_height,
                shared_handle: handle.0 as isize,
            }),
        })
    }

    /// Picks a ring slot no encoder or session clone still references, growing the ring if needed.
    fn free_ring_slot(&mut self) -> Result<Option<usize>, String> {
        if let Some(idx) = self
            .ring
            .iter()
            .enumerate()
            .filter(|(i, _)| Some(*i) != self.last_slot)
            .find(|(_, s)| Arc::strong_count(&s.frame) == 1)
            .map(|(i, _)| i)
        {
            return Ok(Some(idx));
        }
        if self.ring.len() < MAX_RING_SLOTS {
            let slot = self.new_ring_slot()?;
            self.ring.push(slot);
            return Ok(Some(self.ring.len() - 1));
        }
        Ok(None)
    }

    /// Blocks until all work submitted on the capture device has finished, so the encode device
    /// (which has its own queue) sees the finished copy. Typically well under 1 ms.
    fn wait_for_capture_gpu(&mut self) {
        if self.event_query.is_none() {
            let desc = D3D11_QUERY_DESC {
                Query: D3D11_QUERY_EVENT,
                MiscFlags: 0,
            };
            let mut q = None;
            if unsafe { self.device.CreateQuery(&desc, Some(&mut q)) }.is_err() {
                unsafe { self.context.Flush() };
                return;
            }
            self.event_query = q;
        }
        let Some(query) = self.event_query.clone() else {
            return;
        };
        unsafe {
            self.context.End(&query);
            self.context.Flush();
        }
        let start = Instant::now();
        loop {
            let mut done = BOOL(0);
            let res = unsafe {
                self.context.GetData(
                    &query,
                    Some(&mut done as *mut BOOL as *mut _),
                    size_of::<BOOL>() as u32,
                    0,
                )
            };
            if res.is_err() || done.as_bool() || start.elapsed() > Duration::from_millis(100) {
                break;
            }
            std::thread::yield_now();
        }
    }

    fn composite_cursor_onto_gpu(&mut self, composited: &ID3D11Texture2D) -> Result<(), String> {
        let Some(desktop) = &self.desktop_bgra else {
            return Ok(());
        };
        unsafe {
            self.context.CopyResource(composited, desktop);
        }
        let Some(rect) = self
            .cursor
            .current_rect(self.capture_width, self.capture_height)
        else {
            return Ok(());
        };
        let Some(shape) = self.cursor.shape.clone() else {
            return Ok(());
        };
        let rw = rect.width as u32;
        let rh = rect.height as u32;
        let staging = self.ensure_cursor_staging(rw, rh)?;
        let desktop = self.desktop_bgra.as_ref().unwrap().clone();

        let src_box = D3D11_BOX {
            left: rect.x as u32,
            top: rect.y as u32,
            front: 0,
            right: (rect.x + rect.width) as u32,
            bottom: (rect.y + rect.height) as u32,
            back: 1,
        };

        let mut patch = vec![0u8; (rw * rh * 4) as usize];
        let patch_stride = (rw * 4) as usize;
        unsafe {
            self.context.CopySubresourceRegion(
                &staging,
                0,
                0,
                0,
                0,
                &desktop,
                0,
                Some(&src_box),
            );
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(|e| format!("Map(cursor staging) failed: {}", e))?;
            let src_ptr = mapped.pData as *const u8;
            let src_pitch = mapped.RowPitch as usize;
            for row in 0..rh as usize {
                std::ptr::copy_nonoverlapping(
                    src_ptr.add(row * src_pitch),
                    patch.as_mut_ptr().add(row * patch_stride),
                    patch_stride,
                );
            }
            self.context.Unmap(&staging, 0);
        }

        composite_cursor_bgra(
            &mut patch,
            patch_stride,
            rect.x,
            rect.y,
            rw,
            rh,
            &shape,
            self.cursor.x,
            self.cursor.y,
        );

        unsafe {
            self.context.UpdateSubresource(
                composited,
                0,
                Some(&src_box),
                patch.as_ptr() as *const _,
                patch_stride as u32,
                0,
            );
        }
        Ok(())
    }

    fn update_pointer(
        &mut self,
        dupl: &IDXGIOutputDuplication,
        info: &DXGI_OUTDUPL_FRAME_INFO,
    ) -> bool {
        let mut shape_changed = false;
        if info.LastMouseUpdateTime != 0 {
            self.cursor.visible = info.PointerPosition.Visible.as_bool();
            self.cursor.x = info.PointerPosition.Position.x;
            self.cursor.y = info.PointerPosition.Position.y;
        }
        if info.PointerShapeBufferSize > 0 {
            let mut buf = vec![0u8; info.PointerShapeBufferSize as usize];
            let mut required = 0u32;
            let mut shape_info = DXGI_OUTDUPL_POINTER_SHAPE_INFO::default();
            let res = unsafe {
                dupl.GetFramePointerShape(
                    buf.len() as u32,
                    buf.as_mut_ptr() as *mut _,
                    &mut required,
                    &mut shape_info,
                )
            };
            if res.is_ok() {
                let kind = match shape_info.Type {
                    x if x == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MONOCHROME.0 as u32 => {
                        Some(CursorShapeKind::Monochrome)
                    }
                    x if x == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_COLOR.0 as u32 => {
                        Some(CursorShapeKind::Color)
                    }
                    x if x == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MASKED_COLOR.0 as u32 => {
                        Some(CursorShapeKind::MaskedColor)
                    }
                    _ => None,
                };
                if let Some(kind) = kind {
                    self.cursor.shape = Some(CursorShape {
                        kind,
                        width: shape_info.Width,
                        height: shape_info.Height,
                        pitch: shape_info.Pitch,
                        data: buf,
                    });
                    shape_changed = true;
                }
            }
        }
        shape_changed
    }

    /// Reads move rects (destinations become dirty) and dirty rects of the acquired frame.
    ///
    /// Buffers are sized from `TotalMetadataBufferSize`, like Microsoft's DesktopDuplication
    /// sample. Probing the size with a null buffer does not work: the call fails without filling
    /// in the required size, so every frame used to come back with zero rects and was treated as
    /// "unknown dirty" (full tile sets, stills never settling).
    fn read_dirty_and_move_rects(
        &self,
        dupl: &IDXGIOutputDuplication,
        metadata_bytes: u32,
    ) -> Option<Vec<DirtyRect>> {
        let mut out = Vec::new();
        if metadata_bytes == 0 {
            return Some(out);
        }
        unsafe {
            let mut moves = vec![
                DXGI_OUTDUPL_MOVE_RECT::default();
                (metadata_bytes as usize).div_ceil(size_of::<DXGI_OUTDUPL_MOVE_RECT>())
            ];
            let mut got = 0u32;
            dupl.GetFrameMoveRects(
                (moves.len() * size_of::<DXGI_OUTDUPL_MOVE_RECT>()) as u32,
                moves.as_mut_ptr(),
                &mut got,
            )
            .ok()?;
            let n = (got as usize / size_of::<DXGI_OUTDUPL_MOVE_RECT>()).min(moves.len());
            for m in &moves[..n] {
                let r = m.DestinationRect;
                out.push(DirtyRect::new(r.left, r.top, r.right - r.left, r.bottom - r.top));
            }

            let mut rects =
                vec![RECT::default(); (metadata_bytes as usize).div_ceil(size_of::<RECT>())];
            let mut got = 0u32;
            dupl.GetFrameDirtyRects(
                (rects.len() * size_of::<RECT>()) as u32,
                rects.as_mut_ptr(),
                &mut got,
            )
            .ok()?;
            let n = (got as usize / size_of::<RECT>()).min(rects.len());
            for r in &rects[..n] {
                out.push(DirtyRect::new(r.left, r.top, r.right - r.left, r.bottom - r.top));
            }
        }
        Some(out)
    }
}

impl CaptureSource for DxgiCapture {
    fn next_frame(&mut self, timeout_ms: u32) -> Result<Option<CapturedFrame>, String> {
        if self.stopped {
            return Ok(None);
        }

        if self.duplication.is_none() {
            if let Err(e) = self.recreate_duplication() {
                if !self.logged_access_lost {
                    slog!("[capture] waiting to reacquire desktop duplication: {}", e);
                    self.logged_access_lost = true;
                }
                std::thread::sleep(Duration::from_millis(timeout_ms.min(150) as u64));
                return Ok(None);
            }
        }

        let dupl = self.duplication.as_ref().unwrap().clone();
        let mut frame_info = DXGI_OUTDUPL_FRAME_INFO::default();
        let mut resource = None;
        let acquire_start = Instant::now();
        let acquire_res = unsafe { dupl.AcquireNextFrame(timeout_ms, &mut frame_info, &mut resource) };
        if acquire_res.is_ok() {
            perf::since("cap.acquire", acquire_start);
        }
        let copy_start = Instant::now();

        if let Err(err) = acquire_res {
            let code = err.code();
            if code == DXGI_ERROR_WAIT_TIMEOUT {
                return Ok(None);
            }
            if code == DXGI_ERROR_ACCESS_LOST {
                if !self.logged_access_lost {
                    slog!("[capture] DXGI_ERROR_ACCESS_LOST (mode switch / UAC / lock screen); holding last frame");
                    self.logged_access_lost = true;
                }
                self.duplication = None;
                std::thread::sleep(Duration::from_millis(120));
                return Ok(None);
            }
            return Err(format!("AcquireNextFrame failed: {}", err));
        }

        let shape_changed = self.update_pointer(&dupl, &frame_info);
        let cursor_dirty = self
            .cursor
            .take_dirty_rects(self.capture_width, self.capture_height, shape_changed);

        let had_image = frame_info.LastPresentTime != 0;
        let mut raw_dirty = Vec::new();
        let first_frame = !self.has_desktop_frame;

        if had_image {
            // None = metadata unreadable: treat the frame as fully dirty (empty list).
            raw_dirty = self
                .read_dirty_and_move_rects(&dupl, frame_info.TotalMetadataBufferSize)
                .unwrap_or_default();
            if let (Some(res), Some(desktop)) = (resource.as_ref(), self.desktop_bgra.as_ref()) {
                if let Ok(tex) = res.cast::<ID3D11Texture2D>() {
                    unsafe {
                        self.context.CopyResource(desktop, &tex);
                    }
                    self.has_desktop_frame = true;
                }
            }
        }

        unsafe {
            let _ = dupl.ReleaseFrame();
        }

        if !self.has_desktop_frame || (!had_image && cursor_dirty.is_empty()) {
            return Ok(None);
        }
        perf::since("cap.copy", copy_start);

        let mut raw_dirty: Vec<DirtyRect> = raw_dirty.into_iter().chain(cursor_dirty).collect();
        let unknown_dirty =
            first_frame || (had_image && raw_dirty.is_empty()) || self.carry_unknown;
        let Some(slot_idx) = self.free_ring_slot()? else {
            // Every slot is still being encoded: hold this frame back, the next one carries its
            // dirty rects (the desktop texture already holds its pixels).
            self.carry_dirty.append(&mut raw_dirty);
            self.carry_unknown = unknown_dirty;
            return Ok(None);
        };
        raw_dirty.append(&mut self.carry_dirty);
        self.carry_unknown = false;
        let target = self.ring[slot_idx].capture_tex.clone();

        let cursor_start = Instant::now();
        self.composite_cursor_onto_gpu(&target)?;
        perf::since("cap.cursor", cursor_start);
        let sync_start = Instant::now();
        self.wait_for_capture_gpu();
        perf::since("cap.sync", sync_start);
        self.last_slot = Some(slot_idx);

        let mut scaled_dirty = Vec::new();
        if !unknown_dirty {
            for r in raw_dirty.into_iter() {
                if let Some(s) = r.scale_to(
                    self.capture_width,
                    self.capture_height,
                    self.stream_width,
                    self.stream_height,
                ) {
                    scaled_dirty.push(s);
                }
            }
        }

        let pts_micros = self.start_instant.elapsed().as_micros() as u64;
        Ok(Some(CapturedFrame {
            surface: FrameSurface::GpuBgra(Arc::clone(&self.ring[slot_idx].frame)),
            pts_micros,
            dirty: scaled_dirty,
            unknown_dirty,
        }))
    }

    fn capture_still(&mut self, stream_width: u32, stream_height: u32) -> Result<BgraImage, String> {
        let composited = self
            .last_slot
            .and_then(|i| self.ring.get(i))
            .map(|s| s.capture_tex.clone())
            .ok_or_else(|| "no captured frame available for still".to_string())?;
        if !self.has_desktop_frame {
            return Err("desktop frame not ready".to_string());
        }

        if self.still_staging.is_none() {
            let desc = D3D11_TEXTURE2D_DESC {
                Width: self.capture_width,
                Height: self.capture_height,
                MipLevels: 1,
                ArraySize: 1,
                Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                SampleDesc: DXGI_SAMPLE_DESC {
                    Count: 1,
                    Quality: 0,
                },
                Usage: D3D11_USAGE_STAGING,
                BindFlags: 0,
                CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
                MiscFlags: 0,
            };
            let mut staging = None;
            unsafe {
                self.device
                    .CreateTexture2D(&desc, None, Some(&mut staging))
                    .map_err(|e| format!("CreateTexture2D(still staging) failed: {}", e))?;
            }
            self.still_staging = staging;
        }
        let staging = self.still_staging.as_ref().unwrap().clone();
        let w = self.capture_width;
        let h = self.capture_height;
        let stride = (w * 4) as usize;
        let mut raw = vec![0u8; stride * h as usize];

        unsafe {
            self.context.CopyResource(&staging, &composited);
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(|e| format!("Map(still staging) failed: {}", e))?;
            let src_ptr = mapped.pData as *const u8;
            let src_pitch = mapped.RowPitch as usize;
            for row in 0..h as usize {
                std::ptr::copy_nonoverlapping(
                    src_ptr.add(row * src_pitch),
                    raw.as_mut_ptr().add(row * stride),
                    stride,
                );
            }
            self.context.Unmap(&staging, 0);
        }

        if w == stream_width && h == stream_height {
            Ok(BgraImage {
                width: w,
                height: h,
                stride,
                data: raw,
            })
        } else {
            let resized = resize_bgra(&raw, stride, w, h, stream_width, stream_height);
            Ok(BgraImage {
                width: stream_width,
                height: stream_height,
                stride: (stream_width * 4) as usize,
                data: resized,
            })
        }
    }

    fn gpu_device(&self) -> Option<ID3D11Device> {
        Some(self.enc_device.clone())
    }

    fn stop(&mut self) {
        self.stopped = true;
        self.duplication = None;
    }
}

/// Device used only for lossless-still readback, shared by the short-lived still threads.
struct StillReader {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    staging: Option<(ID3D11Texture2D, u32, u32)>,
    opened_cache: Vec<(isize, ID3D11Texture2D)>,
}

unsafe impl Send for StillReader {}

fn still_reader() -> &'static std::sync::Mutex<Option<StillReader>> {
    static READER: std::sync::OnceLock<std::sync::Mutex<Option<StillReader>>> =
        std::sync::OnceLock::new();
    READER.get_or_init(|| std::sync::Mutex::new(None))
}

/// Reads the bounding region of `rects` (or the full frame when resizing is needed) back to CPU
/// memory for stills. Returns `(image, origin_x, origin_y)`.
///
/// Runs on the still-encode thread with its own D3D11 device, caches opened shared textures per
/// ring slot, and copies only the dirty bounding box via `CopySubresourceRegion` when capture and
/// stream sizes match (avoiding a full 15 MB readback on small quiet regions).
pub fn read_frame_bgra_region(
    frame: &GpuBgraFrame,
    stream_width: u32,
    stream_height: u32,
    rects: &[crate::stills::BlockRect],
) -> Result<(BgraImage, u32, u32), String> {
    if frame.shared_handle == 0 {
        return Err("frame texture is not shareable".to_string());
    }
    let mut guard = still_reader().lock().unwrap_or_else(|e| e.into_inner());
    if guard.is_none() {
        let adapter: IDXGIAdapter1 = unsafe {
            frame
                .device
                .cast::<IDXGIDevice>()
                .and_then(|d| d.GetAdapter())
                .and_then(|a| a.cast::<IDXGIAdapter1>())
        }
        .map_err(|e| format!("still reader adapter lookup failed: {}", e))?;
        let (device, context) = create_d3d11_device(&adapter)?;
        *guard = Some(StillReader {
            device,
            context,
            staging: None,
            opened_cache: Vec::new(),
        });
    }
    let reader = guard.as_mut().unwrap();
    let (w, h) = (frame.width, frame.height);

    let src = if let Some((_, cached)) = reader
        .opened_cache
        .iter()
        .find(|(hnd, _)| *hnd == frame.shared_handle)
    {
        cached.clone()
    } else {
        let mut opened: Option<ID3D11Texture2D> = None;
        unsafe {
            reader
                .device
                .OpenSharedResource(
                    windows::Win32::Foundation::HANDLE(frame.shared_handle as _),
                    &mut opened,
                )
                .map_err(|e| format!("OpenSharedResource(still) failed: {}", e))?;
        }
        let tex = opened.ok_or_else(|| "opened still texture null".to_string())?;
        if reader.opened_cache.len() >= 16 {
            reader.opened_cache.clear();
        }
        reader.opened_cache.push((frame.shared_handle, tex.clone()));
        tex
    };

    // Determine sub-region when capture matches stream dimensions (no resize needed).
    let (bx, by, bw, bh) = if w == stream_width && h == stream_height && !rects.is_empty() {
        let mut min_x = w;
        let mut min_y = h;
        let mut max_x = 0u32;
        let mut max_y = 0u32;
        for r in rects {
            min_x = min_x.min(r.x);
            min_y = min_y.min(r.y);
            max_x = max_x.max((r.x + r.width).min(w));
            max_y = max_y.max((r.y + r.height).min(h));
        }
        if max_x > min_x && max_y > min_y {
            (min_x, min_y, max_x - min_x, max_y - min_y)
        } else {
            (0, 0, w, h)
        }
    } else {
        (0, 0, w, h)
    };

    let need_staging = !matches!(&reader.staging, Some((_, sw, sh)) if *sw >= bw && *sh >= bh);
    if need_staging {
        let sw = w.max(bw);
        let sh = h.max(bh);
        let desc = D3D11_TEXTURE2D_DESC {
            Width: sw,
            Height: sh,
            MipLevels: 1,
            ArraySize: 1,
            Format: DXGI_FORMAT_B8G8R8A8_UNORM,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            Usage: D3D11_USAGE_STAGING,
            BindFlags: 0,
            CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
            MiscFlags: 0,
        };
        let mut tex = None;
        unsafe {
            reader
                .device
                .CreateTexture2D(&desc, None, Some(&mut tex))
                .map_err(|e| format!("CreateTexture2D(still staging) failed: {}", e))?;
        }
        reader.staging = tex.map(|t| (t, sw, sh));
    }
    let staging = reader
        .staging
        .as_ref()
        .map(|(t, _, _)| t.clone())
        .ok_or_else(|| "still staging texture null".to_string())?;

    let stride = (bw * 4) as usize;
    let mut raw = vec![0u8; stride * bh as usize];
    unsafe {
        if bx == 0 && by == 0 && bw == w && bh == h {
            reader.context.CopyResource(&staging, &src);
        } else {
            let src_box = D3D11_BOX {
                left: bx,
                top: by,
                front: 0,
                right: bx + bw,
                bottom: by + bh,
                back: 1,
            };
            reader
                .context
                .CopySubresourceRegion(&staging, 0, 0, 0, 0, &src, 0, Some(&src_box));
        }
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        reader
            .context
            .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
            .map_err(|e| format!("Map(still staging) failed: {}", e))?;
        let src_ptr = mapped.pData as *const u8;
        let src_pitch = mapped.RowPitch as usize;
        for row in 0..bh as usize {
            std::ptr::copy_nonoverlapping(
                src_ptr.add(row * src_pitch),
                raw.as_mut_ptr().add(row * stride),
                stride,
            );
        }
        reader.context.Unmap(&staging, 0);
    }
    drop(guard);

    if w == stream_width && h == stream_height {
        Ok((
            BgraImage {
                width: bw,
                height: bh,
                stride,
                data: raw,
            },
            bx,
            by,
        ))
    } else {
        Ok((
            BgraImage {
                width: stream_width,
                height: stream_height,
                stride: (stream_width * 4) as usize,
                data: resize_bgra(&raw, stride, w, h, stream_width, stream_height),
            },
            0,
            0,
        ))
    }
}

fn find_output_by_name(device_name: &str) -> Result<(IDXGIAdapter1, IDXGIOutput1), String> {
    let factory: IDXGIFactory1 =
        unsafe { CreateDXGIFactory1() }.map_err(|e| format!("CreateDXGIFactory1 failed: {}", e))?;

    let mut adapter_idx = 0u32;
    while let Ok(adapter) = unsafe { factory.EnumAdapters1(adapter_idx) } {
        let mut output_idx = 0u32;
        while let Ok(output) = unsafe { adapter.EnumOutputs(output_idx) } {
            if let Ok(desc) = unsafe { output.GetDesc() } {
                let end = desc
                    .DeviceName
                    .iter()
                    .position(|&c| c == 0)
                    .unwrap_or(desc.DeviceName.len());
                let name = String::from_utf16_lossy(&desc.DeviceName[..end]);
                if name.eq_ignore_ascii_case(device_name) {
                    let output1: IDXGIOutput1 = output
                        .cast()
                        .map_err(|e| format!("QI IDXGIOutput1 failed: {}", e))?;
                    return Ok((adapter, output1));
                }
            }
            output_idx += 1;
        }
        adapter_idx += 1;
    }
    Err(format!("DXGI output {} not found", device_name))
}

fn create_d3d11_device(
    adapter: &IDXGIAdapter1,
) -> Result<(ID3D11Device, ID3D11DeviceContext), String> {
    let levels = [D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0];
    let mut device = None;
    let mut context = None;
    let flags_with_video = D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT;
    let res = unsafe {
        D3D11CreateDevice(
            adapter,
            D3D_DRIVER_TYPE_UNKNOWN,
            None,
            flags_with_video,
            Some(&levels),
            D3D11_SDK_VERSION,
            Some(&mut device),
            None,
            Some(&mut context),
        )
    };
    if res.is_err() {
        unsafe {
            D3D11CreateDevice(
                adapter,
                D3D_DRIVER_TYPE_UNKNOWN,
                None,
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                Some(&levels),
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
        }
        .map_err(|e| format!("D3D11CreateDevice failed: {}", e))?;
    }
    let device = device.ok_or_else(|| "D3D11CreateDevice returned null device".to_string())?;
    let context = context.ok_or_else(|| "D3D11CreateDevice returned null context".to_string())?;
    if let Ok(mt) = device.cast::<ID3D11Multithread>() {
        unsafe {
            let _ = mt.SetMultithreadProtected(true);
        }
    }
    Ok((device, context))
}

fn try_attach_input_desktop() {
    unsafe {
        if let Ok(desk) = OpenInputDesktop(
            DF_ALLOWOTHERACCOUNTHOOK,
            false,
            DESKTOP_ACCESS_FLAGS(GENERIC_READ.0),
        ) {
            let _ = SetThreadDesktop(desk);
            let _ = CloseDesktop(desk);
        }
    }
}
