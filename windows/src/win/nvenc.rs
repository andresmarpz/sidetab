//! Direct NVIDIA NVENC hardware H.264 encoder via runtime-loaded `nvEncodeAPI64.dll`
//! (NVENC API v11.1, supported on NVIDIA R470–R610+ drivers with zero SDK build deps).
//!
//! Bypasses both Media Foundation's async MFT wrapper and the D3D11 VideoProcessor BGRA->NV12
//! pass: each tile encoder uses its own D3D11 device, crops its tile straight into a
//! persistently registered `DXGI_FORMAT_B8G8R8A8_UNORM` texture (`NV_ENC_BUFFER_FORMAT_ARGB`)
//! via `CopySubresourceRegion`, and encodes with `NV_ENC_PRESET_P1` +
//! `NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY`. See `docs/windows-nvenc.md`.

use std::ffi::c_void;
use std::ptr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::OnceLock;
use std::time::Instant;

use windows::core::{Interface, GUID, PCSTR, PCWSTR};
use windows::Win32::Foundation::{HANDLE, HMODULE, RECT};
use windows::Win32::Graphics::Direct3D::{
    D3D_DRIVER_TYPE_UNKNOWN, D3D_FEATURE_LEVEL_11_0, D3D_FEATURE_LEVEL_11_1,
};
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Multithread, ID3D11Texture2D,
    ID3D11VideoContext, ID3D11VideoDevice, ID3D11VideoProcessor, ID3D11VideoProcessorEnumerator,
    ID3D11VideoProcessorInputView, ID3D11VideoProcessorOutputView, D3D11_BIND_RENDER_TARGET,
    D3D11_BIND_SHADER_RESOURCE, D3D11_BOX, D3D11_CREATE_DEVICE_BGRA_SUPPORT,
    D3D11_CREATE_DEVICE_VIDEO_SUPPORT, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC,
    D3D11_USAGE_DEFAULT, D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE, D3D11_VIDEO_PROCESSOR_CONTENT_DESC,
    D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC, D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC_0,
    D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC, D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC_0,
    D3D11_VIDEO_PROCESSOR_STREAM, D3D11_VIDEO_USAGE_PLAYBACK_NORMAL,
    D3D11_VPIV_DIMENSION_TEXTURE2D, D3D11_VPOV_DIMENSION_TEXTURE2D,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};
use windows::Win32::Graphics::Dxgi::{IDXGIAdapter1, IDXGIDevice};
use windows::Win32::System::LibraryLoader::{
    GetProcAddress, LoadLibraryExW, LOAD_LIBRARY_SEARCH_SYSTEM32,
};

use crate::color::resize_bgra;
use crate::h264::AnnexBNormalizer;
use crate::perf;
use crate::platform::{EncodedSample, EncoderConfig, FrameSurface, GpuBgraFrame, VideoEncoder};
use crate::slog;

// NVENC API v11.1 constants (verified against official nvEncodeAPI.h v11.1 on x86_64 MSVC).
const NVENCAPI_VERSION: u32 = 11 | (1 << 24);
const NV_ENCODE_API_FUNCTION_LIST_VER: u32 = 0x7102_000B;
const NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER: u32 = 0x7101_000B;
const NV_ENC_PRESET_CONFIG_VER: u32 = 0xF104_000B;
const NV_ENC_CONFIG_VER: u32 = 0xF107_000B;
const NV_ENC_INITIALIZE_PARAMS_VER: u32 = 0xF105_000B;
const NV_ENC_RECONFIGURE_PARAMS_VER: u32 = 0xF101_000B;
const NV_ENC_REGISTER_RESOURCE_VER: u32 = 0x7103_000B;
const NV_ENC_MAP_INPUT_RESOURCE_VER: u32 = 0x7104_000B;
const NV_ENC_CREATE_BITSTREAM_BUFFER_VER: u32 = 0x7101_000B;
const NV_ENC_PIC_PARAMS_VER: u32 = 0xF104_000B;
const NV_ENC_LOCK_BITSTREAM_VER: u32 = 0x7101_000B;

const NV_ENC_SUCCESS: u32 = 0;
const NV_ENC_DEVICE_TYPE_DIRECTX: u32 = 0;
const NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX: u32 = 0;
const NV_ENC_BUFFER_FORMAT_ARGB: u32 = 0x0100_0000;
const NV_ENC_INPUT_IMAGE: u32 = 0;
const NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY: u32 = 3;
const NV_ENC_PARAMS_RC_CBR: u32 = 2;
const NV_ENC_MULTI_PASS_DISABLED: u32 = 0;
const NV_ENC_PIC_STRUCT_FRAME: u32 = 1;
const NV_ENC_PIC_TYPE_I: u32 = 2;
const NV_ENC_PIC_TYPE_IDR: u32 = 3;
const NV_ENC_PIC_FLAG_FORCEIDR: u32 = 0x2;
const NV_ENC_PIC_FLAG_OUTPUT_SPSPPS: u32 = 0x4;
const NVENC_INFINITE_GOPLENGTH: u32 = 0xFFFF_FFFF;

const NV_ENC_CODEC_H264_GUID: GUID =
    GUID::from_values(0x6bc82762, 0x4e63, 0x4ca4, [0xaa, 0x85, 0x1e, 0x50, 0xf3, 0x21, 0xf6, 0xbf]);
const NV_ENC_H264_PROFILE_HIGH_GUID: GUID =
    GUID::from_values(0xe7cbc309, 0x4f7a, 0x4b89, [0xaf, 0x2a, 0xd5, 0x37, 0xc9, 0x2b, 0xe3, 0x10]);
const NV_ENC_PRESET_P1_GUID: GUID =
    GUID::from_values(0xfc0a8d3e, 0x45f8, 0x4cf8, [0x80, 0xc7, 0x29, 0x88, 0x71, 0x59, 0x0e, 0xbf]);

// Verified byte sizes for x86_64 MSVC nvEncodeAPI.h v11.1.
const SZ_FUNC_LIST: usize = 2552;
const SZ_OPEN_SESSION: usize = 1552;
const SZ_PRESET_CONFIG: usize = 5128;
const SZ_CONFIG: usize = 3584;
const SZ_INIT_PARAMS: usize = 1808;
const SZ_RECONFIG_PARAMS: usize = 1824;
const SZ_REGISTER_RES: usize = 1536;
const SZ_MAP_RES: usize = 1544;
const SZ_CREATE_BS: usize = 776;
const SZ_PIC_PARAMS: usize = 3344;
const SZ_LOCK_BS: usize = 1544;

// Verified byte offsets inside NV_ENCODE_API_FUNCTION_LIST.
const FN_INITIALIZE_ENCODER: usize = 96;
const FN_CREATE_BITSTREAM_BUFFER: usize = 120;
const FN_DESTROY_BITSTREAM_BUFFER: usize = 128;
const FN_ENCODE_PICTURE: usize = 136;
const FN_LOCK_BITSTREAM: usize = 144;
const FN_UNLOCK_BITSTREAM: usize = 152;
const FN_MAP_INPUT_RESOURCE: usize = 208;
const FN_UNMAP_INPUT_RESOURCE: usize = 216;
const FN_DESTROY_ENCODER: usize = 224;
const FN_OPEN_ENCODE_SESSION_EX: usize = 240;
const FN_REGISTER_RESOURCE: usize = 248;
const FN_UNREGISTER_RESOURCE: usize = 256;
const FN_RECONFIGURE_ENCODER: usize = 264;
const FN_GET_ENCODE_PRESET_CONFIG_EX: usize = 320;

#[repr(C, align(8))]
struct RawBuf<const N: usize>([u8; N]);

impl<const N: usize> RawBuf<N> {
    fn zeroed() -> Self {
        Self([0u8; N])
    }
    fn as_mut_ptr(&mut self) -> *mut c_void {
        self.0.as_mut_ptr() as *mut c_void
    }
    fn write_u8(&mut self, off: usize, v: u8) {
        self.0[off] = v;
    }
    fn write_u32(&mut self, off: usize, v: u32) {
        self.0[off..off + 4].copy_from_slice(&v.to_ne_bytes());
    }
    fn read_u32(&self, off: usize) -> u32 {
        u32::from_ne_bytes(self.0[off..off + 4].try_into().unwrap())
    }
    fn write_u64(&mut self, off: usize, v: u64) {
        self.0[off..off + 8].copy_from_slice(&v.to_ne_bytes());
    }
    fn read_u64(&self, off: usize) -> u64 {
        u64::from_ne_bytes(self.0[off..off + 8].try_into().unwrap())
    }
    fn write_ptr(&mut self, off: usize, p: *mut c_void) {
        self.write_u64(off, p as usize as u64);
    }
    fn read_ptr(&self, off: usize) -> *mut c_void {
        self.read_u64(off) as usize as *mut c_void
    }
    fn write_guid(&mut self, off: usize, g: GUID) {
        let bytes: [u8; 16] = unsafe { std::mem::transmute(g) };
        self.0[off..off + 16].copy_from_slice(&bytes);
    }
}

type FnCreateInstance = unsafe extern "system" fn(*mut c_void) -> u32;
type FnOpenSessionEx = unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> u32;
type FnGetPresetConfigEx =
    unsafe extern "system" fn(*mut c_void, GUID, GUID, u32, *mut c_void) -> u32;
type FnUnary = unsafe extern "system" fn(*mut c_void, *mut c_void) -> u32;
type FnDestroy = unsafe extern "system" fn(*mut c_void) -> u32;

struct NvEncApi {
    _module: HMODULE,
    open_session_ex: FnOpenSessionEx,
    get_preset_config_ex: FnGetPresetConfigEx,
    initialize_encoder: FnUnary,
    reconfigure_encoder: FnUnary,
    create_bitstream_buffer: FnUnary,
    destroy_bitstream_buffer: FnUnary,
    register_resource: FnUnary,
    unregister_resource: FnUnary,
    map_input_resource: FnUnary,
    unmap_input_resource: FnUnary,
    encode_picture: FnUnary,
    lock_bitstream: FnUnary,
    unlock_bitstream: FnUnary,
    destroy_encoder: FnDestroy,
}

unsafe impl Send for NvEncApi {}
unsafe impl Sync for NvEncApi {}

static NVENC_API: OnceLock<Result<NvEncApi, String>> = OnceLock::new();
static LOGGED_NVENC_INIT: AtomicBool = AtomicBool::new(false);

fn load_nvenc_api() -> Result<&'static NvEncApi, String> {
    NVENC_API
        .get_or_init(|| unsafe {
            let dll: Vec<u16> = "nvEncodeAPI64.dll\0".encode_utf16().collect();
            // System32 only: a bare name would search the exe directory first (DLL planting).
            let module = LoadLibraryExW(PCWSTR(dll.as_ptr()), None, LOAD_LIBRARY_SEARCH_SYSTEM32)
                .map_err(|e| format!("LoadLibraryExW(nvEncodeAPI64.dll) failed: {}", e))?;
            let create_sym = GetProcAddress(module, PCSTR(b"NvEncodeAPICreateInstance\0".as_ptr()))
                .ok_or_else(|| "NvEncodeAPICreateInstance symbol not found".to_string())?;
            let create_fn: FnCreateInstance = std::mem::transmute(create_sym);

            let mut fns = RawBuf::<SZ_FUNC_LIST>::zeroed();
            fns.write_u32(0, NV_ENCODE_API_FUNCTION_LIST_VER);
            let st = create_fn(fns.as_mut_ptr());
            if st != NV_ENC_SUCCESS {
                return Err(format!("NvEncodeAPICreateInstance failed (status={})", st));
            }
            let get_fn = |off: usize| -> Result<*mut c_void, String> {
                let p = fns.read_ptr(off);
                if p.is_null() {
                    Err(format!("NVENC function pointer at offset {} is null", off))
                } else {
                    Ok(p)
                }
            };
            Ok(NvEncApi {
                _module: module,
                open_session_ex: std::mem::transmute(get_fn(FN_OPEN_ENCODE_SESSION_EX)?),
                get_preset_config_ex: std::mem::transmute(get_fn(FN_GET_ENCODE_PRESET_CONFIG_EX)?),
                initialize_encoder: std::mem::transmute(get_fn(FN_INITIALIZE_ENCODER)?),
                reconfigure_encoder: std::mem::transmute(get_fn(FN_RECONFIGURE_ENCODER)?),
                create_bitstream_buffer: std::mem::transmute(get_fn(FN_CREATE_BITSTREAM_BUFFER)?),
                destroy_bitstream_buffer: std::mem::transmute(get_fn(FN_DESTROY_BITSTREAM_BUFFER)?),
                register_resource: std::mem::transmute(get_fn(FN_REGISTER_RESOURCE)?),
                unregister_resource: std::mem::transmute(get_fn(FN_UNREGISTER_RESOURCE)?),
                map_input_resource: std::mem::transmute(get_fn(FN_MAP_INPUT_RESOURCE)?),
                unmap_input_resource: std::mem::transmute(get_fn(FN_UNMAP_INPUT_RESOURCE)?),
                encode_picture: std::mem::transmute(get_fn(FN_ENCODE_PICTURE)?),
                lock_bitstream: std::mem::transmute(get_fn(FN_LOCK_BITSTREAM)?),
                unlock_bitstream: std::mem::transmute(get_fn(FN_UNLOCK_BITSTREAM)?),
                destroy_encoder: std::mem::transmute(get_fn(FN_DESTROY_ENCODER)?),
            })
        })
        .as_ref()
        .map_err(|e| e.clone())
}

fn is_nvidia_adapter(device: &ID3D11Device) -> Option<IDXGIAdapter1> {
    let adapter: IDXGIAdapter1 = unsafe {
        device
            .cast::<IDXGIDevice>()
            .ok()?
            .GetAdapter()
            .ok()?
            .cast::<IDXGIAdapter1>()
            .ok()?
    };
    let desc = unsafe { adapter.GetDesc1().ok()? };
    if desc.VendorId == 0x10DE {
        Some(adapter)
    } else {
        None
    }
}

fn create_private_d3d11(adapter: &IDXGIAdapter1) -> Result<(ID3D11Device, ID3D11DeviceContext), String> {
    let levels = [D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0];
    let flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT;
    let mut device = None;
    let mut context = None;
    unsafe {
        D3D11CreateDevice(
            adapter,
            D3D_DRIVER_TYPE_UNKNOWN,
            None,
            flags,
            Some(&levels),
            D3D11_SDK_VERSION,
            Some(&mut device),
            None,
            Some(&mut context),
        )
        .map_err(|e| format!("D3D11CreateDevice(nvenc) failed: {}", e))?;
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

struct RegisteredSlot {
    tex: ID3D11Texture2D,
    reg_handle: *mut c_void,
}

/// Optional GPU scaler used only when source crop size != encoder size (hybrid scaled rungs).
struct BgraScaler {
    video_device: ID3D11VideoDevice,
    video_context: ID3D11VideoContext,
    enumerator: ID3D11VideoProcessorEnumerator,
    processor: ID3D11VideoProcessor,
    out_views: [ID3D11VideoProcessorOutputView; 2],
    src_w: u32,
    src_h: u32,
}

impl BgraScaler {
    fn new(
        device: &ID3D11Device,
        context: &ID3D11DeviceContext,
        src_w: u32,
        src_h: u32,
        dst_w: u32,
        dst_h: u32,
        dst_texs: [&ID3D11Texture2D; 2],
    ) -> Result<Self, String> {
        let video_device: ID3D11VideoDevice = device
            .cast()
            .map_err(|e| format!("ID3D11VideoDevice(scaler): {}", e))?;
        let video_context: ID3D11VideoContext = context
            .cast()
            .map_err(|e| format!("ID3D11VideoContext(scaler): {}", e))?;
        let desc = D3D11_VIDEO_PROCESSOR_CONTENT_DESC {
            InputFrameFormat: D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE,
            InputWidth: src_w,
            InputHeight: src_h,
            OutputWidth: dst_w,
            OutputHeight: dst_h,
            Usage: D3D11_VIDEO_USAGE_PLAYBACK_NORMAL,
            ..Default::default()
        };
        let enumerator = unsafe { video_device.CreateVideoProcessorEnumerator(&desc) }
            .map_err(|e| format!("CreateVideoProcessorEnumerator(scaler): {}", e))?;
        let processor = unsafe { video_device.CreateVideoProcessor(&enumerator, 0) }
            .map_err(|e| format!("CreateVideoProcessor(scaler): {}", e))?;
        let dst_rect = RECT {
            left: 0,
            top: 0,
            right: dst_w as i32,
            bottom: dst_h as i32,
        };
        unsafe {
            video_context.VideoProcessorSetStreamAutoProcessingMode(&processor, 0, false);
            video_context.VideoProcessorSetStreamDestRect(&processor, 0, true, Some(&dst_rect));
            video_context.VideoProcessorSetOutputTargetRect(&processor, true, Some(&dst_rect));
        }
        let ov_desc = D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC {
            ViewDimension: D3D11_VPOV_DIMENSION_TEXTURE2D,
            Anonymous: D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC_0 {
                Texture2D: Default::default(),
            },
        };
        let make_ov = |tex: &ID3D11Texture2D| -> Result<ID3D11VideoProcessorOutputView, String> {
            let mut ov = None;
            unsafe {
                video_device
                    .CreateVideoProcessorOutputView(tex, &enumerator, &ov_desc, Some(&mut ov))
                    .map_err(|e| format!("CreateVideoProcessorOutputView(scaler): {}", e))?;
            }
            ov.ok_or_else(|| "scaler output view null".to_string())
        };
        let out_views = [make_ov(dst_texs[0])?, make_ov(dst_texs[1])?];
        Ok(Self {
            video_device,
            video_context,
            enumerator,
            processor,
            out_views,
            src_w,
            src_h,
        })
    }

    fn blit(&self, src_tex: &ID3D11Texture2D, src_rect: RECT, slot: usize) -> Result<(), String> {
        let iv_desc = D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC {
            FourCC: 0,
            ViewDimension: D3D11_VPIV_DIMENSION_TEXTURE2D,
            Anonymous: D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC_0 {
                Texture2D: Default::default(),
            },
        };
        let mut iv: Option<ID3D11VideoProcessorInputView> = None;
        unsafe {
            self.video_device
                .CreateVideoProcessorInputView(src_tex, &self.enumerator, &iv_desc, Some(&mut iv))
                .map_err(|e| format!("CreateVideoProcessorInputView(scaler): {}", e))?;
        }
        let iv = iv.ok_or_else(|| "scaler input view null".to_string())?;
        let mut streams = [D3D11_VIDEO_PROCESSOR_STREAM {
            Enable: true.into(),
            pInputSurface: std::mem::ManuallyDrop::new(Some(iv)),
            ..Default::default()
        }];
        let res = unsafe {
            self.video_context
                .VideoProcessorSetStreamSourceRect(&self.processor, 0, true, Some(&src_rect));
            let res = self.video_context.VideoProcessorBlt(
                &self.processor,
                &self.out_views[slot],
                0,
                &streams,
            );
            std::mem::ManuallyDrop::drop(&mut streams[0].pInputSurface);
            res
        };
        res.map_err(|e| format!("VideoProcessorBlt(scaler) failed: {}", e))
    }
}

pub struct NvEncH264Encoder {
    api: &'static NvEncApi,
    config: EncoderConfig,
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    encoder: *mut c_void,
    init_params: RawBuf<SZ_INIT_PARAMS>,
    enc_config: Box<RawBuf<SZ_CONFIG>>,
    slots: [RegisteredSlot; 2],
    slot_idx: usize,
    bitstream: *mut c_void,
    opened_cache: Vec<(isize, ID3D11Texture2D)>,
    scaler: Option<BgraScaler>,
    normal_bitrate: u32,
    high_bitrate: u32,
    bitrate_raised: bool,
    frame_idx: u32,
    normalizer: AnnexBNormalizer,
}

unsafe impl Send for NvEncH264Encoder {}

impl NvEncH264Encoder {
    pub fn try_new(config: EncoderConfig, d3d_device: Option<ID3D11Device>) -> Result<Self, String> {
        if config.force_software {
            return Err("software encoder forced".to_string());
        }
        let parent_dev = d3d_device.ok_or_else(|| "no D3D11 device for direct NVENC".to_string())?;
        let adapter = is_nvidia_adapter(&parent_dev)
            .ok_or_else(|| "adapter is not NVIDIA (0x10DE)".to_string())?;
        let api = load_nvenc_api()?;
        let (device, context) = create_private_d3d11(&adapter)?;

        // 1. Open NVENC session on our private D3D11 device.
        let mut open_params = RawBuf::<SZ_OPEN_SESSION>::zeroed();
        open_params.write_u32(0, NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER);
        open_params.write_u32(4, NV_ENC_DEVICE_TYPE_DIRECTX);
        open_params.write_ptr(8, device.as_raw());
        open_params.write_u32(24, NVENCAPI_VERSION);

        let mut encoder: *mut c_void = ptr::null_mut();
        let st = unsafe { (api.open_session_ex)(open_params.as_mut_ptr(), &mut encoder) };
        if st != NV_ENC_SUCCESS || encoder.is_null() {
            return Err(format!("nvEncOpenEncodeSessionEx failed (status={})", st));
        }

        // Wrap early-return errors so we always destroy the NVENC session cleanly.
        match Self::init_session(api, config, device, context, encoder) {
            Ok(enc) => {
                if !LOGGED_NVENC_INIT.swap(true, Ordering::Relaxed) {
                    slog!(
                        "[encoder] using direct NVENC SDK (nvEncodeAPI64.dll P1 ULTRA_LOW_LATENCY ARGB, {}x{}@{}fps, {:.1} Mbps)",
                        config.width,
                        config.height,
                        config.fps,
                        config.bitrate_mbps
                    );
                }
                Ok(enc)
            }
            Err(e) => {
                unsafe {
                    let _ = (api.destroy_encoder)(encoder);
                }
                Err(e)
            }
        }
    }

    fn init_session(
        api: &'static NvEncApi,
        config: EncoderConfig,
        device: ID3D11Device,
        context: ID3D11DeviceContext,
        encoder: *mut c_void,
    ) -> Result<Self, String> {
        // 2. Query NVIDIA's official P1 + ULTRA_LOW_LATENCY preset config.
        let mut preset_cfg = RawBuf::<SZ_PRESET_CONFIG>::zeroed();
        preset_cfg.write_u32(0, NV_ENC_PRESET_CONFIG_VER);
        preset_cfg.write_u32(8, NV_ENC_CONFIG_VER); // presetCfg.version
        let st = unsafe {
            (api.get_preset_config_ex)(
                encoder,
                NV_ENC_CODEC_H264_GUID,
                NV_ENC_PRESET_P1_GUID,
                NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY,
                preset_cfg.as_mut_ptr(),
            )
        };
        if st != NV_ENC_SUCCESS {
            return Err(format!("nvEncGetEncodePresetConfigEx failed (status={})", st));
        }

        // Copy presetCfg into a boxed NV_ENC_CONFIG so its address stays pinned for reconfigure.
        let mut enc_config = Box::new(RawBuf::<SZ_CONFIG>::zeroed());
        enc_config.0.copy_from_slice(&preset_cfg.0[8..8 + SZ_CONFIG]);

        let normal_bitrate = ((config.bitrate_mbps * 1_000_000.0).round() as u32).max(100_000);
        let high_bitrate =
            ((config.high_quality_bitrate_mbps * 1_000_000.0).round() as u32).max(normal_bitrate);
        let fps = config.fps.max(1);
        let vbv = (normal_bitrate / fps).max(65_536);

        // Configure NV_ENC_CONFIG fields (exact offsets verified against nvEncodeAPI.h v11.1).
        enc_config.write_u32(0, NV_ENC_CONFIG_VER);
        enc_config.write_guid(4, NV_ENC_H264_PROFILE_HIGH_GUID); // profileGUID
        enc_config.write_u32(20, NVENC_INFINITE_GOPLENGTH); // gopLength (IDR on demand)
        enc_config.write_u32(24, 1); // frameIntervalP = 1 (IPPP, zero B-frames)

        // NV_ENC_RC_PARAMS at offset 40 inside NV_ENC_CONFIG:
        const RC: usize = 40;
        enc_config.write_u32(RC, 0x7101_000B); // NV_ENC_RC_PARAMS_VER
        enc_config.write_u32(RC + 4, NV_ENC_PARAMS_RC_CBR); // rateControlMode
        enc_config.write_u32(RC + 20, normal_bitrate); // averageBitRate
        enc_config.write_u32(RC + 24, normal_bitrate); // maxBitRate
        enc_config.write_u32(RC + 28, vbv); // vbvBufferSize (1-frame VBV)
        enc_config.write_u32(RC + 32, vbv); // vbvInitialDelay
        // Bitfield at RC + 36: clear enableAQ (0x08) and enableLookahead (0x20),
        // set enableMaxQP (0x02) and zeroReorderDelay (0x200).
        let mut rc_flags = enc_config.read_u32(RC + 36);
        rc_flags &= !(0x08 | 0x20);
        rc_flags |= 0x02 | 0x200;
        enc_config.write_u32(RC + 36, rc_flags);
        // maxQP (NV_ENC_QP: qpInterP, qpInterB, qpIntra) at RC + 52:
        let max_qp = config.max_qp.clamp(16, 51);
        enc_config.write_u32(RC + 52, max_qp);
        enc_config.write_u32(RC + 56, max_qp);
        enc_config.write_u32(RC + 60, max_qp);
        // lowDelayKeyFrameScale (u8) at RC + 92:
        enc_config.write_u8(RC + 92, 1);
        // multiPass at RC + 100: disabled (single-pass fastest)
        enc_config.write_u32(RC + 100, NV_ENC_MULTI_PASS_DISABLED);

        // NV_ENC_CONFIG_H264 at offset 168 inside NV_ENC_CONFIG:
        const H264: usize = 168;
        let mut h264_flags = enc_config.read_u32(H264);
        h264_flags |= 0x0000_1000; // repeatSPSPPS = 1
        h264_flags &= !(0x0000_0080 | 0x0000_0040 | 0x0000_0020); // disableSPSPPS=0, outputAUD=0, outputPictureTimingSEI=0
        enc_config.write_u32(H264, h264_flags);
        enc_config.write_u32(H264 + 8, NVENC_INFINITE_GOPLENGTH); // idrPeriod
        enc_config.write_u32(H264 + 44, 2); // entropyCodingMode = CAVLC (~0.5-1 ms faster than CABAC)

        // NV_ENC_CONFIG_H264_VUI_PARAMETERS at H264 + 72 (BT.709 studio range matching color.rs & stills):
        const VUI: usize = H264 + 72;
        enc_config.write_u32(VUI + 8, 1); // videoSignalTypePresentFlag = 1
        enc_config.write_u32(VUI + 12, 5); // videoFormat = unspecified
        enc_config.write_u32(VUI + 16, 0); // videoFullRangeFlag = 0 (studio 16..235)
        enc_config.write_u32(VUI + 20, 1); // colourDescriptionPresentFlag = 1
        enc_config.write_u32(VUI + 24, 1); // colourPrimaries = BT.709
        enc_config.write_u32(VUI + 28, 1); // transferCharacteristics = BT.709
        enc_config.write_u32(VUI + 32, 1); // colourMatrix = BT.709

        // 3. Initialize encoder.
        let mut init_params = RawBuf::<SZ_INIT_PARAMS>::zeroed();
        init_params.write_u32(0, NV_ENC_INITIALIZE_PARAMS_VER);
        init_params.write_guid(4, NV_ENC_CODEC_H264_GUID);
        init_params.write_guid(20, NV_ENC_PRESET_P1_GUID);
        init_params.write_u32(36, config.width); // encodeWidth
        init_params.write_u32(40, config.height); // encodeHeight
        init_params.write_u32(44, config.width); // darWidth
        init_params.write_u32(48, config.height); // darHeight
        init_params.write_u32(52, fps); // frameRateNum
        init_params.write_u32(56, 1); // frameRateDen
        init_params.write_u32(60, 0); // enableEncodeAsync = 0 (direct synchronous lock)
        init_params.write_u32(64, 1); // enablePTD = 1
        init_params.write_ptr(88, enc_config.as_mut_ptr()); // encodeConfig
        init_params.write_u32(96, config.width); // maxEncodeWidth
        init_params.write_u32(100, config.height); // maxEncodeHeight
        init_params.write_u32(136, NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY); // tuningInfo

        let st = unsafe { (api.initialize_encoder)(encoder, init_params.as_mut_ptr()) };
        if st != NV_ENC_SUCCESS {
            return Err(format!("nvEncInitializeEncoder failed (status={})", st));
        }

        // 4. Create 2 persistent BGRA input textures registered once with NVENC.
        let tex_desc = D3D11_TEXTURE2D_DESC {
            Width: config.width,
            Height: config.height,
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
        let make_slot = || -> Result<RegisteredSlot, String> {
            let mut tex = None;
            unsafe {
                device
                    .CreateTexture2D(&tex_desc, None, Some(&mut tex))
                    .map_err(|e| format!("CreateTexture2D(nvenc input): {}", e))?;
            }
            let tex = tex.ok_or_else(|| "nvenc input texture null".to_string())?;
            let mut reg = RawBuf::<SZ_REGISTER_RES>::zeroed();
            reg.write_u32(0, NV_ENC_REGISTER_RESOURCE_VER);
            reg.write_u32(4, NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX);
            reg.write_u32(8, config.width);
            reg.write_u32(12, config.height);
            reg.write_u32(16, 0); // pitch = 0 for DX11
            reg.write_u32(20, 0); // subResourceIndex = 0
            reg.write_ptr(24, tex.as_raw());
            reg.write_u32(40, NV_ENC_BUFFER_FORMAT_ARGB);
            reg.write_u32(44, NV_ENC_INPUT_IMAGE);
            let st = unsafe { (api.register_resource)(encoder, reg.as_mut_ptr()) };
            if st != NV_ENC_SUCCESS {
                return Err(format!("nvEncRegisterResource failed (status={})", st));
            }
            let reg_handle = reg.read_ptr(32);
            Ok(RegisteredSlot { tex, reg_handle })
        };
        let slot0 = make_slot()?;
        let slot1 = match make_slot() {
            Ok(s) => s,
            Err(e) => {
                unsafe {
                    let _ = (api.unregister_resource)(encoder, slot0.reg_handle);
                }
                return Err(e);
            }
        };

        // 5. Create persistent output bitstream buffer.
        let mut bs_req = RawBuf::<SZ_CREATE_BS>::zeroed();
        bs_req.write_u32(0, NV_ENC_CREATE_BITSTREAM_BUFFER_VER);
        let st = unsafe { (api.create_bitstream_buffer)(encoder, bs_req.as_mut_ptr()) };
        if st != NV_ENC_SUCCESS {
            unsafe {
                let _ = (api.unregister_resource)(encoder, slot0.reg_handle);
                let _ = (api.unregister_resource)(encoder, slot1.reg_handle);
            }
            return Err(format!("nvEncCreateBitstreamBuffer failed (status={})", st));
        }
        let bitstream = bs_req.read_ptr(16);

        Ok(Self {
            api,
            config,
            device,
            context,
            encoder,
            init_params,
            enc_config,
            slots: [slot0, slot1],
            slot_idx: 0,
            bitstream,
            opened_cache: Vec::new(),
            scaler: None,
            normal_bitrate,
            high_bitrate,
            bitrate_raised: false,
            frame_idx: 0,
            normalizer: AnnexBNormalizer::new(),
        })
    }

    fn open_shared_cached(&mut self, gpu: &GpuBgraFrame) -> Result<ID3D11Texture2D, String> {
        if gpu.shared_handle == 0 {
            return Err("GPU frame is not shareable".to_string());
        }
        if let Some((_, tex)) = self
            .opened_cache
            .iter()
            .find(|(h, _)| *h == gpu.shared_handle)
        {
            return Ok(tex.clone());
        }
        let mut opened: Option<ID3D11Texture2D> = None;
        unsafe {
            self.device
                .OpenSharedResource(HANDLE(gpu.shared_handle as _), &mut opened)
                .map_err(|e| format!("OpenSharedResource(nvenc): {}", e))?;
        }
        let tex = opened.ok_or_else(|| "opened nvenc shared texture null".to_string())?;
        if self.opened_cache.len() >= 16 {
            self.opened_cache.clear();
        }
        self.opened_cache.push((gpu.shared_handle, tex.clone()));
        Ok(tex)
    }

    fn update_bitrate_if_needed(&mut self, high_quality: bool) {
        if high_quality == self.bitrate_raised {
            return;
        }
        let target = if high_quality {
            self.high_bitrate
        } else {
            self.normal_bitrate
        };
        let vbv = (target / self.config.fps.max(1)).max(65_536);
        const RC: usize = 40;
        self.enc_config.write_u32(RC + 20, target);
        self.enc_config.write_u32(RC + 24, target);
        self.enc_config.write_u32(RC + 28, vbv);
        self.enc_config.write_u32(RC + 32, vbv);

        let mut recfg = RawBuf::<SZ_RECONFIG_PARAMS>::zeroed();
        recfg.write_u32(0, NV_ENC_RECONFIGURE_PARAMS_VER);
        recfg.0[8..8 + SZ_INIT_PARAMS].copy_from_slice(&self.init_params.0);
        // Ensure reInitEncodeParams.encodeConfig points to our updated enc_config.
        recfg.write_ptr(8 + 88, self.enc_config.as_mut_ptr());
        let st = unsafe { (self.api.reconfigure_encoder)(self.encoder, recfg.as_mut_ptr()) };
        if st == NV_ENC_SUCCESS {
            self.bitrate_raised = high_quality;
        }
    }

    fn populate_slot(
        &mut self,
        surface: &FrameSurface,
        stream_width: u32,
        stream_height: u32,
        crop: Option<(u32, u32, u32, u32)>,
        slot: usize,
    ) -> Result<(), String> {
        match surface {
            FrameSurface::GpuBgra(gpu) => {
                let src_tex = self.open_shared_cached(gpu)?;
                let (left, top, right, bottom) = if let Some((cx, cy, cw, ch)) = crop {
                    let sx = gpu.width as f64 / stream_width.max(1) as f64;
                    let sy = gpu.height as f64 / stream_height.max(1) as f64;
                    (
                        (cx as f64 * sx).round() as u32,
                        (cy as f64 * sy).round() as u32,
                        ((cx + cw) as f64 * sx).round() as u32,
                        ((cy + ch) as f64 * sy).round() as u32,
                    )
                } else {
                    (0, 0, gpu.width, gpu.height)
                };
                let crop_w = right.saturating_sub(left);
                let crop_h = bottom.saturating_sub(top);
                if crop_w == self.config.width && crop_h == self.config.height {
                    // Fast path: 1:1 GPU tile crop directly into the registered ARGB texture.
                    let src_box = D3D11_BOX {
                        left,
                        top,
                        front: 0,
                        right,
                        bottom,
                        back: 1,
                    };
                    unsafe {
                        self.context.CopySubresourceRegion(
                            &self.slots[slot].tex,
                            0,
                            0,
                            0,
                            0,
                            &src_tex,
                            0,
                            Some(&src_box),
                        );
                    }
                } else {
                    let need_scaler = !matches!(
                        &self.scaler,
                        Some(s) if s.src_w == gpu.width && s.src_h == gpu.height
                    );
                    if need_scaler {
                        self.scaler = Some(BgraScaler::new(
                            &self.device,
                            &self.context,
                            gpu.width,
                            gpu.height,
                            self.config.width,
                            self.config.height,
                            [&self.slots[0].tex, &self.slots[1].tex],
                        )?);
                    }
                    let rect = RECT {
                        left: left as i32,
                        top: top as i32,
                        right: right as i32,
                        bottom: bottom as i32,
                    };
                    self.scaler.as_ref().unwrap().blit(&src_tex, rect, slot)?;
                }
            }
            FrameSurface::CpuBgra(img) => {
                let resized_holder;
                let (buf, stride) = if img.width == stream_width && img.height == stream_height {
                    (img.data.as_slice(), img.stride)
                } else {
                    resized_holder = resize_bgra(
                        &img.data,
                        img.stride,
                        img.width,
                        img.height,
                        stream_width,
                        stream_height,
                    );
                    (resized_holder.as_slice(), (stream_width * 4) as usize)
                };
                let (cx, cy) = crop.map(|(x, y, _, _)| (x as usize, y as usize)).unwrap_or((0, 0));
                let offset = cy * stride + cx * 4;
                let (w, h) = (self.config.width as usize, self.config.height as usize);
                let row = w * 4;
                if h == 0 || stride < row || offset + (h - 1) * stride + row > buf.len() {
                    return Err(format!(
                        "CPU frame too small for a {}x{} tile at ({}, {})",
                        w, h, cx, cy
                    ));
                }
                unsafe {
                    self.context.UpdateSubresource(
                        &self.slots[slot].tex,
                        0,
                        None,
                        buf.as_ptr().add(offset) as *const _,
                        stride as u32,
                        0,
                    );
                }
            }
        }
        Ok(())
    }
}

impl Drop for NvEncH264Encoder {
    fn drop(&mut self) {
        unsafe {
            if !self.bitstream.is_null() {
                let _ = (self.api.destroy_bitstream_buffer)(self.encoder, self.bitstream);
            }
            for slot in &self.slots {
                if !slot.reg_handle.is_null() {
                    let _ = (self.api.unregister_resource)(self.encoder, slot.reg_handle);
                }
            }
            if !self.encoder.is_null() {
                let _ = (self.api.destroy_encoder)(self.encoder);
            }
        }
    }
}

impl VideoEncoder for NvEncH264Encoder {
    fn encode(
        &mut self,
        surface: &FrameSurface,
        stream_width: u32,
        stream_height: u32,
        crop: Option<(u32, u32, u32, u32)>,
        pts_micros: u64,
        force_keyframe: bool,
        high_quality: bool,
    ) -> Result<Option<EncodedSample>, String> {
        let vp_start = Instant::now();
        let slot = self.slot_idx;
        self.slot_idx ^= 1;
        self.populate_slot(surface, stream_width, stream_height, crop, slot)?;
        self.update_bitrate_if_needed(high_quality);
        perf::record_tile("vp", vp_start.elapsed());

        let mft_start = Instant::now();
        let mut map = RawBuf::<SZ_MAP_RES>::zeroed();
        map.write_u32(0, NV_ENC_MAP_INPUT_RESOURCE_VER);
        map.write_ptr(16, self.slots[slot].reg_handle);
        let st = unsafe { (self.api.map_input_resource)(self.encoder, map.as_mut_ptr()) };
        if st != NV_ENC_SUCCESS {
            return Err(format!("nvEncMapInputResource failed (status={})", st));
        }
        let mapped_res = map.read_ptr(24);
        let mapped_fmt = map.read_u32(32);

        let mut pic = RawBuf::<SZ_PIC_PARAMS>::zeroed();
        pic.write_u32(0, NV_ENC_PIC_PARAMS_VER);
        pic.write_u32(4, self.config.width); // inputWidth
        pic.write_u32(8, self.config.height); // inputHeight
        pic.write_u32(12, self.config.width); // inputPitch
        let flags = if force_keyframe {
            NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_OUTPUT_SPSPPS
        } else {
            0
        };
        pic.write_u32(16, flags);
        pic.write_u32(20, self.frame_idx);
        self.frame_idx = self.frame_idx.wrapping_add(1);
        pic.write_u64(24, pts_micros); // inputTimeStamp
        pic.write_u64(32, 1_000_000 / self.config.fps.max(1) as u64); // inputDuration
        pic.write_ptr(40, mapped_res); // inputBuffer
        pic.write_ptr(48, self.bitstream); // outputBitstream
        pic.write_u32(64, mapped_fmt); // bufferFmt
        pic.write_u32(68, NV_ENC_PIC_STRUCT_FRAME); // pictureStruct

        let enc_st = unsafe { (self.api.encode_picture)(self.encoder, pic.as_mut_ptr()) };
        if enc_st != NV_ENC_SUCCESS {
            unsafe {
                let _ = (self.api.unmap_input_resource)(self.encoder, mapped_res);
            }
            return Err(format!("nvEncEncodePicture failed (status={})", enc_st));
        }

        let mut lock = RawBuf::<SZ_LOCK_BS>::zeroed();
        lock.write_u32(0, NV_ENC_LOCK_BITSTREAM_VER);
        lock.write_ptr(8, self.bitstream);
        let lock_st = unsafe { (self.api.lock_bitstream)(self.encoder, lock.as_mut_ptr()) };
        if lock_st != NV_ENC_SUCCESS {
            unsafe {
                let _ = (self.api.unmap_input_resource)(self.encoder, mapped_res);
            }
            return Err(format!("nvEncLockBitstream failed (status={})", lock_st));
        }

        let bs_ptr = lock.read_ptr(56) as *const u8;
        let bs_len = lock.read_u32(36) as usize;
        let out_pts = lock.read_u64(40);
        let pic_type = lock.read_u32(64);
        let bytes = if !bs_ptr.is_null() && bs_len > 0 {
            unsafe { std::slice::from_raw_parts(bs_ptr, bs_len).to_vec() }
        } else {
            Vec::new()
        };

        unsafe {
            let _ = (self.api.unlock_bitstream)(self.encoder, self.bitstream);
            let _ = (self.api.unmap_input_resource)(self.encoder, mapped_res);
        }
        perf::record_tile("mft", mft_start.elapsed());

        let is_key = pic_type == NV_ENC_PIC_TYPE_IDR || pic_type == NV_ENC_PIC_TYPE_I;
        if let Some((annex_b, keyframe)) = self.normalizer.normalize(&bytes, is_key) {
            return Ok(Some(EncodedSample {
                annex_b,
                keyframe,
                pts_micros: if out_pts > 0 { out_pts } else { pts_micros },
            }));
        }
        Ok(None)
    }

    fn backend_name(&self) -> &str {
        "NVENC Direct H.264"
    }
}
