use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::process::{Command, Stdio};
use std::sync::atomic::AtomicBool;
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine as _;
use p256::SecretKey;
use rand::rngs::OsRng;
use serde_json::{json, Value};

use sidetab_engine::cli::Options;
use sidetab_engine::control::{ControlCommand, Emitter};
use sidetab_engine::crypto::{derive_client_keys, ClientHello, FrameCipher, HostHello};
use sidetab_engine::engine::{Engine, EngineConfig};
use sidetab_engine::fake_source::{STATIC_PROBE_A, STATIC_PROBE_B};
use sidetab_engine::h264::nal_types;
use sidetab_engine::identity::{parse_sec1_public_key, public_key_to_sec1, HostIdentity};
use sidetab_engine::platform::PlatformFactory;
use sidetab_engine::wire::{encode_cleartext_frame, msg};

struct TestClient {
    stream: TcpStream,
    send_cipher: FrameCipher,
    recv_cipher: FrameCipher,
    host_hello: HostHello,
    pair_code: String,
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
        let ch = ClientHello {
            protocol: 2,
            id: identity.id.clone(),
            name: name.to_string(),
            public_key: identity.public_b64.clone(),
            ephemeral: B64.encode(eph_sec1),
            nonce: B64.encode([0x42u8; 16]),
        };
        let ch_bytes = serde_json::to_vec(&ch).unwrap();
        stream
            .write_all(&encode_cleartext_frame(msg::CLIENT_HELLO, &ch_bytes))
            .unwrap();

        let mut hdr = [0u8; 5];
        stream.read_exact(&mut hdr).expect("read HOST_HELLO header");
        assert_eq!(hdr[0], msg::HOST_HELLO);
        let len = u32::from_be_bytes(hdr[1..5].try_into().unwrap()) as usize;
        let mut hh_bytes = vec![0u8; len];
        stream.read_exact(&mut hh_bytes).expect("read HOST_HELLO");
        let host_hello: HostHello = serde_json::from_slice(&hh_bytes).unwrap();
        assert_eq!(host_hello.protocol, 2);
        assert_eq!(host_hello.os, "windows");

        let (host_static_pk, _) = parse_sec1_public_key(&host_hello.public_key).unwrap();
        let (host_eph_pk, _) = parse_sec1_public_key(&host_hello.ephemeral).unwrap();
        let keys = derive_client_keys(
            &identity.secret,
            &eph_sk,
            &host_static_pk,
            &host_eph_pk,
            &ch_bytes,
            &hh_bytes,
        )
        .unwrap();

        Self {
            stream,
            send_cipher: FrameCipher::new(&keys.k_c2h),
            recv_cipher: FrameCipher::new(&keys.k_h2c),
            host_hello,
            pair_code: keys.pair_code,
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
        let mut hdr = [0u8; 5];
        self.stream.read_exact(&mut hdr)?;
        let len = u32::from_be_bytes(hdr[1..5].try_into().unwrap()) as usize;
        let mut buf = vec![0u8; len];
        self.stream.read_exact(&mut buf)?;
        let pt = self
            .recv_cipher
            .open_frame(hdr, &buf)
            .expect("valid host AES-GCM frame");
        Ok((hdr[0], pt))
    }

    fn pair_usb(&mut self) {
        self.send_enc(msg::PAIR_REQUEST, b"");
        let (t, p) = self.recv_enc().expect("PAIR_RESULT");
        assert_eq!(t, msg::PAIR_RESULT);
        let v: Value = serde_json::from_slice(&p).unwrap();
        assert_eq!(v["accept"], json!(true));
    }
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

fn spawn_test_engine(data_dir: std::path::PathBuf) -> (u16, std::sync::mpsc::Sender<ControlCommand>, thread::JoinHandle<()>) {
    let mut opts = Options::default();
    opts.port = 0;
    opts.no_bonjour = true;
    opts.fake_source = true;
    opts.software_encoder = true;
    opts.data_dir = Some(data_dir.clone());

    let shutdown = Arc::new(AtomicBool::new(false));
    let (engine, ctrl_tx) = Engine::new(
        EngineConfig {
            options: opts,
            data_dir,
            host_name: "TestWinHost".to_string(),
        },
        test_factory(),
        Emitter::new(false),
        shutdown,
    )
    .expect("start engine");
    let port = engine.bound_port();
    let handle = thread::spawn(move || engine.run());
    (port, ctrl_tx, handle)
}

#[test]
fn v2_loopback_pairing_tiles_stills_dirty_and_reconnect() {
    let dir = std::env::temp_dir().join(format!(
        "sidetab-e2e-1-{}-{}",
        std::process::id(),
        rand::random::<u32>()
    ));
    let (port, ctrl_tx, handle) = spawn_test_engine(dir.clone());

    // 1. Unpaired client sending HELLO directly must be rejected with BYE "not paired".
    {
        let mut c = TestClient::connect(port, "UnpairedTab");
        assert!(!c.host_hello.known);
        assert_eq!(c.pair_code.len(), 7);
        let hello = json!({"protocol":2,"device":"UnpairedTab","widthPx":1280,"heightPx":800});
        c.send_enc(msg::HELLO, hello.to_string().as_bytes());
        let (t, p) = c.recv_enc().expect("BYE");
        assert_eq!(t, msg::BYE);
        let v: Value = serde_json::from_slice(&p).unwrap();
        assert_eq!(v["reason"], json!("not paired"));
    }

    // 2. USB loopback auto-pair + 2x2 tiled stream + stills + DIRTY + KEYFRAME_REQUEST.
    let saved_secret = SecretKey::random(&mut OsRng);
    {
        let mut c = TestClient::connect_with_identity(
            port,
            "TabA1",
            HostIdentity::from_secret(saved_secret.clone()),
        );
        assert!(!c.host_hello.known);
        c.pair_usb();

        let hello = json!({
            "protocol": 2,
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
        assert_eq!(cfg["protocol"], json!(2));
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

                    // Verify exact static probe pixels when covered by this STILL.
                    for (probe, flag) in [
                        (STATIC_PROBE_A, &mut probe_a_verified),
                        (STATIC_PROBE_B, &mut probe_b_verified),
                    ] {
                        let (px, py, expected_rgb) = probe;
                        // Pick interior pixel (+10,+10) away from the 64px grid line at x%64==0.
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

    // 3. Reconnect with the same identity: must be known=true and skip pairing!
    {
        let mut c = TestClient::connect_with_identity(
            port,
            "TabA1",
            HostIdentity::from_secret(saved_secret),
        );
        assert!(c.host_hello.known, "reconnected paired client must have known=true");
        let hello = json!({"protocol":2,"device":"TabA1","widthPx":1280,"heightPx":800,"active":true});
        c.send_enc(msg::HELLO, hello.to_string().as_bytes());
        let (t, _) = c.recv_enc().expect("CONFIG on reconnect");
        assert_eq!(t, msg::CONFIG);
    }

    let _ = ctrl_tx.send(ControlCommand::Quit);
    handle.join().unwrap();
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn v2_standby_activate_takeover_forget_rename_and_tamper_fatal() {
    let dir = std::env::temp_dir().join(format!(
        "sidetab-e2e-2-{}-{}",
        std::process::id(),
        rand::random::<u32>()
    ));
    let (port, ctrl_tx, handle) = spawn_test_engine(dir.clone());

    // Client A connects active in untiled mode.
    let mut a = TestClient::connect(port, "TabletA");
    a.pair_usb();
    let hello_a = json!({"protocol":2,"device":"TabletA","widthPx":1280,"heightPx":800,"active":true});
    a.send_enc(msg::HELLO, hello_a.to_string().as_bytes());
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
    // Send PING while in standby and confirm HOST_PONG arrives (ignoring any in-flight frames).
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

    // Client B pairs and activates -> Client A must receive DEACTIVATED (0x89)!
    let mut b = TestClient::connect(port, "TabletB");
    b.pair_usb();
    let b_id = b.identity.id.clone();
    let hello_b = json!({"protocol":2,"device":"TabletB","widthPx":1280,"heightPx":800,"active":true});
    b.send_enc(msg::HELLO, hello_b.to_string().as_bytes());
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
    let _ = ctrl_tx.send(ControlCommand::Rename {
        name: "RenamedPC".to_string(),
    });
    thread::sleep(Duration::from_millis(50));

    // Forget Client B -> Client B must receive BYE "unpaired".
    let _ = ctrl_tx.send(ControlCommand::Forget { id: b_id });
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

    // Tampered encrypted frame must close connection immediately WITHOUT BYE.
    let mut bad = TestClient::connect(port, "TamperTest");
    assert_eq!(bad.host_hello.name, "RenamedPC");
    let mut frame = bad.send_cipher.seal_frame(msg::PAIR_REQUEST, b"").unwrap();
    let last = frame.len() - 1;
    frame[last] ^= 0xff; // corrupt GCM tag
    bad.stream.write_all(&frame).unwrap();
    let mut probe_buf = [0u8; 16];
    let n = bad.stream.read(&mut probe_buf).unwrap_or(0);
    assert_eq!(n, 0, "tampered GCM frame must close TCP immediately without BYE");

    let _ = ctrl_tx.send(ControlCommand::Quit);
    handle.join().unwrap();
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn control_stdio_binary_emits_v2_startup_events_and_exits_cleanly() {
    let dir = std::env::temp_dir().join(format!(
        "sidetab-e2e-cli-{}-{}",
        std::process::id(),
        rand::random::<u32>()
    ));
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

#[test]
fn v2_wifi_manual_pairing_busy_reject_accept_and_same_client_replacement() {
    let dir = std::env::temp_dir().join(format!(
        "sidetab-e2e-wifi-{}-{}",
        std::process::id(),
        rand::random::<u32>()
    ));
    let mut opts = Options::default();
    opts.port = 0;
    opts.no_bonjour = true;
    opts.fake_source = true;
    opts.software_encoder = true;
    opts.treat_loopback_as_wifi = true;
    opts.data_dir = Some(dir.clone());

    let shutdown = Arc::new(AtomicBool::new(false));
    let (engine, ctrl_tx) = Engine::new(
        EngineConfig {
            options: opts,
            data_dir: dir.clone(),
            host_name: "WifiWinHost".to_string(),
        },
        test_factory(),
        Emitter::new(false),
        shutdown,
    )
    .expect("start wifi engine");
    let port = engine.bound_port();
    let handle = thread::spawn(move || engine.run());

    // 1. Client A starts Wi-Fi pairing; while open, Client B must get BYE "busy pairing".
    let client_a_sk = SecretKey::random(&mut OsRng);
    {
        let mut a = TestClient::connect_with_identity(
            port,
            "WifiTabA",
            HostIdentity::from_secret(client_a_sk.clone()),
        );
        assert!(!a.host_hello.known);
        a.send_enc(msg::PAIR_REQUEST, b"");
        thread::sleep(Duration::from_millis(50));

        let mut b = TestClient::connect(port, "WifiTabB");
        b.send_enc(msg::PAIR_REQUEST, b"");
        let (t, p) = b.recv_enc().expect("BYE busy pairing");
        assert_eq!(t, msg::BYE);
        let v: Value = serde_json::from_slice(&p).unwrap();
        assert_eq!(v["reason"], json!("busy pairing"));

        // Client A declines -> receives PAIR_RESULT accept=false.
        a.send_enc(msg::PAIR_CONFIRM, br#"{"accept":false}"#);
        let (t, p) = a.recv_enc().expect("PAIR_RESULT reject");
        assert_eq!(t, msg::PAIR_RESULT);
        let v: Value = serde_json::from_slice(&p).unwrap();
        assert_eq!(v["accept"], json!(false));
    }

    // 2. Client A reconnects and both client + host accept -> paired!
    let mut a1 = TestClient::connect_with_identity(
        port,
        "WifiTabA",
        HostIdentity::from_secret(client_a_sk.clone()),
    );
    let a_id = a1.identity.id.clone();
    assert!(!a1.host_hello.known);
    a1.send_enc(msg::PAIR_REQUEST, b"");
    a1.send_enc(msg::PAIR_CONFIRM, br#"{"accept":true}"#);
    thread::sleep(Duration::from_millis(40));
    let _ = ctrl_tx.send(ControlCommand::Pair {
        id: a_id,
        accept: true,
    });
    let (t, p) = a1.recv_enc().expect("PAIR_RESULT accept");
    assert_eq!(t, msg::PAIR_RESULT);
    let v: Value = serde_json::from_slice(&p).unwrap();
    assert_eq!(v["accept"], json!(true));

    // Put a1 into standby via HELLO active=false.
    let hello = json!({"protocol":2,"device":"WifiTabA","widthPx":1280,"heightPx":800,"active":false});
    a1.send_enc(msg::HELLO, hello.to_string().as_bytes());
    thread::sleep(Duration::from_millis(40));

    // 3. Second connection with SAME client_id authenticates -> replaces a1 with BYE "replaced".
    let mut a2 = TestClient::connect_with_identity(
        port,
        "WifiTabA",
        HostIdentity::from_secret(client_a_sk),
    );
    assert!(a2.host_hello.known);
    a2.send_enc(msg::HELLO, hello.to_string().as_bytes());

    let mut replaced = false;
    for _ in 0..20 {
        match a1.recv_enc() {
            Ok((msg::BYE, p)) => {
                let v: Value = serde_json::from_slice(&p).unwrap();
                assert_eq!(v["reason"], json!("replaced"));
                replaced = true;
                break;
            }
            Ok(_) => {}
            Err(_) => break,
        }
    }
    assert!(replaced, "older connection from same client id must receive BYE replaced");

    let _ = ctrl_tx.send(ControlCommand::Quit);
    handle.join().unwrap();
    let _ = std::fs::remove_dir_all(&dir);
}

/// Main's tablet (cursor opt-in, PRESENTED telemetry, PRESENTED_ACK) against this engine:
/// new client messages are ignored without dropping the link, the host never sends the
/// cursor messages it doesn't implement, and tiled sets are paced on acks.
#[test]
fn v2_new_client_messages_ignored_and_sets_paced_on_acks() {
    let dir = std::env::temp_dir().join(format!(
        "sidetab-e2e-acks-{}-{}",
        std::process::id(),
        rand::random::<u32>()
    ));
    let (port, ctrl_tx, handle) = spawn_test_engine(dir.clone());

    let mut c = TestClient::connect(port, "TabAcks");
    c.pair_usb();
    let hello = json!({
        "protocol": 2, "device": "TabAcks", "widthPx": 1280, "heightPx": 800,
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
    let _ = ctrl_tx.send(ControlCommand::Quit);
    let _ = handle.join();
    let _ = std::fs::remove_dir_all(&dir);
}
