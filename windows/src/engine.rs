use std::collections::HashMap;
use std::net::IpAddr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

use rand::rngs::OsRng;
use rand::RngCore;
use serde_json::{json, Value};

use crate::cli::{Options, Settings};
use crate::control::{ControlCommand, Emitter};
use crate::crypto::{self, PairSecrets};
use crate::identity::{HostIdentity, TrustStore};
use crate::limiter::HandshakeLimiter;
use crate::pair_qr::{self, ActiveQrToken, QR_MAX_FAILED_ATTEMPTS};
use crate::platform::PlatformFactory;
use crate::server::{ClientConn, Server, ServerEvent};
use crate::session::{Session, SessionNotification};
use crate::slog;
use crate::wire::{self, msg, Hello, PairMethod, StreamMode};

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
    secrets: Option<PairSecrets>,
    revealed: bool,
    revealed_nonce: Option<[u8; 32]>,
    state: ClientState,
    hello: Option<Hello>,
}

struct PendingPair {
    conn_id: u64,
    client_id: String,
    client_name: String,
    client_public_sec1: [u8; 65],
    method: PairMethod,
    /// Kept for state-machine parity with the spec; never logged.
    #[allow(dead_code)]
    code: Option<String>,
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
    active_qr_token: Option<ActiveQrToken>,
    outdated_last: HashMap<IpAddr, Instant>,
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

        let limiter = Arc::new(Mutex::new(if config.options.relaxed_handshake_limit {
            HandshakeLimiter::relaxed()
        } else {
            HandshakeLimiter::new()
        }));

        let server = Server::start(
            config.options.port,
            !config.options.no_bonjour,
            config.options.treat_loopback_as_wifi,
            Arc::clone(&identity),
            config.host_name.clone(),
            Arc::clone(&trust),
            limiter,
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
            active_qr_token: None,
            outdated_last: HashMap::new(),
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

        // Expire pending pairing request after 60 s.
        if let Some(ref p) = self.pending_pair {
            if now >= p.deadline {
                let expired = self.pending_pair.take().unwrap();
                self.finish_pair_reject(expired, "timed out");
            }
        }

        // Expire the single-use QR token on its TTL.
        if let Some(token) = self.active_qr_token.as_ref() {
            if now >= token.expires_at {
                self.active_qr_token = None;
                self.emitter
                    .emit(json!({ "event": "pairQR", "expired": true, "reason": "timed out" }));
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
                secrets,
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
                        secrets: Some(secrets),
                        revealed: false,
                        revealed_nonce: None,
                        state,
                        hello: None,
                    },
                );
            }
            ServerEvent::Outdated {
                peer_ip,
                name,
                protocol,
            } => {
                let now = Instant::now();
                let may_emit = match self.outdated_last.get(&peer_ip) {
                    Some(last) => now.duration_since(*last) >= Duration::from_secs(10),
                    None => true,
                };
                if may_emit {
                    self.outdated_last.insert(peer_ip, now);
                    slog!("outdated client {} (protocol {})", name, protocol);
                    self.emitter.emit(json!({
                        "event": "outdatedClient",
                        "name": name,
                        "protocol": protocol,
                    }));
                }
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
            // §4: a PAIR_REQUEST on a session that is already running (standby/active) closes without BYE.
            if let Some(entry) = self.clients.get(&conn_id) {
                if matches!(entry.state, ClientState::Standby | ClientState::Active) {
                    slog!("[pairing] PAIR_REQUEST on a running session from {}", entry.conn.peer);
                    entry.conn.close(None);
                    return;
                }
            }
            self.handle_pair_request(conn_id, &payload);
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

    fn handle_pair_request(&mut self, conn_id: u64, payload: &[u8]) {
        let Some(request) = self.revealed_pair_request(conn_id, payload) else {
            return;
        };
        match request.method {
            PairMethod::Code => self.handle_code_pair_request(conn_id),
            PairMethod::Usb => self.handle_usb_pair_request(conn_id),
            PairMethod::Qr => {
                if let Some(proof) = request.token_proof {
                    self.handle_qr_pair_request(conn_id, proof);
                }
            }
        }
    }

    /// Parses the request, checks the commit in constant time, and marks the connection revealed.
    fn revealed_pair_request(&mut self, conn_id: u64, payload: &[u8]) -> Option<wire::PairRequest> {
        let request = match wire::parse_pair_request(payload) {
            Some(request) => request,
            None => {
                if let Some(entry) = self.clients.get(&conn_id) {
                    slog!("[pairing] invalid PAIR_REQUEST from {}", entry.conn.peer);
                    entry.conn.close(None);
                }
                return None;
            }
        };

        let entry = self.clients.get_mut(&conn_id)?;
        if entry.revealed {
            entry.conn.close(None);
            return None;
        }
        let Some(secrets) = entry.secrets.as_ref() else {
            entry.conn.close(None);
            return None;
        };
        let expected = crypto::commit(
            &secrets.client_static,
            &secrets.client_ephemeral,
            &request.nonce,
        );
        if !crypto::ct_eq(&expected, &secrets.commit) {
            slog!("[pairing] PAIR_REQUEST commit mismatch from {}", entry.conn.peer);
            entry.conn.close(None);
            return None;
        }

        entry.revealed = true;
        entry.revealed_nonce = Some(request.nonce);
        Some(request)
    }

    fn claim_pairing_slot(&mut self, conn_id: u64) -> bool {
        let Some(client_id) = self.clients.get(&conn_id).map(|e| e.client_id.clone()) else {
            return false;
        };
        if let Some(pending) = self.pending_pair.as_ref() {
            if pending.conn_id == conn_id {
                return true;
            }
            if pending.client_id != client_id {
                if let Some(entry) = self.clients.get(&conn_id) {
                    entry.conn.close(Some("busy pairing"));
                }
                return false;
            }
        }
        if let Some(old) = self.pending_pair.take() {
            self.finish_pair_reject(old, "replaced");
        }
        true
    }

    fn handle_code_pair_request(&mut self, conn_id: u64) {
        if !self.claim_pairing_slot(conn_id) {
            return;
        }
        let Some(entry) = self.clients.get(&conn_id) else {
            return;
        };
        let Some(secrets) = entry.secrets.as_ref() else {
            return;
        };
        let Some(client_nonce) = entry.revealed_nonce else {
            return;
        };
        let code = crypto::pair_code(&secrets.prk, &client_nonce, &secrets.host_nonce);
        let client_id = entry.client_id.clone();
        let client_name = entry.client_name.clone();
        let public_sec1 = entry.client_public_sec1;
        let transport = if entry.conn.is_loopback { "usb" } else { "wifi" };

        self.pending_pair = Some(PendingPair {
            conn_id,
            client_id: client_id.clone(),
            client_name: client_name.clone(),
            client_public_sec1: public_sec1,
            method: PairMethod::Code,
            code: Some(code.clone()),
            client_accept: None,
            host_accept: None,
            deadline: Instant::now() + Duration::from_secs(60),
        });
        if let Some(entry) = self.clients.get_mut(&conn_id) {
            entry.state = ClientState::Pairing;
        }
        slog!(
            "[pairing] code pair request from {} (id={}, transport={})",
            client_name,
            client_id,
            transport
        );
        self.emitter.emit(json!({
            "event": "pairRequest",
            "id": client_id,
            "name": client_name,
            "code": code,
            "transport": transport,
        }));
    }

    fn handle_usb_pair_request(&mut self, conn_id: u64) {
        let Some(is_loopback) = self.clients.get(&conn_id).map(|e| e.conn.is_loopback) else {
            return;
        };
        if !is_loopback {
            if let Some(entry) = self.clients.get(&conn_id) {
                slog!(
                    "[pairing] refused usb pairing from non-loopback {}",
                    entry.conn.peer
                );
                entry.conn.send(
                    msg::PAIR_RESULT,
                    wire::pair_result_payload(false, "usb pairing is only allowed over usb"),
                );
                entry
                    .conn
                    .close(Some("usb pairing is only allowed over usb"));
            }
            return;
        }
        if !self.claim_pairing_slot(conn_id) {
            return;
        }
        let Some(entry) = self.clients.get(&conn_id) else {
            return;
        };
        let client_id = entry.client_id.clone();
        let client_name = entry.client_name.clone();
        let public_sec1 = entry.client_public_sec1;

        self.pending_pair = Some(PendingPair {
            conn_id,
            client_id: client_id.clone(),
            client_name: client_name.clone(),
            client_public_sec1: public_sec1,
            method: PairMethod::Usb,
            code: None,
            client_accept: Some(true),
            host_accept: None,
            deadline: Instant::now() + Duration::from_secs(60),
        });
        if let Some(entry) = self.clients.get_mut(&conn_id) {
            entry.state = ClientState::Pairing;
        }
        slog!(
            "[pairing] usb pair request from {} (id={})",
            client_name,
            client_id
        );
        self.emitter.emit(json!({
            "event": "usbPairRequest",
            "id": client_id,
            "name": client_name,
        }));
    }

    fn handle_qr_pair_request(&mut self, conn_id: u64, proof: [u8; 32]) {
        let Some(transcript) = self
            .clients
            .get(&conn_id)
            .and_then(|e| e.secrets.as_ref().map(|s| s.transcript))
        else {
            return;
        };

        let now = Instant::now();
        let Some(token) = self.active_qr_token.as_ref() else {
            self.reject_qr(conn_id, "qr code expired or invalid");
            return;
        };
        if now >= token.expires_at {
            self.active_qr_token = None;
            self.emitter
                .emit(json!({ "event": "pairQR", "expired": true, "reason": "timed out" }));
            self.reject_qr(conn_id, "qr code expired or invalid");
            return;
        }

        let expected = crypto::qr_token_proof(&token.token, &transcript);
        if !crypto::ct_eq(&expected, &proof) {
            let failed = {
                let token = self.active_qr_token.as_mut().expect("active token");
                token.failed_attempts += 1;
                token.failed_attempts
            };
            if failed >= QR_MAX_FAILED_ATTEMPTS {
                self.active_qr_token = None;
                self.emitter.emit(json!({
                    "event": "pairQR",
                    "expired": true,
                    "reason": "too many failed attempts",
                }));
            }
            self.reject_qr(conn_id, "qr code expired or invalid");
            return;
        }

        // Single use: the token dies before the trust record is written.
        self.active_qr_token = None;

        let Some(entry) = self.clients.get(&conn_id) else {
            return;
        };
        let client_id = entry.client_id.clone();
        let client_name = entry.client_name.clone();
        let public_sec1 = entry.client_public_sec1;

        if self
            .pending_pair
            .as_ref()
            .map(|p| p.client_id == client_id)
            .unwrap_or(false)
        {
            let old = self.pending_pair.take().unwrap();
            self.finish_pair_reject(old, "replaced");
        }

        self.replace_existing_same_client(&client_id, conn_id);
        self.complete_pair_accept(
            conn_id,
            &client_id,
            &client_name,
            &public_sec1,
            "qr",
            PairMethod::Qr,
        );
    }

    fn reject_qr(&mut self, conn_id: u64, reason: &str) {
        if let Some(entry) = self.clients.get(&conn_id) {
            entry
                .conn
                .send(msg::PAIR_RESULT, wire::pair_result_payload(false, reason));
            entry.conn.close(Some(reason));
        }
    }

    fn handle_pair_confirm(&mut self, conn_id: u64, payload: &[u8]) {
        let matches_pending = self
            .pending_pair
            .as_ref()
            .map(|p| p.conn_id == conn_id)
            .unwrap_or(false);
        if !matches_pending {
            if let Some(entry) = self.clients.get(&conn_id) {
                if entry.state == ClientState::Unpaired {
                    entry.conn.close(Some("not paired"));
                }
            }
            return;
        }

        let Some(accept) = wire::parse_pair_confirm(payload) else {
            let pending = self.pending_pair.take().unwrap();
            self.finish_pair_reject(pending, "invalid confirmation");
            return;
        };
        let Some(method) = self.pending_pair.as_ref().map(|p| p.method) else {
            return;
        };
        match method {
            PairMethod::Usb => {
                if !accept {
                    let pending = self.pending_pair.take().unwrap();
                    self.finish_pair_reject(pending, "declined by tablet");
                }
            }
            PairMethod::Code => {
                if let Some(pending) = self.pending_pair.as_mut() {
                    pending.client_accept = Some(accept);
                }
                self.evaluate_pending_pair();
            }
            PairMethod::Qr => {}
        }
    }

    fn evaluate_pending_pair(&mut self) {
        let reason = match self.pending_pair.as_ref() {
            Some(p) if p.client_accept == Some(false) => "declined by tablet",
            Some(p) if p.host_accept == Some(false) => "declined by host",
            Some(p) if p.client_accept == Some(true) && p.host_accept == Some(true) => "accepted",
            _ => return,
        };
        let pending = self.pending_pair.take().unwrap();
        if reason == "accepted" {
            self.complete_pair_accept(
                pending.conn_id,
                &pending.client_id,
                &pending.client_name,
                &pending.client_public_sec1,
                "accepted",
                pending.method,
            );
        } else {
            self.finish_pair_reject(pending, reason);
        }
    }

    fn complete_pair_accept(
        &mut self,
        conn_id: u64,
        client_id: &str,
        client_name: &str,
        pk: &[u8; 65],
        reason: &str,
        method: PairMethod,
    ) {
        let trusted_ev = {
            let mut store = self.trust.lock().unwrap_or_else(|e| e.into_inner());
            match store.upsert_client(client_name, pk) {
                Ok(_) => store.event_payload(),
                Err(e) => {
                    drop(store);
                    slog!("[pairing] failed to save trusted.json: {}", e);
                    self.emitter.emit(json!({ "event": "error", "message": e }));
                    if let Some(entry) = self.clients.get(&conn_id) {
                        entry.conn.send(
                            msg::PAIR_RESULT,
                            wire::pair_result_payload(false, "storage error"),
                        );
                        entry.conn.close(Some("storage error"));
                    }
                    self.emitter.emit(json!({
                        "event": "pairDone",
                        "id": client_id,
                        "name": client_name,
                        "accept": false,
                        "reason": "storage error",
                        "method": method.as_str(),
                    }));
                    return;
                }
            }
        };

        self.replace_existing_same_client(client_id, conn_id);
        if let Some(entry) = self.clients.get_mut(&conn_id) {
            entry.known = true;
            entry.state = ClientState::PairedAwaitingHello;
            // §5.1.4: pairing secrets (prk, nonces, transcript) are cleared once pairing is over.
            entry.secrets = None;
        }
        self.emitter.emit(trusted_ev);
        self.emitter.emit(json!({
            "event": "pairDone",
            "id": client_id,
            "name": client_name,
            "accept": true,
            "reason": reason,
            "method": method.as_str(),
        }));
        if let Some(entry) = self.clients.get(&conn_id) {
            entry
                .conn
                .send(msg::PAIR_RESULT, wire::pair_result_payload(true, reason));
        }
    }

    fn finish_pair_reject(&mut self, pending: PendingPair, reason: &str) {
        self.emitter.emit(json!({
            "event": "pairDone",
            "id": pending.client_id,
            "name": pending.client_name,
            "accept": false,
            "reason": reason,
            "method": pending.method.as_str(),
        }));
        if let Some(entry) = self.clients.get(&pending.conn_id) {
            entry
                .conn
                .send(msg::PAIR_RESULT, wire::pair_result_payload(false, reason));
            entry.conn.close(Some(reason));
        }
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
                "reason": "disconnected",
                "method": pending.method.as_str(),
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
                dynamic_resolution,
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
                if let Some(dr) = dynamic_resolution {
                    self.settings.dynamic_resolution = dr;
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
                match self.pending_pair.as_ref().map(|p| (p.client_id.clone(), p.method)) {
                    Some((pending_id, method)) if pending_id == id => match method {
                        PairMethod::Usb => {
                            let pending = self.pending_pair.take().unwrap();
                            if accept {
                                self.complete_pair_accept(
                                    pending.conn_id,
                                    &pending.client_id,
                                    &pending.client_name,
                                    &pending.client_public_sec1,
                                    "accepted",
                                    PairMethod::Usb,
                                );
                            } else {
                                self.finish_pair_reject(pending, "declined by host");
                            }
                        }
                        PairMethod::Code => {
                            if let Some(pending) = self.pending_pair.as_mut() {
                                pending.host_accept = Some(accept);
                            }
                            self.evaluate_pending_pair();
                        }
                        PairMethod::Qr => {}
                    },
                    _ => {
                        slog!("[pairing] pair command for {} ignored: no open request", id);
                    }
                }
                false
            }
            ControlCommand::PairQr => {
                self.handle_pair_qr_command();
                false
            }
            ControlCommand::CancelPairQr => {
                self.active_qr_token = None;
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

    fn handle_pair_qr_command(&mut self) {
        self.active_qr_token = None;

        let port = self.server.port();
        if port == 0 {
            self.emitter.emit(json!({
                "event": "pairQR",
                "error": "Server is still starting. Try again in a moment.",
            }));
            return;
        }
        let addresses = pair_qr::lan_addresses(self.config.options.treat_loopback_as_wifi);
        if addresses.is_empty() {
            self.emitter.emit(json!({
                "event": "pairQR",
                "error": "No local network address found. Connect to Wi-Fi or Ethernet and try again.",
            }));
            return;
        }

        let mut token = [0u8; 16];
        OsRng.fill_bytes(&mut token);
        let ttl_seconds = self.config.options.qr_ttl_seconds;
        let uri = pair_qr::build_pair_uri(
            &self.identity.id,
            &self.host_name,
            &addresses,
            port,
            &token,
        );
        self.active_qr_token = Some(ActiveQrToken {
            token,
            expires_at: Instant::now() + Duration::from_secs(ttl_seconds),
            failed_attempts: 0,
        });
        slog!(
            "[pairing] generated QR pairing token (ttl {}s, {} address(es))",
            ttl_seconds,
            addresses.len()
        );
        self.emitter.emit(json!({
            "event": "pairQR",
            "uri": uri,
            "addresses": addresses,
            "port": port,
            "ttlSec": ttl_seconds,
        }));
    }

    fn shutdown_cleanly(&mut self) {
        slog!("[engine] shutting down");
        if let Some(pending) = self.pending_pair.take() {
            self.emitter.emit(json!({
                "event": "pairDone",
                "id": pending.client_id,
                "name": pending.client_name,
                "accept": false,
                "reason": "pairing cancelled",
                "method": pending.method.as_str(),
            }));
            if let Some(entry) = self.clients.get(&pending.conn_id) {
                entry.conn.send(
                    msg::PAIR_RESULT,
                    wire::pair_result_payload(false, "pairing cancelled"),
                );
                entry.conn.close(Some("pairing cancelled"));
            }
        }
        self.active_qr_token = None;
        if let Some(mut sess) = self.active_session.take() {
            sess.stop();
        }
        for (_, entry) in self.clients.drain() {
            entry.conn.close(None);
        }
        self.server.stop();
    }
}
