use serde_json::{json, Value};

pub const MAX_INCOMING_PAYLOAD: usize = 4 * 1024 * 1024;
const MAX_DIMENSION: u32 = 16_384;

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
    // Host -> client messages this engine does not send (see docs/protocol.md):
    // TELEMETRY 0x8A, CURSOR_SHAPE 0x8B, CURSOR_POS 0x8C. Not sending CURSOR_SHAPE keeps a
    // tablet that asked for `"cursor":["png"]` showing the pointer baked into the video.
    pub const HOST_HELLO: u8 = 0x90;
    pub const PAIR_RESULT: u8 = 0x91;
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
    pub active: bool,
}

impl Hello {
    pub fn parse(data: &[u8]) -> Option<Self> {
        let value: Value = serde_json::from_slice(data).ok()?;
        let obj = value.as_object()?;
        if obj.get("protocol")?.as_u64()? != 2 {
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
        let landscape_width = width.max(height);
        let landscape_height = width.min(height);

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
                width_px: landscape_width & !1,
                height_px: landscape_height & !1,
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
        let active = obj.get("active").and_then(Value::as_bool).unwrap_or(true);

        Some(Self {
            device,
            width_px: landscape_width & !1,
            height_px: landscape_height & !1,
            density_dpi,
            max_fps,
            decoder,
            modes,
            supports_png_stills,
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
}

pub fn config_payload(mode: &StreamMode, fps: u32, host_name: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({
        "protocol": 2,
        "codec": "h264",
        "widthPx": mode.width_px,
        "heightPx": mode.height_px,
        "fps": fps,
        "host": host_name,
        "tilesX": mode.tiles_x,
        "tilesY": mode.tiles_y,
        // The session paces tiled sets on PRESENTED_ACK (see `SessionWorker::tablet_behind`).
        "acks": true,
    }))
    .unwrap_or_default()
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

pub fn read_f32_be(bytes: &[u8], offset: usize) -> Option<f32> {
    let slice: [u8; 4] = bytes.get(offset..offset + 4)?.try_into().ok()?;
    Some(f32::from_be_bytes(slice))
}

/// PRESENTED_ACK payload: the pts of the set the tablet showed.
pub fn parse_presented_ack(payload: &[u8]) -> Option<u64> {
    let bytes: [u8; 8] = payload.get(..8)?.try_into().ok()?;
    Some(u64::from_be_bytes(bytes))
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
        let v: Value = serde_json::from_slice(&config_payload(&mode, 60, "pc")).unwrap();
        assert_eq!(v["acks"], Value::Bool(true));
        assert_eq!(v.get("cursor"), None);
        assert_eq!(
            parse_presented_ack(&0x0102_0304_0506_0708u64.to_be_bytes()),
            Some(0x0102_0304_0506_0708)
        );
        assert_eq!(parse_presented_ack(&[1, 2, 3]), None);
    }

    #[test]
    fn hello_with_client_cursor_still_parses() {
        let raw = br#"{"protocol":2,"device":"tab","widthPx":2400,"heightPx":1600,
            "densityDpi":240,"maxFps":120,"stills":["png"],"cursor":["png"],"active":true}"#;
        assert!(Hello::parse(raw).is_some());
    }

    #[test]
    fn parses_v2_hello_and_selects_modes() {
        let raw = br#"{
            "protocol": 2,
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
}
