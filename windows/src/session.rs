use std::collections::{BTreeMap, HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::json;

use crate::cli::{closest_preset, Settings};
use crate::control::Emitter;
use crate::platform::{
    BgraImage, CapturedFrame, DisplayGeometry, DisplayRequest, EncoderConfig, FrameSurface,
    PlatformFactory,
};
use crate::server::ClientConn;
use crate::slog;
use crate::stills::{
    dirty_payload, encode_pngs_from_bgra, still_payload, BlockMask, BlockRect, StillTracker,
};
use crate::tiles::{DirtyRect, TileGrid};
use crate::wire::{self, msg, Hello, PresentedAck, StreamMode};

#[derive(Debug)]
pub enum SessionNotification {
    ScaleChanged(f64),
    StreamChanged {
        conn_id: u64,
        mode: StreamMode,
        fps: u32,
    },
    Failed {
        conn_id: u64,
        reason: String,
    },
}

/// Tiled sets allowed unacknowledged before captures wait (same value as the Mac engine).
const MAX_UNACKED_SETS: usize = 4;
/// An unacknowledged set older than this was lost or dropped; stop waiting for it.
const UNACKED_TIMEOUT: Duration = Duration::from_millis(500);

enum SessionCmd {
    WakeFrame,
    Reconfigure(Settings),
    KeyframeRequest,
    ScaledKeyframeRequest,
    /// PRESENTED_ACK: the tablet showed the set with this pts (and everything before it).
    PresentedAck(PresentedAck),
    FrameEncoded {
        generation: u64,
        pts_micros: u64,
        keyframe: bool,
        annex_b: Vec<u8>,
    },
    FrameDropped {
        generation: u64,
        pts_micros: u64,
    },
    TileEncoded {
        generation: u64,
        tile_index: usize,
        pts_micros: u64,
        keyframe: bool,
        annex_b: Vec<u8>,
    },
    TileDropped {
        generation: u64,
        tile_index: usize,
        pts_micros: u64,
    },
    StillEncoded {
        generation: u64,
        still_gen: u64,
        pts_micros: u64,
        snapshot_epoch: u64,
        encoded: Vec<(BlockRect, Vec<u8>)>,
    },
    StillFailed {
        generation: u64,
        still_gen: u64,
        error: String,
    },
    CaptureError {
        generation: u64,
        message: String,
    },
    Stop,
}

enum InputCmd {
    SetDisplay {
        geom: Option<DisplayGeometry>,
        video_height: u32,
    },
    Pointer {
        phase: u8,
        x: f32,
        y: f32,
    },
    Scroll {
        dx: f32,
        dy: f32,
    },
    RightClick {
        x: f32,
        y: f32,
    },
    ReleaseAll,
    Stop,
}

struct EncodeJob {
    generation: u64,
    tile_index: usize,
    surface: FrameSurface,
    stream_width: u32,
    stream_height: u32,
    crop: Option<(u32, u32, u32, u32)>,
    pts_micros: u64,
    force_keyframe: bool,
    high_quality: bool,
}

struct LatestFrameSlot {
    generation: u64,
    frame: Option<CapturedFrame>,
    coalesced_skipped: u32,
    /// When the frame currently in `frame` was captured (for the `slot` / `set.e2e` stages).
    captured_at: Option<Instant>,
}

struct PendingSet {
    pts_micros: u64,
    mask: u8,
    keyframe: bool,
    started: Instant,
    captured_at: Option<Instant>,
    dirty_blocks: Option<BlockMask>,
    tiles: BTreeMap<usize, (Vec<u8>, bool)>,
}

impl PendingSet {
    fn expected(&self) -> usize {
        self.mask.count_ones() as usize
    }

    fn complete(&self) -> bool {
        self.tiles.len() >= self.expected()
    }
}

struct StillCaptureReq {
    stream_width: u32,
    stream_height: u32,
    reply: mpsc::Sender<Result<BgraImage, String>>,
}

struct RunningCapture {
    stop: Arc<AtomicBool>,
    still_req_tx: mpsc::Sender<StillCaptureReq>,
    handle: Option<thread::JoinHandle<()>>,
}

impl RunningCapture {
    fn stop_and_wait(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

struct RunningEncoders {
    senders: Vec<mpsc::Sender<EncodeJob>>,
    handles: Vec<thread::JoinHandle<()>>,
}

impl RunningEncoders {
    fn stop_and_wait(mut self) {
        self.senders.clear();
        for h in self.handles.drain(..) {
            let _ = h.join();
        }
    }
}

pub struct Session {
    pub conn_id: u64,
    pub stream_mode: StreamMode,
    pub stream_fps: u32,
    cmd_tx: mpsc::Sender<SessionCmd>,
    input_tx: mpsc::Sender<InputCmd>,
    cancelling: Arc<AtomicBool>,
    worker_handle: Option<thread::JoinHandle<()>>,
    input_handle: Option<thread::JoinHandle<()>>,
}

impl Session {
    #[allow(clippy::too_many_arguments)]
    pub fn start(
        client: Arc<ClientConn>,
        hello: Hello,
        settings: Settings,
        host_name: String,
        force_software_encoder: bool,
        factory: Arc<dyn PlatformFactory>,
        emitter: Emitter,
        notify_tx: mpsc::Sender<SessionNotification>,
    ) -> Self {
        let (stream_mode, stream_fps) = hello.select_mode(settings.fps, &settings.prefer);
        let conn_id = client.id;
        let (cmd_tx, cmd_rx) = mpsc::channel::<SessionCmd>();
        let (input_tx, input_rx) = mpsc::channel::<InputCmd>();
        let cancelling = Arc::new(AtomicBool::new(false));

        let input_factory = Arc::clone(&factory);
        let input_handle = thread::Builder::new()
            .name("session-input".into())
            .spawn(move || {
                let mut injector = input_factory.create_input();
                while let Ok(cmd) = input_rx.recv() {
                    match cmd {
                        InputCmd::SetDisplay { geom, video_height } => {
                            injector.set_display(geom, video_height);
                        }
                        InputCmd::Pointer { phase, x, y } => injector.pointer(phase, x, y),
                        InputCmd::Scroll { dx, dy } => injector.scroll(dx, dy),
                        InputCmd::RightClick { x, y } => injector.right_click(x, y),
                        InputCmd::ReleaseAll => injector.release_all(),
                        InputCmd::Stop => {
                            injector.release_all();
                            break;
                        }
                    }
                }
            })
            .ok();

        let worker_tx = cmd_tx.clone();
        let worker_input_tx = input_tx.clone();
        let worker_cancelling = Arc::clone(&cancelling);
        let worker_mode = stream_mode.clone();

        let worker_handle = thread::Builder::new()
            .name("session-worker".into())
            .spawn(move || {
                let mut state = SessionWorker::new(
                    client,
                    hello,
                    settings,
                    host_name,
                    force_software_encoder,
                    factory,
                    emitter,
                    notify_tx,
                    worker_tx,
                    worker_input_tx,
                    worker_cancelling,
                    worker_mode,
                    stream_fps,
                );
                state.run(cmd_rx);
            })
            .ok();

        Self {
            conn_id,
            stream_mode,
            stream_fps,
            cmd_tx,
            input_tx,
            cancelling,
            worker_handle,
            input_handle,
        }
    }

    pub fn reconfigure(&self, new_settings: Settings) {
        let _ = self.cmd_tx.send(SessionCmd::Reconfigure(new_settings));
    }

    pub fn handle_message(&self, msg_type: u8, payload: &[u8]) {
        match msg_type {
            msg::POINTER => {
                if payload.len() >= 9 {
                    let phase = payload[0];
                    if let (Some(x), Some(y)) =
                        (wire::read_f32_be(payload, 1), wire::read_f32_be(payload, 5))
                    {
                        let _ = self.input_tx.send(InputCmd::Pointer { phase, x, y });
                    }
                }
            }
            msg::SCROLL => {
                if payload.len() >= 8 {
                    if let (Some(dx), Some(dy)) =
                        (wire::read_f32_be(payload, 0), wire::read_f32_be(payload, 4))
                    {
                        let _ = self.input_tx.send(InputCmd::Scroll { dx, dy });
                    }
                }
            }
            msg::RIGHT_CLICK => {
                if payload.len() >= 8 {
                    if let (Some(x), Some(y)) =
                        (wire::read_f32_be(payload, 0), wire::read_f32_be(payload, 4))
                    {
                        let _ = self.input_tx.send(InputCmd::RightClick { x, y });
                    }
                }
            }
            msg::KEYFRAME_REQUEST => {
                let target = payload.first().copied().unwrap_or(0x03);
                if target & 0x01 != 0 {
                    let _ = self.cmd_tx.send(SessionCmd::KeyframeRequest);
                } else if target & 0x02 != 0 {
                    let _ = self.cmd_tx.send(SessionCmd::ScaledKeyframeRequest);
                }
            }
            msg::PRESENTED_ACK => {
                if let Some(ack) = wire::parse_presented_ack(payload) {
                    let _ = self.cmd_tx.send(SessionCmd::PresentedAck(ack));
                }
            }
            _ => {}
        }
    }

    pub fn stop(&mut self) {
        self.cancelling.store(true, Ordering::SeqCst);
        let _ = self.input_tx.send(InputCmd::ReleaseAll);
        let _ = self.cmd_tx.send(SessionCmd::Stop);
        if let Some(h) = self.worker_handle.take() {
            let _ = h.join();
        }
        let _ = self.input_tx.send(InputCmd::Stop);
        if let Some(h) = self.input_handle.take() {
            let _ = h.join();
        }
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        self.stop();
    }
}

struct SessionWorker {
    client: Arc<ClientConn>,
    hello: Hello,
    settings: Settings,
    host_name: String,
    force_software_encoder: bool,
    factory: Arc<dyn PlatformFactory>,
    emitter: Emitter,
    notify_tx: mpsc::Sender<SessionNotification>,
    self_tx: mpsc::Sender<SessionCmd>,
    input_tx: mpsc::Sender<InputCmd>,
    cancelling: Arc<AtomicBool>,

    stream_mode: StreamMode,
    stream_fps: u32,
    tile_grid: Option<TileGrid>,
    display: Box<dyn crate::platform::VirtualDisplayBackend>,
    active_geom: Option<DisplayGeometry>,
    active_scale: f64,

    latest_slot: Arc<Mutex<LatestFrameSlot>>,
    capture: Option<RunningCapture>,
    encoders: Option<RunningEncoders>,

    pipeline_gen: u64,
    still_gen: u64,
    stopped: bool,
    force_keyframe: bool,
    scaled_needs_key: bool,
    has_sent_video_frame: bool,

    still_tracker: Option<StillTracker>,
    pending_dirty_blocks: Option<BlockMask>,
    untiled_pending_dirty: HashMap<u64, BlockMask>,
    still_in_flight: bool,
    logged_still_error: bool,

    pending_sets: VecDeque<PendingSet>,
    /// Tiled sets sent but not yet acknowledged as shown (PRESENTED_ACK), with send time.
    unacked_sets: VecDeque<(u64, Instant)>,
    /// True once the tablet has sent an ACK; older tablets never do and are not paced.
    acks_seen: bool,
    untiled_in_flight: usize,
    untiled_encode_starts: HashMap<u64, Instant>,

    last_surface: Option<FrameSurface>,
    last_pts_micros: Option<u64>,
    /// Capture instant of the frame being dispatched right now (consumed by `dispatch_tiles`).
    current_captured_at: Option<Instant>,
    last_submitted_pts_micros: u64,
    frame_sequence: u64,
    idle_sent: bool,
    idle_retries: u32,
    deferred_frame_pending: bool,
    pending_dirty_mask: u8,
    last_full_set_at: Instant,

    origin: Instant,
    next_tick_at: Instant,
    next_still_at: Option<Instant>,
    idle_refresh_at: Option<(Instant, u64)>,
    congestion_retry_at: Option<Instant>,
    /// Frame pacing (token bucket, see `pace_admit`): tokens and when they were last refilled.
    pace_tokens: f64,
    pace_refilled_at: Instant,
    pace_wake_at: Option<Instant>,
    #[cfg(windows)]
    _timer_res: Option<crate::win::HighResTimer>,

    frames_sent: u32,
    bytes_sent: usize,
    skipped_frames: u32,
    encode_ms_total: f64,
    encode_count: u32,
}

impl SessionWorker {
    #[allow(clippy::too_many_arguments)]
    fn new(
        client: Arc<ClientConn>,
        hello: Hello,
        settings: Settings,
        host_name: String,
        force_software_encoder: bool,
        factory: Arc<dyn PlatformFactory>,
        emitter: Emitter,
        notify_tx: mpsc::Sender<SessionNotification>,
        self_tx: mpsc::Sender<SessionCmd>,
        input_tx: mpsc::Sender<InputCmd>,
        cancelling: Arc<AtomicBool>,
        stream_mode: StreamMode,
        stream_fps: u32,
    ) -> Self {
        let now = Instant::now();
        let display = factory.create_display();
        let active_scale = settings.scale;
        Self {
            client,
            hello,
            settings,
            host_name,
            force_software_encoder,
            factory,
            emitter,
            notify_tx,
            self_tx,
            input_tx,
            cancelling,
            stream_mode,
            stream_fps,
            tile_grid: None,
            display,
            active_geom: None,
            active_scale,
            latest_slot: Arc::new(Mutex::new(LatestFrameSlot {
                generation: 0,
                frame: None,
                coalesced_skipped: 0,
                captured_at: None,
            })),
            capture: None,
            encoders: None,
            pipeline_gen: 0,
            still_gen: 0,
            stopped: false,
            force_keyframe: true,
            scaled_needs_key: false,
            has_sent_video_frame: false,
            still_tracker: None,
            pending_dirty_blocks: None,
            untiled_pending_dirty: HashMap::new(),
            still_in_flight: false,
            logged_still_error: false,
            pending_sets: VecDeque::new(),
            unacked_sets: VecDeque::new(),
            acks_seen: false,
            untiled_in_flight: 0,
            untiled_encode_starts: HashMap::new(),
            last_surface: None,
            last_pts_micros: None,
            current_captured_at: None,
            last_submitted_pts_micros: 0,
            frame_sequence: 0,
            idle_sent: false,
            idle_retries: 0,
            deferred_frame_pending: false,
            pending_dirty_mask: 0,
            last_full_set_at: now,
            origin: now,
            next_tick_at: now + Duration::from_secs(1),
            next_still_at: None,
            idle_refresh_at: None,
            congestion_retry_at: None,
            pace_tokens: PACE_BURST,
            pace_refilled_at: now,
            pace_wake_at: None,
            #[cfg(windows)]
            _timer_res: None,
            frames_sent: 0,
            bytes_sent: 0,
            skipped_frames: 0,
            encode_ms_total: 0.0,
            encode_count: 0,
        }
    }

    fn now_secs(&self) -> f64 {
        self.origin.elapsed().as_secs_f64()
    }

    fn run(&mut self, rx: mpsc::Receiver<SessionCmd>) {
        if let Err(msg) = self.start_pipeline() {
            self.fail(&msg);
            return;
        }

        while !self.stopped && !self.cancelling.load(Ordering::Relaxed) {
            let timeout = self.next_timeout();
            match rx.recv_timeout(timeout) {
                Ok(cmd) => self.handle_cmd(cmd),
                Err(mpsc::RecvTimeoutError::Timeout) => {}
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
            }
            // Drain any immediately queued commands before checking timers.
            while !self.stopped && !self.cancelling.load(Ordering::Relaxed) {
                match rx.try_recv() {
                    Ok(cmd) => self.handle_cmd(cmd),
                    Err(_) => break,
                }
            }
            if !self.stopped && !self.cancelling.load(Ordering::Relaxed) {
                self.fire_timers();
            }
        }

        self.teardown_pipeline();
    }

    fn next_timeout(&self) -> Duration {
        let now = Instant::now();
        let mut nearest = self.next_tick_at;
        if let Some(t) = self.next_still_at {
            if t < nearest {
                nearest = t;
            }
        }
        if let Some((t, _)) = self.idle_refresh_at {
            if t < nearest {
                nearest = t;
            }
        }
        if let Some(t) = self.congestion_retry_at {
            if t < nearest {
                nearest = t;
            }
        }
        if let Some(t) = self.pace_wake_at {
            if t < nearest {
                nearest = t;
            }
        }
        nearest
            .saturating_duration_since(now)
            .min(Duration::from_millis(50))
    }

    fn fire_timers(&mut self) {
        let now = Instant::now();
        if let Some(t) = self.pace_wake_at {
            if now >= t {
                self.pace_wake_at = None;
                crate::perf::record("pace.late", now - t);
                self.drain_latest_frame();
            }
        }
        if let Some(t) = self.congestion_retry_at {
            if now >= t {
                self.congestion_retry_at = None;
                self.run_congestion_retry();
            }
        }
        if let Some((t, seq)) = self.idle_refresh_at {
            if now >= t {
                self.idle_refresh_at = None;
                if seq == self.frame_sequence {
                    self.send_idle_refresh();
                }
            }
        }
        if let Some(t) = self.next_still_at {
            if now >= t {
                self.next_still_at = Some(now + Duration::from_millis(50));
                self.still_tick();
            }
        }
        if now >= self.next_tick_at {
            self.next_tick_at = now + Duration::from_secs(1);
            self.tick_1s();
        }
    }

    fn handle_cmd(&mut self, cmd: SessionCmd) {
        match cmd {
            SessionCmd::WakeFrame => self.drain_latest_frame(),
            SessionCmd::Reconfigure(new_settings) => self.reconfigure(new_settings),
            SessionCmd::KeyframeRequest => {
                self.force_keyframe = true;
                self.send_immediate_keyframe_if_possible();
            }
            SessionCmd::ScaledKeyframeRequest => self.scaled_needs_key = true,
            SessionCmd::PresentedAck(ack) => self.record_ack(ack),
            SessionCmd::FrameEncoded {
                generation,
                pts_micros,
                keyframe,
                annex_b,
            } => {
                if generation == self.pipeline_gen {
                    self.handle_frame_encoded(annex_b, keyframe, pts_micros);
                }
            }
            SessionCmd::FrameDropped {
                generation,
                pts_micros,
            } => {
                if generation == self.pipeline_gen {
                    self.handle_untiled_drop(pts_micros);
                }
            }
            SessionCmd::TileEncoded {
                generation,
                tile_index,
                pts_micros,
                keyframe,
                annex_b,
            } => {
                if generation == self.pipeline_gen {
                    self.handle_tile_output(tile_index, annex_b, keyframe, pts_micros);
                }
            }
            SessionCmd::TileDropped {
                generation,
                tile_index,
                pts_micros,
            } => {
                if generation == self.pipeline_gen {
                    self.handle_tile_drop(tile_index, pts_micros);
                }
            }
            SessionCmd::StillEncoded {
                generation,
                still_gen,
                pts_micros,
                snapshot_epoch,
                encoded,
            } => {
                if generation == self.pipeline_gen && still_gen == self.still_gen {
                    self.handle_still_encoded(encoded, pts_micros, snapshot_epoch);
                }
            }
            SessionCmd::StillFailed {
                generation,
                still_gen,
                error,
            } => {
                if generation == self.pipeline_gen && still_gen == self.still_gen {
                    self.still_in_flight = false;
                    if !self.logged_still_error {
                        self.logged_still_error = true;
                        slog!("[session] still capture failed: {}", error);
                    }
                }
            }
            SessionCmd::CaptureError {
                generation,
                message,
            } => {
                if generation == self.pipeline_gen {
                    self.emitter.emit(json!({ "event": "error", "message": message }));
                    self.stopped = true;
                    let _ = self.notify_tx.send(SessionNotification::Failed {
                        conn_id: self.client.id,
                        reason: "capture failed".to_string(),
                    });
                }
            }
            SessionCmd::Stop => {
                self.stopped = true;
            }
        }
    }

    fn start_pipeline(&mut self) -> Result<(), String> {
        self.pipeline_gen = self.pipeline_gen.wrapping_add(1);
        let generation = self.pipeline_gen;

        let (mode, fps) = self
            .hello
            .select_mode(self.settings.fps, &self.settings.prefer);
        self.stream_mode = mode.clone();
        self.stream_fps = fps;
        let stream_w = mode.width_px;
        let stream_h = mode.height_px;

        let req = DisplayRequest {
            pixel_width: self.hello.width_px,
            pixel_height: self.hello.height_px,
            refresh_hz: fps,
            max_refresh_hz: self.hello.max_fps,
            scale: self.settings.scale,
            position: self.settings.position.clone(),
        };
        let geom = self.display.activate(&req)?;
        self.active_scale = closest_preset(geom.scale);
        if (geom.scale - self.settings.scale).abs() > 0.05 {
            self.settings.scale = self.active_scale;
            let _ = self
                .notify_tx
                .send(SessionNotification::ScaleChanged(self.active_scale));
            self.emitter
                .emit(json!({ "event": "scale", "scale": self.active_scale }));
        }
        self.emit_display(&geom);
        let _ = self.input_tx.send(InputCmd::SetDisplay {
            geom: Some(geom.clone()),
            video_height: stream_h,
        });
        self.active_geom = Some(geom.clone());

        // Start capture first so on Windows the D3D11 device can be shared with HW MFT encoders.
        let capture_source = self
            .factory
            .create_capture(&geom, stream_w, stream_h, fps)?;
        #[cfg(windows)]
        let gpu_dev = capture_source.gpu_device();

        // Build encoders (1 per tile when tiled, else 1 full-frame encoder).
        let max_qp = self.settings.max_allowed_frame_qp();
        if mode.tiled() {
            let grid = TileGrid::new(stream_w, stream_h, mode.tiles_x, mode.tiles_y)
                .ok_or_else(|| "invalid tile grid dimensions".to_string())?;
            let tile_bitrate = self.settings.bitrate_mbps / grid.tile_count() as f64;
            let tile_hq = (tile_bitrate * 4.0).clamp(15.0, 50.0);
            let mut senders = Vec::with_capacity(grid.tile_count());
            let mut handles = Vec::with_capacity(grid.tile_count());
            for idx in 0..grid.tile_count() {
                let enc_cfg = EncoderConfig {
                    width: grid.tile_width,
                    height: grid.tile_height,
                    fps,
                    bitrate_mbps: tile_bitrate,
                    high_quality_bitrate_mbps: tile_hq,
                    max_qp,
                    force_software: self.force_software_encoder,
                };
                let (tx, handle) = spawn_encoder_thread(
                    idx,
                    true,
                    enc_cfg,
                    Arc::clone(&self.factory),
                    #[cfg(windows)]
                    gpu_dev.clone(),
                    self.self_tx.clone(),
                )?;
                senders.push(tx);
                handles.push(handle);
            }
            self.tile_grid = Some(grid);
            self.encoders = Some(RunningEncoders { senders, handles });
        } else {
            let hq = (self.settings.bitrate_mbps * 4.0).clamp(60.0, 200.0);
            let enc_cfg = EncoderConfig {
                width: stream_w,
                height: stream_h,
                fps,
                bitrate_mbps: self.settings.bitrate_mbps,
                high_quality_bitrate_mbps: hq,
                max_qp,
                force_software: self.force_software_encoder,
            };
            let (tx, handle) = spawn_encoder_thread(
                0,
                false,
                enc_cfg,
                Arc::clone(&self.factory),
                #[cfg(windows)]
                gpu_dev,
                self.self_tx.clone(),
            )?;
            self.tile_grid = None;
            self.encoders = Some(RunningEncoders {
                senders: vec![tx],
                handles: vec![handle],
            });
        }

        // Reset still tracker & dirty state.
        let tracker = StillTracker::new(stream_w, stream_h, self.client.is_loopback, self.now_secs());
        self.pending_dirty_blocks = Some(tracker.empty_mask());
        self.still_tracker = Some(tracker);
        self.untiled_pending_dirty.clear();
        self.still_in_flight = false;
        self.still_gen = self.still_gen.wrapping_add(1);
        self.has_sent_video_frame = false;
        self.logged_still_error = false;
        self.force_keyframe = true;
        self.last_full_set_at = Instant::now();

        // Send CONFIG before any FRAME / TILE.
        let cfg = wire::config_payload(&mode, fps, &self.host_name, None);
        self.client.send(msg::CONFIG, cfg);

        // Start capture thread.
        self.start_capture_thread(capture_source, generation);
        #[cfg(windows)]
        {
            self._timer_res = Some(crate::win::HighResTimer::new());
        }

        if self.hello.supports_png_stills && self.settings.lossless {
            self.next_still_at = Some(Instant::now() + Duration::from_millis(50));
        } else {
            self.next_still_at = None;
        }
        self.next_tick_at = Instant::now() + Duration::from_secs(1);

        if mode.tiled() {
            slog!(
                "[session] streaming {}x{}@{}fps in {}x{} tiles ({:.1} Mbps, scale {}, lossless={})",
                stream_w,
                stream_h,
                fps,
                mode.tiles_x,
                mode.tiles_y,
                self.settings.bitrate_mbps,
                self.settings.scale,
                self.settings.lossless
            );
        } else {
            slog!(
                "[session] streaming {}x{}@{}fps ({:.1} Mbps, scale {}, lossless={})",
                stream_w,
                stream_h,
                fps,
                self.settings.bitrate_mbps,
                self.settings.scale,
                self.settings.lossless
            );
        }
        Ok(())
    }

    fn start_capture_thread(
        &mut self,
        mut source: Box<dyn crate::platform::CaptureSource>,
        generation: u64,
    ) {
        {
            let mut slot = self.latest_slot.lock().unwrap_or_else(|e| e.into_inner());
            slot.generation = generation;
            slot.frame = None;
            slot.coalesced_skipped = 0;
        }
        let stop = Arc::new(AtomicBool::new(false));
        let (still_req_tx, still_req_rx) = mpsc::channel::<StillCaptureReq>();
        let stop_clone = Arc::clone(&stop);
        let slot_clone = Arc::clone(&self.latest_slot);
        let worker_tx = self.self_tx.clone();

        let handle = thread::Builder::new()
            .name("session-capture".into())
            .spawn(move || {
                while !stop_clone.load(Ordering::Relaxed) {
                    while let Ok(req) = still_req_rx.try_recv() {
                        let still_start = Instant::now();
                        let res = source.capture_still(req.stream_width, req.stream_height);
                        crate::perf::since("cap.still", still_start);
                        let _ = req.reply.send(res);
                    }
                    match source.next_frame(20) {
                        Ok(Some(frame)) => {
                            let should_wake;
                            {
                                let mut slot = slot_clone.lock().unwrap_or_else(|e| e.into_inner());
                                if slot.generation != generation {
                                    break;
                                }
                                slot.captured_at = Some(Instant::now());
                                if let Some(mut existing) = slot.frame.take() {
                                    slot.coalesced_skipped += 1;
                                    let unknown = existing.unknown_dirty
                                        || frame.unknown_dirty
                                        || frame.dirty.is_empty();
                                    let mut merged = if unknown {
                                        Vec::new()
                                    } else {
                                        existing.dirty.extend(frame.dirty);
                                        existing.dirty
                                    };
                                    merged.shrink_to_fit();
                                    slot.frame = Some(CapturedFrame {
                                        surface: frame.surface,
                                        pts_micros: frame.pts_micros,
                                        dirty: merged,
                                        unknown_dirty: unknown,
                                    });
                                    // Wake anyway: a frame held back by pacing should go out as
                                    // soon as a token is free, and this one is fresher.
                                    should_wake = true;
                                } else {
                                    let unknown = frame.unknown_dirty || frame.dirty.is_empty();
                                    slot.frame = Some(CapturedFrame {
                                        surface: frame.surface,
                                        pts_micros: frame.pts_micros,
                                        dirty: if unknown { Vec::new() } else { frame.dirty },
                                        unknown_dirty: unknown,
                                    });
                                    should_wake = true;
                                }
                            }
                            if should_wake {
                                let _ = worker_tx.send(SessionCmd::WakeFrame);
                            }
                        }
                        Ok(None) => {}
                        Err(message) => {
                            let _ = worker_tx.send(SessionCmd::CaptureError {
                                generation,
                                message,
                            });
                            break;
                        }
                    }
                }
                source.stop();
            })
            .ok();

        self.capture = Some(RunningCapture {
            stop,
            still_req_tx,
            handle,
        });
    }

    fn teardown_pipeline(&mut self) {
        self.pipeline_gen = self.pipeline_gen.wrapping_add(1);
        self.still_gen = self.still_gen.wrapping_add(1);
        self.idle_refresh_at = None;
        self.congestion_retry_at = None;
        self.pace_wake_at = None;
        self.next_still_at = None;
        self.still_in_flight = false;
        self.still_tracker = None;
        self.pending_dirty_blocks = None;
        self.untiled_pending_dirty.clear();
        self.has_sent_video_frame = false;

        let _ = self.input_tx.send(InputCmd::ReleaseAll);
        let _ = self.input_tx.send(InputCmd::SetDisplay {
            geom: None,
            video_height: 0,
        });

        if let Some(mut cap) = self.capture.take() {
            cap.stop_and_wait();
        }
        if let Some(enc) = self.encoders.take() {
            enc.stop_and_wait();
        }
        self.tile_grid = None;
        self.pending_sets.clear();
        self.unacked_sets.clear();
        self.untiled_in_flight = 0;
        self.untiled_encode_starts.clear();
        self.last_surface = None;
        self.last_pts_micros = None;
        self.deferred_frame_pending = false;
        self.pending_dirty_mask = 0;
        self.idle_sent = false;
        self.idle_retries = 0;
        self.frame_sequence = 0;
        self.force_keyframe = true;

        self.display.deactivate();
        self.active_geom = None;
        #[cfg(windows)]
        {
            self._timer_res = None;
        }
    }

    fn reconfigure(&mut self, new_settings: Settings) {
        if self.stopped {
            return;
        }
        let old = self.settings.clone();
        self.settings = new_settings.clone();
        if !new_settings.idle_refresh {
            self.idle_refresh_at = None;
        }

        let heavy = new_settings.fps != old.fps
            || new_settings.prefer != old.prefer
            || new_settings.dynamic_resolution != old.dynamic_resolution
            || (new_settings.bitrate_mbps - old.bitrate_mbps).abs() > 0.01;
        let scale_changed = (new_settings.scale - self.active_scale).abs() > 0.005;
        let position_changed = new_settings.position != old.position;

        if heavy {
            slog!(
                "[session] reconfiguring pipeline: scale {}, {} fps, {:.1} Mbps, prefer {}",
                new_settings.scale,
                new_settings.fps,
                new_settings.bitrate_mbps,
                new_settings.prefer
            );
            self.teardown_pipeline();
            if let Err(msg) = self.start_pipeline() {
                self.fail(&msg);
                return;
            }
            let _ = self.notify_tx.send(SessionNotification::StreamChanged {
                conn_id: self.client.id,
                mode: self.stream_mode.clone(),
                fps: self.stream_fps,
            });
            return;
        }

        if scale_changed {
            match self.display.set_scale(new_settings.scale) {
                Ok(geom) => {
                    self.active_scale = closest_preset(geom.scale);
                    self.settings.scale = self.active_scale;
                    self.active_geom = Some(geom.clone());
                    let _ = self.input_tx.send(InputCmd::SetDisplay {
                        geom: Some(geom.clone()),
                        video_height: self.stream_mode.height_px,
                    });
                    self.emit_display(&geom);
                    self.mark_all_dirty_and_force_keyframe();
                }
                Err(e) => slog!("[session] set_scale failed: {}", e),
            }
        }

        if new_settings.lossless != old.lossless {
            self.handle_lossless_toggled(new_settings.lossless);
        }

        if position_changed || (scale_changed && new_settings.position != "auto") {
            match self.display.set_position(&new_settings.position) {
                Ok(geom) => {
                    self.active_geom = Some(geom.clone());
                    let _ = self.input_tx.send(InputCmd::SetDisplay {
                        geom: Some(geom.clone()),
                        video_height: self.stream_mode.height_px,
                    });
                    self.emit_display(&geom);
                }
                Err(e) => slog!("[session] set_position failed: {}", e),
            }
        }
    }

    fn mark_all_dirty_and_force_keyframe(&mut self) {
        self.force_keyframe = true;
        self.still_gen = self.still_gen.wrapping_add(1);
        self.still_in_flight = false;
        let now = self.now_secs();
        if let Some(tracker) = self.still_tracker.as_mut() {
            let all = tracker.mark_all_dirty(now);
            if let Some(pending) = self.pending_dirty_blocks.as_mut() {
                pending.form_union(&all);
            }
        }
    }

    /// Frame pacing. DWM can hand the duplication frames much faster than the virtual
    /// monitor's mode (~120/s on a 60 Hz VDD next to a 144 Hz primary), but CONFIG promises
    /// `stream_fps` and the tablet's `maxFps` is what it can decode across all tiles.
    ///
    /// A token bucket (rate slightly above `stream_fps`, burst of 2) rather than a minimum
    /// interval: a 60 Hz source delivers frames in uneven pairs, and a minimum interval held
    /// ~30% of them for up to 11 ms. Returns `None` to dispatch now, or when to retry.
    fn pace_admit(&mut self, now: Instant) -> Option<Instant> {
        let rate = self.stream_fps.max(1) as f64 * 1.02;
        let elapsed = now.saturating_duration_since(self.pace_refilled_at).as_secs_f64();
        self.pace_tokens = (self.pace_tokens + elapsed * rate).min(PACE_BURST);
        self.pace_refilled_at = now;
        if self.pace_tokens >= 1.0 {
            self.pace_tokens -= 1.0;
            return None;
        }
        Some(now + Duration::from_secs_f64((1.0 - self.pace_tokens) / rate))
    }

    fn drain_latest_frame(&mut self) {
        let now = Instant::now();
        if !self.has_pending_latest_frame() {
            return;
        }
        if let Some(token_at) = self.pace_admit(now) {
            // Over the stream rate: leave the frame in the latest-frame slot (newer captures
            // coalesce into it, dirty rects merged). Normally the next capture arrives after the
            // token is due and is dispatched fresh on arrival; the timer, half a frame late, only
            // flushes the held frame if the source went quiet. Firing exactly at the token time
            // shipped a frame ~8 ms old from a 120 Hz source every time.
            let grace = Duration::from_secs_f64(0.5 / self.stream_fps.max(1) as f64);
            self.pace_wake_at = Some(token_at + grace);
            return;
        }
        self.pace_wake_at = None;
        let (frame, dropped, captured_at) = {
            let mut slot = self.latest_slot.lock().unwrap_or_else(|e| e.into_inner());
            let f = slot.frame.take();
            let d = slot.coalesced_skipped;
            slot.coalesced_skipped = 0;
            (f, d, slot.captured_at.take())
        };
        if let (Some(_), Some(at)) = (frame.as_ref(), captured_at) {
            crate::perf::since("slot", at);
            self.current_captured_at = Some(at);
        }
        self.skipped_frames += dropped;
        let Some(frame) = frame else {
            return;
        };
        if self.stopped {
            return;
        }
        if self.stream_mode.tiled() {
            self.handle_tiled_frame(frame);
        } else {
            self.handle_untiled_frame(frame);
        }
    }

    fn next_pts(&mut self, raw: u64) -> u64 {
        let mut pts = raw;
        if pts <= self.last_submitted_pts_micros {
            pts = self.last_submitted_pts_micros + 1;
        }
        self.last_submitted_pts_micros = pts;
        pts
    }

    fn record_dirty_blocks(&mut self, dirty: &[DirtyRect], unknown: bool) {
        let now = self.now_secs();
        if let Some(tracker) = self.still_tracker.as_mut() {
            let mask = tracker.mask_for_dirty_rects(dirty, unknown);
            tracker.mark_dirty(&mask, now);
            if let Some(pending) = self.pending_dirty_blocks.as_mut() {
                pending.form_union(&mask);
            }
        }
    }

    fn take_pending_dirty_blocks(&mut self) -> Option<BlockMask> {
        let pending = self.pending_dirty_blocks.take()?;
        if pending.is_empty() {
            self.pending_dirty_blocks = Some(pending);
            return None;
        }
        self.pending_dirty_blocks = self.still_tracker.as_ref().map(|t| t.empty_mask());
        Some(pending)
    }

    fn handle_untiled_frame(&mut self, frame: CapturedFrame) {
        self.record_dirty_blocks(&frame.dirty, frame.unknown_dirty);
        self.last_surface = Some(frame.surface.clone());
        self.last_pts_micros = Some(frame.pts_micros);

        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 || self.untiled_in_flight >= 2 {
            self.skipped_frames += 1;
            self.deferred_frame_pending = true;
            self.schedule_congestion_retry();
            return;
        }
        self.congestion_retry_at = None;
        self.deferred_frame_pending = false;

        let force = self.force_keyframe;
        self.force_keyframe = false;
        let pts = self.next_pts(frame.pts_micros);
        self.last_pts_micros = Some(pts);
        if let Some(dirty_for_frame) = self.take_pending_dirty_blocks() {
            self.untiled_pending_dirty.insert(pts, dirty_for_frame);
        }
        self.untiled_encode_starts.insert(pts, Instant::now());
        self.untiled_in_flight += 1;
        self.idle_sent = false;
        self.idle_retries = 0;
        self.frame_sequence = self.frame_sequence.wrapping_add(1);
        self.schedule_idle_refresh(150);

        if let Some(encs) = self.encoders.as_ref() {
            let _ = encs.senders[0].send(EncodeJob {
                generation: self.pipeline_gen,
                tile_index: 0,
                surface: frame.surface,
                stream_width: self.stream_mode.width_px,
                stream_height: self.stream_mode.height_px,
                crop: None,
                pts_micros: pts,
                force_keyframe: force,
                high_quality: false,
            });
        }
    }

    fn handle_tiled_frame(&mut self, frame: CapturedFrame) {
        let Some(grid) = self.tile_grid else {
            return;
        };
        self.record_dirty_blocks(&frame.dirty, frame.unknown_dirty);
        let dirty_mask = if frame.unknown_dirty {
            grid.full_mask()
        } else {
            grid.mask_for_dirty_rects(&frame.dirty)
        };
        self.last_surface = Some(frame.surface.clone());
        self.last_pts_micros = Some(frame.pts_micros);

        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 {
            self.skipped_frames += 1;
            self.pending_dirty_mask |= dirty_mask;
            self.deferred_frame_pending = true;
            self.schedule_congestion_retry();
            return;
        }
        self.drop_stalled_sets();
        if self.pending_sets.len() >= 2 || self.tablet_behind(Instant::now()) {
            self.skipped_frames += 1;
            self.pending_dirty_mask |= dirty_mask;
            self.deferred_frame_pending = true;
            self.schedule_congestion_retry();
            return;
        }
        self.congestion_retry_at = None;

        let mut force = self.force_keyframe;
        let safety_keyframe = !force && self.last_full_set_at.elapsed() > Duration::from_secs(10);
        if safety_keyframe {
            force = true;
        }
        let mask = if force {
            grid.full_mask()
        } else {
            dirty_mask | self.pending_dirty_mask
        };
        let pts = self.next_pts(frame.pts_micros);
        self.last_pts_micros = Some(pts);
        self.idle_sent = false;
        self.idle_retries = 0;
        self.frame_sequence = self.frame_sequence.wrapping_add(1);
        self.schedule_idle_refresh(150);

        let dirty_for_set = self.take_pending_dirty_blocks();
        if !self.dispatch_tiles(&frame.surface, pts, force, false, mask, dirty_for_set) {
            self.force_keyframe = true;
            self.pending_dirty_mask |= mask;
            self.deferred_frame_pending = true;
            self.schedule_congestion_retry();
            return;
        }
        self.force_keyframe = false;
        self.deferred_frame_pending = false;
        self.pending_dirty_mask = 0;
        if force {
            self.last_full_set_at = Instant::now();
        }
    }

    fn dispatch_tiles(
        &mut self,
        surface: &FrameSurface,
        pts_micros: u64,
        keyframe: bool,
        high_quality: bool,
        mask: u8,
        dirty_blocks: Option<BlockMask>,
    ) -> bool {
        let (Some(grid), Some(encs)) = (self.tile_grid, self.encoders.as_ref()) else {
            return false;
        };
        if encs.senders.len() != grid.tile_count() || mask == 0 {
            return false;
        }
        self.pending_sets.push_back(PendingSet {
            pts_micros,
            mask,
            keyframe,
            started: Instant::now(),
            captured_at: self.current_captured_at.take(),
            dirty_blocks,
            tiles: BTreeMap::new(),
        });
        for index in 0..grid.tile_count() {
            if (mask & (1u8 << index)) == 0 {
                continue;
            }
            let r = grid.tile_rect(index);
            let job = EncodeJob {
                generation: self.pipeline_gen,
                tile_index: index,
                surface: surface.clone(),
                stream_width: self.stream_mode.width_px,
                stream_height: self.stream_mode.height_px,
                crop: Some((r.x as u32, r.y as u32, r.width as u32, r.height as u32)),
                pts_micros,
                force_keyframe: keyframe,
                high_quality,
            };
            if encs.senders[index].send(job).is_err() {
                return false;
            }
        }
        true
    }

    fn handle_tile_output(
        &mut self,
        tile_index: usize,
        annex_b: Vec<u8>,
        keyframe: bool,
        pts_micros: u64,
    ) {
        if self.stopped {
            return;
        }
        let Some(pos) = self
            .pending_sets
            .iter()
            .position(|s| s.pts_micros == pts_micros)
        else {
            return;
        };
        let set = &mut self.pending_sets[pos];
        if (set.mask & (1u8 << tile_index)) == 0 || set.tiles.contains_key(&tile_index) {
            return;
        }
        set.tiles.insert(tile_index, (annex_b, keyframe));
        self.flush_ready_sets();
    }

    fn flush_ready_sets(&mut self) {
        while self.pending_sets.front().map(|s| s.complete()).unwrap_or(false) {
            if let Some(set) = self.pending_sets.pop_front() {
                self.flush_set(set);
            }
        }
    }

    fn flush_set(&mut self, set: PendingSet) {
        let Some(grid) = self.tile_grid else {
            return;
        };
        let mut payloads = Vec::with_capacity(set.expected());
        let mut bytes = 0usize;
        for index in 0..grid.tile_count() {
            if (set.mask & (1u8 << index)) == 0 {
                continue;
            }
            if let Some((data, keyframe)) = set.tiles.get(&index) {
                bytes += data.len();
                payloads.push(wire::encode_tile_payload(
                    set.pts_micros,
                    *keyframe,
                    index as u8,
                    set.mask,
                    data,
                ));
            }
        }
        if payloads.is_empty() {
            return;
        }
        let mut dirty_bytes = None;
        if self.hello.supports_png_stills {
            if let (Some(tracker), Some(dirty_blocks)) =
                (self.still_tracker.as_mut(), set.dirty_blocks.as_ref())
            {
                if let Some(rects) = tracker.consume_dirty_for_send(dirty_blocks) {
                    dirty_bytes = Some(dirty_payload(set.pts_micros, &rects));
                }
            }
        }
        let extra = dirty_bytes.as_ref().map(|d| d.len()).unwrap_or(0);
        self.client.send_tiles(payloads, dirty_bytes);
        self.unacked_sets.push_back((set.pts_micros, Instant::now()));
        self.has_sent_video_frame = true;
        self.frames_sent += 1;
        self.bytes_sent += bytes + extra;
        let set_ms = set.started.elapsed().as_secs_f64() * 1000.0;
        crate::perf::record_ms("set.encode", set_ms);
        if let Some(at) = set.captured_at {
            crate::perf::since("set.e2e", at);
        }
        self.encode_ms_total += set_ms;
        self.encode_count += 1;
    }

    fn handle_tile_drop(&mut self, tile_index: usize, pts_micros: u64) {
        if self.stopped {
            return;
        }
        if let Some(pos) = self
            .pending_sets
            .iter()
            .position(|s| s.pts_micros == pts_micros)
        {
            self.discard_sets_from(pos, &format!("tile {} dropped by encoder", tile_index));
        }
    }

    fn handle_untiled_drop(&mut self, pts_micros: u64) {
        if self.stopped {
            return;
        }
        self.untiled_in_flight = self.untiled_in_flight.saturating_sub(1);
        self.untiled_encode_starts.remove(&pts_micros);
        if let Some(dropped) = self.untiled_pending_dirty.remove(&pts_micros) {
            if let Some(pending) = self.pending_dirty_blocks.as_mut() {
                pending.form_union(&dropped);
            }
        }
        self.force_keyframe = true;
        if self.last_surface.is_some() {
            self.deferred_frame_pending = true;
            self.schedule_congestion_retry();
        }
    }

    fn discard_sets_from(&mut self, start_idx: usize, reason: &str) {
        if start_idx >= self.pending_sets.len() {
            return;
        }
        let mut end_idx = start_idx + 1;
        while end_idx < self.pending_sets.len() && !self.pending_sets[end_idx].keyframe {
            end_idx += 1;
        }
        for set in self.pending_sets.drain(start_idx..end_idx) {
            if let Some(dropped) = set.dirty_blocks {
                if let Some(pending) = self.pending_dirty_blocks.as_mut() {
                    pending.form_union(&dropped);
                }
            }
        }
        self.force_keyframe = true;
        slog!("[session] dropped tile set(s) ({})", reason);
        self.flush_ready_sets();
        if self.last_surface.is_some() {
            self.deferred_frame_pending = true;
            self.schedule_congestion_retry();
        }
    }

    fn drop_stalled_sets(&mut self) {
        if let Some(pos) = self
            .pending_sets
            .iter()
            .position(|s| s.started.elapsed() > Duration::from_millis(500))
        {
            self.discard_sets_from(pos, "stalled");
        }
    }

    fn handle_frame_encoded(&mut self, annex_b: Vec<u8>, keyframe: bool, pts_micros: u64) {
        if self.stopped {
            return;
        }
        self.untiled_in_flight = self.untiled_in_flight.saturating_sub(1);
        let payload = wire::encode_video_frame_payload(pts_micros, keyframe, &annex_b);
        let mut dirty_bytes = None;
        if let Some(dirty_blocks) = self.untiled_pending_dirty.remove(&pts_micros) {
            if self.hello.supports_png_stills {
                if let Some(tracker) = self.still_tracker.as_mut() {
                    if let Some(rects) = tracker.consume_dirty_for_send(&dirty_blocks) {
                        dirty_bytes = Some(dirty_payload(pts_micros, &rects));
                    }
                }
            }
        }
        let extra = dirty_bytes.as_ref().map(|d| d.len()).unwrap_or(0);
        self.client.send_frame(payload, dirty_bytes);
        self.has_sent_video_frame = true;
        self.frames_sent += 1;
        self.bytes_sent += annex_b.len() + extra;
        if let Some(started) = self.untiled_encode_starts.remove(&pts_micros) {
            self.encode_ms_total += started.elapsed().as_secs_f64() * 1000.0;
            self.encode_count += 1;
        }
    }

    fn send_immediate_keyframe_if_possible(&mut self) {
        let (Some(surface), Some(last_pts)) = (self.last_surface.clone(), self.last_pts_micros) else {
            return;
        };
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 {
            self.schedule_congestion_retry();
            return;
        }
        if self.stream_mode.tiled() {
            self.drop_stalled_sets();
            let Some(grid) = self.tile_grid else {
                return;
            };
            if self.pending_sets.len() >= 2 {
                self.schedule_congestion_retry();
                return;
            }
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            let dirty_for_set = self.take_pending_dirty_blocks();
            if !self.dispatch_tiles(&surface, pts, true, false, grid.full_mask(), dirty_for_set) {
                self.schedule_congestion_retry();
                return;
            }
            self.force_keyframe = false;
            self.deferred_frame_pending = false;
            self.pending_dirty_mask = 0;
            self.last_full_set_at = Instant::now();
            self.congestion_retry_at = None;
        } else {
            if self.untiled_in_flight >= 2 {
                self.schedule_congestion_retry();
                return;
            }
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            if let Some(dirty_for_frame) = self.take_pending_dirty_blocks() {
                self.untiled_pending_dirty.insert(pts, dirty_for_frame);
            }
            self.untiled_encode_starts.insert(pts, Instant::now());
            self.untiled_in_flight += 1;
            self.force_keyframe = false;
            self.deferred_frame_pending = false;
            self.congestion_retry_at = None;
            if let Some(encs) = self.encoders.as_ref() {
                let _ = encs.senders[0].send(EncodeJob {
                    generation: self.pipeline_gen,
                    tile_index: 0,
                    surface,
                    stream_width: self.stream_mode.width_px,
                    stream_height: self.stream_mode.height_px,
                    crop: None,
                    pts_micros: pts,
                    force_keyframe: true,
                    high_quality: false,
                });
            }
        }
    }

    /// Presentation pacing (docs/protocol.md "Pacing on presentation"): once the tablet acks,
    /// keep at most `MAX_UNACKED_SETS` tiled sets between the socket and its screen. Past that,
    /// captures wait and the newest one goes when an ACK frees a slot. At 60 fps the tablet
    /// decodes a 4-tile set with almost no slack, so a Wi-Fi burst otherwise leaves a decoder
    /// backlog that never drains. Keyframe requests are not gated.
    fn tablet_behind(&mut self, now: Instant) -> bool {
        if !self.acks_seen {
            return false;
        }
        while let Some(&(_, sent_at)) = self.unacked_sets.front() {
            if now.duration_since(sent_at) > UNACKED_TIMEOUT {
                self.unacked_sets.pop_front();
            } else {
                break;
            }
        }
        self.unacked_sets.len() >= MAX_UNACKED_SETS
    }

    fn record_ack(&mut self, ack: PresentedAck) {
        self.acks_seen = true;
        self.unacked_sets.retain(|&(p, _)| p > ack.pts_micros);
        if self.deferred_frame_pending
            && !self.force_keyframe
            && self.congestion_retry_at.is_some()
            && !self.tablet_behind(Instant::now())
        {
            self.congestion_retry_at = None;
            self.run_congestion_retry();
        }
    }

    fn schedule_congestion_retry(&mut self) {
        if self.congestion_retry_at.is_none() && !self.stopped {
            self.congestion_retry_at = Some(Instant::now() + Duration::from_millis(25));
        }
    }

    fn run_congestion_retry(&mut self) {
        if self.stopped || (!self.deferred_frame_pending && !self.force_keyframe) {
            return;
        }
        if self.force_keyframe {
            self.send_immediate_keyframe_if_possible();
            return;
        }
        let (Some(surface), Some(last_pts)) = (self.last_surface.clone(), self.last_pts_micros) else {
            return;
        };
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 {
            self.schedule_congestion_retry();
            return;
        }
        if self.stream_mode.tiled() {
            self.drop_stalled_sets();
            let Some(grid) = self.tile_grid else {
                return;
            };
            if self.pending_sets.len() >= 2 || self.tablet_behind(Instant::now()) {
                self.schedule_congestion_retry();
                return;
            }
            let mask = if self.pending_dirty_mask == 0 {
                grid.full_mask()
            } else {
                self.pending_dirty_mask
            };
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            let dirty_for_set = self.take_pending_dirty_blocks();
            if !self.dispatch_tiles(&surface, pts, false, false, mask, dirty_for_set) {
                self.schedule_congestion_retry();
                return;
            }
            self.deferred_frame_pending = false;
            self.pending_dirty_mask = 0;
            self.idle_sent = false;
            self.idle_retries = 0;
            self.frame_sequence = self.frame_sequence.wrapping_add(1);
            self.schedule_idle_refresh(150);
        } else {
            if self.untiled_in_flight >= 2 {
                self.schedule_congestion_retry();
                return;
            }
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            if let Some(dirty_for_frame) = self.take_pending_dirty_blocks() {
                self.untiled_pending_dirty.insert(pts, dirty_for_frame);
            }
            self.untiled_encode_starts.insert(pts, Instant::now());
            self.untiled_in_flight += 1;
            self.deferred_frame_pending = false;
            self.idle_sent = false;
            self.idle_retries = 0;
            self.frame_sequence = self.frame_sequence.wrapping_add(1);
            self.schedule_idle_refresh(150);
            if let Some(encs) = self.encoders.as_ref() {
                let _ = encs.senders[0].send(EncodeJob {
                    generation: self.pipeline_gen,
                    tile_index: 0,
                    surface,
                    stream_width: self.stream_mode.width_px,
                    stream_height: self.stream_mode.height_px,
                    crop: None,
                    pts_micros: pts,
                    force_keyframe: false,
                    high_quality: false,
                });
            }
        }
    }

    fn schedule_idle_refresh(&mut self, delay_ms: u64) {
        if !self.settings.idle_refresh {
            return;
        }
        self.idle_refresh_at = Some((
            Instant::now() + Duration::from_millis(delay_ms),
            self.frame_sequence,
        ));
    }

    fn retry_idle_refresh(&mut self) {
        if self.idle_retries < 10 {
            self.idle_retries += 1;
            self.schedule_idle_refresh(50);
        }
    }

    fn send_idle_refresh(&mut self) {
        if self.stopped || !self.settings.idle_refresh || self.idle_sent {
            return;
        }
        let (Some(surface), Some(last_pts)) = (self.last_surface.clone(), self.last_pts_micros) else {
            return;
        };
        if self.deferred_frame_pending {
            self.retry_idle_refresh();
            return;
        }
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 {
            self.retry_idle_refresh();
            return;
        }
        if self.stream_mode.tiled() {
            self.drop_stalled_sets();
            let Some(grid) = self.tile_grid else {
                return;
            };
            if self.pending_sets.len() >= 2 {
                self.retry_idle_refresh();
                return;
            }
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            // Idle refresh sends NO DIRTY (nothing changed).
            if !self.dispatch_tiles(&surface, pts, true, true, grid.full_mask(), None) {
                self.retry_idle_refresh();
                return;
            }
            self.idle_sent = true;
            self.force_keyframe = false;
            self.deferred_frame_pending = false;
            self.pending_dirty_mask = 0;
            self.last_full_set_at = Instant::now();
        } else {
            if self.untiled_in_flight >= 2 {
                self.retry_idle_refresh();
                return;
            }
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            self.untiled_encode_starts.insert(pts, Instant::now());
            self.untiled_in_flight += 1;
            self.idle_sent = true;
            self.force_keyframe = false;
            self.deferred_frame_pending = false;
            if let Some(encs) = self.encoders.as_ref() {
                let _ = encs.senders[0].send(EncodeJob {
                    generation: self.pipeline_gen,
                    tile_index: 0,
                    surface,
                    stream_width: self.stream_mode.width_px,
                    stream_height: self.stream_mode.height_px,
                    crop: None,
                    pts_micros: pts,
                    force_keyframe: true,
                    high_quality: true,
                });
            }
        }
    }

    fn handle_lossless_toggled(&mut self, enabled: bool) {
        if enabled {
            if !self.hello.supports_png_stills {
                return;
            }
            let now = self.now_secs();
            if let Some(tracker) = self.still_tracker.as_mut() {
                if self.has_sent_video_frame {
                    tracker.touch_all_quiet_start(now);
                }
            }
            self.next_still_at = Some(Instant::now() + Duration::from_millis(50));
            return;
        }
        self.next_still_at = None;
        self.still_gen = self.still_gen.wrapping_add(1);
        self.still_in_flight = false;
        let settled_mask = self
            .still_tracker
            .as_ref()
            .filter(|t| t.settled_count() > 0)
            .map(|t| t.settled_mask());
        if let Some(mask) = settled_mask {
            if let Some(pending) = self.pending_dirty_blocks.as_mut() {
                pending.form_union(&mask);
            }
            if self.last_surface.is_some() {
                self.deferred_frame_pending = true;
                self.run_congestion_retry();
            }
        }
    }

    fn has_pending_latest_frame(&self) -> bool {
        self.latest_slot
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .frame
            .is_some()
    }

    fn still_tick(&mut self) {
        if self.stopped
            || !self.hello.supports_png_stills
            || !self.settings.lossless
            || self.still_in_flight
            || !self.has_sent_video_frame
            || self.deferred_frame_pending
        {
            return;
        }
        if let Some(geom) = self.active_geom.as_ref() {
            if geom.pixel_width < self.stream_mode.width_px
                || geom.pixel_height < self.stream_mode.height_px
            {
                return;
            }
        }
        if self.has_pending_latest_frame() {
            self.drain_latest_frame();
            if self.stopped || self.deferred_frame_pending || self.has_pending_latest_frame() {
                return;
            }
        }
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        let max_start_backlog = if self.client.is_loopback {
            512_000
        } else {
            256_000
        };
        if backlog_frames > 1 || backlog_bytes > max_start_backlog {
            return;
        }
        let now = self.now_secs();
        let Some(tracker) = self.still_tracker.as_mut() else {
            return;
        };
        if !tracker.has_budget(now) {
            return;
        }
        let Some((rects, snapshot_epoch)) = tracker.ready_rects(now, 0.2) else {
            return;
        };
        let Some(cap) = self.capture.as_ref() else {
            return;
        };

        let host_now = self.origin.elapsed().as_micros() as u64;
        let still_pts = host_now.max(self.last_submitted_pts_micros + 1);
        let generation = self.pipeline_gen;
        let still_gen = self.still_gen;
        let stream_w = self.stream_mode.width_px;
        let stream_h = self.stream_mode.height_px;
        let still_req_tx = cap.still_req_tx.clone();
        let worker_tx = self.self_tx.clone();
        // Read stills straight from the last dispatched GPU frame on the still thread when we can
        // (no capture-thread stall); otherwise ask the capture thread (fake source, CPU frames).
        #[cfg(windows)]
        let gpu_frame = match self.last_surface.as_ref() {
            Some(FrameSurface::GpuBgra(g)) if g.shared_handle != 0 => Some(Arc::clone(g)),
            _ => None,
        };
        self.still_in_flight = true;

        let _ = thread::Builder::new()
            .name("still-encode".into())
            .spawn(move || {
                #[cfg(windows)]
                if let Some(frame) = gpu_frame {
                    let start = Instant::now();
                    let res = crate::win::capture::read_frame_bgra(&frame, stream_w, stream_h);
                    drop(frame);
                    crate::perf::since("still.read", start);
                    let cmd = match res {
                        Ok(img) => SessionCmd::StillEncoded {
                            generation,
                            still_gen,
                            pts_micros: still_pts,
                            snapshot_epoch,
                            encoded: encode_pngs_from_bgra(
                                &img.data, img.stride, img.width, img.height, &rects,
                            ),
                        },
                        Err(error) => SessionCmd::StillFailed {
                            generation,
                            still_gen,
                            error,
                        },
                    };
                    let _ = worker_tx.send(cmd);
                    return;
                }
                let (reply_tx, reply_rx) = mpsc::channel();
                if still_req_tx
                    .send(StillCaptureReq {
                        stream_width: stream_w,
                        stream_height: stream_h,
                        reply: reply_tx,
                    })
                    .is_err()
                {
                    let _ = worker_tx.send(SessionCmd::StillFailed {
                        generation,
                        still_gen,
                        error: "capture thread exited".to_string(),
                    });
                    return;
                }
                match reply_rx.recv_timeout(Duration::from_secs(2)) {
                    Ok(Ok(img)) => {
                        let encoded =
                            encode_pngs_from_bgra(&img.data, img.stride, img.width, img.height, &rects);
                        let _ = worker_tx.send(SessionCmd::StillEncoded {
                            generation,
                            still_gen,
                            pts_micros: still_pts,
                            snapshot_epoch,
                            encoded,
                        });
                    }
                    Ok(Err(error)) => {
                        let _ = worker_tx.send(SessionCmd::StillFailed {
                            generation,
                            still_gen,
                            error,
                        });
                    }
                    Err(_) => {
                        let _ = worker_tx.send(SessionCmd::StillFailed {
                            generation,
                            still_gen,
                            error: "still capture timed out".to_string(),
                        });
                    }
                }
            });
    }

    fn handle_still_encoded(
        &mut self,
        encoded: Vec<(BlockRect, Vec<u8>)>,
        pts_micros: u64,
        snapshot_epoch: u64,
    ) {
        self.still_in_flight = false;
        if self.stopped || !self.hello.supports_png_stills || !self.settings.lossless {
            return;
        }
        if self.has_pending_latest_frame() {
            self.drain_latest_frame();
            if self.stopped {
                return;
            }
        }
        let max_burst_backlog = if self.client.is_loopback {
            2_000_000
        } else {
            512_000
        };
        let now = self.now_secs();
        let Some(tracker) = self.still_tracker.as_mut() else {
            return;
        };

        for (rect, png) in encoded {
            if !tracker.can_send_rect(&rect, snapshot_epoch) {
                continue;
            }
            let payload = still_payload(pts_micros, &rect, &png);
            let wire_bytes = payload.len() + 5;
            let (backlog_frames, backlog_bytes) = self.client.backlog();
            if backlog_frames > 1
                || (backlog_bytes > 0 && backlog_bytes + wire_bytes > max_burst_backlog)
            {
                break;
            }
            if !tracker.consume_budget(wire_bytes, now) {
                break;
            }
            self.bytes_sent += payload.len();
            self.client.send(msg::STILL, payload);
            if pts_micros > self.last_submitted_pts_micros {
                self.last_submitted_pts_micros = pts_micros;
            }
            tracker.mark_settled(&rect);
        }
    }

    fn tick_1s(&mut self) {
        if self.stopped {
            return;
        }
        self.poll_display_changes();
        if self.stream_mode.tiled() {
            self.drop_stalled_sets();
        }

        let ping_ts = self.client.now_micros().to_be_bytes().to_vec();
        self.client.send(msg::HOST_PING, ping_ts);

        if let Some(line) = crate::perf::drain_line() {
            slog!(
                "[perf] fps={} skipped={} inflight={} {}",
                self.frames_sent,
                self.skipped_frames,
                self.pending_sets.len(),
                line
            );
        }

        let encode_ms = if self.encode_count > 0 {
            self.encode_ms_total / self.encode_count as f64
        } else {
            0.0
        };
        let mbps = (self.bytes_sent as f64 * 8.0) / 1_000_000.0;
        self.emitter.emit(json!({
            "event": "stats",
            "fps": round1(self.frames_sent as f64),
            "mbps": round1(mbps),
            "encodeMs": round1(encode_ms),
            "rttMs": round1(self.client.latest_rtt_ms()),
            "skipped": self.skipped_frames,
        }));
        self.frames_sent = 0;
        self.bytes_sent = 0;
        self.skipped_frames = 0;
        self.encode_ms_total = 0.0;
        self.encode_count = 0;
    }

    fn poll_display_changes(&mut self) {
        let Some(geom) = self.display.poll_geometry() else {
            return;
        };
        let preset = closest_preset(geom.scale);
        let same_preset = (preset - self.active_scale).abs() < 0.005;
        let same_geom = self.active_geom.as_ref().map(|prev| {
            prev.x == geom.x
                && prev.y == geom.y
                && prev.pixel_width == geom.pixel_width
                && prev.pixel_height == geom.pixel_height
        }) == Some(true);
        if same_preset && same_geom {
            return;
        }
        self.active_scale = preset;
        self.settings.scale = preset;
        self.active_geom = Some(geom.clone());
        let _ = self.input_tx.send(InputCmd::SetDisplay {
            geom: Some(geom.clone()),
            video_height: self.stream_mode.height_px,
        });
        if !same_preset {
            let _ = self
                .notify_tx
                .send(SessionNotification::ScaleChanged(preset));
            self.emitter.emit(json!({ "event": "scale", "scale": preset }));
        }
        self.emit_display(&geom);
        self.mark_all_dirty_and_force_keyframe();
    }

    fn emit_display(&self, geom: &DisplayGeometry) {
        self.emitter.emit(json!({
            "event": "display",
            "displayId": geom.display_id,
            "widthPt": geom.width_pt(),
            "heightPt": geom.height_pt(),
            "x": geom.x,
            "y": geom.y,
        }));
    }

    fn fail(&mut self, message: &str) {
        if self.stopped {
            return;
        }
        self.stopped = true;
        slog!("[session] fatal error: {}", message);
        self.emitter
            .emit(json!({ "event": "error", "message": message }));
        self.teardown_pipeline();
        let _ = self.notify_tx.send(SessionNotification::Failed {
            conn_id: self.client.id,
            reason: "stream setup failed".to_string(),
        });
    }
}

fn spawn_encoder_thread(
    tile_index: usize,
    tiled: bool,
    config: EncoderConfig,
    factory: Arc<dyn PlatformFactory>,
    #[cfg(windows)] d3d_device: Option<windows::Win32::Graphics::Direct3D11::ID3D11Device>,
    worker_tx: mpsc::Sender<SessionCmd>,
) -> Result<(mpsc::Sender<EncodeJob>, thread::JoinHandle<()>), String> {
    let (job_tx, job_rx) = mpsc::channel::<EncodeJob>();
    let (ready_tx, ready_rx) = mpsc::channel::<Result<(), String>>();

    let handle = thread::Builder::new()
        .name(format!("encoder-{}", tile_index))
        .spawn(move || {
            crate::perf::set_thread_tile(tile_index);
            #[cfg(windows)]
            let encoder_res = factory.create_encoder(config, d3d_device);
            #[cfg(not(windows))]
            let encoder_res = factory.create_encoder(config);

            let mut encoder = match encoder_res {
                Ok(enc) => {
                    let _ = ready_tx.send(Ok(()));
                    enc
                }
                Err(e) => {
                    let _ = ready_tx.send(Err(e));
                    return;
                }
            };

            while let Ok(job) = job_rx.recv() {
                let encode_start = Instant::now();
                let result = encoder.encode(
                    &job.surface,
                    job.stream_width,
                    job.stream_height,
                    job.crop,
                    job.pts_micros,
                    job.force_keyframe,
                    job.high_quality,
                );
                crate::perf::record_tile("total", encode_start.elapsed());
                match result {
                    Ok(Some(sample)) => {
                        let cmd = if tiled {
                            SessionCmd::TileEncoded {
                                generation: job.generation,
                                tile_index: job.tile_index,
                                pts_micros: job.pts_micros,
                                keyframe: sample.keyframe,
                                annex_b: sample.annex_b,
                            }
                        } else {
                            SessionCmd::FrameEncoded {
                                generation: job.generation,
                                pts_micros: job.pts_micros,
                                keyframe: sample.keyframe,
                                annex_b: sample.annex_b,
                            }
                        };
                        let _ = worker_tx.send(cmd);
                    }
                    Ok(None) => {
                        let cmd = if tiled {
                            SessionCmd::TileDropped {
                                generation: job.generation,
                                tile_index: job.tile_index,
                                pts_micros: job.pts_micros,
                            }
                        } else {
                            SessionCmd::FrameDropped {
                                generation: job.generation,
                                pts_micros: job.pts_micros,
                            }
                        };
                        let _ = worker_tx.send(cmd);
                    }
                    Err(e) => {
                        slog!("[encoder {}] encode error: {}", tile_index, e);
                        let cmd = if tiled {
                            SessionCmd::TileDropped {
                                generation: job.generation,
                                tile_index: job.tile_index,
                                pts_micros: job.pts_micros,
                            }
                        } else {
                            SessionCmd::FrameDropped {
                                generation: job.generation,
                                pts_micros: job.pts_micros,
                            }
                        };
                        let _ = worker_tx.send(cmd);
                    }
                }
            }
        })
        .map_err(|e| format!("could not spawn encoder thread {}: {}", tile_index, e))?;

    match ready_rx.recv() {
        Ok(Ok(())) => Ok((job_tx, handle)),
        Ok(Err(e)) => {
            let _ = handle.join();
            Err(e)
        }
        Err(_) => {
            let _ = handle.join();
            Err(format!("encoder thread {} exited during init", tile_index))
        }
    }
}

/// Frame pacing burst size (frames), see `SessionWorker::pace_admit`.
const PACE_BURST: f64 = 2.0;

fn round1(value: f64) -> f64 {
    (value * 10.0).round() / 10.0
}
