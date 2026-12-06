use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::process::{Command, Stdio};
use std::sync::atomic::AtomicBool;
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::{Duration, Instant};

use base64::engine::general_purpose::{STANDARD as B64, URL_SAFE_NO_PAD};
use base64::Engine as _;
use p256::SecretKey;
use rand::rngs::OsRng;
use rand::RngCore;
use serde_json::{json, Value};

use sidetab_engine::cli::Options;
use sidetab_engine::control::{ControlCommand, Emitter};
use sidetab_engine::crypto::{self, derive_client_keys, ClientHello, FrameCipher, HostHello};
use sidetab_engine::engine::{Engine, EngineConfig};
use sidetab_engine::fake_source::{STATIC_PROBE_A, STATIC_PROBE_B};
use sidetab_engine::h264::nal_types;
use sidetab_engine::identity::{parse_sec1_public_key, public_key_to_sec1, HostIdentity};
use sidetab_engine::platform::PlatformFactory;
use sidetab_engine::wire::{encode_cleartext_frame, msg};

type ControlTx = mpsc::Sender<ControlCommand>;
type EventRx = mpsc::Receiver<Value>;

struct TestClient {
    stream: TcpStream,
    send_cipher: FrameCipher,
    recv_cipher: FrameCipher,
    host_hello: HostHello,
    client_nonce: [u8; 32],
    transcript: [u8; 32],
    pair_code: String,
    known: bool,
    identity: HostIdentity,
}

impl TestClient {
    fn connect_with_identity(port: u16, name: &str, identity: HostIdentity) -> Self {
        let mut stream = TcpStream::connect(("127.0.0.1", port)).expect("connect TCP");
        stream.set_nodelay(true).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();

        let eph_sk = SecretKey::random(&mut OsRng);
        let eph_sec1 = public_key_to_sec1(&eph_sk.public_key());
        let mut client_nonce = [0u8; 32];
        OsRng.fill_bytes(&mut client_nonce);
        let commit = crypto::commit(&identity.public_sec1, &eph_sec1, &client_nonce);
        let ch = ClientHello {
            protocol: 3,
            id: identity.id.clone(),
            name: name.to_string(),
            public_key: identity.public_b64.clone(),
            ephemeral: B64.encode(eph_sec1),
            commit: B64.encode(commit),
        };
        let ch_bytes = serde_json::to_vec(&ch).unwrap();
        stream
            .write_all(&encode_cleartext_frame(msg::CLIENT_HELLO, &ch_bytes))
            .unwrap();

        let mut hdr = [0u8; 5];
        stream.read_exact(&mut hdr).expect("read HOST_HELLO header");
        assert_eq!(hdr[0], msg::HOST_HELLO, "expected cleartext HOST_HELLO");
        let len = u32::from_be_bytes(hdr[1..5].try_into().unwrap()) as usize;
        let mut hh_bytes = vec![0u8; len];
        stream.read_exact(&mut hh_bytes).expect("read HOST_HELLO");
        let host_hello: HostHello = serde_json::from_slice(&hh_bytes).unwrap();
        assert_eq!(host_hello.protocol, 3);
        assert_eq!(host_hello.os, "windows");
        assert!(host_hello.error.is_none());

        let host_nonce_bytes = B64.decode(&host_hello.nonce).expect("host nonce b64");
        let host_nonce: [u8; 32] = host_nonce_bytes.try_into().expect("32-byte host nonce");

        let (host_static_pk, _) = parse_sec1_public_key(&host_hello.public_key).unwrap();
        let (host_eph_pk, _) = parse_sec1_public_key(&host_hello.ephemeral).unwrap();
        let keys = derive_client_keys(
            &identity.secret,
            &eph_sk,
            &host_static_pk,
            &host_eph_pk,
            &ch_bytes,
            &hh_bytes,
            &client_nonce,
            &host_nonce,
        )
        .unwrap();

        let mut recv_cipher = FrameCipher::new(&keys.keys.k_h2c);
        let (t, p) = read_frame(&mut stream, &mut recv_cipher).expect("HOST_CONFIRM");
        assert_eq!(t, msg::HOST_CONFIRM);
        let confirm: Value = serde_json::from_slice(&p).unwrap();
        let known = confirm["known"].as_bool().expect("known is a boolean");

        Self {
            stream,
            send_cipher: FrameCipher::new(&keys.keys.k_c2h),
            recv_cipher,
            host_hello,
            client_nonce,
            transcript: keys.keys.transcript,
            pair_code: keys.pair_code,
            known,
            identity,
        }
    }

    fn connect(port: u16, name: &str) -> Self {
        let identity = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        Self::connect_with_identity(port, name, identity)
    }

    fn send_enc(&mut self, msg_type: u8, payload: &[u8]) {
        let frame = self.send_cipher.seal_frame(msg_type, payload).unwrap();
        self.stream.write_all(&frame).unwrap();
    }

    fn recv_enc(&mut self) -> Result<(u8, Vec<u8>), std::io::Error> {
        read_frame(&mut self.stream, &mut self.recv_cipher)
    }

    fn pair_request(&mut self, method: &str, token_proof: Option<[u8; 32]>) {
        let mut payload = json!({
            "method": method,
            "nonce": B64.encode(self.client_nonce),
        });
        if let Some(proof) = token_proof {
            payload["tokenProof"] = json!(URL_SAFE_NO_PAD.encode(proof));
        }
        self.pair_request_raw(payload.to_string().as_bytes());
    }

    fn pair_request_raw(&mut self, payload: &[u8]) {
        self.send_enc(msg::PAIR_REQUEST, payload);
    }

    fn pair_usb(&mut self, rx: &EventRx, tx: &ControlTx) {
        self.pair_request("usb", None);
        let event = wait_event(rx, "usbPairRequest", Duration::from_secs(5));
        assert_eq!(event["id"], json!(self.identity.id));
        tx.send(ControlCommand::Pair {
            id: self.identity.id.clone(),
            accept: true,
        })
        .unwrap();
        self.expect_pair_result(true, "accepted");
    }

    fn expect_pair_result(&mut self, accept: bool, reason: &str) {
        for _ in 0..30 {
            let (t, p) = self.recv_enc().expect("PAIR_RESULT");
            if t == msg::HOST_PING {
                self.send_enc(msg::PONG, &p);
                continue;
            }
            assert_eq!(t, msg::PAIR_RESULT, "expected PAIR_RESULT");
            let v: Value = serde_json::from_slice(&p).unwrap();
            assert_eq!(v["accept"], json!(accept));
            assert_eq!(v["reason"], json!(reason));
            return;
        }
        panic!("no PAIR_RESULT accept={} reason={}", accept, reason);
    }

    fn expect_bye(&mut self, reason: &str) {
        for _ in 0..30 {
            let (t, p) = self.recv_enc().expect("frame before BYE");
            if t == msg::HOST_PING {
                self.send_enc(msg::PONG, &p);
                continue;
            }
            assert_eq!(t, msg::BYE, "expected BYE");
            let v: Value = serde_json::from_slice(&p).unwrap();
            assert_eq!(v["reason"], json!(reason));
            return;
        }
        panic!("no BYE {}", reason);
    }

    fn expect_closed_without_bye(&mut self) {
        self.stream
            .set_read_timeout(Some(Duration::from_secs(2)))
            .unwrap();
        let mut buf = [0u8; 5];
        match self.stream.read(&mut buf) {
            Ok(0) => {}
            Ok(n) => panic!("expected EOF without BYE, read {} bytes", n),
            Err(ref e)
                if e.kind() == std::io::ErrorKind::WouldBlock
                    || e.kind() == std::io::ErrorKind::TimedOut =>
            {
                panic!("connection stayed open; expected close without BYE")
            }
            Err(_) => {}
        }
    }

    fn send_hello(&mut self, device: &str, active: bool) {
        let hello = json!({
            "protocol": 3,
            "device": device,
            "widthPx": 1280,
            "heightPx": 800,
            "active": active,
        });
        self.send_enc(msg::HELLO, hello.to_string().as_bytes());
    }
}

fn read_frame(
    stream: &mut TcpStream,
    cipher: &mut FrameCipher,
) -> Result<(u8, Vec<u8>), std::io::Error> {
    let mut hdr = [0u8; 5];
    stream.read_exact(&mut hdr)?;
    let len = u32::from_be_bytes(hdr[1..5].try_into().unwrap()) as usize;
    let mut buf = vec![0u8; len];
    stream.read_exact(&mut buf)?;
    let plaintext = cipher
        .open_frame(hdr, &buf)
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
    Ok((hdr[0], plaintext))
}

fn wait_event(rx: &EventRx, name: &str, timeout: Duration) -> Value {
    wait_event_where(rx, name, |_| true, timeout)
}

fn wait_event_where(
    rx: &EventRx,
    name: &str,
    predicate: impl Fn(&Value) -> bool,
    timeout: Duration,
) -> Value {
    let deadline = Instant::now() + timeout;
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        match rx.recv_timeout(left) {
            Ok(event) if event["event"] == name && predicate(&event) => return event,
            Ok(_) => {}
            Err(_) => panic!("timed out waiting for event {}", name),
        }
    }
}

fn assert_no_event(rx: &EventRx, name: &str, timeout: Duration) {
    let deadline = Instant::now() + timeout;
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return;
        }
        match rx.recv_timeout(left) {
            Ok(event) => assert_ne!(event["event"], name, "unexpected {} event", name),
            Err(_) => return,
        }
    }
}

fn uri_token(uri: &str) -> [u8; 16] {
    let token = uri
        .split("&t=")
        .nth(1)
        .expect("QR URI token parameter");
    URL_SAFE_NO_PAD
        .decode(token.trim())
        .expect("base64url token")
        .try_into()
        .expect("16-byte QR token")
}

fn request_pair_qr(rx: &EventRx, tx: &ControlTx) -> (String, Vec<String>, u16, u64) {
    tx.send(ControlCommand::PairQr).unwrap();
    let event = wait_event_where(
        rx,
        "pairQR",
        |ev| ev.get("uri").is_some(),
        Duration::from_secs(5),
    );
    let uri = event["uri"].as_str().expect("uri").to_string();
    let addresses: Vec<String> = event["addresses"]
        .as_array()
        .expect("addresses")
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    let port = event["port"].as_u64().expect("port") as u16;
    let ttl = event["ttlSec"].as_u64().expect("ttlSec");
    (uri, addresses, port, ttl)
}

fn test_factory() -> Arc<dyn PlatformFactory> {
    #[cfg(windows)]
    {
        Arc::new(sidetab_engine::win::WindowsPlatformFactory { fake_source: true })
    }
    #[cfg(not(windows))]
    {
        Arc::new(sidetab_engine::fake_source::HostFakePlatformFactory)
    }
}

fn spawn_test_engine(
    data_dir: std::path::PathBuf,
    treat_loopback_as_wifi: bool,
) -> (u16, ControlTx, EventRx, thread::JoinHandle<()>) {
    spawn_test_engine_with(data_dir, |opts| {
        opts.treat_loopback_as_wifi = treat_loopback_as_wifi;
    })
}

fn spawn_test_engine_with(
    data_dir: std::path::PathBuf,
    configure: impl FnOnce(&mut Options),
) -> (u16, ControlTx, EventRx, thread::JoinHandle<()>) {
    let mut opts = Options {
        port: 0,
        no_bonjour: true,
        fake_source: true,
        software_encoder: true,
        data_dir: Some(data_dir.clone()),
        relaxed_handshake_limit: true,
        ..Options::default()
    };
    configure(&mut opts);

    let shutdown = Arc::new(AtomicBool::new(false));
    let (emitter, rx) = Emitter::channel();
    let (engine, ctrl_tx) = Engine::new(
        EngineConfig {
            options: opts,
            data_dir,
            host_name: "TestWinHost".to_string(),
        },
        test_factory(),
        emitter,
        shutdown,
    )
    .expect("start engine");
    let port = engine.bound_port();
    let handle = thread::spawn(move || engine.run());
    (port, ctrl_tx, rx, handle)
}

fn shutdown(tx: &ControlTx, handle: thread::JoinHandle<()>) {
    let _ = tx.send(ControlCommand::Quit);
    handle.join().unwrap();
}

fn temp_dir(tag: &str) -> std::path::PathBuf {
    std::env::temp_dir().join(format!(
        "sidetab-e2e-{}-{}-{}",
        tag,
        std::process::id(),
        rand::random::<u32>()
    ))
}

fn raw_client_hello(identity: &HostIdentity, name: &str) -> Vec<u8> {
    let eph_sk = SecretKey::random(&mut OsRng);
    let eph_sec1 = public_key_to_sec1(&eph_sk.public_key());
    let mut nonce = [0u8; 32];
    OsRng.fill_bytes(&mut nonce);
    serde_json::to_vec(&ClientHello {
        protocol: 3,
        id: identity.id.clone(),
        name: name.to_string(),
        public_key: identity.public_b64.clone(),
        ephemeral: B64.encode(eph_sec1),
        commit: B64.encode(crypto::commit(&identity.public_sec1, &eph_sec1, &nonce)),
    })
    .unwrap()
}

#[test]
fn v3_usb_one_click_pairing_tiles_stills_dirty_and_reconnect() {
    let dir = temp_dir("usb");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), false);

    // 1. An unpaired client sending HELLO directly is rejected with BYE "not paired".
    {
        let mut c = TestClient::connect(port, "UnpairedTab");
        assert!(!c.known);
        c.send_hello("UnpairedTab", true);
        c.expect_bye("not paired");
    }

    // 2. One-click USB pairing, then the 2x2 tiled stream, stills, DIRTY and KEYFRAME_REQUEST.
    let saved_secret = SecretKey::random(&mut OsRng);
    {
        let mut c = TestClient::connect_with_identity(
            port,
            "TabA1",
            HostIdentity::from_secret(saved_secret.clone()),
        );
        assert!(!c.known);
        c.pair_request("usb", None);

        let event = wait_event(&rx, "usbPairRequest", Duration::from_secs(5));
        assert_eq!(event["id"], json!(c.identity.id));
        assert_eq!(event["name"], json!("TabA1"));
        assert!(
            event.get("code").is_none(),
            "usbPairRequest must not carry a code"
        );
        ctrl_tx
            .send(ControlCommand::Pair {
                id: c.identity.id.clone(),
                accept: true,
            })
            .unwrap();
        c.expect_pair_result(true, "accepted");

        let done = wait_event(&rx, "pairDone", Duration::from_secs(5));
        assert_eq!(done["accept"], json!(true));
        assert_eq!(done["method"], json!("usb"));
        assert_eq!(done["reason"], json!("accepted"));

        let hello = json!({
            "protocol": 3,
            "device": "TabA1",
            "widthPx": 1280,
            "heightPx": 800,
            "densityDpi": 240,
            "maxFps": 60,
            "active": true,
            "stills": ["png"],
            "modes": [
                {"widthPx": 1280, "heightPx": 800, "maxFps": 60, "tilesX": 2, "tilesY": 2}
            ]
        });
        c.send_enc(msg::HELLO, hello.to_string().as_bytes());

        let (t, p) = c.recv_enc().expect("CONFIG");
        assert_eq!(t, msg::CONFIG);
        let cfg: Value = serde_json::from_slice(&p).unwrap();
        assert_eq!(cfg["protocol"], json!(3));
        assert_eq!(cfg["widthPx"], json!(1280));
        assert_eq!(cfg["heightPx"], json!(800));
        assert_eq!(cfg["tilesX"], json!(2));
        assert_eq!(cfg["tilesY"], json!(2));

        // Send a client PING and verify HOST_PONG echoes exact bytes.
        let ping_bytes = 123456789u64.to_be_bytes();
        c.send_enc(msg::PING, &ping_bytes);

        let start = Instant::now();
        let mut got_pong = false;
        let mut full_sets = 0u32;
        let mut partial_sets = 0u32;
        let mut first_set_checked = false;
        let mut prev_set_pts: Option<u64> = None;
        let mut cur_pts: Option<u64> = None;
        let mut cur_mask = 0u8;
        let mut cur_indices: Vec<u8> = Vec::new();
        let mut cur_all_key = true;
        let mut cur_all_sps_pps = true;
        let mut pending_dirty_pts: Option<u64> = None;
        let mut still_count = 0u32;
        let mut dirty_count = 0u32;
        let mut probe_a_verified = false;
        let mut probe_b_verified = false;
        let mut kr_sent_at: Option<Instant> = None;
        let mut kr_satisfied = false;

        c.stream
            .set_read_timeout(Some(Duration::from_millis(200)))
            .unwrap();

        while start.elapsed() < Duration::from_secs(3) {
            if kr_sent_at.is_none() && start.elapsed() >= Duration::from_millis(700) {
                c.send_enc(msg::KEYFRAME_REQUEST, b"");
                kr_sent_at = Some(Instant::now());
            }
            let (t, p) = match c.recv_enc() {
                Ok(v) => v,
                Err(e)
                    if e.kind() == std::io::ErrorKind::WouldBlock
                        || e.kind() == std::io::ErrorKind::TimedOut =>
                {
                    continue;
                }
                Err(e) => panic!("unexpected read error: {}", e),
            };

            if pending_dirty_pts.is_some() {
                assert_eq!(t, msg::TILE, "DIRTY must immediately precede TILE set");
            }

            match t {
                msg::HOST_PONG => {
                    assert_eq!(p, ping_bytes);
                    got_pong = true;
                }
                msg::HOST_PING => {
                    c.send_enc(msg::PONG, &p);
                }
                msg::DIRTY => {
                    assert!(cur_pts.is_none(), "DIRTY must not interleave inside a TILE set");
                    assert!(p.len() >= 10);
                    let d_pts = u64::from_be_bytes(p[0..8].try_into().unwrap());
                    let count = u16::from_be_bytes(p[8..10].try_into().unwrap()) as usize;
                    assert!(count > 0 && p.len() == 10 + count * 8);
                    for i in 0..count {
                        let o = 10 + i * 8;
                        let x = u16::from_be_bytes(p[o..o + 2].try_into().unwrap());
                        let y = u16::from_be_bytes(p[o + 2..o + 4].try_into().unwrap());
                        let w = u16::from_be_bytes(p[o + 4..o + 6].try_into().unwrap());
                        let h = u16::from_be_bytes(p[o + 6..o + 8].try_into().unwrap());
                        assert_eq!(x % 64, 0);
                        assert_eq!(y % 64, 0);
                        assert!(w > 0 && h > 0);
                    }
                    pending_dirty_pts = Some(d_pts);
                    dirty_count += 1;
                }
                msg::STILL => {
                    assert!(cur_pts.is_none(), "STILL must not interleave inside a TILE set");
                    assert!(p.len() > 17);
                    let sx = u16::from_be_bytes(p[8..10].try_into().unwrap()) as u32;
                    let sy = u16::from_be_bytes(p[10..12].try_into().unwrap()) as u32;
                    let sw = u16::from_be_bytes(p[12..14].try_into().unwrap()) as u32;
                    let sh = u16::from_be_bytes(p[14..16].try_into().unwrap()) as u32;
                    let fmt = p[16];
                    assert_eq!(fmt, 1);
                    assert_eq!(sx % 64, 0);
                    assert_eq!(sy % 64, 0);

                    let decoder = png::Decoder::new(&p[17..]);
                    let mut reader = decoder.read_info().expect("valid PNG header");
                    let mut rgb = vec![0; reader.output_buffer_size()];
                    let info = reader.next_frame(&mut rgb).expect("decode PNG");
                    assert_eq!((info.width, info.height), (sw, sh));

                    for (probe, flag) in [
                        (STATIC_PROBE_A, &mut probe_a_verified),
                        (STATIC_PROBE_B, &mut probe_b_verified),
                    ] {
                        let (px, py, expected_rgb) = probe;
                        let tx = px + 10;
                        let ty = py + 10;
                        if tx >= sx && tx < sx + sw && ty >= sy && ty < sy + sh {
                            let idx = (((ty - sy) * sw + (tx - sx)) * 3) as usize;
                            assert_eq!(
                                &rgb[idx..idx + 3],
                                &expected_rgb,
                                "STILL pixel at ({},{}) must be bit-exact",
                                tx,
                                ty
                            );
                            *flag = true;
                        }
                    }
                    still_count += 1;
                }
                msg::TILE => {
                    assert!(p.len() > 11);
                    let pts = u64::from_be_bytes(p[0..8].try_into().unwrap());
                    let is_key = (p[8] & 1) != 0;
                    let index = p[9];
                    let mask = p[10];
                    let data = &p[11..];
                    assert!(data.starts_with(&[0, 0, 0, 1]));
                    let types = nal_types(data);
                    let has_sps_pps = is_key && types.len() >= 2 && types[0] == 7 && types[1] == 8;

                    if cur_pts != Some(pts) {
                        assert!(cur_pts.is_none(), "previous tile set was incomplete");
                        if let Some(d_pts) = pending_dirty_pts.take() {
                            assert_eq!(d_pts, pts, "DIRTY pts must match following TILE set pts");
                        }
                        if let Some(prev) = prev_set_pts {
                            assert!(pts > prev, "tile set PTS must strictly ascend");
                        }
                        cur_pts = Some(pts);
                        cur_mask = mask;
                        cur_indices.clear();
                        cur_all_key = true;
                        cur_all_sps_pps = true;
                    } else {
                        assert_eq!(mask, cur_mask);
                    }
                    if let Some(&last) = cur_indices.last() {
                        assert!(index > last, "tile indices must ascend");
                    }
                    assert_ne!(mask & (1 << index), 0);
                    cur_indices.push(index);
                    cur_all_key &= is_key;
                    cur_all_sps_pps &= has_sps_pps;

                    if cur_indices.len() == cur_mask.count_ones() as usize {
                        prev_set_pts = cur_pts;
                        if cur_mask == 0x0f {
                            full_sets += 1;
                        } else {
                            partial_sets += 1;
                        }
                        if !first_set_checked {
                            first_set_checked = true;
                            assert_eq!(cur_mask, 0x0f, "first set after CONFIG must be full");
                            assert!(cur_all_key && cur_all_sps_pps, "first set must be keyframe with SPS+PPS");
                        }
                        if let Some(kr_at) = kr_sent_at {
                            if !kr_satisfied && cur_mask == 0x0f && cur_all_key && cur_all_sps_pps {
                                assert!(
                                    kr_at.elapsed() < Duration::from_millis(500),
                                    "KEYFRAME_REQUEST must be satisfied within 500ms"
                                );
                                kr_satisfied = true;
                            }
                        }
                        cur_pts = None;
                    }
                }
                _ => {}
            }

            if got_pong
                && full_sets >= 2
                && partial_sets >= 2
                && kr_satisfied
                && still_count >= 1
                && dirty_count >= 1
                && probe_a_verified
                && probe_b_verified
            {
                break;
            }
        }

        assert!(got_pong, "did not receive HOST_PONG");
        assert!(first_set_checked, "no initial full tile set");
        assert!(partial_sets >= 1, "expected partial tile sets from fake source");
        assert!(kr_satisfied, "KEYFRAME_REQUEST did not trigger full keyframe set");
        assert!(still_count >= 1, "expected STILL PNGs for quiet regions");
        assert!(probe_a_verified && probe_b_verified, "probe pixels not verified via STILL PNGs");
        assert!(dirty_count >= 1, "expected DIRTY 0x85 invalidating settled blocks");
    }

    // 3. Reconnect with the same identity: known=true and no pairing prompt.
    {
        let mut c = TestClient::connect_with_identity(
            port,
            "TabA1",
            HostIdentity::from_secret(saved_secret),
        );
        assert!(c.known, "reconnected paired client must have known=true");
        c.send_hello("TabA1", true);
        let (t, _) = c.recv_enc().expect("CONFIG on reconnect");
        assert_eq!(t, msg::CONFIG);
    }
    assert_no_event(&rx, "usbPairRequest", Duration::from_millis(500));

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_usb_host_reject_and_tablet_cancel() {
    let dir = temp_dir("usb-reject");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), false);

    // Host declines: PAIR_RESULT declined by host, then BYE.
    {
        let mut c = TestClient::connect(port, "UsbHostReject");
        c.pair_request("usb", None);
        wait_event(&rx, "usbPairRequest", Duration::from_secs(5));
        ctrl_tx
            .send(ControlCommand::Pair {
                id: c.identity.id.clone(),
                accept: false,
            })
            .unwrap();
        c.expect_pair_result(false, "declined by host");
        c.expect_bye("declined by host");
        let done = wait_event(&rx, "pairDone", Duration::from_secs(5));
        assert_eq!(done["accept"], json!(false));
        assert_eq!(done["reason"], json!("declined by host"));
        assert_eq!(done["method"], json!("usb"));
    }

    // Tablet cancels with PAIR_CONFIRM accept:false.
    {
        let mut c = TestClient::connect(port, "UsbTabletCancel");
        c.pair_request("usb", None);
        wait_event(&rx, "usbPairRequest", Duration::from_secs(5));
        c.send_enc(msg::PAIR_CONFIRM, br#"{"accept":false}"#);
        c.expect_pair_result(false, "declined by tablet");
        c.expect_bye("declined by tablet");
    }

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_wifi_code_pairing_busy_reject_accept_and_replacement() {
    let dir = temp_dir("wifi");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), true);

    // 1. A starts code pairing. The code matches what the tablet derives.
    let client_a_sk = SecretKey::random(&mut OsRng);
    {
        let mut a = TestClient::connect_with_identity(
            port,
            "WifiTabA",
            HostIdentity::from_secret(client_a_sk.clone()),
        );
        assert!(!a.known);
        a.pair_request("code", None);
        let event = wait_event(&rx, "pairRequest", Duration::from_secs(5));
        assert_eq!(event["id"], json!(a.identity.id));
        assert_eq!(event["transport"], json!("wifi"));
        assert_eq!(event["code"], json!(a.pair_code));
        assert!(event.get("auto").is_none(), "pairRequest has no auto field");

        // B must be told the host is busy, right away.
        let started = Instant::now();
        let mut b = TestClient::connect(port, "WifiTabB");
        b.pair_request("code", None);
        b.expect_bye("busy pairing");
        assert!(started.elapsed() < Duration::from_secs(2));

        // A declines on the tablet.
        a.send_enc(msg::PAIR_CONFIRM, br#"{"accept":false}"#);
        a.expect_pair_result(false, "declined by tablet");
        a.expect_bye("declined by tablet");
    }

    // 2. A reconnects and both sides accept.
    {
        let mut a = TestClient::connect_with_identity(
            port,
            "WifiTabA",
            HostIdentity::from_secret(client_a_sk.clone()),
        );
        a.pair_request("code", None);
        wait_event(&rx, "pairRequest", Duration::from_secs(5));
        a.send_enc(msg::PAIR_CONFIRM, br#"{"accept":true}"#);
        ctrl_tx
            .send(ControlCommand::Pair {
                id: a.identity.id.clone(),
                accept: true,
            })
            .unwrap();
        a.expect_pair_result(true, "accepted");
        let done = wait_event(&rx, "pairDone", Duration::from_secs(5));
        assert_eq!(done["method"], json!("code"));
        assert_eq!(done["reason"], json!("accepted"));

        a.send_hello("WifiTabA", false);
        let ping = 424242u64.to_be_bytes();
        a.send_enc(msg::PING, &ping);
        let mut pong = false;
        for _ in 0..10 {
            let (t, p) = a.recv_enc().expect("standby frame");
            if t == msg::HOST_PONG && p == ping {
                pong = true;
                break;
            }
        }
        assert!(pong, "paired standby client must answer PING");
    }

    // 3. A second connection from the same client id replaces the first under the pairing slot.
    let same_id_sk = SecretKey::random(&mut OsRng);
    {
        let mut first = TestClient::connect_with_identity(
            port,
            "SameId",
            HostIdentity::from_secret(same_id_sk.clone()),
        );
        first.pair_request("code", None);
        wait_event(&rx, "pairRequest", Duration::from_secs(5));

        let mut second = TestClient::connect_with_identity(
            port,
            "SameId",
            HostIdentity::from_secret(same_id_sk),
        );
        second.pair_request("code", None);

        first.expect_pair_result(false, "replaced");
        first.expect_bye("replaced");
        wait_event_where(
            &rx,
            "pairRequest",
            |ev| ev["id"] == json!(second.identity.id),
            Duration::from_secs(5),
        );
        second.send_enc(msg::PAIR_CONFIRM, br#"{"accept":true}"#);
        ctrl_tx
            .send(ControlCommand::Pair {
                id: second.identity.id.clone(),
                accept: true,
            })
            .unwrap();
        second.expect_pair_result(true, "accepted");
    }

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_qr_ok_reuse_lockout_transcript_cancel_regenerate_and_slot_bypass() {
    let dir = temp_dir("qr");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), true);

    // Case 1: QR pairs with one scan and no pair command.
    let (uri, addresses, qr_port, ttl) = request_pair_qr(&rx, &ctrl_tx);
    assert!(!addresses.is_empty());
    assert!(addresses.len() <= 4);
    assert_eq!(qr_port, port);
    assert_eq!(ttl, 120);
    assert!(uri.starts_with("sidetab://pair?v=1&id="));
    let token = uri_token(&uri);
    {
        let mut c = TestClient::connect(port, "QrTab");
        let proof = crypto::qr_token_proof(&token, &c.transcript);
        c.pair_request("qr", Some(proof));
        c.expect_pair_result(true, "qr");
        let done = wait_event(&rx, "pairDone", Duration::from_secs(5));
        assert_eq!(done["accept"], json!(true));
        assert_eq!(done["method"], json!("qr"));
        assert_eq!(done["reason"], json!("qr"));
        c.send_hello("QrTab", false);
        let ping = 5150u64.to_be_bytes();
        c.send_enc(msg::PING, &ping);
        let mut pong = false;
        for _ in 0..10 {
            let (t, p) = c.recv_enc().expect("standby frame");
            if t == msg::HOST_PONG && p == ping {
                pong = true;
                break;
            }
        }
        assert!(pong, "QR paired client must stream");
    }

    // Case 3: the same token is single use.
    {
        let mut c = TestClient::connect(port, "QrReuse");
        let proof = crypto::qr_token_proof(&token, &c.transcript);
        c.pair_request("qr", Some(proof));
        c.expect_pair_result(false, "qr code expired or invalid");
        c.expect_bye("qr code expired or invalid");
    }

    // Case 5: a proof bound to a different transcript fails.
    let (uri, _, _, _) = request_pair_qr(&rx, &ctrl_tx);
    let token = uri_token(&uri);
    {
        let mut c = TestClient::connect(port, "QrWrongTranscript");
        let mut bad_transcript = c.transcript;
        bad_transcript[0] ^= 0x01;
        let proof = crypto::qr_token_proof(&token, &bad_transcript);
        c.pair_request("qr", Some(proof));
        c.expect_pair_result(false, "qr code expired or invalid");
        c.expect_bye("qr code expired or invalid");
    }

    // Case 4: five wrong proofs lock the token out, and a sixth correct proof still fails.
    let (uri, _, _, _) = request_pair_qr(&rx, &ctrl_tx);
    let token = uri_token(&uri);
    let mut wrong_token = token;
    wrong_token[0] ^= 0x01;
    for _ in 0..5 {
        let mut c = TestClient::connect(port, "QrBadToken");
        let proof = crypto::qr_token_proof(&wrong_token, &c.transcript);
        c.pair_request("qr", Some(proof));
        c.expect_pair_result(false, "qr code expired or invalid");
        c.expect_bye("qr code expired or invalid");
    }
    let expired = wait_event_where(
        &rx,
        "pairQR",
        |ev| ev.get("expired") == Some(&json!(true)),
        Duration::from_secs(5),
    );
    assert_eq!(expired["reason"], json!("too many failed attempts"));
    {
        let mut c = TestClient::connect(port, "QrAfterLockout");
        let proof = crypto::qr_token_proof(&token, &c.transcript);
        c.pair_request("qr", Some(proof));
        c.expect_pair_result(false, "qr code expired or invalid");
    }

    // Case 7: cancelPairQR kills the token.
    let (uri, _, _, _) = request_pair_qr(&rx, &ctrl_tx);
    let cancelled = uri_token(&uri);
    ctrl_tx.send(ControlCommand::CancelPairQr).unwrap();
    thread::sleep(Duration::from_millis(50));
    {
        let mut c = TestClient::connect(port, "QrCancelled");
        let proof = crypto::qr_token_proof(&cancelled, &c.transcript);
        c.pair_request("qr", Some(proof));
        c.expect_pair_result(false, "qr code expired or invalid");
    }

    // A new pairQR replaces the previous token.
    let (uri, _, _, _) = request_pair_qr(&rx, &ctrl_tx);
    let old_token = uri_token(&uri);
    let (uri, _, _, _) = request_pair_qr(&rx, &ctrl_tx);
    let new_token = uri_token(&uri);
    {
        let mut c = TestClient::connect(port, "QrOldToken");
        let proof = crypto::qr_token_proof(&old_token, &c.transcript);
        c.pair_request("qr", Some(proof));
        c.expect_pair_result(false, "qr code expired or invalid");
    }
    {
        let mut c = TestClient::connect(port, "QrNewToken");
        let proof = crypto::qr_token_proof(&new_token, &c.transcript);
        c.pair_request("qr", Some(proof));
        c.expect_pair_result(true, "qr");
        wait_event(&rx, "pairDone", Duration::from_secs(5));
    }

    // QR does not wait for the interactive slot.
    {
        let mut slot = TestClient::connect(port, "SlotHolder");
        slot.pair_request("code", None);
        wait_event(&rx, "pairRequest", Duration::from_secs(5));

        let (uri, _, _, _) = request_pair_qr(&rx, &ctrl_tx);
        let token = uri_token(&uri);
        let mut c = TestClient::connect(port, "QrBypass");
        let proof = crypto::qr_token_proof(&token, &c.transcript);
        c.pair_request("qr", Some(proof));
        c.expect_pair_result(true, "qr");
        wait_event(&rx, "pairDone", Duration::from_secs(5));

        // The slot holder is unaffected and still pending.
        ctrl_tx
            .send(ControlCommand::Pair {
                id: slot.identity.id.clone(),
                accept: false,
            })
            .unwrap();
        slot.expect_pair_result(false, "declined by host");
    }

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_qr_expired() {
    let dir = temp_dir("qr-expired");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine_with(dir.clone(), |opts| {
        opts.treat_loopback_as_wifi = true;
        opts.qr_ttl_seconds = 2;
    });

    let (uri, _, _, ttl) = request_pair_qr(&rx, &ctrl_tx);
    assert_eq!(ttl, 2);
    let token = uri_token(&uri);

    let expired = wait_event_where(
        &rx,
        "pairQR",
        |ev| ev.get("expired") == Some(&json!(true)),
        Duration::from_secs(5),
    );
    assert_eq!(expired["reason"], json!("timed out"));

    let mut c = TestClient::connect(port, "QrExpired");
    let proof = crypto::qr_token_proof(&token, &c.transcript);
    c.pair_request("qr", Some(proof));
    c.expect_pair_result(false, "qr code expired or invalid");

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_bad_commit_malformed_request_and_usb_over_wifi() {
    let dir = temp_dir("bad-commit");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), true);

    // A commit that does not match the revealed nonce closes without BYE and without an event.
    {
        let mut c = TestClient::connect(port, "BadCommit");
        let mut nonce = c.client_nonce;
        nonce[0] ^= 0x01;
        let payload = json!({ "method": "code", "nonce": B64.encode(nonce) });
        c.pair_request_raw(payload.to_string().as_bytes());
        c.expect_closed_without_bye();
        assert_no_event(&rx, "pairRequest", Duration::from_secs(1));
    }

    // A malformed PAIR_REQUEST closes without BYE.
    {
        let mut c = TestClient::connect(port, "MalformedRequest");
        c.pair_request_raw(br#"{"method":"code"}"#);
        c.expect_closed_without_bye();
    }

    // USB pairing over Wi-Fi is refused with a PAIR_RESULT and a BYE, and no event.
    {
        let mut c = TestClient::connect(port, "UsbOverWifi");
        c.pair_request("usb", None);
        c.expect_pair_result(false, "usb pairing is only allowed over usb");
        c.expect_bye("usb pairing is only allowed over usb");
        assert_no_event(&rx, "usbPairRequest", Duration::from_millis(300));
    }

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_v2_client_gets_version_mismatch_and_outdated_event() {
    let dir = temp_dir("v2-client");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), true);

    let identity = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
    let eph_sec1 = public_key_to_sec1(&SecretKey::random(&mut OsRng).public_key());
    let v2_hello = json!({
        "protocol": 2,
        "id": identity.id,
        "name": "OldTab",
        "publicKey": identity.public_b64,
        "ephemeral": B64.encode(eph_sec1),
        "nonce": B64.encode([0u8; 16]),
    });
    let mut stream = TcpStream::connect(("127.0.0.1", port)).expect("connect");
    stream
        .set_read_timeout(Some(Duration::from_secs(5)))
        .unwrap();
    stream
        .write_all(&encode_cleartext_frame(
            msg::CLIENT_HELLO,
            v2_hello.to_string().as_bytes(),
        ))
        .unwrap();

    let mut hdr = [0u8; 5];
    stream.read_exact(&mut hdr).expect("version mismatch HOST_HELLO");
    assert_eq!(hdr[0], msg::HOST_HELLO);
    let len = u32::from_be_bytes(hdr[1..5].try_into().unwrap()) as usize;
    let mut payload = vec![0u8; len];
    stream.read_exact(&mut payload).unwrap();
    let reply: Value = serde_json::from_slice(&payload).unwrap();
    assert_eq!(reply["protocol"], json!(3));
    assert_eq!(reply["error"], json!("update Sidetab on this tablet"));
    assert_eq!(reply["nonce"], json!("AAAAAAAAAAAAAAAAAAAAAA=="));
    assert_eq!(reply["publicKey"], reply["ephemeral"]);
    assert_eq!(reply["id"].as_str().unwrap().len(), 32);

    let event = wait_event(&rx, "outdatedClient", Duration::from_secs(5));
    assert_eq!(event["name"], json!("OldTab"));
    assert_eq!(event["protocol"], json!(2));

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_unknown_handshakes_are_rate_limited() {
    let dir = temp_dir("rate-limit");
    let (port, ctrl_tx, _rx, handle) = spawn_test_engine_with(dir.clone(), |opts| {
        opts.relaxed_handshake_limit = false;
    });

    let mut ok = 0u32;
    let mut limited = 0u32;
    for _ in 0..20 {
        let identity = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        let hello = raw_client_hello(&identity, "BurstTab");
        let mut stream = TcpStream::connect(("127.0.0.1", port)).expect("connect");
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        stream
            .write_all(&encode_cleartext_frame(msg::CLIENT_HELLO, &hello))
            .unwrap();
        let mut hdr = [0u8; 5];
        stream.read_exact(&mut hdr).expect("handshake reply header");
        let len = u32::from_be_bytes(hdr[1..5].try_into().unwrap()) as usize;
        let mut payload = vec![0u8; len];
        stream.read_exact(&mut payload).expect("handshake reply");
        match hdr[0] {
            msg::HOST_HELLO => ok += 1,
            msg::BYE => {
                let bye: Value = serde_json::from_slice(&payload).unwrap();
                assert_eq!(bye["protocol"], json!(3));
                assert_eq!(bye["reason"], json!("too many pairing attempts"));
                limited += 1;
            }
            other => panic!("unexpected handshake reply type 0x{:02x}", other),
        }
    }
    assert!(
        (4..=8).contains(&ok),
        "expected 4-8 accepted handshakes, got {}",
        ok
    );
    assert!(
        limited >= 12,
        "expected at least 12 limited handshakes, got {}",
        limited
    );

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_forgotten_client_gets_known_false() {
    let dir = temp_dir("forgotten");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), false);

    let saved_secret = SecretKey::random(&mut OsRng);
    let saved_identity = HostIdentity::from_secret(saved_secret.clone());
    let client_id = saved_identity.id.clone();
    {
        let mut c = TestClient::connect_with_identity(
            port,
            "ForgottenTab",
            HostIdentity::from_secret(saved_secret.clone()),
        );
        c.pair_usb(&rx, &ctrl_tx);
    }
    thread::sleep(Duration::from_millis(100));

    ctrl_tx
        .send(ControlCommand::Forget {
            id: client_id.clone(),
        })
        .unwrap();
    thread::sleep(Duration::from_millis(100));

    let c = TestClient::connect_with_identity(port, "ForgottenTab", saved_identity);
    assert!(!c.known, "forgotten client must get known=false");
    assert_no_event(&rx, "usbPairRequest", Duration::from_millis(500));

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_standby_activate_takeover_forget_rename_and_tamper_fatal() {
    let dir = temp_dir("standby");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), false);

    // Client A connects active in untiled mode.
    let mut a = TestClient::connect(port, "TabletA");
    a.pair_usb(&rx, &ctrl_tx);
    a.send_hello("TabletA", true);
    let (t, _) = a.recv_enc().unwrap();
    assert_eq!(t, msg::CONFIG);
    // Receive at least one FRAME (0x82) starting with SPS+PPS.
    let (t, p) = a.recv_enc().unwrap();
    assert_eq!(t, msg::FRAME);
    assert_eq!(p[8] & 1, 1);
    let types = nal_types(&p[9..]);
    assert_eq!(&types[..2], &[7, 8]);

    // Move Client A to standby via ACTIVATE false.
    a.send_enc(msg::ACTIVATE, br#"{"active":false}"#);
    let ping = 99999u64.to_be_bytes();
    a.send_enc(msg::PING, &ping);
    let mut pong_ok = false;
    for _ in 0..30 {
        let (t, p) = a.recv_enc().unwrap();
        if t == msg::HOST_PONG && p == ping {
            pong_ok = true;
            break;
        }
    }
    assert!(pong_ok, "standby client must still get HOST_PONG");

    // Re-activate Client A.
    a.send_enc(msg::ACTIVATE, br#"{"active":true}"#);
    let mut got_new_cfg = false;
    for _ in 0..20 {
        let (t, _) = a.recv_enc().unwrap();
        if t == msg::CONFIG {
            got_new_cfg = true;
            break;
        }
    }
    assert!(got_new_cfg, "re-activating must send fresh CONFIG");

    // Client B pairs and activates -> Client A receives DEACTIVATED (0x89).
    let mut b = TestClient::connect(port, "TabletB");
    b.pair_usb(&rx, &ctrl_tx);
    let b_id = b.identity.id.clone();
    b.send_hello("TabletB", true);
    let (t, _) = b.recv_enc().unwrap();
    assert_eq!(t, msg::CONFIG);

    let mut a_deactivated = false;
    for _ in 0..30 {
        let (t, _) = a.recv_enc().unwrap();
        if t == msg::DEACTIVATED {
            a_deactivated = true;
            break;
        }
    }
    assert!(a_deactivated, "previous active client must receive DEACTIVATED 0x89");

    // Rename host via control command.
    ctrl_tx
        .send(ControlCommand::Rename {
            name: "RenamedPC".to_string(),
        })
        .unwrap();
    thread::sleep(Duration::from_millis(50));

    // Forget Client B -> Client B must receive BYE "unpaired".
    ctrl_tx
        .send(ControlCommand::Forget { id: b_id })
        .unwrap();
    let mut b_unpaired = false;
    for _ in 0..40 {
        match b.recv_enc() {
            Ok((msg::BYE, p)) => {
                let v: Value = serde_json::from_slice(&p).unwrap();
                assert_eq!(v["reason"], json!("unpaired"));
                b_unpaired = true;
                break;
            }
            Ok(_) => {}
            Err(_) => break,
        }
    }
    assert!(b_unpaired, "forgotten client must receive BYE unpaired");

    // A tampered encrypted frame closes the connection immediately without BYE.
    let mut bad = TestClient::connect(port, "TamperTest");
    assert_eq!(bad.host_hello.name, "RenamedPC");
    let mut frame = bad
        .send_cipher
        .seal_frame(msg::PAIR_REQUEST, b"")
        .unwrap();
    let last = frame.len() - 1;
    frame[last] ^= 0xff;
    bad.stream.write_all(&frame).unwrap();
    bad.expect_closed_without_bye();

    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn qr_ttl_out_of_range_exits_with_code_2() {
    for value in ["0", "601", "abc"] {
        let output = Command::new(env!("CARGO_BIN_EXE_sidetab-engine"))
            .args(["--qr-ttl-seconds", value])
            .output()
            .expect("run sidetab-engine");
        assert_eq!(
            output.status.code(),
            Some(2),
            "--qr-ttl-seconds {} must exit 2",
            value
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains("--qr-ttl-seconds must be between 1 and 600"),
            "unexpected stderr: {}",
            stderr
        );
    }
}

#[test]
fn control_stdio_binary_emits_v3_startup_events_and_exits_cleanly() {
    let dir = temp_dir("cli");
    let bin = env!("CARGO_BIN_EXE_sidetab-engine");
    let mut child = Command::new(bin)
        .args([
            "--control-stdio",
            "--fake-source",
            "--no-bonjour",
            "--port",
            "0",
            "--data-dir",
            dir.to_str().unwrap(),
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn sidetab-engine");

    let mut stdin = child.stdin.take().unwrap();
    let stdout = child.stdout.take().unwrap();
    let mut reader = BufReader::new(stdout);

    let mut events = Vec::new();
    for _ in 0..4 {
        let mut line = String::new();
        reader.read_line(&mut line).expect("read event line");
        let v: Value = serde_json::from_str(line.trim()).expect("valid JSON event");
        events.push(v);
    }

    let names: Vec<&str> = events
        .iter()
        .filter_map(|v| v.get("event").and_then(Value::as_str))
        .collect();
    assert_eq!(names, vec!["identity", "trusted", "driver", "ready"]);
    assert_eq!(events[2]["installed"], json!(true));
    assert!(events[3]["port"].as_u64().unwrap_or(0) > 0);

    writeln!(stdin, r#"{{"cmd":"quit"}}"#).unwrap();
    stdin.flush().unwrap();
    drop(stdin);

    let status = child.wait().expect("wait for engine exit");
    assert!(status.success(), "engine must exit 0 on quit");
    let _ = std::fs::remove_dir_all(&dir);
}

/// Main's tablet (cursor opt-in, PRESENTED telemetry, PRESENTED_ACK) against this engine:
/// new client messages are ignored without dropping the link, the host never sends the
/// cursor messages it doesn't implement, and tiled sets are paced on acks.
#[test]
fn new_client_messages_ignored_and_sets_paced_on_acks() {
    let dir = temp_dir("acks");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), false);

    let mut c = TestClient::connect(port, "TabAcks");
    c.pair_usb(&rx, &ctrl_tx);
    let hello = json!({
        "protocol": 3, "device": "TabAcks", "widthPx": 1280, "heightPx": 800,
        "densityDpi": 240, "maxFps": 60, "active": true,
        "stills": ["png"], "cursor": ["png"],
        "modes": [{"widthPx": 1280, "heightPx": 800, "maxFps": 60, "tilesX": 2, "tilesY": 2}]
    });
    c.send_enc(msg::HELLO, hello.to_string().as_bytes());
    let (t, p) = c.recv_enc().expect("CONFIG");
    assert_eq!(t, msg::CONFIG);
    let cfg: Value = serde_json::from_slice(&p).unwrap();
    assert_eq!(cfg["acks"], json!(true));

    c.stream
        .set_read_timeout(Some(Duration::from_millis(50)))
        .unwrap();

    // Reads for `dur`, returning the pts of each complete tile set (first tile of a pts).
    // Fails on host messages this engine must never send.
    fn read_sets(c: &mut TestClient, dur: Duration, mut ack: impl FnMut(&mut TestClient, u64)) -> Vec<u64> {
        let start = Instant::now();
        let mut sets = Vec::new();
        let mut last_pts = None;
        while start.elapsed() < dur {
            let (t, p) = match c.recv_enc() {
                Ok(v) => v,
                Err(e)
                    if e.kind() == std::io::ErrorKind::WouldBlock
                        || e.kind() == std::io::ErrorKind::TimedOut =>
                {
                    continue;
                }
                Err(e) => panic!("connection dropped: {}", e),
            };
            assert!(
                !(0x8A..=0x8C).contains(&t),
                "host sent 0x{:02x} (telemetry/cursor) it does not implement",
                t
            );
            assert_ne!(t, msg::BYE, "host closed the connection");
            if t == msg::TILE {
                let pts = u64::from_be_bytes(p[0..8].try_into().unwrap());
                if last_pts != Some(pts) {
                    last_pts = Some(pts);
                    sets.push(pts);
                    ack(c, pts);
                }
            }
        }
        sets
    }

    // Unknown and telemetry messages mid-stream must not drop the connection.
    let mut presented = Vec::with_capacity(52);
    presented.extend_from_slice(&1u64.to_be_bytes());
    presented.extend_from_slice(&[0u8; 44]);
    c.send_enc(msg::PRESENTED, &presented);
    c.send_enc(0x0B, b"future client message");
    c.send_enc(0x7F, b"");
    c.send_enc(msg::PRESENTED_ACK, &[1, 2, 3]); // short: ignored

    // Before any ACK the host doesn't pace (older tablets never ack).
    let warm = read_sets(&mut c, Duration::from_millis(800), |_, _| {});
    assert!(warm.len() >= 8, "stream before acks: {} sets", warm.len());

    // Ack the newest set, then go silent: at most 4 unacked sets (plus up to 2 already
    // encoding) may go out before the 0.5 s timeout.
    c.send_enc(msg::PRESENTED_ACK, &warm.last().unwrap().to_be_bytes());
    let held = read_sets(&mut c, Duration::from_millis(400), |_, _| {});
    assert!(held.len() <= 6, "host ignored ack pacing: {} sets in 400 ms", held.len());

    // Unacked sets expire after 0.5 s, so the stream resumes even with no ACKs.
    let resumed = read_sets(&mut c, Duration::from_millis(700), |_, _| {});
    assert!(!resumed.is_empty(), "stream did not resume after the unacked timeout");

    // Acking every set as the tablet does keeps the stream at full rate.
    let acked = read_sets(&mut c, Duration::from_millis(1000), |c, pts| {
        c.send_enc(msg::PRESENTED_ACK, &pts.to_be_bytes());
        c.send_enc(msg::PRESENTED, &presented);
    });
    assert!(acked.len() >= 15, "acked stream too slow: {} sets in 1 s", acked.len());

    // Still alive: PING answered.
    c.send_enc(msg::PING, &42u64.to_be_bytes());
    let start = Instant::now();
    let mut ponged = false;
    while start.elapsed() < Duration::from_secs(2) && !ponged {
        match c.recv_enc() {
            Ok((t, p)) => ponged = t == msg::HOST_PONG && p == 42u64.to_be_bytes(),
            Err(e)
                if e.kind() == std::io::ErrorKind::WouldBlock
                    || e.kind() == std::io::ErrorKind::TimedOut => {}
            Err(e) => panic!("connection dropped: {}", e),
        }
    }
    assert!(ponged, "no HOST_PONG after new client messages");

    drop(c);
    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_hybrid_plan_primes_the_scaled_stream() {
    let dir = temp_dir("hybrid-prime");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), false);

    let mut c = TestClient::connect(port, "HybridTab");
    assert!(!c.known);
    c.pair_usb(&rx, &ctrl_tx);

    let hello = json!({
        "protocol": 3,
        "device": "HybridTab",
        "widthPx": 1280,
        "heightPx": 800,
        "densityDpi": 240,
        "maxFps": 60,
        "active": true,
        "stills": ["png"],
        "modes": [
            {"widthPx": 1280, "heightPx": 800, "maxFps": 60, "tilesX": 2, "tilesY": 2}
        ],
        "hybrid": {"adaptive": true, "scaled": [
            {"widthPx": 960, "heightPx": 600, "maxFps": 60},
            {"widthPx": 640, "heightPx": 400, "maxFps": 60}
        ]}
    });
    c.send_enc(msg::HELLO, hello.to_string().as_bytes());

    let (t, p) = c.recv_enc().expect("CONFIG");
    assert_eq!(t, msg::CONFIG);
    let cfg: Value = serde_json::from_slice(&p).unwrap();
    assert_eq!(cfg["widthPx"], json!(1280));
    assert_eq!(cfg["heightPx"], json!(800));
    assert_eq!(cfg["hybrid"]["native"], json!(true));
    assert_eq!(cfg["hybrid"]["scaled"][0]["widthPx"], json!(960));
    assert_eq!(cfg["hybrid"]["scaled"][1]["widthPx"], json!(640));

    let start = Instant::now();
    let mut prime: Option<Vec<u8>> = None;
    let mut native_pts: Option<u64> = None;
    while start.elapsed() < Duration::from_secs(3) && (prime.is_none() || native_pts.is_none()) {
        let Ok((t, p)) = c.recv_enc() else {
            continue;
        };
        match t {
            msg::SCALED_FRAME if prime.is_none() => prime = Some(p),
            msg::TILE | msg::FRAME => {
                let pts = u64::from_be_bytes(p[..8].try_into().unwrap());
                native_pts = Some(native_pts.map_or(pts, |v| v.min(pts)));
            }
            msg::HOST_PING => c.send_enc(msg::PONG, &p),
            _ => {}
        }
    }

    let prime = prime.expect("no SCALED_FRAME prime after CONFIG");
    let pts = u64::from_be_bytes(prime[..8].try_into().unwrap());
    assert_eq!(prime[8] & 0x03, 0x03, "prime flags: keyframe + prime");
    assert_eq!(prime[9], 0, "prime is rung 0");
    assert_eq!(
        u16::from_be_bytes(prime[10..12].try_into().unwrap()),
        960
    );
    assert_eq!(
        u16::from_be_bytes(prime[12..14].try_into().unwrap()),
        600
    );
    if let Some(native) = native_pts {
        assert!(
            pts < native,
            "prime pts {} must precede native pts {}",
            pts,
            native
        );
    }

    drop(c);
    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_hybrid_without_a_native_mode_streams_only_scaled_frames() {
    let dir = temp_dir("hybrid-scaled-only");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), false);

    let mut c = TestClient::connect(port, "ScaledOnly");
    assert!(!c.known);
    c.pair_usb(&rx, &ctrl_tx);

    let hello = json!({
        "protocol": 3,
        "device": "ScaledOnly",
        "widthPx": 1280,
        "heightPx": 800,
        "densityDpi": 240,
        "maxFps": 60,
        "active": true,
        "stills": ["png"],
        "modes": [
            {"widthPx": 1024, "heightPx": 640, "maxFps": 60, "tilesX": 2, "tilesY": 2}
        ],
        "hybrid": {"adaptive": true, "scaled": [
            {"widthPx": 960, "heightPx": 600, "maxFps": 60}
        ]}
    });
    c.send_enc(msg::HELLO, hello.to_string().as_bytes());

    let (t, p) = c.recv_enc().expect("CONFIG");
    assert_eq!(t, msg::CONFIG);
    let cfg: Value = serde_json::from_slice(&p).unwrap();
    assert_eq!(cfg["widthPx"], json!(1280));
    assert_eq!(cfg["hybrid"]["native"], json!(false));
    assert_eq!(cfg["hybrid"]["scaled"].as_array().unwrap().len(), 1);

    let start = Instant::now();
    let mut first: Option<Vec<u8>> = None;
    let mut scaled_frames = 0u32;
    while start.elapsed() < Duration::from_secs(2) {
        let Ok((t, p)) = c.recv_enc() else {
            continue;
        };
        match t {
            msg::SCALED_FRAME => {
                if first.is_none() {
                    first = Some(p);
                }
                scaled_frames += 1;
            }
            msg::FRAME | msg::TILE => panic!("native frame in a scaled-only hybrid stream"),
            msg::HOST_PING => c.send_enc(msg::PONG, &p),
            _ => {}
        }
        if scaled_frames >= 5 {
            break;
        }
    }
    let first = first.expect("no scaled frame");
    assert_eq!(
        first[8] & 0x01,
        0x01,
        "the first scaled frame is a non-prime keyframe"
    );
    assert_eq!(first[8] & 0x02, 0, "no prime without a native stream");
    assert!(scaled_frames >= 5, "scaled stream stalled at {} frames", scaled_frames);

    drop(c);
    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_hybrid_scaled_keyframe_request_forces_an_idr() {
    let dir = temp_dir("hybrid-scaled-key");
    // Idle refresh also sends scaled IDRs; keep it out so the request is the only source.
    let (port, ctrl_tx, rx, handle) = spawn_test_engine_with(dir.clone(), |opts| {
        opts.settings.idle_refresh = false;
    });

    let mut c = TestClient::connect(port, "ScaledKey");
    assert!(!c.known);
    c.pair_usb(&rx, &ctrl_tx);

    let hello = json!({
        "protocol": 3,
        "device": "ScaledKey",
        "widthPx": 1280,
        "heightPx": 800,
        "densityDpi": 240,
        "maxFps": 60,
        "active": true,
        "stills": ["png"],
        "modes": [
            {"widthPx": 1024, "heightPx": 640, "maxFps": 60, "tilesX": 2, "tilesY": 2}
        ],
        "hybrid": {"adaptive": true, "scaled": [
            {"widthPx": 960, "heightPx": 600, "maxFps": 60}
        ]}
    });
    c.send_enc(msg::HELLO, hello.to_string().as_bytes());

    let (t, p) = c.recv_enc().expect("CONFIG");
    assert_eq!(t, msg::CONFIG);
    let cfg: Value = serde_json::from_slice(&p).unwrap();
    assert_eq!(cfg["hybrid"]["native"], json!(false));

    c.stream
        .set_read_timeout(Some(Duration::from_millis(200)))
        .unwrap();

    let start = Instant::now();
    let mut frames = 0u32;
    let mut requested = false;
    let mut idr_after_request = false;
    while start.elapsed() < Duration::from_secs(4) {
        let (t, p) = match c.recv_enc() {
            Ok(v) => v,
            Err(e)
                if e.kind() == std::io::ErrorKind::WouldBlock
                    || e.kind() == std::io::ErrorKind::TimedOut =>
            {
                continue;
            }
            Err(e) => panic!("connection dropped: {}", e),
        };
        match t {
            msg::HOST_PING => c.send_enc(msg::PONG, &p),
            msg::SCALED_FRAME => {
                assert!(p.len() > 14, "scaled frame header");
                if !requested {
                    frames += 1;
                    if frames >= 3 {
                        // Target byte bit 1: the scaled rep only (spec §9.1).
                        c.send_enc(msg::KEYFRAME_REQUEST, &[0x02]);
                        requested = true;
                    }
                } else if p[8] & 0x02 == 0 {
                    if p[8] & 0x01 != 0 {
                        idr_after_request = true;
                        break;
                    }
                }
            }
            _ => {}
        }
    }

    assert!(requested, "no scaled frames before the keyframe request");
    assert!(
        idr_after_request,
        "KEYFRAME_REQUEST [0x02] must produce a scaled IDR"
    );

    drop(c);
    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v3_hybrid_prime_and_initial_native_keyframe_set_then_stills() {
    let dir = temp_dir("hybrid-prime-switch");
    let (port, ctrl_tx, rx, handle) = spawn_test_engine(dir.clone(), false);

    let mut c = TestClient::connect(port, "HybridSwitch");
    assert!(!c.known);
    c.pair_usb(&rx, &ctrl_tx);

    let hello = json!({
        "protocol": 3,
        "device": "HybridSwitch",
        "widthPx": 1280,
        "heightPx": 800,
        "densityDpi": 240,
        "maxFps": 60,
        "active": true,
        "stills": ["png"],
        "modes": [
            {"widthPx": 1280, "heightPx": 800, "maxFps": 60, "tilesX": 2, "tilesY": 2}
        ],
        "hybrid": {"adaptive": true, "scaled": [
            {"widthPx": 960, "heightPx": 600, "maxFps": 60},
            {"widthPx": 640, "heightPx": 400, "maxFps": 60}
        ]}
    });
    c.send_enc(msg::HELLO, hello.to_string().as_bytes());

    let (t, p) = c.recv_enc().expect("CONFIG");
    assert_eq!(t, msg::CONFIG);
    let cfg: Value = serde_json::from_slice(&p).unwrap();
    assert_eq!(cfg["hybrid"]["native"], json!(true));
    assert_eq!(cfg["hybrid"]["scaled"][0]["widthPx"], json!(960));
    assert_eq!(cfg["hybrid"]["scaled"][0]["heightPx"], json!(600));

    c.stream
        .set_read_timeout(Some(Duration::from_millis(200)))
        .unwrap();

    fn ack16(c: &mut TestClient, pts: u64) {
        let mut payload = pts.to_be_bytes().to_vec();
        payload.extend_from_slice(&1_500u32.to_be_bytes());
        payload.extend_from_slice(&2_500u32.to_be_bytes());
        c.send_enc(msg::PRESENTED_ACK, &payload);
    }

    let start = Instant::now();
    let mut prime_pts: Option<u64> = None;
    let mut initial_set_pts: Option<u64> = None;
    let mut initial_set_all_key = false;
    let mut one_tile_pts: Option<u64> = None;
    let mut probe_a_verified = false;
    let mut probe_b_verified = false;
    let mut still_count = 0u32;
    let mut cur_pts: Option<u64> = None;
    let mut cur_mask = 0u8;
    let mut cur_all_key = true;
    let mut cur_indices: Vec<u8> = Vec::new();

    while start.elapsed() < Duration::from_secs(6) {
        let (t, p) = match c.recv_enc() {
            Ok(v) => v,
            Err(e)
                if e.kind() == std::io::ErrorKind::WouldBlock
                    || e.kind() == std::io::ErrorKind::TimedOut =>
            {
                continue;
            }
            Err(e) => panic!("connection dropped: {}", e),
        };
        match t {
            msg::HOST_PING => c.send_enc(msg::PONG, &p),
            msg::SCALED_FRAME => {
                assert!(p.len() > 14, "scaled frame header");
                let pts = u64::from_be_bytes(p[..8].try_into().unwrap());
                let flags = p[8];
                let rung = p[9];
                let width = u16::from_be_bytes(p[10..12].try_into().unwrap());
                let height = u16::from_be_bytes(p[12..14].try_into().unwrap());
                assert_eq!(flags & 0x03, 0x03, "only the prime may go scaled here");
                assert_eq!(rung, 0, "prime is rung 0");
                assert_eq!((width, height), (960, 600));
                prime_pts = Some(pts);
                ack16(&mut c, pts);
            }
            msg::TILE => {
                assert!(p.len() > 11, "tile payload");
                let pts = u64::from_be_bytes(p[0..8].try_into().unwrap());
                let keyframe = p[8] == 1;
                let index = p[9];
                let mask = p[10];
                if cur_pts != Some(pts) {
                    assert!(cur_pts.is_none(), "previous tile set was incomplete");
                    cur_pts = Some(pts);
                    cur_mask = mask;
                    cur_all_key = true;
                    cur_indices.clear();
                } else {
                    assert_eq!(mask, cur_mask);
                }
                cur_all_key &= keyframe;
                cur_indices.push(index);
                if cur_indices.len() == cur_mask.count_ones() as usize {
                    // §6.1-2: the frame after the prime is the full initial keyframe set.
                    if initial_set_pts.is_none() && cur_mask == 0x0F {
                        initial_set_pts = Some(pts);
                        initial_set_all_key = cur_all_key;
                    }
                    if cur_mask == 0x01 && one_tile_pts.is_none() {
                        one_tile_pts = Some(pts);
                    }
                    ack16(&mut c, pts);
                    cur_pts = None;
                }
            }
            msg::STILL => {
                assert!(p.len() > 17, "still payload");
                let sx = u16::from_be_bytes(p[8..10].try_into().unwrap()) as u32;
                let sy = u16::from_be_bytes(p[10..12].try_into().unwrap()) as u32;
                let sw = u16::from_be_bytes(p[12..14].try_into().unwrap()) as u32;
                let sh = u16::from_be_bytes(p[14..16].try_into().unwrap()) as u32;
                assert_eq!(p[16], 1, "still format is PNG");
                assert_eq!(sx % 64, 0, "still rects are canvas-aligned");
                assert_eq!(sy % 64, 0, "still rects are canvas-aligned");
                assert!(sx + sw <= 1280 && sy + sh <= 800, "still rect fits the canvas");
                assert!(sh <= 5 * 64, "still rect respects the USB row cap");

                let decoder = png::Decoder::new(&p[17..]);
                let mut reader = decoder.read_info().expect("valid PNG header");
                let mut rgb = vec![0; reader.output_buffer_size()];
                let info = reader.next_frame(&mut rgb).expect("decode PNG");
                assert_eq!((info.width, info.height), (sw, sh));

                for (probe, flag) in [
                    (STATIC_PROBE_A, &mut probe_a_verified),
                    (STATIC_PROBE_B, &mut probe_b_verified),
                ] {
                    let (px, py, expected_rgb) = probe;
                    let tx = px + 10;
                    let ty = py + 10;
                    if tx >= sx && tx < sx + sw && ty >= sy && ty < sy + sh {
                        let idx = (((ty - sy) * sw + (tx - sx)) * 3) as usize;
                        assert_eq!(
                            &rgb[idx..idx + 3],
                            &expected_rgb,
                            "STILL pixel at ({},{}) must be bit-exact",
                            tx,
                            ty
                        );
                        *flag = true;
                    }
                }
                still_count += 1;
            }
            _ => {}
        }

        if prime_pts.is_some()
            && initial_set_pts.is_some()
            && one_tile_pts.is_some()
            && probe_a_verified
            && probe_b_verified
        {
            break;
        }
    }

    let prime = prime_pts.expect("no scaled prime frame");
    let initial_set = initial_set_pts.expect("no full native set after the prime");
    let one_tile = one_tile_pts.expect("no single-tile native set after the rest");
    assert!(
        initial_set_all_key,
        "the first native set after the prime must be a full keyframe set"
    );
    assert!(
        prime < initial_set,
        "prime pts {} must precede the initial native set {}",
        prime,
        initial_set
    );
    assert!(
        initial_set < one_tile,
        "initial native set (pts {}) must precede the single-tile set (pts {})",
        initial_set,
        one_tile
    );
    assert!(probe_a_verified && probe_b_verified, "probe pixels not verified via STILL PNGs");
    assert!(still_count >= 2, "expected STILL PNGs at canvas size");

    drop(c);
    shutdown(&ctrl_tx, handle);
    let _ = std::fs::remove_dir_all(&dir);
}
