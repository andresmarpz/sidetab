//! Watches every USB device over adb and sets up the tablets: USB forwarding, the app install
//! and the launch.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use crate::mail::Poster;
use crate::paths::{self, Os};
use crate::state::{Msg, Tablet};

const PACKAGE: &str = "com.andresmarpz.sidetab";
const ACTIVITY: &str = "com.andresmarpz.sidetab/.MainActivity";
const SCAN_INTERVAL: Duration = Duration::from_secs(2);
const PROBE_TIMEOUT: Duration = Duration::from_secs(10);
const INSTALL_TIMEOUT: Duration = Duration::from_secs(120);
const RESTORE_TIMEOUT: Duration = Duration::from_millis(800);
const POLL_INTERVAL: Duration = Duration::from_millis(20);
/// Watcher ticks between `peak_refresh_rate` polls while connected (2 ticks = 4 s).
const REFRESH_POLL_TICKS: u32 = 2;
const TARGET_REFRESH_RATE: &str = "120.0";
const MIN_HOLD_HZ: f64 = 119.5;
/// Consecutive failed `adb devices` calls before the last device list is dropped.
const TRANSIENT_TOLERANCE: u32 = 2;
/// Probe attempts per attach, so a device that never answers cannot stall every scan.
const PROBE_ATTEMPTS: u32 = 3;
/// Consecutive failed `reverse` calls before the app explains the forwarding failure.
const REVERSE_ATTEMPTS: u32 = 3;

/// adb's refusal to update an app signed with another key (debug build → release build).
const SIGNATURE_MISMATCH: &str = "INSTALL_FAILED_UPDATE_INCOMPATIBLE";
pub const SIGNATURE_MISMATCH_NOTE: &str =
    "The tablet has a Sidetab build signed with a different key. Uninstall Sidetab on the tablet, then plug it in again.";

#[derive(Clone)]
struct Target {
    adb: PathBuf,
    serial: String,
}

#[derive(Clone, Debug, PartialEq)]
struct Outcome {
    serial: String,
    /// `None` when the install failed, so the last known state is kept.
    installed: Option<bool>,
}

pub struct Adb {
    post: Poster,
    quit: Arc<AtomicBool>,
    target: Arc<Mutex<Option<Target>>>,
    recheck: Arc<AtomicBool>,
    /// The serial whose install is running, if any.
    installing: Arc<Mutex<Option<String>>>,
    outcome: Arc<Mutex<Option<Outcome>>>,
    worker: Option<thread::JoinHandle<()>>,
}

impl Adb {
    pub fn start(post: Poster, engine_epoch: Arc<AtomicU64>, client_connected: Arc<AtomicBool>) -> Adb {
        let quit = Arc::new(AtomicBool::new(false));
        let target = Arc::new(Mutex::new(None));
        let recheck = Arc::new(AtomicBool::new(false));
        let installing = Arc::new(Mutex::new(None));
        let outcome = Arc::new(Mutex::new(None));
        let worker = thread::Builder::new()
            .name("adb-watcher".into())
            .spawn({
                let post = post.clone();
                let quit = Arc::clone(&quit);
                let target = Arc::clone(&target);
                let recheck = Arc::clone(&recheck);
                let installing = Arc::clone(&installing);
                let outcome = Arc::clone(&outcome);
                let client_connected = Arc::clone(&client_connected);
                move || {
                    let mut watcher = Watcher {
                        post,
                        client_connected,
                        engine_epoch,
                        target,
                        recheck,
                        installing,
                        outcome,
                        apk: paths::apk(),
                        adb: None,
                        managed: Vec::new(),
                        last: Tablet::Unknown,
                        transient_failures: 0,
                        usb_notice: false,
                    };
                    watcher.watch(&quit);
                }
            })
            .ok();
        Adb { post, quit, target, recheck, installing, outcome, worker }
    }

    fn current(&self) -> Option<Target> {
        self.target.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).clone()
    }

    /// The manual button and the watcher share one install path, so a second request while one
    /// runs is dropped instead of starting a parallel install.
    pub fn install(&self) {
        let Some((target, apk)) = self.current().zip(paths::apk()) else { return };
        spawn_install(
            target,
            apk,
            self.post.clone(),
            Arc::clone(&self.recheck),
            Arc::clone(&self.installing),
            Arc::clone(&self.outcome),
        );
    }

    pub fn launch(&self) {
        let Some(target) = self.current() else { return };
        let post = self.post.clone();
        thread::Builder::new()
            .name("adb-launch".into())
            .spawn(move || {
                let result = run(&target.adb, &["-s", &target.serial, "shell", "am", "start", "-n", ACTIVITY]);
                if let Err(error) = result {
                    post.post(Msg::Note(format!("Could not open the tablet app: {error}")));
                }
            })
            .ok();
    }
}

impl Drop for Adb {
    fn drop(&mut self) {
        self.quit.store(true, Ordering::SeqCst);
        let Some(worker) = self.worker.take() else { return };
        let deadline = Instant::now() + Duration::from_millis(1500);
        while !worker.is_finished() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(10));
        }
        if worker.is_finished() {
            let _ = worker.join();
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
enum SavedRefreshRate {
    Unset,
    Value(String),
}

impl SavedRefreshRate {
    fn label(&self) -> &str {
        match self {
            SavedRefreshRate::Unset => "unset",
            SavedRefreshRate::Value(value) => value.as_str(),
        }
    }
}

struct Managed {
    serial: String,
    model: Option<String>,
    /// `Some(true)` for a tablet, `Some(false)` for something else, `None` when the probes could
    /// not tell. A `None` is retried on the next tick instead of latching.
    tablet: Option<bool>,
    probed: bool,
    probe_attempts: u32,
    installed: bool,
    /// False until `pm list packages` answered for this attach.
    install_known: bool,
    install_attempts: u32,
    auto_install_tried: bool,
    launched: bool,
    reversed_epoch: u64,
    reverse_failures: u32,
    reverse_notified: bool,
    /// Original `system peak_refresh_rate` read before raising to 120 Hz; `Some` while held.
    saved_peak_refresh: Option<SavedRefreshRate>,
    refresh_poll_countdown: u32,
}

impl Managed {
    fn new(device: &Attached) -> Managed {
        Managed {
            serial: device.serial.clone(),
            model: device.model.clone(),
            tablet: None,
            probed: false,
            probe_attempts: 0,
            installed: false,
            install_known: false,
            install_attempts: 0,
            auto_install_tried: false,
            launched: false,
            reversed_epoch: u64::MAX,
            reverse_failures: 0,
            reverse_notified: false,
            saved_peak_refresh: None,
            refresh_poll_countdown: 0,
        }
    }

    /// An unattended install or launch is for tablets only. When the probes could not tell, the
    /// device still gets USB forwarding and the manual buttons, but nothing starts on its own.
    fn may_be_tablet(&self) -> bool {
        self.tablet != Some(false)
    }
}

struct Watcher {
    post: Poster,
    client_connected: Arc<AtomicBool>,
    engine_epoch: Arc<AtomicU64>,
    target: Arc<Mutex<Option<Target>>>,
    recheck: Arc<AtomicBool>,
    installing: Arc<Mutex<Option<String>>>,
    outcome: Arc<Mutex<Option<Outcome>>>,
    apk: Option<PathBuf>,
    /// Cached adb; `None` makes the next tick look for it again.
    adb: Option<PathBuf>,
    managed: Vec<Managed>,
    last: Tablet,
    transient_failures: u32,
    usb_notice: bool,
}

impl Watcher {
    fn watch(&mut self, quit: &AtomicBool) {
        let mut reported: Option<Tablet> = None;
        loop {
            if quit.load(Ordering::Relaxed) {
                self.restore_all_refresh_rates();
                return;
            }
            let tablet = self.tick();
            if reported.as_ref() != Some(&tablet) {
                self.post.post(Msg::Tablet(tablet.clone()));
                reported = Some(tablet);
            }
            let deadline = Instant::now() + SCAN_INTERVAL;
            while Instant::now() < deadline {
                if quit.load(Ordering::Relaxed) {
                    self.restore_all_refresh_rates();
                    return;
                }
                thread::sleep(Duration::from_millis(100));
            }
        }
    }

    fn report(&mut self, tablet: Tablet) -> Tablet {
        self.last = tablet.clone();
        tablet
    }

    fn forget(&mut self) {
        self.managed.clear();
        *self.target.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        self.retract_usb_notice();
    }

    /// Hides the forwarding notice once no attached device is still failing.
    fn retract_usb_notice(&mut self) {
        if self.usb_notice && !self.managed.iter().any(|managed| managed.reverse_notified) {
            self.usb_notice = false;
            self.post.post(Msg::UsbNotice(None));
        }
    }

    fn adb(&mut self) -> Option<PathBuf> {
        if let Some(at) = &self.adb {
            return Some(at.clone());
        }
        self.adb = adb_path();
        self.adb.clone()
    }

    fn tick(&mut self) -> Tablet {
        let Some(adb) = self.adb() else {
            self.forget();
            return self.report(Tablet::NoAdb);
        };
        let listing = match run(&adb, &["devices", "-l"]) {
            Ok(listing) => {
                self.transient_failures = 0;
                listing
            }
            Err(RunError::Missing(_)) => {
                // The cached binary is gone. Look for it again on the next tick.
                self.adb = None;
                self.forget();
                return self.report(Tablet::NoAdb);
            }
            Err(_) => {
                // adb exists but its server does not answer. Keep the last attach state for a
                // moment instead of claiming adb is missing.
                self.transient_failures += 1;
                if self.transient_failures <= TRANSIENT_TOLERANCE {
                    return self.report(self.last.clone());
                }
                return self.report(Tablet::NoDevice);
            }
        };

        let devices = parse_devices(&listing);
        self.reconcile(&devices);
        self.apply_install_outcome(&adb);
        self.probe(&adb);
        self.forward(&adb);
        self.install_and_launch(&adb);
        self.manage_refresh_rate(&adb);

        let chosen = self
            .managed
            .iter()
            .find(|managed| managed.tablet == Some(true))
            .or_else(|| self.managed.iter().find(|managed| managed.may_be_tablet()));
        let Some(chosen) = chosen else {
            *self.target.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
            let tablet = if devices.unauthorized {
                Tablet::Unauthorized
            } else if devices.offline {
                Tablet::Offline
            } else {
                Tablet::NoDevice
            };
            return self.report(tablet);
        };

        *self.target.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) =
            Some(Target { adb: adb.clone(), serial: chosen.serial.clone() });
        let installing = self.installing.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).as_deref()
            == Some(chosen.serial.as_str());
        let tablet = Tablet::Found {
            model: chosen.model.clone().unwrap_or_else(|| chosen.serial.clone()),
            installed: chosen.installed,
            installing,
        };
        self.report(tablet)
    }

    /// Keeps the per-device state for devices that are still attached.
    fn reconcile(&mut self, devices: &Devices) {
        let mut previous = std::mem::take(&mut self.managed);
        let mut next = Vec::with_capacity(devices.attached.len());
        for device in &devices.attached {
            match previous.iter().position(|managed| managed.serial == device.serial) {
                Some(index) => {
                    let mut managed = previous.remove(index);
                    managed.model = device.model.clone();
                    next.push(managed);
                }
                None => next.push(Managed::new(device)),
            }
        }
        self.managed = next;
    }

    fn apply_install_outcome(&mut self, adb: &Path) {
        let outcome = self.outcome.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).take();
        if let Some(outcome) = outcome
            && let Some(managed) = self.managed.iter_mut().find(|managed| managed.serial == outcome.serial)
            && let Some(installed) = outcome.installed
        {
            managed.installed = installed;
            managed.install_known = true;
            // A replaced package is stopped, so the app has to open again.
            managed.launched = false;
        }
        if self.recheck.swap(false, Ordering::Relaxed) {
            for managed in &mut self.managed {
                if let Some(installed) = app_installed(adb, &managed.serial) {
                    managed.installed = installed;
                    managed.install_known = true;
                }
            }
        }
    }

    fn probe(&mut self, adb: &Path) {
        for managed in &mut self.managed {
            if !managed.probed {
                if managed.probe_attempts >= PROBE_ATTEMPTS {
                    continue;
                }
                managed.probe_attempts += 1;
                let Some(tablet) = is_tablet(adb, &managed.serial) else {
                    // adbd may not be ready yet. Retry on the next tick.
                    continue;
                };
                managed.tablet = Some(tablet);
                managed.probed = true;
            }
            if managed.tablet != Some(true) || managed.install_known || managed.install_attempts >= PROBE_ATTEMPTS {
                continue;
            }
            managed.install_attempts += 1;
            if let Some(installed) = app_installed(adb, &managed.serial) {
                managed.installed = installed;
                managed.install_known = true;
            }
        }
    }

    /// Re-applies `reverse` while no client is connected and after every engine restart. The
    /// epoch only advances on success, so a failed attempt is retried on the next tick.
    fn forward(&mut self, adb: &Path) {
        let epoch = self.engine_epoch.load(Ordering::Relaxed);
        let connected = self.client_connected.load(Ordering::Relaxed);
        for managed in &mut self.managed {
            if connected && managed.reversed_epoch == epoch {
                managed.reverse_failures = 0;
                continue;
            }
            match run(adb, &["-s", &managed.serial, "reverse", "tcp:7878", "tcp:7878"]) {
                Ok(_) => {
                    managed.reversed_epoch = epoch;
                    managed.reverse_failures = 0;
                    managed.reverse_notified = false;
                }
                Err(error) => {
                    managed.reverse_failures += 1;
                    if managed.reverse_failures >= REVERSE_ATTEMPTS && !managed.reverse_notified {
                        managed.reverse_notified = true;
                        if !self.usb_notice {
                            self.usb_notice = true;
                            self.post.post(Msg::UsbNotice(Some(format!(
                                "Could not set up USB forwarding: {error}. Unplug the device and plug it back in."
                            ))));
                        }
                    }
                }
            }
        }
        self.retract_usb_notice();
    }

    fn install_and_launch(&mut self, adb: &Path) {
        let connected = self.client_connected.load(Ordering::Relaxed);
        if self.apk.is_none() {
            self.apk = paths::apk();
        }
        let apk = self.apk.clone();
        for managed in &mut self.managed {
            if managed.tablet != Some(true) {
                continue;
            }
            if !managed.installed
                && managed.install_known
                && !managed.auto_install_tried
                && let Some(apk) = apk.clone()
                && spawn_install(
                    Target { adb: adb.to_path_buf(), serial: managed.serial.clone() },
                    apk,
                    self.post.clone(),
                    Arc::clone(&self.recheck),
                    Arc::clone(&self.installing),
                    Arc::clone(&self.outcome),
                )
            {
                managed.auto_install_tried = true;
                managed.launched = false;
                continue;
            }
            if managed.installed
                && !connected
                && !managed.launched
                && run(adb, &["-s", &managed.serial, "shell", "am", "start", "-n", ACTIVITY]).is_ok()
            {
                managed.launched = true;
            }
        }
    }

    fn manage_refresh_rate(&mut self, adb: &Path) {
        let connected = self.client_connected.load(Ordering::Relaxed);
        for managed in &mut self.managed {
            if managed.tablet != Some(true) {
                continue;
            }
            if !connected {
                if let Some(saved) = managed.saved_peak_refresh.take() {
                    managed.refresh_poll_countdown = 0;
                    if restore_peak_refresh(adb, &managed.serial, &saved, RESTORE_TIMEOUT) {
                        self.post.post(Msg::FlightMark(format!(
                            "adb 120Hz: restored peak_refresh_rate -> {} ({})",
                            saved.label(),
                            managed.serial
                        )));
                    }
                }
                continue;
            }
            if managed.saved_peak_refresh.is_none() {
                let Ok(raw) = read_peak_refresh(adb, &managed.serial) else { continue };
                let saved = parse_refresh_rate(&raw);
                managed.saved_peak_refresh = Some(saved.clone());
                managed.refresh_poll_countdown = REFRESH_POLL_TICKS;
                if is_at_least_120(&raw) {
                    self.post.post(Msg::FlightMark(format!(
                        "adb 120Hz: peak_refresh_rate already {} ({})",
                        saved.label(),
                        managed.serial
                    )));
                } else if set_peak_refresh(adb, &managed.serial, TARGET_REFRESH_RATE, PROBE_TIMEOUT).is_ok() {
                    self.post.post(Msg::FlightMark(format!(
                        "adb 120Hz: set peak_refresh_rate {} -> {} ({})",
                        saved.label(),
                        TARGET_REFRESH_RATE,
                        managed.serial
                    )));
                }
                continue;
            }
            if managed.refresh_poll_countdown > 1 {
                managed.refresh_poll_countdown -= 1;
                continue;
            }
            managed.refresh_poll_countdown = REFRESH_POLL_TICKS;
            let Ok(raw) = read_peak_refresh(adb, &managed.serial) else { continue };
            if !is_at_least_120(&raw)
                && set_peak_refresh(adb, &managed.serial, TARGET_REFRESH_RATE, PROBE_TIMEOUT).is_ok()
            {
                self.post.post(Msg::FlightMark(format!(
                    "adb 120Hz: re-applied peak_refresh_rate {} -> {} ({})",
                    parse_refresh_rate(&raw).label(),
                    TARGET_REFRESH_RATE,
                    managed.serial
                )));
            }
        }
    }

    fn restore_all_refresh_rates(&mut self) {
        let Some(adb) = self.adb.clone() else { return };
        for managed in &mut self.managed {
            if let Some(saved) = managed.saved_peak_refresh.take() {
                managed.refresh_poll_countdown = 0;
                if restore_peak_refresh(&adb, &managed.serial, &saved, RESTORE_TIMEOUT) {
                    self.post.post(Msg::FlightMark(format!(
                        "adb 120Hz: restored peak_refresh_rate -> {} ({})",
                        saved.label(),
                        managed.serial
                    )));
                }
            }
        }
    }
}

fn read_peak_refresh(adb: &Path, serial: &str) -> Result<String, RunError> {
    run(adb, &["-s", serial, "shell", "settings", "get", "system", "peak_refresh_rate"])
}

fn set_peak_refresh(adb: &Path, serial: &str, value: &str, timeout: Duration) -> Result<String, RunError> {
    run_for(adb, &["-s", serial, "shell", "settings", "put", "system", "peak_refresh_rate", value], timeout)
}

fn parse_refresh_rate(raw: &str) -> SavedRefreshRate {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("null") {
        SavedRefreshRate::Unset
    } else {
        SavedRefreshRate::Value(trimmed.to_owned())
    }
}

fn is_at_least_120(raw: &str) -> bool {
    raw.trim().parse::<f64>().is_ok_and(|hz| hz >= MIN_HOLD_HZ)
}

fn restore_peak_refresh(adb: &Path, serial: &str, saved: &SavedRefreshRate, timeout: Duration) -> bool {
    match saved {
        SavedRefreshRate::Unset => run_for(
            adb,
            &["-s", serial, "shell", "settings", "delete", "system", "peak_refresh_rate"],
            timeout,
        )
        .is_ok(),
        SavedRefreshRate::Value(value) if is_at_least_120(value) => true,
        SavedRefreshRate::Value(value) => set_peak_refresh(adb, serial, value, timeout).is_ok(),
    }
}

/// True when adb refused the install because the installed app is signed with another key.
/// The user must uninstall it by hand: uninstalling here would wipe the tablet's pairings.
fn is_signature_mismatch(error: &RunError) -> bool {
    matches!(error, RunError::Failed(line) if line.contains(SIGNATURE_MISMATCH))
}

/// The adb output line reporting a signature mismatch, wherever it is: some adb builds print a
/// warning before it, and the error line normally kept is only the first one.
fn signature_mismatch_line(stdout: &str, stderr: &str) -> Option<String> {
    stderr.lines().chain(stdout.lines()).map(str::trim).find(|line| line.contains(SIGNATURE_MISMATCH)).map(str::to_owned)
}

/// True for a note `install_failure_note` produced, so a later successful install can clear it.
pub fn is_install_failure_note(note: &str) -> bool {
    note == SIGNATURE_MISMATCH_NOTE || note.starts_with("Could not install the tablet app")
}

/// The note shown when an install fails.
fn install_failure_note(error: &RunError) -> String {
    if is_signature_mismatch(error) {
        SIGNATURE_MISMATCH_NOTE.to_owned()
    } else {
        format!("Could not install the tablet app: {error}")
    }
}

/// Starts one install on its own thread. False when another install already runs.
fn spawn_install(
    target: Target,
    apk: PathBuf,
    post: Poster,
    recheck: Arc<AtomicBool>,
    installing: Arc<Mutex<Option<String>>>,
    outcome: Arc<Mutex<Option<Outcome>>>,
) -> bool {
    {
        let mut owner = installing.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        if owner.is_some() {
            return false;
        }
        *owner = Some(target.serial.clone());
    }
    let spawned = thread::Builder::new().name("adb-install".into()).spawn({
        let serial = target.serial.clone();
        let installing = Arc::clone(&installing);
        move || {
            let at = apk.to_string_lossy().into_owned();
            let result = run_for(&target.adb, &["-s", &target.serial, "install", "-r", &at], INSTALL_TIMEOUT);
            if let Err(error) = &result {
                post.post(Msg::Note(install_failure_note(error)));
            }
            let installed = result.is_ok().then_some(true);
            *outcome.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(Outcome { serial, installed });
            *installing.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
            recheck.store(true, Ordering::Relaxed);
        }
    });
    if spawned.is_err() {
        *installing.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        return false;
    }
    true
}

#[derive(Debug, PartialEq)]
enum RunError {
    /// adb could not be executed at all.
    Missing(String),
    /// The call did not finish in its time budget.
    Timeout,
    /// adb ran and reported a problem, or its exit status was nonzero.
    Failed(String),
}

impl std::fmt::Display for RunError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            RunError::Missing(message) => write!(formatter, "{message}"),
            RunError::Timeout => write!(formatter, "adb did not answer in time"),
            RunError::Failed(line) => write!(formatter, "{line}"),
        }
    }
}

/// One probe with the default time budget.
fn run(adb: &Path, args: &[&str]) -> Result<String, RunError> {
    run_for(adb, args, PROBE_TIMEOUT)
}

/// One adb call with a bound on how long it may take. A hung adb never stalls the caller past
/// its budget: the child is killed and the call reports a timeout.
fn run_for(adb: &Path, args: &[&str], timeout: Duration) -> Result<String, RunError> {
    let mut command = Command::new(adb);
    command.args(args).stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    // adb and `where` are console programs on Windows; never flash a terminal window.
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000);
    }
    let mut child = command.spawn().map_err(|error| RunError::Missing(error.to_string()))?;
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(RunError::Timeout);
            }
            Ok(None) => thread::sleep(POLL_INTERVAL),
            Err(error) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(RunError::Missing(error.to_string()));
            }
        }
    }
    let output = child.wait_with_output().map_err(|error| RunError::Missing(error.to_string()))?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_owned();
    let failure = || stdout.lines().find(|line| line.starts_with("Failure") || line.contains("error:")).map(|line| line.trim().to_owned());
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let line = signature_mismatch_line(&stdout, &stderr)
            .or_else(|| stderr.lines().map(str::trim).find(|line| !line.is_empty()).map(str::to_owned))
            .or_else(failure)
            .unwrap_or_else(|| "adb failed".to_owned());
        return Err(RunError::Failed(line));
    }
    if let Some(line) = signature_mismatch_line(&stdout, "").or_else(failure) {
        return Err(RunError::Failed(line));
    }
    Ok(stdout)
}

fn app_installed(adb: &Path, serial: &str) -> Option<bool> {
    run(adb, &["-s", serial, "shell", "pm", "list", "packages", PACKAGE])
        .ok()
        .map(|text| text.lines().any(|line| line.trim() == format!("package:{PACKAGE}")))
}

/// Tablets are told apart by their build characteristics, or by a smallest width of 600dp when
/// that prop says nothing useful. `None` means neither probe answered.
fn is_tablet(adb: &Path, serial: &str) -> Option<bool> {
    let characteristics = run(adb, &["-s", serial, "shell", "getprop", "ro.build.characteristics"])
        .ok()
        .unwrap_or_default();
    if characteristics.split(',').any(|value| value.trim() == "tablet") {
        return Some(true);
    }
    let size = run(adb, &["-s", serial, "shell", "wm", "size"]).ok()?;
    let density = run(adb, &["-s", serial, "shell", "wm", "density"]).ok()?;
    let (width, height) = parse_size(&size)?;
    let density = parse_density(&density)?;
    if density == 0 {
        return None;
    }
    Some(width.min(height) as u64 * 160 / density as u64 >= 600)
}

/// "Physical size: 2400x1600", and the last line wins when an override follows.
fn parse_size(text: &str) -> Option<(u32, u32)> {
    let line = text.lines().rev().find(|line| line.contains('x'))?;
    let size = line.rsplit(':').next()?.trim();
    let (width, height) = size.split_once('x')?;
    Some((width.trim().parse().ok()?, height.trim().parse().ok()?))
}

/// "Physical density: 420".
fn parse_density(text: &str) -> Option<u32> {
    let line = text.lines().rev().find(|line| line.contains(':'))?;
    line.rsplit(':').next()?.trim().parse().ok()
}

#[derive(Clone, Debug, PartialEq)]
struct Attached {
    serial: String,
    model: Option<String>,
}

#[derive(Debug, Default, PartialEq)]
struct Devices {
    attached: Vec<Attached>,
    unauthorized: bool,
    offline: bool,
}

/// Every device in state `device`, plus whether adb also listed one waiting for permission or
/// offline.
fn parse_devices(listing: &str) -> Devices {
    let mut devices = Devices::default();
    for line in listing.lines().skip(1) {
        let mut fields = line.split_whitespace();
        let Some(serial) = fields.next() else { continue };
        let Some(state) = fields.next() else { continue };
        match state {
            "device" => {
                let mut model = None;
                for field in fields {
                    if let Some(name) = field.strip_prefix("model:") {
                        model = Some(name.replace('_', " "));
                    }
                }
                devices.attached.push(Attached { serial: serial.to_owned(), model });
            }
            "unauthorized" => devices.unauthorized = true,
            "offline" => devices.offline = true,
            _ => {}
        }
    }
    devices
}

/// Every place adb is known to live in a launch from Finder or the Start menu, in priority
/// order. `$ADB` wins so the app and the tests can point at another binary.
fn adb_candidates(
    os: Os,
    adb_env: Option<PathBuf>,
    android_home: Option<PathBuf>,
    android_sdk_root: Option<PathBuf>,
    home: Option<&Path>,
    local_appdata: Option<PathBuf>,
    path_dirs: &[PathBuf],
) -> Vec<PathBuf> {
    let exe = if os.is_windows() { "adb.exe" } else { "adb" };
    let mut candidates = Vec::new();
    candidates.extend(adb_env);
    candidates.extend(android_home.map(|dir| dir.join("platform-tools").join(exe)));
    candidates.extend(android_sdk_root.map(|dir| dir.join("platform-tools").join(exe)));
    if os.is_windows() {
        candidates.extend(local_appdata.map(|dir| dir.join("Android").join("Sdk").join("platform-tools").join(exe)));
    } else {
        candidates.push(PathBuf::from("/opt/homebrew/bin/adb"));
        candidates.push(PathBuf::from("/usr/local/bin/adb"));
    }
    if let Some(home) = home {
        if os.is_windows() {
            candidates.push(home.join("AppData").join("Local").join("Android").join("Sdk").join("platform-tools").join(exe));
        } else {
            candidates.push(home.join("Library/Android/sdk/platform-tools/adb"));
            candidates.push(home.join("Android/Sdk/platform-tools/adb"));
        }
    }
    candidates.extend(path_dirs.iter().map(|dir| dir.join(exe)));
    candidates
}

fn first_file(candidates: &[PathBuf]) -> Option<PathBuf> {
    candidates.iter().find(|at| at.is_file()).cloned()
}

fn adb_path() -> Option<PathBuf> {
    let os = paths::THIS_OS;
    let home = dirs::home_dir();
    let path_dirs: Vec<PathBuf> = std::env::var_os("PATH")
        .map(|path| std::env::split_paths(&path).collect())
        .unwrap_or_default();
    let candidates = adb_candidates(
        os,
        std::env::var_os("ADB").map(PathBuf::from),
        std::env::var_os("ANDROID_HOME").map(PathBuf::from),
        std::env::var_os("ANDROID_SDK_ROOT").map(PathBuf::from),
        home.as_deref(),
        std::env::var_os("LOCALAPPDATA").map(PathBuf::from),
        &path_dirs,
    );
    if let Some(found) = first_file(&candidates) {
        return Some(found);
    }
    last_resort_adb(os)
}

/// The platform's own search, for an adb installed somewhere unusual: `where adb` on Windows,
/// a login shell on macOS, since a Finder launch does not source the shell profile.
fn last_resort_adb(os: Os) -> Option<PathBuf> {
    if os.is_windows() {
        let output = run_for(Path::new("where"), &["adb"], Duration::from_secs(5)).ok()?;
        return output.lines().map(str::trim).filter(|line| !line.is_empty()).map(PathBuf::from).find(|at| at.is_file());
    }
    login_shell_adb()
}

fn login_shell_adb() -> Option<PathBuf> {
    let output = run_for(Path::new("/bin/zsh"), &["-lic", "command -v adb"], Duration::from_secs(5)).ok()?;
    output.lines().rev().map(str::trim).filter(|line| !line.is_empty()).find_map(|line| {
        let at = PathBuf::from(line);
        at.is_file().then_some(at)
    })
}

#[cfg(test)]
mod tests {
    // The process tests drive /bin/sh fakes; on Windows only the pure tests run.
    #![cfg_attr(not(unix), allow(dead_code, unused_imports))]

    use super::*;
    use crate::mail::Mailbox;
    use rune::Waker;

    const TABLET: &str = "List of devices attached\nR58M12345\tdevice product:e3q model:TCL_Tab_1A_Plus device:e3q transport_id:1\n";
    const SCRIPT: &str = r#"#!/bin/sh
dir="__DIR__"
printf '%s\n' "$*" >> "$dir/calls.log"
if [ "$1" = "devices" ]; then
  if [ -f "$dir/slow-devices" ]; then
    sleep 5
  fi
  if [ -f "$dir/fail-devices" ]; then
    echo "error: cannot connect to daemon" >&2
    exit 1
  fi
  cat "$dir/devices.txt"
  exit 0
fi
if [ "$1" = "-s" ]; then
  shift
  serial="$1"
  shift
  case "$1" in
    reverse)
      if [ -f "$dir/fail-reverse" ]; then
        echo "error: closed" >&2
        exit 1
      fi
      echo "tcp:7878 tcp:7878"
      ;;
    install)
      delay=0
      [ -f "$dir/install-delay" ] && delay=$(cat "$dir/install-delay")
      sleep "$delay"
      if [ -f "$dir/fail-install" ]; then
        echo "Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]" >&2
        exit 1
      fi
      touch "$dir/installed-$serial"
      echo "Success"
      ;;
    shell)
      shift
      if [ -f "$dir/fail-shell" ]; then
        echo "error: closed" >&2
        exit 1
      fi
      case "$1" in
        pm)
          [ -f "$dir/installed-$serial" ] && echo "package:com.andresmarpz.sidetab"
          ;;
        getprop)
          if [ -f "$dir/characteristics-$serial" ]; then cat "$dir/characteristics-$serial"; else echo "default"; fi
          ;;
        wm)
          if [ "$2" = "size" ]; then cat "$dir/size-$serial"; else cat "$dir/density-$serial"; fi
          ;;
        am)
          touch "$dir/launched-$serial"
          echo "Starting: Intent { cmp=com.andresmarpz.sidetab/.MainActivity }"
          ;;
        settings)
          case "$2" in
            get)
              if [ -f "$dir/refresh-$serial" ]; then cat "$dir/refresh-$serial"; else echo "null"; fi
              ;;
            put)
              printf '%s\n' "$5" > "$dir/refresh-$serial"
              ;;
            delete)
              rm -f "$dir/refresh-$serial"
              ;;
          esac
          ;;
      esac
      ;;
  esac
  exit 0
fi
"#;

    struct Fake {
        dir: PathBuf,
        adb: PathBuf,
    }

    impl Fake {
        fn new(name: &str, devices: &str) -> Fake {
            let dir = std::env::temp_dir().join(format!("sidetab-adb-{name}-{}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).expect("temp dir");
            std::fs::write(dir.join("devices.txt"), devices).expect("devices");
            let adb = dir.join("adb");
            std::fs::write(&adb, SCRIPT.replace("__DIR__", &dir.to_string_lossy())).expect("script");
            let status = Command::new("chmod").arg("+x").arg(&adb).status().expect("chmod");
            assert!(status.success());
            Fake { dir, adb }
        }

        fn set(&self, name: &str, contents: &str) {
            std::fs::write(self.dir.join(name), contents).expect("write state");
        }

        fn touch(&self, name: &str) {
            std::fs::write(self.dir.join(name), "").expect("touch state");
        }

        fn remove(&self, name: &str) {
            let _ = std::fs::remove_file(self.dir.join(name));
        }

        fn has(&self, name: &str) -> bool {
            self.dir.join(name).is_file()
        }

        fn calls(&self) -> String {
            std::fs::read_to_string(self.dir.join("calls.log")).unwrap_or_default()
        }

        fn count(&self, needle: &str) -> usize {
            self.calls().lines().filter(|line| line.contains(needle)).count()
        }

        fn cleanup(&self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn watcher(post: Poster, adb: PathBuf) -> Watcher {
        Watcher {
            post,
            client_connected: Arc::new(AtomicBool::new(false)),
            engine_epoch: Arc::new(AtomicU64::new(0)),
            target: Arc::new(Mutex::new(None)),
            recheck: Arc::new(AtomicBool::new(false)),
            installing: Arc::new(Mutex::new(None)),
            outcome: Arc::new(Mutex::new(None)),
            apk: None,
            adb: Some(adb),
            managed: Vec::new(),
            last: Tablet::Unknown,
            transient_failures: 0,
            usb_notice: false,
        }
    }

    fn installing(watcher: &Watcher) -> bool {
        watcher.installing.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).is_some()
    }

    fn open() -> (Mailbox, Poster) {
        let waker: Waker = std::sync::Arc::new(|| {});
        Mailbox::open(waker)
    }

    #[test]
    fn devices_in_state_device_are_all_listed_with_their_models() {
        let both = parse_devices(
            "List of devices attached\nR58M12345\tdevice product:e3q model:TCL_Tab_1A_Plus device:e3q transport_id:1\nSM123\tdevice model:Pixel_8\n",
        );
        assert_eq!(
            both.attached,
            vec![
                Attached { serial: "R58M12345".into(), model: Some("TCL Tab 1A Plus".into()) },
                Attached { serial: "SM123".into(), model: Some("Pixel 8".into()) },
            ]
        );

        let unauthorized = parse_devices("List of devices attached\nR58M12345\tunauthorized\n");
        assert!(unauthorized.attached.is_empty() && unauthorized.unauthorized);

        let offline = parse_devices("List of devices attached\nR58M12345\toffline\n");
        assert!(offline.attached.is_empty() && offline.offline);

        assert_eq!(parse_devices("List of devices attached\n"), Devices::default());
    }

    #[test]
    fn adb_is_found_in_the_sdk_folders_before_a_login_shell_is_asked() {
        let home = PathBuf::from("/Users/test");
        let path_dirs = [PathBuf::from("/usr/bin"), PathBuf::from("/opt/bin")];
        let candidates = adb_candidates(
            Os::Mac,
            Some(PathBuf::from("/custom/adb")),
            Some(PathBuf::from("/android")),
            Some(PathBuf::from("/sdkroot")),
            Some(&home),
            None,
            &path_dirs,
        );
        let position = |at: PathBuf| {
            candidates.iter().position(|candidate| *candidate == at).unwrap_or_else(|| panic!("{at:?} is missing"))
        };
        assert_eq!(position(PathBuf::from("/custom/adb")), 0, "ADB wins");
        assert!(position(PathBuf::from("/android/platform-tools/adb")) < position(PathBuf::from("/opt/homebrew/bin/adb")));
        assert!(position(PathBuf::from("/sdkroot/platform-tools/adb")) < position(PathBuf::from("/usr/local/bin/adb")));
        assert!(
            position(PathBuf::from("/Users/test/Android/Sdk/platform-tools/adb")) < position(PathBuf::from("/usr/bin/adb"))
        );
        assert!(position(PathBuf::from("/usr/bin/adb")) < position(PathBuf::from("/opt/bin/adb")));
    }

    #[test]
    fn on_windows_adb_comes_from_the_sdk_folder_with_its_exe_name() {
        let local = PathBuf::from(r"C:\Users\ada\AppData\Local");
        let path_dirs = [PathBuf::from(r"C:\Windows")];
        let candidates = adb_candidates(
            Os::Windows,
            Some(PathBuf::from(r"C:\tools\adb.exe")),
            Some(PathBuf::from(r"C:\android")),
            Some(PathBuf::from(r"C:\sdk")),
            None,
            Some(local.clone()),
            &path_dirs,
        );
        assert_eq!(candidates[0], PathBuf::from(r"C:\tools\adb.exe"), "$ADB wins");
        let android = PathBuf::from(r"C:\android").join("platform-tools").join("adb.exe");
        let sdk = PathBuf::from(r"C:\sdk").join("platform-tools").join("adb.exe");
        let standard = local.join("Android").join("Sdk").join("platform-tools").join("adb.exe");
        let path = PathBuf::from(r"C:\Windows").join("adb.exe");
        let position = |at: &PathBuf| {
            candidates.iter().position(|candidate| candidate == at).unwrap_or_else(|| panic!("{at:?} is missing"))
        };
        assert!(position(&android) < position(&path));
        assert!(position(&sdk) < position(&path));
        assert!(position(&standard) < position(&path), "the standard SDK install is found before PATH");
    }

    #[test]
    fn the_first_candidate_that_exists_is_used() {
        let dir = std::env::temp_dir().join(format!("sidetab-adb-first-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("temp dir");
        let present = dir.join("adb");
        std::fs::write(&present, "").expect("write");
        let candidates = [dir.join("missing"), present.clone(), dir.join("also-missing")];
        assert_eq!(first_file(&candidates), Some(present));
        assert_eq!(first_file(&[dir.join("missing")]), None);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn usb_forwarding_is_reapplied_while_no_client_is_connected_and_only_success_is_remembered() {
        let fake = Fake::new("reverse", TABLET);
        fake.set("characteristics-R58M12345", "tablet");
        fake.touch("installed-R58M12345");
        let (_mailbox, post) = open();
        let mut watcher = watcher(post, fake.adb.clone());

        assert!(matches!(watcher.tick(), Tablet::Found { installed: true, .. }));
        let first = fake.count("-s R58M12345 reverse");
        assert_eq!(first, 1, "a fresh attach applies the reverse");

        watcher.tick();
        assert_eq!(fake.count("-s R58M12345 reverse"), first + 1, "no client: every tick re-applies it");

        watcher.client_connected.store(true, Ordering::Relaxed);
        let quiet = fake.count("-s R58M12345 reverse");
        watcher.tick();
        assert_eq!(fake.count("-s R58M12345 reverse"), quiet, "a connected client needs no re-apply");

        watcher.engine_epoch.fetch_add(1, Ordering::Relaxed);
        watcher.tick();
        assert_eq!(fake.count("-s R58M12345 reverse"), quiet + 1, "an engine restart re-applies it");

        fake.touch("fail-reverse");
        watcher.engine_epoch.fetch_add(1, Ordering::Relaxed);
        watcher.tick();
        let failed = fake.count("-s R58M12345 reverse");
        watcher.tick();
        assert_eq!(fake.count("-s R58M12345 reverse"), failed + 1, "a failed attempt is not remembered as done");
        fake.cleanup();
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn a_persistent_forwarding_failure_is_reported_once() {
        let fake = Fake::new("reverse-notice", TABLET);
        fake.set("characteristics-R58M12345", "tablet");
        fake.touch("installed-R58M12345");
        fake.touch("fail-reverse");
        let (mailbox, post) = open();
        let mut watcher = watcher(post, fake.adb.clone());
        watcher.client_connected.store(true, Ordering::Relaxed);
        watcher.engine_epoch.store(1, Ordering::Relaxed);

        let mut notes = 0;
        for _ in 0..6 {
            watcher.tick();
            notes += mailbox.drain().iter().filter(|message| matches!(message, Msg::UsbNotice(Some(_)))).count();
        }
        assert_eq!(notes, 1, "the app explains the forwarding failure once, not every tick");

        fake.remove("fail-reverse");
        watcher.tick();
        let recovered: Vec<Msg> = mailbox.drain();
        assert!(
            recovered.iter().any(|message| matches!(message, Msg::UsbNotice(None))),
            "a later success retracts the notice"
        );
        assert!(!watcher.managed[0].reverse_notified);
        fake.cleanup();
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn an_install_runs_off_the_watcher_then_relaunches_the_app() {
        let fake = Fake::new("install", TABLET);
        fake.set("characteristics-R58M12345", "tablet");
        fake.set("install-delay", "2");
        let (_mailbox, post) = open();
        let mut watcher = watcher(post, fake.adb.clone());
        watcher.apk = Some(fake.dir.join("sidetab.apk"));

        let started = Instant::now();
        let first = watcher.tick();
        assert!(started.elapsed() < Duration::from_secs(1), "the watcher does not wait for the install");
        assert_eq!(first, Tablet::Found { model: "TCL Tab 1A Plus".into(), installed: false, installing: true });

        let deadline = Instant::now() + Duration::from_secs(15);
        while installing(&watcher) {
            assert!(Instant::now() < deadline, "the install never finished");
            thread::sleep(Duration::from_millis(20));
        }
        assert!(fake.has("installed-R58M12345"), "the install ran");

        let after = watcher.tick();
        assert_eq!(after, Tablet::Found { model: "TCL Tab 1A Plus".into(), installed: true, installing: false });
        assert!(fake.has("launched-R58M12345"), "a successful install relaunches the app when no client is connected");
        fake.cleanup();
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn only_tablets_are_installed_and_launched_but_every_device_gets_forwarding() {
        let fake = Fake::new(
            "two-devices",
            "List of devices attached\nPHONE\tdevice model:Pixel_8\nTABLET\tdevice model:TCL_Tab\n",
        );
        fake.set("size-PHONE", "Physical size: 1080x2400");
        fake.set("density-PHONE", "Physical density: 420");
        fake.set("size-TABLET", "Physical size: 1920x1200");
        fake.set("density-TABLET", "Physical density: 240");
        let (_mailbox, post) = open();
        let mut watcher = watcher(post, fake.adb.clone());
        watcher.apk = Some(fake.dir.join("sidetab.apk"));

        let tablet = watcher.tick();
        assert_eq!(tablet, Tablet::Found { model: "TCL Tab".into(), installed: false, installing: true });
        assert_eq!(watcher.managed.len(), 2, "both attach states are tracked");
        assert!(fake.count("-s PHONE reverse") >= 1 && fake.count("-s TABLET reverse") >= 1);

        let deadline = Instant::now() + Duration::from_secs(15);
        while installing(&watcher) {
            assert!(Instant::now() < deadline, "the tablet install never finished");
            thread::sleep(Duration::from_millis(20));
        }
        watcher.tick();
        assert!(fake.has("installed-TABLET"), "the tablet is installed");
        assert!(!fake.has("installed-PHONE"), "a phone is never installed");
        assert!(fake.has("launched-TABLET"), "the tablet app opens");
        assert!(!fake.has("launched-PHONE"), "the app never opens on a phone");
        fake.cleanup();
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn a_probe_that_fails_while_adbd_wakes_up_is_retried_without_installing() {
        let fake = Fake::new("probe-retry", TABLET);
        fake.set("characteristics-R58M12345", "tablet");
        fake.touch("installed-R58M12345");
        fake.touch("fail-shell");
        let (_mailbox, post) = open();
        let mut watcher = watcher(post, fake.adb.clone());
        watcher.apk = Some(fake.dir.join("sidetab.apk"));

        let first = watcher.tick();
        assert!(
            matches!(first, Tablet::Found { installed: false, installing: false, .. }),
            "an unreadable device is shown, not installed into: {first:?}"
        );
        assert_eq!(fake.count("install -r"), 0, "nothing is installed while the probes fail");

        fake.remove("fail-shell");
        let second = watcher.tick();
        assert_eq!(second, Tablet::Found { model: "TCL Tab 1A Plus".into(), installed: true, installing: false });
        assert_eq!(fake.count("install -r"), 0, "the app was there all along");
        fake.cleanup();
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn a_reinstall_relaunches_an_app_that_was_already_launched() {
        let fake = Fake::new("reinstall", TABLET);
        fake.set("characteristics-R58M12345", "tablet");
        fake.touch("installed-R58M12345");
        let (_mailbox, post) = open();
        let mut watcher = watcher(post, fake.adb.clone());

        assert!(matches!(watcher.tick(), Tablet::Found { installed: true, .. }));
        assert_eq!(fake.count("am start"), 1, "the app opens on a fresh attach");

        let started = spawn_install(
            Target { adb: fake.adb.clone(), serial: "R58M12345".into() },
            fake.dir.join("sidetab.apk"),
            watcher.post.clone(),
            Arc::clone(&watcher.recheck),
            Arc::clone(&watcher.installing),
            Arc::clone(&watcher.outcome),
        );
        assert!(started, "the update starts");
        let deadline = Instant::now() + Duration::from_secs(10);
        while installing(&watcher) {
            assert!(Instant::now() < deadline, "the update never finished");
            thread::sleep(Duration::from_millis(20));
        }

        watcher.tick();
        assert_eq!(fake.count("am start"), 2, "an install force-stops the app, so it opens again");
        fake.cleanup();
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn a_hung_adb_call_is_killed_at_its_timeout() {
        let fake = Fake::new("timeout", TABLET);
        fake.touch("slow-devices");
        let started = Instant::now();
        let result = run_for(&fake.adb, &["devices", "-l"], Duration::from_millis(200));
        assert!(matches!(result, Err(RunError::Timeout)), "{result:?}");
        assert!(started.elapsed() < Duration::from_secs(3), "the call does not wait for adb");
        fake.cleanup();
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn a_failing_adb_server_keeps_the_last_attach_state_but_a_missing_adb_does_not() {
        let fake = Fake::new("transient", TABLET);
        fake.set("characteristics-R58M12345", "tablet");
        fake.touch("installed-R58M12345");
        let (_mailbox, post) = open();
        let mut watcher = watcher(post, fake.adb.clone());

        assert!(matches!(watcher.tick(), Tablet::Found { .. }));
        fake.touch("fail-devices");
        assert!(matches!(watcher.tick(), Tablet::Found { .. }), "a daemon error is not 'adb not found'");
        assert!(matches!(watcher.tick(), Tablet::Found { .. }), "the attach state survives a couple of ticks");
        assert_eq!(watcher.tick(), Tablet::NoDevice, "then the stale list is dropped, still not 'adb not found'");

        watcher.adb = Some(fake.dir.join("no-such-adb"));
        assert_eq!(watcher.tick(), Tablet::NoAdb);
        assert!(watcher.adb.is_none(), "a vanished binary is looked up again");
        fake.cleanup();
    }

    #[test]
    fn a_signature_mismatch_is_recognised_from_adb_output() {
        assert!(is_signature_mismatch(&RunError::Failed(
            "adb: failed to install /x/sidetab.apk: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: Existing package com.andresmarpz.sidetab signatures do not match newer version; ignoring!]".into(),
        )));
        assert!(is_signature_mismatch(&RunError::Failed(
            "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]".into(),
        )));
    }

    #[test]
    fn other_install_errors_are_not_signature_mismatches() {
        assert!(!is_signature_mismatch(&RunError::Failed(
            "Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]".into(),
        )));
        assert!(!is_signature_mismatch(&RunError::Timeout));
        assert!(!is_signature_mismatch(&RunError::Missing(
            "INSTALL_FAILED_UPDATE_INCOMPATIBLE".into(),
        )));
    }

    #[test]
    fn a_signature_mismatch_is_found_after_other_output() {
        let stderr = "WARNING: linker: unused DT entry\nadb: failed to install a.apk: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures do not match]\n";
        let line = signature_mismatch_line("Performing Streamed Install\n", stderr).expect("found");
        assert!(is_signature_mismatch(&RunError::Failed(line)));
        let line = signature_mismatch_line("Performing Streamed Install\nFailure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]\n", "warning\n");
        assert!(line.is_some());
        assert_eq!(signature_mismatch_line("Success\n", "warning\n"), None);
    }

    #[test]
    fn an_install_failure_note_explains_a_signature_mismatch() {
        let mismatch = RunError::Failed("Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]".into());
        assert_eq!(install_failure_note(&mismatch), SIGNATURE_MISMATCH_NOTE);

        let other = RunError::Failed("Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]".into());
        assert!(install_failure_note(&other).starts_with("Could not install the tablet app:"));

        assert!(is_install_failure_note(&install_failure_note(&mismatch)), "a reinstall clears it");
        assert!(is_install_failure_note(&install_failure_note(&other)));
        assert!(!is_install_failure_note("Engine stopped (exit 1)"));
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn peak_refresh_rate_is_held_at_120_reapplied_and_restored_on_disconnect() {
        let fake = Fake::new("refresh-hold", TABLET);
        fake.set("characteristics-R58M12345", "tablet");
        fake.touch("installed-R58M12345");
        fake.set("refresh-R58M12345", "60.0");
        let (mailbox, post) = open();
        let mut watcher = watcher(post, fake.adb.clone());
        watcher.client_connected.store(true, Ordering::Relaxed);

        watcher.tick();
        let current = std::fs::read_to_string(fake.dir.join("refresh-R58M12345")).unwrap_or_default();
        assert_eq!(current.trim(), "120.0", "connect raises peak_refresh_rate to 120.0");
        assert!(mailbox.drain().iter().any(|m| matches!(m, Msg::FlightMark(t) if t.contains("set peak_refresh_rate 60.0 -> 120.0"))));

        // Simulate TclRefreshRateForPenManagerImpl dropping it back to 60.0.
        fake.set("refresh-R58M12345", "60.0");
        watcher.tick(); // countdown 2 -> 1
        watcher.tick(); // poll fires and re-applies 120.0
        let reapplied = std::fs::read_to_string(fake.dir.join("refresh-R58M12345")).unwrap_or_default();
        assert_eq!(reapplied.trim(), "120.0", "watcher re-applies 120.0 after vendor reset");
        assert!(mailbox.drain().iter().any(|m| matches!(m, Msg::FlightMark(t) if t.contains("re-applied peak_refresh_rate 60.0 -> 120.0"))));

        // Disconnect restores the original 60.0 once (idempotent on further ticks).
        watcher.client_connected.store(false, Ordering::Relaxed);
        watcher.tick();
        let restored = std::fs::read_to_string(fake.dir.join("refresh-R58M12345")).unwrap_or_default();
        assert_eq!(restored.trim(), "60.0", "disconnect restores saved peak_refresh_rate");
        let puts_after_restore = fake.count("settings put system peak_refresh_rate");
        watcher.tick();
        assert_eq!(fake.count("settings put system peak_refresh_rate"), puts_after_restore, "restore is idempotent");
        fake.cleanup();
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn unset_peak_refresh_rate_is_deleted_on_quit_and_unplug_is_safe() {
        let fake = Fake::new("refresh-quit", TABLET);
        fake.set("characteristics-R58M12345", "tablet");
        fake.touch("installed-R58M12345");
        let (_mailbox, post) = open();
        let mut watcher = watcher(post, fake.adb.clone());
        watcher.client_connected.store(true, Ordering::Relaxed);

        watcher.tick();
        assert!(fake.has("refresh-R58M12345"), "unset peak_refresh_rate is set to 120.0");
        watcher.restore_all_refresh_rates();
        assert!(!fake.has("refresh-R58M12345"), "quit deletes an originally unset peak_refresh_rate");

        // Reconnect then vanish (unplug): no panic or stale restore.
        watcher.tick();
        fake.set("devices.txt", "List of devices attached\n");
        watcher.tick();
        assert!(watcher.managed.is_empty());
        watcher.restore_all_refresh_rates();
        fake.cleanup();
    }
}
