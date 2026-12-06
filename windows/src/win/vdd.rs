//! Virtual Display Driver (github.com/VirtualDrivers/Virtual-Display-Driver) integration.
//!
//! Control surface relied on from upstream source & companion app:
//! - Driver source: `Virtual Display Driver (HDR)/MttVDD/Driver.cpp` (commit dc71c439285e, release 26.12.3):
//!   - Config directory: `HKLM\SOFTWARE\MikeTheTech\VirtualDisplayDriver` value `VDDPATH`,
//!     falling back to `C:\VirtualDisplayDriver` (`Driver.cpp:103, 2498-2526`).
//!   - Config file: `<confpath>\vdd_settings.xml` (`<monitors><count>`, `<resolutions>`, `<global>`).
//!     Note `loadSettings()` clamps `<count>0</count>` to `1` (`Driver.cpp:2743-2746`).
//!   - Named pipe: `\\.\pipe\MTTVirtualDisplayPipe`, SDDL `D:(A;;GA;;;WD)` (non-admin accessible),
//!     one-shot message-mode pipe accepting UTF-16LE commands (`Driver.cpp:52, 2180-2455`):
//!     `PING`, `SETDISPLAYCOUNT <n>`, etc.
//!   - `RELOAD_DRIVER` is intentionally NEVER sent: upstream `ReloadDriver(HANDLE hPipe)` passes
//!     the Win32 pipe handle to `WdfObjectGet_IndirectDeviceContextWrapper` (issue #351, also
//!     explicitly blocked in `VirtualDrivers/Virtual-Driver-Control` `pipe-client.ts:92, 176-182`).
//! - Companion app (`VirtualDrivers/Virtual-Driver-Control`, `driver-service.ts`, `display-service.ts`):
//!   - Driver binary: `C:\Windows\System32\drivers\UMDF\MttVDD.dll`.
//!   - Hardware ID: `Root\MttVDD`, device description `Virtual Display Driver`,
//!     monitor friendly name `VDD by MTT` (from default EDID) / endpoint `VirtualDisplayDriver Device`.
//!
//! Activate / deactivate strategy:
//! - Because VDD always exposes at least 1 target while enabled (`count=0` is clamped to 1) and
//!   PnP device disable/restart requires UAC elevation, we keep the single VDD monitor configured
//!   in `vdd_settings.xml` and attach / detach its path using the unprivileged Windows CCD API
//!   (`QueryDisplayConfig` / `SetDisplayConfig`).
//! - Attaching reuses the exact same `(adapterId, targetId)` every session so Windows remembers
//!   the user's Settings -> Display arrangement for `position="auto"`.
//! - Detaching clears `DISPLAYCONFIG_PATH_ACTIVE` on the VDD path so Windows immediately removes
//!   the monitor from the virtual desktop and moves open windows back to physical monitors.
//! - Crash cleanup: while active, we spawn a hidden child watchdog (`--watchdog-detach`) that
//!   waits on our process handle and detaches the VDD target if we crash or are force-killed.

use std::fs;
use std::mem::size_of;
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::Command;
use std::time::Duration;

use windows::core::PCWSTR;
use windows::Win32::Devices::Display::{
    DisplayConfigGetDeviceInfo, DisplayConfigSetDeviceInfo, GetDisplayConfigBufferSizes,
    QueryDisplayConfig, SetDisplayConfig, DISPLAYCONFIG_ADAPTER_NAME,
    DISPLAYCONFIG_DEVICE_INFO_GET_ADAPTER_NAME, DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME,
    DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME, DISPLAYCONFIG_DEVICE_INFO_HEADER,
    DISPLAYCONFIG_DEVICE_INFO_TYPE, DISPLAYCONFIG_MODE_INFO, DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE,
    DISPLAYCONFIG_PATH_INFO, DISPLAYCONFIG_SOURCE_DEVICE_NAME,
    DISPLAYCONFIG_TARGET_DEVICE_NAME, QDC_ALL_PATHS, SDC_ALLOW_CHANGES, SDC_APPLY,
    SDC_SAVE_TO_DATABASE, SDC_USE_SUPPLIED_DISPLAY_CONFIG,
};
use windows::Win32::Foundation::{
    CloseHandle, ERROR_INSUFFICIENT_BUFFER, ERROR_SUCCESS, HANDLE, LUID, POINTL,
};
use windows::Win32::Graphics::Gdi::{
    ChangeDisplaySettingsExW, EnumDisplayDevicesW, EnumDisplaySettingsExW, CDS_NORESET,
    CDS_UPDATEREGISTRY, DEVMODEW, DISP_CHANGE_SUCCESSFUL, DISPLAY_DEVICEW, DM_DISPLAYFREQUENCY,
    DM_PELSHEIGHT, DM_PELSWIDTH, ENUM_CURRENT_SETTINGS, ENUM_DISPLAY_SETTINGS_MODE,
};
use windows::Win32::Storage::FileSystem::{
    CreateFileW, FlushFileBuffers, WriteFile, FILE_ATTRIBUTE_NORMAL, FILE_GENERIC_READ,
    FILE_GENERIC_WRITE, FILE_SHARE_NONE, OPEN_EXISTING,
};
use windows::Win32::System::Pipes::{CallNamedPipeW, WaitNamedPipeW};
use windows::Win32::System::Registry::{
    RegCloseKey, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_LOCAL_MACHINE, KEY_READ, REG_SZ,
    REG_VALUE_TYPE,
};
use windows::Win32::System::Threading::{
    CreateEventW, CreateMutexW, OpenMutexW, SetEvent, SYNCHRONIZATION_SYNCHRONIZE,
};

use crate::platform::{
    DisplayGeometry, DisplayRequest, DriverStatus, VirtualDisplayBackend, VDD_RELEASE_URL,
};
use crate::slog;
use crate::vdd_xml::ensure_vdd_resolutions;

const PIPE_NAME: &str = r"\\.\pipe\MTTVirtualDisplayPipe";
const DRIVER_DLL: &str = r"C:\Windows\System32\drivers\UMDF\MttVDD.dll";
const DEFAULT_CONF_DIR: &str = r"C:\VirtualDisplayDriver";
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const DISPLAYCONFIG_PATH_ACTIVE: u32 = 0x0000_0001;
/// Held by an engine while its VDD path is attached. A stale attached path with no holder was
/// left behind by an engine that died (the OS releases the mutex with the process).
const OWNER_MUTEX: &str = r"Local\SidetabVddActive";

/// Undocumented-but-standard Windows CCD DPI scale request types.
const DISPLAYCONFIG_DEVICE_INFO_GET_DPI_SCALE: i32 = -3;
const DISPLAYCONFIG_DEVICE_INFO_SET_DPI_SCALE: i32 = -4;

const DPI_VALS: [u32; 12] = [100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500];

#[repr(C)]
struct DisplayConfigGetDpiScale {
    header: DISPLAYCONFIG_DEVICE_INFO_HEADER,
    min_scale_rel: i32,
    cur_scale_rel: i32,
    max_scale_rel: i32,
}

#[repr(C)]
struct DisplayConfigSetDpiScale {
    header: DISPLAYCONFIG_DEVICE_INFO_HEADER,
    scale_rel: i32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct VddTargetId {
    adapter_luid: LUID,
    target_id: u32,
}

struct WatchdogHandle {
    disarm_event: HANDLE,
}

unsafe impl Send for WatchdogHandle {}

impl WatchdogHandle {
    fn disarm(&mut self) {
        if !self.disarm_event.is_invalid() {
            unsafe {
                let _ = SetEvent(self.disarm_event);
                let _ = CloseHandle(self.disarm_event);
            }
            self.disarm_event = HANDLE::default();
        }
    }
}

impl Drop for WatchdogHandle {
    fn drop(&mut self) {
        self.disarm();
    }
}

struct OwnerMutex(HANDLE);

unsafe impl Send for OwnerMutex {}

impl Drop for OwnerMutex {
    fn drop(&mut self) {
        unsafe {
            let _ = CloseHandle(self.0);
        }
    }
}

pub struct VddDisplay {
    target: Option<VddTargetId>,
    active_geom: Option<DisplayGeometry>,
    watchdog: Option<WatchdogHandle>,
    owner: Option<OwnerMutex>,
}

impl VddDisplay {
    pub fn new() -> Self {
        Self {
            target: None,
            active_geom: None,
            watchdog: None,
            owner: None,
        }
    }

    fn conf_dir() -> PathBuf {
        if let Some(reg) = read_registry_vdd_path() {
            return PathBuf::from(reg);
        }
        PathBuf::from(DEFAULT_CONF_DIR)
    }

    fn spawn_watchdog(target: VddTargetId) -> Option<WatchdogHandle> {
        let exe = std::env::current_exe().ok()?;
        let pid = std::process::id();
        let nonce: u32 = rand::random();
        let event_name = format!("Local\\SidetabVddDisarm_{}_{}", pid, nonce);
        let event_wide = to_wide(&event_name);

        let disarm_event = unsafe {
            CreateEventW(None, true, false, PCWSTR(event_wide.as_ptr())).ok()?
        };

        let spawned = Command::new(exe)
            .arg("--watchdog-detach")
            .arg(pid.to_string())
            .arg(target.adapter_luid.LowPart.to_string())
            .arg(target.adapter_luid.HighPart.to_string())
            .arg(target.target_id.to_string())
            .arg(&event_name)
            .creation_flags(CREATE_NO_WINDOW)
            .spawn();

        match spawned {
            Ok(_) => Some(WatchdogHandle { disarm_event }),
            Err(e) => {
                slog!("[vdd] could not spawn crash-cleanup watchdog: {}", e);
                unsafe {
                    let _ = CloseHandle(disarm_event);
                }
                None
            }
        }
    }

    fn ensure_xml_modes(&self, req: &DisplayRequest) {
        let conf = Self::conf_dir();
        let xml_path = conf.join("vdd_settings.xml");
        let existing = fs::read_to_string(&xml_path).ok();
        let mut wanted = vec![(req.pixel_width, req.pixel_height, 60)];
        if req.max_refresh_hz >= 120 {
            wanted.push((req.pixel_width, req.pixel_height, 120));
        }
        if req.refresh_hz != 60 && req.refresh_hz != 120 {
            wanted.push((req.pixel_width, req.pixel_height, req.refresh_hz));
        }
        let (updated, changed) = ensure_vdd_resolutions(existing.as_deref(), &wanted);
        if !changed {
            return;
        }
        match fs::write(&xml_path, updated.as_bytes()) {
            Ok(()) => {
                slog!(
                    "[vdd] updated {} with {}x{} mode(s)",
                    xml_path.display(),
                    req.pixel_width,
                    req.pixel_height
                );
            }
            Err(e) => {
                slog!(
                    "[vdd] could not write {} (may require admin permissions on {}): {}",
                    xml_path.display(),
                    conf.display(),
                    e
                );
            }
        }
    }
}

impl Drop for VddDisplay {
    fn drop(&mut self) {
        self.deactivate();
    }
}

impl VirtualDisplayBackend for VddDisplay {
    fn check_driver(&self) -> DriverStatus {
        let ping = pipe_ping();
        let pipe_ok = ping != PipePing::Absent;
        let pipe_desc = if ping == PipePing::Pong { "pipe PONG" } else { "pipe" };
        let target = find_vdd_target();
        let dll_exists = std::path::Path::new(DRIVER_DLL).exists();
        let installed = pipe_ok || target.is_some() || dll_exists;
        let detail = if pipe_ok && target.is_some() {
            format!("Virtual Display Driver online ({} + display target present)", pipe_desc)
        } else if target.is_some() {
            "Virtual Display Driver display target present".to_string()
        } else if pipe_ok {
            format!("Virtual Display Driver {} responding", pipe_desc)
        } else if dll_exists {
            "Virtual Display Driver DLL found (device offline or disabled)".to_string()
        } else {
            "Virtual Display Driver not installed".to_string()
        };
        DriverStatus {
            installed,
            url: VDD_RELEASE_URL.to_string(),
            detail,
        }
    }

    fn activate(&mut self, req: &DisplayRequest) -> Result<DisplayGeometry, String> {
        let target = find_vdd_target().ok_or_else(|| {
            "Virtual Display Driver target not found. Install and enable Virtual Display Driver."
                .to_string()
        })?;
        self.target = Some(target);
        if self.owner.is_none() {
            let name = to_wide(OWNER_MUTEX);
            self.owner = unsafe { CreateMutexW(None, false, PCWSTR(name.as_ptr())) }
                .ok()
                .map(OwnerMutex);
        }

        // Attach the VDD monitor path first so we can inspect its exposed display modes.
        attach_target(target)?;

        // Wait briefly for Windows to finish bringing up the newly attached GDI display.
        let mut device_name = None;
        for _ in 0..20 {
            if let Some((dev, _source_id)) = active_source_for_target(target) {
                device_name = Some(dev);
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        let device_name = device_name
            .ok_or_else(|| "VDD display attached but did not expose a GDI device name".to_string())?;

        // Check whether the requested tablet resolution is already offered by VDD.
        if !has_display_mode(&device_name, req.pixel_width, req.pixel_height, req.refresh_hz) {
            self.ensure_xml_modes(req);
            // Note: VDD reloads XML only when the UMDF device restarts (or via SETDISPLAYCOUNT).
            // We intentionally do NOT send RELOAD_DRIVER (upstream UB, issue #351).
            slog!(
                "[vdd] mode {}x{}@{} not currently exposed by VDD; added to vdd_settings.xml (restart Virtual Display Driver once if Windows does not list it yet)",
                req.pixel_width,
                req.pixel_height,
                req.refresh_hz
            );
        }

        // Apply exact mode if available, otherwise closest matching aspect/size.
        apply_best_display_mode(&device_name, req.pixel_width, req.pixel_height, req.refresh_hz);

        // Apply per-monitor DPI scaling.
        if let Some((_, source_id)) = active_source_for_target(target) {
            let target_pct = (req.scale * 100.0).round() as u32;
            if let Err(e) = set_dpi_scale(target.adapter_luid, source_id, target_pct) {
                slog!("[vdd] could not set DPI scale to {}%: {}", target_pct, e);
            }
        }

        // Position left/right if requested; "auto" preserves Windows' remembered placement.
        if req.position != "auto" {
            if let Err(e) = position_target(target, &req.position) {
                slog!("[vdd] could not position display {}: {}", req.position, e);
            }
        }

        // Arm crash-cleanup watchdog.
        self.watchdog = Self::spawn_watchdog(target);

        let geom = query_geometry_for_target(target)
            .ok_or_else(|| "could not query geometry of active VDD display".to_string())?;
        self.active_geom = Some(geom.clone());
        Ok(geom)
    }

    fn set_scale(&mut self, scale: f64) -> Result<DisplayGeometry, String> {
        let target = self
            .target
            .ok_or_else(|| "no active VDD display".to_string())?;
        let (_, source_id) = active_source_for_target(target)
            .ok_or_else(|| "VDD display is not active".to_string())?;
        let pct = (scale * 100.0).round() as u32;
        set_dpi_scale(target.adapter_luid, source_id, pct)?;
        let geom = query_geometry_for_target(target)
            .ok_or_else(|| "could not query updated VDD geometry".to_string())?;
        self.active_geom = Some(geom.clone());
        Ok(geom)
    }

    fn set_position(&mut self, position: &str) -> Result<DisplayGeometry, String> {
        let target = self
            .target
            .ok_or_else(|| "no active VDD display".to_string())?;
        if position != "auto" {
            position_target(target, position)?;
        }
        let geom = query_geometry_for_target(target)
            .ok_or_else(|| "could not query repositioned VDD geometry".to_string())?;
        self.active_geom = Some(geom.clone());
        Ok(geom)
    }

    fn poll_geometry(&mut self) -> Option<DisplayGeometry> {
        let target = self.target?;
        let geom = query_geometry_for_target(target)?;
        self.active_geom = Some(geom.clone());
        Some(geom)
    }

    fn deactivate(&mut self) {
        if let Some(target) = self.target.take() {
            let _ = detach_target(target);
        }
        if let Some(mut wd) = self.watchdog.take() {
            wd.disarm();
        }
        self.owner = None;
        self.active_geom = None;
    }

    fn detach_stale(&mut self) -> Option<String> {
        let target = find_vdd_target()?;
        let (gdi, _) = active_source_for_target(target)?;
        let name = to_wide(OWNER_MUTEX);
        if let Ok(h) = unsafe { OpenMutexW(SYNCHRONIZATION_SYNCHRONIZE, false, PCWSTR(name.as_ptr())) } {
            unsafe {
                let _ = CloseHandle(h);
            }
            return Some(format!(
                "virtual display {} is attached by another running engine; leaving it",
                gdi
            ));
        }
        Some(match detach_target(target) {
            DetachOutcome::Detached => {
                format!("detached stale virtual display {} left by a previous run", gdi)
            }
            DetachOutcome::OnlyDisplay => format!(
                "stale virtual display {} is the only active display; not detaching",
                gdi
            ),
            DetachOutcome::NotActive => return None,
            DetachOutcome::Failed(status) => format!(
                "could not detach stale virtual display {} (SetDisplayConfig {})",
                gdi, status
            ),
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum DetachOutcome {
    Detached,
    NotActive,
    OnlyDisplay,
    Failed(i32),
}

pub fn detach_target_by_id(luid_low: u32, luid_high: i32, target_id: u32) {
    let _ = detach_target(VddTargetId {
        adapter_luid: LUID {
            LowPart: luid_low,
            HighPart: luid_high,
        },
        target_id,
    });
}

fn to_wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn from_wide_nul(buf: &[u16]) -> String {
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    String::from_utf16_lossy(&buf[..end])
}

fn read_registry_vdd_path() -> Option<String> {
    let subkey = to_wide(r"SOFTWARE\MikeTheTech\VirtualDisplayDriver");
    let value = to_wide("VDDPATH");
    unsafe {
        let mut hkey = HKEY::default();
        if RegOpenKeyExW(
            HKEY_LOCAL_MACHINE,
            PCWSTR(subkey.as_ptr()),
            0,
            KEY_READ,
            &mut hkey,
        ) != ERROR_SUCCESS
        {
            return None;
        }
        let mut reg_type = REG_VALUE_TYPE::default();
        let mut buf = [0u16; 520];
        let mut byte_len = (buf.len() * 2) as u32;
        let res = RegQueryValueExW(
            hkey,
            PCWSTR(value.as_ptr()),
            None,
            Some(&mut reg_type),
            Some(buf.as_mut_ptr() as *mut u8),
            Some(&mut byte_len),
        );
        let _ = RegCloseKey(hkey);
        if res == ERROR_SUCCESS && reg_type == REG_SZ && byte_len >= 2 {
            let text = from_wide_nul(&buf[..(byte_len as usize / 2)]);
            if !text.trim().is_empty() {
                return Some(text.trim().to_string());
            }
        }
    }
    None
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PipePing {
    /// No pipe server (driver not loaded / device disabled).
    Absent,
    /// The pipe accepted the command but no PONG came back.
    Connected,
    /// The driver's pipe thread answered PONG.
    Pong,
}

/// Sends a UTF-16LE `PING` to `\\.\pipe\MTTVirtualDisplayPipe` and waits for the reply.
///
/// VDD 26.12.3 does answer: `HandleClient` writes ASCII `PONG` with `SendToPipe`, then calls
/// `DisconnectNamedPipe` right away, which discards unread pipe data. A client that writes and
/// only then starts a `ReadFile` loses that race and reads 0 bytes (what earlier bring-up saw).
/// `CallNamedPipeW` writes and reads as one transaction, so its read is already pending when the
/// driver writes and the PONG is delivered before the disconnect.
///
/// If the transaction fails (e.g. `SendLogsThroughPipe` + `<logging>` on, so log lines share the
/// reply), fall back to connect + write, which still proves the pipe server is running.
fn pipe_ping() -> PipePing {
    let pipe_wide = to_wide(PIPE_NAME);
    let cmd: Vec<u16> = "PING".encode_utf16().collect();
    let mut reply = [0u8; 512];
    let mut read = 0u32;
    let ok = unsafe {
        CallNamedPipeW(
            PCWSTR(pipe_wide.as_ptr()),
            Some(cmd.as_ptr() as *const _),
            (cmd.len() * 2) as u32,
            Some(reply.as_mut_ptr() as *mut _),
            reply.len() as u32,
            &mut read,
            500,
        )
    };
    if ok.as_bool() {
        let text = String::from_utf8_lossy(&reply[..(read as usize).min(reply.len())]);
        return if text.contains("PONG") {
            PipePing::Pong
        } else {
            PipePing::Connected
        };
    }
    unsafe {
        if WaitNamedPipeW(PCWSTR(pipe_wide.as_ptr()), 500).as_bool() {
            if let Ok(handle) = CreateFileW(
                PCWSTR(pipe_wide.as_ptr()),
                (FILE_GENERIC_READ | FILE_GENERIC_WRITE).0,
                FILE_SHARE_NONE,
                None,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                None,
            ) {
                let bytes = std::slice::from_raw_parts(cmd.as_ptr() as *const u8, cmd.len() * 2);
                let mut written = 0u32;
                let ok = WriteFile(handle, Some(bytes), Some(&mut written), None).is_ok();
                let _ = FlushFileBuffers(handle);
                let _ = CloseHandle(handle);
                if ok {
                    return PipePing::Connected;
                }
            }
        }
    }
    PipePing::Absent
}

fn query_all_display_config() -> Result<(Vec<DISPLAYCONFIG_PATH_INFO>, Vec<DISPLAYCONFIG_MODE_INFO>), String> {
    unsafe {
        loop {
            let mut path_count = 0u32;
            let mut mode_count = 0u32;
            let err = GetDisplayConfigBufferSizes(QDC_ALL_PATHS, &mut path_count, &mut mode_count);
            if err != ERROR_SUCCESS {
                return Err(format!("GetDisplayConfigBufferSizes failed: {:?}", err));
            }
            let mut paths = vec![DISPLAYCONFIG_PATH_INFO::default(); path_count as usize];
            let mut modes = vec![DISPLAYCONFIG_MODE_INFO::default(); mode_count as usize];
            let err = QueryDisplayConfig(
                QDC_ALL_PATHS,
                &mut path_count,
                paths.as_mut_ptr(),
                &mut mode_count,
                modes.as_mut_ptr(),
                None,
            );
            if err == ERROR_INSUFFICIENT_BUFFER {
                continue;
            }
            if err != ERROR_SUCCESS {
                return Err(format!("QueryDisplayConfig failed: {:?}", err));
            }
            paths.truncate(path_count as usize);
            modes.truncate(mode_count as usize);
            return Ok((paths, modes));
        }
    }
}

fn target_friendly_name(adapter_id: LUID, target_id: u32) -> Option<String> {
    unsafe {
        let mut info = DISPLAYCONFIG_TARGET_DEVICE_NAME::default();
        info.header.r#type = DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME;
        info.header.size = size_of::<DISPLAYCONFIG_TARGET_DEVICE_NAME>() as u32;
        info.header.adapterId = adapter_id;
        info.header.id = target_id;
        if DisplayConfigGetDeviceInfo(&mut info.header) == 0 {
            let name = from_wide_nul(&info.monitorFriendlyDeviceName);
            if !name.is_empty() {
                return Some(name);
            }
        }
    }
    None
}

fn adapter_device_path(adapter_id: LUID) -> Option<String> {
    unsafe {
        let mut info = DISPLAYCONFIG_ADAPTER_NAME::default();
        info.header.r#type = DISPLAYCONFIG_DEVICE_INFO_GET_ADAPTER_NAME;
        info.header.size = size_of::<DISPLAYCONFIG_ADAPTER_NAME>() as u32;
        info.header.adapterId = adapter_id;
        info.header.id = 0;
        if DisplayConfigGetDeviceInfo(&mut info.header) == 0 {
            let path = from_wide_nul(&info.adapterDevicePath);
            if !path.is_empty() {
                return Some(path);
            }
        }
    }
    None
}

fn source_gdi_name(adapter_id: LUID, source_id: u32) -> Option<String> {
    unsafe {
        let mut info = DISPLAYCONFIG_SOURCE_DEVICE_NAME::default();
        info.header.r#type = DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME;
        info.header.size = size_of::<DISPLAYCONFIG_SOURCE_DEVICE_NAME>() as u32;
        info.header.adapterId = adapter_id;
        info.header.id = source_id;
        if DisplayConfigGetDeviceInfo(&mut info.header) == 0 {
            let name = from_wide_nul(&info.viewGdiDeviceName);
            if !name.is_empty() {
                return Some(name);
            }
        }
    }
    None
}

fn is_vdd_gdi_device(gdi_name: &str) -> bool {
    unsafe {
        let mut dev = DISPLAY_DEVICEW::default();
        dev.cb = size_of::<DISPLAY_DEVICEW>() as u32;
        let mut idx = 0u32;
        while EnumDisplayDevicesW(PCWSTR::null(), idx, &mut dev, 0).as_bool() {
            let name = from_wide_nul(&dev.DeviceName);
            if name.eq_ignore_ascii_case(gdi_name) {
                let desc = from_wide_nul(&dev.DeviceString).to_ascii_lowercase();
                if desc.contains("virtual display driver")
                    || desc.contains("iddsample")
                    || desc.contains("mttvdd")
                {
                    return true;
                }
            }
            idx += 1;
        }
    }
    false
}

fn find_vdd_target() -> Option<VddTargetId> {
    let (paths, _) = query_all_display_config().ok()?;
    for path in &paths {
        let adapter_id = path.targetInfo.adapterId;
        let target_id = path.targetInfo.id;
        if let Some(friendly) = target_friendly_name(adapter_id, target_id) {
            let low = friendly.to_ascii_lowercase();
            if low.contains("vdd by mtt") || low.contains("virtual display") {
                return Some(VddTargetId {
                    adapter_luid: adapter_id,
                    target_id,
                });
            }
        }
        if let Some(apath) = adapter_device_path(adapter_id) {
            let low = apath.to_ascii_lowercase();
            if low.contains("mttvdd") || low.contains("iddsample") {
                return Some(VddTargetId {
                    adapter_luid: adapter_id,
                    target_id,
                });
            }
        }
        if let Some(gdi) = source_gdi_name(path.sourceInfo.adapterId, path.sourceInfo.id) {
            if is_vdd_gdi_device(&gdi) {
                return Some(VddTargetId {
                    adapter_luid: adapter_id,
                    target_id,
                });
            }
        }
    }
    None
}

fn same_luid(a: LUID, b: LUID) -> bool {
    a.LowPart == b.LowPart && a.HighPart == b.HighPart
}

fn active_source_for_target(target: VddTargetId) -> Option<(String, u32)> {
    let (paths, _) = query_all_display_config().ok()?;
    for path in &paths {
        if (path.flags & DISPLAYCONFIG_PATH_ACTIVE) != 0
            && same_luid(path.targetInfo.adapterId, target.adapter_luid)
            && path.targetInfo.id == target.target_id
        {
            if let Some(gdi) = source_gdi_name(path.sourceInfo.adapterId, path.sourceInfo.id) {
                return Some((gdi, path.sourceInfo.id));
            }
        }
    }
    None
}

fn attach_target(target: VddTargetId) -> Result<(), String> {
    let (paths, mut modes) = query_all_display_config()?;
    let already_active = paths.iter().any(|p| {
        (p.flags & DISPLAYCONFIG_PATH_ACTIVE) != 0
            && same_luid(p.targetInfo.adapterId, target.adapter_luid)
            && p.targetInfo.id == target.target_id
    });
    if already_active {
        return Ok(());
    }

    let mut active_paths: Vec<DISPLAYCONFIG_PATH_INFO> = paths
        .iter()
        .copied()
        .filter(|p| (p.flags & DISPLAYCONFIG_PATH_ACTIVE) != 0)
        .collect();

    // Find an inactive path entry for this target with a source ID not currently in use on that adapter.
    let used_sources: Vec<u32> = active_paths
        .iter()
        .filter(|p| same_luid(p.sourceInfo.adapterId, target.adapter_luid))
        .map(|p| p.sourceInfo.id)
        .collect();

    let mut candidate = paths
        .iter()
        .copied()
        .find(|p| {
            same_luid(p.targetInfo.adapterId, target.adapter_luid)
                && p.targetInfo.id == target.target_id
                && !used_sources.contains(&p.sourceInfo.id)
        })
        .or_else(|| {
            paths.iter().copied().find(|p| {
                same_luid(p.targetInfo.adapterId, target.adapter_luid)
                    && p.targetInfo.id == target.target_id
            })
        })
        .ok_or_else(|| "VDD target disappeared from DisplayConfig".to_string())?;

    candidate.flags |= DISPLAYCONFIG_PATH_ACTIVE;
    // Let Windows choose/restore mode indices from its display database.
    candidate.sourceInfo.Anonymous.modeInfoIdx = u32::MAX;
    candidate.targetInfo.Anonymous.modeInfoIdx = u32::MAX;
    active_paths.push(candidate);

    // Strip mode info indices on existing paths only if needed; here keep existing mode info valid.
    let status = unsafe {
        SetDisplayConfig(
            Some(&active_paths),
            Some(&mut modes),
            SDC_APPLY | SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_ALLOW_CHANGES | SDC_SAVE_TO_DATABASE,
        )
    };
    if status != 0 {
        return Err(format!("SetDisplayConfig(attach) failed with error {}", status));
    }
    Ok(())
}

fn detach_target(target: VddTargetId) -> DetachOutcome {
    let Ok((paths, modes)) = query_all_display_config() else {
        return DetachOutcome::Failed(-1);
    };
    let active_paths: Vec<DISPLAYCONFIG_PATH_INFO> = paths
        .into_iter()
        .filter(|p| (p.flags & DISPLAYCONFIG_PATH_ACTIVE) != 0)
        .collect();

    let remaining: Vec<DISPLAYCONFIG_PATH_INFO> = active_paths
        .iter()
        .copied()
        .filter(|p| {
            !(same_luid(p.targetInfo.adapterId, target.adapter_luid)
                && p.targetInfo.id == target.target_id)
        })
        .collect();

    if remaining.len() == active_paths.len() {
        return DetachOutcome::NotActive;
    }
    // Never detach if this is the only active display (headless PC safety).
    if remaining.is_empty() {
        return DetachOutcome::OnlyDisplay;
    }

    let status = unsafe {
        SetDisplayConfig(
            Some(&remaining),
            Some(&modes),
            SDC_APPLY | SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_ALLOW_CHANGES | SDC_SAVE_TO_DATABASE,
        )
    };
    if status != 0 {
        slog!("[vdd] SetDisplayConfig(detach) returned {}", status);
        DetachOutcome::Failed(status)
    } else {
        slog!("[vdd] virtual display detached cleanly");
        DetachOutcome::Detached
    }
}

fn position_target(target: VddTargetId, position: &str) -> Result<(), String> {
    let (paths, mut modes) = query_all_display_config()?;
    let active_paths: Vec<DISPLAYCONFIG_PATH_INFO> = paths
        .into_iter()
        .filter(|p| (p.flags & DISPLAYCONFIG_PATH_ACTIVE) != 0)
        .collect();

    let mut vdd_mode_idx: Option<usize> = None;
    let mut vdd_w: i32 = 0;
    let mut min_x = i32::MAX;
    let mut max_x = i32::MIN;
    let mut primary_y: i32 = 0;

    for p in &active_paths {
        let idx = unsafe { p.sourceInfo.Anonymous.modeInfoIdx } as usize;
        if idx >= modes.len() || modes[idx].infoType != DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE {
            continue;
        }
        let sm = unsafe { modes[idx].Anonymous.sourceMode };
        if same_luid(p.targetInfo.adapterId, target.adapter_luid)
            && p.targetInfo.id == target.target_id
        {
            vdd_mode_idx = Some(idx);
            vdd_w = sm.width as i32;
        } else {
            if sm.position.x == 0 && sm.position.y == 0 {
                primary_y = 0;
            }
            min_x = min_x.min(sm.position.x);
            max_x = max_x.max(sm.position.x + sm.width as i32);
        }
    }

    let Some(idx) = vdd_mode_idx else {
        return Err("active VDD source mode not found".to_string());
    };
    if min_x == i32::MAX || max_x == i32::MIN {
        return Ok(());
    }

    let new_x = match position {
        "left" => min_x - vdd_w,
        "right" => max_x,
        _ => return Ok(()),
    };
    modes[idx].Anonymous.sourceMode.position = POINTL {
        x: new_x,
        y: primary_y,
    };

    let status = unsafe {
        SetDisplayConfig(
            Some(&active_paths),
            Some(&modes),
            SDC_APPLY | SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_ALLOW_CHANGES | SDC_SAVE_TO_DATABASE,
        )
    };
    if status != 0 {
        return Err(format!("SetDisplayConfig(position) failed: {}", status));
    }
    Ok(())
}

fn has_display_mode(device_name: &str, width: u32, height: u32, hz: u32) -> bool {
    let dev_wide = to_wide(device_name);
    let mut i = 0u32;
    unsafe {
        loop {
            let mut dm = DEVMODEW::default();
            dm.dmSize = size_of::<DEVMODEW>() as u16;
            if !EnumDisplaySettingsExW(
                PCWSTR(dev_wide.as_ptr()),
                ENUM_DISPLAY_SETTINGS_MODE(i),
                &mut dm,
                Default::default(),
            )
            .as_bool()
            {
                break;
            }
            if dm.dmPelsWidth == width
                && dm.dmPelsHeight == height
                && (hz == 0 || dm.dmDisplayFrequency == hz)
            {
                return true;
            }
            i += 1;
        }
    }
    false
}

fn apply_best_display_mode(device_name: &str, width: u32, height: u32, hz: u32) {
    let dev_wide = to_wide(device_name);
    let mut best: Option<DEVMODEW> = None;
    let mut best_score = u64::MAX;
    let mut i = 0u32;
    unsafe {
        loop {
            let mut dm = DEVMODEW::default();
            dm.dmSize = size_of::<DEVMODEW>() as u16;
            if !EnumDisplaySettingsExW(
                PCWSTR(dev_wide.as_ptr()),
                ENUM_DISPLAY_SETTINGS_MODE(i),
                &mut dm,
                Default::default(),
            )
            .as_bool()
            {
                break;
            }
            let dw = dm.dmPelsWidth.abs_diff(width) as u64;
            let dh = dm.dmPelsHeight.abs_diff(height) as u64;
            let df = dm.dmDisplayFrequency.abs_diff(hz) as u64;
            let score = (dw + dh) * 1000 + df;
            if score < best_score {
                best_score = score;
                best = Some(dm);
            }
            i += 1;
        }
        if let Some(mut dm) = best {
            dm.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY;
            let r1 = ChangeDisplaySettingsExW(
                PCWSTR(dev_wide.as_ptr()),
                Some(&dm),
                None,
                CDS_UPDATEREGISTRY | CDS_NORESET,
                None,
            );
            let r2 = ChangeDisplaySettingsExW(PCWSTR::null(), None, None, Default::default(), None);
            if r1 != DISP_CHANGE_SUCCESSFUL || r2 != DISP_CHANGE_SUCCESSFUL {
                slog!(
                    "[vdd] ChangeDisplaySettingsExW({}x{}@{}) returned {:?}/{:?}",
                    dm.dmPelsWidth,
                    dm.dmPelsHeight,
                    dm.dmDisplayFrequency,
                    r1,
                    r2
                );
            }
        }
    }
}

fn get_dpi_scale_percent(adapter_id: LUID, source_id: u32) -> Option<u32> {
    let mut req = DisplayConfigGetDpiScale {
        header: DISPLAYCONFIG_DEVICE_INFO_HEADER {
            r#type: DISPLAYCONFIG_DEVICE_INFO_TYPE(DISPLAYCONFIG_DEVICE_INFO_GET_DPI_SCALE),
            size: size_of::<DisplayConfigGetDpiScale>() as u32,
            adapterId: adapter_id,
            id: source_id,
        },
        min_scale_rel: 0,
        cur_scale_rel: 0,
        max_scale_rel: 0,
    };
    let status = unsafe { DisplayConfigGetDeviceInfo(&mut req.header) };
    if status != 0 {
        return None;
    }
    let rec_idx = (-req.min_scale_rel).max(0) as usize;
    let cur_idx = (rec_idx as i32 + req.cur_scale_rel).clamp(0, (DPI_VALS.len() - 1) as i32) as usize;
    Some(DPI_VALS[cur_idx])
}

fn set_dpi_scale(adapter_id: LUID, source_id: u32, percent: u32) -> Result<(), String> {
    let mut get = DisplayConfigGetDpiScale {
        header: DISPLAYCONFIG_DEVICE_INFO_HEADER {
            r#type: DISPLAYCONFIG_DEVICE_INFO_TYPE(DISPLAYCONFIG_DEVICE_INFO_GET_DPI_SCALE),
            size: size_of::<DisplayConfigGetDpiScale>() as u32,
            adapterId: adapter_id,
            id: source_id,
        },
        min_scale_rel: 0,
        cur_scale_rel: 0,
        max_scale_rel: 0,
    };
    let status = unsafe { DisplayConfigGetDeviceInfo(&mut get.header) };
    if status != 0 {
        return Err(format!("GET_DPI_SCALE failed ({})", status));
    }
    let rec_idx = (-get.min_scale_rel).max(0) as usize;
    let max_idx = (rec_idx as i32 + get.max_scale_rel).clamp(0, (DPI_VALS.len() - 1) as i32) as usize;
    let desired_idx = DPI_VALS
        .iter()
        .enumerate()
        .min_by_key(|&(_, &v)| v.abs_diff(percent))
        .map(|(idx, _)| idx)
        .unwrap_or(0)
        .min(max_idx);
    let rel = desired_idx as i32 - rec_idx as i32;

    let mut set = DisplayConfigSetDpiScale {
        header: DISPLAYCONFIG_DEVICE_INFO_HEADER {
            r#type: DISPLAYCONFIG_DEVICE_INFO_TYPE(DISPLAYCONFIG_DEVICE_INFO_SET_DPI_SCALE),
            size: size_of::<DisplayConfigSetDpiScale>() as u32,
            adapterId: adapter_id,
            id: source_id,
        },
        scale_rel: rel,
    };
    let status = unsafe { DisplayConfigSetDeviceInfo(&mut set.header) };
    if status != 0 {
        return Err(format!("SET_DPI_SCALE({}) failed ({})", percent, status));
    }
    Ok(())
}

fn query_geometry_for_target(target: VddTargetId) -> Option<DisplayGeometry> {
    let (device_name, source_id) = active_source_for_target(target)?;
    let dev_wide = to_wide(&device_name);
    let mut dm = DEVMODEW::default();
    dm.dmSize = size_of::<DEVMODEW>() as u16;
    let ok = unsafe {
        EnumDisplaySettingsExW(
            PCWSTR(dev_wide.as_ptr()),
            ENUM_CURRENT_SETTINGS,
            &mut dm,
            Default::default(),
        )
        .as_bool()
    };
    if !ok || dm.dmPelsWidth == 0 || dm.dmPelsHeight == 0 {
        return None;
    }
    let pos = unsafe { dm.Anonymous1.Anonymous2.dmPosition };
    let scale = get_dpi_scale_percent(target.adapter_luid, source_id)
        .map(|pct| pct as f64 / 100.0)
        .unwrap_or(1.0);
    Some(DisplayGeometry {
        display_id: target.target_id,
        device_name,
        x: pos.x,
        y: pos.y,
        pixel_width: dm.dmPelsWidth,
        pixel_height: dm.dmPelsHeight,
        scale,
    })
}
