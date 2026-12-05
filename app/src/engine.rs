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
const RESTART_LIMIT: usize = 5;
const RESTART_WINDOW: Duration = Duration::from_secs(60);
const RESTART_DELAY: Duration = Duration::from_secs(1);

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
        Engine::start_with(post, paths::engine)
    }

    fn start_with(post: Poster, resolve: fn() -> Option<PathBuf>) -> Engine {
        let stdin = Arc::new(Mutex::new(None));
        let epoch = Arc::new(AtomicU64::new(0));
        let pid = Arc::new(AtomicU32::new(0));
        let quitting = Arc::new(AtomicBool::new(false));
        let log = Arc::new(Mutex::new(VecDeque::with_capacity(LOG_LINES)));
        let supervisor = thread::Builder::new()
            .name("engine-supervisor".into())
            .spawn({
                let (stdin, epoch, pid, quitting, log) =
                    (Arc::clone(&stdin), Arc::clone(&epoch), Arc::clone(&pid), Arc::clone(&quitting), Arc::clone(&log));
                move || supervise(post, stdin, epoch, pid, quitting, log, resolve)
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
        }));
    }

    pub fn disconnect(&self) {
        self.send(json!({"cmd": "disconnect"}));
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
            let _ = Command::new("/bin/kill").arg("-9").arg(pid.to_string()).status();
        }
    }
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

fn supervise(
    post: Poster,
    stdin: Arc<Mutex<Option<ChildStdin>>>,
    epoch: Arc<AtomicU64>,
    pid: Arc<AtomicU32>,
    quitting: Arc<AtomicBool>,
    log: Arc<Mutex<VecDeque<String>>>,
    resolve: fn() -> Option<PathBuf>,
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
            sleep_unless_quitting(RESTART_DELAY, &quitting);
            continue;
        };
        reported_missing = false;
        let mut command = Command::new(&path);
        command.arg("--control-stdio").stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child = match command.spawn() {
            Ok(child) => child,
            Err(error) => {
                post.post(Msg::EngineFailed(format!("Could not start {}: {error}", path.display())));
                sleep_unless_quitting(RESTART_DELAY, &quitting);
                continue;
            }
        };
        pid.store(child.id(), Ordering::Relaxed);
        epoch.fetch_add(1, Ordering::Relaxed);
        *stdin.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = child.stdin.take();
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
        if let Some(stderr) = child.stderr.take() {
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
                        if log.len() == LOG_LINES {
                            log.pop_front();
                        }
                        log.push_back(line);
                    }
                })
                .ok();
        }
        post.post(Msg::EngineStarting);
        let code = child.wait().ok().and_then(|status| status.code());
        *stdin.lock().unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        pid.store(0, Ordering::Relaxed);
        if quitting.load(Ordering::Relaxed) {
            return;
        }
        let now = Instant::now();
        restarts.retain(|at| now.duration_since(*at) < RESTART_WINDOW);
        let restarting = restarts.len() < RESTART_LIMIT;
        if restarting {
            restarts.push_back(now);
        }
        let last = log.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).back().cloned();
        post.post(Msg::EngineExited { code, log: last, restarting });
        if !restarting {
            post.post(Msg::Note("The engine stopped too often in a minute; it is not restarted.".into()));
            return;
        }
        sleep_unless_quitting(RESTART_DELAY, &quitting);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rune::Waker;

    fn fake_engine() -> Option<PathBuf> {
        Some(std::env::temp_dir().join("sidetab-engine-test.sh"))
    }

    fn drain_until(mailbox: &crate::mail::Mailbox, seen: &mut Vec<Msg>, mut done: impl FnMut(&[Msg]) -> bool) {
        let deadline = Instant::now() + Duration::from_secs(5);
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
        match parse(r#"{"event":"stats","fps":59.7,"mbps":11.2,"encodeMs":2.1,"rttMs":3.8,"skipped":0}"#) {
            Event::Stats { fps, mbps, rtt_ms, skipped, .. } => assert_eq!((fps, mbps, rtt_ms, skipped), (59.7, 11.2, 3.8, 0)),
            other => panic!("stats: {other:?}"),
        }
        for line in [
            r#"{"event":"ready","port":7878,"service":"Andres's MacBook Pro"}"#,
            r#"{"event":"client","state":"disconnected","reason":"connection closed"}"#,
            r#"{"event":"error","message":"boom"}"#,
        ] {
            assert!(!matches!(parse(line), Event::Unknown), "{line} fell through to Unknown");
        }
    }

    #[test]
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
        let mut engine = Engine::start_with(post, fake_engine);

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
        assert!(sent.contains("\"scale\":1.5"), "configure carries the saved settings: {sent}");
        assert!(sent.contains("\"prefer\":\"sharpness\""), "configure carries the priority: {sent}");
        assert!(sent.contains("\"idleRefresh\":true"), "configure carries the idle refresh: {sent}");

        engine.shutdown();
        assert!(read_log(&log).contains("\"cmd\":\"quit\""), "quit is sent on shutdown");
        let _ = std::fs::remove_file(&script);
        let _ = std::fs::remove_file(&log);
    }
}
