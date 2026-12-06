pub mod capture;
pub mod encoder;
pub mod input;
pub mod nvenc;
pub mod vdd;

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::OnceLock;

use windows::core::{PCWSTR, PWSTR};
use windows::Win32::Foundation::{BOOL, CloseHandle, HANDLE, WAIT_OBJECT_0};
use windows::Win32::System::Console::{
    SetConsoleCtrlHandler, CTRL_BREAK_EVENT, CTRL_CLOSE_EVENT, CTRL_C_EVENT, CTRL_LOGOFF_EVENT,
    CTRL_SHUTDOWN_EVENT,
};
use windows::Win32::System::SystemInformation::{
    ComputerNamePhysicalDnsHostname, GetComputerNameExW,
};
use windows::Win32::System::Threading::{
    OpenEventW, OpenProcess, WaitForMultipleObjects, INFINITE, PROCESS_SYNCHRONIZE,
    SYNCHRONIZATION_SYNCHRONIZE,
};
use windows::Win32::UI::HiDpi::{
    SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
};

use crate::cli::WatchdogArgs;
use crate::fake_source::{FakeCapture, FakeDisplay, FakeInput};
use crate::platform::{
    CaptureSource, DisplayGeometry, EncoderConfig, InputInjector, PlatformFactory, VideoEncoder,
    VirtualDisplayBackend,
};
use crate::slog;

/// Raises the system timer resolution to 1 ms while alive (`timeBeginPeriod(1)`).
///
/// The session worker paces frames and fires its timers with `recv_timeout`; at the default
/// 15.6 ms tick a paced frame could sit an extra frame interval (measured: pace overshoot p95
/// 15.6 ms). Held only while a stream pipeline is running.
pub struct HighResTimer;

impl HighResTimer {
    pub fn new() -> Self {
        unsafe {
            windows::Win32::Media::timeBeginPeriod(1);
        }
        HighResTimer
    }
}

impl Default for HighResTimer {
    fn default() -> Self {
        Self::new()
    }
}

impl Drop for HighResTimer {
    fn drop(&mut self) {
        unsafe {
            windows::Win32::Media::timeEndPeriod(1);
        }
    }
}

static SHUTDOWN_FLAG: OnceLock<std::sync::Arc<AtomicBool>> = OnceLock::new();

pub fn init_process_dpi_awareness() {
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
}

pub fn default_host_name() -> String {
    unsafe {
        let mut size = 0u32;
        let _ = GetComputerNameExW(ComputerNamePhysicalDnsHostname, PWSTR::null(), &mut size);
        if size > 1 {
            let mut buf = vec![0u16; size as usize];
            if GetComputerNameExW(
                ComputerNamePhysicalDnsHostname,
                PWSTR(buf.as_mut_ptr()),
                &mut size,
            )
            .is_ok()
            {
                let text = String::from_utf16_lossy(&buf[..size as usize]);
                if !text.trim().is_empty() {
                    return text.trim().to_string();
                }
            }
        }
    }
    std::env::var("COMPUTERNAME")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "Windows PC".to_string())
}

pub fn default_data_dir() -> PathBuf {
    if let Ok(appdata) = std::env::var("APPDATA") {
        if !appdata.trim().is_empty() {
            return PathBuf::from(appdata).join("Sidetab");
        }
    }
    std::env::temp_dir().join("Sidetab")
}

pub fn install_ctrl_handler(flag: std::sync::Arc<AtomicBool>) {
    let _ = SHUTDOWN_FLAG.set(flag);
    unsafe extern "system" fn handler(ctrl_type: u32) -> BOOL {
        if matches!(
            ctrl_type,
            CTRL_C_EVENT
                | CTRL_BREAK_EVENT
                | CTRL_CLOSE_EVENT
                | CTRL_LOGOFF_EVENT
                | CTRL_SHUTDOWN_EVENT
        ) {
            if let Some(flag) = SHUTDOWN_FLAG.get() {
                flag.store(true, Ordering::SeqCst);
            }
            return BOOL(1);
        }
        BOOL(0)
    }
    unsafe {
        let _ = SetConsoleCtrlHandler(Some(handler), true);
    }
}

/// Watchdog mode spawned by the main engine while a VDD virtual monitor is active.
/// Waits for either the parent process to die or the disarm event to be signaled.
/// If the parent terminates unexpectedly (crash, taskkill /F), detaches the VDD monitor.
pub fn run_watchdog(args: &WatchdogArgs) {
    init_process_dpi_awareness();
    let event_wide: Vec<u16> = args
        .disarm_event
        .encode_utf16()
        .chain(std::iter::once(0))
        .collect();
    unsafe {
        let parent = match OpenProcess(PROCESS_SYNCHRONIZE, false, args.parent_pid) {
            Ok(h) => h,
            Err(_) => {
                // Parent already exited before watchdog opened it; detach immediately.
                vdd::detach_target_by_id(
                    args.adapter_luid_low,
                    args.adapter_luid_high,
                    args.target_id,
                );
                return;
            }
        };
        let disarm =
            OpenEventW(SYNCHRONIZATION_SYNCHRONIZE, false, PCWSTR(event_wide.as_ptr())).ok();
        let handles: Vec<HANDLE> = match disarm {
            Some(ev) => vec![parent, ev],
            None => vec![parent],
        };
        let wait = WaitForMultipleObjects(&handles, false, INFINITE);
        if let Some(ev) = disarm {
            let _ = CloseHandle(ev);
        }
        let _ = CloseHandle(parent);

        if wait == WAIT_OBJECT_0 {
            // Parent process exited without signaling disarm_event: clean up the virtual monitor.
            slog!(
                "[watchdog] parent pid {} exited unexpectedly; detaching VDD target {}",
                args.parent_pid,
                args.target_id
            );
            vdd::detach_target_by_id(
                args.adapter_luid_low,
                args.adapter_luid_high,
                args.target_id,
            );
        }
    }
}

pub struct WindowsPlatformFactory {
    pub fake_source: bool,
}

impl PlatformFactory for WindowsPlatformFactory {
    fn create_display(&self) -> Box<dyn VirtualDisplayBackend> {
        if self.fake_source {
            Box::new(FakeDisplay::new())
        } else {
            Box::new(vdd::VddDisplay::new())
        }
    }

    fn create_capture(
        &self,
        geom: &DisplayGeometry,
        stream_width: u32,
        stream_height: u32,
        fps: u32,
    ) -> Result<Box<dyn CaptureSource>, String> {
        if self.fake_source {
            // The fake desktop is the virtual display (HELLO canvas), as DXGI duplication sees it.
            Ok(Box::new(FakeCapture::new(
                geom.pixel_width,
                geom.pixel_height,
                stream_width,
                stream_height,
                fps,
            )))
        } else {
            Ok(Box::new(capture::DxgiCapture::new(
                geom.device_name.clone(),
                stream_width,
                stream_height,
            )?))
        }
    }

    fn create_encoder(
        &self,
        config: EncoderConfig,
        d3d_device: Option<windows::Win32::Graphics::Direct3D11::ID3D11Device>,
    ) -> Result<Box<dyn VideoEncoder>, String> {
        if !config.force_software {
            match nvenc::NvEncH264Encoder::try_new(config, d3d_device.clone()) {
                Ok(enc) => return Ok(Box::new(enc)),
                Err(e) => {
                    if d3d_device.is_some() {
                        slog!("[encoder] direct NVENC unavailable ({}); trying Media Foundation MFT", e);
                    }
                }
            }
        }
        Ok(Box::new(encoder::MfH264Encoder::new(config, d3d_device)?))
    }

    fn create_input(&self) -> Box<dyn InputInjector> {
        if self.fake_source {
            Box::new(FakeInput::new())
        } else {
            Box::new(input::WinInputInjector::new())
        }
    }
}
