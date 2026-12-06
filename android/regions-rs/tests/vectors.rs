//! The shared vectors in docs/test-vectors/regions-v1.json: every message decodes to its
//! expected RGBA SHA-256, every invalid payload is rejected, and random input never panics.

use sha2::{Digest, Sha256};
use sidetab_regions::{decompress, expand_rgba, parse_header};
use std::fs;
use std::path::PathBuf;

fn vectors() -> serde_json::Value {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../docs/test-vectors/regions-v1.json");
    let text = fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
    serde_json::from_str(&text).expect("regions-v1.json is not valid JSON")
}

fn messages<'a>(vectors: &'a serde_json::Value, key: &str) -> &'a Vec<serde_json::Value> {
    vectors[key].as_array().unwrap_or_else(|| panic!("{key} is not an array"))
}

fn payload_of(value: &serde_json::Value) -> Vec<u8> {
    let hex = value["payloadHex"].as_str().expect("payloadHex");
    hex::decode(hex).expect("payloadHex is not hex")
}

fn decode_and_hash(value: &serde_json::Value) -> String {
    let payload = payload_of(value);
    let canvas_w = value["canvasW"].as_u64().expect("canvasW") as u32;
    let canvas_h = value["canvasH"].as_u64().expect("canvasH") as u32;
    let max_raw = canvas_w * canvas_h * 3;
    let header = parse_header(&payload, canvas_w, canvas_h, max_raw)
        .unwrap_or_else(|error| panic!("{} did not parse: {error:?}", value["name"]));

    assert_eq!(header.pts_us, value["ptsUs"].as_u64().unwrap());
    assert_eq!(header.flags, value["flags"].as_u64().unwrap() as u8);
    assert_eq!(header.codec as u8, value["codec"].as_u64().unwrap() as u8);
    assert_eq!(header.refresh(), (header.flags & 1) != 0);
    let rects = value["rects"].as_array().expect("rects");
    assert_eq!(header.rects.len(), rects.len());
    for (rect, json) in header.rects.iter().zip(rects) {
        let values: Vec<u64> = json.as_array().unwrap().iter().map(|v| v.as_u64().unwrap()).collect();
        assert_eq!(
            (rect.x as u64, rect.y as u64, rect.w as u64, rect.h as u64),
            (values[0], values[1], values[2], values[3])
        );
    }
    assert_eq!(header.raw_len(), value["rawBytes"].as_u64().unwrap());

    let mut rgb = vec![0u8; header.raw_len() as usize];
    decompress(header.codec, &payload[header.data_offset..], &header.chunks, &mut rgb)
        .unwrap_or_else(|error| panic!("{} did not decompress: {error:?}", value["name"]));
    let mut rgba = vec![0u8; rgb.len() / 3 * 4];
    assert_eq!(expand_rgba(&rgb, &mut rgba), rgb.len() / 3);
    hex::encode(Sha256::digest(&rgba))
}

#[test]
fn every_message_decodes_to_its_expected_rgba() {
    let vectors = vectors();
    for key in ["messages", "zstdMessages", "lz4Messages"] {
        let list = messages(&vectors, key);
        assert!(!list.is_empty(), "{key} is empty");
        for value in list {
            let expected = value["rgbaSha256"].as_str().expect("rgbaSha256");
            assert_eq!(
                decode_and_hash(value),
                expected,
                "{key}: {}",
                value["name"].as_str().unwrap_or("?")
            );
        }
    }
}

#[test]
fn parse_stage_invalid_payloads_are_rejected() {
    let vectors = vectors();
    let mut checked = 0;
    for value in messages(&vectors, "invalid") {
        if value["stage"].as_str() != Some("parse") {
            continue;
        }
        let payload = payload_of(value);
        let canvas_w = value["canvasW"].as_u64().unwrap() as u32;
        let canvas_h = value["canvasH"].as_u64().unwrap() as u32;
        let max_raw = value["maxRawBytes"].as_u64().unwrap() as u32;
        let result = parse_header(&payload, canvas_w, canvas_h, max_raw);
        assert!(
            result.is_err(),
            "{} parsed but must be rejected",
            value["name"].as_str().unwrap_or("?")
        );
        checked += 1;
    }
    assert!(checked > 0, "no parse-stage invalid vectors");
}

#[test]
fn decode_stage_invalid_payloads_fail_to_decompress() {
    let vectors = vectors();
    let mut checked = 0;
    for value in messages(&vectors, "invalid") {
        if value["stage"].as_str() != Some("decode") {
            continue;
        }
        let payload = payload_of(value);
        let canvas_w = value["canvasW"].as_u64().unwrap() as u32;
        let canvas_h = value["canvasH"].as_u64().unwrap() as u32;
        let max_raw = value["maxRawBytes"].as_u64().unwrap() as u32;
        let header = parse_header(&payload, canvas_w, canvas_h, max_raw)
            .unwrap_or_else(|error| panic!("{} must parse: {error:?}", value["name"]));
        let mut rgb = vec![0u8; header.raw_len() as usize];
        let result = decompress(
            header.codec,
            &payload[header.data_offset..],
            &header.chunks,
            &mut rgb,
        );
        assert!(
            result.is_err(),
            "{} decompressed but must be rejected",
            value["name"].as_str().unwrap_or("?")
        );
        checked += 1;
    }
    assert!(checked > 0, "no decode-stage invalid vectors");
}

/// A deterministic generator, so a failure can be reproduced.
struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }

    fn below(&mut self, limit: usize) -> usize {
        (self.next() % limit as u64) as usize
    }
}

#[test]
fn random_and_mutated_input_never_panics() {
    let vectors = vectors();
    let mut corpus: Vec<Vec<u8>> = Vec::new();
    for key in ["messages", "zstdMessages", "lz4Messages", "invalid"] {
        for value in messages(&vectors, key) {
            corpus.push(payload_of(value));
        }
    }
    // The 26 invalid payloads include an 8 KB one; keep a bounded slice for speed.
    let mut rng = Rng(0x9E37_79B9_7F4A_7C15);
    for iteration in 0..10_000 {
        let input = if iteration % 4 == 0 {
            let len = rng.below(4096);
            (0..len).map(|_| (rng.next() & 0xFF) as u8).collect()
        } else {
            let mut base = corpus[rng.below(corpus.len())].clone();
            let edits = 1 + rng.below(4);
            for _ in 0..edits {
                if base.is_empty() {
                    break;
                }
                match rng.below(3) {
                    0 => {
                        let at = rng.below(base.len());
                        base[at] ^= 1 << rng.below(8);
                    }
                    1 => {
                        let keep = rng.below(base.len());
                        base.truncate(keep);
                    }
                    _ => base.push((rng.next() & 0xFF) as u8),
                }
            }
            base
        };
        let canvas_w = 136;
        let canvas_h = 72;
        let max_raw = canvas_w * canvas_h * 3;
        if let Ok(header) = parse_header(&input, canvas_w, canvas_h, max_raw) {
            let mut rgb = vec![0u8; header.raw_len() as usize];
            let _ = decompress(
                header.codec,
                &input[header.data_offset..],
                &header.chunks,
                &mut rgb,
            );
            let mut rgba = vec![0u8; rgb.len() / 3 * 4];
            let _ = expand_rgba(&rgb, &mut rgba);
        }
    }
}
