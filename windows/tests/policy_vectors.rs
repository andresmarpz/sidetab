use std::fs;
use std::path::PathBuf;

use serde_json::Value;

use sidetab_engine::policy::{MotionPolicy, Rep, Transport};

fn vectors() -> Value {
    let path =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../docs/test-vectors/hybrid-policy.json");
    let text = fs::read_to_string(&path)
        .unwrap_or_else(|e| panic!("could not read {}: {}", path.display(), e));
    serde_json::from_str(&text).expect("valid hybrid-policy.json")
}

fn rep(value: &Value) -> Rep {
    match value.as_str() {
        Some("n") => Rep::Native,
        Some("s") => Rep::Scaled,
        other => panic!("unknown rep {other:?}"),
    }
}

#[test]
fn policy_vectors() {
    let vectors = vectors();
    let cases = vectors["cases"].as_array().expect("cases array");
    let mut failures: Vec<String> = Vec::new();

    for case in cases {
        let name = case["name"].as_str().expect("case name");
        let config = &case["config"];
        let transport = match config["transport"].as_str() {
            Some("usb") => Transport::Usb,
            Some("wifi") => Transport::Wifi,
            other => panic!("{name}: unknown transport {other:?}"),
        };
        let rung_mps = config["rung_mps"]
            .as_array()
            .expect("rung_mps array")
            .iter()
            .map(|v| v.as_f64().expect("rung_mps value"))
            .collect();
        let mut policy = MotionPolicy::new(
            config["fps"].as_u64().expect("fps") as u32,
            transport,
            config["has_native"].as_bool().expect("has_native"),
            config["native_tiles"].as_u64().expect("native_tiles") as u32,
            config["native_tile_mp"].as_f64().expect("native_tile_mp"),
            config["native_untiled_mp"]
                .as_f64()
                .expect("native_untiled_mp"),
            rung_mps,
        );

        let events = case["events"].as_array().expect("events array");
        let expected = case["expect"].as_array().expect("expect array");
        let mut seen = 0;

        for (event_index, event) in events.iter().enumerate() {
            match event["type"].as_str().expect("event type") {
                "decide" => {
                    let got = policy.decide(
                        event["now"].as_i64().expect("now"),
                        event["p"].as_u64().expect("p") as u32,
                        event["a"].as_f64().expect("a"),
                        event["unknown"].as_bool().expect("unknown"),
                    );
                    let want = expected
                        .get(seen)
                        .unwrap_or_else(|| panic!("{name}: no expectation for decide {seen}"));
                    seen += 1;
                    let want_rep = rep(&want["rep"]);
                    let want_rung = want["rung"].as_u64().map(|r| r as usize);
                    let want_reason = want["reason"].as_str().expect("reason");
                    if got.rep != want_rep || got.rung != want_rung || got.reason != want_reason {
                        failures.push(format!(
                            "{name}: event {event_index}: expected {}/{}/{} got {}/{}/{}",
                            rep_str(want_rep),
                            rung_str(want_rung),
                            want_reason,
                            rep_str(got.rep),
                            rung_str(got.rung),
                            got.reason,
                        ));
                    }
                }
                "encoded" => policy.on_encoded(
                    rep(&event["rep"]),
                    event["unit"].as_u64().expect("unit") as usize,
                    event["encodeUs"].as_f64().expect("encodeUs"),
                    event["bytes"].as_u64().expect("bytes") as u32,
                ),
                "ack" => policy.on_ack(
                    event["now"].as_i64().expect("now"),
                    rep(&event["rep"]),
                    event["unit"].as_u64().expect("unit") as usize,
                    event["cls"].as_u64().expect("cls") as usize,
                    event["tabletUs"].as_i64().expect("tabletUs"),
                    event["turnaroundUs"].as_i64().expect("turnaroundUs"),
                    event["bytes"].as_u64().expect("bytes") as u32,
                    event["clean"].as_bool().unwrap_or(true),
                    event["decodeUs"].as_i64(),
                ),
                "skip" => policy.on_skip(event["now"].as_i64().expect("now")),
                "backlog" => policy.on_backlog(
                    event["now"].as_i64().expect("now"),
                    event["bytes"].as_u64().expect("bytes") as u32,
                ),
                other => panic!("{name}: unknown event type {other:?}"),
            }
        }

        assert_eq!(
            seen,
            expected.len(),
            "{name}: {} decides, {} expectations",
            seen,
            expected.len()
        );
    }

    assert!(
        failures.is_empty(),
        "{} policy vector mismatch(es):\n{}",
        failures.len(),
        failures.join("\n")
    );
}

fn rep_str(rep: Rep) -> &'static str {
    match rep {
        Rep::Native => "n",
        Rep::Scaled => "s",
    }
}

fn rung_str(rung: Option<usize>) -> String {
    match rung {
        Some(rung) => rung.to_string(),
        None => "None".to_string(),
    }
}
