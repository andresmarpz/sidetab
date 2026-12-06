use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use p256::elliptic_curve::sec1::ToEncodedPoint;
use p256::{PublicKey, SecretKey};
use rand::rngs::OsRng;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

const IDENTITY_FILE: &str = "identity.key";
const TRUSTED_FILE: &str = "trusted.json";

/// Long-term P-256 host identity. `identity.key` stores the raw 32-byte big-endian scalar.
pub struct HostIdentity {
    pub secret: SecretKey,
    pub public_sec1: [u8; 65],
    pub public_b64: String,
    pub id: String,
}

impl HostIdentity {
    pub fn load_or_create(data_dir: &Path) -> Result<Self, String> {
        fs::create_dir_all(data_dir)
            .map_err(|e| format!("could not create data dir {}: {}", data_dir.display(), e))?;
        let key_path = data_dir.join(IDENTITY_FILE);
        let secret = if key_path.exists() {
            let bytes = fs::read(&key_path)
                .map_err(|e| format!("could not read {}: {}", key_path.display(), e))?;
            SecretKey::from_slice(&bytes)
                .map_err(|e| format!("invalid P-256 key in {}: {}", key_path.display(), e))?
        } else {
            let secret = SecretKey::random(&mut OsRng);
            let raw = secret.to_bytes();
            write_atomic(&key_path, &raw, true)?;
            secret
        };
        Ok(Self::from_secret(secret))
    }

    pub fn from_secret(secret: SecretKey) -> Self {
        let public = secret.public_key();
        let public_sec1 = public_key_to_sec1(&public);
        let id = device_id_from_sec1(&public_sec1);
        let public_b64 = B64.encode(public_sec1);
        Self {
            secret,
            public_sec1,
            public_b64,
            id,
        }
    }

    /// Builds an identity from a raw 32-byte big-endian scalar. Test vectors use it.
    #[doc(hidden)]
    pub fn from_scalar_bytes(bytes: &[u8; 32]) -> Result<Self, String> {
        let secret = SecretKey::from_slice(bytes)
            .map_err(|e| format!("invalid P-256 scalar: {}", e))?;
        Ok(Self::from_secret(secret))
    }
}

pub fn public_key_to_sec1(key: &PublicKey) -> [u8; 65] {
    let encoded = key.to_encoded_point(false);
    let bytes = encoded.as_bytes();
    let mut out = [0u8; 65];
    out.copy_from_slice(bytes);
    out
}

pub fn parse_sec1_public_key(b64: &str) -> Result<(PublicKey, [u8; 65]), String> {
    let raw = B64
        .decode(b64.trim())
        .map_err(|e| format!("invalid base64 public key: {}", e))?;
    if raw.len() != 65 || raw[0] != 0x04 {
        return Err(format!(
            "public key must be 65-byte uncompressed SEC1 point (got {} bytes)",
            raw.len()
        ));
    }
    let pk = PublicKey::from_sec1_bytes(&raw)
        .map_err(|e| format!("invalid P-256 public key: {}", e))?;
    let mut arr = [0u8; 65];
    arr.copy_from_slice(&raw);
    Ok((pk, arr))
}

/// First 16 bytes of SHA-256(uncompressed 65-byte SEC1 public key), as 32 lowercase hex chars.
pub fn device_id_from_sec1(sec1: &[u8; 65]) -> String {
    let digest = Sha256::digest(sec1);
    let mut out = String::with_capacity(32);
    for byte in &digest[..16] {
        use std::fmt::Write as _;
        let _ = write!(out, "{:02x}", byte);
    }
    out
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct TrustedClient {
    pub id: String,
    pub name: String,
    #[serde(rename = "publicKey")]
    pub public_key: String,
    #[serde(rename = "pairedAt")]
    pub paired_at: String,
    #[serde(rename = "lastSeen")]
    pub last_seen: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
struct TrustedFile {
    clients: Vec<TrustedClient>,
}

pub struct TrustStore {
    path: PathBuf,
    clients: Vec<TrustedClient>,
}

impl TrustStore {
    pub fn load(data_dir: &Path) -> Result<Self, String> {
        fs::create_dir_all(data_dir)
            .map_err(|e| format!("could not create data dir {}: {}", data_dir.display(), e))?;
        let path = data_dir.join(TRUSTED_FILE);
        let clients = if path.exists() {
            let text = fs::read_to_string(&path)
                .map_err(|e| format!("could not read {}: {}", path.display(), e))?;
            let parsed: TrustedFile = serde_json::from_str(&text)
                .map_err(|e| format!("invalid JSON in {}: {}", path.display(), e))?;
            parsed.clients
        } else {
            Vec::new()
        };
        Ok(Self { path, clients })
    }

    pub fn is_trusted_pubkey(&self, sec1: &[u8; 65]) -> bool {
        let expected_id = device_id_from_sec1(sec1);
        let expected_b64 = B64.encode(sec1);
        self.clients
            .iter()
            .any(|c| c.id == expected_id && c.public_key == expected_b64)
    }

    pub fn upsert_client(&mut self, name: &str, sec1: &[u8; 65]) -> Result<TrustedClient, String> {
        let id = device_id_from_sec1(sec1);
        let public_key = B64.encode(sec1);
        let now = now_rfc3339();
        if let Some(existing) = self.clients.iter_mut().find(|c| c.id == id) {
            existing.name = name.to_string();
            existing.public_key = public_key;
            existing.last_seen = now;
            let cloned = existing.clone();
            self.save()?;
            return Ok(cloned);
        }
        let client = TrustedClient {
            id,
            name: name.to_string(),
            public_key,
            paired_at: now.clone(),
            last_seen: now,
        };
        self.clients.push(client.clone());
        self.save()?;
        Ok(client)
    }

    pub fn touch_last_seen(&mut self, id: &str, name: Option<&str>) -> Result<bool, String> {
        let Some(existing) = self.clients.iter_mut().find(|c| c.id == id) else {
            return Ok(false);
        };
        existing.last_seen = now_rfc3339();
        if let Some(n) = name {
            if !n.is_empty() {
                existing.name = n.to_string();
            }
        }
        self.save()?;
        Ok(true)
    }

    pub fn remove(&mut self, id: &str) -> Result<bool, String> {
        let before = self.clients.len();
        self.clients.retain(|c| c.id != id);
        if self.clients.len() != before {
            self.save()?;
            return Ok(true);
        }
        Ok(false)
    }

    pub fn clients(&self) -> &[TrustedClient] {
        &self.clients
    }

    pub fn event_payload(&self) -> serde_json::Value {
        let items: Vec<serde_json::Value> = self
            .clients
            .iter()
            .map(|c| {
                serde_json::json!({
                    "id": c.id,
                    "name": c.name,
                    "pairedAt": c.paired_at,
                    "lastSeen": c.last_seen,
                })
            })
            .collect();
        serde_json::json!({
            "event": "trusted",
            "clients": items,
        })
    }

    fn save(&self) -> Result<(), String> {
        let file = TrustedFile {
            clients: self.clients.clone(),
        };
        let bytes = serde_json::to_vec_pretty(&file)
            .map_err(|e| format!("could not serialize trusted.json: {}", e))?;
        write_atomic(&self.path, &bytes, true)
    }
}

pub fn write_atomic(path: &Path, bytes: &[u8], restrict_owner: bool) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| format!("no parent dir for {}", path.display()))?;
    fs::create_dir_all(parent)
        .map_err(|e| format!("could not create {}: {}", parent.display(), e))?;
    let name = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("file");
    let pid = std::process::id();
    let nonce: u32 = rand::random();
    let tmp = parent.join(format!(".{}.{}.{}.tmp", name, pid, nonce));

    let write_res = (|| -> std::io::Result<()> {
        let mut f = File::create(&tmp)?;
        #[cfg(unix)]
        if restrict_owner {
            use std::os::unix::fs::PermissionsExt;
            f.set_permissions(fs::Permissions::from_mode(0o600))?;
        }
        let _ = restrict_owner;
        f.write_all(bytes)?;
        f.sync_all()?;
        Ok(())
    })();
    if let Err(e) = write_res {
        let _ = fs::remove_file(&tmp);
        return Err(format!("could not write {}: {}", tmp.display(), e));
    }

    if let Err(e) = fs::rename(&tmp, path) {
        let _ = fs::remove_file(&tmp);
        return Err(format!(
            "could not rename {} -> {}: {}",
            tmp.display(),
            path.display(),
            e
        ));
    }
    Ok(())
}

pub fn now_rfc3339() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    format_unix_rfc3339(secs)
}

pub fn format_unix_rfc3339(unix_secs: u64) -> String {
    let days = (unix_secs / 86_400) as i64;
    let rem = unix_secs % 86_400;
    let hour = rem / 3600;
    let minute = (rem % 3600) / 60;
    let second = rem % 60;

    // Howard Hinnant's civil_from_days algorithm.
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + if m <= 2 { 1 } else { 0 };
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z",
        year, m, d, hour, minute, second
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rfc3339_dates_match_known_epochs() {
        assert_eq!(format_unix_rfc3339(0), "1970-01-01T00:00:00Z");
        assert_eq!(format_unix_rfc3339(1_709_164_800), "2024-02-29T00:00:00Z");
        assert_eq!(format_unix_rfc3339(1_796_493_600), "2026-12-05T18:00:00Z");
    }

    #[test]
    fn identity_and_trust_roundtrip() {
        let dir = std::env::temp_dir().join(format!(
            "sidetab-id-test-{}-{}",
            std::process::id(),
            rand::random::<u32>()
        ));
        let id1 = HostIdentity::load_or_create(&dir).expect("create identity");
        assert_eq!(id1.id.len(), 32);
        assert_eq!(id1.public_sec1[0], 0x04);
        let id2 = HostIdentity::load_or_create(&dir).expect("reload identity");
        assert_eq!(id1.id, id2.id);
        assert_eq!(id1.public_sec1, id2.public_sec1);

        let peer = HostIdentity::from_secret(SecretKey::random(&mut OsRng));
        let mut store = TrustStore::load(&dir).expect("load empty");
        assert!(!store.is_trusted_pubkey(&peer.public_sec1));
        store
            .upsert_client("Tab A1", &peer.public_sec1)
            .expect("upsert");
        assert!(store.is_trusted_pubkey(&peer.public_sec1));

        let reloaded = TrustStore::load(&dir).expect("reload store");
        assert!(reloaded.is_trusted_pubkey(&peer.public_sec1));
        assert_eq!(reloaded.clients().len(), 1);
        assert_eq!(reloaded.clients()[0].id, peer.id);

        let _ = fs::remove_dir_all(&dir);
    }
}
