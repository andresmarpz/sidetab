use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::{IpAddr, Shutdown, SocketAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use mdns_sd::{ServiceDaemon, ServiceInfo};

use crate::crypto::{
    parse_client_hello, perform_host_handshake, version_mismatch_hello, ClientHelloError,
    FrameCipher, PairSecrets, MAX_HANDSHAKE_PAYLOAD,
};
use crate::identity::{HostIdentity, TrustStore};
use crate::limiter::HandshakeLimiter;
use crate::slog;
use crate::wire::{self, msg, MAX_INCOMING_PAYLOAD};

pub enum ServerEvent {
    Handshaken {
        conn: Arc<ClientConn>,
        client_id: String,
        client_name: String,
        client_public_sec1: [u8; 65],
        known: bool,
        secrets: PairSecrets,
    },
    Outdated {
        peer_ip: IpAddr,
        name: String,
        protocol: i64,
    },
    /// Emitted once per connection upon decrypting the first authenticated encrypted frame.
    Authenticated {
        conn_id: u64,
    },
    Message {
        conn_id: u64,
        msg_type: u8,
        payload: Vec<u8>,
    },
    Closed {
        conn_id: u64,
        reason: String,
    },
}

enum OutboundItem {
    Single {
        msg_type: u8,
        payload: Vec<u8>,
        count_as_frame: bool,
        est_bytes: usize,
    },
    VideoFrame {
        msg_type: u8,
        dirty: Option<Vec<u8>>,
        frame: Vec<u8>,
        est_bytes: usize,
    },
    TileSet {
        dirty: Option<Vec<u8>>,
        tiles: Vec<Vec<u8>>,
        est_bytes: usize,
    },
    Close {
        bye_reason: Option<String>,
    },
}

pub struct ClientConn {
    pub id: u64,
    pub peer: String,
    pub is_loopback: bool,
    tx: mpsc::Sender<OutboundItem>,
    stream_for_shutdown: Mutex<Option<TcpStream>>,
    closed: AtomicBool,
    pending_frames: AtomicUsize,
    pending_bytes: AtomicUsize,
    latest_rtt_tenths_ms: AtomicU64,
    clock_origin: Instant,
}

impl ClientConn {
    pub fn backlog(&self) -> (usize, usize) {
        (
            self.pending_frames.load(Ordering::Relaxed),
            self.pending_bytes.load(Ordering::Relaxed),
        )
    }

    pub fn latest_rtt_ms(&self) -> f64 {
        self.latest_rtt_tenths_ms.load(Ordering::Relaxed) as f64 / 10.0
    }

    pub fn now_micros(&self) -> u64 {
        self.clock_origin.elapsed().as_micros() as u64
    }

    pub fn record_pong(&self, payload: &[u8]) {
        if payload.len() < 8 {
            return;
        }
        let sent = u64::from_be_bytes(payload[..8].try_into().unwrap());
        let now = self.now_micros();
        if sent > 0 && now > sent && (now - sent) < 5_000_000 {
            let tenths = (now - sent) / 100;
            self.latest_rtt_tenths_ms.store(tenths, Ordering::Relaxed);
        }
    }

    pub fn send(&self, msg_type: u8, payload: Vec<u8>) {
        if self.closed.load(Ordering::Relaxed) {
            return;
        }
        let est = payload.len() + 21;
        self.pending_bytes.fetch_add(est, Ordering::Relaxed);
        if self
            .tx
            .send(OutboundItem::Single {
                msg_type,
                payload,
                count_as_frame: false,
                est_bytes: est,
            })
            .is_err()
        {
            self.pending_bytes.fetch_sub(est, Ordering::Relaxed);
        }
    }

    pub fn send_frame(&self, frame: Vec<u8>, dirty: Option<Vec<u8>>) {
        self.send_video_frame(msg::FRAME, frame, dirty);
    }

    /// Sends one video access unit (FRAME / SCALED_FRAME) with its DIRTY batched in one item.
    pub fn send_video_frame(&self, msg_type: u8, frame: Vec<u8>, dirty: Option<Vec<u8>>) {
        if self.closed.load(Ordering::Relaxed) {
            return;
        }
        let est = frame.len() + 21 + dirty.as_ref().map(|d| d.len() + 21).unwrap_or(0);
        self.pending_bytes.fetch_add(est, Ordering::Relaxed);
        self.pending_frames.fetch_add(1, Ordering::Relaxed);
        if self
            .tx
            .send(OutboundItem::VideoFrame {
                msg_type,
                dirty,
                frame,
                est_bytes: est,
            })
            .is_err()
        {
            self.pending_bytes.fetch_sub(est, Ordering::Relaxed);
            self.pending_frames.fetch_sub(1, Ordering::Relaxed);
        }
    }

    pub fn send_tiles(&self, tiles: Vec<Vec<u8>>, dirty: Option<Vec<u8>>) {
        if tiles.is_empty() || self.closed.load(Ordering::Relaxed) {
            return;
        }
        let est: usize = tiles.iter().map(|t| t.len() + 21).sum::<usize>()
            + dirty.as_ref().map(|d| d.len() + 21).unwrap_or(0);
        self.pending_bytes.fetch_add(est, Ordering::Relaxed);
        self.pending_frames.fetch_add(1, Ordering::Relaxed);
        if self
            .tx
            .send(OutboundItem::TileSet {
                dirty,
                tiles,
                est_bytes: est,
            })
            .is_err()
        {
            self.pending_bytes.fetch_sub(est, Ordering::Relaxed);
            self.pending_frames.fetch_sub(1, Ordering::Relaxed);
        }
    }

    pub fn close(&self, bye_reason: Option<&str>) {
        if self.closed.swap(true, Ordering::SeqCst) {
            return;
        }
        if let Some(reason) = bye_reason {
            let _ = self.tx.send(OutboundItem::Close {
                bye_reason: Some(reason.to_string()),
            });
        } else {
            let _ = self.tx.send(OutboundItem::Close { bye_reason: None });
            self.shutdown_socket_now();
        }
    }

    fn shutdown_socket_now(&self) {
        if let Some(stream) = self
            .stream_for_shutdown
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .as_ref()
        {
            let _ = stream.shutdown(Shutdown::Both);
        }
    }
}

pub struct Server {
    port: u16,
    stop: Arc<AtomicBool>,
    listener_addr: SocketAddr,
    accept_handle: Option<thread::JoinHandle<()>>,
    mdns: Option<MdnsAdvertiser>,
    host_name: Arc<Mutex<String>>,
    host_id: String,
    advertise: bool,
}

impl Server {
    #[allow(clippy::too_many_arguments)]
    pub fn start(
        port: u16,
        advertise: bool,
        treat_loopback_as_wifi: bool,
        host_identity: Arc<HostIdentity>,
        host_name: String,
        trust_store: Arc<Mutex<TrustStore>>,
        limiter: Arc<Mutex<HandshakeLimiter>>,
        event_tx: mpsc::Sender<ServerEvent>,
    ) -> Result<Self, String> {
        let listener = TcpListener::bind(("0.0.0.0", port))
            .map_err(|e| format!("could not bind TCP port {}: {}", port, e))?;
        let bound_addr = listener
            .local_addr()
            .map_err(|e| format!("could not read local_addr: {}", e))?;
        let actual_port = bound_addr.port();
        listener
            .set_nonblocking(true)
            .map_err(|e| format!("set_nonblocking failed: {}", e))?;

        let mdns = if advertise {
            match MdnsAdvertiser::start(&host_identity.id, &host_name, actual_port) {
                Ok(m) => Some(m),
                Err(e) => {
                    slog!("[server] mDNS advertise unavailable: {}", e);
                    None
                }
            }
        } else {
            None
        };

        let stop = Arc::new(AtomicBool::new(false));
        let host_name_arc = Arc::new(Mutex::new(host_name));
        let next_conn_id = Arc::new(AtomicU64::new(1));

        let accept_handle = {
            let stop = Arc::clone(&stop);
            let host_name = Arc::clone(&host_name_arc);
            let host_id_arc = Arc::clone(&host_identity);
            let trust = Arc::clone(&trust_store);
            let limiter = Arc::clone(&limiter);
            let ev_tx = event_tx.clone();
            let next_id = Arc::clone(&next_conn_id);
            thread::Builder::new()
                .name("tcp-accept".into())
                .spawn(move || {
                    while !stop.load(Ordering::Relaxed) {
                        match listener.accept() {
                            Ok((stream, addr)) => {
                                let conn_id = next_id.fetch_add(1, Ordering::Relaxed);
                                let _ = stream.set_nonblocking(false);
                                let _ = stream.set_nodelay(true);
                                let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
                                let host_id_clone = Arc::clone(&host_id_arc);
                                let host_name_clone = Arc::clone(&host_name);
                                let trust_clone = Arc::clone(&trust);
                                let limiter_clone = Arc::clone(&limiter);
                                let ev_clone = ev_tx.clone();
                                let _ = thread::Builder::new()
                                    .name(format!("client-read-{}", conn_id))
                                    .spawn(move || {
                                        handle_client_connection(
                                            conn_id,
                                            stream,
                                            addr,
                                            treat_loopback_as_wifi,
                                            host_id_clone,
                                            host_name_clone,
                                            trust_clone,
                                            limiter_clone,
                                            ev_clone,
                                        );
                                    });
                            }
                            Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                                thread::sleep(Duration::from_millis(20));
                            }
                            Err(e) => {
                                if !stop.load(Ordering::Relaxed) {
                                    slog!("[server] accept error: {}", e);
                                    thread::sleep(Duration::from_millis(100));
                                }
                            }
                        }
                    }
                })
                .map_err(|e| format!("could not spawn accept thread: {}", e))?
        };

        Ok(Self {
            port: actual_port,
            stop,
            listener_addr: bound_addr,
            accept_handle: Some(accept_handle),
            mdns,
            host_name: host_name_arc,
            host_id: host_identity.id.clone(),
            advertise,
        })
    }

    pub fn port(&self) -> u16 {
        self.port
    }

    pub fn update_host_name(&mut self, new_name: &str) {
        *self.host_name.lock().unwrap_or_else(|e| e.into_inner()) = new_name.to_string();
        if self.advertise {
            if let Some(m) = self.mdns.as_mut() {
                if let Err(e) = m.update_name(&self.host_id, new_name, self.port) {
                    slog!("[server] could not re-advertise mDNS name: {}", e);
                }
            }
        }
    }

    pub fn stop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        let _ = TcpStream::connect_timeout(
            &SocketAddr::from(([127, 0, 0, 1], self.listener_addr.port())),
            Duration::from_millis(100),
        );
        if let Some(h) = self.accept_handle.take() {
            let _ = h.join();
        }
        if let Some(mut m) = self.mdns.take() {
            m.shutdown();
        }
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        self.stop();
    }
}

fn is_loopback_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => v4.is_loopback(),
        IpAddr::V6(v6) => {
            v6.is_loopback() || v6.to_ipv4_mapped().map(|v4| v4.is_loopback()).unwrap_or(false)
        }
    }
}

fn read_exact_or_eof(stream: &mut TcpStream, buf: &mut [u8]) -> Result<(), String> {
    let mut read = 0;
    while read < buf.len() {
        match stream.read(&mut buf[read..]) {
            Ok(0) => return Err("connection closed".to_string()),
            Ok(n) => read += n,
            Err(ref e)
                if e.kind() == std::io::ErrorKind::WouldBlock
                    || e.kind() == std::io::ErrorKind::TimedOut =>
            {
                return Err("timeout".to_string());
            }
            Err(e) => return Err(format!("read error: {}", e)),
        }
    }
    Ok(())
}

fn write_cleartext(stream: &mut TcpStream, msg_type: u8, payload: &[u8]) {
    let frame = wire::encode_cleartext_frame(msg_type, payload);
    let _ = stream.write_all(&frame);
    let _ = stream.flush();
}

fn log_limited(ip: IpAddr) {
    use std::collections::HashMap;
    use std::sync::OnceLock;
    static LAST_LOGGED: OnceLock<Mutex<HashMap<IpAddr, Instant>>> = OnceLock::new();
    let map = LAST_LOGGED.get_or_init(|| Mutex::new(HashMap::new()));
    let mut map = map.lock().unwrap_or_else(|e| e.into_inner());
    let now = Instant::now();
    let log_now = match map.get(&ip) {
        Some(last) => now.duration_since(*last) >= Duration::from_secs(1),
        None => true,
    };
    if log_now {
        map.insert(ip, now);
        slog!("limited unknown handshake from {}", ip);
    }
}

#[allow(clippy::too_many_arguments)]
fn handle_client_connection(
    conn_id: u64,
    mut read_stream: TcpStream,
    addr: SocketAddr,
    treat_loopback_as_wifi: bool,
    host_identity: Arc<HostIdentity>,
    host_name: Arc<Mutex<String>>,
    trust_store: Arc<Mutex<TrustStore>>,
    limiter: Arc<Mutex<HandshakeLimiter>>,
    event_tx: mpsc::Sender<ServerEvent>,
) {
    let peer = addr.to_string();
    let is_loopback = !treat_loopback_as_wifi && is_loopback_ip(addr.ip());

    // Step 1: Read cleartext CLIENT_HELLO (0x10) with 10s handshake timeout.
    let mut header = [0u8; 5];
    if let Err(e) = read_exact_or_eof(&mut read_stream, &mut header) {
        slog!("[server] {} handshake header failed: {}", peer, e);
        return;
    }
    let first_type = header[0];
    let first_len = u32::from_be_bytes(header[1..5].try_into().unwrap()) as usize;
    if first_type != msg::CLIENT_HELLO || first_len == 0 || first_len > MAX_HANDSHAKE_PAYLOAD {
        slog!(
            "[server] {} expected CLIENT_HELLO (0x10), got 0x{:02x} len {}",
            peer,
            first_type,
            first_len
        );
        return;
    }
    let mut ch_payload = vec![0u8; first_len];
    if let Err(e) = read_exact_or_eof(&mut read_stream, &mut ch_payload) {
        slog!("[server] {} handshake payload failed: {}", peer, e);
        return;
    }

    let current_host_name = host_name.lock().unwrap_or_else(|e| e.into_inner()).clone();

    let parsed = match parse_client_hello(&ch_payload) {
        Ok(parsed) => parsed,
        Err(ClientHelloError::Invalid(reason)) => {
            slog!("[server] {} invalid CLIENT_HELLO: {}", peer, reason);
            write_cleartext(
                &mut read_stream,
                msg::BYE,
                &wire::cleartext_bye_payload("invalid handshake"),
            );
            return;
        }
        Err(ClientHelloError::Outdated { protocol, name }) => {
            let reply = version_mismatch_hello(&host_identity, &current_host_name);
            write_cleartext(&mut read_stream, msg::HOST_HELLO, &reply);
            let _ = read_stream.shutdown(Shutdown::Write);
            thread::sleep(Duration::from_millis(50));
            let _ = event_tx.send(ServerEvent::Outdated {
                peer_ip: addr.ip(),
                name,
                protocol,
            });
            return;
        }
    };

    let known = trust_store
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .is_trusted_pubkey(&parsed.public_sec1);
    if !known
        && !limiter
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .allow(addr.ip(), Instant::now())
    {
        log_limited(addr.ip());
        write_cleartext(
            &mut read_stream,
            msg::BYE,
            &wire::cleartext_bye_payload("too many pairing attempts"),
        );
        return;
    }

    let hs = match perform_host_handshake(&host_identity, &current_host_name, &parsed) {
        Ok(hs) => hs,
        Err(e) => {
            slog!("[server] {} handshake rejected: {}", peer, e);
            return;
        }
    };

    // Step 2: Send cleartext HOST_HELLO (0x90) synchronously before switching to AES-256-GCM.
    let hh_frame = wire::encode_cleartext_frame(msg::HOST_HELLO, &hs.host_hello_bytes);
    if let Err(e) = read_stream.write_all(&hh_frame) {
        slog!("[server] {} failed to write HOST_HELLO: {}", peer, e);
        return;
    }
    let _ = read_stream.flush();

    // Remove handshake timeout for normal idle standby / streaming reads.
    let _ = read_stream.set_read_timeout(None);

    let Ok(write_stream) = read_stream.try_clone() else {
        slog!("[server] {} failed to clone socket", peer);
        return;
    };
    let Ok(shutdown_stream) = read_stream.try_clone() else {
        slog!("[server] {} failed to clone shutdown socket", peer);
        return;
    };

    let (tx, rx) = mpsc::channel::<OutboundItem>();
    let conn = Arc::new(ClientConn {
        id: conn_id,
        peer: peer.clone(),
        is_loopback,
        tx,
        stream_for_shutdown: Mutex::new(Some(shutdown_stream)),
        closed: AtomicBool::new(false),
        pending_frames: AtomicUsize::new(0),
        pending_bytes: AtomicUsize::new(0),
        latest_rtt_tenths_ms: AtomicU64::new(0),
        clock_origin: Instant::now(),
    });

    // Spawn encrypted writer thread.
    let writer_conn = Arc::clone(&conn);
    let mut send_cipher = FrameCipher::new(&hs.keys.k_h2c);
    let _ = thread::Builder::new()
        .name(format!("client-write-{}", conn_id))
        .spawn(move || {
            run_encrypted_writer(write_stream, writer_conn, rx, &mut send_cipher);
        });

    // HOST_CONFIRM is the host's first encrypted frame, always counter 0.
    conn.send(msg::HOST_CONFIRM, wire::host_confirm_payload(known));

    let _ = event_tx.send(ServerEvent::Handshaken {
        conn: Arc::clone(&conn),
        client_id: hs.client_id,
        client_name: hs.client_name,
        client_public_sec1: hs.client_public_sec1,
        known,
        secrets: hs.secrets,
    });

    // Step 3: Read AES-256-GCM encrypted frames until EOF or error.
    let mut recv_cipher = FrameCipher::new(&hs.keys.k_c2h);
    let mut authenticated_sent = false;
    let close_reason: String;

    loop {
        let mut hdr = [0u8; 5];
        if let Err(e) = read_exact_or_eof(&mut read_stream, &mut hdr) {
            close_reason = e;
            break;
        }
        let msg_type = hdr[0];
        let enc_len = u32::from_be_bytes(hdr[1..5].try_into().unwrap()) as usize;
        if enc_len < 16 || enc_len > MAX_INCOMING_PAYLOAD + 16 {
            // Invalid encrypted frame length is fatal: close without BYE.
            close_reason = format!("invalid encrypted frame length {}", enc_len);
            conn.close(None);
            break;
        }
        let mut enc_buf = vec![0u8; enc_len];
        if let Err(e) = read_exact_or_eof(&mut read_stream, &mut enc_buf) {
            close_reason = e;
            break;
        }
        let plaintext = match recv_cipher.open_frame(hdr, &enc_buf) {
            Ok(pt) => pt,
            Err(e) => {
                // Auth failure is fatal: close immediately without BYE (pairing.md §3).
                slog!("[server] {} fatal crypto error: {}", peer, e);
                close_reason = e;
                conn.close(None);
                break;
            }
        };

        if !authenticated_sent {
            authenticated_sent = true;
            let _ = event_tx.send(ServerEvent::Authenticated { conn_id });
        }

        if msg_type == msg::PING {
            conn.send(msg::HOST_PONG, plaintext);
            continue;
        }
        if msg_type == msg::PONG {
            conn.record_pong(&plaintext);
            continue;
        }

        if event_tx
            .send(ServerEvent::Message {
                conn_id,
                msg_type,
                payload: plaintext,
            })
            .is_err()
        {
            close_reason = "engine stopped".to_string();
            break;
        }
    }

    conn.close(None);
    let _ = event_tx.send(ServerEvent::Closed {
        conn_id,
        reason: close_reason,
    });
}

fn run_encrypted_writer(
    mut stream: TcpStream,
    conn: Arc<ClientConn>,
    rx: mpsc::Receiver<OutboundItem>,
    cipher: &mut FrameCipher,
) {
    let mut batch: Vec<u8> = Vec::with_capacity(256 * 1024);

    let seal_into = |cipher: &mut FrameCipher,
                     buf: &mut Vec<u8>,
                     msg_type: u8,
                     payload: &[u8]|
     -> Result<(), String> {
        let frame = cipher.seal_frame(msg_type, payload)?;
        buf.extend_from_slice(&frame);
        Ok(())
    };

    while let Ok(item) = rx.recv() {
        match item {
            OutboundItem::Single {
                msg_type,
                payload,
                count_as_frame,
                est_bytes,
            } => {
                batch.clear();
                let res = seal_into(cipher, &mut batch, msg_type, &payload)
                    .and_then(|_| stream.write_all(&batch).map_err(|e| format!("write failed: {}", e)));
                conn.pending_bytes.fetch_sub(est_bytes, Ordering::Relaxed);
                if count_as_frame {
                    conn.pending_frames.fetch_sub(1, Ordering::Relaxed);
                }
                if res.is_err() {
                    break;
                }
            }
            OutboundItem::VideoFrame {
                msg_type,
                dirty,
                frame,
                est_bytes,
            } => {
                let write_start = std::time::Instant::now();
                batch.clear();
                let res = (|| -> Result<(), String> {
                    if let Some(d) = dirty.as_deref() {
                        seal_into(cipher, &mut batch, msg::DIRTY, d)?;
                    }
                    seal_into(cipher, &mut batch, msg_type, &frame)?;
                    stream
                        .write_all(&batch)
                        .map_err(|e| format!("write failed: {}", e))
                })();
                crate::perf::since("send.write", write_start);
                conn.pending_bytes.fetch_sub(est_bytes, Ordering::Relaxed);
                conn.pending_frames.fetch_sub(1, Ordering::Relaxed);
                if res.is_err() {
                    break;
                }
            }
            OutboundItem::TileSet {
                dirty,
                tiles,
                est_bytes,
            } => {
                let write_start = std::time::Instant::now();
                batch.clear();
                let res = (|| -> Result<(), String> {
                    if let Some(d) = dirty.as_deref() {
                        seal_into(cipher, &mut batch, msg::DIRTY, d)?;
                    }
                    for tile in &tiles {
                        seal_into(cipher, &mut batch, msg::TILE, tile)?;
                    }
                    stream
                        .write_all(&batch)
                        .map_err(|e| format!("write failed: {}", e))
                })();
                crate::perf::since("send.write", write_start);
                conn.pending_bytes.fetch_sub(est_bytes, Ordering::Relaxed);
                conn.pending_frames.fetch_sub(1, Ordering::Relaxed);
                if res.is_err() {
                    break;
                }
            }
            OutboundItem::Close { bye_reason } => {
                if let Some(reason) = bye_reason {
                    let payload = wire::bye_payload(&reason);
                    batch.clear();
                    if seal_into(cipher, &mut batch, msg::BYE, &payload).is_ok() {
                        let _ = stream.write_all(&batch);
                        let _ = stream.flush();
                    }
                }
                break;
            }
        }
    }

    conn.closed.store(true, Ordering::SeqCst);
    let _ = stream.shutdown(Shutdown::Both);
}

struct MdnsAdvertiser {
    daemon: ServiceDaemon,
    fullname: String,
}

impl MdnsAdvertiser {
    fn start(host_id: &str, display_name: &str, port: u16) -> Result<Self, String> {
        let daemon = ServiceDaemon::new().map_err(|e| format!("mdns ServiceDaemon::new: {}", e))?;
        let fullname = Self::register(&daemon, host_id, display_name, port)?;
        Ok(Self { daemon, fullname })
    }

    fn register(
        daemon: &ServiceDaemon,
        host_id: &str,
        display_name: &str,
        port: u16,
    ) -> Result<String, String> {
        let mut props = HashMap::new();
        props.insert("id".to_string(), host_id.to_string());
        props.insert("name".to_string(), display_name.to_string());
        props.insert("os".to_string(), "windows".to_string());
        props.insert("proto".to_string(), "3".to_string());

        let host_label: String = display_name
            .chars()
            .filter(|c| c.is_ascii_alphanumeric() || *c == '-')
            .take(48)
            .collect();
        let hostname = if host_label.is_empty() {
            "sidetab-windows.local.".to_string()
        } else {
            format!("{}.local.", host_label)
        };

        let info = ServiceInfo::new("_sidetab._tcp.local.", display_name, &hostname, (), port, props)
            .map_err(|e| format!("ServiceInfo::new: {}", e))?
            .enable_addr_auto();
        let fullname = info.get_fullname().to_string();
        daemon
            .register(info)
            .map_err(|e| format!("mdns register failed: {}", e))?;
        Ok(fullname)
    }

    fn update_name(
        &mut self,
        host_id: &str,
        display_name: &str,
        port: u16,
    ) -> Result<(), String> {
        let _ = self.daemon.unregister(&self.fullname);
        self.fullname = Self::register(&self.daemon, host_id, display_name, port)?;
        Ok(())
    }

    fn shutdown(&mut self) {
        let _ = self.daemon.unregister(&self.fullname);
        let _ = self.daemon.shutdown();
    }
}
