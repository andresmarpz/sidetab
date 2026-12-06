//! Media Foundation H.264 encoder MFT (hardware-first via `MFTEnumEx` with
//! `MFT_ENUM_FLAG_HARDWARE`, falling back to software `CLSID_CMSH264EncoderMFT`).
//!
//! Supports:
//! - Both asynchronous hardware MFTs (`MF_TRANSFORM_ASYNC` + `IMFMediaEventGenerator`) and
//!   synchronous MFTs (`CMSH264EncoderMFT`).
//! - GPU BGRA -> NV12 conversion + tile cropping via `ID3D11VideoProcessor` feeding
//!   `MFCreateDXGISurfaceBuffer` + `IMFDXGIDeviceManager` when the MFT is D3D11-aware.
//! - CPU BGRA -> NV12 path for `--fake-source` and software-MFT fallback.
//! - Low latency, zero B-frames, High profile, CBR, on-demand IDR (`AVEncVideoForceKeyFrame`),
//!   quality floor (`AVEncVideoMaxQP`), and Annex-B SPS/PPS normalization on every keyframe.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::OnceLock;
use std::time::Instant;

use windows::core::{Interface, GUID, VARIANT};
use windows::Win32::Foundation::{HANDLE, RECT};
use windows::Win32::Graphics::Direct3D::{
    D3D_DRIVER_TYPE_UNKNOWN, D3D_FEATURE_LEVEL_11_0, D3D_FEATURE_LEVEL_11_1,
};
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Multithread, ID3D11Texture2D,
    ID3D11VideoContext, ID3D11VideoContext1, ID3D11VideoDevice, ID3D11VideoProcessor,
    ID3D11VideoProcessorEnumerator, ID3D11VideoProcessorInputView,
    ID3D11VideoProcessorOutputView, D3D11_BIND_RENDER_TARGET, D3D11_CPU_ACCESS_READ,
    D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_CREATE_DEVICE_VIDEO_SUPPORT,
    D3D11_MAPPED_SUBRESOURCE, D3D11_MAP_READ, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC,
    D3D11_USAGE_DEFAULT, D3D11_USAGE_STAGING, D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE,
    D3D11_VIDEO_PROCESSOR_COLOR_SPACE, D3D11_VIDEO_PROCESSOR_CONTENT_DESC,
    D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC, D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC_0,
    D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC, D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC_0,
    D3D11_VIDEO_PROCESSOR_STREAM, D3D11_VIDEO_USAGE_PLAYBACK_NORMAL, D3D11_VPIV_DIMENSION_TEXTURE2D,
    D3D11_VPOV_DIMENSION_TEXTURE2D,
};
use windows::Win32::Graphics::Dxgi::Common::{
    DXGI_COLOR_SPACE_RGB_FULL_G22_NONE_P709, DXGI_COLOR_SPACE_YCBCR_STUDIO_G22_LEFT_P709,
    DXGI_FORMAT_NV12, DXGI_SAMPLE_DESC,
};
use windows::Win32::Graphics::Dxgi::{IDXGIAdapter1, IDXGIDevice, IDXGISurface};
use windows::Win32::Media::MediaFoundation::{
    eAVEncCommonRateControlMode_CBR, eAVEncCommonRateControlMode_LowDelayVBR,
    eAVEncH264VProfile_High, CLSID_MSH264EncoderMFT, ICodecAPI, IMFActivate, IMFMediaBuffer,
    IMFMediaEventGenerator, IMFMediaType, IMFSample, IMFTransform, IMFDXGIDeviceManager,
    MFCreateDXGIDeviceManager, MFCreateDXGISurfaceBuffer, MFCreateMediaType,
    MFCreateMemoryBuffer, MFCreateSample, MFT_CATEGORY_VIDEO_ENCODER,
    MFT_ENUM_FLAG_HARDWARE, MFT_ENUM_FLAG_SORTANDFILTER, MFT_FRIENDLY_NAME_Attribute,
    MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, MFT_MESSAGE_NOTIFY_END_OF_STREAM,
    MFT_MESSAGE_NOTIFY_START_OF_STREAM, MFT_MESSAGE_SET_D3D_MANAGER, MFT_OUTPUT_DATA_BUFFER,
    MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES, MFT_OUTPUT_STREAM_PROVIDES_SAMPLES,
    MFT_REGISTER_TYPE_INFO, MEDIA_EVENT_GENERATOR_GET_EVENT_FLAGS, MFMediaType_Video,
    MFNominalRange_16_235, MFSTARTUP_NOSOCKET, MFStartup, MFTEnumEx, MFVideoFormat_H264,
    MFVideoFormat_NV12, MFVideoInterlace_Progressive, MFVideoPrimaries_BT709,
    MFVideoTransFunc_709, MFVideoTransferMatrix_BT709, MFSampleExtension_CleanPoint,
    MF_E_TRANSFORM_NEED_MORE_INPUT, MF_E_TRANSFORM_STREAM_CHANGE, MF_MT_AVG_BITRATE,
    MF_MT_FRAME_RATE, MF_MT_FRAME_SIZE, MF_MT_INTERLACE_MODE, MF_MT_MAJOR_TYPE,
    MF_MT_MPEG2_PROFILE, MF_MT_MPEG_SEQUENCE_HEADER, MF_MT_PIXEL_ASPECT_RATIO, MF_MT_SUBTYPE,
    MF_MT_TRANSFER_FUNCTION, MF_MT_VIDEO_NOMINAL_RANGE, MF_MT_VIDEO_PRIMARIES, MF_MT_YUV_MATRIX,
    MF_SA_D3D11_AWARE, MF_TRANSFORM_ASYNC, MF_TRANSFORM_ASYNC_UNLOCK, MF_VERSION,
    METransformHaveOutput, METransformNeedInput,
};
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoTaskMemFree, CLSCTX_INPROC_SERVER,
    COINIT_MULTITHREADED,
};

use crate::color::{bgra_region_to_nv12, bgra_to_nv12, resize_bgra};
use crate::h264::AnnexBNormalizer;
use crate::perf;
use crate::platform::{EncodedSample, EncoderConfig, FrameSurface, GpuBgraFrame, VideoEncoder};
use crate::slog;

// Standard Media Foundation H.264 CodecAPI GUIDs (from codecapi.h).
const CODECAPI_AV_LOW_LATENCY_MODE: GUID = GUID::from_u128(0x9c27891a_ed7a_40e1_88e8_b22727a024ee);
const CODECAPI_AV_ENC_COMMON_RATE_CONTROL_MODE: GUID =
    GUID::from_u128(0x1c0608e9_370c_4710_8a58_cb6181c42423);
const CODECAPI_AV_ENC_COMMON_MEAN_BIT_RATE: GUID =
    GUID::from_u128(0xf7222374_2144_4815_b550_a37f8e12ee52);
const CODECAPI_AV_ENC_COMMON_MAX_BIT_RATE: GUID =
    GUID::from_u128(0x9651eae4_39b9_4ebf_85ef_d7f444ec7465);
const CODECAPI_AV_ENC_MPV_DEFAULT_B_PICTURE_COUNT: GUID =
    GUID::from_u128(0x8d390aac_dc5c_4200_b57f_814d04babab2);
const CODECAPI_AV_ENC_MPV_GOP_SIZE: GUID = GUID::from_u128(0x95f31b26_95a4_41aa_9303_246a7fc6eef1);
const CODECAPI_AV_ENC_VIDEO_FORCE_KEY_FRAME: GUID =
    GUID::from_u128(0x398c1b98_8353_475a_9ef2_8f265d260345);
const CODECAPI_AV_ENC_VIDEO_MAX_QP: GUID = GUID::from_u128(0xaa50c3e2_b207_402b_9557_74b9232320d1);
const CODECAPI_AV_ENC_COMMON_QUALITY_VS_SPEED: GUID =
    GUID::from_u128(0x98332df8_03cd_476b_89fa_3f9e442dec9f);
const CODECAPI_AV_ENC_H264_CABAC_ENABLE: GUID =
    GUID::from_u128(0xee6cad62_d305_4248_a50e_e1b255f7caf8);

static MF_INIT: OnceLock<Result<(), String>> = OnceLock::new();
static LOGGED_MAX_QP_UNSUPPORTED: AtomicBool = AtomicBool::new(false);
static LOGGED_CODEC_API: AtomicBool = AtomicBool::new(false);

fn ok_str(r: &windows::core::Result<()>) -> String {
    match r {
        Ok(()) => "ok".to_string(),
        Err(e) => format!("rejected({:#x})", e.code().0),
    }
}

fn ensure_mf_started() -> Result<(), String> {
    unsafe {
        let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
    }
    MF_INIT
        .get_or_init(|| unsafe {
            MFStartup(MF_VERSION, MFSTARTUP_NOSOCKET)
                .map_err(|e| format!("MFStartup failed: {}", e))
        })
        .clone()
}

fn pack_u64(hi: u32, lo: u32) -> u64 {
    ((hi as u64) << 32) | (lo as u64)
}

struct CachedInput {
    shared_handle: isize,
    _tex: ID3D11Texture2D,
    view: ID3D11VideoProcessorInputView,
}

struct GpuNv12Converter {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    video_device: ID3D11VideoDevice,
    video_context: ID3D11VideoContext,
    enumerator: ID3D11VideoProcessorEnumerator,
    processor: ID3D11VideoProcessor,
    nv12_ring: [(ID3D11Texture2D, ID3D11VideoProcessorOutputView); 2],
    nv12_slot: usize,
    input_cache: Vec<CachedInput>,
    last_src_rect: Option<RECT>,
    staging_nv12: Option<ID3D11Texture2D>,
    src_w: u32,
    src_h: u32,
    dst_w: u32,
    dst_h: u32,
}

impl GpuNv12Converter {
    fn new(
        device: &ID3D11Device,
        context: &ID3D11DeviceContext,
        src_w: u32,
        src_h: u32,
        dst_w: u32,
        dst_h: u32,
    ) -> Result<Self, String> {
        let video_device: ID3D11VideoDevice = device
            .cast()
            .map_err(|e| format!("ID3D11VideoDevice unavailable: {}", e))?;
        let video_context: ID3D11VideoContext = context
            .cast()
            .map_err(|e| format!("ID3D11VideoContext unavailable: {}", e))?;

        let content_desc = D3D11_VIDEO_PROCESSOR_CONTENT_DESC {
            InputFrameFormat: D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE,
            InputWidth: src_w,
            InputHeight: src_h,
            OutputWidth: dst_w,
            OutputHeight: dst_h,
            Usage: D3D11_VIDEO_USAGE_PLAYBACK_NORMAL,
            ..Default::default()
        };

        let enumerator = unsafe { video_device.CreateVideoProcessorEnumerator(&content_desc) }
            .map_err(|e| format!("CreateVideoProcessorEnumerator failed: {}", e))?;
        let processor = unsafe { video_device.CreateVideoProcessor(&enumerator, 0) }
            .map_err(|e| format!("CreateVideoProcessor failed: {}", e))?;

        // Disable automatic driver post-processing (noise reduction, edge enhancement, etc.)
        // and configure constant destination/output rects once.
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

        // Configure explicit Full-range sRGB/BT.709 RGB input -> Studio-range BT.709 NV12 output,
        // matching color.rs and H.264 BT.709 VUI so video matches lossless PNG stills accurately.
        if let Ok(vc1) = video_context.cast::<ID3D11VideoContext1>() {
            unsafe {
                vc1.VideoProcessorSetStreamColorSpace1(
                    &processor,
                    0,
                    DXGI_COLOR_SPACE_RGB_FULL_G22_NONE_P709,
                );
                vc1.VideoProcessorSetOutputColorSpace1(
                    &processor,
                    DXGI_COLOR_SPACE_YCBCR_STUDIO_G22_LEFT_P709,
                );
            }
        } else {
            // Fallback D3D11.0 color space bitfield:
            // Stream: RGB_Range=0 (full 0..255), YCbCr_Matrix=1 (BT.709), Nominal_Range=2 (0..255)
            // Output: RGB_Range=0, YCbCr_Matrix=1 (BT.709), Nominal_Range=1 (16..235)
            let in_cs = D3D11_VIDEO_PROCESSOR_COLOR_SPACE {
                _bitfield: (1 << 2) | (2 << 5),
            };
            let out_cs = D3D11_VIDEO_PROCESSOR_COLOR_SPACE {
                _bitfield: (1 << 2) | (1 << 5),
            };
            unsafe {
                video_context.VideoProcessorSetStreamColorSpace(&processor, 0, &in_cs);
                video_context.VideoProcessorSetOutputColorSpace(&processor, &out_cs);
            }
        }

        let nv12_desc = D3D11_TEXTURE2D_DESC {
            Width: dst_w,
            Height: dst_h,
            MipLevels: 1,
            ArraySize: 1,
            Format: DXGI_FORMAT_NV12,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            Usage: D3D11_USAGE_DEFAULT,
            BindFlags: D3D11_BIND_RENDER_TARGET.0 as u32,
            CPUAccessFlags: 0,
            MiscFlags: 0,
        };
        let ov_desc = D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC {
            ViewDimension: D3D11_VPOV_DIMENSION_TEXTURE2D,
            Anonymous: D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC_0 {
                Texture2D: Default::default(),
            },
        };
        let make_nv12_slot = || -> Result<(ID3D11Texture2D, ID3D11VideoProcessorOutputView), String> {
            let mut tex = None;
            unsafe {
                device
                    .CreateTexture2D(&nv12_desc, None, Some(&mut tex))
                    .map_err(|e| format!("CreateTexture2D(NV12) failed: {}", e))?;
            }
            let tex = tex.ok_or_else(|| "NV12 texture null".to_string())?;
            let mut ov = None;
            unsafe {
                video_device
                    .CreateVideoProcessorOutputView(&tex, &enumerator, &ov_desc, Some(&mut ov))
                    .map_err(|e| format!("CreateVideoProcessorOutputView failed: {}", e))?;
            }
            let ov = ov.ok_or_else(|| "output view null".to_string())?;
            Ok((tex, ov))
        };
        let nv12_ring = [make_nv12_slot()?, make_nv12_slot()?];

        Ok(Self {
            device: device.clone(),
            context: context.clone(),
            video_device,
            video_context,
            enumerator,
            processor,
            nv12_ring,
            nv12_slot: 0,
            input_cache: Vec::new(),
            last_src_rect: None,
            staging_nv12: None,
            src_w,
            src_h,
            dst_w,
            dst_h,
        })
    }

    fn input_view_for(&mut self, gpu: &GpuBgraFrame, use_shared: bool) -> Result<ID3D11VideoProcessorInputView, String> {
        if use_shared && gpu.shared_handle != 0 {
            if let Some(entry) = self.input_cache.iter().find(|c| c.shared_handle == gpu.shared_handle) {
                return Ok(entry.view.clone());
            }
            let mut opened: Option<ID3D11Texture2D> = None;
            unsafe {
                self.device
                    .OpenSharedResource(HANDLE(gpu.shared_handle as _), &mut opened)
                    .map_err(|e| format!("OpenSharedResource(tile) failed: {}", e))?;
            }
            let tex = opened.ok_or_else(|| "opened tile texture null".to_string())?;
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
                    .CreateVideoProcessorInputView(&tex, &self.enumerator, &iv_desc, Some(&mut iv))
                    .map_err(|e| format!("CreateVideoProcessorInputView failed: {}", e))?;
            }
            let view = iv.ok_or_else(|| "input view null".to_string())?;
            if self.input_cache.len() >= 16 {
                self.input_cache.clear();
            }
            self.input_cache.push(CachedInput {
                shared_handle: gpu.shared_handle,
                _tex: tex,
                view: view.clone(),
            });
            return Ok(view);
        }

        let iv_desc = D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC {
            FourCC: 0,
            ViewDimension: D3D11_VPIV_DIMENSION_TEXTURE2D,
            Anonymous: D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC_0 {
                Texture2D: Default::default(),
            },
        };
        let mut input_view: Option<ID3D11VideoProcessorInputView> = None;
        unsafe {
            self.video_device
                .CreateVideoProcessorInputView(
                    &gpu.texture,
                    &self.enumerator,
                    &iv_desc,
                    Some(&mut input_view),
                )
                .map_err(|e| format!("CreateVideoProcessorInputView failed: {}", e))?;
        }
        input_view.ok_or_else(|| "input view null".to_string())
    }

    fn convert(&mut self, gpu: &GpuBgraFrame, src_rect: RECT, use_shared: bool) -> Result<ID3D11Texture2D, String> {
        let input_view = self.input_view_for(gpu, use_shared)?;
        let slot = self.nv12_slot;
        self.nv12_slot ^= 1;
        let (nv12_tex, output_view) = &self.nv12_ring[slot];
        let mut streams = [D3D11_VIDEO_PROCESSOR_STREAM {
            Enable: true.into(),
            pInputSurface: std::mem::ManuallyDrop::new(Some(input_view)),
            ..Default::default()
        }];
        let res = unsafe {
            if self.last_src_rect != Some(src_rect) {
                self.video_context
                    .VideoProcessorSetStreamSourceRect(&self.processor, 0, true, Some(&src_rect));
                self.last_src_rect = Some(src_rect);
            }
            let res = self
                .video_context
                .VideoProcessorBlt(&self.processor, output_view, 0, &streams);
            std::mem::ManuallyDrop::drop(&mut streams[0].pInputSurface);
            res
        };
        res.map_err(|e| format!("VideoProcessorBlt failed: {}", e))?;
        Ok(nv12_tex.clone())
    }

    fn copy_nv12_to_cpu(&mut self, nv12_tex: &ID3D11Texture2D, dst: &mut Vec<u8>) -> Result<(), String> {
        if self.staging_nv12.is_none() {
            let desc = D3D11_TEXTURE2D_DESC {
                Width: self.dst_w,
                Height: self.dst_h,
                MipLevels: 1,
                ArraySize: 1,
                Format: DXGI_FORMAT_NV12,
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
                    .map_err(|e| format!("CreateTexture2D(NV12 staging) failed: {}", e))?;
            }
            self.staging_nv12 = tex;
        }
        let staging = self.staging_nv12.as_ref().unwrap().clone();
        let w = self.dst_w as usize;
        let h = self.dst_h as usize;
        dst.resize(w * h + w * (h / 2), 0);
        unsafe {
            self.context.CopyResource(&staging, nv12_tex);
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(|e| format!("Map(NV12 staging) failed: {}", e))?;
            let src_ptr = mapped.pData as *const u8;
            let pitch = mapped.RowPitch as usize;
            let rows = h + h / 2;
            for row in 0..rows {
                std::ptr::copy_nonoverlapping(
                    src_ptr.add(row * pitch),
                    dst.as_mut_ptr().add(row * w),
                    w,
                );
            }
            self.context.Unmap(&staging, 0);
        }
        Ok(())
    }
}

fn create_private_encoder_device(
    parent: &ID3D11Device,
) -> Option<(ID3D11Device, ID3D11DeviceContext)> {
    let adapter: IDXGIAdapter1 = unsafe {
        parent
            .cast::<IDXGIDevice>()
            .ok()?
            .GetAdapter()
            .ok()?
            .cast::<IDXGIAdapter1>()
            .ok()?
    };
    let levels = [D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0];
    let flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT;
    let mut device = None;
    let mut context = None;
    unsafe {
        D3D11CreateDevice(
            &adapter,
            D3D_DRIVER_TYPE_UNKNOWN,
            None,
            flags,
            Some(&levels),
            D3D11_SDK_VERSION,
            Some(&mut device),
            None,
            Some(&mut context),
        )
        .ok()?;
    }
    let device = device?;
    let context = context?;
    if let Ok(mt) = device.cast::<ID3D11Multithread>() {
        unsafe {
            let _ = mt.SetMultithreadProtected(true);
        }
    }
    Some((device, context))
}

pub struct MfH264Encoder {
    config: EncoderConfig,
    backend_name: String,
    transform: IMFTransform,
    codec_api: Option<ICodecAPI>,
    event_gen: Option<IMFMediaEventGenerator>,
    is_async: bool,
    uses_d3d_manager: bool,
    private_device: Option<(ID3D11Device, ID3D11DeviceContext)>,
    _dxgi_manager: Option<IMFDXGIDeviceManager>,
    input_stream_id: u32,
    output_stream_id: u32,
    provides_samples: bool,
    output_buf_size: u32,
    normal_bitrate: u32,
    high_bitrate: u32,
    bitrate_raised: bool,
    normalizer: AnnexBNormalizer,
    nv12_scratch: Vec<u8>,
    gpu_converter: Option<GpuNv12Converter>,
    pending_need_input: usize,
}

unsafe impl Send for MfH264Encoder {}

impl MfH264Encoder {
    pub fn new(config: EncoderConfig, d3d_device: Option<ID3D11Device>) -> Result<Self, String> {
        ensure_mf_started()?;

        if !config.force_software {
            match Self::try_hardware(config, d3d_device.clone()) {
                Ok(enc) => {
                    slog!(
                        "[encoder] using hardware Media Foundation H.264 MFT: {} ({}x{}@{}fps, {:.1} Mbps, d3d={})",
                        enc.backend_name,
                        config.width,
                        config.height,
                        config.fps,
                        config.bitrate_mbps,
                        enc.uses_d3d_manager
                    );
                    return Ok(enc);
                }
                Err(e) => {
                    slog!(
                        "[encoder] hardware H.264 MFT unavailable ({}); falling back to software CMSH264EncoderMFT",
                        e
                    );
                }
            }
        }

        let enc = Self::try_software(config)?;
        slog!(
            "[encoder] using software Media Foundation H.264 MFT: {} ({}x{}@{}fps, {:.1} Mbps)",
            enc.backend_name,
            config.width,
            config.height,
            config.fps,
            config.bitrate_mbps
        );
        Ok(enc)
    }

    fn try_hardware(
        config: EncoderConfig,
        d3d_device: Option<ID3D11Device>,
    ) -> Result<Self, String> {
        let in_type = MFT_REGISTER_TYPE_INFO {
            guidMajorType: MFMediaType_Video,
            guidSubtype: MFVideoFormat_NV12,
        };
        let out_type = MFT_REGISTER_TYPE_INFO {
            guidMajorType: MFMediaType_Video,
            guidSubtype: MFVideoFormat_H264,
        };
        let mut activates_ptr: *mut Option<IMFActivate> = std::ptr::null_mut();
        let mut count = 0u32;
        unsafe {
            MFTEnumEx(
                MFT_CATEGORY_VIDEO_ENCODER,
                MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_SORTANDFILTER,
                Some(&in_type),
                Some(&out_type),
                &mut activates_ptr,
                &mut count,
            )
            .map_err(|e| format!("MFTEnumEx failed: {}", e))?;
        }
        if count == 0 || activates_ptr.is_null() {
            return Err("no hardware H.264 MFT found".to_string());
        }

        let mut last_err = "no hardware H.264 MFT could be initialized".to_string();
        let slice = unsafe { std::slice::from_raw_parts(activates_ptr, count as usize) };
        let mut created = None;

        for item in slice {
            let Some(act) = item.as_ref() else {
                continue;
            };
            let friendly = read_activate_name(act).unwrap_or_else(|| "Hardware H.264 MFT".into());
            match unsafe { act.ActivateObject::<IMFTransform>() } {
                Ok(transform) => {
                    match Self::init_transform(transform, friendly, config, d3d_device.clone()) {
                        Ok(enc) => {
                            created = Some(enc);
                            break;
                        }
                        Err(e) => {
                            last_err = e;
                        }
                    }
                }
                Err(e) => {
                    last_err = format!("ActivateObject failed: {}", e);
                }
            }
        }

        unsafe {
            for item in std::slice::from_raw_parts_mut(activates_ptr, count as usize) {
                drop(item.take());
            }
            CoTaskMemFree(Some(activates_ptr as *const _));
        }

        created.ok_or(last_err)
    }

    fn try_software(config: EncoderConfig) -> Result<Self, String> {
        let transform: IMFTransform = unsafe {
            CoCreateInstance(&CLSID_MSH264EncoderMFT, None, CLSCTX_INPROC_SERVER)
        }
        .map_err(|e| format!("CoCreateInstance(CLSID_MSH264EncoderMFT) failed: {}", e))?;
        Self::init_transform(transform, "CMSH264EncoderMFT".into(), config, None)
    }

    fn init_transform(
        transform: IMFTransform,
        backend_name: String,
        config: EncoderConfig,
        d3d_device: Option<ID3D11Device>,
    ) -> Result<Self, String> {
        let mut is_async = false;
        let mut d3d11_aware = false;
        if let Ok(attrs) = unsafe { transform.GetAttributes() } {
            if unsafe { attrs.GetUINT32(&MF_TRANSFORM_ASYNC).unwrap_or(0) } != 0 {
                unsafe {
                    attrs
                        .SetUINT32(&MF_TRANSFORM_ASYNC_UNLOCK, 1)
                        .map_err(|e| format!("MF_TRANSFORM_ASYNC_UNLOCK failed: {}", e))?;
                }
                is_async = true;
            }
            d3d11_aware = unsafe { attrs.GetUINT32(&MF_SA_D3D11_AWARE).unwrap_or(0) } != 0;
        }

        let mut uses_d3d_manager = false;
        let mut dxgi_manager = None;
        let mut private_device = None;
        if d3d11_aware {
            if let Some(parent_dev) = d3d_device {
                // Give each encoder its own D3D11 device + context on the same adapter so parallel
                // tile encoders do not serialize on a single ID3D11Multithread / DXGIDeviceManager lock.
                let (enc_dev, enc_ctx_opt) = match create_private_encoder_device(&parent_dev) {
                    Some((dev, ctx)) => {
                        private_device = Some((dev.clone(), ctx.clone()));
                        (dev, Some(ctx))
                    }
                    None => (parent_dev, None),
                };
                let _ = enc_ctx_opt;
                let mut reset_token = 0u32;
                let mut mgr: Option<IMFDXGIDeviceManager> = None;
                if unsafe { MFCreateDXGIDeviceManager(&mut reset_token, &mut mgr) }.is_ok() {
                    if let Some(mgr) = mgr {
                        if unsafe { mgr.ResetDevice(&enc_dev, reset_token) }.is_ok()
                            && unsafe {
                                transform.ProcessMessage(
                                    MFT_MESSAGE_SET_D3D_MANAGER,
                                    mgr.as_raw() as usize,
                                )
                            }
                            .is_ok()
                        {
                            uses_d3d_manager = true;
                            dxgi_manager = Some(mgr);
                        }
                    }
                }
                if !uses_d3d_manager {
                    private_device = None;
                }
            }
        }

        let (input_stream_id, output_stream_id) = unsafe {
            let mut in_ids = [0u32; 1];
            let mut out_ids = [0u32; 1];
            if transform.GetStreamIDs(&mut in_ids, &mut out_ids).is_ok() {
                (in_ids[0], out_ids[0])
            } else {
                (0, 0)
            }
        };

        let normal_bitrate = ((config.bitrate_mbps * 1_000_000.0).round() as u32).max(100_000);
        let high_bitrate =
            ((config.high_quality_bitrate_mbps * 1_000_000.0).round() as u32).max(normal_bitrate);

        let codec_api = transform.cast::<ICodecAPI>().ok();
        if let Some(api) = codec_api.as_ref() {
            set_codec_api_pre(api, config, normal_bitrate);
        }

        // Output type: H.264 High profile.
        let out_type = make_h264_output_type(config.width, config.height, config.fps, normal_bitrate)?;
        unsafe { transform.SetOutputType(output_stream_id, &out_type, 0) }
            .map_err(|e| format!("SetOutputType(H264) failed: {}", e))?;

        // Input type: NV12.
        let in_type = make_nv12_input_type(config.width, config.height, config.fps)?;
        unsafe { transform.SetInputType(input_stream_id, &in_type, 0) }
            .map_err(|e| format!("SetInputType(NV12) failed: {}", e))?;

        if let Some(api) = codec_api.as_ref() {
            set_codec_api_post(api, config, normal_bitrate);
        }

        let mut normalizer = AnnexBNormalizer::new();
        if let Ok(actual_out) = unsafe { transform.GetOutputCurrentType(output_stream_id) } {
            if let Ok(len) = unsafe { actual_out.GetBlobSize(&MF_MT_MPEG_SEQUENCE_HEADER) } {
                if len > 0 && len < 4096 {
                    let mut blob = vec![0u8; len as usize];
                    if unsafe { actual_out.GetBlob(&MF_MT_MPEG_SEQUENCE_HEADER, &mut blob, None) }.is_ok() {
                        normalizer.seed_parameter_sets(&blob);
                    }
                }
            }
        }

        let out_info = unsafe { transform.GetOutputStreamInfo(output_stream_id) }
            .map_err(|e| format!("GetOutputStreamInfo failed: {}", e))?;
        let provides_samples = (out_info.dwFlags
            & (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES.0 | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES.0)
                as u32)
            != 0;
        let output_buf_size = out_info.cbSize.max(1024 * 1024);

        let event_gen = if is_async {
            Some(
                transform
                    .cast::<IMFMediaEventGenerator>()
                    .map_err(|e| format!("async MFT missing IMFMediaEventGenerator: {}", e))?,
            )
        } else {
            None
        };

        unsafe {
            let _ = transform.ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0);
            let _ = transform.ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);
        }

        Ok(Self {
            config,
            backend_name,
            transform,
            codec_api,
            event_gen,
            is_async,
            uses_d3d_manager,
            private_device,
            _dxgi_manager: dxgi_manager,
            input_stream_id,
            output_stream_id,
            provides_samples,
            output_buf_size,
            normal_bitrate,
            high_bitrate,
            bitrate_raised: false,
            normalizer,
            nv12_scratch: Vec::new(),
            gpu_converter: None,
            pending_need_input: 0,
        })
    }

    fn build_input_sample(
        &mut self,
        surface: &FrameSurface,
        stream_width: u32,
        stream_height: u32,
        crop: Option<(u32, u32, u32, u32)>,
        pts_micros: u64,
    ) -> Result<IMFSample, String> {
        let sample =
            unsafe { MFCreateSample() }.map_err(|e| format!("MFCreateSample failed: {}", e))?;
        let duration_100ns = (10_000_000i64) / (self.config.fps.max(1) as i64);
        unsafe {
            sample
                .SetSampleTime((pts_micros as i64) * 10)
                .map_err(|e| format!("SetSampleTime failed: {}", e))?;
            sample
                .SetSampleDuration(duration_100ns)
                .map_err(|e| format!("SetSampleDuration failed: {}", e))?;
        }

        match surface {
            FrameSurface::CpuBgra(img) => {
                let resized_holder;
                let (buf_slice, buf_stride) = if img.width == stream_width && img.height == stream_height {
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
                if let Some((cx, cy, cw, ch)) = crop {
                    bgra_region_to_nv12(buf_slice, buf_stride, cx, cy, cw, ch, &mut self.nv12_scratch);
                } else {
                    bgra_to_nv12(
                        buf_slice,
                        buf_stride,
                        self.config.width,
                        self.config.height,
                        &mut self.nv12_scratch,
                    );
                }
                let mf_buf = make_memory_buffer(&self.nv12_scratch)?;
                unsafe {
                    sample
                        .AddBuffer(&mf_buf)
                        .map_err(|e| format!("AddBuffer(NV12) failed: {}", e))?;
                }
            }
            FrameSurface::GpuBgra(gpu) => {
                self.attach_gpu_frame(&sample, gpu, stream_width, stream_height, crop)?;
            }
        }
        Ok(sample)
    }

    fn attach_gpu_frame(
        &mut self,
        sample: &IMFSample,
        gpu: &GpuBgraFrame,
        stream_width: u32,
        stream_height: u32,
        crop: Option<(u32, u32, u32, u32)>,
    ) -> Result<(), String> {
        let use_shared = self.private_device.is_some() && gpu.shared_handle != 0;
        let need_new = match &self.gpu_converter {
            Some(conv) => {
                conv.src_w != gpu.width
                    || conv.src_h != gpu.height
                    || conv.dst_w != self.config.width
                    || conv.dst_h != self.config.height
            }
            None => true,
        };
        if need_new {
            let (dev, ctx) = match &self.private_device {
                Some((d, c)) if use_shared => (d, c),
                _ => (&gpu.device, &gpu.context),
            };
            self.gpu_converter = Some(GpuNv12Converter::new(
                dev,
                ctx,
                gpu.width,
                gpu.height,
                self.config.width,
                self.config.height,
            )?);
        }

        let src_rect = if let Some((cx, cy, cw, ch)) = crop {
            let sx = gpu.width as f64 / stream_width.max(1) as f64;
            let sy = gpu.height as f64 / stream_height.max(1) as f64;
            RECT {
                left: (cx as f64 * sx).round() as i32,
                top: (cy as f64 * sy).round() as i32,
                right: ((cx + cw) as f64 * sx).round() as i32,
                bottom: ((cy + ch) as f64 * sy).round() as i32,
            }
        } else {
            RECT {
                left: 0,
                top: 0,
                right: gpu.width as i32,
                bottom: gpu.height as i32,
            }
        };

        let conv = self.gpu_converter.as_mut().unwrap();
        let nv12_tex = conv.convert(gpu, src_rect, use_shared)?;

        if self.uses_d3d_manager {
            let surface: IDXGISurface = nv12_tex
                .cast()
                .map_err(|e| format!("QI IDXGISurface failed: {}", e))?;
            let buf = unsafe {
                MFCreateDXGISurfaceBuffer(&ID3D11Texture2D::IID, &surface, 0, false)
            }
            .map_err(|e| format!("MFCreateDXGISurfaceBuffer failed: {}", e))?;
            unsafe {
                sample
                    .AddBuffer(&buf)
                    .map_err(|e| format!("AddBuffer(DXGI) failed: {}", e))?;
            }
        } else {
            conv.copy_nv12_to_cpu(&nv12_tex, &mut self.nv12_scratch)?;
            let buf = make_memory_buffer(&self.nv12_scratch)?;
            unsafe {
                sample
                    .AddBuffer(&buf)
                    .map_err(|e| format!("AddBuffer(NV12 CPU) failed: {}", e))?;
            }
        }
        Ok(())
    }

    fn pull_one_output(&mut self, fallback_pts: u64) -> Result<Option<EncodedSample>, String> {
        loop {
            let mut out_sample: Option<IMFSample> = None;
            if !self.provides_samples {
                let s = unsafe { MFCreateSample() }
                    .map_err(|e| format!("MFCreateSample(out) failed: {}", e))?;
                let b = unsafe { MFCreateMemoryBuffer(self.output_buf_size) }
                    .map_err(|e| format!("MFCreateMemoryBuffer(out) failed: {}", e))?;
                unsafe {
                    s.AddBuffer(&b)
                        .map_err(|e| format!("AddBuffer(out) failed: {}", e))?;
                }
                out_sample = Some(s);
            }

            let mut out_bufs = [MFT_OUTPUT_DATA_BUFFER {
                dwStreamID: self.output_stream_id,
                pSample: std::mem::ManuallyDrop::new(out_sample),
                dwStatus: 0,
                pEvents: std::mem::ManuallyDrop::new(None),
            }];
            let mut status = 0u32;
            let res = unsafe { self.transform.ProcessOutput(0, &mut out_bufs, &mut status) };

            let taken_sample = unsafe { std::mem::ManuallyDrop::take(&mut out_bufs[0].pSample) };
            let _taken_events = unsafe { std::mem::ManuallyDrop::take(&mut out_bufs[0].pEvents) };

            match res {
                Ok(()) => {
                    let Some(sample) = taken_sample else {
                        return Ok(None);
                    };
                    let bytes = extract_sample_bytes(&sample)?;
                    let clean_point = unsafe {
                        sample.GetUINT32(&MFSampleExtension_CleanPoint).unwrap_or(0) != 0
                    };
                    let sample_pts = unsafe {
                        sample
                            .GetSampleTime()
                            .ok()
                            .filter(|&t| t >= 0)
                            .map(|t| (t / 10) as u64)
                            .unwrap_or(fallback_pts)
                    };
                    if let Some((annex_b, keyframe)) = self.normalizer.normalize(&bytes, clean_point)
                    {
                        return Ok(Some(EncodedSample {
                            annex_b,
                            keyframe,
                            pts_micros: sample_pts,
                        }));
                    }
                    return Ok(None);
                }
                Err(err) if err.code() == MF_E_TRANSFORM_NEED_MORE_INPUT => {
                    return Ok(None);
                }
                Err(err) if err.code() == MF_E_TRANSFORM_STREAM_CHANGE => {
                    if let Ok(new_type) = unsafe {
                        self.transform
                            .GetOutputAvailableType(self.output_stream_id, 0)
                    } {
                        let _ = unsafe {
                            self.transform
                                .SetOutputType(self.output_stream_id, &new_type, 0)
                        };
                        if let Ok(len) = unsafe { new_type.GetBlobSize(&MF_MT_MPEG_SEQUENCE_HEADER) }
                        {
                            if len > 0 && len < 4096 {
                                let mut blob = vec![0u8; len as usize];
                                if unsafe {
                                    new_type.GetBlob(&MF_MT_MPEG_SEQUENCE_HEADER, &mut blob, None)
                                }
                                .is_ok()
                                {
                                    self.normalizer.seed_parameter_sets(&blob);
                                }
                            }
                        }
                    }
                    continue;
                }
                Err(err) => {
                    return Err(format!("ProcessOutput failed: {}", err));
                }
            }
        }
    }

    fn apply_per_frame_codec_api(&mut self, force_keyframe: bool, high_quality: bool) {
        let Some(api) = self.codec_api.as_ref() else {
            return;
        };
        if self.bitrate_raised && !high_quality {
            let v = VARIANT::from(self.normal_bitrate);
            let _ = unsafe { api.SetValue(&CODECAPI_AV_ENC_COMMON_MEAN_BIT_RATE, &v) };
            self.bitrate_raised = false;
        }
        if high_quality && !self.bitrate_raised {
            let v = VARIANT::from(self.high_bitrate);
            let _ = unsafe { api.SetValue(&CODECAPI_AV_ENC_COMMON_MEAN_BIT_RATE, &v) };
            self.bitrate_raised = true;
        }
        if force_keyframe {
            let v = VARIANT::from(1u32);
            let _ = unsafe { api.SetValue(&CODECAPI_AV_ENC_VIDEO_FORCE_KEY_FRAME, &v) };
        }
    }
}

impl Drop for MfH264Encoder {
    fn drop(&mut self) {
        unsafe {
            let _ = self
                .transform
                .ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0);
        }
    }
}

impl VideoEncoder for MfH264Encoder {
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
        let sample =
            self.build_input_sample(surface, stream_width, stream_height, crop, pts_micros)?;
        self.apply_per_frame_codec_api(force_keyframe, high_quality);
        perf::record_tile("vp", vp_start.elapsed());

        if self.is_async {
            let gen = self
                .event_gen
                .as_ref()
                .ok_or_else(|| "missing event generator".to_string())?
                .clone();

            // Wait until the async MFT asks for input (draining any pending output along the way).
            let wait_start = Instant::now();
            while self.pending_need_input == 0 {
                let ev = unsafe { gen.GetEvent(MEDIA_EVENT_GENERATOR_GET_EVENT_FLAGS(0)) }
                    .map_err(|e| format!("async MFT GetEvent failed: {}", e))?;
                let et = unsafe { ev.GetType() }
                    .map_err(|e| format!("IMFMediaEvent::GetType failed: {}", e))?;
                if et == METransformNeedInput.0 as u32 {
                    self.pending_need_input += 1;
                } else if et == METransformHaveOutput.0 as u32 {
                    let _ = self.pull_one_output(pts_micros)?;
                }
            }
            perf::record_tile("wait_in", wait_start.elapsed());
            self.pending_need_input -= 1;
            let mft_start = Instant::now();
            unsafe { self.transform.ProcessInput(self.input_stream_id, &sample, 0) }
                .map_err(|e| format!("async ProcessInput failed: {}", e))?;

            // Wait for output sample from this frame.
            for _ in 0..8 {
                let ev = unsafe { gen.GetEvent(MEDIA_EVENT_GENERATOR_GET_EVENT_FLAGS(0)) }
                    .map_err(|e| format!("async MFT GetEvent(out) failed: {}", e))?;
                let et = unsafe { ev.GetType() }
                    .map_err(|e| format!("IMFMediaEvent::GetType failed: {}", e))?;
                if et == METransformNeedInput.0 as u32 {
                    self.pending_need_input += 1;
                } else if et == METransformHaveOutput.0 as u32 {
                    if let Some(out) = self.pull_one_output(pts_micros)? {
                        perf::record_tile("mft", mft_start.elapsed());
                        return Ok(Some(out));
                    }
                }
            }
            perf::record_tile("mft_noout", mft_start.elapsed());
            Ok(None)
        } else {
            let mft_start = Instant::now();
            unsafe { self.transform.ProcessInput(self.input_stream_id, &sample, 0) }
                .map_err(|e| format!("ProcessInput failed: {}", e))?;
            let mut latest = None;
            while let Some(out) = self.pull_one_output(pts_micros)? {
                latest = Some(out);
            }
            perf::record_tile("mft", mft_start.elapsed());
            Ok(latest)
        }
    }

    fn backend_name(&self) -> &str {
        &self.backend_name
    }
}

fn make_h264_output_type(
    width: u32,
    height: u32,
    fps: u32,
    bitrate_bps: u32,
) -> Result<IMFMediaType, String> {
    let mt = unsafe { MFCreateMediaType() }.map_err(|e| format!("MFCreateMediaType: {}", e))?;
    unsafe {
        mt.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)
            .map_err(|e| format!("SetGUID(major): {}", e))?;
        mt.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_H264)
            .map_err(|e| format!("SetGUID(H264): {}", e))?;
        mt.SetUINT32(&MF_MT_AVG_BITRATE, bitrate_bps)
            .map_err(|e| format!("SetUINT32(bitrate): {}", e))?;
        mt.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)
            .map_err(|e| format!("SetUINT32(interlace): {}", e))?;
        mt.SetUINT64(&MF_MT_FRAME_SIZE, pack_u64(width, height))
            .map_err(|e| format!("SetUINT64(size): {}", e))?;
        mt.SetUINT64(&MF_MT_FRAME_RATE, pack_u64(fps.max(1), 1))
            .map_err(|e| format!("SetUINT64(fps): {}", e))?;
        mt.SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, pack_u64(1, 1))
            .map_err(|e| format!("SetUINT64(par): {}", e))?;
        let _ = mt.SetUINT32(&MF_MT_MPEG2_PROFILE, eAVEncH264VProfile_High.0 as u32);
        let _ = mt.SetUINT32(&MF_MT_YUV_MATRIX, MFVideoTransferMatrix_BT709.0 as u32);
        let _ = mt.SetUINT32(&MF_MT_VIDEO_NOMINAL_RANGE, MFNominalRange_16_235.0 as u32);
        let _ = mt.SetUINT32(&MF_MT_VIDEO_PRIMARIES, MFVideoPrimaries_BT709.0 as u32);
        let _ = mt.SetUINT32(&MF_MT_TRANSFER_FUNCTION, MFVideoTransFunc_709.0 as u32);
    }
    Ok(mt)
}

fn make_nv12_input_type(width: u32, height: u32, fps: u32) -> Result<IMFMediaType, String> {
    let mt = unsafe { MFCreateMediaType() }.map_err(|e| format!("MFCreateMediaType: {}", e))?;
    unsafe {
        mt.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)
            .map_err(|e| format!("SetGUID(major): {}", e))?;
        mt.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_NV12)
            .map_err(|e| format!("SetGUID(NV12): {}", e))?;
        mt.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)
            .map_err(|e| format!("SetUINT32(interlace): {}", e))?;
        mt.SetUINT64(&MF_MT_FRAME_SIZE, pack_u64(width, height))
            .map_err(|e| format!("SetUINT64(size): {}", e))?;
        mt.SetUINT64(&MF_MT_FRAME_RATE, pack_u64(fps.max(1), 1))
            .map_err(|e| format!("SetUINT64(fps): {}", e))?;
        mt.SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, pack_u64(1, 1))
            .map_err(|e| format!("SetUINT64(par): {}", e))?;
        let _ = mt.SetUINT32(&MF_MT_YUV_MATRIX, MFVideoTransferMatrix_BT709.0 as u32);
        let _ = mt.SetUINT32(&MF_MT_VIDEO_NOMINAL_RANGE, MFNominalRange_16_235.0 as u32);
        let _ = mt.SetUINT32(&MF_MT_VIDEO_PRIMARIES, MFVideoPrimaries_BT709.0 as u32);
        let _ = mt.SetUINT32(&MF_MT_TRANSFER_FUNCTION, MFVideoTransFunc_709.0 as u32);
    }
    Ok(mt)
}

fn set_codec_api_pre(api: &ICodecAPI, config: EncoderConfig, bitrate_bps: u32) {
    unsafe {
        let _ = api.SetValue(&CODECAPI_AV_LOW_LATENCY_MODE, &VARIANT::from(true));
        let bframes =
            api.SetValue(&CODECAPI_AV_ENC_MPV_DEFAULT_B_PICTURE_COUNT, &VARIANT::from(0u32));
        let mut rc = api.SetValue(
            &CODECAPI_AV_ENC_COMMON_RATE_CONTROL_MODE,
            &VARIANT::from(eAVEncCommonRateControlMode_CBR.0 as u32),
        );
        if rc.is_err() {
            rc = api.SetValue(
                &CODECAPI_AV_ENC_COMMON_RATE_CONTROL_MODE,
                &VARIANT::from(eAVEncCommonRateControlMode_LowDelayVBR.0 as u32),
            );
        }
        let _ = api.SetValue(&CODECAPI_AV_ENC_COMMON_MEAN_BIT_RATE, &VARIANT::from(bitrate_bps));
        let _ = api.SetValue(
            &CODECAPI_AV_ENC_COMMON_MAX_BIT_RATE,
            &VARIANT::from(bitrate_bps.saturating_mul(2)),
        );
        let _ = api.SetValue(
            &CODECAPI_AV_ENC_MPV_GOP_SIZE,
            &VARIANT::from(config.fps.max(1).saturating_mul(30)),
        );
        let _ = api.SetValue(&CODECAPI_AV_ENC_H264_CABAC_ENABLE, &VARIANT::from(true));
        // 0 = fastest preset. NVENC's default preset needed ~60% of the engine for four
        // 1200x800 tiles at ~45 fps on real desktop content; the fastest preset roughly halves
        // per-tile encode time (scroll set.encode 16 -> 9 ms p50) at the same bitrate.
        let qvs = api.SetValue(&CODECAPI_AV_ENC_COMMON_QUALITY_VS_SPEED, &VARIANT::from(0u32));
        let low_latency = api.SetValue(&CODECAPI_AV_LOW_LATENCY_MODE, &VARIANT::from(true));
        if !LOGGED_CODEC_API.swap(true, Ordering::Relaxed) {
            slog!(
                "[encoder] codec api: lowLatency={} qualityVsSpeed=0 {} cbr={} bframes=0 {}",
                ok_str(&low_latency),
                ok_str(&qvs),
                ok_str(&rc),
                ok_str(&bframes)
            );
        }
    }
}

fn set_codec_api_post(api: &ICodecAPI, config: EncoderConfig, bitrate_bps: u32) {
    unsafe {
        let _ = api.SetValue(&CODECAPI_AV_LOW_LATENCY_MODE, &VARIANT::from(true));
        let _ = api.SetValue(&CODECAPI_AV_ENC_MPV_DEFAULT_B_PICTURE_COUNT, &VARIANT::from(0u32));
        let _ = api.SetValue(&CODECAPI_AV_ENC_COMMON_MEAN_BIT_RATE, &VARIANT::from(bitrate_bps));
        let qp_res = api.SetValue(&CODECAPI_AV_ENC_VIDEO_MAX_QP, &VARIANT::from(config.max_qp));
        if let Err(err) = qp_res {
            if !LOGGED_MAX_QP_UNSUPPORTED.swap(true, Ordering::Relaxed) {
                slog!(
                    "[encoder] CODECAPI_AVEncVideoMaxQP not supported ({})",
                    err
                );
            }
        }
    }
}

fn make_memory_buffer(bytes: &[u8]) -> Result<IMFMediaBuffer, String> {
    let buf = unsafe { MFCreateMemoryBuffer(bytes.len() as u32) }
        .map_err(|e| format!("MFCreateMemoryBuffer failed: {}", e))?;
    unsafe {
        let mut ptr: *mut u8 = std::ptr::null_mut();
        buf.Lock(&mut ptr, None, None)
            .map_err(|e| format!("IMFMediaBuffer::Lock failed: {}", e))?;
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), ptr, bytes.len());
        buf.Unlock()
            .map_err(|e| format!("IMFMediaBuffer::Unlock failed: {}", e))?;
        buf.SetCurrentLength(bytes.len() as u32)
            .map_err(|e| format!("SetCurrentLength failed: {}", e))?;
    }
    Ok(buf)
}

fn extract_sample_bytes(sample: &IMFSample) -> Result<Vec<u8>, String> {
    let buf = unsafe { sample.ConvertToContiguousBuffer() }
        .map_err(|e| format!("ConvertToContiguousBuffer failed: {}", e))?;
    unsafe {
        let mut ptr: *mut u8 = std::ptr::null_mut();
        let mut cur_len = 0u32;
        buf.Lock(&mut ptr, None, Some(&mut cur_len))
            .map_err(|e| format!("Lock(out) failed: {}", e))?;
        let data = std::slice::from_raw_parts(ptr, cur_len as usize).to_vec();
        let _ = buf.Unlock();
        Ok(data)
    }
}

fn read_activate_name(act: &IMFActivate) -> Option<String> {
    unsafe {
        let len = act.GetStringLength(&MFT_FRIENDLY_NAME_Attribute).ok()? as usize;
        let mut buf = vec![0u16; len + 1];
        act.GetString(&MFT_FRIENDLY_NAME_Attribute, &mut buf, None)
            .ok()?;
        let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        Some(String::from_utf16_lossy(&buf[..end]))
    }
}
