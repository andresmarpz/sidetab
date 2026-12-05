//! Watches the USB tablet over adb and sets it up once per attach.

use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use crate::mail::Poster;
use crate::paths;
use crate::state::{Msg, Tablet};

const PACKAGE: &str = "com.andresmarpz.sidetab";
const ACTIVITY: &str = "com.andresmarpz.sidetab/.MainActivity";
const SCAN_INTERVAL: Duration = Duration::from_secs(2);

#[derive(Clone)]
struct Target {
    adb: PathBuf,
    serial: String,
}

pub struct Adb {
    post: Poster,
    quit: Arc<AtomicBool>,
    target: Arc<Mutex<Option<Target>>>,
    recheck: Arc<AtomicBool>,
    worker: Option<thread::JoinHandle<()>>,
}

impl Adb {
    pub fn start(post: Poster, engine_epoch: Arc<AtomicU64>, client_connected: Arc<AtomicBool>) -> Adb {
        let quit = Arc::new(AtomicBool::new(false));
        let target = Arc::new(Mutex::new(None));
        let recheck = Arc::new(AtomicBool::new(false));
        let worker = thread::Builder::new()
            .name("adb-watcher".into())
            .spawn({
                let (post, quit, target, recheck) = (post.clone(), Arc::clone(&quit), Arc::clone(&target), Arc::clone(&recheck));
                move || {
                    let mut watcher = Watcher {
                        post,
                        client_connected,
                        engine_epoch,
                        target,
                        recheck,
                        attached: None,
                        installed: false,
                        reversed_epoch: u64::MAX,
                    };
                    watcher.watch(&quit);
                }
            })
            .ok();
        Adb { post, quit, target, recheck, worker }
    }

    fn current(&self) -> Option<Target> {
        self.target.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).clone()
    }

    pub fn install(&self) {
        let Some((target, apk)) = self.current().zip(paths::apk()) else { return };
        let post = self.post.clone();
        let recheck = Arc::clone(&self.recheck);
        thread::Builder::new()
            .name("adb-install".into())
            .spawn(move || {
                let at = apk.to_string_lossy().into_owned();
                let result = run(&target.adb, &["-s", &target.serial, "install", "-r", &at]);
                if let Err(error) = result {
                    post.post(Msg::Note(format!("Could not install the tablet app: {error}")));
                }
                recheck.store(true, Ordering::Relaxed);
            })
            .ok();
    }

    pub fn launch(&self) {
        let Some(target) = self.current() else { return };
        let post = self.post.clone();
        thread::Builder::new()
            .name("adb-launch".into())
            .spawn(move || {
                if let Err(error) = run(&target.adb, &["-s", &target.serial, "shell", "am", "start", "-n", ACTIVITY]) {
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
        let deadline = Instant::now() + Duration::from_millis(300);
        while !worker.is_finished() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(10));
        }
        if worker.is_finished() {
            let _ = worker.join();
        }
    }
}

struct Watcher {
    post: Poster,
    client_connected: Arc<AtomicBool>,
    engine_epoch: Arc<AtomicU64>,
    target: Arc<Mutex<Option<Target>>>,
    recheck: Arc<AtomicBool>,
    attached: Option<String>,
    installed: bool,
    reversed_epoch: u64,
}

fn adb_path() -> Option<PathBuf> {
    if let Ok(raw) = std::env::var("ADB") {
        let at = PathBuf::from(raw);
        if at.is_file() {
            return Some(at);
        }
    }
    let home = dirs::home_dir();
    let candidates = [Some(PathBuf::from("/opt/homebrew/bin/adb")), home.map(|h| h.join("Library/Android/sdk/platform-tools/adb"))];
    for candidate in candidates.into_iter().flatten() {
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    let path = std::env::var_os("PATH")?;
    std::env::split_paths(&path).map(|dir| dir.join("adb")).find(|at| at.is_file())
}

/// One adb call, its output or the last line of its error.
fn run(adb: &PathBuf, args: &[&str]) -> Result<String, String> {
    let output = Command::new(adb).args(args).output().map_err(|error| error.to_string())?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_owned();
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let line = stderr.lines().map(str::trim).find(|line| !line.is_empty()).unwrap_or("adb failed");
        return Err(line.to_owned());
    }
    if let Some(line) = stdout.lines().find(|line| line.starts_with("Failure") || line.contains("error:")) {
        return Err(line.trim().to_owned());
    }
    Ok(stdout)
}

fn app_installed(adb: &PathBuf, serial: &str) -> bool {
    run(adb, &["-s", serial, "shell", "pm", "list", "packages", PACKAGE])
        .is_ok_and(|text| text.lines().any(|line| line.trim() == format!("package:{PACKAGE}")))
}

#[derive(Debug, Default, PartialEq)]
struct Devices {
    attached: Option<(String, Option<String>)>,
    unauthorized: bool,
    offline: bool,
}

/// The first tablet in state `device`, plus whether adb also listed one waiting for permission
/// or offline.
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
                devices.attached.get_or_insert_with(|| (serial.to_owned(), model));
            }
            "unauthorized" => devices.unauthorized = true,
            "offline" => devices.offline = true,
            _ => {}
        }
    }
    devices
}

impl Watcher {
    fn watch(&mut self, quit: &AtomicBool) {
        let mut reported: Option<Tablet> = None;
        loop {
            if quit.load(Ordering::Relaxed) {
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
                    return;
                }
                thread::sleep(Duration::from_millis(100));
            }
        }
    }

    fn forget(&mut self) {
        self.attached = None;
        self.installed = false;
        self.reversed_epoch = u64::MAX;
        *self.target.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
    }

    fn tick(&mut self) -> Tablet {
        let Some(adb) = adb_path() else {
            self.forget();
            return Tablet::NoAdb;
        };
        let Ok(listing) = run(&adb, &["devices", "-l"]) else {
            self.forget();
            return Tablet::NoAdb;
        };

        let devices = parse_devices(&listing);
        let Some((serial, model)) = devices.attached else {
            self.forget();
            return if devices.unauthorized {
                Tablet::Unauthorized
            } else if devices.offline {
                Tablet::Offline
            } else {
                Tablet::NoDevice
            };
        };

        let fresh = self.attached.as_deref() != Some(serial.as_str());
        if fresh {
            self.attached = Some(serial.clone());
            self.installed = false;
            self.reversed_epoch = u64::MAX;
        }
        *self.target.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(Target { adb: adb.clone(), serial: serial.clone() });

        let epoch = self.engine_epoch.load(Ordering::Relaxed);
        if fresh {
            let _ = run(&adb, &["-s", &serial, "reverse", "tcp:7878", "tcp:7878"]);
            self.reversed_epoch = epoch;
            self.installed = app_installed(&adb, &serial);
            if !self.installed
                && let Some(apk) = paths::apk()
            {
                let at = apk.to_string_lossy().into_owned();
                let _ = run(&adb, &["-s", &serial, "install", "-r", &at]);
                self.installed = app_installed(&adb, &serial);
            }
            if !self.client_connected.load(Ordering::Relaxed) {
                let _ = run(&adb, &["-s", &serial, "shell", "am", "start", "-n", ACTIVITY]);
            }
        } else if self.reversed_epoch != epoch {
            let _ = run(&adb, &["-s", &serial, "reverse", "tcp:7878", "tcp:7878"]);
            self.reversed_epoch = epoch;
        }
        if self.recheck.swap(false, Ordering::Relaxed) {
            self.installed = app_installed(&adb, &serial);
        }

        Tablet::Found { model: model.unwrap_or(serial), installed: self.installed }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn adb_devices_l_states_map_to_attached_unauthorized_offline_or_empty() {
        let attached = parse_devices(
            "List of devices attached\nR58M12345\tdevice product:e3q model:TCL_Tab_1A_Plus device:e3q transport_id:1\n",
        );
        assert_eq!(attached.attached, Some(("R58M12345".to_owned(), Some("TCL Tab 1A Plus".to_owned()))));

        let unauthorized = parse_devices("List of devices attached\nR58M12345\tunauthorized\n");
        assert!(unauthorized.attached.is_none() && unauthorized.unauthorized);

        let offline = parse_devices("List of devices attached\nR58M12345\toffline\n");
        assert!(offline.attached.is_none() && offline.offline);

        assert_eq!(parse_devices("List of devices attached\n"), Devices::default());
    }
}
