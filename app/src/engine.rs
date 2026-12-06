//! Spawns `sidetab-engine --control-stdio`, parses its events and sends it commands.

use std::collections::VecDeque;
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde::Deserialize;
use serde_json::{Value, json};

use crate::mail::Poster;
use crate::paths;
use crate::settings::Settings;
use crate::state::Msg;

const LOG_LINES: usize = 200;

/// At most `limit` starts inside `window`; past that the supervisor waits the window out.
#[derive(Clone, Copy)]
struct Limits {
    limit: usize,
    window: Duration,
    delay: Duration,
}

const LIMITS: Limits = Limits { limit: 5, window: Duration::from_secs(60), delay: Duration::from_secs(1) };

#[allow(dead_code)]
#[derive(Debug, Deserialize)]
#[serde(tag = "event", rename_all = "lowercase")]
pub enum Event {
    Ready {
        #[serde(default)]
        port: u16,
        #[serde(default)]
        service: String,
    },
    Permissions {
        #[serde(rename = "screenRecording", default)]
        screen_recording: bool,
        #[serde(default)]
        accessibility: bool,
    },
    Client {
        #[serde(default)]
        id: Option<String>,
        #[serde(default)]
        state: String,
        #[serde(default)]
        device: Option<String>,
        #[serde(default)]
        peer: Option<String>,
        #[serde(default)]
        transport: Option<String>,
        #[serde(rename = "widthPx", default)]
        width_px: Option<u32>,
        #[serde(rename = "heightPx", default)]
        height_px: Option<u32>,
        #[serde(rename = "streamWidthPx", default)]
        stream_width_px: Option<u32>,
        #[serde(rename = "streamHeightPx", default)]
        stream_height_px: Option<u32>,
        #[serde(default)]
        fps: Option<u32>,
        #[serde(default)]
        reason: Option<String>,
    },
    #[serde(rename = "identity")]
    Identity {
        #[serde(default)]
        id: String,
        #[serde(default)]
        name: String,
    },
    #[serde(rename = "pairRequest")]
    PairRequest {
        #[serde(default)]
        id: String,
        #[serde(default)]
        name: String,
        #[serde(default)]
        code: String,
        #[serde(default)]
        transport: Option<String>,
    },
    #[serde(rename = "usbPairRequest")]
    UsbPairRequest {
        #[serde(default)]
        id: String,
        #[serde(default)]
        name: String,
    },
    #[serde(rename = "pairDone")]
    PairDone {
        #[serde(default)]
        id: String,
        #[serde(default)]
        name: String,
        #[serde(default)]
        accept: bool,
        #[serde(default)]
        reason: Option<String>,
        #[serde(default)]
        method: Option<String>,
    },
    #[serde(rename = "pairQR")]
    PairQr {
        #[serde(default)]
        uri: Option<String>,
        #[serde(default)]
        addresses: Vec<String>,
        #[serde(default)]
        port: Option<u16>,
        #[serde(rename = "ttlSec", default)]
        ttl_sec: Option<u64>,
        #[serde(default)]
        expired: bool,
        #[serde(default)]
        reason: Option<String>,
        #[serde(default)]
        error: Option<String>,
    },
    #[serde(rename = "outdatedClient")]
    OutdatedClient {
        #[serde(default)]
        name: String,
        #[serde(default)]
        protocol: i64,
    },
    Trusted {
        #[serde(default)]
        clients: Vec<TrustedClient>,
    },
    /// AirDrop discoverable by "Everyone": its AWDL radio stalls Wi-Fi streams.
    #[serde(rename = "airdrop")]
    AirDrop {
        #[serde(default)]
        everyone: bool,
    },
    Driver {
        #[serde(default)]
        installed: bool,
        #[serde(default)]
        url: Option<String>,
    },
    Display {
        #[serde(rename = "displayId", default)]
        display_id: u32,
        #[serde(rename = "widthPt", default)]
        width_pt: f32,
        #[serde(rename = "heightPt", default)]
        height_pt: f32,
        #[serde(default)]
        x: f32,
        #[serde(default)]
        y: f32,
    },
    Stats {
        #[serde(default)]
        fps: f32,
        #[serde(default)]
        mbps: f32,
        #[serde(rename = "encodeMs", default)]
        encode_ms: f32,
        #[serde(rename = "rttMs", default)]
        rtt_ms: f32,
        #[serde(default)]
        skipped: u32,
    },
    Error {
        #[serde(default)]
        message: String,
    },
    #[serde(other)]
    Unknown,
}

/// One entry of `trusted.json`, as the engine reports it.
#[allow(dead_code)]
#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct TrustedClient {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub name: String,
    #[serde(rename = "pairedAt", default)]
    pub paired_at: Option<String>,
    #[serde(rename = "lastSeen", default)]
    pub last_seen: Option<String>,
}

pub struct Engine {
    stdin: Arc<Mutex<Option<ChildStdin>>>,
    /// Bumped on every start; the adb watcher re-runs `reverse` when it changes.
    pub epoch: Arc<AtomicU64>,
    pid: Arc<AtomicU32>,
    quitting: Arc<AtomicBool>,
    supervisor: Option<thread::JoinHandle<()>>,
}

impl Engine {
    pub fn start(post: Poster) -> Engine {
        Engine::start_with(post, paths::engine, paths::data_dir())
    }

    fn start_with(
        post: Poster,
        resolve: impl Fn() -> Option<PathBuf> + Send + 'static,
        data_dir: Option<PathBuf>,
    ) -> Engine {
        Engine::start_with_limits(post, resolve, data_dir, LIMITS)
    }

    fn start_with_limits(
        post: Poster,
        resolve: impl Fn() -> Option<PathBuf> + Send + 'static,
        data_dir: Option<PathBuf>,
        limits: Limits,
    ) -> Engine {
        let stdin = Arc::new(Mutex::new(None));
        let epoch = Arc::new(AtomicU64::new(0));
        let pid = Arc::new(AtomicU32::new(0));
        let quitting = Arc::new(AtomicBool::new(false));
        let log = Arc::new(Mutex::new(Log::default()));
        let supervisor = thread::Builder::new()
            .name("engine-supervisor".into())
            .spawn({
                let (stdin, epoch, pid, quitting, log) =
                    (Arc::clone(&stdin), Arc::clone(&epoch), Arc::clone(&pid), Arc::clone(&quitting), Arc::clone(&log));
                move || supervise(post, stdin, epoch, pid, quitting, log, resolve, data_dir, limits)
            })
            .ok();
        Engine { stdin, epoch, pid, quitting, supervisor }
    }

    pub fn send(&self, message: Value) {
        let mut guard = self.stdin.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        let Some(stdin) = guard.as_mut() else { return };
        let mut line = message.to_string();
        line.push('\n');
        let _ = stdin.write_all(line.as_bytes());
        let _ = stdin.flush();
    }

    pub fn configure(&self, settings: &Settings) {
        self.send(json!({
            "cmd": "configure",
            "scale": settings.scale,
            "fps": settings.fps,
            "bitrateMbps": settings.bitrate_mbps,
            "position": settings.position.protocol(),
            "prefer": settings.prefer.protocol(),
            "idleRefresh": settings.idle_refresh,
            "lossless": settings.idle_refresh,
            "dynamicResolution": settings.dynamic_resolution,
            "regions": settings.regions,
            "frontBuffer": settings.front_buffer,
            "highRefresh": settings.high_refresh,
        }));
    }

    pub fn disconnect(&self) {
        self.send(json!({"cmd": "disconnect"}));
    }

    /// The user's or the tablet's answer to the open pairing request.
    pub fn pair(&self, id: &str, accept: bool) {
        self.send(json!({"cmd": "pair", "id": id, "accept": accept}));
    }

    /// Makes a fresh single-use QR token; the engine answers with a `pairQR` event.
    pub fn pair_qr(&self) {
        self.send(json!({"cmd": "pairQR"}));
    }

    /// Invalidates the QR token; the engine sends no event.
    pub fn cancel_pair_qr(&self) {
        self.send(json!({"cmd": "cancelPairQR"}));
    }

    /// Removes a tablet from `trusted.json`; the engine says BYE to it if it is connected.
    pub fn forget(&self, id: &str) {
        self.send(json!({"cmd": "forget", "id": id}));
    }

    /// The computer's display name in HOST_HELLO and Bonjour.
    pub fn rename(&self, name: &str) {
        self.send(json!({"cmd": "rename", "name": name}));
    }

    /// Writes a marker line to the engine's flight recorder.
    pub fn mark(&self, text: &str) {
        self.send(json!({"cmd": "mark", "text": text}));
    }

    /// Sends `quit`, closes stdin for a clean EOF, and kills the process after two seconds.
    pub fn shutdown(&mut self) {
        self.quitting.store(true, Ordering::SeqCst);
        self.send(json!({"cmd": "quit"}));
        self.stdin.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).take();
        let Some(handle) = self.supervisor.take() else { return };
        let deadline = Instant::now() + Duration::from_secs(2);
        while !handle.is_finished() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(10));
        }
        if handle.is_finished() {
            let _ = handle.join();
            return;
        }
        let pid = self.pid.load(Ordering::Relaxed);
        if pid != 0 {
            force_kill(pid);
        }
    }
}

fn force_kill(pid: u32) {
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        let _ = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/F"])
            .creation_flags(0x0800_0000)
            .status();
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = Command::new("/bin/kill").arg("-9").arg(pid.to_string()).status();
    }
}

/// The last lines of stderr for one engine run. A new run starts with an empty ring so the exit
/// reason always comes from the run that just ended.
#[derive(Default)]
struct Log {
    run: u64,
    lines: VecDeque<String>,
}

fn sleep_unless_quitting(duration: Duration, quitting: &AtomicBool) {
    let deadline = Instant::now() + duration;
    while Instant::now() < deadline {
        if quitting.load(Ordering::Relaxed) {
            return;
        }
        thread::sleep(Duration::from_millis(50));
    }
}

#[allow(clippy::too_many_arguments)]
fn supervise(
    post: Poster,
    stdin: Arc<Mutex<Option<ChildStdin>>>,
    epoch: Arc<AtomicU64>,
    pid: Arc<AtomicU32>,
    quitting: Arc<AtomicBool>,
    log: Arc<Mutex<Log>>,
    resolve: impl Fn() -> Option<PathBuf>,
    data_dir: Option<PathBuf>,
    limits: Limits,
) {
    let mut restarts: VecDeque<Instant> = VecDeque::new();
    let mut reported_missing = false;
    loop {
        if quitting.load(Ordering::Relaxed) {
            return;
        }
        let Some(path) = resolve() else {
            if !reported_missing {
                post.post(Msg::EngineMissing);
                reported_missing = true;
            }
            sleep_unless_quitting(limits.delay, &quitting);
            continue;
        };
        reported_missing = false;
        let run = {
            let mut log = log.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
            log.run += 1;
            log.lines.clear();
            log.run
        };
        let mut command = Command::new(&path);
        command.arg("--control-stdio");
        if let Some(dir) = &data_dir {
            command.arg("--data-dir").arg(dir);
        }
        command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        // The engine is a console program on Windows; it must not flash a terminal.
        #[cfg(target_os = "windows")]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x0800_0000);
        }
        let mut child = match command.spawn() {
            Ok(child) => child,
            Err(error) => {
                let reason = format!("Could not start {}: {error}", path.display());
                match rate_limit(&mut restarts, limits) {
                    None => {
                        post.post(Msg::EngineFailed(reason));
                        sleep_unless_quitting(limits.delay, &quitting);
                    }
                    Some(remaining) => {
                        cool_down(&post, Some(reason), remaining, &quitting);
                        restarts.clear();
                    }
                }
                continue;
            }
        };
        pid.store(child.id(), Ordering::Relaxed);
        epoch.fetch_add(1, Ordering::Relaxed);
        *stdin.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = child.stdin.take();
        post.post(Msg::EngineStarting);
        if let Some(stdout) = child.stdout.take() {
            let post = post.clone();
            thread::Builder::new()
                .name("engine-stdout".into())
                .spawn(move || {
                    for line in BufReader::new(stdout).lines() {
                        let Ok(line) = line else { break };
                        let line = line.trim();
                        if line.is_empty() {
                            continue;
                        }
                        if let Ok(event) = serde_json::from_str::<Event>(line) {
                            post.post(Msg::Event(event));
                        }
                    }
                })
                .ok();
        }
        let stderr_reader = child.stderr.take().and_then(|stderr| {
            let log = Arc::clone(&log);
            thread::Builder::new()
                .name("engine-stderr".into())
                .spawn(move || {
                    for line in BufReader::new(stderr).lines() {
                        let Ok(line) = line else { break };
                        if line.trim().is_empty() {
                            continue;
                        }
                        let mut log = log.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
                        if log.run != run {
                            break;
                        }
                        if log.lines.len() == LOG_LINES {
                            log.lines.pop_front();
                        }
                        log.lines.push_back(line);
                    }
                })
                .ok()
        });
        let code = child.wait().ok().and_then(|status| status.code());
        *stdin.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        pid.store(0, Ordering::Relaxed);
        if quitting.load(Ordering::Relaxed) {
            return;
        }
        // The reader drains the pipe just after the child is reaped; give it a moment so the
        // exit reason comes from this run and not from a half-read ring.
        if let Some(reader) = stderr_reader {
            let deadline = Instant::now() + Duration::from_millis(200);
            while !reader.is_finished() && Instant::now() < deadline {
                thread::sleep(Duration::from_millis(2));
            }
            if reader.is_finished() {
                let _ = reader.join();
            }
        }
        let last = log.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).lines.back().cloned();
        post.post(Msg::EngineExited { code, log: last.clone() });

        match rate_limit(&mut restarts, limits) {
            None => sleep_unless_quitting(limits.delay, &quitting),
            Some(remaining) => {
                cool_down(&post, last, remaining, &quitting);
                restarts.clear();
            }
        }
    }
}

/// Records one start. `None` means it may start again after the delay; `Some(remaining)` means
/// the window is full and supervision must wait that long before another attempt.
fn rate_limit(restarts: &mut VecDeque<Instant>, limits: Limits) -> Option<Duration> {
    let now = Instant::now();
    restarts.retain(|at| now.duration_since(*at) < limits.window);
    if restarts.len() < limits.limit {
        restarts.push_back(now);
        return None;
    }
    let oldest = *restarts.front().unwrap_or(&now);
    Some(limits.window.saturating_sub(now.duration_since(oldest)))
}

/// Posts a one-second countdown until the rate window clears.
fn cool_down(post: &Poster, reason: Option<String>, mut remaining: Duration, quitting: &AtomicBool) {
    while !remaining.is_zero() {
        if quitting.load(Ordering::Relaxed) {
            return;
        }
        post.post(Msg::EngineCooling { retry_in: remaining.as_secs().max(1), reason: reason.clone() });
        let step = remaining.min(Duration::from_secs(1));
        sleep_unless_quitting(step, quitting);
        remaining = remaining.saturating_sub(step);
    }
}

#[cfg(test)]
mod tests {
    // The process tests drive /bin/sh fakes; on Windows only the pure tests run.
    #![cfg_attr(not(unix), allow(dead_code, unused_imports))]

    use super::*;
    use rune::Waker;
    use std::path::Path;

    fn fake_engine() -> Option<PathBuf> {
        Some(std::env::temp_dir().join("sidetab-engine-test.sh"))
    }

    fn unique(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("sidetab-engine-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("temp dir");
        dir
    }

    fn script(dir: &Path, body: &str) -> PathBuf {
        let at = dir.join("engine.sh");
        std::fs::write(&at, format!("#!/bin/sh\n{body}")).expect("write the fake engine");
        let status = Command::new("chmod").arg("+x").arg(&at).status().expect("chmod");
        assert!(status.success());
        at
    }

    fn drain_until(mailbox: &crate::mail::Mailbox, seen: &mut Vec<Msg>, mut done: impl FnMut(&[Msg]) -> bool) {
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            seen.extend(mailbox.drain());
            if done(seen) {
                return;
            }
            assert!(Instant::now() < deadline, "the fake engine never reported what the test waited for");
            thread::sleep(Duration::from_millis(20));
        }
    }

    fn read_log(at: &PathBuf) -> String {
        std::fs::read_to_string(at).unwrap_or_default()
    }

    #[test]
    fn every_event_in_the_control_protocol_parses_with_its_fields() {
        fn parse(line: &str) -> Event {
            serde_json::from_str(line).unwrap_or_else(|error| panic!("{line}: {error}"))
        }

        match parse(r#"{"event":"permissions","screenRecording":true,"accessibility":false}"#) {
            Event::Permissions { screen_recording, accessibility } => {
                assert!(screen_recording, "screenRecording is the screen recording permission");
                assert!(!accessibility);
            }
            other => panic!("permissions: {other:?}"),
        }
        match parse(r#"{"event":"client","state":"connected","device":"TCL TAB A1 Plus","peer":"127.0.0.1:53211","transport":"usb","widthPx":2400,"heightPx":1600,"streamWidthPx":1920,"streamHeightPx":1280,"fps":60}"#) {
            Event::Client { state, device, transport, width_px, height_px, stream_width_px, stream_height_px, fps, .. } => {
                assert_eq!(state, "connected");
                assert_eq!(device.as_deref(), Some("TCL TAB A1 Plus"));
                assert_eq!(transport.as_deref(), Some("usb"));
                assert_eq!((width_px, height_px), (Some(2400), Some(1600)));
                assert_eq!((stream_width_px, stream_height_px, fps), (Some(1920), Some(1280), Some(60)));
            }
            other => panic!("client: {other:?}"),
        }
        match parse(r#"{"event":"client","state":"connected","device":"Old Tablet","widthPx":1920,"heightPx":1200}"#) {
            Event::Client { stream_width_px, stream_height_px, fps, .. } => {
                assert_eq!((stream_width_px, stream_height_px, fps), (None, None, None), "older engines omit the stream mode");
            }
            other => panic!("client: {other:?}"),
        }
        match parse(r#"{"event":"display","displayId":4,"widthPt":1280,"heightPt":800,"x":-1280,"y":0}"#) {
            Event::Display { display_id, width_pt, height_pt, x, y } => {
                assert_eq!((display_id, width_pt, height_pt, x, y), (4, 1280.0, 800.0, -1280.0, 0.0));
            }
            other => panic!("display: {other:?}"),
        }
        match parse(r#"{"event":"identity","id":"ab12","name":"Ada's MacBook Pro"}"#) {
            Event::Identity { id, name } => assert_eq!((id.as_str(), name.as_str()), ("ab12", "Ada's MacBook Pro")),
            other => panic!("identity: {other:?}"),
        }
        match parse(r#"{"event":"pairRequest","id":"ab12","name":"TCL TAB A1 Plus","code":"042 917","transport":"wifi"}"#) {
            Event::PairRequest { id, name, code, transport } => {
                assert_eq!((id.as_str(), name.as_str()), ("ab12", "TCL TAB A1 Plus"));
                assert_eq!(code, "042 917");
                assert_eq!(transport.as_deref(), Some("wifi"));
            }
            other => panic!("pairRequest: {other:?}"),
        }
        match parse(r#"{"event":"pairRequest","id":"ab12","name":"TCL TAB A1 Plus","code":"042 917","transport":"usb","auto":true}"#) {
            Event::PairRequest { transport, .. } => {
                assert_eq!(transport.as_deref(), Some("usb"), "an older engine's auto field is ignored");
            }
            other => panic!("pairRequest: {other:?}"),
        }
        match parse(r#"{"event":"usbPairRequest","id":"ab12","name":"TCL TAB A1 Plus"}"#) {
            Event::UsbPairRequest { id, name } => assert_eq!((id.as_str(), name.as_str()), ("ab12", "TCL TAB A1 Plus")),
            other => panic!("usbPairRequest: {other:?}"),
        }
        match parse(r#"{"event":"pairDone","id":"ab12","name":"TCL TAB A1 Plus","accept":true,"reason":"accepted","method":"usb"}"#) {
            Event::PairDone { id, name, accept, reason, method } => {
                assert_eq!((id.as_str(), name.as_str(), accept), ("ab12", "TCL TAB A1 Plus", true));
                assert_eq!(reason.as_deref(), Some("accepted"));
                assert_eq!(method.as_deref(), Some("usb"));
            }
            other => panic!("pairDone: {other:?}"),
        }
        match parse(r#"{"event":"pairDone","id":"ab12","name":"TCL TAB A1 Plus","accept":false,"reason":"timed out"}"#) {
            Event::PairDone { method, .. } => assert_eq!(method, None, "an older engine omits method"),
            other => panic!("pairDone: {other:?}"),
        }
        match parse(r#"{"event":"pairQR","uri":"sidetab://pair?v=1&id=ab12&a=192.168.1.42&p=7878&t=AAECAwQFBgcICQoLDA0ODw","addresses":["192.168.1.42"],"port":7878,"ttlSec":120}"#) {
            Event::PairQr { uri, addresses, port, ttl_sec, expired, reason, error } => {
                assert_eq!(uri.as_deref(), Some("sidetab://pair?v=1&id=ab12&a=192.168.1.42&p=7878&t=AAECAwQFBgcICQoLDA0ODw"));
                assert_eq!(addresses, vec!["192.168.1.42".to_owned()]);
                assert_eq!((port, ttl_sec, expired), (Some(7878), Some(120), false));
                assert_eq!((reason, error), (None, None));
            }
            other => panic!("pairQR: {other:?}"),
        }
        match parse(r#"{"event":"pairQR","error":"No local network address found. Connect to Wi-Fi or Ethernet and try again."}"#) {
            Event::PairQr { error, uri, expired, .. } => {
                assert_eq!(error.as_deref(), Some("No local network address found. Connect to Wi-Fi or Ethernet and try again."));
                assert_eq!((uri, expired), (None, false));
            }
            other => panic!("pairQR: {other:?}"),
        }
        match parse(r#"{"event":"pairQR","expired":true,"reason":"too many failed attempts"}"#) {
            Event::PairQr { expired, reason, uri, .. } => {
                assert!(expired);
                assert_eq!(reason.as_deref(), Some("too many failed attempts"));
                assert!(uri.is_none());
            }
            other => panic!("pairQR: {other:?}"),
        }
        match parse(r#"{"event":"outdatedClient","name":"Old Tablet","protocol":2}"#) {
            Event::OutdatedClient { name, protocol } => assert_eq!((name.as_str(), protocol), ("Old Tablet", 2)),
            other => panic!("outdatedClient: {other:?}"),
        }
        match parse(r#"{"event":"trusted","clients":[{"id":"ab12","name":"TCL TAB A1 Plus","pairedAt":"2026-12-05T18:00:00Z","lastSeen":"2026-12-05T18:20:00Z"}]}"#) {
            Event::Trusted { clients } => {
                assert_eq!(clients.len(), 1);
                assert_eq!(clients[0].id, "ab12");
                assert_eq!(clients[0].name, "TCL TAB A1 Plus");
                assert_eq!(clients[0].last_seen.as_deref(), Some("2026-12-05T18:20:00Z"));
            }
            other => panic!("trusted: {other:?}"),
        }
        match parse(r#"{"event":"driver","installed":false,"url":"https://example.com/driver"}"#) {
            Event::Driver { installed, url } => {
                assert!(!installed);
                assert_eq!(url.as_deref(), Some("https://example.com/driver"));
            }
            other => panic!("driver: {other:?}"),
        }
        match parse(r#"{"event":"airdrop","everyone":true}"#) {
            Event::AirDrop { everyone } => assert!(everyone),
            other => panic!("airdrop: {other:?}"),
        }
        match parse(r#"{"event":"client","id":"ab12","state":"standby","device":"TCL TAB A1 Plus"}"#) {
            Event::Client { id, state, .. } => {
                assert_eq!(id.as_deref(), Some("ab12"));
                assert_eq!(state, "standby");
            }
            other => panic!("standby client: {other:?}"),
        }
        match parse(r#"{"event":"stats","fps":59.7,"mbps":11.2,"encodeMs":2.1,"rttMs":3.8,"skipped":0}"#) {
            Event::Stats { fps, mbps, rtt_ms, skipped, .. } => assert_eq!((fps, mbps, rtt_ms, skipped), (59.7, 11.2, 3.8, 0)),
            other => panic!("stats: {other:?}"),
        }
        for line in [
            r#"{"event":"ready","port":7878,"service":"Ada's MacBook Pro"}"#,
            r#"{"event":"client","state":"disconnected","reason":"connection closed"}"#,
            r#"{"event":"error","message":"boom"}"#,
        ] {
            assert!(!matches!(parse(line), Event::Unknown), "{line} fell through to Unknown");
        }
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn a_fake_engine_reports_events_and_receives_configure_and_quit() {
        let script = fake_engine().expect("temp dir");
        let log = std::env::temp_dir().join("sidetab-engine-test.log");
        let _ = std::fs::remove_file(&log);
        std::fs::write(
            &script,
            format!(
                "#!/bin/sh\n\
                 printf '%s\\n' '{{\"event\":\"ready\",\"port\":7878,\"service\":\"Test Mac\"}}'\n\
                 printf '%s\\n' '{{\"event\":\"client\",\"state\":\"connected\",\"device\":\"Test Tab\",\"transport\":\"usb\",\"widthPx\":1920,\"heightPx\":1200,\"streamWidthPx\":1920,\"streamHeightPx\":1200,\"fps\":60}}'\n\
                 printf '%s\\n' '{{\"event\":\"stats\",\"fps\":59.7,\"mbps\":11.2,\"rttMs\":3.8,\"skipped\":0}}'\n\
                 cat > '{}'\n",
                log.display()
            ),
        )
        .expect("write the fake engine");
        let chmod = Command::new("chmod").arg("+x").arg(&script).status().expect("chmod");
        assert!(chmod.success());

        let waker: Waker = std::sync::Arc::new(|| {});
        let (mailbox, post) = crate::mail::Mailbox::open(waker);
        let mut engine = Engine::start_with(post, fake_engine, None);

        let mut seen = Vec::new();
        drain_until(&mailbox, &mut seen, |seen| {
            let ready = seen.iter().any(|m| matches!(m, Msg::Event(Event::Ready { port: 7878, .. })));
            let stats = seen.iter().any(|m| matches!(m, Msg::Event(Event::Stats { skipped: 0, .. })));
            ready && stats
        });

        engine.configure(&Settings::default());
        let deadline = Instant::now() + Duration::from_secs(5);
        while !read_log(&log).contains("\"cmd\":\"configure\"") {
            assert!(Instant::now() < deadline, "configure never reached the engine's stdin");
            thread::sleep(Duration::from_millis(20));
        }
        let sent = read_log(&log);
        assert!(sent.contains("\"scale\":2.0"), "configure carries the saved settings: {sent}");
        assert!(sent.contains("\"prefer\":\"sharpness\""), "configure carries the priority: {sent}");
        assert!(sent.contains("\"idleRefresh\":true"), "configure carries the idle refresh: {sent}");
        assert!(sent.contains("\"lossless\":true"), "the same switch turns on lossless stills: {sent}");
        assert!(sent.contains("\"dynamicResolution\":true"), "configure carries the motion resolution: {sent}");
        assert!(sent.contains("\"regions\":true"), "configure carries the exact UI updates switch: {sent}");
        assert!(sent.contains("\"frontBuffer\":false"), "configure carries the low-latency present switch: {sent}");
        assert!(sent.contains("\"highRefresh\":false"), "configure carries the 120 Hz switch: {sent}");

        engine.shutdown();
        assert!(read_log(&log).contains("\"cmd\":\"quit\""), "quit is sent on shutdown");
        let _ = std::fs::remove_file(&script);
        let _ = std::fs::remove_file(&log);
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn the_engine_starts_with_a_data_dir_and_receives_the_pairing_commands() {
        let dir = unique("protocol-v2");
        let args = dir.join("args.log");
        let stdin = dir.join("stdin.log");
        let body = format!(
            "printf '%s\\n' \"$@\" > '{}'\n\
             printf '%s\\n' '{{\"event\":\"ready\",\"port\":7878,\"service\":\"Test Mac\"}}'\n\
             cat > '{}'\n",
            args.display(),
            stdin.display(),
        );
        let path = script(&dir, &body);
        let waker: Waker = std::sync::Arc::new(|| {});
        let (mailbox, post) = crate::mail::Mailbox::open(waker);
        let data = dir.join("data");
        let mut engine = Engine::start_with(post, move || Some(path.clone()), Some(data.clone()));

        let mut seen = Vec::new();
        drain_until(&mailbox, &mut seen, |seen| seen.iter().any(|m| matches!(m, Msg::Event(Event::Ready { .. }))));
        let launch: Vec<String> = read_log(&args).lines().map(str::to_owned).collect();
        assert_eq!(launch.first().map(String::as_str), Some("--control-stdio"));
        let flag = launch.iter().position(|arg| arg == "--data-dir").expect("--data-dir is passed");
        assert_eq!(launch.get(flag + 1).map(String::as_str), data.to_str(), "the app's data dir");
        assert_eq!(launch.len(), 3, "nothing else rides along: {launch:?}");

        engine.pair("ab12", true);
        engine.pair("cd34", false);
        engine.forget("ab12");
        engine.rename("Ada's MacBook Pro");
        engine.pair_qr();
        engine.cancel_pair_qr();
        let deadline = Instant::now() + Duration::from_secs(5);
        while !read_log(&stdin).contains("\"cmd\":\"cancelPairQR\"") {
            assert!(Instant::now() < deadline, "the commands never reached the engine's stdin");
            thread::sleep(Duration::from_millis(20));
        }
        let sent: Vec<Value> = read_log(&stdin)
            .lines()
            .map(|line| serde_json::from_str(line).expect("one JSON command per line"))
            .collect();
        assert!(sent.contains(&json!({"cmd": "pair", "id": "ab12", "accept": true})));
        assert!(sent.contains(&json!({"cmd": "pair", "id": "cd34", "accept": false})));
        assert!(sent.contains(&json!({"cmd": "forget", "id": "ab12"})));
        assert!(sent.contains(&json!({"cmd": "rename", "name": "Ada's MacBook Pro"})));
        assert!(sent.contains(&json!({"cmd": "pairQR"})));
        assert!(sent.contains(&json!({"cmd": "cancelPairQR"})));

        engine.shutdown();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn a_crash_loop_cools_down_for_the_window_then_resumes() {
        let dir = unique("cooling");
        let path = script(&dir, "exit 1\n");
        let limits = Limits { limit: 2, window: Duration::from_millis(500), delay: Duration::from_millis(20) };
        let waker: Waker = std::sync::Arc::new(|| {});
        let (mailbox, post) = crate::mail::Mailbox::open(waker);
        let mut engine = Engine::start_with_limits(post, move || Some(path.clone()), None, limits);

        let mut seen = Vec::new();
        drain_until(&mailbox, &mut seen, |seen| seen.iter().any(|m| matches!(m, Msg::EngineCooling { .. })));
        let cooling_index = seen.iter().position(|m| matches!(m, Msg::EngineCooling { .. })).expect("cooling");
        let cooling = match &seen[cooling_index] {
            Msg::EngineCooling { retry_in, .. } => *retry_in,
            _ => unreachable!(),
        };
        assert!(cooling >= 1, "the notice counts the seconds");

        drain_until(&mailbox, &mut seen, |seen| {
            seen.iter().skip(cooling_index + 1).any(|m| matches!(m, Msg::EngineStarting))
        });
        engine.shutdown();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    #[cfg(unix)] // drives a /bin/sh fake
    fn the_exit_reason_comes_from_the_run_that_just_ended() {
        let dir = unique("stderr");
        let counter = dir.join("runs");
        let body = format!(
            "runs=0\n[ -f '{}' ] && runs=$(cat '{}')\nruns=$((runs+1))\nprintf '%s' \"$runs\" > '{}'\n\
             if [ \"$runs\" = \"1\" ]; then echo 'first run failed' >&2; fi\nexit 1\n",
            counter.display(),
            counter.display(),
            counter.display(),
        );
        let path = script(&dir, &body);
        let waker: Waker = std::sync::Arc::new(|| {});
        let (mailbox, post) = crate::mail::Mailbox::open(waker);
        let mut engine = Engine::start_with(post, move || Some(path.clone()), None);

        let mut seen = Vec::new();
        drain_until(&mailbox, &mut seen, |seen| {
            seen.iter().filter(|m| matches!(m, Msg::EngineExited { .. })).count() >= 2
        });
        let reasons: Vec<Option<String>> = seen
            .iter()
            .filter_map(|m| match m {
                Msg::EngineExited { log, .. } => Some(log.clone()),
                _ => None,
            })
            .collect();
        assert_eq!(reasons[0].as_deref(), Some("first run failed"));
        assert_eq!(reasons[1], None, "the second run wrote nothing, so no line from the first run remains");
        engine.shutdown();
        let _ = std::fs::remove_dir_all(&dir);
    }
}
