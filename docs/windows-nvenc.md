# Direct NVENC SDK Path for Windows (`nvEncodeAPI64.dll`)

## Motivation & Measured MFT Bottleneck

On Windows 11 with an NVIDIA GeForce RTX 2070 SUPER (driver `610.88`, Turing 7th-gen NVENC,
2400×1600 2×2 tiles of 1200×800), isolating each stage after removing shared-device lock
contention (commit `1df1c08`, per-tile D3D11 devices + cached VP input views) showed:

| Stage (60 Hz `video` / `scroll`, P5 735–1485 MHz) | p50 (ms) | p95 (ms) | Notes |
|---|---:|---:|---|
| `ID3D11VideoProcessorBlt` (GPU time, measured via event query) | 1.0–1.3 | 1.8–2.1 | Runs BGRA→NV12 per tile before encode |
| `NVIDIA H.264 Encoder MFT` (`ProcessInput` → `ProcessOutput`, post-VP) | 2.6–3.5 | 4.1–5.9 | Per tile; async `GetEvent` + COM/DXGI manager overhead |
| **Combined `set.encode` (4 tiles)** | **5.2–6.9** | **6.6–8.7** | Exceeds the ≤ 5.0 ms target on 60 Hz `scroll`/`drag`/`video` and 120 Hz `scroll` |

Even with `CODECAPI_AVLowLatencyMode = true`, `CODECAPI_AVEncCommonQualityVsSpeed = 0`, and
`LowDelayVBR`, Media Foundation's `NVIDIA H.264 Encoder MFT` cannot meet ≤ 5.0 ms per tile set
because:

1. **Mandatory BGRA→NV12 pre-pass**: The MFT only accepts NV12 (`MFVideoFormat_NV12`), adding
   1.0–1.3 ms p50 / 2.0 ms p95 per tile in `ID3D11VideoProcessorBlt`. Turing+ NVENC natively
   ingests `NV_ENC_BUFFER_FORMAT_ARGB` (`DXGI_FORMAT_B8G8R8A8_UNORM`) on-silicon via a single
   `CopySubresourceRegion` (~0.05 ms).
2. **MFT wrapper & surface-mapping overhead**: Every frame passes through `MFCreateSample`,
   `MFCreateDXGISurfaceBuffer`, `IMFDXGIDeviceManager::LockDevice`, per-frame surface mapping,
   and an async `IMFMediaEventGenerator::GetEvent` worker-thread hop.
3. **Coarse preset control**: The MFT exposes only `AVEncCommonQualityVsSpeed` and rejects
   `AVEncMPVDefaultBPictureCount` and `AVEncVideoMaxQP` (`0x80070057`), whereas the NVENC API
   exposes `NV_ENC_PRESET_P1_GUID` + `NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY`, `zeroReorderDelay`,
   single-frame VBV, `repeatSPSPPS`, and `maxQP`.

## Implementation

`engine/native/win/nvenc.cpp` implements the direct NVENC encoder via runtime loading of
`nvEncodeAPI64.dll` (shipped in `System32` with all NVIDIA display drivers). The encoder
wrapper in `engine/native/win/encoder.cpp` tries the paths in order:

- **Zero build/packaging dependencies**: Loaded dynamically from System32 with `LoadLibraryExW("nvEncodeAPI64.dll", LOAD_LIBRARY_SEARCH_SYSTEM32)`
  and `GetProcAddress("NvEncodeAPICreateInstance")`. Struct layouts follow NVENC API v11.1 / v12.x
  (supported by driver 520+, verified on `610.88`). Cross-compiles with `scripts/windows-sdk.sh`
  unchanged.
- **Fallback chain**:
  1. Direct NVENC (`engine/native/win/nvenc.cpp`) when the D3D11 device is an NVIDIA adapter
     (`VendorId == 0x10DE`), `nvEncodeAPI64.dll` loads, and session initialization succeeds.
  2. Hardware Media Foundation MFT (`engine/native/win/media_foundation.cpp`, for AMD/Intel GPUs
     or if the NVENC session limit is hit).
  3. Software `CMSH264EncoderMFT`.
- **Direct GPU input path (zero VideoProcessor)**:
  - Each tile encoder keeps its own private `ID3D11Device` + `ID3D11DeviceContext` on the NVIDIA
    adapter and caches `OpenSharedResource` per capture ring slot (`shared_handle`).
  - Pre-allocates a small pool (2 slots) of `tile_w × tile_h` `DXGI_FORMAT_B8G8R8A8_UNORM`
    D3D11 textures registered **once** at init via `nvEncRegisterResource(..., NV_ENC_BUFFER_FORMAT_ARGB)`.
  - Per frame (native 1:1 crop): `CopySubresourceRegion` crops the tile from the shared capture
    texture straight into the registered input texture (~0.05 ms, no VideoProcessor), then
    `nvEncMapInputResource` → `nvEncEncodePicture` → `nvEncLockBitstream` → `nvEncUnlockBitstream`
    → `nvEncUnmapInputResource`.
  - When scaling is needed (hybrid scaled rungs where `crop == None` and `src != dst`): falls back
    to `ID3D11VideoProcessor` (or MFT) for clean bilinear scaling.
- **Low-latency H.264 configuration**:
  - Codec: `NV_ENC_CODEC_H264_GUID`, Profile: High (`NV_ENC_H264_PROFILE_HIGH_GUID`).
  - Preset: `NV_ENC_PRESET_P1_GUID`, Tuning: `NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY` (queried via
    `nvEncGetEncodePresetConfigEx`).
  - `frameIntervalP = 1` (IPPP, zero B-frames), `gopLength = NVENC_INFINITE_GOPLENGTH`,
    `idrPeriod = NVENC_INFINITE_GOPLENGTH`.
  - Rate control: `NV_ENC_PARAMS_RC_CBR` with `lowDelayKeyFrameScale = 1`, `vbvBufferSize =
    averageBitRate / fps` (1-frame VBV), `enableMaxQP = 1` (`maxQP = config.max_qp`),
    `zeroReorderDelay = 1`.
  - H.264 VUI: `colourDescriptionPresentFlag = 1`, BT.709 (`colourPrimaries = 1`,
    `transferCharacteristics = 1`, `colourMatrix = 1`), `videoFullRangeFlag = 0` (studio range)
    so decoded colors match lossless PNG stills.
  - `repeatSPSPPS = 1`, `disableSPSPPS = 0`, `outputAUD = 0`.
  - On-demand IDR: `NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_OUTPUT_SPSPPS`.
  - Dynamic bitrate boost (`high_quality`): `nvEncReconfigureEncoder` updating `averageBitRate`
    without IDR reset.

## Risks & Mitigations

- **Consumer GeForce session limit**: Drivers 551+ allow 8 concurrent NVENC sessions (4 native
  tiles + 1 hybrid scaled rung = 5 sessions). If a background app (OBS, ShadowPlay) exhausts
  sessions, `nvEncOpenEncodeSessionEx` fails with `NV_ENC_ERR_OUT_OF_MEMORY` /
  `NV_ENC_ERR_INCOMPATIBLE_CLIENT_KEY`, and Sidetab transparently falls back to `MfH264Encoder`.
- **NVENC API version drift**: The encoder requests API v11.1 (`NVENCAPI_VERSION = (11) | (1 << 24)`),
  which NVIDIA keeps backward-compatible on R470+ drivers. It does not call
  `NvEncodeAPIGetMaxSupportedVersion`: an older driver fails `NvEncodeAPICreateInstance` or the session
  open, and Sidetab falls back to the MFT.
- **Hand-written struct layouts**: No SDK headers are vendored. Struct sizes, field offsets and the
  function-list offsets in `engine/native/win/nvenc.cpp` are transcribed from `nvEncodeAPI.h`
  v11.1 (x86_64), so a change of `NVENCAPI_VERSION` means re-checking every offset.
- **DLL loading**: `LoadLibraryExW(..., LOAD_LIBRARY_SEARCH_SYSTEM32)`, never the exe directory.
- **Color accuracy on `NV_ENC_BUFFER_FORMAT_ARGB`**: Verify with `ffmpeg` decode + pixel delta
  check against lossless stills (max RGB delta ≤ 3/255, matching VideoProcessor BT.709 output).
