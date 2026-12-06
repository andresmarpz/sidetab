use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::{Aes256Gcm, Key, Nonce};
use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use hkdf::Hkdf;
use hmac::{Hmac, Mac};
use p256::ecdh::diffie_hellman;
use p256::{PublicKey, SecretKey};
use rand::rngs::OsRng;
use rand::RngCore;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;
use zeroize::Zeroizing;

use crate::identity::{device_id_from_sec1, parse_sec1_public_key, public_key_to_sec1, HostIdentity};

pub const PROTOCOL_VERSION: u32 = 3;
pub const COMMIT_LABEL: &[u8] = b"sidetab v3 commit";
pub const INFO_C2H: &[u8] = b"sidetab v3 client to host";
pub const INFO_H2C: &[u8] = b"sidetab v3 host to client";
pub const PAIR_CODE_LABEL: &[u8] = b"sidetab v3 pair code";
pub const QR_PROOF_LABEL: &[u8] = b"sidetab v3 qr pair";
pub const NONCE_LEN: usize = 32;

pub const POINT_LEN: usize = 65;
pub const COMMIT_LEN: usize = 32;
pub const QR_TOKEN_LEN: usize = 16;
pub const QR_PROOF_LEN: usize = 32;
pub const MAX_HANDSHAKE_PAYLOAD: usize = 65_536;

/// A direction never uses a frame counter of `2^31` or more.
pub const MAX_FRAME_COUNTER: u64 = 1u64 << 31;

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ClientHello {
    pub protocol: u32,
    pub id: String,
    pub name: String,
    #[serde(rename = "publicKey")]
    pub public_key: String,
    pub ephemeral: String,
    pub commit: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct HostHello {
    pub protocol: u32,
    pub id: String,
    pub name: String,
    pub os: String,
    #[serde(rename = "publicKey")]
    pub public_key: String,
    pub ephemeral: String,
    pub nonce: String,
    #[serde(default)]
    pub error: Option<String>,
}

#[derive(Debug, Clone)]
pub struct ParsedClientHello {
    pub id: String,
    pub name: String,
    pub public_sec1: [u8; POINT_LEN],
    pub ephemeral_sec1: [u8; POINT_LEN],
    pub commit: [u8; COMMIT_LEN],
    pub raw: Vec<u8>,
}

#[derive(Debug, Clone)]
pub enum ClientHelloError {
    Outdated { protocol: i64, name: String },
    Invalid(String),
}

#[derive(Debug, Clone)]
pub struct PairSecrets {
    pub client_static: [u8; POINT_LEN],
    pub client_ephemeral: [u8; POINT_LEN],
    pub commit: [u8; COMMIT_LEN],
    pub host_nonce: [u8; NONCE_LEN],
    pub transcript: [u8; 32],
    pub prk: Zeroizing<[u8; 32]>,
}

pub struct HandshakeKeys {
    pub k_c2h: [u8; 32],
    pub k_h2c: [u8; 32],
}

pub struct DerivedKeys {
    pub k_c2h: [u8; 32],
    pub k_h2c: [u8; 32],
    pub prk: Zeroizing<[u8; 32]>,
    pub transcript: [u8; 32],
}

pub struct ClientKeys {
    pub keys: DerivedKeys,
    pub pair_code: String,
}

pub struct HostHandshakeResult {
    pub host_hello_bytes: Vec<u8>,
    pub client_id: String,
    pub client_name: String,
    pub client_public_sec1: [u8; POINT_LEN],
    pub secrets: PairSecrets,
    pub keys: HandshakeKeys,
}

fn normalize_name(raw: &str) -> String {
    raw.trim().chars().take(64).collect()
}

pub fn parse_client_hello(bytes: &[u8]) -> Result<ParsedClientHello, ClientHelloError> {
    let value: Value = serde_json::from_slice(bytes)
        .map_err(|e| ClientHelloError::Invalid(format!("invalid CLIENT_HELLO JSON: {}", e)))?;
    let obj = value
        .as_object()
        .ok_or_else(|| ClientHelloError::Invalid("CLIENT_HELLO is not a JSON object".into()))?;

    let protocol = obj
        .get("protocol")
        .and_then(Value::as_i64)
        .ok_or_else(|| ClientHelloError::Invalid("protocol is missing or not an integer".into()))?;
    if protocol != i64::from(PROTOCOL_VERSION) {
        let name = obj
            .get("name")
            .and_then(Value::as_str)
            .map(normalize_name)
            .filter(|n| !n.is_empty())
            .unwrap_or_else(|| "a tablet".to_string());
        return Err(ClientHelloError::Outdated { protocol, name });
    }

    let id = obj
        .get("id")
        .and_then(Value::as_str)
        .ok_or_else(|| ClientHelloError::Invalid("id is missing or not a string".into()))?;
    let public_b64 = obj
        .get("publicKey")
        .and_then(Value::as_str)
        .ok_or_else(|| ClientHelloError::Invalid("publicKey is missing".into()))?;
    let ephemeral_b64 = obj
        .get("ephemeral")
        .and_then(Value::as_str)
        .ok_or_else(|| ClientHelloError::Invalid("ephemeral is missing".into()))?;
    let commit_b64 = obj
        .get("commit")
        .and_then(Value::as_str)
        .ok_or_else(|| ClientHelloError::Invalid("commit is missing".into()))?;

    let (_, public_sec1) = parse_sec1_public_key(public_b64).map_err(ClientHelloError::Invalid)?;
    let (_, ephemeral_sec1) = parse_sec1_public_key(ephemeral_b64).map_err(ClientHelloError::Invalid)?;

    let commit_bytes = B64
        .decode(commit_b64.trim())
        .map_err(|e| ClientHelloError::Invalid(format!("invalid commit base64: {}", e)))?;
    let commit: [u8; COMMIT_LEN] = commit_bytes.try_into().map_err(|_| {
        ClientHelloError::Invalid(format!("commit must be {} bytes", COMMIT_LEN))
    })?;

    let derived_id = device_id_from_sec1(&public_sec1);
    if id.to_ascii_lowercase() != derived_id {
        return Err(ClientHelloError::Invalid(format!(
            "id {} does not match public key digest {}",
            id, derived_id
        )));
    }

    let name = obj
        .get("name")
        .and_then(Value::as_str)
        .map(normalize_name)
        .filter(|n| !n.is_empty())
        .unwrap_or_else(|| "tablet".to_string());

    Ok(ParsedClientHello {
        id: derived_id,
        name,
        public_sec1,
        ephemeral_sec1,
        commit,
        raw: bytes.to_vec(),
    })
}

pub fn perform_host_handshake(
    host_identity: &HostIdentity,
    host_name: &str,
    hello: &ParsedClientHello,
) -> Result<HostHandshakeResult, String> {
    let client_static_pk = PublicKey::from_sec1_bytes(&hello.public_sec1)
        .map_err(|e| format!("invalid client static key: {}", e))?;
    let client_ephemeral_pk = PublicKey::from_sec1_bytes(&hello.ephemeral_sec1)
        .map_err(|e| format!("invalid client ephemeral key: {}", e))?;

    let host_ephemeral_sk = SecretKey::random(&mut OsRng);
    let host_ephemeral_sec1 = public_key_to_sec1(&host_ephemeral_sk.public_key());
    let mut host_nonce = [0u8; NONCE_LEN];
    OsRng.fill_bytes(&mut host_nonce);

    let host_hello = HostHello {
        protocol: PROTOCOL_VERSION,
        id: host_identity.id.clone(),
        name: host_name.to_string(),
        os: "windows".to_string(),
        public_key: host_identity.public_b64.clone(),
        ephemeral: B64.encode(host_ephemeral_sec1),
        nonce: B64.encode(host_nonce),
        error: None,
    };
    let host_hello_bytes = serde_json::to_vec(&host_hello)
        .map_err(|e| format!("failed to serialize HOST_HELLO: {}", e))?;

    let transcript = transcript_hash(&hello.raw, &host_hello_bytes);
    let derived = derive_keys_from_dh(
        diffie_hellman(
            host_ephemeral_sk.to_nonzero_scalar(),
            client_ephemeral_pk.as_affine(),
        )
        .raw_secret_bytes()
        .as_ref(),
        diffie_hellman(
            host_ephemeral_sk.to_nonzero_scalar(),
            client_static_pk.as_affine(),
        )
        .raw_secret_bytes()
        .as_ref(),
        diffie_hellman(
            host_identity.secret.to_nonzero_scalar(),
            client_ephemeral_pk.as_affine(),
        )
        .raw_secret_bytes()
        .as_ref(),
        &transcript,
    )?;

    let secrets = PairSecrets {
        client_static: hello.public_sec1,
        client_ephemeral: hello.ephemeral_sec1,
        commit: hello.commit,
        host_nonce,
        transcript,
        prk: derived.prk,
    };

    Ok(HostHandshakeResult {
        host_hello_bytes,
        client_id: hello.id.clone(),
        client_name: hello.name.clone(),
        client_public_sec1: hello.public_sec1,
        secrets,
        keys: HandshakeKeys {
            k_c2h: derived.k_c2h,
            k_h2c: derived.k_h2c,
        },
    })
}

pub fn derive_host_keys(
    host_static: &SecretKey,
    host_ephemeral: &SecretKey,
    client_static: &PublicKey,
    client_ephemeral: &PublicKey,
    client_hello_bytes: &[u8],
    host_hello_bytes: &[u8],
) -> Result<DerivedKeys, String> {
    let dh1 = diffie_hellman(host_ephemeral.to_nonzero_scalar(), client_ephemeral.as_affine());
    let dh2 = diffie_hellman(host_ephemeral.to_nonzero_scalar(), client_static.as_affine());
    let dh3 = diffie_hellman(host_static.to_nonzero_scalar(), client_ephemeral.as_affine());
    let transcript = transcript_hash(client_hello_bytes, host_hello_bytes);
    derive_keys_from_dh(
        dh1.raw_secret_bytes().as_ref(),
        dh2.raw_secret_bytes().as_ref(),
        dh3.raw_secret_bytes().as_ref(),
        &transcript,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn derive_client_keys(
    client_static: &SecretKey,
    client_ephemeral: &SecretKey,
    host_static: &PublicKey,
    host_ephemeral: &PublicKey,
    client_hello_bytes: &[u8],
    host_hello_bytes: &[u8],
    client_nonce: &[u8; NONCE_LEN],
    host_nonce: &[u8; NONCE_LEN],
) -> Result<ClientKeys, String> {
    let dh1 = diffie_hellman(client_ephemeral.to_nonzero_scalar(), host_ephemeral.as_affine());
    let dh2 = diffie_hellman(client_static.to_nonzero_scalar(), host_ephemeral.as_affine());
    let dh3 = diffie_hellman(client_ephemeral.to_nonzero_scalar(), host_static.as_affine());
    let transcript = transcript_hash(client_hello_bytes, host_hello_bytes);
    let keys = derive_keys_from_dh(
        dh1.raw_secret_bytes().as_ref(),
        dh2.raw_secret_bytes().as_ref(),
        dh3.raw_secret_bytes().as_ref(),
        &transcript,
    )?;
    let pair_code = pair_code(&keys.prk, client_nonce, host_nonce);
    Ok(ClientKeys { keys, pair_code })
}

fn derive_keys_from_dh(
    dh1: &[u8],
    dh2: &[u8],
    dh3: &[u8],
    transcript: &[u8; 32],
) -> Result<DerivedKeys, String> {
    let mut ikm = Zeroizing::new(Vec::with_capacity(96));
    ikm.extend_from_slice(dh1);
    ikm.extend_from_slice(dh2);
    ikm.extend_from_slice(dh3);

    let (prk_out, hk) = Hkdf::<Sha256>::extract(Some(transcript.as_ref()), ikm.as_slice());

    let mut k_c2h = [0u8; 32];
    hk.expand(INFO_C2H, &mut k_c2h)
        .map_err(|_| "HKDF expand kC2H failed".to_string())?;

    let mut k_h2c = [0u8; 32];
    hk.expand(INFO_H2C, &mut k_h2c)
        .map_err(|_| "HKDF expand kH2C failed".to_string())?;

    let mut prk = Zeroizing::new([0u8; 32]);
    prk.copy_from_slice(&prk_out);

    Ok(DerivedKeys {
        k_c2h,
        k_h2c,
        prk,
        transcript: *transcript,
    })
}

pub fn transcript_hash(client_hello: &[u8], host_hello: &[u8]) -> [u8; 32] {
    let mut hasher = Sha256::new();
    hasher.update((client_hello.len() as u32).to_be_bytes());
    hasher.update(client_hello);
    hasher.update((host_hello.len() as u32).to_be_bytes());
    hasher.update(host_hello);
    hasher.finalize().into()
}

pub fn commit(
    client_static: &[u8; POINT_LEN],
    client_ephemeral: &[u8; POINT_LEN],
    nonce: &[u8; NONCE_LEN],
) -> [u8; 32] {
    let mut hasher = Sha256::new();
    hasher.update(COMMIT_LABEL);
    hasher.update(client_static);
    hasher.update(client_ephemeral);
    hasher.update(nonce);
    hasher.finalize().into()
}

pub fn pair_code(
    prk: &[u8; 32],
    client_nonce: &[u8; NONCE_LEN],
    host_nonce: &[u8; NONCE_LEN],
) -> String {
    let mut info = Vec::with_capacity(PAIR_CODE_LABEL.len() + NONCE_LEN * 2);
    info.extend_from_slice(PAIR_CODE_LABEL);
    info.extend_from_slice(client_nonce);
    info.extend_from_slice(host_nonce);

    let hk = Hkdf::<Sha256>::from_prk(prk).expect("valid prk");
    let mut okm = [0u8; 8];
    hk.expand(&info, &mut okm).expect("8-byte pair code");
    let value = u64::from_be_bytes(okm) % 1_000_000;
    format!("{:03} {:03}", value / 1000, value % 1000)
}

pub fn qr_token_proof(token: &[u8; QR_TOKEN_LEN], transcript: &[u8; 32]) -> [u8; QR_PROOF_LEN] {
    let mut mac = <Hmac<Sha256> as Mac>::new_from_slice(token)
        .expect("HMAC accepts any key length");
    mac.update(QR_PROOF_LABEL);
    mac.update(transcript);
    mac.finalize().into_bytes().into()
}

pub fn verify_qr_token_proof(
    token: &[u8; QR_TOKEN_LEN],
    transcript: &[u8; 32],
    proof: &[u8],
) -> bool {
    proof.len() == QR_PROOF_LEN && ct_eq(&qr_token_proof(token, transcript), proof)
}

pub fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && bool::from(a.ct_eq(b))
}

pub fn version_mismatch_hello(host_identity: &HostIdentity, host_name: &str) -> Vec<u8> {
    let zero_nonce = B64.encode([0u8; 16]);
    serde_json::to_vec(&json!({
        "protocol": PROTOCOL_VERSION,
        "id": host_identity.id,
        "name": host_name,
        "os": "windows",
        "publicKey": host_identity.public_b64,
        "ephemeral": host_identity.public_b64,
        "nonce": zero_nonce,
        "known": false,
        "error": "update Sidetab on this tablet",
    }))
    .unwrap_or_default()
}

pub struct FrameCipher {
    cipher: Aes256Gcm,
    counter: u64,
}

impl FrameCipher {
    pub fn new(key: &[u8; 32]) -> Self {
        let cipher = Aes256Gcm::new(&Key::<Aes256Gcm>::from(*key));
        Self { cipher, counter: 0 }
    }

    fn next_nonce(&mut self) -> Result<[u8; 12], String> {
        if self.counter >= MAX_FRAME_COUNTER {
            return Err("frame counter exhausted".to_string());
        }
        let mut nonce = [0u8; 12];
        nonce[4..12].copy_from_slice(&self.counter.to_be_bytes());
        self.counter += 1;
        Ok(nonce)
    }

    /// Encrypts `plaintext` and returns the complete wire frame: `[type, len_be, ciphertext || tag]`.
    pub fn seal_frame(&mut self, msg_type: u8, plaintext: &[u8]) -> Result<Vec<u8>, String> {
        let encrypted_len = plaintext
            .len()
            .checked_add(16)
            .and_then(|v| u32::try_from(v).ok())
            .ok_or_else(|| "encrypted frame exceeds u32 length".to_string())?;
        let mut header = [0u8; 5];
        header[0] = msg_type;
        header[1..5].copy_from_slice(&encrypted_len.to_be_bytes());

        let nonce_bytes = self.next_nonce()?;
        let nonce = Nonce::from(nonce_bytes);
        let ct = self
            .cipher
            .encrypt(
                &nonce,
                Payload {
                    msg: plaintext,
                    aad: &header,
                },
            )
            .map_err(|_| "AES-GCM encryption failed".to_string())?;

        let mut frame = Vec::with_capacity(5 + ct.len());
        frame.extend_from_slice(&header);
        frame.extend_from_slice(&ct);
        Ok(frame)
    }

    /// Decrypts `ciphertext_and_tag` using the 5-byte cleartext wire header as AAD.
    pub fn open_frame(
        &mut self,
        header: [u8; 5],
        ciphertext_and_tag: &[u8],
    ) -> Result<Vec<u8>, String> {
        if ciphertext_and_tag.len() < 16 {
            return Err("encrypted frame shorter than 16-byte GCM tag".to_string());
        }
        let nonce_bytes = self.next_nonce()?;
        let nonce = Nonce::from(nonce_bytes);
        self.cipher
            .decrypt(
                &nonce,
                Payload {
                    msg: ciphertext_and_tag,
                    aad: &header,
                },
            )
            .map_err(|_| "AES-GCM authentication failed".to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn hello_for(identity: &HostIdentity, eph_sec1: &[u8; 65], nonce: [u8; 32]) -> Vec<u8> {
        serde_json::to_vec(&ClientHello {
            protocol: PROTOCOL_VERSION,
            id: identity.id.clone(),
            name: "Test Tab".into(),
            public_key: identity.public_b64.clone(),
            ephemeral: B64.encode(eph_sec1),
            commit: B64.encode(commit(&identity.public_sec1, eph_sec1, &nonce)),
        })
        .unwrap()
    }

    #[test]
    fn host_and_client_derive_identical_keys_and_authenticate_frames() {
        let host_id = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        let client_id = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        let client_eph_sk = SecretKey::random(&mut OsRng);
        let client_eph_sec1 = public_key_to_sec1(&client_eph_sk.public_key());
        let client_nonce = [7u8; 32];

        let ch_bytes = hello_for(&client_id, &client_eph_sec1, client_nonce);
        let parsed = parse_client_hello(&ch_bytes).expect("valid hello");
        let host_res = perform_host_handshake(&host_id, "Dev PC", &parsed).expect("handshake");

        let hh: HostHello = serde_json::from_slice(&host_res.host_hello_bytes).unwrap();
        assert_eq!(hh.os, "windows");
        assert_eq!(hh.id, host_id.id);
        let host_nonce_bytes = B64.decode(&hh.nonce).unwrap();
        let host_nonce: [u8; 32] = host_nonce_bytes.try_into().unwrap();

        let (host_static_pk, _) = parse_sec1_public_key(&hh.public_key).unwrap();
        let (host_eph_pk, _) = parse_sec1_public_key(&hh.ephemeral).unwrap();
        let client_keys = derive_client_keys(
            &client_id.secret,
            &client_eph_sk,
            &host_static_pk,
            &host_eph_pk,
            &ch_bytes,
            &host_res.host_hello_bytes,
            &client_nonce,
            &host_nonce,
        )
        .unwrap();

        assert_eq!(client_keys.keys.k_c2h, host_res.keys.k_c2h);
        assert_eq!(client_keys.keys.k_h2c, host_res.keys.k_h2c);
        assert_eq!(client_keys.keys.transcript, host_res.secrets.transcript);
        assert_eq!(
            client_keys.pair_code,
            pair_code(&host_res.secrets.prk, &client_nonce, &host_nonce)
        );
        assert_eq!(client_keys.pair_code.len(), 7);
        assert_eq!(&client_keys.pair_code[3..4], " ");

        let mut c_send = FrameCipher::new(&client_keys.keys.k_c2h);
        let mut h_recv = FrameCipher::new(&host_res.keys.k_c2h);
        let frame = c_send.seal_frame(0x11, b"").unwrap();
        assert_eq!(frame.len(), 5 + 16);
        let header: [u8; 5] = frame[..5].try_into().unwrap();
        let pt = h_recv.open_frame(header, &frame[5..]).unwrap();
        assert!(pt.is_empty());

        // Tampering with AAD (type byte) must fail auth.
        let frame2 = c_send.seal_frame(0x01, b"hello").unwrap();
        let mut bad_header: [u8; 5] = frame2[..5].try_into().unwrap();
        bad_header[0] = 0x02;
        assert!(h_recv.open_frame(bad_header, &frame2[5..]).is_err());
    }

    #[test]
    fn parses_valid_hello_and_rejects_spoofed_id() {
        let client_id = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        let eph_sec1 = public_key_to_sec1(&SecretKey::random(&mut OsRng).public_key());
        let good = hello_for(&client_id, &eph_sec1, [1u8; 32]);
        let parsed = parse_client_hello(&good).expect("valid v3 hello");
        assert_eq!(parsed.id, client_id.id);
        assert_eq!(parsed.name, "Test Tab");

        let spoofed = serde_json::to_vec(&ClientHello {
            protocol: PROTOCOL_VERSION,
            id: "00000000000000000000000000000000".into(),
            name: "Spoofer".into(),
            public_key: client_id.public_b64.clone(),
            ephemeral: B64.encode(eph_sec1),
            commit: B64.encode([0u8; 32]),
        })
        .unwrap();
        assert!(matches!(
            parse_client_hello(&spoofed),
            Err(ClientHelloError::Invalid(_))
        ));
    }

    #[test]
    fn reports_old_protocol_as_outdated_with_its_name() {
        let raw = br#"{"protocol":2,"id":"00000000000000000000000000000000","name":" Old Tab ","publicKey":"","ephemeral":"","nonce":"AAAAAAAAAAAAAAAAAAAAAA=="}"#;
        match parse_client_hello(raw) {
            Err(ClientHelloError::Outdated { protocol, name }) => {
                assert_eq!(protocol, 2);
                assert_eq!(name, "Old Tab");
            }
            other => panic!("expected Outdated, got {:?}", other),
        }
    }
}
