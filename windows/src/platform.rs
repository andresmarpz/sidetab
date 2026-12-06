use std::sync::Arc;

use crate::tiles::DirtyRect;

pub const VDD_RELEASE_URL: &str =
    "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/latest";

#[derive(Debug, Clone, PartialEq)]
pub struct DisplayGeometry {
    pub display_id: u32,
    pub device_name: String,
    pub x: i32,
    pub y: i32,
    pub pixel_width: u32,
    pub pixel_height: u32,
    pub scale: f64,
}

impl DisplayGeometry {
    pub fn width_pt(&self) -> u32 {
        (self.pixel_width as f64 / self.scale.max(1.0)).round() as u32
    }

    pub fn height_pt(&self) -> u32 {
        (self.pixel_height as f64 / self.scale.max(1.0)).round() as u32
    }
}

#[derive(Debug, Clone)]
pub struct DisplayRequest {
    pub pixel_width: u32,
    pub pixel_height: u32,
    pub refresh_hz: u32,
    pub max_refresh_hz: u32,
    pub scale: f64,
    pub position: String,
}

#[derive(Debug, Clone)]
pub struct DriverStatus {
    pub installed: bool,
    pub url: String,
    pub detail: String,
}

/// CPU-resident BGRA frame buffer (used by `--fake-source`, software fallback, and stills).
#[derive(Debug, Clone)]
pub struct BgraImage {
    pub width: u32,
    pub height: u32,
    pub stride: usize,
    pub data: Vec<u8>,
}

/// Opaque GPU texture handle on Windows, kept platform-neutral behind an enum.
#[cfg(windows)]
#[derive(Clone)]
pub struct GpuBgraFrame {
    pub device: windows::Win32::Graphics::Direct3D11::ID3D11Device,
    pub context: windows::Win32::Graphics::Direct3D11::ID3D11DeviceContext,
    pub texture: windows::Win32::Graphics::Direct3D11::ID3D11Texture2D,
    pub width: u32,
    pub height: u32,
    /// Legacy DXGI shared handle of `texture` (0 if not shareable), so other devices can open it
    /// (lossless-still readback on its own device).
    pub shared_handle: isize,
}

#[cfg(windows)]
unsafe impl Send for GpuBgraFrame {}
#[cfg(windows)]
unsafe impl Sync for GpuBgraFrame {}

#[derive(Clone)]
pub enum FrameSurface {
    CpuBgra(Arc<BgraImage>),
    #[cfg(windows)]
    GpuBgra(Arc<GpuBgraFrame>),
}

impl FrameSurface {
    pub fn dimensions(&self) -> (u32, u32) {
        match self {
            FrameSurface::CpuBgra(img) => (img.width, img.height),
            #[cfg(windows)]
            FrameSurface::GpuBgra(gpu) => (gpu.width, gpu.height),
        }
    }
}

#[derive(Clone)]
pub struct CapturedFrame {
    pub surface: FrameSurface,
    pub pts_micros: u64,
    pub dirty: Vec<DirtyRect>,
    pub unknown_dirty: bool,
}

pub trait VirtualDisplayBackend: Send {
    fn check_driver(&self) -> DriverStatus;
    fn activate(&mut self, req: &DisplayRequest) -> Result<DisplayGeometry, String>;
    fn set_scale(&mut self, scale: f64) -> Result<DisplayGeometry, String>;
    fn set_position(&mut self, position: &str) -> Result<DisplayGeometry, String>;
    fn poll_geometry(&mut self) -> Option<DisplayGeometry>;
    fn deactivate(&mut self);

    /// Called once at engine startup, before any client connects: removes a virtual display
    /// that a previous engine run left attached (crash, force-kill with its watchdog). Returns a
    /// log line describing what it did, if anything.
    fn detach_stale(&mut self) -> Option<String> {
        None
    }
}

pub trait CaptureSource: Send {
    /// Captures the next changed frame up to `timeout_ms`. Returns `Ok(None)` on timeout/no change.
    fn next_frame(&mut self, timeout_ms: u32) -> Result<Option<CapturedFrame>, String>;

    /// Captures a full-color BGRA image at `stream_width x stream_height` with cursor composited, for stills.
    fn capture_still(&mut self, stream_width: u32, stream_height: u32) -> Result<BgraImage, String>;

    #[cfg(windows)]
    fn gpu_device(&self) -> Option<windows::Win32::Graphics::Direct3D11::ID3D11Device> {
        None
    }

    fn stop(&mut self);
}

#[derive(Debug, Clone)]
pub struct EncodedSample {
    pub annex_b: Vec<u8>,
    pub keyframe: bool,
    pub pts_micros: u64,
}

#[derive(Debug, Clone, Copy)]
pub struct EncoderConfig {
    pub width: u32,
    pub height: u32,
    pub fps: u32,
    pub bitrate_mbps: f64,
    pub high_quality_bitrate_mbps: f64,
    pub max_qp: u32,
    pub force_software: bool,
}

pub trait VideoEncoder: Send {
    /// Encodes `crop` (in `surface` coordinates) into an Annex-B H.264 access unit.
    /// `crop` is `Some((x, y, w, h))` in stream coordinates when tiling, or `None` for full frame.
    fn encode(
        &mut self,
        surface: &FrameSurface,
        stream_width: u32,
        stream_height: u32,
        crop: Option<(u32, u32, u32, u32)>,
        pts_micros: u64,
        force_keyframe: bool,
        high_quality: bool,
    ) -> Result<Option<EncodedSample>, String>;

    fn backend_name(&self) -> &str;
}

pub trait InputInjector: Send {
    fn set_display(&mut self, geom: Option<DisplayGeometry>, video_height: u32);
    fn pointer(&mut self, phase: u8, x: f32, y: f32);
    fn scroll(&mut self, dx: f32, dy: f32);
    fn right_click(&mut self, x: f32, y: f32);
    fn release_all(&mut self);
}

pub trait PlatformFactory: Send + Sync {
    fn create_display(&self) -> Box<dyn VirtualDisplayBackend>;
    fn create_capture(
        &self,
        geom: &DisplayGeometry,
        stream_width: u32,
        stream_height: u32,
        fps: u32,
    ) -> Result<Box<dyn CaptureSource>, String>;
    fn create_encoder(
        &self,
        config: EncoderConfig,
        #[cfg(windows)] d3d_device: Option<windows::Win32::Graphics::Direct3D11::ID3D11Device>,
    ) -> Result<Box<dyn VideoEncoder>, String>;
    fn create_input(&self) -> Box<dyn InputInjector>;
}
