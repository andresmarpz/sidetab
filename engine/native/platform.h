// Every OS service the engine needs. macOS implements it in native/mac, Windows in native/win.
//
// Rules for both sides:
// - No decisions here: a function does one OS job and reports what happened.
// - Handles are opaque; 0 means failure. The caller releases what it gets, events included.
// - Text and bytes travel as pointer plus length, UTF-8, without a terminator.
// - Functions that fill a buffer return the full length; more than `cap` means "too small".
// - "ok" results are 1 on success and 0 on failure. Failures log their OS error with st_log.
// - Every function may be called from any thread. Callbacks never block on the caller's loop.
#pragma once
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef uint64_t StHandle;

// ---- Loops -------------------------------------------------------------------------------

// Starts a detached OS thread running fn(arg), a C-callable Blood callback. 1 on success.
int32_t st_thread_start(StHandle fn, StHandle arg);

enum {
    ST_EVENT_WAKE = 1,             // st_queue_wake was called: look at the mailbox
    ST_EVENT_FRAME = 2,            // handle: frame; a: display time us or 0; b: capture pts us; c: arrival us
    ST_EVENT_CAPTURE_FAILED = 3,   // handle: bytes, the reason
    ST_EVENT_STILL = 4,            // source: request id; handle: BGRA frame, or 0 when it failed
    ST_EVENT_SAMPLE = 5,           // source: encoder id; handle: Annex B bytes; a: pts us; b: 1 for a keyframe; c: scale us
    ST_EVENT_SAMPLE_DROPPED = 6,   // source: encoder id; a: pts us
    ST_EVENT_ENCODER_FAILED = 7,   // source: encoder id; handle: bytes, the reason
    ST_EVENT_DISPLAY_CHANGED = 8,  // the virtual display has a new mode
    ST_EVENT_QUIT = 9,             // SIGTERM, SIGINT, Ctrl+C, logoff
    ST_EVENT_FRONT_APP = 10,       // handle: bytes, "name\nbundle id"
    ST_EVENT_SCALE_FAILED = 11,    // source: encoder id; a: pts us
};

typedef struct StEvent {
    uint32_t kind;
    uint32_t source;
    StHandle handle;
    uint64_t a;
    uint64_t b;
    uint64_t c;
} StEvent;

StHandle st_queue_new(void);
void st_queue_free(StHandle queue);  // releases the handles of events nobody read
void st_queue_post(StHandle queue, const StEvent *event);
void st_queue_wake(StHandle queue);  // any number of wakes before a wait count as one
// 1: got one, 0: timed out. timeout_us < 0 waits until woken or an event arrives.
int32_t st_queue_wait(StHandle queue, StEvent *out, int64_t timeout_us);
// When the event st_queue_wait last returned was posted. Read it on the waiting thread.
uint64_t st_queue_posted_us(StHandle queue);

// Runs the OS main loop on the main thread until st_main_quit.
void st_main_run(void);
void st_main_quit(void);

// Uptime in microseconds: one clock for frames, input and the session.
uint64_t st_now_us(void);

// ---- Bytes and frames --------------------------------------------------------------------

StHandle st_bytes_new(const uint8_t *data, size_t len);
size_t st_bytes_len(StHandle bytes);
int32_t st_bytes_read(StHandle bytes, uint8_t *out, size_t cap);
void st_bytes_free(StHandle bytes);

typedef struct StRect {
    double x, y, width, height;
} StRect;

typedef struct StPixelRect {
    uint32_t x, y, width, height;
} StPixelRect;

enum { ST_FORMAT_BGRA = 1, ST_FORMAT_NV12 = 2 };

typedef struct StFrameInfo {
    uint32_t width, height, format, dirty_count;
} StFrameInfo;

// Per-frame latency stages: native capture and encoder samples, drained once a second.
enum {
    ST_PERF_VP = 1,
    ST_PERF_WAIT_IN = 2,
    ST_PERF_MFT = 3,
    ST_PERF_MFT_NOOUT = 4,
    ST_PERF_TOTAL = 5,
    ST_PERF_CAP_ACQUIRE = 6,
    ST_PERF_CAP_COPY = 7,
    ST_PERF_CAP_CURSOR = 8,
    ST_PERF_CAP_SYNC = 9,
    ST_PERF_CAP_STILL = 10,
    ST_PERF_CAP_PRESENT = 11,   // Desktop present to acquired.
    ST_PERF_CAP_INTERVAL = 12,  // Between desktop presents.
};

typedef struct StPerfSample {
    uint32_t stage;
    uint32_t encoder_id;
    uint64_t us;
} StPerfSample;

void st_perf_record(uint32_t stage, uint32_t encoder_id, uint64_t us);
size_t st_perf_drain(StPerfSample *out, size_t cap);

StHandle st_frame_from_bgra(const uint8_t *pixels, size_t len, uint32_t width, uint32_t height,
                            const StRect *dirty, size_t dirty_count);
// Tests only: a frame without an OS GPU surface (macOS) so region fallback can be exercised.
StHandle st_frame_from_bgra_unbacked(const uint8_t *pixels, size_t len, uint32_t width, uint32_t height,
                                     const StRect *dirty, size_t dirty_count);
// Writes copy rects from a full-size BGRA picture into an existing frame and replaces its dirty
// rects. The caller must own the only reference. 1 on success.
int32_t st_frame_update_bgra(StHandle frame, const uint8_t *pixels, size_t len, uint32_t width,
                             uint32_t height, const StRect *copy_rects, size_t copy_count,
                             const StRect *dirty_rects, size_t dirty_count);
// References currently held to a frame.
uint32_t st_frame_refs(StHandle frame);
// A BGRA frame scaled to width x height, or 0. Returns a new owned handle.
StHandle st_frame_resize_bgra(StHandle frame, uint32_t width, uint32_t height);
void st_frame_retain(StHandle frame);
void st_frame_release(StHandle frame);
int32_t st_frame_info(StHandle frame, StFrameInfo *out);
// 1 when the region GPU can read this frame directly (IOSurface on macOS, CPU/shared GPU on Windows).
int32_t st_frame_surface(StHandle frame);
// Regions that changed, in stream pixels. No rects means "unknown": treat all of it as changed.
size_t st_frame_dirty(StHandle frame, StRect *out, size_t cap);
// Copies a rect of one plane, tightly packed. NV12 plane 1 counts two-byte CbCr pairs.
int32_t st_frame_read(StHandle frame, uint32_t plane, const StPixelRect *rect, uint8_t *out, size_t cap);
// Reads plane 0 at every (xs[i], ys[j]), row by row: one byte (NV12) or four (BGRA) each.
int32_t st_frame_sample(StHandle frame, const uint32_t *xs, size_t x_count, const uint32_t *ys, size_t y_count,
                        uint8_t *out, size_t cap);
int32_t st_frame_rect_equal(StHandle a, StHandle b, const StPixelRect *rect);
// Bit i is set when rect i differs. Returns -1 on invalid input or a lock failure.
int64_t st_frame_rects_differ(StHandle a, StHandle b, const StPixelRect *rects, size_t count);

// ---- Virtual display ---------------------------------------------------------------------

typedef struct StDisplayMode {
    uint32_t display_id;
    uint32_t active;
    int32_t x, y;  // points on macOS, pixels on Windows
    uint32_t point_width, point_height;
    uint32_t pixel_width, pixel_height;
    double refresh_hz;
    double scale;
} StDisplayMode;

typedef struct StDisplayRequest {
    uint32_t pixel_width, pixel_height;
    uint32_t max_pixel_width, max_pixel_height;
    uint32_t refresh_hz, max_refresh_hz;
    uint32_t serial;
    uint32_t reserved;
    double millimeters_wide, millimeters_high;
    double scale;
} StDisplayRequest;

typedef struct StPointSize {
    uint32_t width, height;
} StPointSize;

// `modes` are the sizes the user can pick, in points. Posts ST_EVENT_DISPLAY_CHANGED to `queue`.
StHandle st_display_create(StHandle queue, const StDisplayRequest *request, const StPointSize *modes, size_t mode_count);
void st_display_destroy(StHandle display);
int32_t st_display_reapply(StHandle display);
int32_t st_display_mode(StHandle display, StDisplayMode *out);
// Picks the mode closest to `wanted`: same points and rate first, then same points.
int32_t st_display_select(StHandle display, const StDisplayMode *wanted);
int32_t st_display_move(StHandle display, int32_t x, int32_t y);
// Every active display, the main one first.
size_t st_displays(StDisplayMode *out, size_t cap);
// Windows: 1 when the virtual display driver is installed, with a detail line. macOS: always 1.
int32_t st_display_driver(uint8_t *detail, size_t cap, size_t *len);
// Windows: the folder that holds the driver's vdd_settings.xml. macOS: length 0.
size_t st_display_driver_dir(uint8_t *out, size_t cap);
// Removes a virtual display that a crashed run left attached; 1 if there was one.
int32_t st_display_detach_stale(void);
// Windows: st_display_create starts this program again with `--watchdog-detach <arguments>`. That
// process calls this function, which waits for the engine to end and then detaches the display.
void st_display_watchdog(const uint8_t *arguments, size_t len);

// ---- Capture -----------------------------------------------------------------------------

typedef struct StCaptureConfig {
    uint32_t width, height;  // stream pixels
    uint32_t fps;
    uint32_t format;
    uint32_t shows_cursor;
    uint32_t reserved;
} StCaptureConfig;

StHandle st_capture_start(StHandle queue, StHandle display, const StCaptureConfig *config);
void st_capture_still(StHandle capture, uint32_t request_id);
void st_capture_stop(StHandle capture);  // waits, then frees; no event follows

// ---- H.264 encoder -----------------------------------------------------------------------

typedef struct StEncoderConfig {
    uint32_t id;  // comes back as the event source
    uint32_t width, height, fps;
    StPixelRect crop;  // part of the frame to encode in frame pixels; width 0: all of it; scaled to width x height
    uint32_t bitrate, high_bitrate;  // bits per second
    uint32_t max_qp;  // 0: no limit
    uint32_t software;  // 1: never use hardware
} StEncoderConfig;

enum { ST_ENCODE_KEYFRAME = 1, ST_ENCODE_HIGH_BITRATE = 2 };

// Low latency, no frame reordering, Constrained High profile, SPS and PPS before each keyframe.
StHandle st_encoder_new(StHandle queue, const StEncoderConfig *config);
// Crops, scales and encodes on the encoder's own serial queue. Retains the frame. Each call
// ends in exactly one SAMPLE or SAMPLE_DROPPED event.
void st_encoder_submit(StHandle encoder, StHandle frame, uint64_t pts_us, uint32_t flags);
void st_encoder_set_bitrate(StHandle encoder, uint32_t bitrate, uint32_t high_bitrate);
void st_encoder_free(StHandle encoder);  // waits for its queue; no event follows

// ---- Lossless regions on the GPU ---------------------------------------------------------
// 0 from st_regions_new means "not on this machine": the session then streams video.
// Segment bits: bit (y * blocks_x + block_x) is one 64 px wide, 1 px high strip.
// The reference starts black and st_regions_changed only compares. When the tablet's canvas may
// differ from the reference (new session, lost frame), the session must treat all as changed.

typedef struct StPoint {
    uint32_t x, y;
} StPoint;

typedef struct StMatch {
    int32_t x, y, probe;
} StMatch;

typedef struct StBlockCopy {
    uint32_t sx, sy, dx, dy, width, height;
} StBlockCopy;

StHandle st_regions_new(uint32_t width, uint32_t height);
void st_regions_free(StHandle regions);
int32_t st_regions_changed(StHandle regions, StHandle frame, uint32_t *bits, size_t words);
// 64 px block mask words (ceil(blocksX*blocksY/32)) compared against the reference; read-only.
int32_t st_regions_changed_blocks(StHandle regions, StHandle frame, uint32_t *bits, size_t words);
// Windows self-test only, like the two probe calls below: the engine searches with find_shift.
int32_t st_regions_shift_mismatch(StHandle regions, StHandle frame, int32_t dx, int32_t dy, const StPixelRect *area,
                                  uint32_t *bits, size_t words);
// st_regions_changed, and in the same GPU submission a search for the shift d with
// current == reference moved by d: the rows of the `blocks` vote over every d within `radius` of `center` and
// along the axes. `shift` gets dx, dy and d's votes (0 when nothing matched, or the host cannot
// search) and `mismatch` the segments of `area` that d does not explain.
int32_t st_regions_changed_search(StHandle regions, StHandle frame, uint32_t *bits, size_t words, const StPoint *blocks,
                                  size_t count, int32_t center_x, int32_t center_y, int32_t radius, const StPixelRect *area,
                                  int32_t *shift, size_t shift_len, uint32_t *mismatch, size_t mismatch_words);
// Windows self-test only, like the two probe calls below: the engine searches with find_shift.
int32_t st_regions_shift_mismatch(StHandle regions, StHandle frame, int32_t dx, int32_t dy, const StPixelRect *area,
                                  uint32_t *bits, size_t words);
// Finds the shift d with current == reference moved by d: the rows of the `blocks` vote over every
// d near `center` and along the axes. Writes d to `shift` and the mismatched segments of `area` to
// `bits`. Returns d's votes, 0 when nothing matched (or the host cannot search), -1 on failure.
int32_t st_regions_find_shift(StHandle regions, StHandle frame, const StPoint *blocks, size_t count, int32_t center_x,
                              int32_t center_y, const StPixelRect *area, int32_t *shift, size_t shift_len,
                              uint32_t *bits, size_t words);
int32_t st_regions_probe_hashes(StHandle regions, StHandle frame, const StPoint *points, size_t count,
                                uint64_t *hashes, size_t hash_cap, uint32_t *uniform, size_t uniform_cap);
// Returns how many matches exist, or -1; at most `cap` are stored.
int64_t st_regions_reference_matches(StHandle regions, const uint64_t *sorted_hashes, size_t count,
                                     const StPixelRect *area, StMatch *out, size_t cap);
int32_t st_regions_apply_copies(StHandle regions, const StBlockCopy *copies, size_t count);
// Packs `rects` as RGB24 in order, and copies `rects` and `also_commit` into the reference.
// Returns the packed length, 0 on failure.
size_t st_regions_pack(StHandle regions, StHandle frame, const StPixelRect *rects, size_t count,
                       const StPixelRect *also_commit, size_t also_count, uint8_t *out, size_t cap);
int32_t st_regions_commit(StHandle regions, StHandle frame, const StPixelRect *rects, size_t count);

// ---- Input and cursor --------------------------------------------------------------------
// Positions are global desktop coordinates, in the units of StDisplayMode.x and y.

enum {
    ST_MOUSE_MOVE = 0,
    ST_MOUSE_DRAG = 1,
    ST_MOUSE_LEFT_DOWN = 2,
    ST_MOUSE_LEFT_UP = 3,
    ST_MOUSE_RIGHT_DOWN = 4,
    ST_MOUSE_RIGHT_UP = 5,
};

int32_t st_input_mouse(uint32_t action, double x, double y);
// Scrolls at the pointer, or at (x, y) when `at_point` is 1. Units: pixels on macOS, wheel units on Windows.
int32_t st_input_scroll(int32_t dx, int32_t dy, uint32_t at_point, double x, double y);
int32_t st_cursor_position(double *x, double *y);

typedef struct StCursorShape {
    uint32_t width, height, hot_x, hot_y;
} StCursorShape;

// The system cursor as premultiplied RGBA, enlarged by `scale`. Returns the byte length, 0 if hidden.
size_t st_cursor_shape(double scale, StCursorShape *info, uint8_t *rgba, size_t cap);

// ---- Cryptography ------------------------------------------------------------------------
// The operating system's own: CryptoKit on macOS, BCrypt on Windows. Public keys are 65-byte SEC1.

int32_t st_random(uint8_t *out, size_t len);
int32_t st_p256_generate(uint8_t *private_key, size_t private_len, uint8_t *public_key, size_t public_len);
int32_t st_p256_public(const uint8_t *private_key, size_t private_len, uint8_t *public_key, size_t public_len);
int32_t st_p256_shared(const uint8_t *private_key, size_t private_len, const uint8_t *peer_public, size_t peer_len,
                       uint8_t *secret, size_t secret_len);
int32_t st_p256_shared_public(const uint8_t *private_key, size_t private_len, const uint8_t *own_public,
                              size_t own_len, const uint8_t *peer_public, size_t peer_len,
                              uint8_t *secret, size_t secret_len);
// AES-256-GCM, 12-byte nonce, 16-byte tag. A cipher belongs to one direction and one thread.
StHandle st_cipher_new(const uint8_t *key, size_t key_len);
void st_cipher_free(StHandle cipher);
// Writes ciphertext then tag: out_len must be plain_len + 16.
int32_t st_cipher_seal(StHandle cipher, const uint8_t *nonce, size_t nonce_len, const uint8_t *aad, size_t aad_len,
                       const uint8_t *plain, size_t plain_len, uint8_t *out, size_t out_len);
int32_t st_cipher_open(StHandle cipher, const uint8_t *nonce, size_t nonce_len, const uint8_t *aad, size_t aad_len,
                       const uint8_t *sealed, size_t sealed_len, uint8_t *out, size_t out_len);

// ---- Listener wait -----------------------------------------------------------------------
// A sticky wake handle for a loop that waits on one or two listeners. The handle is reference
// counted: st_wait_new returns one reference, st_wait_share adds one, and st_wait_free drops
// one, freeing the object when the last reference is gone. Every caller must hold one of those
// references for as long as it may use the handle; st_wait_listeners borrows it for the call.
// The server config owns the reference used by its loop and its links; it is freed when the last
// config handle is released, after every thread that may wake or wait has stopped using it.
// A wake before a wait counts.

enum {
    ST_WAIT_TIMEOUT = 0,
    ST_WAIT_WAKE = 1,
    ST_WAIT_FIRST = 2,   // listener passed first is readable
    ST_WAIT_SECOND = 4,  // listener passed second is readable
    ST_WAIT_ERROR = 8,
};

StHandle st_wait_new(void);
StHandle st_wait_share(StHandle wait);
void st_wait_free(StHandle wait);
void st_wait_wake(StHandle wait);
// Blocks until a wake is pending, first/second (0 to ignore) is readable, or timeout_us passes.
// timeout_us < 0 waits with no deadline. Wake is consumed; listener bits leave the socket for accept.
int32_t st_wait_listeners(StHandle wait, StHandle first, StHandle second, int64_t timeout_us);

// ---- TCP sockets -------------------------------------------------------------------------
// Blocking stream sockets. A handle is an OS socket handle, 0 means failure. Every call may be
// made from any thread. A listener is non-blocking for accept, an accepted socket is blocking
// with TCP_NODELAY and a bounded send queue. `st_tcp_recv` waits at most `timeout_us` (negative:
// forever) and returns bytes read (>0), end of file (0), failure (-1) or timeout (-2).
// `st_tcp_shutdown` wakes a blocked reader and writer without closing the handle.

StHandle st_tcp_listen(uint32_t ipv6, uint16_t port, uint16_t *out_port);
StHandle st_tcp_accept(StHandle listener);
size_t st_tcp_peer_host(StHandle sock, uint8_t *out, size_t cap);
uint16_t st_tcp_peer_port(StHandle sock);
int64_t st_tcp_recv(StHandle sock, uint8_t *out, size_t cap, int64_t timeout_us);
int32_t st_tcp_send(StHandle sock, const uint8_t *data, size_t len);
// Windows: fills bytes sent, bytes retransmitted, bytes in flight, RTT in microseconds and the
// congestion window from SIO_TCP_INFO, and returns 1. Elsewhere and on failure: 0.
int32_t st_tcp_stats(StHandle sock, uint64_t *out, size_t cap);
void st_tcp_shutdown(StHandle sock);
void st_tcp_close(StHandle sock);

// ---- Computer ----------------------------------------------------------------------------

// Bonjour / DNS-SD. `txt` holds "key=value" lines.
StHandle st_advertise(const uint8_t *name, size_t name_len, const uint8_t *type, size_t type_len, uint16_t port,
                      const uint8_t *txt, size_t txt_len);
void st_advertise_stop(StHandle service);
// Deregisters like st_advertise_stop but returns at once; the OS-side wait runs on a helper thread.
void st_advertise_stop_async(StHandle service);
// One line per address: "interface address loopback(0|1)".
size_t st_interfaces(uint8_t *out, size_t cap);
size_t st_host_name(uint8_t *out, size_t cap);
size_t st_data_dir(uint8_t *out, size_t cap);

enum { ST_CAN_CAPTURE = 1, ST_CAN_INPUT = 2, ST_AIRDROP_EVERYONE = 4 };
uint32_t st_permissions(uint32_t request);  // request 1: let the OS ask the user

// Posts QUIT and FRONT_APP events to `queue`.
void st_watch_system(StHandle queue);
// ---- CPU scheduling ----------------------------------------------------------------------

enum {
    ST_THREAD_ROLE_NORMAL = 0,
    ST_THREAD_ROLE_STREAM = 1,   // session, sockets and input injection
    ST_THREAD_ROLE_CAPTURE = 2,  // native capture and encode workers
};
// Changes the calling thread's scheduling role. Normal restores the thread's previous state.
void st_thread_role(uint32_t role);

// Low-latency scheduling while a stream runs (App Nap off, 1 ms timers, no EcoQoS).
// Calls count. macOS: the first call, also with 0, turns App Nap off for the idle process.
void st_streaming(uint32_t active);
// Removes Sidetab's per-app NVIDIA profile only while it still holds the value we wrote.
void st_remove_gpu_profile(void);
void st_log(const uint8_t *text, size_t len);  // one line to stderr with a wall-clock time

#ifdef __cplusplus
}
#endif
