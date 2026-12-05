//! App state and the messages background threads hand to the UI.

use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

use rune::Waker;

use crate::adb::Adb;
use crate::engine::{Engine, Event};
use crate::mail::Mailbox;
use crate::settings::{BITRATES, FRAME_RATES, Position, Prefer, SCALES, Saver, Settings};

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
    Found { model: String, installed: bool },
}

#[derive(Clone, Debug, PartialEq)]
pub enum EngineState {
    Starting,
    Ready,
    Missing,
    Failed(String),
}

impl EngineState {
    fn running(&self) -> bool {
        !matches!(self, EngineState::Missing | EngineState::Failed(_))
    }
}

pub enum Msg {
    Event(Event),
    EngineStarting,
    EngineMissing,
    EngineFailed(String),
    EngineExited { code: Option<i32>, log: Option<String>, restarting: bool },
    Tablet(Tablet),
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
    backend: Option<Backend>,
    configure_pending: bool,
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
            backend: None,
            configure_pending: false,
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
        self.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: true };
        self.apk = Some(PathBuf::from("dist/sidetab.apk"));
    }

    /// Drains background messages; true when anything visible changed.
    pub fn poll(&mut self) -> bool {
        let Some(backend) = &self.backend else { return false };
        let messages = backend.mailbox.drain();
        if messages.is_empty() {
            return false;
        }
        let mut changed = false;
        for message in messages {
            changed |= self.apply(message);
        }
        self.sync_connected();
        if self.configure_pending {
            self.configure_pending = false;
            self.configure();
        }
        changed
    }

    fn apply(&mut self, message: Msg) -> bool {
        match message {
            Msg::EngineStarting => {
                self.engine = EngineState::Starting;
                self.client = None;
                self.display = None;
                self.stats = None;
                false
            }
            Msg::EngineMissing => {
                self.engine = EngineState::Missing;
                false
            }
            Msg::EngineFailed(reason) => {
                self.engine = EngineState::Failed(reason);
                false
            }
            Msg::EngineExited { code, log, restarting } => {
                self.client = None;
                self.display = None;
                self.stats = None;
                self.engine = if restarting {
                    EngineState::Starting
                } else {
                    let mut reason = match code {
                        Some(code) => format!("Engine stopped (exit {code})"),
                        None => "Engine stopped".to_owned(),
                    };
                    if let Some(line) = log {
                        reason.push_str(": ");
                        reason.push_str(&line);
                    }
                    EngineState::Failed(reason)
                };
                true
            }
            Msg::Note(note) => {
                self.last_error = Some(note);
                true
            }
            Msg::Tablet(tablet) => {
                let changed = self.tablet != tablet;
                self.tablet = tablet;
                changed
            }
            Msg::Event(event) => {
                self.apply_event(event);
                return true;
            }
        }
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
                } else {
                    self.client = None;
                    self.display = None;
                    self.stats = None;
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
