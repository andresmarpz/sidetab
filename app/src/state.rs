//! App state and the messages background threads hand to the UI.

use std::collections::{BTreeMap, HashMap};
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use rune::{LoginItemStatus, TextEdit, Waker};

use crate::adb::Adb;
use crate::engine::{Engine, Event};
use crate::mail::{Mailbox, Poster};
use crate::qr::QrImage;
use crate::settings::{BITRATES, FRAME_RATES, Position, Prefer, SCALES, Saver, Settings};

/// How long a connected client may stay silent before the app says the engine is not answering.
const STATS_SILENCE: Duration = Duration::from_secs(5);
/// A pairing request the user does not answer in this long is dropped by the engine.
pub const PAIR_TIMEOUT: Duration = Duration::from_secs(60);
/// How long the "Paired with…" confirmation stays on screen.
const PAIR_NOTE: Duration = Duration::from_secs(6);
/// The "Update Sidetab on…" note shows at most once per tablet in this window.
const OUTDATED_NOTE: Duration = Duration::from_secs(600);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Transport {
    Usb,
    Wifi,
}

impl Transport {
    fn parse(raw: &str) -> Transport {
        if raw == "wifi" { Transport::Wifi } else { Transport::Usb }
    }

    pub fn label(self) -> &'static str {
        match self {
            Transport::Usb => "USB",
            Transport::Wifi => "Wi-Fi",
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Client {
    pub id: Option<String>,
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

#[derive(Clone, Debug, PartialEq)]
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
    #[cfg(target_os = "macos")]
    pub fn missing(self) -> bool {
        !self.screen_recording || !self.accessibility
    }
}

/// The computer's own identity, as the engine reports it.
#[derive(Clone, Debug, PartialEq)]
pub struct Identity {
    pub id: String,
    pub name: String,
}

/// Where a paired tablet is in the session: streaming now, or only connected.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Presence {
    Active,
    Standby,
}

/// One tablet in the engine's trust list.
#[derive(Clone, Debug, PartialEq)]
pub struct PairedTablet {
    pub id: String,
    pub name: String,
    pub last_seen: Option<String>,
}

/// A tablet asking to pair: a code to compare, or one click over USB.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PairKind {
    Code,
    Usb,
}

#[derive(Clone, Debug, PartialEq)]
pub struct PairRequest {
    pub id: String,
    pub name: String,
    /// The code both screens show; empty for a USB request.
    pub code: String,
    pub transport: Transport,
    pub kind: PairKind,
    /// The adb model, when a device is attached, to make a USB click an informed one.
    pub adb_model: Option<String>,
    pub expires_at: Instant,
}

/// A live QR code on screen, with its encoded image.
#[derive(Clone, Debug)]
pub struct PairQr {
    pub uri: String,
    pub addresses: Vec<String>,
    pub port: u16,
    pub expires_at: Instant,
    pub image: QrImage,
}

impl PartialEq for PairQr {
    fn eq(&self, other: &Self) -> bool {
        self.uri == other.uri
            && self.addresses == other.addresses
            && self.port == other.port
            && self.expires_at == other.expires_at
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub enum PairQrState {
    #[default]
    Idle,
    Loading,
    Ready(PairQr),
    Expired { reason: String },
    Error(String),
}

/// The Windows display driver, as the engine reports it.
#[derive(Clone, Debug, PartialEq)]
pub struct Driver {
    pub installed: bool,
    pub url: Option<String>,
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
    /// The open-at-login registration as the operating system reports it.
    LoginItem(LoginItemStatus),
    /// A marker forwarded to the engine's flight recorder.
    FlightMark(String),
}

pub struct Backend {
    mailbox: Mailbox,
    poster: Poster,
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
        Backend { mailbox, poster: post, engine, adb, saver: Saver::new(), client_connected }
    }
}

/// Opens one of the System Settings privacy panes by URL.
#[cfg(target_os = "macos")]
pub fn open_privacy_pane(pane: &str) {
    let _ = std::process::Command::new("open").arg(pane).spawn();
}

/// Opens a link in the user's browser, the driver's download page on Windows among them.
pub fn open_url(url: &str) {
    let _ = if cfg!(target_os = "windows") {
        std::process::Command::new("cmd").args(["/C", "start", "", url]).spawn()
    } else {
        std::process::Command::new("open").arg(url).spawn()
    };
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
    pub identity: Option<Identity>,
    /// The open pairing request, shown until it is answered or expires.
    pub pair_request: Option<PairRequest>,
    /// The QR sheet: idle, making a code, showing one, or saying why not.
    pub pair_qr: PairQrState,
    /// The QR that the Connect step shows inline; the pairing sheet stays out of onboarding.
    pub onboarding_qr: PairQrState,
    /// "Paired with TCL TAB A1 Plus over USB", until it has been read.
    pub pair_note: Option<(String, Instant)>,
    pub tablets: Vec<PairedTablet>,
    presence: BTreeMap<String, Presence>,
    /// The last "Update Sidetab on…" note per tablet name, so it does not repeat.
    outdated_seen: HashMap<String, Instant>,
    pub driver: Option<Driver>,
    /// AirDrop is discoverable by Everyone (the engine's `airdrop` event).
    pub airdrop_everyone: bool,
    /// The tablet whose Forget button awaits a second press.
    pub confirm_forget: Option<String>,
    pub renaming: bool,
    pub rename_edit: TextEdit,
    /// The open-at-login registration; unknown until the operating system answers.
    pub login_item: Option<LoginItemStatus>,
    /// Home or Settings (v2 navigation).
    pub page: crate::nav::Page,
    /// The onboarding step on screen; `None` once onboarding is done.
    pub onboarding: Option<crate::nav::Step>,
    /// The Welcome entrance has started. It waits for the first frame so Rune plays it.
    pub onboarding_entered: bool,
    /// The transport tab picked on the Connect step.
    pub connect_via: crate::nav::ConnectVia,
    /// The paired tablet whose "…" menu is open on Home.
    pub tablet_menu: Option<String>,
    backend: Option<Backend>,
    configure_pending: bool,
    last_stats_at: Option<Instant>,
    last_apk_check: Option<Instant>,
    /// Launch frames the Welcome entrance has waited, so Rune plays it after the first one.
    onboarding_frames: u8,
}

impl State {
    /// Startup state: saved settings, no engine yet, and in a headless render the connected
    /// look so the layout can be checked without a tablet.
    pub fn new() -> State {
        let headless = rune::is_headless();
        let settings = if headless { Settings::default() } else { Settings::load() };
        // A first run opens onboarding. Test runs and headless snapshots start on Home, as their
        // assertions and scenes expect.
        let first_run = !settings.onboarded && !headless && !cfg!(test);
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
            identity: None,
            pair_request: None,
            pair_qr: PairQrState::Idle,
            onboarding_qr: PairQrState::Idle,
            pair_note: None,
            tablets: Vec::new(),
            presence: BTreeMap::new(),
            outdated_seen: HashMap::new(),
            driver: None,
            airdrop_everyone: false,
            confirm_forget: None,
            renaming: false,
            rename_edit: TextEdit::default(),
            login_item: None,
            page: crate::nav::Page::Home,
            onboarding: None,
            onboarding_entered: true,
            connect_via: crate::nav::ConnectVia::Wifi,
            tablet_menu: None,
            backend: None,
            configure_pending: false,
            last_stats_at: None,
            last_apk_check: None,
            onboarding_frames: 0,
        };
        if first_run {
            state.start_onboarding(crate::nav::Step::Welcome);
        }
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
        let poster = backend.poster.clone();
        self.backend = Some(backend);
        std::thread::spawn(move || poster.post(Msg::LoginItem(crate::login::read_status())));
    }

    /// Their absence is what the footer reports, so the fake connected look has none.
    fn pretend_connected(&mut self) {
        self.engine = EngineState::Ready;
        self.identity = Some(Identity { id: "3f9c2a".into(), name: "Ada's MacBook Pro".into() });
        self.client = Some(Client {
            id: Some("8a41d0".into()),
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
        self.tablets = vec![PairedTablet {
            id: "8a41d0".into(),
            name: "TCL TAB A1 Plus".into(),
            last_seen: Some("2026-12-05T18:20:00Z".into()),
        }];
        self.set_presence("8a41d0", Presence::Active);
        self.login_item = Some(LoginItemStatus::Disabled);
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
        // The Welcome entrance waits out the launch frame, then mounts so it can animate.
        if self.onboarding == Some(crate::nav::Step::Welcome) && !self.onboarding_entered {
            self.onboarding_frames = self.onboarding_frames.saturating_add(1);
            if self.onboarding_frames >= 2 {
                self.onboarding_entered = true;
                self.onboarding_frames = 0;
                changed = true;
            }
        }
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
        changed |= self.expire_pairing();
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

    /// Time until the next timed change: the pairing card expiring, the confirmation going
    /// away, or the silence notice coming due. `Tx::wake_after` with it keeps the window
    /// polling while stats flow, because a rested window stops asking on its own.
    pub fn liveness_wake(&self) -> Option<Duration> {
        let mut soonest: Option<Duration> = None;
        let mut consider = |wait: Duration| {
            soonest = Some(soonest.map_or(wait, |current: Duration| current.min(wait)));
        };
        let now = Instant::now();
        if self.onboarding == Some(crate::nav::Step::Welcome) && !self.onboarding_entered {
            consider(Duration::from_millis(1));
        }
        if let Some(request) = &self.pair_request {
            consider(request.expires_at.saturating_duration_since(now));
        }
        if let PairQrState::Ready(qr) = &self.pair_qr {
            consider(qr.expires_at.saturating_duration_since(now).min(Duration::from_secs(1)));
        }
        if let PairQrState::Ready(qr) = &self.onboarding_qr {
            consider(qr.expires_at.saturating_duration_since(now).min(Duration::from_secs(1)));
        }
        if let Some((_, until)) = &self.pair_note {
            consider(until.saturating_duration_since(now));
        }
        if self.client.is_some()
            && !self.no_engine_response
            && let Some(at) = self.last_stats_at
        {
            consider(STATS_SILENCE.saturating_sub(at.elapsed()));
        }
        soonest
    }

    /// Drops a pairing card, a QR code or a confirmation whose time is up.
    fn expire_pairing(&mut self) -> bool {
        let now = Instant::now();
        let mut changed = false;
        if self.pair_request.as_ref().is_some_and(|request| request.expires_at <= now) {
            self.pair_request = None;
            changed = true;
        }
        if matches!(&self.pair_qr, PairQrState::Ready(qr) if qr.expires_at <= now) {
            self.pair_qr = PairQrState::Expired { reason: "timed out".into() };
            changed = true;
        }
        if matches!(&self.onboarding_qr, PairQrState::Ready(qr) if qr.expires_at <= now) {
            self.onboarding_qr = PairQrState::Expired { reason: "timed out".into() };
            changed = true;
        }
        if self.pair_note.as_ref().is_some_and(|(_, until)| *until <= now) {
            self.pair_note = None;
            changed = true;
        }
        changed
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
                self.clear_pairing();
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
                self.clear_pairing();
                self.last_error = None;
                self.engine = EngineState::Cooling { retry_in, reason };
                true
            }
            Msg::EngineExited { code, log } => {
                self.clear_client();
                self.clear_pairing();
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
                    && self.last_error.as_deref().is_some_and(crate::adb::is_install_failure_note)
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
            Msg::LoginItem(status) => {
                self.login_item = Some(status);
                true
            }
            Msg::FlightMark(text) => {
                if let Some(backend) = &self.backend {
                    backend.engine.mark(&text);
                }
                false
            }
            Msg::Event(event) => {
                self.apply_event(event);
                true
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

    /// Each engine run starts without a pairing card, a confirmation, a QR code, or live
    /// connections.
    fn clear_pairing(&mut self) {
        self.pair_request = None;
        self.pair_qr = PairQrState::Idle;
        self.onboarding_qr = PairQrState::Idle;
        self.pair_note = None;
        self.presence.clear();
        self.driver = None;
        self.confirm_forget = None;
    }

    fn apply_event(&mut self, event: Event) {
        match event {
            Event::Ready { .. } => {
                self.engine = EngineState::Ready;
                self.last_error = None;
                self.configure_pending = true;
                // An engine restart drops the inline code; the Connect step asks for another.
                if self.onboarding == Some(crate::nav::Step::Connect)
                    && self.connect_via == crate::nav::ConnectVia::Wifi
                    && matches!(self.onboarding_qr, PairQrState::Idle | PairQrState::Loading)
                {
                    self.request_onboarding_qr();
                }
            }
            Event::Permissions { screen_recording, accessibility } => {
                self.permissions = Some(Permissions { screen_recording, accessibility });
            }
            Event::Client { id, state, device, transport, width_px, height_px, stream_width_px, stream_height_px, fps, reason, .. } => {
                self.apply_client(id, state, device, transport, width_px, height_px, stream_width_px, stream_height_px, fps, reason);
            }
            Event::Identity { id, name } => {
                self.identity = Some(Identity { id, name });
            }
            Event::PairRequest { id, name, code, transport } => {
                self.pair_request = Some(PairRequest {
                    id,
                    name,
                    code,
                    transport: Transport::parse(transport.as_deref().unwrap_or("usb")),
                    kind: PairKind::Code,
                    adb_model: None,
                    expires_at: Instant::now() + PAIR_TIMEOUT,
                });
                crate::request_attention();
            }
            Event::UsbPairRequest { id, name } => {
                let adb_model = match &self.tablet {
                    Tablet::Found { model, .. } => Some(model.clone()),
                    _ => None,
                };
                self.pair_request = Some(PairRequest {
                    id,
                    name,
                    code: String::new(),
                    transport: Transport::Usb,
                    kind: PairKind::Usb,
                    adb_model,
                    expires_at: Instant::now() + PAIR_TIMEOUT,
                });
                crate::request_attention();
            }
            Event::PairDone { id, name, accept, reason, method } => {
                let transport =
                    self.pair_request.as_ref().filter(|request| request.id == id).map(|request| request.transport);
                if self.pair_request.as_ref().is_some_and(|request| request.id == id) {
                    self.pair_request = None;
                }
                if accept {
                    let method = method
                        .or_else(|| reason.as_deref().filter(|reason| *reason == "qr").map(str::to_owned));
                    self.pair_note =
                        Some((paired_note(&name, method.as_deref(), transport), Instant::now() + PAIR_NOTE));
                    if method.as_deref() == Some("qr") {
                        self.pair_qr = PairQrState::Idle;
                    }
                }
            }
            Event::PairQr { uri, addresses, port, ttl_sec, expired, reason, error } => {
                // In onboarding the Connect step draws the code itself; the modal sheet stays shut.
                let target = if self.onboarding.is_some() { &mut self.onboarding_qr } else { &mut self.pair_qr };
                apply_pair_qr(target, uri, addresses, port, ttl_sec, expired, reason, error);
            }
            Event::OutdatedClient { name, .. } => {
                let now = Instant::now();
                self.outdated_seen.retain(|_, at| now.duration_since(*at) < OUTDATED_NOTE);
                if !self.outdated_seen.contains_key(&name) {
                    self.outdated_seen.insert(name.clone(), now);
                    self.pair_note = Some((format!("Update Sidetab on {name}"), now + PAIR_NOTE));
                }
            }
            Event::Trusted { clients } => {
                self.tablets = clients
                    .into_iter()
                    .map(|client| PairedTablet { id: client.id, name: client.name, last_seen: client.last_seen })
                    .collect();
                self.presence.retain(|id, _| self.tablets.iter().any(|tablet| &tablet.id == id));
                if let Some(id) = &self.confirm_forget
                    && !self.tablets.iter().any(|tablet| &tablet.id == id)
                {
                    self.confirm_forget = None;
                }
                // A tablet is already paired (an existing install), so skip onboarding entirely.
                if !self.tablets.is_empty() && self.onboarding == Some(crate::nav::Step::Welcome) {
                    self.finish_onboarding();
                }
            }
            Event::AirDrop { everyone } => {
                self.airdrop_everyone = everyone;
            }
            Event::Driver { installed, url } => {
                self.driver = Some(Driver { installed, url });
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

    #[allow(clippy::too_many_arguments)]
    fn apply_client(
        &mut self,
        id: Option<String>,
        state: String,
        device: Option<String>,
        transport: Option<String>,
        width_px: Option<u32>,
        height_px: Option<u32>,
        stream_width_px: Option<u32>,
        stream_height_px: Option<u32>,
        fps: Option<u32>,
        reason: Option<String>,
    ) {
        if state == "connected" {
            let width_px = width_px.unwrap_or(0);
            let height_px = height_px.unwrap_or(0);
            if let Some(id) = &id {
                self.presence.insert(id.clone(), Presence::Active);
            }
            self.client = Some(Client {
                id,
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
            // Pairing is done the moment a tablet connects; show the confirmation.
            self.step_onboarding(crate::nav::Step::Success);
            return;
        }
        if state == "standby" {
            let Some(id) = id else { return };
            self.presence.insert(id.clone(), Presence::Standby);
            if self.client.as_ref().and_then(|client| client.id.as_ref()) == Some(&id) {
                self.clear_client();
            }
            return;
        }
        let active = self.client.as_ref().and_then(|client| client.id.as_ref()).cloned();
        let affects_active = match (&id, &active) {
            (Some(id), Some(active)) => id == active,
            (None, _) => true,
            (Some(_), None) => false,
        };
        if affects_active {
            self.clear_client();
            if let Some(reason) = reason
                && !reason.is_empty()
                && reason != "disconnected by host"
                && reason != "replaced"
            {
                self.last_error = Some(format!("Disconnected: {reason}"));
            }
        }
        if let Some(id) = id {
            self.presence.remove(&id);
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

    /// The user's answer to the pairing card.
    pub fn answer_pair(&mut self, accept: bool) {
        let Some(request) = self.pair_request.take() else { return };
        if let Some(backend) = &self.backend {
            backend.engine.pair(&request.id, accept);
        }
    }

    /// Opens onboarding at `step`; the first run starts on Welcome.
    pub fn start_onboarding(&mut self, step: crate::nav::Step) {
        self.onboarding = Some(step);
        self.begin_entrance(step);
        self.open_step(step);
    }

    /// Moves onboarding to `step`. A finished flow is never restarted from a stale press.
    pub fn step_onboarding(&mut self, step: crate::nav::Step) {
        if self.onboarding.is_none() {
            return;
        }
        self.onboarding = Some(step);
        self.begin_entrance(step);
        self.open_step(step);
    }

    /// The Welcome entrance waits for the first frame; every other step shows at once.
    fn begin_entrance(&mut self, step: crate::nav::Step) {
        if step == crate::nav::Step::Welcome {
            self.onboarding_entered = false;
            self.onboarding_frames = 0;
        } else {
            self.onboarding_entered = true;
            self.onboarding_frames = 0;
        }
    }

    /// Ends onboarding for good: Home from now on, remembered across launches.
    pub fn finish_onboarding(&mut self) {
        if self.onboarding.take().is_none() {
            return;
        }
        self.onboarding_frames = 0;
        self.close_onboarding_qr();
        self.settings.onboarded = true;
        self.page = crate::nav::Page::Home;
        self.configure();
    }

    /// A step that needs a code asks for a fresh one, unless one is already showing.
    fn open_step(&mut self, step: crate::nav::Step) {
        let wifi = self.connect_via == crate::nav::ConnectVia::Wifi;
        if step == crate::nav::Step::Connect && wifi && matches!(self.onboarding_qr, PairQrState::Idle) {
            self.request_onboarding_qr();
        }
    }

    /// The Connect step's transport tab: Wi-Fi asks for a code, USB drops the unused one.
    pub fn set_connect_via(&mut self, via: crate::nav::ConnectVia) {
        if self.connect_via == via {
            return;
        }
        self.connect_via = via;
        match via {
            crate::nav::ConnectVia::Wifi
                if matches!(self.onboarding_qr, PairQrState::Idle | PairQrState::Expired { .. } | PairQrState::Error(_)) =>
            {
                self.request_onboarding_qr();
            }
            crate::nav::ConnectVia::Usb => self.close_onboarding_qr(),
            crate::nav::ConnectVia::Wifi => {}
        }
    }

    /// Asks the engine for the code the Connect step draws inline.
    pub fn request_onboarding_qr(&mut self) {
        self.onboarding_qr = PairQrState::Loading;
        if self.engine.running()
            && let Some(backend) = &self.backend
        {
            backend.engine.pair_qr();
        }
    }

    /// Drops the inline code and its single-use token.
    pub fn close_onboarding_qr(&mut self) {
        if self.onboarding_qr == PairQrState::Idle {
            return;
        }
        self.onboarding_qr = PairQrState::Idle;
        if let Some(backend) = &self.backend {
            backend.engine.cancel_pair_qr();
        }
    }

    /// Seconds left on the inline code, for the Connect step's countdown.
    pub fn onboarding_qr_remaining_secs(&self) -> Option<u64> {
        match &self.onboarding_qr {
            PairQrState::Ready(qr) => Some(qr.expires_at.saturating_duration_since(Instant::now()).as_secs()),
            _ => None,
        }
    }

    /// Asks the engine for a fresh single-use QR code.
    pub fn request_pair_qr(&mut self) {
        self.pair_qr = PairQrState::Loading;
        if self.engine.running()
            && let Some(backend) = &self.backend
        {
            backend.engine.pair_qr();
        }
    }

    /// Closes the QR sheet and tells the engine to drop the token.
    pub fn close_pair_qr(&mut self) {
        if self.pair_qr == PairQrState::Idle {
            return;
        }
        self.pair_qr = PairQrState::Idle;
        if let Some(backend) = &self.backend {
            backend.engine.cancel_pair_qr();
        }
    }

    /// Seconds left on the QR code, for the sheet's countdown.
    pub fn pair_qr_remaining_secs(&self) -> Option<u64> {
        match &self.pair_qr {
            PairQrState::Ready(qr) => Some(qr.expires_at.saturating_duration_since(Instant::now()).as_secs()),
            _ => None,
        }
    }

    /// Asks before removing a tablet, so one press cannot unpair it by accident.
    pub fn ask_to_forget(&mut self, id: &str) {
        self.confirm_forget = Some(id.to_owned());
    }

    pub fn cancel_forget(&mut self) {
        self.confirm_forget = None;
    }

    pub fn forget(&mut self, id: &str) {
        self.confirm_forget = None;
        if let Some(backend) = &self.backend {
            backend.engine.forget(id);
        }
    }

    pub fn begin_rename(&mut self) {
        self.rename_edit = TextEdit::new(self.computer_name().to_owned());
        self.renaming = true;
    }

    pub fn cancel_rename(&mut self) {
        self.renaming = false;
    }

    /// Sends the new name to the engine; the identity event confirms it.
    pub fn commit_rename(&mut self) {
        if !self.renaming {
            return;
        }
        self.renaming = false;
        let name = self.rename_edit.text.trim().to_owned();
        if name.is_empty() || name == self.computer_name() {
            return;
        }
        if let Some(backend) = &self.backend {
            backend.engine.rename(&name);
        }
        if let Some(identity) = &mut self.identity {
            identity.name = name;
        }
    }

    pub fn computer_name(&self) -> &str {
        self.identity.as_ref().map(|identity| identity.name.as_str()).unwrap_or("Sidetab")
    }

    pub fn presence(&self, id: &str) -> Option<Presence> {
        self.presence.get(id).copied()
    }

    /// Records a tablet as connected or in standby; headless scenes use it too.
    pub fn set_presence(&mut self, id: &str, presence: Presence) {
        self.presence.insert(id.to_owned(), presence);
    }

    /// Forgets which tablets are streaming; headless scenes use it too.
    pub fn clear_presence(&mut self) {
        self.presence.clear();
    }

    /// "Connected", "Standby", or when the tablet was last seen.
    pub fn tablet_status(&self, tablet: &PairedTablet) -> String {
        match self.presence(&tablet.id) {
            Some(Presence::Active) => "Connected".to_owned(),
            Some(Presence::Standby) => "Standby".to_owned(),
            None => tablet
                .last_seen
                .as_deref()
                .and_then(short_date)
                .map(|date| format!("Last seen {date}"))
                .unwrap_or_else(|| "Not connected".to_owned()),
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

    pub fn toggle_dynamic_resolution(&mut self) {
        self.settings.dynamic_resolution = !self.settings.dynamic_resolution;
        self.configure();
    }

    pub fn toggle_regions(&mut self) {
        self.settings.regions = !self.settings.regions;
        self.configure();
    }

    pub fn toggle_front_buffer(&mut self) {
        self.settings.front_buffer = !self.settings.front_buffer;
        self.configure();
    }

    pub fn toggle_high_refresh(&mut self) {
        self.settings.high_refresh = !self.settings.high_refresh;
        self.configure();
    }

    /// Shows the requested state at once, then lets the operating system confirm or correct it.
    pub fn set_login_item(&mut self, enabled: bool) {
        self.login_item = Some(if enabled { LoginItemStatus::Enabled } else { LoginItemStatus::Disabled });
        let Some(backend) = &self.backend else { return };
        let poster = backend.poster.clone();
        std::thread::spawn(move || poster.post(Msg::LoginItem(crate::login::set_and_read(enabled))));
    }

    pub fn open_login_settings(&mut self) {
        if self.backend.is_none() {
            return;
        }
        std::thread::spawn(|| {
            if let Err(error) = crate::login::open_settings() {
                eprintln!("login item settings: {error}");
            }
        });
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
            drop(backend.adb);
            for msg in backend.mailbox.drain() {
                if let Msg::FlightMark(text) = msg {
                    backend.engine.mark(&text);
                }
            }
            backend.engine.shutdown();
        }
        self.settings.save();
    }
}

/// Applies a `pairQR` event to whichever QR the window shows: the sheet's or onboarding's.
#[allow(clippy::too_many_arguments)]
fn apply_pair_qr(
    state: &mut PairQrState,
    uri: Option<String>,
    addresses: Vec<String>,
    port: Option<u16>,
    ttl_sec: Option<u64>,
    expired: bool,
    reason: Option<String>,
    error: Option<String>,
) {
    if let Some(error) = error {
        *state = PairQrState::Error(error);
    } else if expired {
        if matches!(state, PairQrState::Ready(_) | PairQrState::Loading) {
            *state = PairQrState::Expired { reason: reason.unwrap_or_else(|| "timed out".into()) };
        }
    } else if let Some(uri) = uri {
        *state = match QrImage::encode(&uri) {
            Ok(image) => PairQrState::Ready(PairQr {
                uri,
                addresses,
                port: port.unwrap_or(7878),
                expires_at: Instant::now() + Duration::from_secs(ttl_sec.unwrap_or(120)),
                image,
            }),
            Err(error) => PairQrState::Error(error),
        };
    }
}

/// "Paired with TCL TAB A1 Plus over USB", by the method the engine reports.
fn paired_note(name: &str, method: Option<&str>, transport: Option<Transport>) -> String {
    match method {
        Some("usb") => format!("Paired with {name} over USB"),
        Some("code") => format!("Paired with {name} over Wi-Fi"),
        Some("qr") => format!("Paired with {name}"),
        _ => match transport {
            Some(transport) => format!("Paired with {name} over {}", transport.label()),
            None => format!("Paired with {name}"),
        },
    }
}

/// "2026-12-05T18:20:00Z" as "5 Dec", for a tablet not around right now.
fn short_date(iso: &str) -> Option<String> {
    let date = iso.get(..10)?;
    let mut parts = date.split('-');
    parts.next()?;
    let month: usize = parts.next()?.parse().ok()?;
    let day: u32 = parts.next()?.parse().ok()?;
    const MONTHS: [&str; 12] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    let name = MONTHS.get(month.checked_sub(1)?)?;
    Some(format!("{day} {name}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn event(state: &mut State, event: Event) {
        state.apply_event(event);
    }

    fn pair_request() -> Event {
        Event::PairRequest {
            id: "ab12".into(),
            name: "TCL TAB A1 Plus".into(),
            code: "042 917".into(),
            transport: Some("wifi".into()),
        }
    }

    fn note(state: &State) -> Option<String> {
        state.pair_note.as_ref().map(|(text, _)| text.clone())
    }

    fn usb_pair_request() -> Event {
        Event::UsbPairRequest { id: "ab12".into(), name: "TCL TAB A1 Plus".into() }
    }

    const QR_URI: &str = "sidetab://pair?v=1&id=ab12&n=TCL%20TAB%20A1%20Plus&a=192.168.1.42&p=7878&t=AAECAwQFBgcICQoLDA0ODw";

    fn qr_ready() -> Event {
        Event::PairQr {
            uri: Some(QR_URI.into()),
            addresses: vec!["192.168.1.42".into()],
            port: Some(7878),
            ttl_sec: Some(120),
            expired: false,
            reason: None,
            error: None,
        }
    }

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

    #[test]
    fn a_pair_request_shows_until_it_is_answered() {
        let mut state = State::new();
        state.pair_request = None;
        event(&mut state, pair_request());
        let request = state.pair_request.as_ref().expect("the card shows");
        assert_eq!((request.code.as_str(), request.transport), ("042 917", Transport::Wifi));
        assert_eq!(request.kind, PairKind::Code);
        assert_eq!(request.adb_model, None, "a Wi-Fi code has no adb device");
        let wait = state.liveness_wake().expect("the card expires on a timer");
        assert!(wait <= PAIR_TIMEOUT && wait > PAIR_TIMEOUT - Duration::from_secs(2), "{wait:?}");

        state.answer_pair(false);
        assert!(state.pair_request.is_none(), "an answer closes the card");
        assert!(state.liveness_wake().is_none(), "nothing is left to wait for");
    }

    #[test]
    fn usb_pair_request_shows_one_click_card_with_adb_model() {
        let mut state = State::new();
        state.pair_request = None;
        state.tablet = Tablet::NoDevice;
        event(&mut state, usb_pair_request());
        let request = state.pair_request.as_ref().expect("the card shows");
        assert_eq!(request.kind, PairKind::Usb);
        assert_eq!(request.transport, Transport::Usb);
        assert!(request.code.is_empty(), "a USB card has no code to compare");
        assert_eq!(request.adb_model, None, "no adb device, so the card warns instead");
        assert!(state.liveness_wake().is_some_and(|wait| wait <= PAIR_TIMEOUT), "the card times out too");

        state.tablet =
            Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: true, installing: false };
        event(&mut state, usb_pair_request());
        let request = state.pair_request.as_ref().expect("the card shows");
        assert_eq!(request.adb_model.as_deref(), Some("TCL TAB A1 Plus"), "the model names the device");

        state.answer_pair(true);
        assert!(state.pair_request.is_none());
    }

    #[test]
    fn pair_done_method_sets_note() {
        let mut state = State::new();
        event(&mut state, pair_request());
        event(&mut state, Event::PairDone {
            id: "ab12".into(),
            name: "TCL TAB A1 Plus".into(),
            accept: true,
            reason: Some("accepted".into()),
            method: Some("code".into()),
        });
        assert_eq!(note(&state), Some("Paired with TCL TAB A1 Plus over Wi-Fi".to_owned()));

        event(&mut state, usb_pair_request());
        event(&mut state, Event::PairDone {
            id: "ab12".into(),
            name: "TCL TAB A1 Plus".into(),
            accept: true,
            reason: Some("accepted".into()),
            method: Some("usb".into()),
        });
        assert_eq!(note(&state), Some("Paired with TCL TAB A1 Plus over USB".to_owned()));

        event(&mut state, qr_ready());
        event(&mut state, Event::PairDone {
            id: "cd34".into(),
            name: "Pixel Tablet".into(),
            accept: true,
            reason: Some("qr".into()),
            method: Some("qr".into()),
        });
        assert_eq!(note(&state), Some("Paired with Pixel Tablet".to_owned()));
        assert_eq!(state.pair_qr, PairQrState::Idle, "a QR pairing closes the sheet");

        event(&mut state, Event::PairDone {
            id: "ef56".into(),
            name: "Old Tablet".into(),
            accept: true,
            reason: Some("qr".into()),
            method: None,
        });
        assert_eq!(
            note(&state),
            Some("Paired with Old Tablet".to_owned()),
            "an older engine names the method in reason"
        );
    }

    #[test]
    fn outdated_client_note_is_deduplicated() {
        let mut state = State::new();
        event(&mut state, Event::OutdatedClient { name: "Old Tablet".into(), protocol: 2 });
        assert_eq!(note(&state), Some("Update Sidetab on Old Tablet".to_owned()));

        state.pair_note = None;
        event(&mut state, Event::OutdatedClient { name: "Old Tablet".into(), protocol: 2 });
        assert_eq!(note(&state), None, "the same tablet is named once per ten minutes");

        event(&mut state, Event::OutdatedClient { name: "Another Tablet".into(), protocol: 2 });
        assert_eq!(note(&state), Some("Update Sidetab on Another Tablet".to_owned()), "another tablet still speaks");

        state.pair_note = None;
        state.outdated_seen.insert("Old Tablet".into(), Instant::now() - OUTDATED_NOTE - Duration::from_secs(1));
        event(&mut state, Event::OutdatedClient { name: "Old Tablet".into(), protocol: 2 });
        assert_eq!(note(&state), Some("Update Sidetab on Old Tablet".to_owned()), "the note comes back later");
    }

    #[test]
    fn a_qr_code_goes_from_making_to_ready_and_expires() {
        let mut state = State::new();
        state.pair_qr = PairQrState::Idle;
        state.request_pair_qr();
        assert_eq!(state.pair_qr, PairQrState::Loading);

        event(&mut state, qr_ready());
        let PairQrState::Ready(qr) = &state.pair_qr else { panic!("the code shows: {:?}", state.pair_qr) };
        assert_eq!((qr.uri.as_str(), qr.port), (QR_URI, 7878));
        assert_eq!(qr.addresses, vec!["192.168.1.42".to_owned()]);
        assert!(state.pair_qr_remaining_secs().is_some_and(|secs| secs <= 120), "the countdown runs");
        let wait = state.liveness_wake().expect("the countdown ticks");
        assert!(wait <= Duration::from_secs(1), "{wait:?}");

        if let PairQrState::Ready(qr) = &mut state.pair_qr {
            qr.expires_at = Instant::now() - Duration::from_millis(1);
        }
        assert!(state.poll());
        assert_eq!(state.pair_qr, PairQrState::Expired { reason: "timed out".into() });
        assert_eq!(state.pair_qr_remaining_secs(), None);

        state.request_pair_qr();
        event(&mut state, Event::PairQr {
            uri: None,
            addresses: Vec::new(),
            port: None,
            ttl_sec: None,
            expired: true,
            reason: Some("too many failed attempts".into()),
            error: None,
        });
        assert_eq!(state.pair_qr, PairQrState::Expired { reason: "too many failed attempts".into() });
    }

    #[test]
    fn closing_the_qr_sheet_ignores_a_late_expiry() {
        let mut state = State::new();
        event(&mut state, qr_ready());
        state.close_pair_qr();
        assert_eq!(state.pair_qr, PairQrState::Idle);
        event(&mut state, Event::PairQr {
            uri: None,
            addresses: Vec::new(),
            port: None,
            ttl_sec: None,
            expired: true,
            reason: Some("timed out".into()),
            error: None,
        });
        assert_eq!(state.pair_qr, PairQrState::Idle, "a closed sheet stays closed");
    }

    #[test]
    fn a_failed_qr_request_shows_the_engine_message() {
        let mut state = State::new();
        state.request_pair_qr();
        event(&mut state, Event::PairQr {
            uri: None,
            addresses: Vec::new(),
            port: None,
            ttl_sec: None,
            expired: false,
            reason: None,
            error: Some("No local network address found. Connect to Wi-Fi or Ethernet and try again.".into()),
        });
        assert_eq!(
            state.pair_qr,
            PairQrState::Error("No local network address found. Connect to Wi-Fi or Ethernet and try again.".into())
        );
    }

    #[test]
    fn a_pair_request_that_nobody_answers_falls_off_after_a_minute() {
        let mut state = State::new();
        event(&mut state, pair_request());
        state.pair_request.as_mut().expect("the card shows").expires_at = Instant::now() - Duration::from_millis(1);
        assert!(state.poll());
        assert!(state.pair_request.is_none(), "the card is gone");
    }

    #[test]
    fn the_trust_list_names_each_tablet_and_its_connection_state() {
        let mut state = State::new();
        event(
            &mut state,
            Event::Trusted {
                clients: vec![
                    crate::engine::TrustedClient {
                        id: "ab12".into(),
                        name: "TCL TAB A1 Plus".into(),
                        paired_at: None,
                        last_seen: Some("2026-12-05T18:20:00Z".into()),
                    },
                    crate::engine::TrustedClient {
                        id: "cd34".into(),
                        name: "Old Tablet".into(),
                        paired_at: None,
                        last_seen: Some("2026-11-02T09:00:00Z".into()),
                    },
                ],
            },
        );
        assert_eq!(state.tablets.len(), 2);
        assert_eq!(state.tablet_status(&state.tablets[0]), "Last seen 5 Dec");

        event(&mut state, Event::Client {
            id: Some("ab12".into()),
            state: "connected".into(),
            device: Some("TCL TAB A1 Plus".into()),
            transport: Some("usb".into()),
            peer: None,
            width_px: Some(2400),
            height_px: Some(1600),
            stream_width_px: None,
            stream_height_px: None,
            fps: Some(60),
            reason: None,
        });
        assert_eq!(state.tablet_status(&state.tablets[0]), "Connected");

        event(&mut state, Event::Client {
            id: Some("ab12".into()),
            state: "standby".into(),
            device: None,
            transport: None,
            peer: None,
            width_px: None,
            height_px: None,
            stream_width_px: None,
            stream_height_px: None,
            fps: None,
            reason: None,
        });
        assert!(state.client.is_none(), "standby means the tablet is no longer streaming");
        assert_eq!(state.tablet_status(&state.tablets[0]), "Standby");
    }

    #[test]
    fn forgetting_a_tablet_asks_first_and_a_fresh_trust_list_clears_the_list() {
        let mut state = State::new();
        event(&mut state, Event::Trusted {
            clients: vec![crate::engine::TrustedClient {
                id: "ab12".into(),
                name: "TCL TAB A1 Plus".into(),
                paired_at: None,
                last_seen: None,
            }],
        });
        state.ask_to_forget("ab12");
        assert_eq!(state.confirm_forget.as_deref(), Some("ab12"));
        state.cancel_forget();
        assert!(state.confirm_forget.is_none(), "Cancel keeps the tablet");

        state.ask_to_forget("ab12");
        state.forget("ab12");
        assert!(state.confirm_forget.is_none());
        event(&mut state, Event::Trusted { clients: Vec::new() });
        assert!(state.tablets.is_empty(), "the engine's list is the truth");
    }

    #[test]
    fn a_rename_is_trimmed_and_an_empty_or_unchanged_one_is_dropped() {
        let mut state = State::new();
        state.identity = Some(Identity { id: "ab12".into(), name: "MacBook".into() });
        state.begin_rename();
        assert_eq!(state.rename_edit.text, "MacBook");
        state.rename_edit = TextEdit::new("  Ada's Laptop  ");
        state.commit_rename();
        assert!(!state.renaming);
        assert_eq!(state.computer_name(), "Ada's Laptop");

        state.begin_rename();
        state.rename_edit = TextEdit::new("   ");
        state.commit_rename();
        assert_eq!(state.computer_name(), "Ada's Laptop", "blank names never reach the engine");
    }

    #[test]
    fn a_last_seen_timestamp_reads_as_a_day() {
        assert_eq!(short_date("2026-12-05T18:20:00Z").as_deref(), Some("5 Dec"));
        assert_eq!(short_date("2026-01-31T00:00:00Z").as_deref(), Some("31 Jan"));
        assert_eq!(short_date("not a date"), None);
    }
}
