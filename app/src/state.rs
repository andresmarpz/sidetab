//! App state and the messages background threads hand to the UI.

use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use rune::Waker;

use crate::adb::Adb;
use crate::engine::{Engine, Event};
use crate::mail::Mailbox;
use crate::settings::{BITRATES, FRAME_RATES, Position, Prefer, SCALES, Saver, Settings};

/// How long a connected client may stay silent before the app says the engine is not answering.
const STATS_SILENCE: Duration = Duration::from_secs(5);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Transport {
    Usb,
    Wifi,
}

impl Transport {
    fn parse(raw: &str) -> Transport {
        if raw == "wifi" { Transport::Wifi } else { Transport::Usb }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Client {
    pub device: String,
    pub transport: Transport,
    /// The tablet's full screen size.
    pub width_px: u32,
    pub height_px: u32,
    /// The mode the engine actually streams, which can be smaller than the screen.
    pub stream_width_px: u32,
    pub stream_height_px: u32,
    pub fps: u32,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Display {
    pub width_pt: f32,
    pub height_pt: f32,
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Stats {
    pub fps: f32,
    pub mbps: f32,
    pub rtt_ms: f32,
    pub skipped: u32,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Permissions {
    pub screen_recording: bool,
    pub accessibility: bool,
}

impl Permissions {
    pub fn missing(self) -> bool {
        !self.screen_recording || !self.accessibility
    }
}

#[derive(Clone, Debug, PartialEq)]
pub enum Tablet {
    /// The adb watcher has not reported yet.
    Unknown,
    NoAdb,
    NoDevice,
    Unauthorized,
    Offline,
    Found { model: String, installed: bool, installing: bool },
}

#[derive(Clone, Debug, PartialEq)]
pub enum EngineState {
    Starting,
    Ready,
    Missing,
    /// The engine exited too often in a row; supervision waits out the rate window.
    Cooling { retry_in: u64, reason: Option<String> },
    Failed(String),
}

impl EngineState {
    fn running(&self) -> bool {
        matches!(self, EngineState::Starting | EngineState::Ready)
    }
}

pub enum Msg {
    Event(Event),
    EngineStarting,
    EngineMissing,
    EngineFailed(String),
    EngineExited { code: Option<i32>, log: Option<String> },
    EngineCooling { retry_in: u64, reason: Option<String> },
    Tablet(Tablet),
    /// A problem with the USB forwarding, or `None` when it recovers.
    UsbNotice(Option<String>),
    Note(String),
}

pub struct Backend {
    mailbox: Mailbox,
    pub engine: Engine,
    pub adb: Adb,
    saver: Saver,
    client_connected: Arc<AtomicBool>,
}

impl Backend {
    fn start(waker: Waker) -> Backend {
        let (mailbox, post) = Mailbox::open(waker);
        let client_connected = Arc::new(AtomicBool::new(false));
        let engine = Engine::start(post.clone());
        let adb = Adb::start(post.clone(), Arc::clone(&engine.epoch), Arc::clone(&client_connected));
        Backend { mailbox, engine, adb, saver: Saver::new(), client_connected }
    }
}

/// Opens one of the System Settings privacy panes by URL.
pub fn open_privacy_pane(pane: &str) {
    let _ = std::process::Command::new("open").arg(pane).spawn();
}

pub struct State {
    pub settings: Settings,
    pub engine: EngineState,
    pub client: Option<Client>,
    pub display: Option<Display>,
    pub stats: Option<Stats>,
    pub permissions: Option<Permissions>,
    pub tablet: Tablet,
    pub last_error: Option<String>,
    pub apk: Option<PathBuf>,
    /// A problem with the USB forwarding, shown in the status card and cleared on recovery.
    pub usb_notice: Option<String>,
    /// A client is connected but its stats stopped arriving.
    pub no_engine_response: bool,
    backend: Option<Backend>,
    configure_pending: bool,
    last_stats_at: Option<Instant>,
    last_apk_check: Option<Instant>,
}

impl State {
    /// Startup state: saved settings, no engine yet, and in a headless render the connected
    /// look so the layout can be checked without a tablet.
    pub fn new() -> State {
        let settings = if rune::is_headless() { Settings::default() } else { Settings::load() };
        let mut state = State {
            settings,
            engine: EngineState::Starting,
            client: None,
            display: None,
            stats: None,
            permissions: None,
            tablet: Tablet::Unknown,
            last_error: None,
            apk: crate::paths::apk(),
            usb_notice: None,
            no_engine_response: false,
            backend: None,
            configure_pending: false,
            last_stats_at: None,
            last_apk_check: None,
        };
        if rune::is_headless() {
            state.pretend_connected();
        }
        state
    }

    pub fn setup(&mut self, waker: Waker) {
        if rune::is_headless() {
            return;
        }
        let backend = Backend::start(waker);
        self.apk = crate::paths::apk();
        self.backend = Some(backend);
    }

    /// Their absence is what the footer reports, so the fake connected look has none.
    fn pretend_connected(&mut self) {
        self.engine = EngineState::Ready;
        self.client = Some(Client {
            device: "TCL TAB A1 Plus".into(),
            transport: Transport::Usb,
            width_px: 2400,
            height_px: 1600,
            stream_width_px: 2400,
            stream_height_px: 1600,
            fps: 60,
        });
        self.display = Some(Display { width_pt: 1600.0, height_pt: 1067.0 });
        self.stats = Some(Stats { fps: 59.7, mbps: 11.2, rtt_ms: 3.8, skipped: 0 });
        self.permissions = Some(Permissions { screen_recording: true, accessibility: true });
        self.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: true, installing: false };
        self.apk = Some(PathBuf::from("dist/sidetab.apk"));
        self.last_stats_at = Some(Instant::now());
    }

    /// Headless scene: a connected client whose stats stopped arriving.
    pub fn pretend_engine_silent(&mut self) {
        self.last_stats_at = Some(Instant::now() - STATS_SILENCE - Duration::from_millis(10));
        self.no_engine_response = true;
    }

    /// Drains background messages; true when anything visible changed.
    pub fn poll(&mut self) -> bool {
        let mut changed = false;
        if self.backend.is_some() {
            let messages = self.backend.as_ref().map(|backend| backend.mailbox.drain()).unwrap_or_default();
            for message in messages {
                changed |= self.apply(message);
            }
            self.sync_connected();
            if self.configure_pending {
                self.configure_pending = false;
                self.configure();
            }
        }
        if self.apk.is_none()
            && matches!(self.tablet, Tablet::Found { installed: false, .. })
            && self.last_apk_check.is_none_or(|at| at.elapsed() >= Duration::from_secs(2))
        {
            self.last_apk_check = Some(Instant::now());
            self.apk = crate::paths::apk();
            changed |= self.apk.is_some();
        }
        changed | self.update_liveness()
    }

    /// Time until the silence notice is due. `Tx::wake_after` with it keeps the window polling
    /// while stats flow, because a rested window stops asking on its own.
    pub fn liveness_wake(&self) -> Option<Duration> {
        if self.client.is_none() || self.no_engine_response {
            return None;
        }
        let elapsed = self.last_stats_at?.elapsed();
        Some(STATS_SILENCE.saturating_sub(elapsed))
    }

    /// A connected client that sends no `stats` for a while is reported, but kept.
    fn update_liveness(&mut self) -> bool {
        let silent = self.client.is_some() && self.last_stats_at.is_some_and(|at| at.elapsed() >= STATS_SILENCE);
        if silent == self.no_engine_response {
            return false;
        }
        self.no_engine_response = silent;
        true
    }

    fn apply(&mut self, message: Msg) -> bool {
        match message {
            Msg::EngineStarting => {
                self.engine = EngineState::Starting;
                self.clear_client();
                true
            }
            Msg::EngineMissing => {
                self.engine = EngineState::Missing;
                true
            }
            Msg::EngineFailed(reason) => {
                self.engine = EngineState::Failed(reason);
                true
            }
            Msg::EngineCooling { retry_in, reason } => {
                self.clear_client();
                self.last_error = None;
                self.engine = EngineState::Cooling { retry_in, reason };
                true
            }
            Msg::EngineExited { code, log } => {
                self.clear_client();
                // Supervision retries, so this is not a failure state; keep the reason in the
                // footer until the engine is ready again.
                let mut reason = match code {
                    Some(code) => format!("Engine stopped (exit {code})"),
                    None => "Engine stopped".to_owned(),
                };
                if let Some(line) = log {
                    reason.push_str(": ");
                    reason.push_str(&line);
                }
                self.last_error = Some(reason);
                self.engine = EngineState::Starting;
                true
            }
            Msg::Note(note) => {
                self.last_error = Some(note);
                true
            }
            Msg::Tablet(tablet) => {
                let changed = self.tablet != tablet;
                if changed
                    && matches!(tablet, Tablet::Found { installed: true, .. })
                    && self.last_error.as_deref().is_some_and(|error| error.starts_with("Could not install the tablet app"))
                {
                    self.last_error = None;
                }
                self.tablet = tablet;
                changed
            }
            Msg::UsbNotice(notice) => {
                let changed = self.usb_notice != notice;
                self.usb_notice = notice;
                changed
            }
            Msg::Event(event) => {
                self.apply_event(event);
                return true;
            }
        }
    }

    fn clear_client(&mut self) {
        self.client = None;
        self.display = None;
        self.stats = None;
        self.last_stats_at = None;
        self.no_engine_response = false;
    }

    fn apply_event(&mut self, event: Event) {
        match event {
            Event::Ready { .. } => {
                self.engine = EngineState::Ready;
                self.last_error = None;
                self.configure_pending = true;
            }
            Event::Permissions { screen_recording, accessibility } => {
                self.permissions = Some(Permissions { screen_recording, accessibility });
            }
            Event::Client { state, device, transport, width_px, height_px, stream_width_px, stream_height_px, fps, reason, .. } => {
                if state == "connected" {
                    let width_px = width_px.unwrap_or(0);
                    let height_px = height_px.unwrap_or(0);
                    self.client = Some(Client {
                        device: device.unwrap_or_else(|| "Tablet".into()),
                        transport: Transport::parse(transport.as_deref().unwrap_or("usb")),
                        width_px,
                        height_px,
                        stream_width_px: stream_width_px.unwrap_or(width_px),
                        stream_height_px: stream_height_px.unwrap_or(height_px),
                        fps: fps.unwrap_or(0),
                    });
                    self.stats = None;
                    self.last_error = None;
                    self.last_stats_at = Some(Instant::now());
                    self.no_engine_response = false;
                } else {
                    self.clear_client();
                    if let Some(reason) = reason
                        && !reason.is_empty()
                        && reason != "disconnected by host"
                        && reason != "replaced"
                    {
                        self.last_error = Some(format!("Disconnected: {reason}"));
                    }
                }
            }
            Event::Display { width_pt, height_pt, .. } => {
                self.display = Some(Display { width_pt, height_pt });
            }
            Event::Stats { fps, mbps, rtt_ms, skipped, .. } => {
                self.stats = Some(Stats { fps, mbps, rtt_ms, skipped });
                self.last_stats_at = Some(Instant::now());
                self.no_engine_response = false;
            }
            Event::Error { message } => {
                self.last_error = Some(message);
            }
            Event::Unknown => {}
        }
    }

    fn sync_connected(&self) {
        if let Some(backend) = &self.backend {
            backend.client_connected.store(self.client.is_some(), Ordering::Relaxed);
        }
    }

    /// Saves the settings and hands them to a running engine.
    pub fn configure(&mut self) {
        let Some(backend) = &self.backend else { return };
        backend.saver.save(&self.settings);
        if self.engine.running() {
            backend.engine.configure(&self.settings);
        }
    }

    pub fn set_scale(&mut self, index: usize) {
        let scale = SCALES[index.min(SCALES.len() - 1)];
        if (self.settings.scale - scale).abs() > 0.001 {
            self.settings.scale = scale;
            self.configure();
        }
    }

    pub fn set_position(&mut self, index: usize) {
        let position = match index {
            1 => Position::Left,
            2 => Position::Right,
            _ => Position::Auto,
        };
        if self.settings.position != position {
            self.settings.position = position;
            self.configure();
        }
    }

    pub fn set_fps(&mut self, index: usize) {
        let fps = FRAME_RATES[index.min(FRAME_RATES.len() - 1)];
        if self.settings.fps != fps {
            self.settings.fps = fps;
            self.configure();
        }
    }

    pub fn set_prefer(&mut self, index: usize) {
        let prefer = if index == 1 { Prefer::Smoothness } else { Prefer::Sharpness };
        if self.settings.prefer != prefer {
            self.settings.prefer = prefer;
            self.configure();
        }
    }

    pub fn toggle_idle_refresh(&mut self) {
        self.settings.idle_refresh = !self.settings.idle_refresh;
        self.configure();
    }

    /// Opens or closes the Advanced disclosure. It changes nothing the engine runs.
    pub fn toggle_advanced(&mut self) {
        self.settings.advanced = !self.settings.advanced;
        if let Some(backend) = &self.backend {
            backend.saver.save(&self.settings);
        }
    }

    pub fn set_bitrate(&mut self, index: usize) {
        let mbps = BITRATES[index.min(BITRATES.len() - 1)];
        if self.settings.bitrate_mbps != mbps {
            self.settings.bitrate_mbps = mbps;
            self.configure();
        }
    }

    pub fn disconnect(&mut self) {
        if let Some(backend) = &self.backend {
            backend.engine.disconnect();
        }
    }

    pub fn install_tablet_app(&mut self) {
        if let Some(backend) = &self.backend {
            backend.adb.install();
        }
    }

    pub fn open_on_tablet(&mut self) {
        if let Some(backend) = &self.backend {
            backend.adb.launch();
        }
    }

    /// Sends `quit`, gives the engine up to two seconds, then saves the settings.
    pub fn shutdown(&mut self) {
        if self.backend.is_none() {
            return;
        }
        if let Some(mut backend) = self.backend.take() {
            backend.engine.shutdown();
        }
        self.settings.save();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_silent_engine_is_reported_without_dropping_the_client() {
        let mut state = State::new();
        state.pretend_connected();
        state.last_stats_at = Some(Instant::now() - STATS_SILENCE - Duration::from_millis(10));

        assert!(state.poll(), "the notice needs a repaint");
        assert!(state.no_engine_response);
        assert!(state.client.is_some(), "the client stays connected");

        state.last_stats_at = Some(Instant::now());
        assert!(state.poll(), "stats came back, so the notice goes away");
        assert!(!state.no_engine_response);
    }

    #[test]
    fn the_silence_notice_arms_a_wake_only_while_stats_are_fresh() {
        let mut state = State::new();
        state.client = None;
        assert!(state.liveness_wake().is_none(), "no client, no timer");
        state.pretend_connected();
        let wait = state.liveness_wake().expect("a wake is armed while stats flow");
        assert!(wait > Duration::from_secs(4) && wait <= STATS_SILENCE, "{wait:?}");

        state.last_stats_at = Some(Instant::now() - STATS_SILENCE - Duration::from_millis(10));
        assert!(state.poll());
        assert!(state.liveness_wake().is_none(), "the notice is due, so nothing stays armed");
    }

    #[test]
    fn engine_lifecycle_messages_repaint_the_view() {
        let mut state = State::new();
        assert!(state.apply(Msg::EngineStarting), "a repaint shows the new status line");
        assert!(state.apply(Msg::EngineMissing));
        assert!(state.apply(Msg::EngineFailed("boom".into())));
        assert!(state.apply(Msg::EngineCooling { retry_in: 3, reason: None }));
    }
}
