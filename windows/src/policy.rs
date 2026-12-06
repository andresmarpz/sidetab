//! Port of `tools/hybrid_policy.py`, the normative hybrid motion policy.

use std::collections::HashMap;

const ALPHA: f64 = 0.2;
pub const REST_GAP: i64 = 250_000;
const ONSET_DWELL: i64 = 500_000;
const ONSET_MIN_FRAMES: u32 = 20;
const ONSET_MIN_AREA: f64 = 0.50;
const MIN_DWELL_SCALED: i64 = 3_000_000;
const HOLD_UP_NATIVE: i64 = 1_000_000;
const MIN_DWELL_RUNG: i64 = 3_000_000;
const HOLD_UP_RUNG: i64 = 2_000_000;
const DOWN_GAP: i64 = 250_000;
const PROBE_FRAMES: u32 = 30;
const PROBE_SKIP: u32 = 5;
const PROBE_MAX_AREA: f64 = 0.5;
const SKIP_WINDOW: i64 = 1_000_000;
const SKIP_MAX: usize = 3;
const BACKLOG_BAD: u32 = 262_144;
const BACKLOG_BAD_US: i64 = 200_000;
const AREA_F: [f64; 4] = [0.45, 0.65, 0.85, 1.0];
const SWITCH_COST: i64 = 80_000;
const SWITCH_HORIZON_FRAMES: i64 = 8;
const SWITCH_WARMUP: u32 = 3;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Transport {
    Usb,
    Wifi,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Rep {
    Native,
    Scaled,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Decision {
    pub rep: Rep,
    pub rung: Option<usize>,
    pub reason: &'static str,
}

pub fn area_class(a: f64) -> usize {
    if a < 0.10 {
        return 0;
    }
    if a < 0.25 {
        return 1;
    }
    if a < 0.50 {
        return 2;
    }
    3
}

fn rnd(x: f64) -> i64 {
    (x + 0.5).floor() as i64
}

#[derive(Clone, Copy)]
struct Cell {
    value: f64,
    samples: u32,
}

type Table = HashMap<(usize, Option<usize>), Cell>;

fn record(table: &mut Table, key: (usize, Option<usize>), x: f64) {
    match table.get_mut(&key) {
        Some(cell) => {
            cell.value += ALPHA * (x - cell.value);
            cell.samples += 1;
        }
        None => {
            table.insert(
                key,
                Cell {
                    value: x,
                    samples: 1,
                },
            );
        }
    }
}

struct Constants {
    tab_max: i64,
    tab_up: i64,
    enc_max: i64,
    lat_max: i64,
    native_tab_max: i64,
    native_enc_max: i64,
    native_lat_max: i64,
    probe_interval: i64,
    wire_prior: f64,
    us_per_byte: f64,
}

impl Constants {
    fn new(fps: u32, transport: Transport) -> Self {
        let frame = 1_000_000.0 / f64::from(fps);
        let (lat_max, native_lat_max, probe_interval, wire_prior, us_per_byte) = match transport {
            Transport::Usb => (30_000, 75_000, 10_000_000, 1_500.0, 0.028),
            Transport::Wifi => (42_000, 95_000, 30_000_000, 5_000.0, 0.091),
        };
        Self {
            tab_max: rnd(0.80 * frame),
            tab_up: rnd(0.65 * frame),
            enc_max: rnd(0.80 * frame),
            lat_max,
            native_tab_max: rnd(2.0 * frame),
            native_enc_max: rnd(1.2 * frame),
            native_lat_max,
            probe_interval,
            wire_prior,
            us_per_byte,
        }
    }
}

pub struct MotionPolicy {
    c: Constants,
    has_native: bool,
    native_tiles: usize,
    native_untiled_mp: f64,
    rung_mps: Vec<f64>,
    n: usize,
    tiled: bool,

    rep: Rep,
    k: usize,
    started: bool,
    last_frame_at: Option<i64>,
    onset_since: Option<i64>,
    onset_frames: u32,
    scaled_since: Option<i64>,
    up_native_since: Option<i64>,
    up_rung_since: Option<i64>,
    rung_changed_at: Option<i64>,
    last_probe_at: Option<i64>,
    probe_left: u32,
    probe_acks: u32,
    probe_samples_bad: bool,
    warmup_left: u32,

    skips: Vec<i64>,
    backlog_bad_since: Option<i64>,
    wire_base: f64,

    tab_n: Table,
    tab_s: Table,
    /// The tablet's slowest single stage, max(decode, tablet - decode): decode and composite
    /// are pipelined, so this (not the whole tablet time) must fit the frame budget.
    stg_n: Table,
    stg_s: Table,
    enc_n: Table,
    enc_s: Table,
    bytes_n: Table,
    bytes_s: Table,
}

impl MotionPolicy {
    pub fn new(
        fps: u32,
        transport: Transport,
        has_native: bool,
        native_tiles: u32,
        _native_tile_mp: f64,
        native_untiled_mp: f64,
        rung_mps: Vec<f64>,
    ) -> Self {
        let c = Constants::new(fps, transport);
        Self {
            tiled: has_native && native_tiles > 1,
            rep: if has_native { Rep::Native } else { Rep::Scaled },
            wire_base: c.wire_prior,
            n: rung_mps.len(),
            c,
            has_native,
            native_tiles: native_tiles as usize,
            native_untiled_mp,
            rung_mps,
            k: 0,
            started: false,
            last_frame_at: None,
            onset_since: None,
            onset_frames: 0,
            scaled_since: None,
            up_native_since: None,
            up_rung_since: None,
            rung_changed_at: None,
            last_probe_at: None,
            probe_left: 0,
            probe_acks: 0,
            probe_samples_bad: false,
            warmup_left: 0,
            skips: Vec::new(),
            backlog_bad_since: None,
            tab_n: Table::new(),
            tab_s: Table::new(),
            stg_n: Table::new(),
            stg_s: Table::new(),
            enc_n: Table::new(),
            enc_s: Table::new(),
            bytes_n: Table::new(),
            bytes_s: Table::new(),
        }
    }

    /// Drops the rungs this policy may pick from `n` to `max_rungs`.
    pub fn set_rung_limit(&mut self, max_rungs: usize) {
        if max_rungs < self.n {
            self.n = max_rungs.max(1);
            self.k = self.k.min(self.n - 1);
        }
    }

    fn tab_prior(&self, rep: Rep, unit: usize, cls: usize) -> f64 {
        let f = AREA_F[cls];
        match rep {
            Rep::Native => {
                if self.tiled {
                    10_000.0 * unit as f64 * f
                } else {
                    6_500.0 * self.native_untiled_mp * f
                }
            }
            Rep::Scaled => 6_500.0 * self.rung_mps[unit] * f,
        }
    }

    fn enc_prior(&self, rep: Rep, unit: usize) -> f64 {
        match rep {
            Rep::Native => {
                if self.tiled {
                    4_000.0 * unit as f64
                } else {
                    7_300.0 * self.native_untiled_mp
                }
            }
            Rep::Scaled => 7_300.0 * self.rung_mps[unit] + 1_500.0,
        }
    }

    fn bytes_prior(&self, rep: Rep, unit: usize, cls: usize) -> f64 {
        let f = AREA_F[cls];
        match rep {
            Rep::Native => {
                if self.tiled {
                    10_000.0 * unit as f64 * f
                } else {
                    25_000.0 * self.native_untiled_mp * f
                }
            }
            Rep::Scaled => 25_000.0 * self.rung_mps[unit] * f,
        }
    }

    fn scaled(&self, table: &Table, unit: usize, cls: Option<usize>, prior: f64) -> f64 {
        if let Some(cell) = table.get(&(unit, cls)) {
            if cell.samples >= 3 {
                return cell.value;
            }
        }
        let mut donor: Option<usize> = None;
        let mut donor_dist = 0.0;
        for (j, &rung_mp) in self.rung_mps.iter().enumerate() {
            if j == unit {
                continue;
            }
            let Some(cell) = table.get(&(j, cls)) else {
                continue;
            };
            if cell.samples < 3 {
                continue;
            }
            let dist = (rung_mp - self.rung_mps[unit]).abs();
            if donor.is_none() || dist < donor_dist {
                donor = Some(j);
                donor_dist = dist;
            }
        }
        match donor {
            None => prior,
            Some(j) => table[&(j, cls)].value * self.rung_mps[unit] / self.rung_mps[j],
        }
    }

    fn pred_tab(&self, rep: Rep, unit: usize, cls: usize) -> f64 {
        if rep == Rep::Native {
            if let Some(cell) = self.tab_n.get(&(unit, Some(cls))) {
                if cell.samples >= 3 {
                    return cell.value;
                }
            }
            return self.tab_prior(rep, unit, cls);
        }
        self.scaled(&self.tab_s, unit, Some(cls), self.tab_prior(rep, unit, cls))
    }

    /// The slowest tablet stage; the whole tablet time is its prior.
    fn pred_stg(&self, rep: Rep, unit: usize, cls: usize) -> f64 {
        if rep == Rep::Native {
            if let Some(cell) = self.stg_n.get(&(unit, Some(cls))) {
                if cell.samples >= 3 {
                    return cell.value;
                }
            }
            return self.tab_prior(rep, unit, cls);
        }
        self.scaled(&self.stg_s, unit, Some(cls), self.tab_prior(rep, unit, cls))
    }

    fn pred_enc(&self, rep: Rep, unit: usize) -> f64 {
        if rep == Rep::Native {
            if let Some(cell) = self.enc_n.get(&(unit, None)) {
                if cell.samples >= 3 {
                    return cell.value;
                }
            }
            return self.enc_prior(rep, unit);
        }
        self.scaled(&self.enc_s, unit, None, self.enc_prior(rep, unit))
    }

    fn pred_bytes(&self, rep: Rep, unit: usize, cls: usize) -> f64 {
        if rep == Rep::Native {
            if let Some(cell) = self.bytes_n.get(&(unit, Some(cls))) {
                if cell.samples >= 3 {
                    return cell.value;
                }
            }
            return self.bytes_prior(rep, unit, cls);
        }
        self.scaled(
            &self.bytes_s,
            unit,
            Some(cls),
            self.bytes_prior(rep, unit, cls),
        )
    }

    fn pred_lat(&self, rep: Rep, unit: usize, cls: usize) -> f64 {
        self.pred_enc(rep, unit)
            + self.wire_base
            + self.pred_bytes(rep, unit, cls) * self.c.us_per_byte
            + self.pred_tab(rep, unit, cls)
    }

    fn allowed(&self, rep: Rep, unit: usize, cls: usize) -> bool {
        rnd(self.pred_stg(rep, unit, cls)) <= self.c.tab_max
            && rnd(self.pred_enc(rep, unit)) <= self.c.enc_max
            && rnd(self.pred_lat(rep, unit, cls)) <= self.c.lat_max
    }

    fn allowed_up(&self, rep: Rep, unit: usize, cls: usize) -> bool {
        rnd(self.pred_stg(rep, unit, cls)) <= self.c.tab_up
            && rnd(self.pred_enc(rep, unit)) <= self.c.enc_max
            && rnd(self.pred_lat(rep, unit, cls)) <= self.c.lat_max - 3_000
    }

    fn native_sustainable(&self, p: usize, cls: usize) -> bool {
        rnd(self.pred_stg(Rep::Native, p, cls)) <= self.c.native_tab_max
            && rnd(self.pred_enc(Rep::Native, p)) <= self.c.native_enc_max
            && rnd(self.pred_lat(Rep::Native, p, cls)) <= self.c.native_lat_max
    }

    fn switch_worth(&self, p: usize, cls: usize, k: usize, pressure: bool) -> bool {
        if pressure {
            return true;
        }
        let saving =
            rnd(self.pred_lat(Rep::Native, p, cls)) - rnd(self.pred_lat(Rep::Scaled, k, cls));
        saving * SWITCH_HORIZON_FRAMES >= SWITCH_COST
    }

    fn enter_scaled(&mut self, now_us: i64, k: usize) {
        self.rep = Rep::Scaled;
        self.k = k;
        self.scaled_since = Some(now_us);
        self.rung_changed_at = Some(now_us);
        self.onset_since = None;
        self.onset_frames = 0;
        self.up_native_since = None;
        self.up_rung_since = None;
        self.warmup_left = SWITCH_WARMUP;
        self.clear_pressure();
    }

    fn enter_native(&mut self) {
        self.rep = Rep::Native;
        self.scaled_since = None;
        self.onset_since = None;
        self.onset_frames = 0;
        self.up_native_since = None;
        self.up_rung_since = None;
        self.warmup_left = SWITCH_WARMUP;
        self.clear_pressure();
    }

    fn pressure(&mut self, now_us: i64) -> bool {
        self.skips.retain(|&t| now_us - t < SKIP_WINDOW);
        if self.skips.len() >= SKIP_MAX {
            return true;
        }
        self.backlog_bad_since
            .is_some_and(|since| now_us - since >= BACKLOG_BAD_US)
    }

    fn clear_pressure(&mut self) {
        self.skips.clear();
        self.backlog_bad_since = None;
    }

    pub fn decide(&mut self, now_us: i64, p: u32, a: f64, unknown: bool) -> Decision {
        let cls = if unknown { 3 } else { area_class(a) };
        let p = if unknown {
            self.native_tiles
        } else {
            p as usize
        };

        if self.last_probe_at.is_none() {
            self.last_probe_at = Some(now_us);
        }

        if self.has_native
            && self
                .last_frame_at
                .is_some_and(|last| now_us - last >= REST_GAP)
        {
            if self.rep != Rep::Native {
                self.enter_native();
            } else {
                self.onset_since = None;
                self.onset_frames = 0;
            }
            self.up_native_since = None;
            self.probe_left = 0;
        }
        self.last_frame_at = Some(now_us);

        if !self.has_native && !self.started {
            self.started = true;
            self.enter_scaled(now_us, 0);
            return Decision {
                rep: Rep::Scaled,
                rung: Some(0),
                reason: "onset",
            };
        }

        if self.probe_left > 0 {
            self.probe_left -= 1;
            if self.probe_samples_bad {
                self.probe_left = 0;
                self.rep = Rep::Scaled;
                self.warmup_left = SWITCH_WARMUP;
                return Decision {
                    rep: Rep::Scaled,
                    rung: Some(self.k),
                    reason: "probeFailed",
                };
            }
            if self.probe_left == 0 {
                if self.native_sustainable(p, cls) {
                    self.enter_native();
                    return Decision {
                        rep: Rep::Native,
                        rung: None,
                        reason: "probeOk",
                    };
                }
                self.rep = Rep::Scaled;
                self.warmup_left = SWITCH_WARMUP;
                return Decision {
                    rep: Rep::Scaled,
                    rung: Some(self.k),
                    reason: "probeEnd",
                };
            }
            return Decision {
                rep: Rep::Native,
                rung: None,
                reason: "probe",
            };
        }

        if self.rep == Rep::Native {
            let pressure = self.pressure(now_us);
            let heavy = unknown || a >= ONSET_MIN_AREA;
            let overloaded = pressure || !self.native_sustainable(p, cls);
            if !heavy || !overloaded {
                self.onset_since = None;
                self.onset_frames = 0;
                return Decision {
                    rep: Rep::Native,
                    rung: None,
                    reason: "fits",
                };
            }
            let mut k = self.n - 1;
            for r in 0..self.n {
                if self.allowed(Rep::Scaled, r, cls) {
                    k = r;
                    break;
                }
            }
            if !self.switch_worth(p, cls, k, pressure) {
                self.onset_since = None;
                self.onset_frames = 0;
                return Decision {
                    rep: Rep::Native,
                    rung: None,
                    reason: "near",
                };
            }
            match self.onset_since {
                None => {
                    self.onset_since = Some(now_us);
                    self.onset_frames = 1;
                }
                Some(_) => {
                    self.onset_frames += 1;
                }
            }
            if now_us - self.onset_since.unwrap() < ONSET_DWELL
                || self.onset_frames < ONSET_MIN_FRAMES
            {
                return Decision {
                    rep: Rep::Native,
                    rung: None,
                    reason: "dwell",
                };
            }
            self.enter_scaled(now_us, k);
            return Decision {
                rep: Rep::Scaled,
                rung: Some(k),
                reason: "onset",
            };
        }

        let pressure = self.pressure(now_us);
        let measured = match self.stg_s.get(&(self.k, Some(cls))) {
            Some(cell) if cell.samples >= 3 => cell.value,
            _ => self.pred_stg(Rep::Scaled, self.k, cls),
        };
        let rung_changed_at = self.rung_changed_at.unwrap_or(now_us);
        if (pressure
            || rnd(measured) > self.c.tab_max
            || rnd(self.pred_enc(Rep::Scaled, self.k)) > self.c.enc_max)
            && self.k < self.n - 1
            && now_us - rung_changed_at >= DOWN_GAP
        {
            self.k += 1;
            self.rung_changed_at = Some(now_us);
            self.up_native_since = None;
            self.up_rung_since = None;
            self.warmup_left = SWITCH_WARMUP;
            self.clear_pressure();
            return Decision {
                rep: Rep::Scaled,
                rung: Some(self.k),
                reason: "down",
            };
        }

        let can_leave_scaled = self
            .scaled_since
            .is_none_or(|since| now_us - since >= MIN_DWELL_SCALED);
        if self.has_native && can_leave_scaled && !unknown && a < ONSET_MIN_AREA {
            if self.up_native_since.is_none() {
                self.up_native_since = Some(now_us);
            }
            if now_us - self.up_native_since.unwrap() >= HOLD_UP_NATIVE {
                self.enter_native();
                return Decision {
                    rep: Rep::Native,
                    rung: None,
                    reason: "motionEnded",
                };
            }
        } else {
            self.up_native_since = None;
        }

        if self.k > 0
            && self.allowed_up(Rep::Scaled, self.k - 1, cls)
            && now_us - rung_changed_at >= MIN_DWELL_RUNG
        {
            if self.up_rung_since.is_none() {
                self.up_rung_since = Some(now_us);
            }
            if now_us - self.up_rung_since.unwrap() >= HOLD_UP_RUNG {
                self.k -= 1;
                self.rung_changed_at = Some(now_us);
                self.up_rung_since = None;
                self.warmup_left = SWITCH_WARMUP;
                self.clear_pressure();
                return Decision {
                    rep: Rep::Scaled,
                    rung: Some(self.k),
                    reason: "up",
                };
            }
        } else {
            self.up_rung_since = None;
        }

        if self.has_native
            && can_leave_scaled
            && !unknown
            && a < PROBE_MAX_AREA
            && now_us - self.last_probe_at.unwrap_or(now_us) >= self.c.probe_interval
            && rnd(self.pred_stg(Rep::Native, p, cls)) as f64 <= 1.3 * self.c.native_tab_max as f64
        {
            self.last_probe_at = Some(now_us);
            self.probe_left = PROBE_FRAMES;
            self.probe_acks = 0;
            self.probe_samples_bad = false;
            self.warmup_left = SWITCH_WARMUP;
            return Decision {
                rep: Rep::Native,
                rung: None,
                reason: "probe",
            };
        }
        Decision {
            rep: Rep::Scaled,
            rung: Some(self.k),
            reason: "hold",
        }
    }

    pub fn on_encoded(&mut self, rep: Rep, unit: usize, encode_us: f64, _bytes: u32) {
        let table = match rep {
            Rep::Native => &mut self.enc_n,
            Rep::Scaled => &mut self.enc_s,
        };
        record(table, (unit, None), encode_us);
    }

    #[allow(clippy::too_many_arguments)]
    pub fn on_ack(
        &mut self,
        _now_us: i64,
        rep: Rep,
        unit: usize,
        cls: usize,
        tablet_us: i64,
        turnaround_us: i64,
        bytes: u32,
        clean: bool,
        decode_us: Option<i64>,
    ) {
        let stage = decode_us.map_or(tablet_us, |d| d.max(tablet_us - d));
        let is_current = rep == self.rep || (self.probe_left > 0 && rep == Rep::Native);
        if clean && is_current {
            if self.warmup_left > 0 {
                self.warmup_left -= 1;
            } else {
                match rep {
                    Rep::Native => {
                        record(&mut self.tab_n, (unit, Some(cls)), tablet_us as f64);
                        record(&mut self.stg_n, (unit, Some(cls)), stage as f64);
                        record(&mut self.bytes_n, (unit, Some(cls)), bytes as f64);
                    }
                    Rep::Scaled => {
                        record(&mut self.tab_s, (unit, Some(cls)), tablet_us as f64);
                        record(&mut self.stg_s, (unit, Some(cls)), stage as f64);
                        record(&mut self.bytes_s, (unit, Some(cls)), bytes as f64);
                    }
                }
                let wire_us = (turnaround_us - tablet_us).max(0) as f64;
                let target = wire_us - bytes as f64 * self.c.us_per_byte;
                self.wire_base = (self.wire_base + ALPHA * (target - self.wire_base)).max(0.0);
            }
        }
        if self.probe_left > 0 && rep == Rep::Native {
            self.probe_acks += 1;
            if self.probe_acks > PROBE_SKIP
                && (stage > self.c.native_tab_max || turnaround_us > self.c.native_lat_max)
            {
                self.probe_samples_bad = true;
            }
        }
    }

    pub fn on_skip(&mut self, now_us: i64) {
        self.skips.push(now_us);
    }

    pub fn on_backlog(&mut self, now_us: i64, bytes: u32) {
        if bytes > BACKLOG_BAD {
            if self.backlog_bad_since.is_none() {
                self.backlog_bad_since = Some(now_us);
            }
        } else {
            self.backlog_bad_since = None;
        }
    }
}
