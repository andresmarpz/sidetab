use std::fs;
use std::path::PathBuf;

use serde_json::Value;

use sidetab_engine::crypto::{
    self, derive_client_keys, derive_host_keys, parse_client_hello, ClientHelloError, FrameCipher,
};
use sidetab_engine::identity::{parse_sec1_public_key, HostIdentity};

fn vectors() -> Value {
    let path =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../docs/test-vectors/pairing-v3.json");
    let text = fs::read_to_string(&path)
        .unwrap_or_else(|e| panic!("could not read {}: {}", path.display(), e));
    serde_json::from_str(&text).expect("valid pairing-v3.json")
}

fn hex_bytes(text: &str) -> Vec<u8> {
    assert!(text.len().is_multiple_of(2), "odd-length hex string");
    (0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16).expect("hex"))
        .collect()
}

fn hex_array<const N: usize>(text: &str) -> [u8; N] {
    hex_bytes(text).try_into().expect("wrong hex length")
}

fn to_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        use std::fmt::Write as _;
        let _ = write!(out, "{:02x}", byte);
    }
    out
}

fn string<'a>(value: &'a Value, pointer: &str) -> &'a str {
    value
        .pointer(pointer)
        .and_then(Value::as_str)
        .unwrap_or_else(|| panic!("missing string at {}", pointer))
}

fn msg_type(entry: &Value) -> u8 {
    let raw = entry["type"].as_str().expect("frame type");
    u8::from_str_radix(raw.trim_start_matches("0x"), 16).expect("hex type")
}

#[test]
fn pairing_v3_vectors() {
    let v = vectors();

    // Step 1: private keys and their public points.
    let client_static = HostIdentity::from_scalar_bytes(&hex_array::<32>(string(
        &v,
        "/inputs/clientStaticScalarHex",
    )))
    .expect("client static key");
    let client_ephemeral = HostIdentity::from_scalar_bytes(&hex_array::<32>(string(
        &v,
        "/inputs/clientEphemeralScalarHex",
    )))
    .expect("client ephemeral key");
    let host_static = HostIdentity::from_scalar_bytes(&hex_array::<32>(string(
        &v,
        "/inputs/hostStaticScalarHex",
    )))
    .expect("host static key");
    let host_ephemeral = HostIdentity::from_scalar_bytes(&hex_array::<32>(string(
        &v,
        "/inputs/hostEphemeralScalarHex",
    )))
    .expect("host ephemeral key");

    assert_eq!(
        to_hex(&client_static.public_sec1),
        string(&v, "/keys/clientStaticPublicHex")
    );
    assert_eq!(
        to_hex(&client_ephemeral.public_sec1),
        string(&v, "/keys/clientEphemeralPublicHex")
    );
    assert_eq!(
        to_hex(&host_static.public_sec1),
        string(&v, "/keys/hostStaticPublicHex")
    );
    assert_eq!(
        to_hex(&host_ephemeral.public_sec1),
        string(&v, "/keys/hostEphemeralPublicHex")
    );

    // Step 2: device ids.
    assert_eq!(client_static.id, string(&v, "/keys/clientId"));
    assert_eq!(host_static.id, string(&v, "/keys/hostId"));

    // Step 3: CLIENT_HELLO parses.
    let client_hello = hex_bytes(string(&v, "/messages/clientHelloHex"));
    let parsed = parse_client_hello(&client_hello).expect("parses CLIENT_HELLO");
    assert_eq!(parsed.id, string(&v, "/keys/clientId"));
    assert_eq!(parsed.name, string(&v, "/inputs/clientName"));
    assert_eq!(
        to_hex(&parsed.public_sec1),
        string(&v, "/keys/clientStaticPublicHex")
    );
    assert_eq!(
        to_hex(&parsed.ephemeral_sec1),
        string(&v, "/keys/clientEphemeralPublicHex")
    );

    // Step 4: commit.
    let client_nonce = hex_array::<32>(string(&v, "/inputs/clientNonceHex"));
    let host_nonce = hex_array::<32>(string(&v, "/inputs/hostNonceHex"));
    let commit = crypto::commit(&parsed.public_sec1, &parsed.ephemeral_sec1, &client_nonce);
    assert_eq!(to_hex(&commit), string(&v, "/derived/commitHex"));
    assert_eq!(parsed.commit, commit);

    // Step 5: transcript, prk and both keys, from the client's static keys and again from the host's.
    let host_hello = hex_bytes(string(&v, "/messages/hostHelloHex"));
    let (host_static_pk, _) =
        parse_sec1_public_key(string(&v, "/keys/hostStaticPublicB64")).expect("host static");
    let (host_ephemeral_pk, _) =
        parse_sec1_public_key(string(&v, "/keys/hostEphemeralPublicB64")).expect("host ephemeral");
    let client_keys = derive_client_keys(
        &client_static.secret,
        &client_ephemeral.secret,
        &host_static_pk,
        &host_ephemeral_pk,
        &client_hello,
        &host_hello,
        &client_nonce,
        &host_nonce,
    )
    .expect("client derivation");

    assert_eq!(
        to_hex(&client_keys.keys.transcript),
        string(&v, "/derived/transcriptHex")
    );
    assert_eq!(to_hex(&*client_keys.keys.prk), string(&v, "/derived/prkHex"));
    assert_eq!(
        to_hex(&client_keys.keys.k_c2h),
        string(&v, "/derived/kC2HHex")
    );
    assert_eq!(
        to_hex(&client_keys.keys.k_h2c),
        string(&v, "/derived/kH2CHex")
    );

    let (client_static_pk, _) =
        parse_sec1_public_key(string(&v, "/keys/clientStaticPublicB64")).expect("client static");
    let (client_ephemeral_pk, _) = parse_sec1_public_key(string(
        &v,
        "/keys/clientEphemeralPublicB64",
    ))
    .expect("client ephemeral");
    let host_keys = derive_host_keys(
        &host_static.secret,
        &host_ephemeral.secret,
        &client_static_pk,
        &client_ephemeral_pk,
        &client_hello,
        &host_hello,
    )
    .expect("host derivation");
    assert_eq!(host_keys.transcript, client_keys.keys.transcript);
    assert_eq!(*host_keys.prk, *client_keys.keys.prk);
    assert_eq!(host_keys.k_c2h, client_keys.keys.k_c2h);
    assert_eq!(host_keys.k_h2c, client_keys.keys.k_h2c);

    // Step 6: pair code.
    assert_eq!(client_keys.pair_code, string(&v, "/pairCode/display"));

    // Step 7: QR token proof, and the negative proofs must not verify.
    let token = hex_array::<16>(string(&v, "/qr/tokenHex"));
    let transcript = client_keys.keys.transcript;
    let proof = crypto::qr_token_proof(&token, &transcript);
    assert_eq!(to_hex(&proof), string(&v, "/qr/tokenProofHex"));
    assert!(crypto::verify_qr_token_proof(&token, &transcript, &proof));

    let negatives = v["negative"].as_array().expect("negative cases");
    let mut negative_proofs = 0;
    for case in negatives {
        if let Some(proof_hex) = case.get("tokenProofHex").and_then(Value::as_str) {
            let bad = hex_bytes(proof_hex);
            assert!(
                !crypto::verify_qr_token_proof(&token, &transcript, &bad),
                "negative proof must not verify: {}",
                case["name"]
            );
            negative_proofs += 1;
        }
    }
    assert_eq!(negative_proofs, 2);
    assert!(!crypto::verify_qr_token_proof(&token, &transcript, &proof[..31]));

    // Step 8: every sample frame encrypts to the exact wire bytes, and decrypts back.
    let c2h = v["frames"]["c2h"].as_array().expect("c2h frames");
    let h2c = v["frames"]["h2c"].as_array().expect("h2c frames");

    let mut encrypt_c2h = FrameCipher::new(&client_keys.keys.k_c2h);
    for entry in c2h {
        let plaintext = hex_bytes(string(entry, "/plaintextHex"));
        let wire = encrypt_c2h
            .seal_frame(msg_type(entry), &plaintext)
            .expect("seal c2h");
        assert_eq!(to_hex(&wire), string(entry, "/wireHex"));
    }
    let mut encrypt_h2c = FrameCipher::new(&client_keys.keys.k_h2c);
    for entry in h2c {
        let plaintext = hex_bytes(string(entry, "/plaintextHex"));
        let wire = encrypt_h2c
            .seal_frame(msg_type(entry), &plaintext)
            .expect("seal h2c");
        assert_eq!(to_hex(&wire), string(entry, "/wireHex"));
    }

    let mut decrypt_c2h = FrameCipher::new(&client_keys.keys.k_c2h);
    for entry in c2h {
        let wire = hex_bytes(string(entry, "/wireHex"));
        let header: [u8; 5] = wire[..5].try_into().unwrap();
        let plaintext = decrypt_c2h
            .open_frame(header, &wire[5..])
            .expect("open c2h");
        assert_eq!(plaintext, hex_bytes(string(entry, "/plaintextHex")));
    }

    let mut decrypt_h2c = FrameCipher::new(&client_keys.keys.k_h2c);
    for entry in h2c {
        let wire = hex_bytes(string(entry, "/wireHex"));
        let header: [u8; 5] = wire[..5].try_into().unwrap();
        let plaintext = decrypt_h2c
            .open_frame(header, &wire[5..])
            .expect("open h2c");
        assert_eq!(plaintext, hex_bytes(string(entry, "/plaintextHex")));
    }

    let tampered = negatives
        .iter()
        .find(|case| {
            case["name"]
                .as_str()
                .is_some_and(|name| name.starts_with("HOST_CONFIRM frame"))
        })
        .expect("tampered HOST_CONFIRM case");
    let mut fresh = FrameCipher::new(&client_keys.keys.k_h2c);
    let header = hex_array::<5>(string(tampered, "/headerHex"));
    let body = hex_bytes(string(tampered, "/ciphertextAndTagHex"));
    assert!(
        fresh.open_frame(header, &body).is_err(),
        "tampered HOST_CONFIRM must not authenticate"
    );

    // Step 9: a protocol 2 CLIENT_HELLO is reported as outdated.
    let v2_text = String::from_utf8(client_hello.clone())
        .expect("utf8 hello")
        .replace("\"protocol\":3", "\"protocol\":2");
    match parse_client_hello(v2_text.as_bytes()) {
        Err(ClientHelloError::Outdated { protocol, name }) => {
            assert_eq!(protocol, 2);
            assert_eq!(name, string(&v, "/inputs/clientName"));
        }
        other => panic!("expected Outdated for protocol 2, got {:?}", other),
    }
}
