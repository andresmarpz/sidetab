//! Lightweight per-stage latency telemetry.
//!
//! Hot paths call [`record`] with a stage name and a duration. The session worker drains the
//! samples once a second and logs one `[perf]` line to stderr with p50 / p95 / max per stage, so
//! capture, color conversion, each tile's MFT and the network send can be told apart.
//!
//! Stage names (all milliseconds):
//! - `cap.acquire`   time blocked in `AcquireNextFrame` before a frame arrived
//! - `cap.copy`      dirty/move rect readout + desktop texture copy
//! - `cap.cursor`    cursor compositing onto the GPU frame
//! - `cap.still`     full-frame BGRA readback for lossless stills (runs off the capture thread)
//! - `slot`          time a captured frame waited in the latest-frame slot before dispatch
//! - `tN.vp`         tile N: BGRA->NV12 VideoProcessorBlt + sample setup
//! - `tN.wait_in`    tile N: waiting for the async MFT's METransformNeedInput
//! - `tN.mft`        tile N: ProcessInput -> METransformHaveOutput -> ProcessOutput
//! - `tN.total`      tile N: whole `encode()` call
//! - `set.encode`    dispatch of a tile set -> last tile of that set encoded
//! - `set.e2e`       capture -> tile set handed to the socket writer
//! - `send.write`    socket writer: time to write one tile set (incl. DIRTY) to TCP

use std::collections::BTreeMap;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

const MAX_SAMPLES_PER_STAGE: usize = 4096;

fn registry() -> &'static Mutex<BTreeMap<String, Vec<f32>>> {
    static REG: OnceLock<Mutex<BTreeMap<String, Vec<f32>>>> = OnceLock::new();
    REG.get_or_init(|| Mutex::new(BTreeMap::new()))
}

/// Records one sample for `stage`.
pub fn record(stage: &str, d: Duration) {
    record_ms(stage, d.as_secs_f64() * 1000.0);
}

pub fn record_ms(stage: &str, ms: f64) {
    let mut reg = registry().lock().unwrap_or_else(|e| e.into_inner());
    if let Some(v) = reg.get_mut(stage) {
        if v.len() < MAX_SAMPLES_PER_STAGE {
            v.push(ms as f32);
        }
        return;
    }
    reg.insert(stage.to_string(), vec![ms as f32]);
}

/// Records the time elapsed since `start` for `stage`.
pub fn since(stage: &str, start: Instant) {
    record(stage, start.elapsed());
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct StageSummary {
    pub count: usize,
    pub p50: f64,
    pub p95: f64,
    pub max: f64,
}

fn percentile(sorted: &[f32], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let rank = ((sorted.len() as f64 - 1.0) * p).round() as usize;
    sorted[rank.min(sorted.len() - 1)] as f64
}

pub fn summarize(samples: &mut [f32]) -> StageSummary {
    samples.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    StageSummary {
        count: samples.len(),
        p50: percentile(samples, 0.5),
        p95: percentile(samples, 0.95),
        max: samples.last().copied().unwrap_or(0.0) as f64,
    }
}

/// Takes every sample recorded since the last drain and summarizes it per stage.
pub fn drain() -> BTreeMap<String, StageSummary> {
    let taken = {
        let mut reg = registry().lock().unwrap_or_else(|e| e.into_inner());
        std::mem::take(&mut *reg)
    };
    taken
        .into_iter()
        .filter(|(_, v)| !v.is_empty())
        .map(|(k, mut v)| {
            let s = summarize(&mut v);
            (k, s)
        })
        .collect()
}

/// Drains and formats one log line: `stage n=.. p50/p95/max` for each stage.
pub fn drain_line() -> Option<String> {
    let stages = drain();
    if stages.is_empty() {
        return None;
    }
    let parts: Vec<String> = stages
        .iter()
        .map(|(k, s)| format!("{}={:.1}/{:.1}/{:.1}(n{})", k, s.p50, s.p95, s.max, s.count))
        .collect();
    Some(parts.join(" "))
}

/// Per-tile stage name, e.g. `tile_stage(2, "mft")` -> `"t2.mft"`.
pub fn tile_stage(tile: usize, stage: &str) -> String {
    format!("t{}.{}", tile, stage)
}

/// Fast static lookup for common tile stage names to avoid per-frame heap allocations.
fn static_tile_stage(tile: usize, stage: &str) -> Option<&'static str> {
    match (tile, stage) {
        (0, "vp") => Some("t0.vp"),
        (0, "wait_in") => Some("t0.wait_in"),
        (0, "mft") => Some("t0.mft"),
        (0, "total") => Some("t0.total"),
        (1, "vp") => Some("t1.vp"),
        (1, "wait_in") => Some("t1.wait_in"),
        (1, "mft") => Some("t1.mft"),
        (1, "total") => Some("t1.total"),
        (2, "vp") => Some("t2.vp"),
        (2, "wait_in") => Some("t2.wait_in"),
        (2, "mft") => Some("t2.mft"),
        (2, "total") => Some("t2.total"),
        (3, "vp") => Some("t3.vp"),
        (3, "wait_in") => Some("t3.wait_in"),
        (3, "mft") => Some("t3.mft"),
        (3, "total") => Some("t3.total"),
        _ => None,
    }
}

thread_local! {
    static THREAD_TILE: std::cell::Cell<Option<usize>> = const { std::cell::Cell::new(None) };
}

/// Tags the current (encoder) thread with its tile index so encoder internals can record
/// per-tile stages without threading the index through the `VideoEncoder` API.
pub fn set_thread_tile(tile: usize) {
    THREAD_TILE.with(|t| t.set(Some(tile)));
}

/// Records `stage` for the current thread's tile (`tN.stage`), or `enc.stage` if untagged.
pub fn record_tile(stage: &str, d: Duration) {
    match THREAD_TILE.with(|t| t.get()) {
        Some(tile) => {
            if let Some(name) = static_tile_stage(tile, stage) {
                record(name, d);
            } else {
                record(&tile_stage(tile, stage), d);
            }
        }
        None => record(&format!("enc.{}", stage), d),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn summarize_percentiles() {
        let mut v: Vec<f32> = (1..=100).map(|x| x as f32).collect();
        let s = summarize(&mut v);
        assert_eq!(s.count, 100);
        assert!((s.p50 - 51.0).abs() < 1.01);
        assert!((s.p95 - 95.0).abs() < 1.01);
        assert_eq!(s.max, 100.0);
    }

    #[test]
    fn empty_summary_is_zero() {
        let s = summarize(&mut []);
        assert_eq!(s.count, 0);
        assert_eq!(s.p50, 0.0);
    }
}
