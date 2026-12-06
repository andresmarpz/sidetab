use base64::engine::general_purpose::{STANDARD as B64, URL_SAFE_NO_PAD};
use base64::Engine as _;
use serde_json::{json, Map, Value};

pub const MAX_INCOMING_PAYLOAD: usize = 4 * 1024 * 1024;
const MAX_DIMENSION: u32 = 16_384;
// Limits for the tablet's hybrid.scaled entries.
const MAX_SCALED_EDGE: u32 = 4096;
const MIN_SCALED_FPS: u32 = 30;
const MAX_HYBRID_RUNGS: usize = 4;

pub mod msg {
    pub const HELLO: u8 = 0x01;
    pub const POINTER: u8 = 0x02;
    pub const SCROLL: u8 = 0x03;
    pub const RIGHT_CLICK: u8 = 0x04;
    pub const KEYFRAME_REQUEST: u8 = 0x05;
    pub const PING: u8 = 0x06;
    pub const PONG: u8 = 0x07;
    pub const ACTIVATE: u8 = 0x08;
    /// Optional latency telemetry (52 bytes). Sent only after the host enables it with
    /// TELEMETRY 0x8A, which this engine never does; ignored if it arrives anyway.
    pub const PRESENTED: u8 = 0x09;
    /// `u64 ptsMicros` of a set the tablet just showed; sent when CONFIG has `"acks": true`.
    pub const PRESENTED_ACK: u8 = 0x0A;
    pub const CLIENT_HELLO: u8 = 0x10;
    pub const PAIR_REQUEST: u8 = 0x11;
    pub const PAIR_CONFIRM: u8 = 0x12;

    pub const CONFIG: u8 = 0x81;
    pub const FRAME: u8 = 0x82;
    pub const TILE: u8 = 0x83;
    pub const STILL: u8 = 0x84;
    pub const DIRTY: u8 = 0x85;
    pub const HOST_PONG: u8 = 0x86;
    pub const BYE: u8 = 0x87;
    pub const HOST_PING: u8 = 0x88;
    pub const DEACTIVATED: u8 = 0x89;
    /// Scaled-layer access unit for one `hybrid.scaled` rung.
    pub const SCALED_FRAME: u8 = 0x8D;
    // Host -> client messages this engine does not send (see docs/protocol.md):
    // TELEMETRY 0x8A, CURSOR_SHAPE 0x8B, CURSOR_POS 0x8C. Not sending CURSOR_SHAPE keeps a
    // tablet that asked for `"cursor":["png"]` showing the pointer baked into the video.
    pub const HOST_HELLO: u8 = 0x90;
    pub const PAIR_RESULT: u8 = 0x91;
    pub const HOST_CONFIRM: u8 = 0x92;
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StreamMode {
    pub width_px: u32,
    pub height_px: u32,
    pub max_fps: u32,
    pub tiles_x: u32,
    pub tiles_y: u32,
}

impl StreamMode {
    pub fn area(&self) -> u64 {
        u64::from(self.width_px) * u64::from(self.height_px)
    }

    pub fn tile_count(&self) -> usize {
        (self.tiles_x * self.tiles_y) as usize
    }

    pub fn tiled(&self) -> bool {
        self.tile_count() > 1
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ScaledRung {
    pub width_px: u32,
    pub height_px: u32,
    pub max_fps: u32,
}

impl ScaledRung {
    pub fn area(&self) -> u64 {
        u64::from(self.width_px) * u64::from(self.height_px)
    }

    pub fn megapixels(&self) -> f64 {
        self.area() as f64 / 1_000_000.0
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HybridCaps {
    pub scaled: Vec<ScaledRung>,
    pub adaptive: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HybridPlan {
    pub canvas_width: u32,
    pub canvas_height: u32,
    pub native: Option<StreamMode>,
    pub rungs: Vec<ScaledRung>,
    pub fps: u32,
}

#[derive(Debug, Clone)]
pub struct Hello {
    pub device: String,
    pub width_px: u32,
    pub height_px: u32,
    pub density_dpi: f64,
    pub max_fps: u32,
    pub decoder: Option<String>,
    pub modes: Vec<StreamMode>,
    pub supports_png_stills: bool,
    pub hybrid: Option<HybridCaps>,
    pub active: bool,
}

impl Hello {
    pub fn parse(data: &[u8]) -> Option<Self> {
        let value: Value = serde_json::from_slice(data).ok()?;
        let obj = value.as_object()?;
        if obj.get("protocol")?.as_u64()? != 3 {
            return None;
        }
        let width = obj.get("widthPx")?.as_u64()? as u32;
        let height = obj.get("heightPx")?.as_u64()? as u32;
        if width <= 1 || height <= 1 || width > MAX_DIMENSION || height > MAX_DIMENSION {
            return None;
        }
        let device = obj
            .get("device")
            .and_then(Value::as_str)
            .unwrap_or("tablet")
            .to_string();
        let raw_dpi = obj.get("densityDpi").and_then(Value::as_f64).unwrap_or(240.0);
        let density_dpi = if raw_dpi.is_finite() && raw_dpi > 1.0 {
            raw_dpi
        } else {
            240.0
        };
        let raw_max_fps = obj
            .get("maxFps")
            .and_then(Value::as_u64)
            .unwrap_or(60) as u32;
        let max_fps = raw_max_fps.clamp(1, 240);
        let decoder = obj
            .get("decoder")
            .and_then(Value::as_str)
            .map(ToString::to_string);
        let landscape_width = width.max(height) & !1;
        let landscape_height = width.min(height) & !1;

        let mut modes = Vec::new();
        if let Some(entries) = obj.get("modes").and_then(Value::as_array) {
            for entry in entries {
                let Some(map) = entry.as_object() else {
                    continue;
                };
                let mw = map.get("widthPx").and_then(Value::as_u64).unwrap_or(0) as u32;
                let mh = map.get("heightPx").and_then(Value::as_u64).unwrap_or(0) as u32;
                if mw <= 1 || mh <= 1 || mw > MAX_DIMENSION || mh > MAX_DIMENSION {
                    continue;
                }
                let mf = map.get("maxFps").and_then(Value::as_u64).unwrap_or(60) as u32;
                let width_px = mw & !1;
                let height_px = mh & !1;
                let tx = map.get("tilesX").and_then(Value::as_u64).unwrap_or(1) as u32;
                let ty = map.get("tilesY").and_then(Value::as_u64).unwrap_or(1) as u32;
                if tx < 1
                    || ty < 1
                    || tx > 8
                    || ty > 8
                    || tx * ty > 8
                    || width_px % tx != 0
                    || height_px % ty != 0
                    || (width_px / tx) % 2 != 0
                    || (height_px / ty) % 2 != 0
                {
                    continue;
                }
                modes.push(StreamMode {
                    width_px,
                    height_px,
                    max_fps: if mf > 0 { mf } else { 60 }.clamp(1, 240),
                    tiles_x: tx,
                    tiles_y: ty,
                });
            }
        }
        if modes.is_empty() {
            modes.push(StreamMode {
                width_px: landscape_width,
                height_px: landscape_height,
                max_fps: 60,
                tiles_x: 1,
                tiles_y: 1,
            });
        }
        // Preserve input order on ties (tiled native mode listed before untiled same-area mode).
        modes.sort_by(|lhs, rhs| {
            rhs.area()
                .cmp(&lhs.area())
                .then_with(|| rhs.width_px.cmp(&lhs.width_px))
        });

        let supports_png_stills = obj
            .get("stills")
            .and_then(Value::as_array)
            .map(|arr| arr.iter().any(|v| v.as_str() == Some("png")))
            .unwrap_or(false);
        let hybrid = parse_hybrid(obj, landscape_width, landscape_height, supports_png_stills);
        let active = obj.get("active").and_then(Value::as_bool).unwrap_or(true);

        Some(Self {
            device,
            width_px: landscape_width,
            height_px: landscape_height,
            density_dpi,
            max_fps,
            decoder,
            modes,
            supports_png_stills,
            hybrid,
            active,
        })
    }

    pub fn select_mode(&self, desired_fps: u32, prefer: &str) -> (StreamMode, u32) {
        if prefer == "smoothness" {
            if let Some(mode) = self.modes.iter().find(|m| m.max_fps >= desired_fps) {
                return (mode.clone(), desired_fps.min(mode.max_fps));
            }
            let highest = self.modes.iter().map(|m| m.max_fps).max().unwrap_or(60);
            if let Some(mode) = self
                .modes
                .iter()
                .filter(|m| m.max_fps == highest)
                .max_by_key(|m| m.area())
            {
                return (mode.clone(), mode.max_fps);
            }
        }
        let mode = self.modes[0].clone();
        let fps = desired_fps.min(mode.max_fps);
        (mode, fps)
    }

    /// The hybrid plan for this tablet, or `None` to stream the classic full-size mode.
    pub fn hybrid_plan(&self, desired_fps: u32, dynamic: bool) -> Option<HybridPlan> {
        if !dynamic || !self.supports_png_stills {
            return None;
        }
        let hybrid = self.hybrid.as_ref()?;
        let native = self
            .modes
            .first()
            .filter(|m| m.width_px == self.width_px && m.height_px == self.height_px)
            .cloned();
        let cap = desired_fps.min(60);
        let mut rungs: Vec<ScaledRung> = hybrid
            .scaled
            .iter()
            .copied()
            .filter(|r| r.max_fps >= cap)
            .collect();
        if !hybrid.adaptive {
            rungs.truncate(1);
        }
        let first = *rungs.first()?;
        let fps = desired_fps.min(native.as_ref().map_or(first.max_fps, |m| m.max_fps));
        Some(HybridPlan {
            canvas_width: self.width_px,
            canvas_height: self.height_px,
            native,
            rungs,
            fps,
        })
    }
}

fn parse_hybrid(
    obj: &Map<String, Value>,
    canvas_width: u32,
    canvas_height: u32,
    supports_png_stills: bool,
) -> Option<HybridCaps> {
    if !supports_png_stills {
        return None;
    }
    let map = obj.get("hybrid")?.as_object()?;
    let mut scaled = Vec::new();
    if let Some(entries) = map.get("scaled").and_then(Value::as_array) {
        for entry in entries {
            if let Some(rung) = parse_scaled_rung(entry, canvas_width, canvas_height) {
                scaled.push(rung);
            }
        }
    }
    scaled.sort_by(|lhs, rhs| {
        rhs.area()
            .cmp(&lhs.area())
            .then_with(|| rhs.width_px.cmp(&lhs.width_px))
    });
    scaled.dedup_by(|lhs, rhs| lhs.width_px == rhs.width_px && lhs.height_px == rhs.height_px);
    scaled.truncate(MAX_HYBRID_RUNGS);
    if scaled.is_empty() {
        return None;
    }
    let adaptive = map
        .get("adaptive")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    Some(HybridCaps { scaled, adaptive })
}

fn parse_scaled_rung(value: &Value, canvas_width: u32, canvas_height: u32) -> Option<ScaledRung> {
    let map = value.as_object()?;
    let width = map.get("widthPx")?.as_u64()?;
    let height = map.get("heightPx")?.as_u64()?;
    let max_fps = map.get("maxFps").and_then(Value::as_u64).unwrap_or(60);
    let max_edge = u64::from(MAX_SCALED_EDGE);
    let canvas_area = u64::from(canvas_width) * u64::from(canvas_height);
    if width == 0
        || height == 0
        || width > max_edge
        || height > max_edge
        || width % 8 != 0
        || height % 8 != 0
        || width * height >= canvas_area
        || max_fps < u64::from(MIN_SCALED_FPS)
    {
        return None;
    }
    let rung_aspect = width * u64::from(canvas_height);
    let canvas_aspect = u64::from(canvas_width) * height;
    if rung_aspect.abs_diff(canvas_aspect) * 100 > canvas_aspect {
        return None;
    }
    Some(ScaledRung {
        width_px: width as u32,
        height_px: height as u32,
        max_fps: u32::try_from(max_fps).ok()?.min(240),
    })
}

pub fn config_payload(
    mode: &StreamMode,
    fps: u32,
    host_name: &str,
    hybrid: Option<&HybridPlan>,
) -> Vec<u8> {
    let mut value = json!({
        "protocol": 3,
        "codec": "h264",
        "widthPx": mode.width_px,
        "heightPx": mode.height_px,
        "fps": fps,
        "host": host_name,
        "tilesX": mode.tiles_x,
        "tilesY": mode.tiles_y,
        // The session paces tiled sets on PRESENTED_ACK (see `SessionWorker::tablet_behind`).
        "acks": true,
    });
    if let Some(plan) = hybrid {
        let scaled: Vec<Value> = plan
            .rungs
            .iter()
            .map(|r| json!({ "widthPx": r.width_px, "heightPx": r.height_px }))
            .collect();
        value["hybrid"] = json!({ "native": plan.native.is_some(), "scaled": scaled });
    }
    serde_json::to_vec(&value).unwrap_or_default()
}

pub fn bye_payload(reason: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({ "reason": reason })).unwrap_or_default()
}

pub fn deactivated_payload(reason: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({ "reason": reason })).unwrap_or_default()
}

pub fn pair_result_payload(accept: bool, reason: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({ "accept": accept, "reason": reason })).unwrap_or_default()
}

pub fn parse_activate(data: &[u8]) -> Option<bool> {
    let v: Value = serde_json::from_slice(data).ok()?;
    v.get("active")?.as_bool()
}

pub fn parse_pair_confirm(data: &[u8]) -> Option<bool> {
    let v: Value = serde_json::from_slice(data).ok()?;
    v.get("accept")?.as_bool()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PairMethod {
    Code,
    Usb,
    Qr,
}

impl PairMethod {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Code => "code",
            Self::Usb => "usb",
            Self::Qr => "qr",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PairRequest {
    pub method: PairMethod,
    pub nonce: [u8; 32],
    pub token_proof: Option<[u8; 32]>,
}

/// A `None` result means the payload is malformed: close without BYE and without an event.
pub fn parse_pair_request(data: &[u8]) -> Option<PairRequest> {
    let v: Value = serde_json::from_slice(data).ok()?;
    let obj = v.as_object()?;
    let method = match obj.get("method")?.as_str()? {
        "code" => PairMethod::Code,
        "usb" => PairMethod::Usb,
        "qr" => PairMethod::Qr,
        _ => return None,
    };
    let nonce_bytes = B64.decode(obj.get("nonce")?.as_str()?).ok()?;
    let nonce: [u8; 32] = nonce_bytes.try_into().ok()?;
    let token_proof = if method == PairMethod::Qr {
        let proof_bytes = URL_SAFE_NO_PAD
            .decode(obj.get("tokenProof")?.as_str()?)
            .ok()?;
        Some(proof_bytes.try_into().ok()?)
    } else {
        None
    };
    Some(PairRequest {
        method,
        nonce,
        token_proof,
    })
}

pub fn host_confirm_payload(known: bool) -> Vec<u8> {
    if known {
        br#"{"known":true}"#.to_vec()
    } else {
        br#"{"known":false}"#.to_vec()
    }
}

pub fn cleartext_bye_payload(reason: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({ "protocol": 3, "reason": reason })).unwrap_or_default()
}

pub fn encode_cleartext_frame(msg_type: u8, payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(5 + payload.len());
    out.push(msg_type);
    out.extend_from_slice(&(payload.len() as u32).to_be_bytes());
    out.extend_from_slice(payload);
    out
}

pub fn encode_video_frame_payload(pts_micros: u64, keyframe: bool, annex_b: &[u8]) -> Vec<u8> {
    let mut payload = Vec::with_capacity(9 + annex_b.len());
    payload.extend_from_slice(&pts_micros.to_be_bytes());
    payload.push(if keyframe { 0x01 } else { 0x00 });
    payload.extend_from_slice(annex_b);
    payload
}

pub fn encode_tile_payload(
    pts_micros: u64,
    keyframe: bool,
    tile_index: u8,
    tile_mask: u8,
    annex_b: &[u8],
) -> Vec<u8> {
    let mut payload = Vec::with_capacity(11 + annex_b.len());
    payload.extend_from_slice(&pts_micros.to_be_bytes());
    payload.push(if keyframe { 0x01 } else { 0x00 });
    payload.push(tile_index);
    payload.push(tile_mask);
    payload.extend_from_slice(annex_b);
    payload
}

pub fn encode_scaled_frame_payload(
    pts_micros: u64,
    keyframe: bool,
    prime: bool,
    rung: u8,
    width_px: u16,
    height_px: u16,
    annex_b: &[u8],
) -> Vec<u8> {
    let mut payload = Vec::with_capacity(14 + annex_b.len());
    payload.extend_from_slice(&pts_micros.to_be_bytes());
    payload.push(u8::from(keyframe) | (u8::from(prime) << 1));
    payload.push(rung);
    payload.extend_from_slice(&width_px.to_be_bytes());
    payload.extend_from_slice(&height_px.to_be_bytes());
    payload.extend_from_slice(annex_b);
    payload
}

pub fn read_f32_be(bytes: &[u8], offset: usize) -> Option<f32> {
    let slice: [u8; 4] = bytes.get(offset..offset + 4)?.try_into().ok()?;
    Some(f32::from_be_bytes(slice))
}

/// Tablet and decode timings a hybrid tablet adds to PRESENTED_ACK.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AckStats {
    pub tablet_us: u32,
    pub decode_us: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PresentedAck {
    pub pts_micros: u64,
    pub stats: Option<AckStats>,
}

/// PRESENTED_ACK payload: the pts of the set the tablet showed, plus its timings when sent.
pub fn parse_presented_ack(payload: &[u8]) -> Option<PresentedAck> {
    let pts_micros = u64::from_be_bytes(payload.get(..8)?.try_into().ok()?);
    let stats = if payload.len() >= 16 {
        Some(AckStats {
            tablet_us: u32::from_be_bytes(payload[8..12].try_into().ok()?),
            decode_us: u32::from_be_bytes(payload[12..16].try_into().ok()?),
        })
    } else {
        None
    };
    Some(PresentedAck { pts_micros, stats })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn config_advertises_acks_and_parses_presented_ack() {
        let mode = StreamMode {
            width_px: 2400,
            height_px: 1600,
            max_fps: 60,
            tiles_x: 2,
            tiles_y: 2,
        };
        let v: Value = serde_json::from_slice(&config_payload(&mode, 60, "pc", None)).unwrap();
        assert_eq!(v["acks"], Value::Bool(true));
        assert_eq!(v.get("cursor"), None);
        assert_eq!(v.get("hybrid"), None);
    }

    #[test]
    fn hello_with_client_cursor_still_parses() {
        let raw = br#"{"protocol":3,"device":"tab","widthPx":2400,"heightPx":1600,
            "densityDpi":240,"maxFps":120,"stills":["png"],"cursor":["png"],"active":true}"#;
        assert!(Hello::parse(raw).is_some());
    }

    #[test]
    fn parses_v3_hello_and_selects_modes() {
        let raw = br#"{
            "protocol": 3,
            "device": "TCL TAB A1 Plus",
            "widthPx": 2400,
            "heightPx": 1600,
            "densityDpi": 240,
            "maxFps": 120,
            "stills": ["png"],
            "active": false,
            "modes": [
                {"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2},
                {"widthPx":2400,"heightPx":1600,"maxFps":30},
                {"widthPx":1920,"heightPx":1280,"maxFps":60},
                {"widthPx":1600,"heightPx":1066,"maxFps":120}
            ]
        }"#;
        let hello = Hello::parse(raw).expect("valid v2 hello");
        assert!(hello.supports_png_stills);
        assert!(!hello.active);

        let (sharp, sharp_fps) = hello.select_mode(60, "sharpness");
        assert_eq!((sharp.width_px, sharp.height_px, sharp.tiles_x, sharp.tiles_y, sharp_fps), (2400, 1600, 2, 2, 60));

        let (smooth, smooth_fps) = hello.select_mode(120, "smoothness");
        assert_eq!((smooth.width_px, smooth.height_px, smooth_fps), (1600, 1066, 120));
    }

    #[test]
    fn rejects_v1_hello() {
        let raw = br#"{"protocol":1,"device":"old","widthPx":1920,"heightPx":1200}"#;
        assert!(Hello::parse(raw).is_none());
    }

    const HYBRID_HELLO: &[u8] = br#"{
        "protocol": 3,
        "device": "TCL TAB A1 Plus",
        "widthPx": 2400,
        "heightPx": 1600,
        "densityDpi": 240,
        "maxFps": 120,
        "stills": ["png"],
        "modes": [{"widthPx":2400,"heightPx":1600,"maxFps":30,"tilesX":2,"tilesY":2}],
        "hybrid": {"scaled": [
            {"widthPx":1632,"heightPx":1088,"maxFps":60},
            {"widthPx":1440,"heightPx":960,"maxFps":60},
            {"widthPx":1200,"heightPx":800,"maxFps":60}
        ], "adaptive": true}
    }"#;

    #[test]
    fn parses_hybrid_caps_largest_first() {
        let hello = Hello::parse(HYBRID_HELLO).expect("valid hybrid hello");
        let hybrid = hello.hybrid.expect("hybrid caps");
        assert!(hybrid.adaptive);
        let sizes: Vec<(u32, u32)> = hybrid
            .scaled
            .iter()
            .map(|r| (r.width_px, r.height_px))
            .collect();
        assert_eq!(sizes, vec![(1632, 1088), (1440, 960), (1200, 800)]);
        assert!((hybrid.scaled[0].megapixels() - 1.775616).abs() < 1e-9);
    }

    #[test]
    fn drops_hybrid_rungs_that_fail_validation() {
        let raw = br#"{
            "protocol": 3, "device": "tab", "widthPx": 2400, "heightPx": 1600, "stills": ["png"],
            "hybrid": {"scaled": [
                {"widthPx":1632,"heightPx":1088,"maxFps":60},
                {"widthPx":1441,"heightPx":960,"maxFps":60},
                {"widthPx":1600,"heightPx":1088,"maxFps":60},
                {"widthPx":2400,"heightPx":1600,"maxFps":60},
                {"widthPx":8000,"heightPx":5332,"maxFps":60},
                {"widthPx":1200,"heightPx":800,"maxFps":29}
            ]}
        }"#;
        let hello = Hello::parse(raw).expect("valid hello");
        let hybrid = hello.hybrid.expect("hybrid caps");
        let sizes: Vec<(u32, u32)> = hybrid
            .scaled
            .iter()
            .map(|r| (r.width_px, r.height_px))
            .collect();
        assert_eq!(sizes, vec![(1632, 1088)]);
    }

    #[test]
    fn keeps_the_four_largest_hybrid_rungs() {
        let raw = br#"{
            "protocol": 3, "device": "tab", "widthPx": 2400, "heightPx": 1600, "stills": ["png"],
            "hybrid": {"scaled": [
                {"widthPx":1440,"heightPx":960,"maxFps":60},
                {"widthPx":2160,"heightPx":1440,"maxFps":60},
                {"widthPx":1200,"heightPx":800,"maxFps":60},
                {"widthPx":1920,"heightPx":1280,"maxFps":60},
                {"widthPx":1680,"heightPx":1120,"maxFps":60},
                {"widthPx":1632,"heightPx":1088,"maxFps":60}
            ]}
        }"#;
        let hello = Hello::parse(raw).expect("valid hello");
        let hybrid = hello.hybrid.expect("hybrid caps");
        assert!(!hybrid.adaptive);
        let sizes: Vec<(u32, u32)> = hybrid
            .scaled
            .iter()
            .map(|r| (r.width_px, r.height_px))
            .collect();
        assert_eq!(
            sizes,
            vec![(2160, 1440), (1920, 1280), (1680, 1120), (1632, 1088)]
        );
    }

    #[test]
    fn ignores_hybrid_without_png_stills_or_as_object() {
        let no_stills = br#"{
            "protocol": 3, "device": "tab", "widthPx": 2400, "heightPx": 1600,
            "hybrid": {"scaled": [{"widthPx":1632,"heightPx":1088,"maxFps":60}]}
        }"#;
        assert!(Hello::parse(no_stills).unwrap().hybrid.is_none());

        let not_an_object = br#"{
            "protocol": 3, "device": "tab", "widthPx": 2400, "heightPx": 1600,
            "stills": ["png"], "hybrid": true
        }"#;
        assert!(Hello::parse(not_an_object).unwrap().hybrid.is_none());
    }

    #[test]
    fn hybrid_plan_uses_the_native_mode() {
        let hello = Hello::parse(HYBRID_HELLO).expect("valid hybrid hello");
        let plan = hello.hybrid_plan(120, true).expect("hybrid plan");
        assert_eq!((plan.canvas_width, plan.canvas_height), (2400, 1600));
        let native = plan.native.expect("native mode");
        assert_eq!(
            (
                native.width_px,
                native.height_px,
                native.tiles_x,
                native.tiles_y
            ),
            (2400, 1600, 2, 2)
        );
        assert_eq!(plan.fps, 30);
        assert_eq!(plan.rungs.len(), 3);
    }

    #[test]
    fn hybrid_plan_without_native_mode_uses_the_top_rung() {
        let raw = br#"{
            "protocol": 3, "device": "tab", "widthPx": 2400, "heightPx": 1600, "stills": ["png"],
            "modes": [{"widthPx":1920,"heightPx":1280,"maxFps":60}],
            "hybrid": {"scaled": [{"widthPx":1632,"heightPx":1088,"maxFps":60}]}
        }"#;
        let hello = Hello::parse(raw).expect("valid hello");
        let plan = hello.hybrid_plan(120, true).expect("hybrid plan");
        assert!(plan.native.is_none());
        assert_eq!(plan.fps, 60);
    }

    #[test]
    fn hybrid_plan_needs_dynamic_resolution_and_a_rung() {
        let hello = Hello::parse(HYBRID_HELLO).expect("valid hybrid hello");
        assert!(hello.hybrid_plan(60, false).is_none());

        let mut unadaptive = Hello::parse(HYBRID_HELLO).expect("valid hybrid hello");
        unadaptive.hybrid.as_mut().unwrap().adaptive = false;
        let plan = unadaptive.hybrid_plan(60, true).expect("hybrid plan");
        assert_eq!(plan.rungs.len(), 1);
        assert_eq!(plan.rungs[0].width_px, 1632);

        let slow = br#"{
            "protocol": 3, "device": "tab", "widthPx": 2400, "heightPx": 1600, "stills": ["png"],
            "hybrid": {"scaled": [{"widthPx":1632,"heightPx":1088,"maxFps":48}]}
        }"#;
        let slow = Hello::parse(slow).expect("valid hello");
        assert!(slow.hybrid_plan(60, true).is_none());
        assert!(slow.hybrid_plan(30, true).is_some());
    }

    #[test]
    fn config_advertises_hybrid_only_when_planned() {
        let hello = Hello::parse(HYBRID_HELLO).expect("valid hybrid hello");
        let mode = hello.modes[0].clone();
        let plan = hello.hybrid_plan(60, true).expect("hybrid plan");

        let plain: Value = serde_json::from_slice(&config_payload(&mode, 60, "pc", None)).unwrap();
        assert_eq!(plain.get("hybrid"), None);

        let v: Value =
            serde_json::from_slice(&config_payload(&mode, 60, "pc", Some(&plan))).unwrap();
        assert_eq!(v["hybrid"]["native"], Value::Bool(true));
        assert_eq!(v["hybrid"]["scaled"][0]["widthPx"], json!(1632));
        assert_eq!(v["hybrid"]["scaled"][0]["heightPx"], json!(1088));
        assert_eq!(v["hybrid"]["scaled"].as_array().unwrap().len(), 3);
        assert_eq!(v["fps"], json!(60));
    }

    #[test]
    fn encodes_scaled_frame_header_big_endian() {
        let payload = encode_scaled_frame_payload(
            0x0102_0304_0506_0708,
            true,
            true,
            2,
            1632,
            1088,
            &[0x00, 0x00, 0x01, 0x65],
        );
        assert_eq!(payload.len(), 14 + 4);
        assert_eq!(&payload[..8], &0x0102_0304_0506_0708u64.to_be_bytes());
        assert_eq!(payload[8], 0x03);
        assert_eq!(payload[9], 2);
        assert_eq!(&payload[10..12], &1632u16.to_be_bytes());
        assert_eq!(&payload[12..14], &1088u16.to_be_bytes());
        assert_eq!(&payload[14..], &[0x00, 0x00, 0x01, 0x65]);

        let plain = encode_scaled_frame_payload(0, false, false, 0, 1200, 800, &[]);
        assert_eq!(plain.len(), 14);
        assert_eq!(plain[8], 0x00);
    }

    #[test]
    fn parses_eight_and_sixteen_byte_acks() {
        let pts = 0x0102_0304_0506_0708u64;
        let short = parse_presented_ack(&pts.to_be_bytes()).expect("8-byte ack");
        assert_eq!(short.pts_micros, pts);
        assert_eq!(short.stats, None);

        let mut long = pts.to_be_bytes().to_vec();
        long.extend_from_slice(&1_500u32.to_be_bytes());
        long.extend_from_slice(&2_500u32.to_be_bytes());
        let full = parse_presented_ack(&long).expect("16-byte ack");
        assert_eq!(full.pts_micros, pts);
        assert_eq!(
            full.stats,
            Some(AckStats {
                tablet_us: 1_500,
                decode_us: 2_500
            })
        );

        assert!(parse_presented_ack(&long[..12]).unwrap().stats.is_none());
        assert!(parse_presented_ack(&[1, 2, 3]).is_none());
    }

    #[test]
    fn parses_the_three_pair_request_methods() {
        let nonce = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=";
        let code = format!(r#"{{"method":"code","nonce":"{}"}}"#, nonce);
        let parsed = parse_pair_request(code.as_bytes()).expect("code request");
        assert_eq!(parsed.method, PairMethod::Code);
        assert_eq!(parsed.nonce[0], 0);
        assert_eq!(parsed.nonce[31], 0x1f);
        assert!(parsed.token_proof.is_none());

        let usb = format!(r#"{{"method":"usb","nonce":"{}"}}"#, nonce);
        assert_eq!(parse_pair_request(usb.as_bytes()).unwrap().method, PairMethod::Usb);

        let qr = format!(
            r#"{{"method":"qr","nonce":"{}","tokenProof":"syE6eSgtpVVkEwpbFT8m_0re38FO1QfjTn2jOT5-As0"}}"#,
            nonce
        );
        let parsed = parse_pair_request(qr.as_bytes()).expect("qr request");
        assert_eq!(parsed.method, PairMethod::Qr);
        assert!(parsed.token_proof.is_some());
    }

    #[test]
    fn rejects_malformed_pair_requests() {
        assert!(parse_pair_request(b"").is_none());
        assert!(parse_pair_request(b"{}").is_none());
        assert!(parse_pair_request(br#"{"method":"code"}"#).is_none());
        assert!(parse_pair_request(br#"{"method":"other","nonce":"AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="}"#).is_none());
        assert!(parse_pair_request(
            br#"{"method":"code","nonce":"AAECAwQFBgcICQoLDA0ODw=="}"#
        )
        .is_none());
        // Missing tokenProof on a qr request, padded or standard-alphabet proofs.
        assert!(parse_pair_request(
            br#"{"method":"qr","nonce":"AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="}"#
        )
        .is_none());
        assert!(parse_pair_request(
            br#"{"method":"qr","nonce":"AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=","tokenProof":"syE6eSgtpVVkEwpbFT8m/0re38FO1QfjTn2jOT5+As0="}"#
        )
        .is_none());
        assert!(parse_pair_request(
            br#"{"method":"qr","nonce":"AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=","tokenProof":"short"}"#
        )
        .is_none());
    }

    #[test]
    fn builds_host_confirm_and_cleartext_bye_payloads() {
        assert_eq!(host_confirm_payload(true), b"{\"known\":true}".to_vec());
        assert_eq!(host_confirm_payload(false), b"{\"known\":false}".to_vec());
        let bye: Value = serde_json::from_slice(&cleartext_bye_payload("invalid handshake")).unwrap();
        assert_eq!(bye["protocol"], json!(3));
        assert_eq!(bye["reason"], json!("invalid handshake"));
    }
}
