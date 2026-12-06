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
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Multithread, ID3D11Texture2D,
    D3D11_BIND_RENDER_TARGET, D3D11_BIND_SHADER_RESOURCE, D3D11_BOX, D3D11_CPU_ACCESS_READ,
    D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_CREATE_DEVICE_VIDEO_SUPPORT, D3D11_MAPPED_SUBRESOURCE,
    D3D11_MAP_READ, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_DEFAULT,
    D3D11_USAGE_STAGING,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};
use windows::Win32::Graphics::Dxgi::{
    CreateDXGIFactory1, IDXGIAdapter1, IDXGIFactory1, IDXGIOutput1, IDXGIOutput5,
    IDXGIOutputDuplication, DXGI_ERROR_ACCESS_LOST, DXGI_ERROR_MORE_DATA, DXGI_ERROR_WAIT_TIMEOUT,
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

pub struct DxgiCapture {
    device_name: String,
    stream_width: u32,
    stream_height: u32,
    start_instant: Instant,

    device: ID3D11Device,
    context: ID3D11DeviceContext,
    duplication: Option<IDXGIOutputDuplication>,
    capture_width: u32,
    capture_height: u32,

    /// Clean desktop without cursor (pure GPU).
    desktop_bgra: Option<ID3D11Texture2D>,
    /// Desktop with cursor composited (pure GPU, passed to GPU Video Processor / stills).
    composited_bgra: Option<ID3D11Texture2D>,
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

        let mut cap = Self {
            device_name,
            stream_width,
            stream_height,
            start_instant: Instant::now(),
            device,
            context,
            duplication: None,
            capture_width: 0,
            capture_height: 0,
            desktop_bgra: None,
            composited_bgra: None,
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
        self.composited_bgra = None;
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
        let mut comp_tex = None;
        unsafe {
            self.device
                .CreateTexture2D(&tex_desc, None, Some(&mut desktop_tex))
                .map_err(|e| format!("CreateTexture2D(desktop) failed: {}", e))?;
            self.device
                .CreateTexture2D(&tex_desc, None, Some(&mut comp_tex))
                .map_err(|e| format!("CreateTexture2D(composited) failed: {}", e))?;
        }

        self.desktop_bgra = desktop_tex;
        self.composited_bgra = comp_tex;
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

    fn composite_cursor_onto_gpu(&mut self) -> Result<(), String> {
        let (Some(desktop), Some(composited)) = (&self.desktop_bgra, &self.composited_bgra) else {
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
        let composited = self.composited_bgra.as_ref().unwrap().clone();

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
                &composited,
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

    fn read_dirty_and_move_rects(&self, dupl: &IDXGIOutputDuplication) -> Vec<DirtyRect> {
        let mut out = Vec::new();
        unsafe {
            // Move rects -> destination rects become dirty.
            let mut move_bytes = 0u32;
            let _ = dupl.GetFrameMoveRects(0, std::ptr::null_mut(), &mut move_bytes);
            if move_bytes > 0 {
                let count = (move_bytes as usize).div_ceil(size_of::<DXGI_OUTDUPL_MOVE_RECT>());
                let mut moves = vec![DXGI_OUTDUPL_MOVE_RECT::default(); count];
                let mut got = 0u32;
                if dupl
                    .GetFrameMoveRects(
                        (moves.len() * size_of::<DXGI_OUTDUPL_MOVE_RECT>()) as u32,
                        moves.as_mut_ptr(),
                        &mut got,
                    )
                    .is_ok()
                {
                    let n = got as usize / size_of::<DXGI_OUTDUPL_MOVE_RECT>();
                    for m in &moves[..n] {
                        let r = m.DestinationRect;
                        out.push(DirtyRect::new(
                            r.left,
                            r.top,
                            r.right - r.left,
                            r.bottom - r.top,
                        ));
                    }
                }
            }

            // Dirty rects.
            let mut dirty_bytes = 0u32;
            let _ = dupl.GetFrameDirtyRects(0, std::ptr::null_mut(), &mut dirty_bytes);
            if dirty_bytes > 0 {
                let count = (dirty_bytes as usize).div_ceil(size_of::<RECT>());
                let mut rects = vec![RECT::default(); count];
                let mut got = 0u32;
                let res = dupl.GetFrameDirtyRects(
                    (rects.len() * size_of::<RECT>()) as u32,
                    rects.as_mut_ptr(),
                    &mut got,
                );
                if res.is_ok() || res.err().map(|e| e.code()) == Some(DXGI_ERROR_MORE_DATA) {
                    let n = got as usize / size_of::<RECT>();
                    for r in &rects[..n] {
                        out.push(DirtyRect::new(
                            r.left,
                            r.top,
                            r.right - r.left,
                            r.bottom - r.top,
                        ));
                    }
                }
            }
        }
        out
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
            raw_dirty = self.read_dirty_and_move_rects(&dupl);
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

        let cursor_start = Instant::now();
        self.composite_cursor_onto_gpu()?;
        perf::since("cap.cursor", cursor_start);

        let mut scaled_dirty = Vec::new();
        let unknown_dirty = first_frame || (had_image && raw_dirty.is_empty());
        if !unknown_dirty {
            for r in raw_dirty.into_iter().chain(cursor_dirty.into_iter()) {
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

        let composited = self
            .composited_bgra
            .as_ref()
            .ok_or_else(|| "missing composited texture".to_string())?
            .clone();

        let pts_micros = self.start_instant.elapsed().as_micros() as u64;
        Ok(Some(CapturedFrame {
            surface: FrameSurface::GpuBgra(Arc::new(GpuBgraFrame {
                device: self.device.clone(),
                context: self.context.clone(),
                texture: composited,
                width: self.capture_width,
                height: self.capture_height,
            })),
            pts_micros,
            dirty: scaled_dirty,
            unknown_dirty,
        }))
    }

    fn capture_still(&mut self, stream_width: u32, stream_height: u32) -> Result<BgraImage, String> {
        let composited = self
            .composited_bgra
            .as_ref()
            .ok_or_else(|| "no captured frame available for still".to_string())?
            .clone();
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
        Some(self.device.clone())
    }

    fn stop(&mut self) {
        self.stopped = true;
        self.duplication = None;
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
