use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

#[cfg(not(windows))]
use crate::platform::{EncodedSample, EncoderConfig, PlatformFactory, VideoEncoder};
use crate::platform::{
    BgraImage, CaptureSource, CapturedFrame, DisplayGeometry, DisplayRequest, DriverStatus,
    FrameSurface, InputInjector, VirtualDisplayBackend, VDD_RELEASE_URL,
};
use crate::tiles::DirtyRect;

/// Known static probe pixel coordinates & RGB colors rendered by `FakeCapture`
/// (in the quiet region so e2e tests can verify bit-exact lossless PNG stills).
pub const STATIC_PROBE_A: (u32, u32, [u8; 3]) = (200, 200, [0x12, 0xab, 0x56]);
pub const STATIC_PROBE_B: (u32, u32, [u8; 3]) = (600, 400, [0xe4, 0x33, 0x99]);

pub struct FakeDisplay {
    active: Option<DisplayGeometry>,
}

impl FakeDisplay {
    pub fn new() -> Self {
        Self { active: None }
    }
}

impl Default for FakeDisplay {
    fn default() -> Self {
        Self::new()
    }
}

impl VirtualDisplayBackend for FakeDisplay {
    fn check_driver(&self) -> DriverStatus {
        DriverStatus {
            installed: true,
            url: VDD_RELEASE_URL.to_string(),
            detail: "fake-source virtual display active".to_string(),
        }
    }

    fn activate(&mut self, req: &DisplayRequest) -> Result<DisplayGeometry, String> {
        let x = match req.position.as_str() {
            "left" => -(req.pixel_width as i32),
            "right" => 1920,
            _ => 1920,
        };
        let geom = DisplayGeometry {
            display_id: 99,
            device_name: r"\\.\FAKE_SIDETAB".to_string(),
            x,
            y: 0,
            pixel_width: req.pixel_width,
            pixel_height: req.pixel_height,
            scale: req.scale,
        };
        self.active = Some(geom.clone());
        Ok(geom)
    }

    fn set_scale(&mut self, scale: f64) -> Result<DisplayGeometry, String> {
        let geom = self
            .active
            .as_mut()
            .ok_or_else(|| "no active fake display".to_string())?;
        geom.scale = scale;
        Ok(geom.clone())
    }

    fn set_position(&mut self, position: &str) -> Result<DisplayGeometry, String> {
        let geom = self
            .active
            .as_mut()
            .ok_or_else(|| "no active fake display".to_string())?;
        match position {
            "left" => geom.x = -(geom.pixel_width as i32),
            "right" => geom.x = 1920,
            _ => {}
        }
        Ok(geom.clone())
    }

    fn poll_geometry(&mut self) -> Option<DisplayGeometry> {
        self.active.clone()
    }

    fn deactivate(&mut self) {
        self.active = None;
    }
}

/// Deterministic animated BGRA capture source for CI and unit/e2e tests.
///
/// Layout:
/// - Background is a crisp, static test pattern with color bars, fine 2px grid lines, and
///   known RGB probe blocks so blocks outside the animated track settle after 200 ms and
///   produce lossless STILL PNGs.
/// - A 96x96 colored square animates within the top-left quadrant (tile #0 in 2x2 mode),
///   generating partial dirty rects (old + new box).
/// - Periodically the square briefly pauses (triggering idle refresh) and visits a block
///   that has already settled (triggering DIRTY 0x85 right before the video frame/tile set).
pub struct FakeCapture {
    /// Size of the simulated desktop (the virtual display, i.e. the HELLO canvas).
    width: u32,
    height: u32,
    /// Size of the stream the dirty rects are reported in.
    stream_width: u32,
    stream_height: u32,
    frame_interval: Duration,
    started_at: Instant,
    next_emit_at: Instant,
    frame_index: u64,
    buffer: Vec<u8>,
    last_box: Option<DirtyRect>,
    stopped: AtomicBool,
}

impl FakeCapture {
    pub fn new(width: u32, height: u32, stream_width: u32, stream_height: u32, fps: u32) -> Self {
        let effective_fps = fps.clamp(10, 30);
        let mut buffer = vec![0u8; (width as usize) * (height as usize) * 4];
        draw_static_background(&mut buffer, width, height);
        let now = Instant::now();
        Self {
            width,
            height,
            stream_width,
            stream_height,
            frame_interval: Duration::from_secs_f64(1.0 / effective_fps as f64),
            started_at: now,
            next_emit_at: now,
            frame_index: 0,
            buffer,
            last_box: None,
            stopped: AtomicBool::new(false),
        }
    }

    fn dirty_for_stream(&self, rect: DirtyRect) -> Option<DirtyRect> {
        rect.scale_to(
            self.width,
            self.height,
            self.stream_width,
            self.stream_height,
        )
    }

    fn current_box(&self, idx: u64) -> DirtyRect {
        let max_x = self.width.saturating_sub(128).min(384).max(16);
        let max_y = self.height.saturating_sub(128).min(256).max(16);
        // Every 35 frames, sweep briefly to a secondary region (x=320, y=64) that has already settled,
        // exercising DIRTY 0x85 invalidation of settled blocks.
        let phase = idx % 40;
        let (x, y) = if phase == 28 || phase == 29 {
            ((320).min(max_x), (64).min(max_y))
        } else {
            let step = (phase % 20) as u32;
            let x = 16 + ((step * 14) % max_x.min(240).max(1));
            let y = 16 + ((step * 5) % max_y.min(120).max(1));
            (x, y)
        };
        DirtyRect::new(x as i32, y as i32, 96.min(self.width as i32), 96.min(self.height as i32))
    }
}

impl CaptureSource for FakeCapture {
    fn next_frame(&mut self, timeout_ms: u32) -> Result<Option<CapturedFrame>, String> {
        if self.stopped.load(Ordering::Relaxed) {
            return Ok(None);
        }
        let now = Instant::now();
        if now < self.next_emit_at {
            let wait = (self.next_emit_at - now).min(Duration::from_millis(timeout_ms as u64));
            std::thread::sleep(wait);
            if Instant::now() < self.next_emit_at {
                return Ok(None);
            }
        }

        // Pause briefly around phase 20..27 (~250ms) so idle-refresh keyframes also fire during tests.
        let phase = self.frame_index % 40;
        if (20..27).contains(&phase) {
            self.frame_index += 1;
            self.next_emit_at = Instant::now() + self.frame_interval;
            return Ok(None);
        }

        let mut dirty = Vec::new();
        let unknown_dirty = self.frame_index == 0;

        if let Some(prev) = self.last_box {
            restore_static_region(&mut self.buffer, self.width, self.height, prev);
            if let Some(rect) = self.dirty_for_stream(prev) {
                dirty.push(rect);
            }
        }

        let next_box = self.current_box(self.frame_index);
        let r = ((self.frame_index * 29 + 64) % 256) as u8;
        let g = ((self.frame_index * 53 + 128) % 256) as u8;
        let b = ((self.frame_index * 97 + 32) % 256) as u8;
        fill_rect_bgra(&mut self.buffer, self.width, self.height, next_box, [b, g, r, 255]);
        if let Some(rect) = self.dirty_for_stream(next_box) {
            dirty.push(rect);
        }
        self.last_box = Some(next_box);

        let pts_micros = self.started_at.elapsed().as_micros() as u64;
        self.frame_index += 1;
        self.next_emit_at = Instant::now() + self.frame_interval;

        let img = Arc::new(BgraImage {
            width: self.width,
            height: self.height,
            stride: (self.width as usize) * 4,
            data: self.buffer.clone(),
        });

        Ok(Some(CapturedFrame {
            surface: FrameSurface::CpuBgra(img),
            pts_micros,
            dirty: if unknown_dirty { Vec::new() } else { dirty },
            unknown_dirty,
        }))
    }

    fn capture_still(&mut self, stream_width: u32, stream_height: u32) -> Result<BgraImage, String> {
        if stream_width == self.width && stream_height == self.height {
            Ok(BgraImage {
                width: self.width,
                height: self.height,
                stride: (self.width as usize) * 4,
                data: self.buffer.clone(),
            })
        } else {
            let resized = crate::color::resize_bgra(
                &self.buffer,
                (self.width * 4) as usize,
                self.width,
                self.height,
                stream_width,
                stream_height,
            );
            Ok(BgraImage {
                width: stream_width,
                height: stream_height,
                stride: (stream_width * 4) as usize,
                data: resized,
            })
        }
    }

    fn stop(&mut self) {
        self.stopped.store(true, Ordering::Relaxed);
    }
}

fn static_pixel_bgra(x: u32, y: u32, width: u32, height: u32) -> [u8; 4] {
    // Two 64x64 solid probe blocks for exact pixel verification in tests.
    if (STATIC_PROBE_A.0..STATIC_PROBE_A.0 + 64).contains(&x)
        && (STATIC_PROBE_A.1..STATIC_PROBE_A.1 + 64).contains(&y)
    {
        let [r, g, b] = STATIC_PROBE_A.2;
        return [b, g, r, 255];
    }
    if (STATIC_PROBE_B.0..STATIC_PROBE_B.0 + 64).contains(&x)
        && (STATIC_PROBE_B.1..STATIC_PROBE_B.1 + 64).contains(&y)
    {
        let [r, g, b] = STATIC_PROBE_B.2;
        return [b, g, r, 255];
    }
    // Fine crisp grid lines (good stress test for H.264 chroma vs lossless PNG stills).
    if x % 64 == 0 || y % 64 == 0 {
        return [0x38, 0x38, 0x38, 255];
    }
    // Colored vertical bands on right half, clean gradient on left half.
    if x >= width / 2 {
        let band = ((x - width / 2) * 6 / (width / 2).max(1)) as u32;
        let [r, g, b] = match band {
            0 => [235, 64, 52],
            1 => [245, 196, 48],
            2 => [52, 199, 89],
            3 => [48, 176, 199],
            4 => [88, 86, 214],
            _ => [240, 240, 245],
        };
        [b, g, r, 255]
    } else {
        let r = ((x * 220) / width.max(1)) as u8;
        let g = ((y * 220) / height.max(1)) as u8;
        let b = 40u8;
        [b, g, r, 255]
    }
}

fn draw_static_background(buf: &mut [u8], width: u32, height: u32) {
    let stride = (width as usize) * 4;
    for y in 0..height {
        let row = &mut buf[(y as usize) * stride..(y as usize + 1) * stride];
        for x in 0..width {
            let px = static_pixel_bgra(x, y, width, height);
            let o = (x as usize) * 4;
            row[o..o + 4].copy_from_slice(&px);
        }
    }
}

fn restore_static_region(buf: &mut [u8], width: u32, height: u32, rect: DirtyRect) {
    let Some(clipped) = rect.clip(width as i32, height as i32) else {
        return;
    };
    let stride = (width as usize) * 4;
    for y in clipped.y..(clipped.y + clipped.height) {
        let row = &mut buf[(y as usize) * stride..(y as usize + 1) * stride];
        for x in clipped.x..(clipped.x + clipped.width) {
            let px = static_pixel_bgra(x as u32, y as u32, width, height);
            let o = (x as usize) * 4;
            row[o..o + 4].copy_from_slice(&px);
        }
    }
}

fn fill_rect_bgra(buf: &mut [u8], width: u32, height: u32, rect: DirtyRect, bgra: [u8; 4]) {
    let Some(clipped) = rect.clip(width as i32, height as i32) else {
        return;
    };
    let stride = (width as usize) * 4;
    for y in clipped.y..(clipped.y + clipped.height) {
        let row = &mut buf[(y as usize) * stride..(y as usize + 1) * stride];
        for x in clipped.x..(clipped.x + clipped.width) {
            let o = (x as usize) * 4;
            row[o..o + 4].copy_from_slice(&bgra);
        }
    }
}

pub struct FakeInput {
    pub pointer_down: bool,
    pub events_received: u64,
}

impl FakeInput {
    pub fn new() -> Self {
        Self {
            pointer_down: false,
            events_received: 0,
        }
    }
}

impl Default for FakeInput {
    fn default() -> Self {
        Self::new()
    }
}

impl InputInjector for FakeInput {
    fn set_display(&mut self, _geom: Option<DisplayGeometry>, _video_height: u32) {}

    fn pointer(&mut self, phase: u8, _x: f32, _y: f32) {
        self.events_received += 1;
        match phase {
            0 => self.pointer_down = true,
            2 => self.pointer_down = false,
            _ => {}
        }
    }

    fn scroll(&mut self, _dx: f32, _dy: f32) {
        self.events_received += 1;
    }

    fn right_click(&mut self, _x: f32, _y: f32) {
        self.events_received += 1;
    }

    fn release_all(&mut self) {
        self.pointer_down = false;
    }
}

/// Synthetic Annex-B encoder used ONLY on non-Windows hosts (`cargo test` on macOS)
/// to exercise the full engine + TCP + crypto + tiles + stills pipeline without Media Foundation.
#[cfg(not(windows))]
pub struct SyntheticAnnexBEncoder {
    config: EncoderConfig,
    frame_num: u64,
    nv12_scratch: Vec<u8>,
    scaled_bgra: Vec<u8>,
}

#[cfg(not(windows))]
impl SyntheticAnnexBEncoder {
    pub fn new(config: EncoderConfig) -> Self {
        Self {
            config,
            frame_num: 0,
            nv12_scratch: Vec::new(),
            scaled_bgra: Vec::new(),
        }
    }
}

/// Nearest-neighbour BGRA downscale to the encoder size (the hybrid canvas is larger than a
/// scaled rung).
#[cfg(not(windows))]
fn downscale_bgra_nearest(
    src: &[u8],
    src_stride: usize,
    src_w: u32,
    src_h: u32,
    dst_w: u32,
    dst_h: u32,
    dst: &mut Vec<u8>,
) {
    let dw = dst_w as usize;
    let dh = dst_h as usize;
    dst.resize(dw * dh * 4, 0);
    for y in 0..dh {
        let sy = y * src_h as usize / dh;
        for x in 0..dw {
            let sx = x * src_w as usize / dw;
            let si = sy * src_stride + sx * 4;
            let di = (y * dw + x) * 4;
            dst[di..di + 4].copy_from_slice(&src[si..si + 4]);
        }
    }
}

#[cfg(not(windows))]
impl VideoEncoder for SyntheticAnnexBEncoder {
    fn encode(
        &mut self,
        surface: &FrameSurface,
        _stream_width: u32,
        _stream_height: u32,
        crop: Option<(u32, u32, u32, u32)>,
        pts_micros: u64,
        force_keyframe: bool,
        _high_quality: bool,
    ) -> Result<Option<EncodedSample>, String> {
        // Still exercise the BGRA -> NV12 conversion path on the host!
        let FrameSurface::CpuBgra(img) = surface;
        if let Some((cx, cy, cw, ch)) = crop {
            crate::color::bgra_region_to_nv12(
                &img.data,
                img.stride,
                cx,
                cy,
                cw,
                ch,
                &mut self.nv12_scratch,
            );
        } else if img.width == self.config.width && img.height == self.config.height {
            crate::color::bgra_to_nv12(
                &img.data,
                img.stride,
                self.config.width,
                self.config.height,
                &mut self.nv12_scratch,
            );
        } else {
            downscale_bgra_nearest(
                &img.data,
                img.stride,
                img.width,
                img.height,
                self.config.width,
                self.config.height,
                &mut self.scaled_bgra,
            );
            crate::color::bgra_to_nv12(
                &self.scaled_bgra,
                (self.config.width * 4) as usize,
                self.config.width,
                self.config.height,
                &mut self.nv12_scratch,
            );
        }
        let keyframe = force_keyframe || self.frame_num == 0;
        self.frame_num += 1;

        let mut annex_b = Vec::with_capacity(64);
        if keyframe {
            // Minimal well-formed Annex-B SPS (type 7) + PPS (type 8) + IDR (type 5).
            annex_b.extend_from_slice(&[0, 0, 0, 1, 0x67, 0x64, 0x00, 0x2a, 0xac, 0xd9, 0x40]);
            annex_b.extend_from_slice(&[0, 0, 0, 1, 0x68, 0xee, 0x3c, 0x80]);
            annex_b.extend_from_slice(&[0, 0, 0, 1, 0x65, 0x88, 0x84, 0x21]);
        } else {
            // Non-IDR slice (type 1).
            annex_b.extend_from_slice(&[0, 0, 0, 1, 0x41, 0x9a, 0x01, 0x02]);
        }
        Ok(Some(EncodedSample {
            annex_b,
            keyframe,
            pts_micros,
        }))
    }

    fn backend_name(&self) -> &str {
        "SyntheticAnnexB (host test)"
    }
}

#[cfg(not(windows))]
pub struct HostFakePlatformFactory;

#[cfg(not(windows))]
impl PlatformFactory for HostFakePlatformFactory {
    fn create_display(&self) -> Box<dyn VirtualDisplayBackend> {
        Box::new(FakeDisplay::new())
    }

    fn create_capture(
        &self,
        geom: &DisplayGeometry,
        stream_width: u32,
        stream_height: u32,
        fps: u32,
    ) -> Result<Box<dyn CaptureSource>, String> {
        // The fake desktop matches the virtual display (the HELLO canvas); streams crop or
        // downscale from it like DXGI duplication does.
        Ok(Box::new(FakeCapture::new(
            geom.pixel_width,
            geom.pixel_height,
            stream_width,
            stream_height,
            fps,
        )))
    }

    fn create_encoder(&self, config: EncoderConfig) -> Result<Box<dyn VideoEncoder>, String> {
        Ok(Box::new(SyntheticAnnexBEncoder::new(config)))
    }

    fn create_input(&self) -> Box<dyn InputInjector> {
        Box::new(FakeInput::new())
    }
}
