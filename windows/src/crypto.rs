use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::{Aes256Gcm, Key, Nonce};
use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use hkdf::Hkdf;
use p256::ecdh::diffie_hellman;
use p256::{PublicKey, SecretKey};
use rand::rngs::OsRng;
use rand::RngCore;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::identity::{device_id_from_sec1, parse_sec1_public_key, public_key_to_sec1, HostIdentity};

const INFO_C2H: &[u8] = b"sidetab v2 client to host";
const INFO_H2C: &[u8] = b"sidetab v2 host to client";
const INFO_PAIR_CODE: &[u8] = b"sidetab v2 pair code";

/// Close connections long before the 64-bit AES-GCM counter can approach wraparound.
const MAX_FRAME_COUNTER: u64 = 1u64 << 60;

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ClientHello {
    pub protocol: u32,
    pub id: String,
    pub name: String,
    #[serde(rename = "publicKey")]
    pub public_key: String,
    pub ephemeral: String,
    pub nonce: String,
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
    pub known: bool,
}

pub struct HandshakeKeys {
    pub k_c2h: [u8; 32],
    pub k_h2c: [u8; 32],
    pub pair_code: String,
}

pub struct HostHandshakeResult {
    pub host_hello_bytes: Vec<u8>,
    pub client_id: String,
    pub client_name: String,
    pub client_public_sec1: [u8; 65],
    pub known: bool,
    pub keys: HandshakeKeys,
}

pub fn perform_host_handshake(
    host_identity: &HostIdentity,
    host_name: &str,
    client_hello_bytes: &[u8],
    is_known: impl FnOnce(&[u8; 65]) -> bool,
) -> Result<HostHandshakeResult, String> {
    let ch: ClientHello = serde_json::from_slice(client_hello_bytes)
        .map_err(|e| format!("invalid CLIENT_HELLO JSON: {}", e))?;
    if ch.protocol != 2 {
        return Err(format!("unsupported protocol version {}", ch.protocol));
    }
    let (client_static_pk, client_public_sec1) = parse_sec1_public_key(&ch.public_key)?;
    let derived_id = device_id_from_sec1(&client_public_sec1);
    if ch.id.to_ascii_lowercase() != derived_id {
        return Err(format!(
            "CLIENT_HELLO id {} does not match public key digest {}",
            ch.id, derived_id
        ));
    }
    let (client_ephemeral_pk, _) = parse_sec1_public_key(&ch.ephemeral)?;
    let client_nonce = B64
        .decode(ch.nonce.trim())
        .map_err(|e| format!("invalid CLIENT_HELLO nonce: {}", e))?;
    if client_nonce.len() != 16 {
        return Err(format!(
            "CLIENT_HELLO nonce must be 16 bytes (got {})",
            client_nonce.len()
        ));
    }

    let known = is_known(&client_public_sec1);

    let host_ephemeral_sk = SecretKey::random(&mut OsRng);
    let host_ephemeral_sec1 = public_key_to_sec1(&host_ephemeral_sk.public_key());
    let mut host_nonce = [0u8; 16];
    OsRng.fill_bytes(&mut host_nonce);

    let host_hello = HostHello {
        protocol: 2,
        id: host_identity.id.clone(),
        name: host_name.to_string(),
        os: "windows".to_string(),
        public_key: host_identity.public_b64.clone(),
        ephemeral: B64.encode(host_ephemeral_sec1),
        nonce: B64.encode(host_nonce),
        known,
    };
    let host_hello_bytes = serde_json::to_vec(&host_hello)
        .map_err(|e| format!("failed to serialize HOST_HELLO: {}", e))?;

    let keys = derive_host_keys(
        &host_identity.secret,
        &host_ephemeral_sk,
        &client_static_pk,
        &client_ephemeral_pk,
        client_hello_bytes,
        &host_hello_bytes,
    )?;

    Ok(HostHandshakeResult {
        host_hello_bytes,
        client_id: derived_id,
        client_name: if ch.name.trim().is_empty() {
            "tablet".to_string()
        } else {
            ch.name
        },
        client_public_sec1,
        known,
        keys,
    })
}

pub fn derive_host_keys(
    host_static: &SecretKey,
    host_ephemeral: &SecretKey,
    client_static: &PublicKey,
    client_ephemeral: &PublicKey,
    client_hello_bytes: &[u8],
    host_hello_bytes: &[u8],
) -> Result<HandshakeKeys, String> {
    let dh1 = diffie_hellman(host_ephemeral.to_nonzero_scalar(), client_ephemeral.as_affine());
    let dh2 = diffie_hellman(host_ephemeral.to_nonzero_scalar(), client_static.as_affine());
    let dh3 = diffie_hellman(host_static.to_nonzero_scalar(), client_ephemeral.as_affine());
    derive_keys_from_dh(
        dh1.raw_secret_bytes().as_ref(),
        dh2.raw_secret_bytes().as_ref(),
        dh3.raw_secret_bytes().as_ref(),
        client_hello_bytes,
        host_hello_bytes,
    )
}

pub fn derive_client_keys(
    client_static: &SecretKey,
    client_ephemeral: &SecretKey,
    host_static: &PublicKey,
    host_ephemeral: &PublicKey,
    client_hello_bytes: &[u8],
    host_hello_bytes: &[u8],
) -> Result<HandshakeKeys, String> {
    let dh1 = diffie_hellman(client_ephemeral.to_nonzero_scalar(), host_ephemeral.as_affine());
    let dh2 = diffie_hellman(client_static.to_nonzero_scalar(), host_ephemeral.as_affine());
    let dh3 = diffie_hellman(client_ephemeral.to_nonzero_scalar(), host_static.as_affine());
    derive_keys_from_dh(
        dh1.raw_secret_bytes().as_ref(),
        dh2.raw_secret_bytes().as_ref(),
        dh3.raw_secret_bytes().as_ref(),
        client_hello_bytes,
        host_hello_bytes,
    )
}

fn derive_keys_from_dh(
    dh1: &[u8],
    dh2: &[u8],
    dh3: &[u8],
    client_hello_bytes: &[u8],
    host_hello_bytes: &[u8],
) -> Result<HandshakeKeys, String> {
    let mut transcript_hasher = Sha256::new();
    transcript_hasher.update(client_hello_bytes);
    transcript_hasher.update(host_hello_bytes);
    let transcript = transcript_hasher.finalize();

    let mut ikm = [0u8; 96];
    ikm[0..32].copy_from_slice(dh1);
    ikm[32..64].copy_from_slice(dh2);
    ikm[64..96].copy_from_slice(dh3);

    let hk = Hkdf::<Sha256>::new(Some(transcript.as_ref()), &ikm);

    let mut k_c2h = [0u8; 32];
    hk.expand(INFO_C2H, &mut k_c2h)
        .map_err(|_| "HKDF expand kC2H failed".to_string())?;

    let mut k_h2c = [0u8; 32];
    hk.expand(INFO_H2C, &mut k_h2c)
        .map_err(|_| "HKDF expand kH2C failed".to_string())?;

    let mut code_bytes = [0u8; 4];
    hk.expand(INFO_PAIR_CODE, &mut code_bytes)
        .map_err(|_| "HKDF expand pairCode failed".to_string())?;
    let code_num = u32::from_be_bytes(code_bytes) % 1_000_000;
    let pair_code = format!("{:03} {:03}", code_num / 1000, code_num % 1000);

    Ok(HandshakeKeys {
        k_c2h,
        k_h2c,
        pair_code,
    })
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
            return Err("AES-GCM frame counter limit reached".to_string());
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
    pub fn open_frame(&mut self, header: [u8; 5], ciphertext_and_tag: &[u8]) -> Result<Vec<u8>, String> {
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

    #[test]
    fn host_and_client_derive_identical_keys_and_authenticate_frames() {
        let host_id = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        let client_id = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        let client_eph_sk = SecretKey::random(&mut OsRng);
        let client_eph_sec1 = public_key_to_sec1(&client_eph_sk.public_key());

        let ch = ClientHello {
            protocol: 2,
            id: client_id.id.clone(),
            name: "Test Tab".into(),
            public_key: client_id.public_b64.clone(),
            ephemeral: B64.encode(client_eph_sec1),
            nonce: B64.encode([7u8; 16]),
        };
        let ch_bytes = serde_json::to_vec(&ch).unwrap();

        let host_res =
            perform_host_handshake(&host_id, "Dev PC", &ch_bytes, |_| true).expect("handshake");
        assert!(host_res.known);

        let hh: HostHello = serde_json::from_slice(&host_res.host_hello_bytes).unwrap();
        assert_eq!(hh.os, "windows");
        assert_eq!(hh.id, host_id.id);

        let (host_static_pk, _) = parse_sec1_public_key(&hh.public_key).unwrap();
        let (host_eph_pk, _) = parse_sec1_public_key(&hh.ephemeral).unwrap();
        let client_keys = derive_client_keys(
            &client_id.secret,
            &client_eph_sk,
            &host_static_pk,
            &host_eph_pk,
            &ch_bytes,
            &host_res.host_hello_bytes,
        )
        .unwrap();

        assert_eq!(client_keys.k_c2h, host_res.keys.k_c2h);
        assert_eq!(client_keys.k_h2c, host_res.keys.k_h2c);
        assert_eq!(client_keys.pair_code, host_res.keys.pair_code);
        assert_eq!(client_keys.pair_code.len(), 7);
        assert_eq!(&client_keys.pair_code[3..4], " ");

        let mut c_send = FrameCipher::new(&client_keys.k_c2h);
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
    fn rejects_spoofed_client_id() {
        let host_id = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        let client_id = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        let client_eph_sk = SecretKey::random(&mut OsRng);
        let ch = ClientHello {
            protocol: 2,
            id: "00000000000000000000000000000000".into(),
            name: "Spoofer".into(),
            public_key: client_id.public_b64.clone(),
            ephemeral: B64.encode(public_key_to_sec1(&client_eph_sk.public_key())),
            nonce: B64.encode([1u8; 16]),
        };
        let ch_bytes = serde_json::to_vec(&ch).unwrap();
        assert!(perform_host_handshake(&host_id, "Dev PC", &ch_bytes, |_| true).is_err());
    }
}
