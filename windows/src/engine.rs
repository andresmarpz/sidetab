use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::cli::{Options, Settings};
use crate::control::{ControlCommand, Emitter};
use crate::identity::{HostIdentity, TrustStore};
use crate::platform::PlatformFactory;
use crate::server::{ClientConn, Server, ServerEvent};
use crate::session::{Session, SessionNotification};
use crate::slog;
use crate::wire::{self, msg, Hello, StreamMode};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ClientState {
    Unpaired,
    Pairing,
    PairedAwaitingHello,
    Standby,
    Active,
}

struct ClientEntry {
    conn: Arc<ClientConn>,
    client_id: String,
    client_name: String,
    client_public_sec1: [u8; 65],
    known: bool,
    authenticated: bool,
    pair_code: String,
    state: ClientState,
    hello: Option<Hello>,
}

struct PendingPair {
    conn_id: u64,
    client_id: String,
    client_name: String,
    client_public_sec1: [u8; 65],
    client_accept: Option<bool>,
    host_accept: Option<bool>,
    deadline: Instant,
}

pub enum EngineInput {
    Server(ServerEvent),
    Control(ControlCommand),
    Session(SessionNotification),
}

pub struct EngineConfig {
    pub options: Options,
    pub data_dir: PathBuf,
    pub host_name: String,
}

pub struct Engine {
    config: EngineConfig,
    settings: Settings,
    host_name: String,
    identity: Arc<HostIdentity>,
    trust: Arc<Mutex<TrustStore>>,
    factory: Arc<dyn PlatformFactory>,
    emitter: Emitter,
    server: Server,
    clients: HashMap<u64, ClientEntry>,
    pending_pair: Option<PendingPair>,
    active_session: Option<Session>,
    last_driver_installed: Option<bool>,
    last_driver_check: Instant,
    last_standby_ping: Instant,
    rx: mpsc::Receiver<EngineInput>,
    session_notify_tx: mpsc::Sender<SessionNotification>,
    shutdown_flag: Arc<AtomicBool>,
}

impl Engine {
    pub fn new(
        config: EngineConfig,
        factory: Arc<dyn PlatformFactory>,
        emitter: Emitter,
        shutdown_flag: Arc<AtomicBool>,
    ) -> Result<(Self, mpsc::Sender<ControlCommand>), String> {
        let identity = Arc::new(HostIdentity::load_or_create(&config.data_dir)?);
        let trust_store = TrustStore::load(&config.data_dir)?;
        let trust = Arc::new(Mutex::new(trust_store));

        let (mux_tx, mux_rx) = mpsc::channel::<EngineInput>();

        // Server event forwarder.
        let (srv_tx, srv_rx) = mpsc::channel::<ServerEvent>();
        {
            let tx = mux_tx.clone();
            let _ = std::thread::Builder::new()
                .name("mux-server".into())
                .spawn(move || {
                    while let Ok(ev) = srv_rx.recv() {
                        if tx.send(EngineInput::Server(ev)).is_err() {
                            break;
                        }
                    }
                });
        }

        // Control command forwarder.
        let (ctrl_tx, ctrl_rx) = mpsc::channel::<ControlCommand>();
        {
            let tx = mux_tx.clone();
            let _ = std::thread::Builder::new()
                .name("mux-control".into())
                .spawn(move || {
                    while let Ok(cmd) = ctrl_rx.recv() {
                        if tx.send(EngineInput::Control(cmd)).is_err() {
                            break;
                        }
                    }
                });
        }

        // Session notification forwarder.
        let (sess_tx, sess_rx) = mpsc::channel::<SessionNotification>();
        {
            let tx = mux_tx.clone();
            let _ = std::thread::Builder::new()
                .name("mux-session".into())
                .spawn(move || {
                    while let Ok(note) = sess_rx.recv() {
                        if tx.send(EngineInput::Session(note)).is_err() {
                            break;
                        }
                    }
                });
        }

        let server = Server::start(
            config.options.port,
            !config.options.no_bonjour,
            config.options.treat_loopback_as_wifi,
            Arc::clone(&identity),
            config.host_name.clone(),
            Arc::clone(&trust),
            srv_tx,
        )?;

        let settings = config.options.settings.clone();
        let host_name = config.host_name.clone();
        let now = Instant::now();

        let mut engine = Self {
            config,
            settings,
            host_name,
            identity,
            trust,
            factory,
            emitter,
            server,
            clients: HashMap::new(),
            pending_pair: None,
            active_session: None,
            last_driver_installed: None,
            last_driver_check: now,
            last_standby_ping: now,
            rx: mux_rx,
            session_notify_tx: sess_tx,
            shutdown_flag,
        };

        engine.emit_startup_events();
        Ok((engine, ctrl_tx))
    }

    pub fn bound_port(&self) -> u16 {
        self.server.port()
    }

    pub fn host_id(&self) -> &str {
        &self.identity.id
    }

    fn emit_startup_events(&mut self) {
        self.emitter.emit(json!({
            "event": "identity",
            "id": self.identity.id,
            "name": self.host_name,
        }));
        let trusted_ev = self
            .trust
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .event_payload();
        self.emitter.emit(trusted_ev);
        if let Some(msg) = self.factory.create_display().detach_stale() {
            slog!("[vdd] {}", msg);
        }
        self.emit_driver_status(true);
        self.emitter.emit(json!({
            "event": "ready",
            "port": self.server.port(),
            "service": self.host_name,
        }));
        slog!(
            "sidetab-engine ready on port {} (id {}, name '{}', fake_source={})",
            self.server.port(),
            self.identity.id,
            self.host_name,
            self.config.options.fake_source
        );
    }

    fn emit_driver_status(&mut self, force: bool) {
        let status = self.factory.create_display().check_driver();
        let changed = self.last_driver_installed != Some(status.installed);
        if force || changed || !status.installed {
            self.emitter.emit(json!({
                "event": "driver",
                "installed": status.installed,
                "url": status.url,
            }));
            if changed {
                slog!("[driver] {} (installed={})", status.detail, status.installed);
            }
        }
        self.last_driver_installed = Some(status.installed);
        self.last_driver_check = Instant::now();
    }

    pub fn run(mut self) {
        while !self.shutdown_flag.load(Ordering::Relaxed) {
            match self.rx.recv_timeout(Duration::from_millis(100)) {
                Ok(EngineInput::Server(ev)) => self.handle_server_event(ev),
                Ok(EngineInput::Control(cmd)) => {
                    if self.handle_control_command(cmd) {
                        break;
                    }
                }
                Ok(EngineInput::Session(note)) => self.handle_session_notification(note),
                Err(mpsc::RecvTimeoutError::Timeout) => {}
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
            }
            self.run_periodic_checks();
        }
        self.shutdown_cleanly();
    }

    fn run_periodic_checks(&mut self) {
        let now = Instant::now();

        // Expire pending Wi-Fi pairing request after 60 s.
        if let Some(ref p) = self.pending_pair {
            if now >= p.deadline {
                let expired = self.pending_pair.take().unwrap();
                self.finish_pair_reject(expired, "timed out");
            }
        }

        // Re-check driver status every 5 s while missing (mirrors macOS permissions timer).
        if self.last_driver_installed == Some(false)
            && now.duration_since(self.last_driver_check) >= Duration::from_secs(5)
        {
            self.emit_driver_status(false);
        }

        // Send 2 s keepalive PING to standby clients (pairing.md §5).
        if now.duration_since(self.last_standby_ping) >= Duration::from_secs(2) {
            self.last_standby_ping = now;
            for entry in self.clients.values() {
                if entry.state == ClientState::Standby {
                    let ts = entry.conn.now_micros().to_be_bytes().to_vec();
                    entry.conn.send(msg::HOST_PING, ts);
                }
            }
        }
    }

    fn handle_server_event(&mut self, event: ServerEvent) {
        match event {
            ServerEvent::Handshaken {
                conn,
                client_id,
                client_name,
                client_public_sec1,
                known,
                pair_code,
            } => {
                slog!(
                    "[engine] handshaken client {} ({}, id={}, known={}, loopback={})",
                    conn.peer,
                    client_name,
                    client_id,
                    known,
                    conn.is_loopback
                );
                let state = if known {
                    ClientState::PairedAwaitingHello
                } else {
                    ClientState::Unpaired
                };
                self.clients.insert(
                    conn.id,
                    ClientEntry {
                        conn,
                        client_id,
                        client_name,
                        client_public_sec1,
                        known,
                        authenticated: false,
                        pair_code,
                        state,
                        hello: None,
                    },
                );
            }
            ServerEvent::Authenticated { conn_id } => {
                let replace_info = if let Some(entry) = self.clients.get_mut(&conn_id) {
                    entry.authenticated = true;
                    if entry.known {
                        Some(entry.client_id.clone())
                    } else {
                        None
                    }
                } else {
                    None
                };
                if let Some(cid) = replace_info {
                    self.replace_existing_same_client(&cid, conn_id);
                }
            }
            ServerEvent::Message {
                conn_id,
                msg_type,
                payload,
            } => {
                self.handle_client_message(conn_id, msg_type, payload);
            }
            ServerEvent::Closed { conn_id, reason } => {
                self.handle_client_closed(conn_id, reason);
            }
        }
    }

    fn replace_existing_same_client(&mut self, client_id: &str, keep_conn_id: u64) {
        let old_ids: Vec<u64> = self
            .clients
            .iter()
            .filter(|(&id, e)| id != keep_conn_id && e.client_id == client_id)
            .map(|(&id, _)| id)
            .collect();

        for old_id in old_ids {
            if self.active_session.as_ref().map(|s| s.conn_id) == Some(old_id) {
                if let Some(mut sess) = self.active_session.take() {
                    sess.stop();
                }
            }
            if let Some(old) = self.clients.remove(&old_id) {
                slog!(
                    "[engine] replacing older connection {} for client {}",
                    old.conn.peer,
                    client_id
                );
                old.conn.close(Some("replaced"));
                if matches!(old.state, ClientState::Active | ClientState::Standby) {
                    self.emitter.emit(json!({
                        "event": "client",
                        "state": "disconnected",
                        "id": old.client_id,
                        "reason": "replaced",
                    }));
                }
            }
        }
    }

    fn handle_client_message(&mut self, conn_id: u64, msg_type: u8, payload: Vec<u8>) {
        let Some(known) = self.clients.get(&conn_id).map(|e| e.known) else {
            return;
        };

        // Allow PAIR_REQUEST / PAIR_CONFIRM even if host already knows this client
        // (e.g. client lost its local trust store and needs to re-pair).
        if msg_type == msg::PAIR_REQUEST {
            self.handle_pair_request(conn_id);
            return;
        }
        if msg_type == msg::PAIR_CONFIRM {
            self.handle_pair_confirm(conn_id, &payload);
            return;
        }

        if !known {
            if let Some(entry) = self.clients.get(&conn_id) {
                slog!(
                    "[engine] unpaired client {} sent 0x{:02x}; closing",
                    entry.conn.peer,
                    msg_type
                );
                entry.conn.close(Some("not paired"));
            }
            return;
        }

        match msg_type {
            msg::HELLO => self.handle_hello(conn_id, &payload),
            msg::ACTIVATE => self.handle_activate(conn_id, &payload),
            msg::POINTER
            | msg::SCROLL
            | msg::RIGHT_CLICK
            | msg::KEYFRAME_REQUEST
            | msg::PRESENTED_ACK => {
                if let Some(sess) = self.active_session.as_ref() {
                    if sess.conn_id == conn_id {
                        sess.handle_message(msg_type, &payload);
                    }
                }
            }
            // PRESENTED (telemetry) and any type a newer tablet adds: ignore, keep the link.
            _ => {}
        }
    }

    fn handle_pair_request(&mut self, conn_id: u64) {
        let Some((conn, client_id, client_name, pk, pair_code)) =
            self.clients.get(&conn_id).map(|e| {
                (
                    Arc::clone(&e.conn),
                    e.client_id.clone(),
                    e.client_name.clone(),
                    e.client_public_sec1,
                    e.pair_code.clone(),
                )
            })
        else {
            return;
        };

        // USB loopback auto-pairing (pairing.md §4 step 6).
        if conn.is_loopback {
            self.emitter.emit(json!({
                "event": "pairRequest",
                "id": client_id,
                "name": client_name,
                "code": pair_code,
                "transport": "usb",
                "auto": true,
            }));
            self.accept_pairing(conn_id, &client_id, &client_name, &pk, "usb auto-paired");
            return;
        }

        // Wi-Fi numeric comparison pairing: at most one open pairing request at a time.
        if let Some(ref open) = self.pending_pair {
            if open.conn_id != conn_id {
                conn.close(Some("busy pairing"));
                return;
            }
            return;
        }

        if let Some(entry) = self.clients.get_mut(&conn_id) {
            entry.state = ClientState::Pairing;
        }
        self.pending_pair = Some(PendingPair {
            conn_id,
            client_id: client_id.clone(),
            client_name: client_name.clone(),
            client_public_sec1: pk,
            client_accept: None,
            host_accept: None,
            deadline: Instant::now() + Duration::from_secs(60),
        });
        slog!(
            "[pairing] Wi-Fi pair request from {} (id={}): code {}",
            client_name,
            client_id,
            pair_code
        );
        self.emitter.emit(json!({
            "event": "pairRequest",
            "id": client_id,
            "name": client_name,
            "code": pair_code,
            "transport": "wifi",
            "auto": false,
        }));
    }

    fn handle_pair_confirm(&mut self, conn_id: u64, payload: &[u8]) {
        let Some(accept) = wire::parse_pair_confirm(payload) else {
            return;
        };
        if let Some(ref mut pending) = self.pending_pair {
            if pending.conn_id == conn_id {
                pending.client_accept = Some(accept);
                self.evaluate_pending_pair();
            }
        }
    }

    fn evaluate_pending_pair(&mut self) {
        let decision = match self.pending_pair.as_ref() {
            Some(p) if p.client_accept == Some(false) || p.host_accept == Some(false) => Some(false),
            Some(p) if p.client_accept == Some(true) && p.host_accept == Some(true) => Some(true),
            _ => None,
        };
        let Some(accepted) = decision else {
            return;
        };
        let pending = self.pending_pair.take().unwrap();
        if accepted {
            self.accept_pairing(
                pending.conn_id,
                &pending.client_id,
                &pending.client_name,
                &pending.client_public_sec1,
                "accepted",
            );
        } else {
            self.finish_pair_reject(pending, "declined");
        }
    }

    fn accept_pairing(
        &mut self,
        conn_id: u64,
        client_id: &str,
        client_name: &str,
        pk: &[u8; 65],
        reason: &str,
    ) {
        let trusted_ev = {
            let mut store = self.trust.lock().unwrap_or_else(|e| e.into_inner());
            if let Err(e) = store.upsert_client(client_name, pk) {
                slog!("[pairing] failed to save trusted.json: {}", e);
                self.emitter
                    .emit(json!({ "event": "error", "message": e }));
            }
            store.event_payload()
        };

        if let Some(entry) = self.clients.get_mut(&conn_id) {
            entry.known = true;
            entry.state = ClientState::PairedAwaitingHello;
            entry
                .conn
                .send(msg::PAIR_RESULT, wire::pair_result_payload(true, reason));
        }

        self.emitter.emit(json!({
            "event": "pairDone",
            "id": client_id,
            "name": client_name,
            "accept": true,
            "reason": reason,
        }));
        self.emitter.emit(trusted_ev);

        self.replace_existing_same_client(client_id, conn_id);
    }

    fn finish_pair_reject(&mut self, pending: PendingPair, reason: &str) {
        if let Some(entry) = self.clients.get(&pending.conn_id) {
            entry
                .conn
                .send(msg::PAIR_RESULT, wire::pair_result_payload(false, reason));
            entry.conn.close(Some(reason));
        }
        self.emitter.emit(json!({
            "event": "pairDone",
            "id": pending.client_id,
            "name": pending.client_name,
            "accept": false,
            "reason": reason,
        }));
    }

    fn handle_hello(&mut self, conn_id: u64, payload: &[u8]) {
        let Some(hello) = Hello::parse(payload) else {
            if let Some(entry) = self.clients.get(&conn_id) {
                slog!("[engine] invalid HELLO from {}", entry.conn.peer);
                entry.conn.close(Some("invalid hello"));
            }
            return;
        };

        let client_id = match self.clients.get_mut(&conn_id) {
            Some(entry) => {
                entry.hello = Some(hello.clone());
                entry.client_id.clone()
            }
            None => return,
        };

        // Update lastSeen in trusted.json.
        let updated_trusted = {
            let mut store = self.trust.lock().unwrap_or_else(|e| e.into_inner());
            if store
                .touch_last_seen(&client_id, Some(&hello.device))
                .unwrap_or(false)
            {
                Some(store.event_payload())
            } else {
                None
            }
        };
        if let Some(ev) = updated_trusted {
            self.emitter.emit(ev);
        }

        if hello.active {
            self.activate_client(conn_id);
        } else {
            self.set_client_standby(conn_id);
        }
    }

    fn handle_activate(&mut self, conn_id: u64, payload: &[u8]) {
        let Some(active) = wire::parse_activate(payload) else {
            return;
        };
        if active {
            if self.active_session.as_ref().map(|s| s.conn_id) == Some(conn_id) {
                return;
            }
            self.activate_client(conn_id);
        } else if self.active_session.as_ref().map(|s| s.conn_id) == Some(conn_id) {
            if let Some(mut sess) = self.active_session.take() {
                sess.stop();
            }
            self.set_client_standby(conn_id);
        }
    }

    fn activate_client(&mut self, conn_id: u64) {
        let Some((conn, hello)) = self
            .clients
            .get(&conn_id)
            .and_then(|e| e.hello.clone().map(|h| (Arc::clone(&e.conn), h)))
        else {
            return;
        };

        // If another client is currently active, move it to standby with DEACTIVATED (0x89).
        if let Some(mut prev_sess) = self.active_session.take() {
            let prev_id = prev_sess.conn_id;
            prev_sess.stop();
            if prev_id != conn_id {
                if let Some(prev_entry) = self.clients.get_mut(&prev_id) {
                    prev_entry.conn.send(
                        msg::DEACTIVATED,
                        wire::deactivated_payload("another tablet took over"),
                    );
                    prev_entry.state = ClientState::Standby;
                    self.emit_client_standby(prev_id);
                }
            }
        }

        if let Some(entry) = self.clients.get_mut(&conn_id) {
            entry.state = ClientState::Active;
        }

        let session = Session::start(
            conn,
            hello,
            self.settings.clone(),
            self.host_name.clone(),
            self.config.options.software_encoder,
            Arc::clone(&self.factory),
            self.emitter.clone(),
            self.session_notify_tx.clone(),
        );
        let mode = session.stream_mode.clone();
        let fps = session.stream_fps;
        self.active_session = Some(session);
        self.emit_client_connected(conn_id, &mode, fps);
    }

    fn set_client_standby(&mut self, conn_id: u64) {
        if let Some(entry) = self.clients.get_mut(&conn_id) {
            entry.state = ClientState::Standby;
        }
        self.emit_client_standby(conn_id);
    }

    fn emit_client_connected(&self, conn_id: u64, mode: &StreamMode, fps: u32) {
        let Some(entry) = self.clients.get(&conn_id) else {
            return;
        };
        let Some(hello) = entry.hello.as_ref() else {
            return;
        };
        self.emitter.emit(json!({
            "event": "client",
            "state": "connected",
            "id": entry.client_id,
            "device": hello.device,
            "peer": entry.conn.peer,
            "transport": if entry.conn.is_loopback { "usb" } else { "wifi" },
            "widthPx": hello.width_px,
            "heightPx": hello.height_px,
            "streamWidthPx": mode.width_px,
            "streamHeightPx": mode.height_px,
            "tilesX": mode.tiles_x,
            "tilesY": mode.tiles_y,
            "fps": fps,
        }));
    }

    fn emit_client_standby(&self, conn_id: u64) {
        let Some(entry) = self.clients.get(&conn_id) else {
            return;
        };
        let device = entry
            .hello
            .as_ref()
            .map(|h| h.device.as_str())
            .unwrap_or(&entry.client_name);
        let mut obj = json!({
            "event": "client",
            "state": "standby",
            "id": entry.client_id,
            "device": device,
            "peer": entry.conn.peer,
            "transport": if entry.conn.is_loopback { "usb" } else { "wifi" },
        });
        if let Some(hello) = entry.hello.as_ref() {
            if let Value::Object(ref mut map) = obj {
                map.insert("widthPx".into(), json!(hello.width_px));
                map.insert("heightPx".into(), json!(hello.height_px));
            }
        }
        self.emitter.emit(obj);
    }

    fn handle_client_closed(&mut self, conn_id: u64, reason: String) {
        if self.pending_pair.as_ref().map(|p| p.conn_id) == Some(conn_id) {
            let pending = self.pending_pair.take().unwrap();
            self.emitter.emit(json!({
                "event": "pairDone",
                "id": pending.client_id,
                "name": pending.client_name,
                "accept": false,
                "reason": "connection closed",
            }));
        }

        if self.active_session.as_ref().map(|s| s.conn_id) == Some(conn_id) {
            if let Some(mut sess) = self.active_session.take() {
                sess.stop();
            }
        }

        if let Some(entry) = self.clients.remove(&conn_id) {
            slog!("[engine] client {} closed: {}", entry.conn.peer, reason);
            if matches!(entry.state, ClientState::Active | ClientState::Standby) {
                self.emitter.emit(json!({
                    "event": "client",
                    "state": "disconnected",
                    "id": entry.client_id,
                    "reason": reason,
                }));
            }
        }
    }

    fn handle_session_notification(&mut self, note: SessionNotification) {
        match note {
            SessionNotification::ScaleChanged(scale) => {
                self.settings.scale = scale;
            }
            SessionNotification::StreamChanged { conn_id, mode, fps } => {
                if self.active_session.as_ref().map(|s| s.conn_id) == Some(conn_id) {
                    self.emit_client_connected(conn_id, &mode, fps);
                }
            }
            SessionNotification::Failed { conn_id, reason } => {
                if self.active_session.as_ref().map(|s| s.conn_id) == Some(conn_id) {
                    if let Some(mut sess) = self.active_session.take() {
                        sess.stop();
                    }
                    if let Some(entry) = self.clients.get(&conn_id) {
                        entry.conn.close(Some(&reason));
                    }
                }
            }
        }
    }

    /// Returns `true` if the engine should quit.
    fn handle_control_command(&mut self, cmd: ControlCommand) -> bool {
        match cmd {
            ControlCommand::Configure {
                scale,
                fps,
                bitrate_mbps,
                position,
                prefer,
                idle_refresh,
                lossless,
            } => {
                let old = self.settings.clone();
                if let Some(s) = scale {
                    if (1.0..=4.0).contains(&s) {
                        self.settings.scale = s;
                    }
                }
                if let Some(f) = fps {
                    if (10..=120).contains(&f) {
                        self.settings.fps = f;
                    }
                }
                if let Some(b) = bitrate_mbps {
                    if (1.0..=200.0).contains(&b) {
                        self.settings.bitrate_mbps = b;
                    }
                }
                if let Some(pos) = position {
                    let norm = pos.to_ascii_lowercase();
                    if matches!(norm.as_str(), "auto" | "left" | "right") {
                        self.settings.position = norm;
                    }
                }
                if let Some(pref) = prefer {
                    let norm = pref.to_ascii_lowercase();
                    if matches!(norm.as_str(), "sharpness" | "smoothness") {
                        self.settings.prefer = norm;
                    }
                }
                if let Some(ir) = idle_refresh {
                    self.settings.idle_refresh = ir;
                }
                if let Some(ll) = lossless {
                    self.settings.lossless = ll;
                }
                if self.settings != old {
                    if let Some(sess) = self.active_session.as_ref() {
                        sess.reconfigure(self.settings.clone());
                    }
                }
                false
            }
            ControlCommand::Disconnect => {
                if let Some(mut sess) = self.active_session.take() {
                    let cid = sess.conn_id;
                    sess.stop();
                    if let Some(entry) = self.clients.get(&cid) {
                        entry.conn.close(Some("disconnected by host"));
                    }
                }
                false
            }
            ControlCommand::Pair { id, accept } => {
                if let Some(ref mut pending) = self.pending_pair {
                    if pending.client_id == id {
                        pending.host_accept = Some(accept);
                        self.evaluate_pending_pair();
                    }
                }
                false
            }
            ControlCommand::Forget { id } => {
                let trusted_ev = {
                    let mut store = self.trust.lock().unwrap_or_else(|e| e.into_inner());
                    let _ = store.remove(&id);
                    store.event_payload()
                };
                self.emitter.emit(trusted_ev);

                if self.pending_pair.as_ref().map(|p| p.client_id.as_str()) == Some(id.as_str()) {
                    let pending = self.pending_pair.take().unwrap();
                    self.finish_pair_reject(pending, "unpaired");
                }

                let matching: Vec<u64> = self
                    .clients
                    .iter()
                    .filter(|(_, e)| e.client_id == id)
                    .map(|(&cid, _)| cid)
                    .collect();
                for cid in matching {
                    if self.active_session.as_ref().map(|s| s.conn_id) == Some(cid) {
                        if let Some(mut sess) = self.active_session.take() {
                            sess.stop();
                        }
                    }
                    if let Some(entry) = self.clients.get(&cid) {
                        entry.conn.close(Some("unpaired"));
                    }
                }
                false
            }
            ControlCommand::Rename { name } => {
                self.host_name = name.clone();
                self.server.update_host_name(&name);
                self.emitter.emit(json!({
                    "event": "identity",
                    "id": self.identity.id,
                    "name": self.host_name,
                }));
                false
            }
            ControlCommand::Quit | ControlCommand::Eof => true,
        }
    }

    fn shutdown_cleanly(&mut self) {
        slog!("[engine] shutting down");
        if let Some(mut sess) = self.active_session.take() {
            sess.stop();
        }
        for (_, entry) in self.clients.drain() {
            entry.conn.close(None);
        }
        self.server.stop();
    }
}
