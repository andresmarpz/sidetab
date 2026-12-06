use std::collections::{BTreeMap, VecDeque};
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
use crate::policy::{area_class, MotionPolicy, Rep as PolicyRep, Transport};
use crate::server::ClientConn;
use crate::slog;
use crate::stills::{
    dirty_payload, encode_pngs_from_bgra, encode_pngs_from_bgra_offset, sort_rects_by_focus,
    still_payload, BlockMask, BlockRect, StillTracker, STILL_INFLIGHT_USB_BYTES,
    STILL_INFLIGHT_WIFI_BYTES, STILL_MAX_BLOCK_ROWS_USB, STILL_MAX_BLOCK_ROWS_WIFI,
};
use crate::tiles::{DirtyRect, TileGrid};
use crate::wire::{self, msg, Hello, HybridPlan, PresentedAck, ScaledRung, StreamMode};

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
/// Single-frame reps allowed unacknowledged before captures wait.
const MAX_UNACKED_FRAMES: usize = 3;
/// An unacknowledged set older than this was lost or dropped; stop waiting for it.
const UNACKED_TIMEOUT: Duration = Duration::from_millis(500);

/// How long after the last scaled frame a settled tile set refreshes the stills mask.
const SETTLE_DELAY: Duration = Duration::from_millis(100);
/// A scaled keyframe request answered with an IDR of the last frame waits this long after the
/// previous scaled IDR, so a burst of requests does not become a burst of IDRs.
const SCALED_KEY_REQUEST_COOLDOWN: Duration = Duration::from_millis(400);
/// A native tile this old gets a keyframe when it re-enters the native stream.
const TILE_KEYFRAME_REFRESH: Duration = Duration::from_secs(10);
/// Hybrid stills wait 150 ms of quiet; classic keeps 200 ms (spec §7.2).
const HYBRID_STILL_QUIET_SECONDS: f64 = 0.15;
const CLASSIC_STILL_QUIET_SECONDS: f64 = 0.2;
/// Drain interval of the hybrid still send queue (spec §7.2).
const STILL_DRAIN_INTERVAL: Duration = Duration::from_millis(4);

/// The stream rep a pending frame or ACK belongs to.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum FrameKind {
    Tiles,
    Native,
    Scaled(usize),
}

impl FrameKind {
    fn policy_rep(self) -> PolicyRep {
        match self {
            Self::Scaled(_) => PolicyRep::Scaled,
            _ => PolicyRep::Native,
        }
    }

    /// Telemetry label: `n` for either native rep, `s<k>` for a scaled rung.
    fn label(self) -> String {
        match self {
            Self::Scaled(rung) => format!("s{}", rung),
            _ => "n".to_string(),
        }
    }
}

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
    ScaledEncoded {
        generation: u64,
        rung: usize,
        pts_micros: u64,
        keyframe: bool,
        annex_b: Vec<u8>,
    },
    ScaledDropped {
        generation: u64,
        rung: usize,
        pts_micros: u64,
    },
    /// A scaled rung's encoder finished creating (or failed) on its own thread.
    ScaledEncoderReady {
        generation: u64,
        rung: usize,
        ready: Result<(), String>,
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
    kind: FrameKind,
    pts_micros: u64,
    mask: u8,
    keyframe: bool,
    prime: bool,
    started: Instant,
    captured_at: Option<Instant>,
    dirty_blocks: Option<BlockMask>,
    /// Tile payloads keyed by tile index (tile sets only).
    tiles: BTreeMap<usize, (Vec<u8>, bool)>,
    /// The single encoded access unit (native and scaled reps).
    frame: Option<(Vec<u8>, bool)>,
    unit: usize,
    cls: usize,
}

impl PendingSet {
    fn expected(&self) -> usize {
        self.mask.count_ones() as usize
    }

    fn complete(&self) -> bool {
        match self.kind {
            FrameKind::Tiles => self.tiles.len() >= self.expected(),
            _ => self.frame.is_some(),
        }
    }
}

/// One encoded still waiting for the 4 ms drain to send it (hybrid mode only).
struct QueuedStill {
    rect: BlockRect,
    png: Vec<u8>,
    pts_micros: u64,
    snapshot_epoch: u64,
}

/// A frame sent but not yet acknowledged as shown (PRESENTED_ACK), with send time.
struct UnackedFrame {
    pts_micros: u64,
    sent_at: Instant,
    kind: FrameKind,
    unit: usize,
    cls: usize,
    bytes: usize,
    /// Feeds the policy's cost tables: not a keyframe, not the first frame after a pause.
    clean: bool,
}

struct ScaledEncoder {
    rung: usize,
    sender: Option<mpsc::Sender<EncodeJob>>,
    handle: Option<thread::JoinHandle<()>>,
}

impl ScaledEncoder {
    fn stop(&mut self) {
        self.sender.take();
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }

    /// Drops the job channel and joins the thread in the background.
    fn stop_async(&mut self) {
        self.sender.take();
        if let Some(handle) = self.handle.take() {
            let _ = thread::Builder::new()
                .name("encoder-retire".into())
                .spawn(move || {
                    let _ = handle.join();
                });
        }
    }
}

/// Hybrid state: the plan, the motion policy, and the scaled encoder for the current rung.
struct HybridRuntime {
    plan: HybridPlan,
    policy: MotionPolicy,
    rungs: Vec<ScaledRung>,
    has_native: bool,
    /// The scaled rung whose encoder exists and accepts jobs.
    live_rung: usize,
    scaled: Option<ScaledEncoder>,
    /// A scaled encoder being created on its own thread.
    pending: Option<ScaledEncoder>,
    /// Rungs whose encoder could not be created (that rung and every smaller one).
    available: Vec<bool>,
    /// The rung of the last scaled frame submitted to the encoder (spec §6.1-3).
    submitted_rung: Option<usize>,
    needs_prime: bool,
    needs_key: bool,
    last_key_at: Option<Instant>,
    /// Tiles of the native stream that the scaled rep made stale.
    tile_stale_mask: u8,
    tile_key_at: Vec<Instant>,
    last_rep: FrameKind,
    settle_at: Option<(Instant, u64)>,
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
    /// Last injected pointer in normalized tablet coordinates (still focus in hybrid mode).
    last_pointer: Arc<Mutex<Option<(f32, f32)>>>,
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
        let (mut stream_mode, mut stream_fps) = hello.select_mode(settings.fps, &settings.prefer);
        if let Some(plan) = hello.hybrid_plan(settings.fps, settings.dynamic_resolution) {
            stream_mode = plan.native.clone().unwrap_or(StreamMode {
                width_px: plan.canvas_width,
                height_px: plan.canvas_height,
                max_fps: plan.fps,
                tiles_x: 1,
                tiles_y: 1,
            });
            stream_fps = plan.fps;
        }
        let conn_id = client.id;
        let (cmd_tx, cmd_rx) = mpsc::channel::<SessionCmd>();
        let (input_tx, input_rx) = mpsc::channel::<InputCmd>();
        let cancelling = Arc::new(AtomicBool::new(false));
        let last_pointer = Arc::new(Mutex::new(None));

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
        let worker_pointer = Arc::clone(&last_pointer);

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
                    worker_pointer,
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
            last_pointer,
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
                        let mut slot = self
                            .last_pointer
                            .lock()
                            .unwrap_or_else(|e| e.into_inner());
                        *slot = Some((x, y));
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
                }
                if target & 0x02 != 0 {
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
    last_pointer: Arc<Mutex<Option<(f32, f32)>>>,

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
    has_sent_video_frame: bool,

    still_tracker: Option<StillTracker>,
    pending_dirty_blocks: Option<BlockMask>,
    still_in_flight: bool,
    logged_still_error: bool,
    /// Encoded stills waiting for the drain (hybrid mode only).
    still_queue: VecDeque<QueuedStill>,
    still_drain_at: Option<Instant>,

    pending_sets: VecDeque<PendingSet>,
    /// Frames sent but not yet acknowledged as shown (PRESENTED_ACK).
    unacked_sets: VecDeque<UnackedFrame>,
    /// When the last video frame went to the socket per path, for `UnackedFrame::clean`.
    last_native_sent: Option<Instant>,
    last_scaled_sent: Option<Instant>,
    /// True once the tablet has sent an ACK; older tablets never do and are not paced.
    acks_seen: bool,

    hybrid: Option<HybridRuntime>,
    /// Rep to replay when a deferred frame can go (see `run_congestion_retry`).
    deferred_rep: Option<FrameKind>,
    #[cfg(windows)]
    gpu_device: Option<windows::Win32::Graphics::Direct3D11::ID3D11Device>,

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
        last_pointer: Arc<Mutex<Option<(f32, f32)>>>,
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
            last_pointer,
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
            has_sent_video_frame: false,
            still_tracker: None,
            pending_dirty_blocks: None,
            still_in_flight: false,
            logged_still_error: false,
            still_queue: VecDeque::new(),
            still_drain_at: None,
            pending_sets: VecDeque::new(),
            unacked_sets: VecDeque::new(),
            last_native_sent: None,
            last_scaled_sent: None,
            acks_seen: false,
            hybrid: None,
            deferred_rep: None,
            #[cfg(windows)]
            gpu_device: None,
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

    /// The tablet canvas in pixels: the hybrid plan's canvas, else the classic stream size.
    fn canvas_size(&self) -> (u32, u32) {
        self.hybrid.as_ref().map_or(
            (self.stream_mode.width_px, self.stream_mode.height_px),
            |h| (h.plan.canvas_width, h.plan.canvas_height),
        )
    }

    /// Still focus in canvas pixels: the last injected pointer, else the top centre (spec §7.3).
    fn still_focus(&self) -> (f64, f64) {
        let (width, height) = self.canvas_size();
        let pointer = self
            .last_pointer
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .as_ref()
            .copied();
        match pointer {
            Some((x, y)) if x.is_finite() && y.is_finite() => (
                (x as f64).clamp(0.0, 1.0) * width as f64,
                (y as f64).clamp(0.0, 1.0) * height as f64,
            ),
            _ => (width as f64 / 2.0, 0.0),
        }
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
        if let Some(t) = self.still_drain_at {
            if t < nearest {
                nearest = t;
            }
        }
        if let Some((t, _)) = self.hybrid.as_ref().and_then(|h| h.settle_at) {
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
        if let Some((t, seq)) = self.hybrid.as_ref().and_then(|h| h.settle_at) {
            if now >= t {
                if let Some(h) = self.hybrid.as_mut() {
                    h.settle_at = None;
                }
                if seq == self.frame_sequence {
                    self.send_settle_set();
                }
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
        if let Some(t) = self.still_drain_at {
            if now >= t {
                self.still_drain_at = None;
                self.drain_still_queue();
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
            SessionCmd::ScaledKeyframeRequest => {
                if let Some(hy) = self.hybrid.as_mut() {
                    hy.needs_key = true;
                    // With the scaled picture on screen and nothing new to capture, the next
                    // scaled frame may never come: answer with an IDR of the last frame now.
                    let recent = hy
                        .last_key_at
                        .is_some_and(|at| at.elapsed() < SCALED_KEY_REQUEST_COOLDOWN);
                    if !recent {
                        if let Some(rung) = self.scaled_rep_target() {
                            self.send_scaled_keyframe(rung);
                        }
                    }
                }
            }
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
            SessionCmd::ScaledEncoded {
                generation,
                rung,
                pts_micros,
                keyframe,
                annex_b,
            } => {
                if generation == self.pipeline_gen {
                    self.handle_scaled_output(rung, annex_b, keyframe, pts_micros);
                }
            }
            SessionCmd::ScaledDropped {
                generation,
                rung,
                pts_micros,
            } => {
                if generation == self.pipeline_gen {
                    self.handle_scaled_drop(rung, pts_micros);
                }
            }
            SessionCmd::ScaledEncoderReady {
                generation,
                rung,
                ready,
            } => {
                if generation == self.pipeline_gen {
                    self.handle_scaled_encoder_ready(rung, ready);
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

        let (classic_mode, classic_fps) = self
            .hello
            .select_mode(self.settings.fps, &self.settings.prefer);
        let mut plan = self
            .hello
            .hybrid_plan(self.settings.fps, self.settings.dynamic_resolution);
        let mut mode = match plan.as_ref() {
            Some(p) => p.native.clone().unwrap_or(StreamMode {
                width_px: p.canvas_width,
                height_px: p.canvas_height,
                max_fps: p.fps,
                tiles_x: 1,
                tiles_y: 1,
            }),
            None => classic_mode.clone(),
        };
        let mut fps = plan.as_ref().map_or(classic_fps, |p| p.fps);
        self.stream_mode = mode.clone();
        self.stream_fps = fps;
        let mut stream_w = mode.width_px;
        let mut stream_h = mode.height_px;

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
        let mut capture_source = self
            .factory
            .create_capture(&geom, stream_w, stream_h, fps)?;
        #[cfg(windows)]
        let mut gpu_dev = capture_source.gpu_device();

        // Create rung 0's scaled encoder now; if it cannot exist the tablet gets the classic stream.
        let mut scaled0 = None;
        if let Some(p) = plan.as_ref() {
            let cfg = self.scaled_config(p, 0);
            match spawn_encoder_thread(
                scaled_index(0),
                EncoderRole::Scaled(0),
                cfg,
                Arc::clone(&self.factory),
                #[cfg(windows)]
                gpu_dev.clone(),
                self.self_tx.clone(),
            ) {
                Ok(enc) => scaled0 = Some(enc),
                Err(e) => {
                    slog!(
                        "[session] hybrid rung 0 encoder unavailable ({}); streaming classic",
                        e
                    );
                    plan = None;
                    mode = classic_mode.clone();
                    fps = classic_fps;
                    self.stream_mode = mode.clone();
                    self.stream_fps = fps;
                    if mode.width_px != stream_w || mode.height_px != stream_h {
                        capture_source.stop();
                        drop(capture_source);
                        capture_source =
                            self.factory
                                .create_capture(&geom, mode.width_px, mode.height_px, fps)?;
                        #[cfg(windows)]
                        {
                            gpu_dev = capture_source.gpu_device();
                        }
                        stream_w = mode.width_px;
                        stream_h = mode.height_px;
                        let _ = self.input_tx.send(InputCmd::SetDisplay {
                            geom: Some(geom.clone()),
                            video_height: stream_h,
                        });
                    }
                }
            }
        }

        // Build encoders (1 per tile when tiled, else 1 full-frame encoder).
        let has_native = plan.as_ref().is_none_or(|p| p.native.is_some());
        let max_qp = self.settings.max_allowed_frame_qp();
        if !has_native {
            self.tile_grid = None;
            self.encoders = None;
        } else if mode.tiled() {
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
                    EncoderRole::Tiles,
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
                EncoderRole::Native,
                enc_cfg,
                Arc::clone(&self.factory),
                #[cfg(windows)]
                gpu_dev.clone(),
                self.self_tx.clone(),
            )?;
            self.tile_grid = None;
            self.encoders = Some(RunningEncoders {
                senders: vec![tx],
                handles: vec![handle],
            });
        }
        #[cfg(windows)]
        {
            self.gpu_device = gpu_dev;
        }

        self.hybrid = plan
            .as_ref()
            .map(|p| self.make_hybrid_runtime(p.clone(), scaled0));
        self.deferred_rep = None;

        // Reset still tracker & dirty state. The tracker matches the canvas, so hybrid stills
        // cover the full tablet even when the native stream is the canvas too.
        let (canvas_w, canvas_h) = self.canvas_size();
        let tracker = StillTracker::new(canvas_w, canvas_h, self.client.is_loopback, self.now_secs());
        self.pending_dirty_blocks = Some(tracker.empty_mask());
        self.still_tracker = Some(tracker);
        self.still_in_flight = false;
        self.still_gen = self.still_gen.wrapping_add(1);
        self.still_queue.clear();
        self.still_drain_at = None;
        self.has_sent_video_frame = false;
        self.logged_still_error = false;
        self.force_keyframe = true;
        self.last_full_set_at = Instant::now();

        // Send CONFIG before any FRAME / TILE.
        let cfg = wire::config_payload(&mode, fps, &self.host_name, plan.as_ref());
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

        if let Some(p) = plan.as_ref() {
            slog!(
                "[session] hybrid {}x{}@{}fps native={} rungs={} ({:.1} Mbps, scale {}, lossless={})",
                p.canvas_width,
                p.canvas_height,
                fps,
                p.native.is_some(),
                p.rungs.len(),
                self.settings.bitrate_mbps,
                self.settings.scale,
                self.settings.lossless
            );
        } else if mode.tiled() {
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

    fn make_hybrid_runtime(
        &self,
        plan: HybridPlan,
        scaled0: Option<(mpsc::Sender<EncodeJob>, thread::JoinHandle<()>)>,
    ) -> HybridRuntime {
        let has_native = plan.native.is_some();
        let native_tiles = plan
            .native
            .as_ref()
            .map_or(1, |m| m.tile_count());
        let tile_mp = plan.native.as_ref().map_or(0.0, |m| {
            let tw = m.width_px / m.tiles_x.max(1);
            let th = m.height_px / m.tiles_y.max(1);
            (tw as f64 * th as f64) / 1_000_000.0
        });
        let canvas_mp = (plan.canvas_width as f64 * plan.canvas_height as f64) / 1_000_000.0;
        let untiled_mp = if has_native && native_tiles == 1 {
            canvas_mp
        } else {
            0.0
        };
        let rung_mps: Vec<f64> = plan.rungs.iter().map(|r| r.megapixels()).collect();
        let transport = if self.client.is_loopback {
            Transport::Usb
        } else {
            Transport::Wifi
        };
        let policy = MotionPolicy::new(
            plan.fps,
            transport,
            has_native,
            native_tiles as u32,
            tile_mp,
            untiled_mp,
            rung_mps,
        );
        let scaled = scaled0.map(|(sender, handle)| ScaledEncoder {
            rung: 0,
            sender: Some(sender),
            handle: Some(handle),
        });
        HybridRuntime {
            rungs: plan.rungs.clone(),
            has_native,
            live_rung: 0,
            scaled,
            pending: None,
            available: vec![true; plan.rungs.len()],
            submitted_rung: None,
            needs_prime: true,
            needs_key: true,
            last_key_at: None,
            tile_stale_mask: 0,
            tile_key_at: vec![Instant::now(); native_tiles.max(1)],
            last_rep: if has_native {
                FrameKind::Native
            } else {
                FrameKind::Scaled(0)
            },
            settle_at: None,
            plan,
            policy,
        }
    }

    fn scaled_config(&self, plan: &HybridPlan, rung_index: usize) -> EncoderConfig {
        // Spec §9.3: the full bitrate setting and the untiled high-quality default.
        let rung = plan.rungs[rung_index];
        EncoderConfig {
            width: rung.width_px,
            height: rung.height_px,
            fps: plan.fps,
            bitrate_mbps: self.settings.bitrate_mbps,
            high_quality_bitrate_mbps: (self.settings.bitrate_mbps * 4.0).clamp(60.0, 200.0),
            max_qp: self.settings.max_allowed_frame_qp(),
            force_software: self.force_software_encoder,
        }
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
        self.still_queue.clear();
        self.still_drain_at = None;
        self.has_sent_video_frame = false;

        let _ = self.input_tx.send(InputCmd::ReleaseAll);
        let _ = self.input_tx.send(InputCmd::SetDisplay {
            geom: None,
            video_height: 0,
        });

        if let Some(mut cap) = self.capture.take() {
            cap.stop_and_wait();
        }
        if let Some(mut hy) = self.hybrid.take() {
            if let Some(mut enc) = hy.scaled.take() {
                enc.stop();
            }
            if let Some(mut enc) = hy.pending.take() {
                enc.stop();
            }
        }
        self.deferred_rep = None;
        if let Some(enc) = self.encoders.take() {
            enc.stop_and_wait();
        }
        self.tile_grid = None;
        self.pending_sets.clear();
        self.unacked_sets.clear();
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
            self.gpu_device = None;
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
        if self.hybrid.is_some() {
            if self.maybe_prime_scaled(&frame.surface, frame.pts_micros) {
                self.handle_prime_native_frame(frame);
            } else {
                self.handle_hybrid_frame(frame);
            }
        } else if self.stream_mode.tiled() {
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

    fn class_for_mask(&self, mask: &BlockMask) -> usize {
        let Some(tracker) = self.still_tracker.as_ref() else {
            return 3;
        };
        let total = (tracker.cols * tracker.rows).max(1);
        let mut set = 0usize;
        mask.for_each_set_index(|_| set += 1);
        area_class(set as f64 / total as f64)
    }

    /// Dirty-block fraction of the canvas, as the motion policy wants it.
    fn dirty_area(&self, dirty: &[DirtyRect], unknown: bool) -> f64 {
        let Some(tracker) = self.still_tracker.as_ref() else {
            return 1.0;
        };
        let total = (tracker.cols * tracker.rows).max(1);
        if unknown {
            return 1.0;
        }
        let mask = tracker.mask_for_dirty_rects(dirty, false);
        let mut set = 0usize;
        mask.for_each_set_index(|_| set += 1);
        set as f64 / total as f64
    }

    fn now_us(&self) -> i64 {
        self.origin.elapsed().as_micros() as i64
    }

    /// The native stream's tile mask for one captured frame (1 for an untiled native stream).
    fn tile_mask_for(&self, dirty: &[DirtyRect], unknown: bool) -> u8 {
        match self.tile_grid {
            Some(grid) => {
                if unknown {
                    grid.full_mask()
                } else {
                    grid.mask_for_dirty_rects(dirty)
                }
            }
            None => 1,
        }
    }

    /// Prime the scaled path once per pipeline: rung 0 keyframe before the first native set.
    /// Returns true when this frame primed the scaled decoder.
    fn maybe_prime_scaled(&mut self, surface: &FrameSurface, raw_pts: u64) -> bool {
        let rung = {
            let Some(hy) = self.hybrid.as_mut() else {
                return false;
            };
            if !hy.needs_prime {
                return false;
            }
            hy.needs_prime = false;
            if !hy.has_native || hy.scaled.is_none() || hy.submitted_rung.is_some() {
                return false;
            }
            hy.live_rung
        };
        let pts = self.next_pts(raw_pts);
        if self.dispatch_scaled(surface, pts, rung, true, true, false, None) {
            let now = Instant::now();
            if let Some(hy) = self.hybrid.as_mut() {
                hy.last_key_at = Some(now);
                hy.needs_key = false;
                hy.last_rep = FrameKind::Scaled(rung);
            }
            self.idle_sent = false;
            self.idle_retries = 0;
            self.frame_sequence = self.frame_sequence.wrapping_add(1);
            if let Some(hy) = self.hybrid.as_mut() {
                hy.settle_at = Some((now + SETTLE_DELAY, self.frame_sequence));
            }
            true
        } else {
            false
        }
    }

    /// The frame that primes the scaled path also warms the tile decoders with a forced
    /// keyframe set (spec §6.1-2), so the policy must not divert it to the scaled rep.
    fn handle_prime_native_frame(&mut self, frame: CapturedFrame) {
        let kind = if self.stream_mode.tiled() {
            self.handle_tiled_frame(frame);
            FrameKind::Tiles
        } else {
            self.handle_untiled_frame(frame);
            FrameKind::Native
        };
        // A failed dispatch leaves force_keyframe set for the congestion retry.
        if !self.force_keyframe {
            if let Some(hy) = self.hybrid.as_mut() {
                hy.last_rep = kind;
            }
        }
    }

    fn handle_hybrid_frame(&mut self, frame: CapturedFrame) {
        let now_us = self.now_us();
        let a = self.dirty_area(&frame.dirty, frame.unknown_dirty);
        let mut p = 1u32;
        if self.stream_mode.tiled() {
            p = self.tile_mask_for(&frame.dirty, frame.unknown_dirty).count_ones();
        }
        let (_, backlog_bytes) = self.client.backlog();
        let Some(hy) = self.hybrid.as_mut() else {
            return;
        };
        hy.policy.on_backlog(now_us, backlog_bytes.min(u32::MAX as usize) as u32);
        let decision = hy.policy.decide(now_us, p, a, frame.unknown_dirty);
        let kind = match decision.rep {
            PolicyRep::Native => {
                if self.stream_mode.tiled() {
                    FrameKind::Tiles
                } else {
                    FrameKind::Native
                }
            }
            PolicyRep::Scaled => {
                let want = decision.rung.unwrap_or(0).min(hy.rungs.len().saturating_sub(1));
                let live = hy.live_rung;
                if want != live {
                    self.ensure_scaled_encoder(want);
                }
                let rung = if self.hybrid.as_ref().is_some_and(|h| h.live_rung == want) {
                    want
                } else {
                    self.hybrid
                        .as_ref()
                        .map_or(live, |h| h.live_rung)
                };
                FrameKind::Scaled(rung)
            }
        };
        if let Some(hy) = self.hybrid.as_mut() {
            if kind.label() != hy.last_rep.label() {
                let from = hy.last_rep.label();
                let to = kind.label();
                self.emitter.emit(json!({
                    "t": "switch",
                    "tsUs": now_us,
                    "from": from,
                    "to": to,
                    "reason": decision.reason,
                }));
            }
            hy.last_rep = kind;
        }
        match kind {
            FrameKind::Tiles => self.handle_tiled_frame(frame),
            FrameKind::Native => self.handle_untiled_frame(frame),
            FrameKind::Scaled(rung) => self.handle_scaled_frame(frame, rung),
        }
    }

    fn ensure_scaled_encoder(&mut self, rung: usize) {
        {
            let Some(hy) = self.hybrid.as_ref() else {
                return;
            };
            if hy.scaled.as_ref().map(|s| s.rung) == Some(rung)
                || hy.pending.is_some()
                || !hy.available.get(rung).copied().unwrap_or(false)
            {
                return;
            }
        }
        let Some(plan) = self.hybrid.as_ref().map(|h| h.plan.clone()) else {
            return;
        };
        let cfg = self.scaled_config(&plan, rung);
        match start_scaled_encoder_thread(
            rung,
            cfg,
            Arc::clone(&self.factory),
            #[cfg(windows)]
            self.gpu_device.clone(),
            self.pipeline_gen,
            self.self_tx.clone(),
        ) {
            Ok((sender, handle)) => {
                if let Some(hy) = self.hybrid.as_mut() {
                    hy.pending = Some(ScaledEncoder {
                        rung,
                        sender: Some(sender),
                        handle: Some(handle),
                    });
                }
            }
            Err(e) => {
                slog!("[session] hybrid rung {} encoder unavailable: {}", rung, e);
                self.mark_rung_unavailable(rung);
            }
        }
    }

    fn handle_scaled_encoder_ready(&mut self, rung: usize, ready: Result<(), String>) {
        let Some(hy) = self.hybrid.as_mut() else {
            return;
        };
        if hy.pending.as_ref().map(|s| s.rung) != Some(rung) {
            return;
        }
        match ready {
            Ok(()) => {
                if hy.live_rung == rung {
                    hy.pending = None;
                    return;
                }
                // Only one scaled encoder stays alive: retire the old rung now.
                if let Some(mut old) = hy.scaled.take() {
                    old.stop_async();
                }
                hy.scaled = hy.pending.take();
                hy.live_rung = rung;
            }
            Err(e) => {
                slog!("[session] hybrid rung {} encoder failed: {}", rung, e);
                if let Some(mut failed) = hy.pending.take() {
                    failed.stop_async();
                }
                hy.available[rung..].fill(false);
                let limit = rung.max(1);
                hy.policy.set_rung_limit(limit);
                hy.live_rung = hy.live_rung.min(limit - 1);
            }
        }
    }

    fn mark_rung_unavailable(&mut self, rung: usize) {
        let Some(hy) = self.hybrid.as_mut() else {
            return;
        };
        hy.pending = None;
        hy.available[rung..].fill(false);
        let limit = rung.max(1);
        hy.policy.set_rung_limit(limit);
        hy.live_rung = hy.live_rung.min(limit - 1);
    }

    fn handle_scaled_frame(&mut self, frame: CapturedFrame, rung: usize) {
        self.record_dirty_blocks(&frame.dirty, frame.unknown_dirty);
        let stale = self.tile_mask_for(&frame.dirty, frame.unknown_dirty);
        if let Some(hy) = self.hybrid.as_mut() {
            hy.tile_stale_mask |= stale;
        }
        self.last_surface = Some(frame.surface.clone());
        self.last_pts_micros = Some(frame.pts_micros);
        self.drop_stalled_sets();

        if self.deferred_frame_pending {
            let now_us = self.now_us();
            if let Some(hy) = self.hybrid.as_mut() {
                hy.policy.on_skip(now_us);
            }
        }
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 {
            self.defer_scaled(rung);
            return;
        }
        if self.tablet_behind(FrameKind::Scaled(rung)) {
            self.defer_scaled(rung);
            return;
        }
        if self.scaled_in_flight() >= 2 || self.pending_sets.len() >= 2 {
            self.defer_scaled(rung);
            return;
        }
        if self.force_keyframe && self.hybrid.as_ref().is_some_and(|h| h.has_native) {
            // A native keyframe is owed: keep its retry alive through the scaled motion.
            self.schedule_congestion_retry();
        } else {
            self.congestion_retry_at = None;
        }
        self.deferred_frame_pending = false;

        let pts = self.next_pts(frame.pts_micros);
        self.last_pts_micros = Some(pts);
        let dirty = self.take_pending_dirty_blocks();
        if !self.dispatch_scaled(&frame.surface, pts, rung, false, false, false, dirty) {
            self.defer_scaled(rung);
            return;
        }
        self.idle_sent = false;
        self.idle_retries = 0;
        self.frame_sequence = self.frame_sequence.wrapping_add(1);
        self.schedule_idle_refresh(150);
        if let Some(hy) = self.hybrid.as_mut() {
            hy.settle_at = Some((Instant::now() + SETTLE_DELAY, self.frame_sequence));
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn dispatch_scaled(
        &mut self,
        surface: &FrameSurface,
        pts_micros: u64,
        rung: usize,
        prime: bool,
        force_keyframe: bool,
        high_quality: bool,
        dirty_blocks: Option<BlockMask>,
    ) -> bool {
        let Some(hy) = self.hybrid.as_ref() else {
            return false;
        };
        let Some(enc) = hy.scaled.as_ref() else {
            return false;
        };
        // A rung change is still being created: the live encoder's rung wins until it is ready.
        let rung = if enc.rung == rung { rung } else { enc.rung };
        let Some(rung_spec) = hy.rungs.get(rung).copied() else {
            return false;
        };
        let keyframe = force_keyframe
            || hy.needs_key
            || hy.submitted_rung != Some(rung)
            || hy
                .last_key_at
                .is_none_or(|at| at.elapsed() > Duration::from_secs(10));
        let cls = dirty_blocks
            .as_ref()
            .map_or(3, |m| self.class_for_mask(m));
        self.pending_sets.push_back(PendingSet {
            kind: FrameKind::Scaled(rung),
            pts_micros,
            mask: 0,
            keyframe,
            prime,
            started: Instant::now(),
            captured_at: self.current_captured_at.take(),
            dirty_blocks,
            tiles: BTreeMap::new(),
            frame: None,
            unit: rung,
            cls,
        });
        let job = EncodeJob {
            generation: self.pipeline_gen,
            tile_index: scaled_index(rung),
            surface: surface.clone(),
            stream_width: rung_spec.width_px,
            stream_height: rung_spec.height_px,
            crop: None,
            pts_micros,
            force_keyframe: keyframe,
            high_quality,
        };
        let Some(sender) = enc.sender.as_ref() else {
            self.pending_sets.pop_back();
            return false;
        };
        if sender.send(job).is_err() {
            self.pending_sets.pop_back();
            return false;
        }
        if let Some(hy) = self.hybrid.as_mut() {
            hy.submitted_rung = Some(rung);
            if keyframe {
                hy.needs_key = false;
                hy.last_key_at = Some(Instant::now());
            }
        }
        true
    }

    fn dispatch_native(
        &mut self,
        surface: FrameSurface,
        pts_micros: u64,
        keyframe: bool,
        high_quality: bool,
        dirty_blocks: Option<BlockMask>,
    ) -> bool {
        let Some(encs) = self.encoders.as_ref() else {
            return false;
        };
        let Some(sender) = encs.senders.first() else {
            return false;
        };
        let cls = dirty_blocks
            .as_ref()
            .map_or(3, |m| self.class_for_mask(m));
        self.pending_sets.push_back(PendingSet {
            kind: FrameKind::Native,
            pts_micros,
            mask: 0,
            keyframe,
            prime: false,
            started: Instant::now(),
            captured_at: self.current_captured_at.take(),
            dirty_blocks,
            tiles: BTreeMap::new(),
            frame: None,
            unit: 1,
            cls,
        });
        let job = EncodeJob {
            generation: self.pipeline_gen,
            tile_index: 0,
            surface,
            stream_width: self.stream_mode.width_px,
            stream_height: self.stream_mode.height_px,
            crop: None,
            pts_micros,
            force_keyframe: keyframe,
            high_quality,
        };
        if sender.send(job).is_err() {
            self.pending_sets.pop_back();
            return false;
        }
        true
    }

    fn scaled_in_flight(&self) -> usize {
        self.pending_sets
            .iter()
            .filter(|s| matches!(s.kind, FrameKind::Scaled(_)))
            .count()
    }

    fn native_in_flight(&self) -> usize {
        self.pending_sets
            .iter()
            .filter(|s| matches!(s.kind, FrameKind::Native))
            .count()
    }

    fn defer_scaled(&mut self, rung: usize) {
        self.skipped_frames += 1;
        self.deferred_frame_pending = true;
        self.deferred_rep = Some(FrameKind::Scaled(rung));
        self.schedule_congestion_retry();
    }

    fn handle_untiled_frame(&mut self, frame: CapturedFrame) {
        self.record_dirty_blocks(&frame.dirty, frame.unknown_dirty);
        self.last_surface = Some(frame.surface.clone());
        self.last_pts_micros = Some(frame.pts_micros);
        let stale_mask = self.hybrid.as_ref().map_or(0, |h| h.tile_stale_mask);

        if self.hybrid.is_some() {
            self.drop_stalled_sets();
        }
        if self.deferred_frame_pending {
            let now_us = self.now_us();
            if let Some(hy) = self.hybrid.as_mut() {
                hy.policy.on_skip(now_us);
            }
        }
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        let backlog_bad = backlog_frames > 2 || backlog_bytes > 1_500_000;
        let behind = self.tablet_behind(FrameKind::Native);
        if backlog_bad || self.native_in_flight() >= 2 || behind {
            self.skipped_frames += 1;
            self.deferred_frame_pending = true;
            self.deferred_rep = Some(FrameKind::Native);
            self.schedule_congestion_retry();
            return;
        }
        self.congestion_retry_at = None;
        self.deferred_frame_pending = false;

        let key_mask = self.stale_key_mask(false, stale_mask);
        let force = self.force_keyframe || key_mask != 0;
        let pts = self.next_pts(frame.pts_micros);
        self.last_pts_micros = Some(pts);
        let dirty_for_frame = self.take_pending_dirty_blocks();
        if !self.dispatch_native(frame.surface, pts, force, false, dirty_for_frame) {
            self.force_keyframe = true;
            self.deferred_frame_pending = true;
            self.deferred_rep = Some(FrameKind::Native);
            self.schedule_congestion_retry();
            return;
        }
        self.force_keyframe = false;
        self.idle_sent = false;
        self.idle_retries = 0;
        self.frame_sequence = self.frame_sequence.wrapping_add(1);
        self.schedule_idle_refresh(150);
        if stale_mask != 0 {
            self.clear_stale_tiles(key_mask);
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
        let stale = self.hybrid.as_ref().map_or(0, |h| h.tile_stale_mask);

        self.drop_stalled_sets();
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 {
            self.skipped_frames += 1;
            self.pending_dirty_mask |= dirty_mask;
            self.deferred_frame_pending = true;
            self.deferred_rep = Some(FrameKind::Tiles);
            self.schedule_congestion_retry();
            return;
        }
        let behind = self.tablet_behind(FrameKind::Tiles);
        if self.pending_sets.len() >= 2 || behind {
            if self.deferred_frame_pending {
                let now_us = self.now_us();
                if let Some(hy) = self.hybrid.as_mut() {
                    hy.policy.on_skip(now_us);
                }
            }
            self.skipped_frames += 1;
            self.pending_dirty_mask |= dirty_mask;
            self.deferred_frame_pending = true;
            self.deferred_rep = Some(FrameKind::Tiles);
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
            dirty_mask | self.pending_dirty_mask | stale
        };
        let key_mask = self.stale_key_mask(force, stale);
        let pts = self.next_pts(frame.pts_micros);
        self.last_pts_micros = Some(pts);
        self.idle_sent = false;
        self.idle_retries = 0;
        self.frame_sequence = self.frame_sequence.wrapping_add(1);
        self.schedule_idle_refresh(150);

        let dirty_for_set = self.take_pending_dirty_blocks();
        if !self.dispatch_tiles(
            &frame.surface,
            pts,
            force,
            false,
            mask,
            dirty_for_set,
            key_mask,
        ) {
            self.force_keyframe = true;
            self.pending_dirty_mask |= mask;
            self.deferred_frame_pending = true;
            self.deferred_rep = Some(FrameKind::Tiles);
            self.schedule_congestion_retry();
            return;
        }
        self.force_keyframe = false;
        self.deferred_frame_pending = false;
        self.pending_dirty_mask = 0;
        if force {
            self.last_full_set_at = Instant::now();
        }
        if stale != 0 {
            self.clear_stale_tiles(key_mask | if force { mask } else { 0 });
        }
    }

    /// Tiles that re-enter the native stream after the scaled rep get a keyframe.
    fn stale_key_mask(&self, force: bool, stale: u8) -> u8 {
        if stale == 0 {
            return 0;
        }
        if force {
            return stale;
        }
        let Some(hy) = self.hybrid.as_ref() else {
            return 0;
        };
        let mut bits = 0u8;
        for index in 0..hy.tile_key_at.len().min(8) {
            if stale & (1u8 << index) != 0
                && hy.tile_key_at[index].elapsed() > TILE_KEYFRAME_REFRESH
            {
                bits |= 1u8 << index;
            }
        }
        bits
    }

    fn clear_stale_tiles(&mut self, key_mask: u8) {
        if let Some(hy) = self.hybrid.as_mut() {
            hy.tile_stale_mask = 0;
            let now = Instant::now();
            for index in 0..hy.tile_key_at.len().min(8) {
                if key_mask & (1u8 << index) != 0 {
                    hy.tile_key_at[index] = now;
                }
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn dispatch_tiles(
        &mut self,
        surface: &FrameSurface,
        pts_micros: u64,
        keyframe: bool,
        high_quality: bool,
        mask: u8,
        dirty_blocks: Option<BlockMask>,
        key_mask: u8,
    ) -> bool {
        let (Some(grid), Some(encs)) = (self.tile_grid, self.encoders.as_ref()) else {
            return false;
        };
        if encs.senders.len() != grid.tile_count() || mask == 0 {
            return false;
        }
        let cls = dirty_blocks
            .as_ref()
            .map_or(3, |m| self.class_for_mask(m));
        self.pending_sets.push_back(PendingSet {
            kind: FrameKind::Tiles,
            pts_micros,
            mask,
            keyframe: keyframe || key_mask != 0,
            prime: false,
            started: Instant::now(),
            captured_at: self.current_captured_at.take(),
            dirty_blocks,
            tiles: BTreeMap::new(),
            frame: None,
            unit: mask.count_ones() as usize,
            cls,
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
                force_keyframe: keyframe || (key_mask & (1u8 << index)) != 0,
                high_quality,
            };
            if encs.senders[index].send(job).is_err() {
                self.pending_sets.pop_back();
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
        let Some(pos) = self.pending_sets.iter().position(|s| {
            s.pts_micros == pts_micros && s.kind == FrameKind::Tiles
        }) else {
            return;
        };
        let set = &mut self.pending_sets[pos];
        if (set.mask & (1u8 << tile_index)) == 0 || set.tiles.contains_key(&tile_index) {
            return;
        }
        set.tiles.insert(tile_index, (annex_b, keyframe));
        self.flush_ready_sets();
    }

    fn handle_frame_encoded(&mut self, annex_b: Vec<u8>, keyframe: bool, pts_micros: u64) {
        if self.stopped {
            return;
        }
        let Some(pos) = self.pending_sets.iter().position(|s| {
            s.pts_micros == pts_micros && s.kind == FrameKind::Native
        }) else {
            return;
        };
        self.pending_sets[pos].frame = Some((annex_b, keyframe));
        self.flush_ready_sets();
    }

    fn handle_scaled_output(
        &mut self,
        rung: usize,
        annex_b: Vec<u8>,
        keyframe: bool,
        pts_micros: u64,
    ) {
        if self.stopped {
            return;
        }
        let Some(pos) = self.pending_sets.iter().position(|s| {
            s.pts_micros == pts_micros && s.kind == FrameKind::Scaled(rung)
        }) else {
            return;
        };
        self.pending_sets[pos].frame = Some((annex_b, keyframe));
        self.flush_ready_sets();
    }

    fn flush_ready_sets(&mut self) {
        while self.pending_sets.front().map(|s| s.complete()).unwrap_or(false) {
            if let Some(set) = self.pending_sets.pop_front() {
                self.flush_entry(set);
            }
        }
    }

    fn dirty_bytes_for(&mut self, pts_micros: u64, mask: Option<&BlockMask>) -> Option<Vec<u8>> {
        if !self.hello.supports_png_stills {
            return None;
        }
        let mask = mask?;
        let tracker = self.still_tracker.as_mut()?;
        let rects = tracker.consume_dirty_for_send(mask)?;
        Some(dirty_payload(pts_micros, &rects))
    }

    fn record_sent(
        &mut self,
        entry: &PendingSet,
        frame_bytes: usize,
        extra: usize,
        encode_us: f64,
        track_ack: bool,
    ) {
        let now = Instant::now();
        let keyframe = entry.tiles.values().any(|(_, key)| *key)
            || entry.frame.as_ref().is_some_and(|(_, key)| *key);
        let last_slot = match entry.kind {
            FrameKind::Scaled(_) => &mut self.last_scaled_sent,
            FrameKind::Native | FrameKind::Tiles => &mut self.last_native_sent,
        };
        let after_pause = last_slot.map_or(true, |last| {
            now.saturating_duration_since(last).as_micros() as i64 >= crate::policy::REST_GAP
        });
        *last_slot = Some(now);
        if track_ack {
            self.unacked_sets.push_back(UnackedFrame {
                pts_micros: entry.pts_micros,
                sent_at: now,
                kind: entry.kind,
                unit: entry.unit,
                cls: entry.cls,
                bytes: frame_bytes,
                clean: !keyframe && !after_pause,
            });
        }
        self.has_sent_video_frame = true;
        self.frames_sent += 1;
        self.bytes_sent += frame_bytes + extra;
        let encode_ms = encode_us / 1000.0;
        crate::perf::record_ms("set.encode", encode_ms);
        if keyframe {
            crate::perf::record_ms("set.key", encode_ms);
        }
        if let Some(at) = entry.captured_at {
            crate::perf::since("set.e2e", at);
        }
        self.encode_ms_total += encode_ms;
        self.encode_count += 1;
    }

    fn flush_entry(&mut self, entry: PendingSet) {
        let encode_us = entry.started.elapsed().as_secs_f64() * 1_000_000.0;
        match entry.kind {
            FrameKind::Tiles => {
                let mut payloads = Vec::with_capacity(entry.expected());
                let mut bytes = 0usize;
                for index in 0..8usize {
                    if (entry.mask & (1u8 << index)) == 0 {
                        continue;
                    }
                    if let Some((data, keyframe)) = entry.tiles.get(&index) {
                        bytes += data.len();
                        payloads.push(wire::encode_tile_payload(
                            entry.pts_micros,
                            *keyframe,
                            index as u8,
                            entry.mask,
                            data,
                        ));
                    }
                }
                if payloads.is_empty() {
                    return;
                }
                let dirty_bytes = self.dirty_bytes_for(entry.pts_micros, entry.dirty_blocks.as_ref());
                let extra = dirty_bytes.as_ref().map(|d| d.len()).unwrap_or(0);
                self.client.send_tiles(payloads, dirty_bytes);
                self.record_sent(&entry, bytes, extra, encode_us, true);
                if let Some(hy) = self.hybrid.as_mut() {
                    hy.policy
                        .on_encoded(PolicyRep::Native, entry.unit, encode_us, bytes as u32);
                }
            }
            FrameKind::Native => {
                let Some((annex_b, keyframe)) = entry.frame.as_ref() else {
                    return;
                };
                let bytes = annex_b.len();
                let payload = wire::encode_video_frame_payload(entry.pts_micros, *keyframe, annex_b);
                let dirty_bytes = self.dirty_bytes_for(entry.pts_micros, entry.dirty_blocks.as_ref());
                let extra = dirty_bytes.as_ref().map(|d| d.len()).unwrap_or(0);
                self.client.send_frame(payload, dirty_bytes);
                self.record_sent(&entry, bytes, extra, encode_us, true);
                if let Some(hy) = self.hybrid.as_mut() {
                    hy.policy
                        .on_encoded(PolicyRep::Native, entry.unit, encode_us, bytes as u32);
                }
            }
            FrameKind::Scaled(rung) => {
                let Some((annex_b, keyframe)) = entry.frame.as_ref() else {
                    return;
                };
                let bytes = annex_b.len();
                let Some(rung_spec) = self.hybrid.as_ref().and_then(|h| h.rungs.get(rung).copied())
                else {
                    return;
                };
                let payload = wire::encode_scaled_frame_payload(
                    entry.pts_micros,
                    *keyframe,
                    entry.prime,
                    rung as u8,
                    rung_spec.width_px as u16,
                    rung_spec.height_px as u16,
                    annex_b,
                );
                let dirty_bytes = self.dirty_bytes_for(entry.pts_micros, entry.dirty_blocks.as_ref());
                let extra = dirty_bytes.as_ref().map(|d| d.len()).unwrap_or(0);
                self.client
                    .send_video_frame(msg::SCALED_FRAME, payload, dirty_bytes);
                self.record_sent(&entry, bytes, extra, encode_us, !entry.prime);
                if let Some(hy) = self.hybrid.as_mut() {
                    hy.policy
                        .on_encoded(PolicyRep::Scaled, rung, encode_us, bytes as u32);
                    if *keyframe {
                        hy.last_key_at = Some(Instant::now());
                    }
                }
            }
        }
    }

    fn handle_tile_drop(&mut self, tile_index: usize, pts_micros: u64) {
        if self.stopped {
            return;
        }
        if let Some(pos) = self.pending_sets.iter().position(|s| {
            s.pts_micros == pts_micros && s.kind == FrameKind::Tiles
        }) {
            self.discard_sets_from(pos, &format!("tile {} dropped by encoder", tile_index));
        }
    }

    fn handle_untiled_drop(&mut self, pts_micros: u64) {
        if self.stopped {
            return;
        }
        if let Some(pos) = self.pending_sets.iter().position(|s| {
            s.pts_micros == pts_micros && s.kind == FrameKind::Native
        }) {
            self.discard_sets_from(pos, "frame dropped by encoder");
        }
    }

    fn handle_scaled_drop(&mut self, rung: usize, pts_micros: u64) {
        if self.stopped {
            return;
        }
        if let Some(pos) = self
            .pending_sets
            .iter()
            .position(|s| s.pts_micros == pts_micros && s.kind == FrameKind::Scaled(rung))
        {
            self.discard_sets_from(pos, "scaled frame dropped by encoder");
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
        let mut native = false;
        let mut scaled = false;
        for set in self.pending_sets.drain(start_idx..end_idx) {
            match set.kind {
                FrameKind::Scaled(_) => scaled = true,
                _ => native = true,
            }
            if let Some(dropped) = set.dirty_blocks {
                if let Some(pending) = self.pending_dirty_blocks.as_mut() {
                    pending.form_union(&dropped);
                }
            }
        }
        if native {
            self.force_keyframe = true;
        }
        if scaled {
            if let Some(hy) = self.hybrid.as_mut() {
                hy.needs_key = true;
            }
        }
        slog!("[session] dropped pending set(s) ({})", reason);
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

    fn send_immediate_keyframe_if_possible(&mut self) {
        let (Some(surface), Some(last_pts)) = (self.last_surface.clone(), self.last_pts_micros) else {
            return;
        };
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 {
            self.schedule_congestion_retry();
            return;
        }
        if let Some(rung) = self.immediate_scaled_target() {
            self.send_scaled_keyframe(rung);
            return;
        }
        if self.stream_mode.tiled() {
            self.drop_stalled_sets();
            let Some(grid) = self.tile_grid else {
                return;
            };
            if self.pending_sets.len() >= 2 || self.tablet_behind(FrameKind::Tiles) {
                self.schedule_congestion_retry();
                return;
            }
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            let dirty_for_set = self.take_pending_dirty_blocks();
            let stale = self.hybrid.as_ref().map_or(0, |h| h.tile_stale_mask);
            let key_mask = self.stale_key_mask(true, stale);
            if !self.dispatch_tiles(
                &surface,
                pts,
                true,
                false,
                grid.full_mask(),
                dirty_for_set,
                key_mask,
            ) {
                self.schedule_congestion_retry();
                return;
            }
            self.force_keyframe = false;
            self.deferred_frame_pending = false;
            self.deferred_rep = None;
            self.pending_dirty_mask = 0;
            self.last_full_set_at = Instant::now();
            self.congestion_retry_at = None;
            if stale != 0 {
                self.clear_stale_tiles(grid.full_mask());
            }
        } else {
            if self.native_in_flight() >= 2 || self.tablet_behind(FrameKind::Native) {
                self.schedule_congestion_retry();
                return;
            }
            let stale = self
                .hybrid
                .as_ref()
                .is_some_and(|h| h.tile_stale_mask != 0);
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            let dirty_for_frame = self.take_pending_dirty_blocks();
            if !self.dispatch_native(surface, pts, true, false, dirty_for_frame) {
                self.schedule_congestion_retry();
                return;
            }
            self.force_keyframe = false;
            self.deferred_frame_pending = false;
            self.deferred_rep = None;
            self.congestion_retry_at = None;
            if stale {
                self.clear_stale_tiles(1);
            }
        }
    }

    /// Sends the last captured frame as a scaled IDR at `rung`, or schedules a retry.
    fn send_scaled_keyframe(&mut self, rung: usize) {
        let (Some(surface), Some(last_pts)) = (self.last_surface.clone(), self.last_pts_micros) else {
            return;
        };
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 {
            self.schedule_congestion_retry();
            return;
        }
        self.drop_stalled_sets();
        if self.scaled_in_flight() >= 2
            || self.pending_sets.len() >= 2
            || self.tablet_behind(FrameKind::Scaled(rung))
        {
            self.schedule_congestion_retry();
            return;
        }
        let pts = self.next_pts(last_pts);
        self.last_pts_micros = Some(pts);
        let dirty = self.take_pending_dirty_blocks();
        if !self.dispatch_scaled(&surface, pts, rung, false, true, false, dirty) {
            self.schedule_congestion_retry();
            return;
        }
        let has_native = self.hybrid.as_ref().is_some_and(|h| h.has_native);
        if !has_native {
            // Scaled-only: the scaled stream is the picture, so this pays the whole debt.
            self.force_keyframe = false;
            self.congestion_retry_at = None;
        }
        self.deferred_frame_pending = false;
        self.deferred_rep = None;
        self.idle_sent = false;
        self.idle_retries = 0;
        self.frame_sequence = self.frame_sequence.wrapping_add(1);
        self.schedule_idle_refresh(150);
        if let Some(hy) = self.hybrid.as_mut() {
            hy.settle_at = Some((Instant::now() + SETTLE_DELAY, self.frame_sequence));
        }
    }

    /// The scaled rung an immediate keyframe must use, or `None` to keep the native path.
    /// An owed native keyframe is satisfied only by an N keyframe, and an owed scaled one
    /// only by a scaled IDR (spec §9.1), so the deferred rep alone does not decide it.
    fn immediate_scaled_target(&self) -> Option<usize> {
        let hy = self.hybrid.as_ref()?;
        if hy.has_native {
            return None;
        }
        match self.deferred_rep {
            Some(FrameKind::Scaled(rung)) => Some(rung),
            Some(_) => None,
            None => match hy.last_rep {
                FrameKind::Scaled(rung) => Some(rung),
                _ => None,
            },
        }
    }

    /// The scaled rung a deferred or keyframe retry must use, if the scaled rep is current.
    fn scaled_rep_target(&self) -> Option<usize> {
        match self.deferred_rep {
            Some(FrameKind::Scaled(rung)) => Some(rung),
            Some(_) => None,
            None => self.hybrid.as_ref().and_then(|h| match h.last_rep {
                FrameKind::Scaled(rung) => Some(rung),
                _ => None,
            }),
        }
    }

    /// Presentation pacing (docs/protocol.md "Pacing on presentation"): once the tablet acks,
    /// keep at most `MAX_UNACKED_SETS` tiled sets between the socket and its screen. Past that,
    /// captures wait and the newest one goes when an ACK frees a slot. At 60 fps the tablet
    /// decodes a 4-tile set with almost no slack, so a Wi-Fi burst otherwise leaves a decoder
    /// backlog that never drains. Keyframe requests are not gated.
    fn tablet_behind(&mut self, kind: FrameKind) -> bool {
        if !self.acks_seen {
            return false;
        }
        let now = Instant::now();
        while let Some(front) = self.unacked_sets.front() {
            if now.duration_since(front.sent_at) > UNACKED_TIMEOUT {
                self.unacked_sets.pop_front();
            } else {
                break;
            }
        }
        let limit = if matches!(kind, FrameKind::Tiles) {
            MAX_UNACKED_SETS
        } else {
            MAX_UNACKED_FRAMES
        };
        self.unacked_sets.len() >= limit
    }

    fn record_ack(&mut self, ack: PresentedAck) {
        self.acks_seen = true;
        let sent = self
            .unacked_sets
            .iter()
            .find(|e| e.pts_micros == ack.pts_micros)
            .map(|e| (e.sent_at, e.kind, e.unit, e.cls, e.bytes, e.clean));
        if let (Some((sent_at, kind, unit, cls, bytes, clean)), Some(stats)) = (sent, ack.stats) {
            let turnaround_us = Instant::now().saturating_duration_since(sent_at).as_micros() as i64;
            let now_us = self.now_us();
            if let Some(hy) = self.hybrid.as_mut() {
                hy.policy.on_ack(
                    now_us,
                    kind.policy_rep(),
                    unit,
                    cls,
                    i64::from(stats.tablet_us),
                    turnaround_us,
                    bytes.min(u32::MAX as usize) as u32,
                    clean,
                    Some(i64::from(stats.decode_us)),
                );
            }
        }
        self.unacked_sets.retain(|e| e.pts_micros > ack.pts_micros);
        let retry_kind = self.deferred_rep.unwrap_or(if self.stream_mode.tiled() {
            FrameKind::Tiles
        } else {
            FrameKind::Native
        });
        if self.deferred_frame_pending
            && !self.force_keyframe
            && self.congestion_retry_at.is_some()
            && !self.tablet_behind(retry_kind)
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
        if let Some(rung) = self.scaled_rep_target() {
            self.drop_stalled_sets();
            if self.scaled_in_flight() >= 2
                || self.pending_sets.len() >= 2
                || self.tablet_behind(FrameKind::Scaled(rung))
            {
                self.schedule_congestion_retry();
                return;
            }
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            let dirty = self.take_pending_dirty_blocks();
            if !self.dispatch_scaled(&surface, pts, rung, false, false, false, dirty) {
                self.schedule_congestion_retry();
                return;
            }
            self.deferred_frame_pending = false;
            self.deferred_rep = None;
            self.idle_sent = false;
            self.idle_retries = 0;
            self.frame_sequence = self.frame_sequence.wrapping_add(1);
            self.schedule_idle_refresh(150);
            if let Some(hy) = self.hybrid.as_mut() {
                hy.settle_at = Some((Instant::now() + SETTLE_DELAY, self.frame_sequence));
            }
        } else if self.stream_mode.tiled() {
            self.drop_stalled_sets();
            let Some(grid) = self.tile_grid else {
                return;
            };
            if self.pending_sets.len() >= 2 || self.tablet_behind(FrameKind::Tiles) {
                self.schedule_congestion_retry();
                return;
            }
            let stale = self.hybrid.as_ref().map_or(0, |h| h.tile_stale_mask);
            let mask = if self.pending_dirty_mask == 0 {
                grid.full_mask()
            } else {
                self.pending_dirty_mask
            } | stale;
            let key_mask = self.stale_key_mask(false, stale);
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            let dirty_for_set = self.take_pending_dirty_blocks();
            if !self.dispatch_tiles(
                &surface,
                pts,
                false,
                false,
                mask,
                dirty_for_set,
                key_mask,
            ) {
                self.schedule_congestion_retry();
                return;
            }
            self.deferred_frame_pending = false;
            self.deferred_rep = None;
            self.pending_dirty_mask = 0;
            self.idle_sent = false;
            self.idle_retries = 0;
            self.frame_sequence = self.frame_sequence.wrapping_add(1);
            self.schedule_idle_refresh(150);
            if stale != 0 {
                self.clear_stale_tiles(key_mask);
            }
        } else {
            if self.native_in_flight() >= 2 || self.tablet_behind(FrameKind::Native) {
                self.schedule_congestion_retry();
                return;
            }
            let stale_mask = self.hybrid.as_ref().map_or(0, |h| h.tile_stale_mask);
            let key_mask = self.stale_key_mask(false, stale_mask);
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            let dirty_for_frame = self.take_pending_dirty_blocks();
            if !self.dispatch_native(surface, pts, key_mask != 0, false, dirty_for_frame) {
                self.schedule_congestion_retry();
                return;
            }
            self.deferred_frame_pending = false;
            self.deferred_rep = None;
            self.idle_sent = false;
            self.idle_retries = 0;
            self.frame_sequence = self.frame_sequence.wrapping_add(1);
            self.schedule_idle_refresh(150);
            if stale_mask != 0 {
                self.clear_stale_tiles(key_mask);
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
        let scaled_only = self.hybrid.as_ref().is_some_and(|h| !h.has_native);
        if scaled_only {
            // No native stream exists: a high-quality IDR on the scaled rep settles stills.
            let Some(rung) = self.scaled_rep_target() else {
                return;
            };
            self.drop_stalled_sets();
            if self.scaled_in_flight() >= 2 || self.pending_sets.len() >= 2 {
                self.retry_idle_refresh();
                return;
            }
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            if !self.dispatch_scaled(&surface, pts, rung, false, true, true, None) {
                self.retry_idle_refresh();
                return;
            }
            self.idle_sent = true;
            self.force_keyframe = false;
            self.deferred_frame_pending = false;
            self.deferred_rep = None;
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
            if !self.dispatch_tiles(&surface, pts, true, true, grid.full_mask(), None, 0) {
                self.retry_idle_refresh();
                return;
            }
            self.idle_sent = true;
            self.force_keyframe = false;
            self.deferred_frame_pending = false;
            self.deferred_rep = None;
            self.pending_dirty_mask = 0;
            self.last_full_set_at = Instant::now();
            self.clear_stale_tiles(grid.full_mask());
        } else {
            if self.native_in_flight() >= 2 {
                self.retry_idle_refresh();
                return;
            }
            let pts = self.next_pts(last_pts);
            self.last_pts_micros = Some(pts);
            if !self.dispatch_native(surface, pts, true, true, None) {
                self.retry_idle_refresh();
                return;
            }
            self.idle_sent = true;
            self.force_keyframe = false;
            self.deferred_frame_pending = false;
            self.deferred_rep = None;
            self.clear_stale_tiles(1);
        }
    }

    /// After the scaled rep settles, refresh the native tiles it made stale so stills are current.
    fn send_settle_set(&mut self) {
        if self.stopped || !self.client.is_loopback {
            return;
        }
        let (Some(surface), Some(last_pts)) = (self.last_surface.clone(), self.last_pts_micros) else {
            return;
        };
        let Some(hy) = self.hybrid.as_ref() else {
            return;
        };
        // An owed native keyframe is paid by the congestion retry's full keyframe set instead.
        if !hy.has_native
            || self.force_keyframe
            || hy.tile_stale_mask == 0
            || !matches!(hy.last_rep, FrameKind::Scaled(_))
        {
            return;
        }
        let stale = hy.tile_stale_mask;
        let (backlog_frames, backlog_bytes) = self.client.backlog();
        if backlog_frames > 2 || backlog_bytes > 1_500_000 || self.pending_sets.len() >= 2 {
            return;
        }
        let pts = self.next_pts(last_pts);
        self.last_pts_micros = Some(pts);
        let key_mask = self.stale_key_mask(false, stale);
        let sent = if self.stream_mode.tiled() {
            self.dispatch_tiles(&surface, pts, false, false, stale, None, key_mask)
        } else {
            self.dispatch_native(surface, pts, key_mask != 0, false, None)
        };
        if sent {
            self.clear_stale_tiles(key_mask);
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
        self.still_queue.clear();
        self.still_drain_at = None;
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
        let hybrid = self.hybrid.is_some();
        if self.stopped
            || !self.hello.supports_png_stills
            || !self.settings.lossless
            || self.still_in_flight
            || !self.has_sent_video_frame
            || (!hybrid && self.deferred_frame_pending)
            || (hybrid && !self.still_queue.is_empty())
        {
            return;
        }
        let (canvas_w, canvas_h) = self.canvas_size();
        if let Some(geom) = self.active_geom.as_ref() {
            if geom.pixel_width < canvas_w || geom.pixel_height < canvas_h {
                return;
            }
        }
        if self.has_pending_latest_frame() {
            self.drain_latest_frame();
            if self.stopped {
                return;
            }
            if !hybrid && (self.deferred_frame_pending || self.has_pending_latest_frame()) {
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
        let quiet = if hybrid {
            HYBRID_STILL_QUIET_SECONDS
        } else {
            CLASSIC_STILL_QUIET_SECONDS
        };
        let max_rows = if hybrid && !self.client.is_loopback {
            STILL_MAX_BLOCK_ROWS_WIFI
        } else {
            STILL_MAX_BLOCK_ROWS_USB
        };
        let focus = if hybrid { Some(self.still_focus()) } else { None };
        let Some(tracker) = self.still_tracker.as_mut() else {
            return;
        };
        if !tracker.has_budget(now) {
            return;
        }
        let Some((mut rects, snapshot_epoch)) = tracker.ready_rects(now, quiet, max_rows) else {
            return;
        };
        if let Some(focus) = focus {
            sort_rects_by_focus(&mut rects, focus);
        }
        let Some(cap) = self.capture.as_ref() else {
            return;
        };

        let host_now = self.origin.elapsed().as_micros() as u64;
        let still_pts = host_now.max(self.last_submitted_pts_micros + 1);
        let generation = self.pipeline_gen;
        let still_gen = self.still_gen;
        let stream_w = canvas_w;
        let stream_h = canvas_h;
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
                    let res = crate::win::capture::read_frame_bgra_region(
                        &frame, stream_w, stream_h, &rects,
                    );
                    drop(frame);
                    crate::perf::since("still.read", start);
                    let cmd = match res {
                        Ok((img, ox, oy)) => {
                            let png_start = Instant::now();
                            let encoded = encode_pngs_from_bgra_offset(
                                &img.data, img.stride, img.width, img.height, ox, oy, &rects,
                            );
                            crate::perf::since("still.png", png_start);
                            SessionCmd::StillEncoded {
                                generation,
                                still_gen,
                                pts_micros: still_pts,
                                snapshot_epoch,
                                encoded,
                            }
                        }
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
        if self.hybrid.is_some() {
            for (rect, png) in encoded {
                self.still_queue.push_back(QueuedStill {
                    rect,
                    png,
                    pts_micros,
                    snapshot_epoch,
                });
            }
            self.schedule_still_drain();
            return;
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

    fn schedule_still_drain(&mut self) {
        if !self.still_queue.is_empty() && self.still_drain_at.is_none() {
            self.still_drain_at = Some(Instant::now() + STILL_DRAIN_INTERVAL);
        }
    }

    /// Sends queued hybrid stills while the link has room (spec §7.3); runs every 4 ms.
    fn drain_still_queue(&mut self) {
        if self.hybrid.is_none() || self.still_tracker.is_none() {
            self.still_queue.clear();
            self.still_drain_at = None;
            return;
        }
        let inflight_limit = if self.client.is_loopback {
            STILL_INFLIGHT_USB_BYTES
        } else {
            STILL_INFLIGHT_WIFI_BYTES
        };
        while let Some(front) = self.still_queue.front() {
            let rect = front.rect;
            let pts_micros = front.pts_micros;
            let snapshot_epoch = front.snapshot_epoch;
            let stale = self
                .still_tracker
                .as_ref()
                .is_some_and(|tracker| !tracker.can_send_rect(&rect, snapshot_epoch));
            if stale {
                self.still_queue.pop_front();
                continue;
            }
            let payload = still_payload(pts_micros, &rect, &front.png);
            let wire_bytes = payload.len() + 5;
            let (backlog_frames, backlog_bytes) = self.client.backlog();
            // A rect larger than the limit still goes out on an idle wire (spec §7.3).
            if backlog_frames > 1 || (backlog_bytes > 0 && backlog_bytes + wire_bytes > inflight_limit)
            {
                break;
            }
            let now = self.now_secs();
            let Some(tracker) = self.still_tracker.as_mut() else {
                break;
            };
            if !tracker.consume_budget(wire_bytes, now) {
                break;
            }
            self.bytes_sent += payload.len();
            self.client.send(msg::STILL, payload);
            if pts_micros > self.last_submitted_pts_micros {
                self.last_submitted_pts_micros = pts_micros;
            }
            tracker.mark_settled(&rect);
            self.still_queue.pop_front();
        }
        self.still_drain_at = if self.still_queue.is_empty() {
            None
        } else {
            Some(Instant::now() + STILL_DRAIN_INTERVAL)
        };
    }

    fn tick_1s(&mut self) {
        if self.stopped {
            return;
        }
        self.poll_display_changes();
        if self.stream_mode.tiled() || self.hybrid.is_some() {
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
        let mut stats = json!({
            "event": "stats",
            "fps": round1(self.frames_sent as f64),
            "mbps": round1(mbps),
            "encodeMs": round1(encode_ms),
            "rttMs": round1(self.client.latest_rtt_ms()),
            "skipped": self.skipped_frames,
        });
        if let Some(hy) = self.hybrid.as_ref() {
            stats["rep"] = json!(hy.last_rep.label());
        }
        self.emitter.emit(stats);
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

/// What an encoder thread's outputs represent.
#[derive(Clone, Copy, Debug)]
enum EncoderRole {
    Tiles,
    Native,
    Scaled(usize),
}

/// Thread index of a scaled rung's encoder (native tiles stay below 100).
fn scaled_index(rung: usize) -> usize {
    100 + rung
}

fn spawn_encoder_thread(
    index: usize,
    role: EncoderRole,
    config: EncoderConfig,
    factory: Arc<dyn PlatformFactory>,
    #[cfg(windows)] d3d_device: Option<windows::Win32::Graphics::Direct3D11::ID3D11Device>,
    worker_tx: mpsc::Sender<SessionCmd>,
) -> Result<(mpsc::Sender<EncodeJob>, thread::JoinHandle<()>), String> {
    let (job_tx, job_rx) = mpsc::channel::<EncodeJob>();
    let (ready_tx, ready_rx) = mpsc::channel::<Result<(), String>>();

    let handle = thread::Builder::new()
        .name(format!("encoder-{}", index))
        .spawn(move || {
            run_encoder_thread(
                index,
                role,
                config,
                factory,
                #[cfg(windows)]
                d3d_device,
                worker_tx,
                job_rx,
                Some(ready_tx),
                0,
            );
        })
        .map_err(|e| format!("could not spawn encoder thread {}: {}", index, e))?;

    match ready_rx.recv() {
        Ok(Ok(())) => Ok((job_tx, handle)),
        Ok(Err(e)) => {
            let _ = handle.join();
            Err(e)
        }
        Err(_) => {
            let _ = handle.join();
            Err(format!("encoder thread {} exited during init", index))
        }
    }
}

/// Starts a rung's encoder without blocking; readiness arrives as `SessionCmd::ScaledEncoderReady`.
fn start_scaled_encoder_thread(
    rung: usize,
    config: EncoderConfig,
    factory: Arc<dyn PlatformFactory>,
    #[cfg(windows)] d3d_device: Option<windows::Win32::Graphics::Direct3D11::ID3D11Device>,
    generation: u64,
    worker_tx: mpsc::Sender<SessionCmd>,
) -> Result<(mpsc::Sender<EncodeJob>, thread::JoinHandle<()>), String> {
    let index = scaled_index(rung);
    let (job_tx, job_rx) = mpsc::channel::<EncodeJob>();
    let handle = thread::Builder::new()
        .name(format!("encoder-{}", index))
        .spawn(move || {
            run_encoder_thread(
                index,
                EncoderRole::Scaled(rung),
                config,
                factory,
                #[cfg(windows)]
                d3d_device,
                worker_tx,
                job_rx,
                None,
                generation,
            );
        })
        .map_err(|e| format!("could not spawn encoder thread {}: {}", index, e))?;
    Ok((job_tx, handle))
}

#[allow(clippy::too_many_arguments)]
fn run_encoder_thread(
    index: usize,
    role: EncoderRole,
    config: EncoderConfig,
    factory: Arc<dyn PlatformFactory>,
    #[cfg(windows)] d3d_device: Option<windows::Win32::Graphics::Direct3D11::ID3D11Device>,
    worker_tx: mpsc::Sender<SessionCmd>,
    job_rx: mpsc::Receiver<EncodeJob>,
    ready_tx: Option<mpsc::Sender<Result<(), String>>>,
    generation: u64,
) {
    crate::perf::set_thread_tile(index);
    #[cfg(windows)]
    let encoder_res = factory.create_encoder(config, d3d_device);
    #[cfg(not(windows))]
    let encoder_res = factory.create_encoder(config);

    let mut encoder = match encoder_res {
        Ok(enc) => {
            match ready_tx {
                Some(tx) => {
                    let _ = tx.send(Ok(()));
                }
                None => {
                    if let EncoderRole::Scaled(rung) = role {
                        let _ = worker_tx.send(SessionCmd::ScaledEncoderReady {
                            generation,
                            rung,
                            ready: Ok(()),
                        });
                    }
                }
            }
            enc
        }
        Err(e) => {
            match ready_tx {
                Some(tx) => {
                    let _ = tx.send(Err(e));
                }
                None => {
                    if let EncoderRole::Scaled(rung) = role {
                        let _ = worker_tx.send(SessionCmd::ScaledEncoderReady {
                            generation,
                            rung,
                            ready: Err(e),
                        });
                    }
                }
            }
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
                let cmd = match role {
                    EncoderRole::Tiles => SessionCmd::TileEncoded {
                        generation: job.generation,
                        tile_index: job.tile_index,
                        pts_micros: job.pts_micros,
                        keyframe: sample.keyframe,
                        annex_b: sample.annex_b,
                    },
                    EncoderRole::Native => SessionCmd::FrameEncoded {
                        generation: job.generation,
                        pts_micros: job.pts_micros,
                        keyframe: sample.keyframe,
                        annex_b: sample.annex_b,
                    },
                    EncoderRole::Scaled(rung) => SessionCmd::ScaledEncoded {
                        generation: job.generation,
                        rung,
                        pts_micros: job.pts_micros,
                        keyframe: sample.keyframe,
                        annex_b: sample.annex_b,
                    },
                };
                let _ = worker_tx.send(cmd);
            }
            dropped => {
                if let Err(e) = &dropped {
                    slog!("[encoder {}] encode error: {}", index, e);
                }
                let cmd = match role {
                    EncoderRole::Tiles => SessionCmd::TileDropped {
                        generation: job.generation,
                        tile_index: job.tile_index,
                        pts_micros: job.pts_micros,
                    },
                    EncoderRole::Native => SessionCmd::FrameDropped {
                        generation: job.generation,
                        pts_micros: job.pts_micros,
                    },
                    EncoderRole::Scaled(rung) => SessionCmd::ScaledDropped {
                        generation: job.generation,
                        rung,
                        pts_micros: job.pts_micros,
                    },
                };
                let _ = worker_tx.send(cmd);
            }
        }
    }
}

/// Frame pacing burst size (frames), see `SessionWorker::pace_admit`.
const PACE_BURST: f64 = 2.0;

fn round1(value: f64) -> f64 {
    (value * 10.0).round() / 10.0
}
