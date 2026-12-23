# Sidetab protocols

There are two protocols:

1. **Wire protocol**: between the host engine (`engine/`, Blood) and the tablet app (`android/`, Kotlin). It runs over TCP.
2. **Control protocol**: between the desktop app (`app/`, Blood) and the engine. The engine runs as a child process and they talk over its stdin and stdout.

**Wire protocol v3** adds pairing (numeric comparison with commit-reveal, one-click USB, QR code), encryption, several computers per tablet and the Windows host. There is no fallback to older versions: HELLO and CONFIG carry `"protocol":3`, and a peer that speaks another version is told to update (`pairing.md` §2.6). Read `pairing.md` together with this file: where they disagree, `pairing.md` wins. The same engine source builds for Windows (`engine/`, see `windows.md`) and speaks the same protocols as the macOS build.

The framing below describes application messages after the [v3 handshake](pairing.md).

---

## 1. Wire protocol (engine <-> tablet)

- The transport is TCP on port **7878**. The default can be changed.
- The engine listens on all interfaces and advertises itself with Bonjour/NSD:
  - service type: `_sidetab._tcp`
  - instance name: the Mac's computer name, for example "Ada's MacBook Pro"
- **USB:** the desktop app runs `adb reverse tcp:7878 tcp:7878`. The tablet then connects to `127.0.0.1:7878`, and adb carries that connection over the USB cable to the Mac.
- **Wi-Fi:** the tablet finds the Mac through NSD and connects to the IP address it resolves.
- Socket options: both sides set `TCP_NODELAY`.
- The engine streams to **one active client at a time**. Other paired clients may stay connected in standby (`pairing.md` §5). A second connection from the same client id replaces the older one: BYE `{"reason":"replaced"}`, then drop.

### Framing

Every message has this shape:

```
u8   type
u32  length      (big-endian; the number of payload bytes that follow)
u8[] payload
```

All integers are **big-endian**. All floats are IEEE-754 **f32 big-endian**. JSON payloads are UTF-8 with no trailing newline.

### Client -> host messages (from the tablet)

| type | name | payload |
|---|---|---|
| `0x01` | HELLO | JSON (see below). It MUST be the first message. |
| `0x02` | POINTER | `u8 phase` (0=down, 1=move, 2=up), `f32 x`, `f32 y` |
| `0x03` | SCROLL | `f32 dx`, `f32 dy` |
| `0x04` | RIGHT_CLICK | `f32 x`, `f32 y` |
| `0x05` | KEYFRAME_REQUEST | optional `u8 target` (bit 0 = native stream, bit 1 = scaled, bit 2 = regions; empty = bits 0|1); see "Hybrid motion stream" and "Lossless regions" |
| `0x06` | PING | `u64 clientTimeMicros`. The host answers with PONG `0x86`. |
| `0x07` | PONG | the same 8 bytes as a host PING `0x88` |
| `0x09` | PRESENTED | Optional latency telemetry (52 bytes; see "Latency telemetry"). Hosts that do not know it ignore it. |
| `0x0A` | PRESENTED_ACK | `u64 ptsMicros` of a frame or tile set the tablet just showed; in hybrid, 16 bytes with the present and decode times (see "Hybrid motion stream"). Sent only when CONFIG has `"acks": true`; see "Pacing on presentation". |
| `0x0B` | READY | `u64 ptsMicros` of a frame or REGION the tablet has accepted into its compositor (input buffers free); sent only when CONFIG has `"pacing": "ready"`. See "Acceptance pacing". |

HELLO JSON:

```json
{"protocol":3,"device":"TCL TAB A1 Plus","widthPx":2400,"heightPx":1600,"densityDpi":240,"maxFps":120,
 "decoder":"c2.qti.avc.decoder.low_latency",
 "modes":[{"widthPx":2400,"heightPx":1600,"maxFps":30},{"widthPx":1920,"heightPx":1280,"maxFps":60},{"widthPx":1600,"heightPx":1066,"maxFps":120}]}
```

- `widthPx` and `heightPx` are the tablet's full **physical screen** size in **landscape**: the real metrics, including the space under the hidden system bars. `widthPx` is always at least `heightPx`.
- `maxFps` is the panel's highest refresh rate, rounded.
- `modes` (optional) lists the **stream sizes the tablet's decoder can handle**. It's sorted largest first. Each entry has the highest frame rate, among 120, 60 and 30, that the decoder can sustain at that size.
  - Every mode keeps the screen's aspect ratio, and width and height are even.
  - The first entry is the native screen size when the decoder accepts that frame size at all.
  - If `modes` is missing or empty, the host treats it as `[{widthPx, heightPx, maxFps: 60}]`.
- `decoder` (optional, informational) is the name of the MediaCodec decoder the tablet chose.
- The tablet app is locked to landscape.

**Stream mode selection (host).** The host has a desired `fps` and a `prefer` policy, both set through `configure`:
- `prefer = "sharpness"` (default): take the **largest** mode. Stream at `min(desired fps, mode.maxFps)`.
- `prefer = "smoothness"`: take the largest mode whose `maxFps >= desired fps`. If there's none, take the mode with the highest `maxFps`, and among equals the largest, and stream at that mode's `maxFps`.

The chosen size and fps go out in CONFIG. The tablet scales the video to fill its screen. That costs nothing, because the stream keeps the screen's aspect ratio.

Coordinates in POINTER and RIGHT_CLICK messages are **normalized** to `0.0..1.0` within the video picture. (0,0) is the top-left corner and (1,1) the bottom-right. SCROLL deltas are in **video pixels**, positive = the content moves down or right. That matches a finger dragging down, like natural scrolling.

Gesture semantics, recognized on the tablet:
- One finger works as a direct touch. On down, send POINTER down at that spot. On moves, send POINTER move; the host turns these into a drag. On up, send POINTER up. A quick tap is just down + up.
- Long press: one finger held 500 ms, moving less than 16 px. Send RIGHT_CLICK at that spot and do not send POINTER for it. If POINTER down was already sent, send POINTER up first.
- Two-finger drag: send SCROLL with the movement of the two fingers' midpoint. If POINTER down was already sent for the first finger, send POINTER up first.

### Host -> client messages (from the engine)

| type | name | payload |
|---|---|---|
| `0x81` | CONFIG | JSON (see below). It is sent after HELLO, before any FRAME, and again whenever the stream is reconfigured. |
| `0x82` | FRAME | `u64 ptsMicros`, `u8 flags` (bit 0 = keyframe), then the H.264 **Annex-B** bytes |
| `0x83` | TILE | One tile of a tiled stream; see "Tiled streams" |
| `0x84` | STILL | A lossless image of a settled region; see "Lossless stills" |
| `0x85` | DIRTY | Regions whose content changed in the next video set; see "Lossless stills" |
| `0x86` | PONG | the same 8 bytes the PING carried |
| `0x87` | BYE | JSON `{"reason":"..."}`. The host closes the connection right after it. |
| `0x88` | PING | `u64 hostTimeMicros`. The tablet answers with PONG `0x07`. |
| `0x8A` | TELEMETRY | Optional telemetry control (`u8 mode`, optional `u64 hostTimeMicros`; see "Latency telemetry"). Clients that do not know it ignore it. |
| `0x8B` | CURSOR_SHAPE | The pointer image, for clients that draw the cursor; see "Client-side cursor" |
| `0x8C` | CURSOR_POS | Where the pointer is, for clients that draw the cursor; see "Client-side cursor" |
| `0x8D` | SCALED_FRAME | One frame of a scaled rung in a hybrid stream; see "Hybrid motion stream" |
| `0x8E` | REGION | Exact RGB24 pixels of changed 64 px blocks; see "Lossless regions" |

CONFIG JSON:

```json
{"protocol":3,"codec":"h264","widthPx":1920,"heightPx":1200,"fps":60,"host":"Ada's MacBook Pro"}
```

- `widthPx`, `heightPx` and `fps` are the chosen stream mode (see "Stream mode selection"). The tablet scales that size to its full screen.
- `hybrid` (optional) turns on the hybrid motion stream (see "Hybrid motion stream"). When it is present, `widthPx` and `heightPx` are the **canvas**, not the stream size.
- `present` (optional, `"front"`) asks for front-buffer present (see "Front-buffer present"). A missing key means `"queue"`. A tablet that did not offer `"front"` in HELLO closes the connection.
- **Idle refresh:** when the screen hasn't produced a new frame for about 150 ms after a change, the host may send one extra **keyframe** of the same picture at much higher quality, so static text ends up crisp. To the tablet it's just another keyframe.
- Every FRAME carries one complete access unit in Annex-B format, with 4-byte start codes `00 00 00 01`.
- **Keyframes** start with the SPS and PPS NAL units, then the IDR slice(s).
- The first FRAME after a CONFIG is always a keyframe.
- When the tablet sends KEYFRAME_REQUEST, the next encoded frame is a keyframe (see "Hybrid motion stream" for the targeted form).
- The stream has no B-frames, so decode order equals display order.
- The host may skip captured frames when the network falls behind. Skipping **before** encoding keeps the H.264 reference chain intact, so no keyframe is needed; a frame dropped **after** encoding forces the next frame to be a keyframe.
- The screen only produces frames when something on it changes. Long pauses with no FRAME are normal. The tablet keeps showing the last frame.
- **Pacing on presentation (`"acks": true`, optional):** the tablet sends PRESENTED_ACK with the pts of every frame or tile set it shows, right after showing it. The host counts sets sent but not yet acknowledged; at 4 or more it holds new captures and sends only the newest one once an ACK frees a slot (a set unacknowledged for 0.5 s no longer counts). In hybrid the limit is 4 unacknowledged tile sets, or 3 unacknowledged scaled or untiled frames. Without this, a burst on Wi-Fi leaves a decoder backlog that the tablet, decoding a 4-tile set in ~17-19 ms, never works off at 60 fps, and every later frame waits behind it. A tablet that ignores the key never sends an ACK, and the host doesn't pace it.
- **Acceptance pacing (`"pacing": "ready"`, optional, proposed for the host):** a tablet can send `READY` (`0x0B`, `u64 ptsMicros`) as soon as a frame or REGION is accepted into the compositor, before the GL draw/copy/swap and before the GPU fence. This frees one pacing slot without claiming the frame is visible; PRESENTED_ACK stays the true visible time and is still sent when `"acks": true`. A tablet offers this with HELLO `"pacing":["ready"]`; CONFIG `"pacing":"ready"` turns it on; a missing key keeps the old ACK slot accounting. The host's limits and 0.5 s expiry stay the same (tiles 4, single/scaled/region 3): under READY the slot returns after decode/accept instead of after draw+swap+fence, so a slow swap no longer makes the host skip the next capture, while latency telemetry still uses PRESENTED_ACK. Hosts should ignore READY unless they negotiated it, and older hosts keep pacing on PRESENTED_ACK.

### Tiled streams (native resolution past the decoder's size limit)

Some tablet decoders cap the frame size below the screen size. The TCL TAB A1 Plus accepts at most 1920x1088 on a 2400x1600 screen. To still show native pixels, the picture can be split into a grid of tiles. Each tile is its own independent H.264 stream with its own decoder.

- A HELLO mode may carry `"tilesX"` and `"tilesY"`, both defaulting to 1. Example: `{"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2}`.
  - Tiles are equal: tile size = `widthPx/tilesX` x `heightPx/tilesY`, and the tablet only offers grids where that divides exactly into even numbers.
  - `maxFps` is the rate the tablet can sustain while decoding **all** tiles at once.
  - The tablet lists a tiled native mode **before** the untiled modes, so `prefer = "sharpness"` picks it.
- CONFIG then carries the same `"tilesX"` and `"tilesY"`. `widthPx` and `heightPx` stay the **full** picture size.
- In a tiled stream the host sends **TILE (`0x83`)** messages instead of FRAME (`0x82`):

  ```
  u64 ptsMicros
  u8  flags      bit 0 = keyframe
  u8  tileIndex  row-major: index = row*tilesX + col
  u8  tileMask   bitmask of every tile index sent for this pts, so the set size is popcount(mask)
  u8[] Annex-B bytes of this tile's access unit
  ```

  - All TILE messages for one pts are sent back to back, in ascending tileIndex order, and each carries the same `tileMask`.
  - Tiles that didn't change since their last sent picture may be left out of a set. They aren't in the mask, and the tablet keeps showing that tile's previous picture.
  - Each tile follows the same rules as a whole-frame stream: its first message after CONFIG is a keyframe with SPS and PPS, there are no B-frames, and so on.
- **Keyframes:** KEYFRAME_REQUEST forces a keyframe on **every** tile, and every tile is sent in that set. So is the first set after CONFIG. When the host drops a captured frame for backpressure **before** encoding it, no tile's reference chain breaks, so no keyframe is needed. A set dropped **after** it was encoded forces a full keyframe set. The host also sends a full keyframe set every 10 s as a safety net.
- **Presenting on the tablet:** each tile decodes into its own Surface, which covers exactly that tile's rectangle of the screen. To avoid tearing between tiles, the tablet holds decoded output buffers until every tile in the set's `tileMask` has decoded for that pts, then releases them together with `releaseOutputBuffer(index, true)`. If a set isn't complete within 50 ms, the tablet shows what it has.
- Input coordinates are still normalized to the **full** picture.
- Engine side: capture once at the full stream size, cut the pixel buffer into tile buffers, and encode each tile with its own VTCompressionSession. Each session gets `bitrateMbps / (tilesX*tilesY)`. The capture frame's dirty rects (`SCStreamFrameInfo.dirtyRects`) decide which tiles changed.

### Lossless stills (pixel-exact picture when the screen is still)

H.264 on the tablet is 4:2:0: color is stored at half resolution, and every frame is lossy. Black text on white comes through nearly exact, but colored icons, SVG edges and colored text get slightly soft. Lossless stills fix that: once a region stops changing, the host sends the exact pixels as a PNG, and the tablet draws them **over** the video until that region changes again.

- The tablet opts in with HELLO `"stills":["png"]`. Without it the host never sends STILL or DIRTY.
- The control `configure` field `lossless` (default true) turns stills on or off.

**Block grid.** The full picture (CONFIG `widthPx` x `heightPx`) is split into 64x64 px blocks; the last row and column may be smaller. On 2400x1600 that's 38 x 25 blocks. The host tracks, per block, whether the tablet's overlay holds the current pixels ("settled") and when the block last changed.

**DIRTY `0x85`** (host -> client), sent immediately **before** the FRAME or TILE set it belongs to:

```
u64 ptsMicros     the pts of the video frame/set that follows
u16 count
count x { u16 x, u16 y, u16 w, u16 h }   changed rectangles, full-picture pixels, block-aligned
```

- It lists every region whose content changed since the previous video frame **that was sent**. Dirty rects from captured frames skipped for backpressure are merged into the next DIRTY.
- A video frame or set without a DIRTY changed nothing: idle-refresh keyframes, KEYFRAME_REQUEST answers and the 10 s safety keyframes send none.
- The host only sends DIRTY while at least one block is settled on the tablet; once everything is unsettled it can skip them until the next STILL.

**STILL `0x84`** (host -> client):

```
u64 ptsMicros     host capture time of these pixels (same clock as video pts)
u16 x, u16 y, u16 w, u16 h   rectangle in full-picture pixels, block-aligned
u8  format        1 = PNG (8-bit sRGB RGB or RGBA; alpha is ignored)
u8[] image bytes, exactly w x h pixels
```

- When to send: a block is sent once it has been quiet (no dirty rect touching it) for **200 ms** and isn't settled yet. The host merges quiet, unsettled blocks into a few rectangles (for example, horizontal runs merged across rows) and sends them in one burst.
- Source pixels: a fresh full-color BGRA capture of the virtual display at the stream size (for example `SCScreenshotManager`), **with** the cursor, sRGB, never upscaled. The cursor is included so the overlay matches the video, which also shows it; moving the cursor dirties its old and new positions, so stale cursors are cleared like any other change.
- After sending, the blocks are settled. A DIRTY touching a settled block makes it unsettled again.
- Budget: the host only sends stills while the network backlog is small, and limits them to about 24 MB/s over USB and 8 MB/s over Wi-Fi. Anything over budget waits for the next tick.
- CONFIG resets the state: every block becomes unsettled on both sides.

**Tablet side.**

- One full-screen overlay `View` sits above the video SurfaceViews. It holds a 2400x1600 ARGB bitmap, transparent at first, plus a per-block pts array.
- STILL: decode the PNG off the UI thread, then copy it into the overlay bitmap at (x, y) and set those blocks' pts to the STILL pts.
- DIRTY: when the video frame/set with that pts is **presented** (released to its Surface), clear the listed rectangles to transparent, but only in blocks whose still pts is **older** than the DIRTY pts.
- CONFIG clears the whole overlay.
- Draw at exactly 1:1: no scaling, no bitmap filtering, origin at the screen's top-left. The overlay must not take touches.

### Hybrid motion stream (scaled frames under the native stream)

Wire v3 assumes all ends ship together. This change is still negotiated by capability, so a mixed build falls back to the classic stream with no version bump.

Hybrid puts a smaller, quickly decodable **scaled** picture under the native stream. While the screen moves, the tablet shows the scaled picture; as regions settle, the native path catches up at full resolution.

**HELLO `hybrid`** (tablet → host), an optional key:

```json
"hybrid":{"scaled":[{"widthPx":1632,"heightPx":1088,"maxFps":60},{"widthPx":1440,"heightPx":960,"maxFps":60},{"widthPx":1200,"heightPx":800,"maxFps":60}],"adaptive":true}
```

- The tablet sends it only if all of these hold: the ladder is non-empty; stills are offered; the `hybridDisabled` pref is false; the debug extra `--ez hybrid false` is not given.
- Host validation, per entry: width and height are > 0, ≤ 4096 and multiples of 8; the area is smaller than the canvas; the aspect is within 1% of the canvas; `maxFps >= 30`. Keep ≤ 4 entries, largest first, without duplicates. `adaptive` defaults to false.

**CONFIG `hybrid`** (host → tablet), an optional key, present only when the host runs hybrid:

```json
{"protocol":3,"codec":"h264","widthPx":2400,"heightPx":1600,"fps":60,"host":"...","tilesX":2,"tilesY":2,"acks":true,
 "hybrid":{"native":true,"scaled":[{"widthPx":1632,"heightPx":1088},{"widthPx":1440,"heightPx":960},{"widthPx":1200,"heightPx":800}]}}
```

- `widthPx`/`heightPx` are the **canvas**. In hybrid they are always the HELLO screen size. They define the STILL and DIRTY space, input normalization and the cursor scale.
- `native: true`: N exists. `tilesX`/`tilesY` describe it: TILE when tiled, FRAME when 1x1.
- `native: false`: there is no FRAME or TILE (no N). `tilesX` and `tilesY` are 1 and ignored.
- `scaled` lists the rungs the host may use. A rung's id is its index.
- Tablet validation: the canvas equals the device size; if `native`, the (canvas, tiles) pair is an offered mode; every scaled entry equals one of its HELLO rungs. On failure, close the connection, as today.

**SCALED_FRAME `0x8D`** (host → tablet), sent only after a hybrid CONFIG:

```
u64 ptsMicros
u8  flags      bit 0 = keyframe, bit 1 = prime (decode, do not show, do not ack)
u8  rung       index into CONFIG hybrid.scaled
u16 widthPx    must equal scaled[rung].widthPx
u16 heightPx   must equal scaled[rung].heightPx
u8[] Annex-B access unit (same rules as FRAME: 4-byte start codes, keyframes start with SPS+PPS)
```

- The header is 14 bytes.
- The tablet ignores, with a log line, any message that is short, has a bad rung or has mismatched dimensions.
- **Priming:** after CONFIG, the host's first capture goes through scaled rung 0 as an IDR, sent with flags `keyframe|prime`. The tablet decodes it and discards the output. A prime frame is not acked, not paced and not shown, and has no DIRTY. The full tile keyframe set follows with a later pts.
- **Composition:** the tablet shows, per native region, whichever path holds the newer pts: tile i iff it has a frame and its pts is greater than the scaled pts, otherwise the scaled picture. The host sends all video (TILE sets, FRAME, SCALED_FRAME) in strictly increasing pts order.

**DIRTY `0x85`:** in hybrid it also precedes a non-prime SCALED_FRAME. The layout is unchanged.

**PRESENTED_ACK `0x0A`:** in hybrid the tablet sends 16 bytes:

```
u64 ptsMicros
u32 tabletUs   present (swap) − first receive of this pts, µs, saturating
u32 decodeUs   max queue→output across the pts's units, µs, saturating
```

- Hosts read the first 8 bytes as before, and the stats when `count >= 16`.

**KEYFRAME_REQUEST `0x05`:** the payload is an optional 1-byte target. Bit 0 = N (the native stream), bit 1 = scaled, bit 2 = regions; an empty payload means bits 0|1, the old meaning.

- N targeted: as today; only an N keyframe set (or untiled N keyframe) answers it.
- Scaled targeted: the next scaled frame is an IDR. When the scaled picture is what the tablet shows and nothing new is being captured, the host answers at once with an IDR of the last captured frame.
- The 0.4 s cooldown applies per target. The tablet's 500 ms retry names only the streams whose decoders are waiting.

**PRESENTED `0x09`:** `flags` bit 5 = scaled frame, and `tilesExpected` is 1 for a scaled frame.

### Lossless regions

When the tablet can decode exact pixels, UI changes go out as 64 px blocks of RGB24 instead of H.264: no
hardware decoder, no stills, no settle sets. A tablet offers it in HELLO:

```json
"regions":{"codecs":["zstd","lz4","raw"],"maxRawBytes":11520000}
```

A tablet that offers COPY ops (spec 04) adds `"copy":1` (the feature version) to `regions`; it
omits the key when the debug extra `--ez regioncopy false` is present.

- `codecs`: the decoders it has, in preference order. `raw` exists for tests and the probe.
- `maxRawBytes`: `canvasW * canvasH * 3`.
- The host runs regions only when HELLO has `regions` with a codec it knows, a hybrid plan exists,
  `lossless` and `dynamicResolution` are true, `regions` is true, Metal is available and the engine was
  not started with `--no-regions`. With regions on, CONFIG `hybrid.native` is false and `tilesX`/`tilesY`
  are 1: no FRAME or TILE is sent. The host picks the first codec of the tablet's list it implements.

CONFIG then carries:

```json
"regions":{"codec":"zstd"}
```

`"copy":true` is added when the tablet offered `copy >= 1`, the engine was not started with
`--no-region-copy`, `SIDETAB_REGION_COPY` is `1` (COPY is opt-in until spec 06 R1 passes) and
regions run:

```json
"regions":{"codec":"zstd","copy":true}
```

A missing `copy` key means false: the spec 01 layout and rules apply unchanged. A tablet that receives
`copy:true` without offering it closes the connection, and the same holds for a codec it did not list.
A tablet that negotiated copy and then receives a REGION with the copy bit set uses the layout below.

**REGION `0x8E`** (host → tablet):

```
u64 ptsMicros          same clock and monotonic sequence as video pts
u8  flags              bit 0 = refresh (every block of the canvas is in this message)
                       bit 1 = copies present (only when copy is negotiated, never with bit 0)
u8  codec              0 = raw, 1 = zstd, 2 = lz4 (raw LZ4 block, no frame header)
[if bit 1] u16 copyCount           1..64
[if bit 1] copyCount x { u16 sx, u16 sy, u16 dx, u16 dy, u16 w, u16 h }
u16 rectCount          0..2048 (0 only with bit 1)
rectCount x { u16 x, u16 y, u16 w, u16 h }
u16 chunkCount         0..64 (0 iff rectCount == 0)
chunkCount x { u32 rawLen, u32 compLen }
u8[] data              the chunks' compressed bytes, concatenated in order
```

- The header is `12 + (bit 1 ? 2 + 12*copyCount : 0) + 8*rectCount + 2 + 8*chunkCount` bytes, big-endian.
- The copies move pixels the tablet already has; the rects are the residual. Within one REGION, copies
  apply first, then the rects' pixels, and both follow the rules below.
- Without `copy` negotiated the host never sets bit 1 and the old rules below apply unchanged; a receiver
  that sees bit 1 without negotiating it rejects the message (the layout differs, so "ignore unknown
  bits" cannot apply).

- Rects follow spec 01's x rules: `x % 64 == 0`; `w % 64 == 0` unless `x + w == canvasW`. Without copy
  they also keep `y % 64 == 0` and `h % 64 == 0` unless `y + h == canvasH`. With copy negotiated y and h
  are free (`h >= 1`): a rect is row-precise and "fine". Rects are inside the canvas and must not overlap:
  without copy the block grid is marked (as before), with copy the segment grid (pixel row × 64 px block
  column) is marked, and a rect that hits a marked segment is rejected. An aligned rect is just a fine rect
  that covers whole blocks. Their order defines the pixel order below.
- Copies: `w, h >= 1`, source `(sx, sy, w, h)` and destination `(dx, dy, w, h)` inside the canvas, no
  alignment requirement. **Snapshot semantics**: every copy reads the canvas as it was before this
  message's first copy. Destinations are pairwise non-overlapping (receivers check all pairs); sources may
  overlap anything, including destinations. `(dx, dy)` is the destination's top-left, not the shift.
  A refresh REGION never carries copies, and bit 0 with bit 1 together is invalid.
- The decompressed chunks concatenated are the pixels of every rect in order: each rect row-major, top row
  first, 3 bytes per pixel, R, G, B (sRGB, alpha dropped). `Σ rawLen == Σ w*h*3`.
- Each chunk is independent: zstd = one complete frame, lz4 = one LZ4 block, raw = the bytes
  (`compLen == rawLen`). Chunk boundaries are arbitrary byte offsets. Hosts cut at 262,144 raw bytes;
  receivers accept `rawLen <= 1,048,576`. `Σ compLen == data.length`. A copy-only REGION has
  `rectCount 0` and `chunkCount 0`.
- A receiver rejects a short or inconsistent header, a rect or copy rule failure, `Σ rawLen > maxRawBytes`,
  or a chunk that fails to decode, logs `ignored REGION: <reason>`, requests a refresh and keeps the
  connection.
- REGION, SCALED_FRAME and DIRTY share one ordered queue and pts are strictly increasing across REGION and
  SCALED_FRAME. When one capture produces both, the REGION carries pts P and the video frame `P + 1`.
  No DIRTY precedes a REGION: a REGION settles its blocks immediately.
- Refresh REGIONs are one rect per 64 px block row and cover the whole canvas. They are exempt from the
  update budget and are sent at pipeline start, on a display mode change, and on KEYFRAME_REQUEST bit 2.
  Settle REGIONs and refresh REGIONs never carry copies or fine rects.

**Pacing:** the tablet sends the usual 16-byte PRESENTED_ACK after showing a REGION, with the REGION pts.
Unacknowledged REGIONs and scaled frames both count toward the 3-set single-stream limit. PRESENTED flags
bit 6 marks a region update, with `tilesExpected` 1.

**KEYFRAME_REQUEST `0x05` bit 2** asks for a whole-canvas refresh REGION. It has its own 0.4 s cooldown.
An empty payload still means bits 0|1 and never requests regions.

**Telemetry:** each REGION queued produces a `region` flight line (`refresh`, `rects`, `blocksL`,
`blocksV`, `blocksS`, `rawBytes`, `compBytes`, `diffUs`, `packUs`, `compUs`, `codec`), and its `sent`
line uses `rep:"r"`. When copy is negotiated every REGION whose frame ran detection adds `copies`
(the copy ops in the message), `copyPx` (Σ w*h), `shift` (`[dx,dy]` of the accepted shift, or `null`),
`detectUs`, `verifies` (candidates verified per pixel) and `segs` (changed segments left after the
copy). A frame with too little change to detect carries none of them.

**Copy detection (host).** A full-page scroll, a horizontal scroll or a window move re-sends every block
it touches. With copy negotiated the host instead detects that the changed content is the reference
shifted by `(dx, dy)`, verifies the candidate per pixel, sends a COPY for the matched segments and only
the residual (newly exposed rows, scrollbar, shadows) as fine rects. The host guarantees that a copy's
source and destination touch only region-owned blocks (never video-owned ones) and that a fine rect
covers region-owned blocks only; video-owned blocks keep whole-block rects. The tablet applies the copies
to the still texture and settles their destination rects as REGION rects do.

**Tablet side.** The tablet offers `regions` only when all of these hold: it offers `hybrid`, its native
decoder library (`android/regions`, arm64-v8a only) loaded, the `regionsDisabled` pref is false, and the debug extra
`--ez regions false` is absent. REGIONs share the still sequence queue with STILLs: the library
decompresses into a pooled direct RGBA buffer off the draw thread, then each rect is uploaded with
`glTexSubImage2D` into the still texture and its blocks settle at once (no fade). The ACK carries
`tabletUs = swap − first byte received` and `decodeUs = decompress + RGBA expand`; PRESENTED reports
`presentHoldUs` 0 for a REGION. A pool or decode failure also sends KEYFRAME_REQUEST bit 2.

### Front-buffer present (optional)

A tablet can draw into the buffer being scanned out instead of queueing a back buffer. That removes
SurfaceFlinger's latch deadline from the path (spec 02). The host never has to know how the tablet
presents; it only turns the mode on or off.

**HELLO `present`** (tablet → host), an optional key:

```json
"present":["front"]
```

- The tablet sends it only when the device probe passed (`EGL_KHR_mutable_render_buffer` and
  `EGL_ANDROID_front_buffer_auto_refresh`, plus a mutable window config), `Build.VERSION.SDK_INT >= 29`
  for `EGL15` fences, the `frontDisabled` pref is false and the debug extra `--ez front false` is absent.
- **CONFIG `present`** (host → tablet): `"front"` when HELLO lists it and the session setting is on.
  A missing key means `"queue"`. A tablet that receives `"front"` without offering it closes the
  connection, like any other CONFIG violation.
- **PRESENTED flags bit 7** marks a frame shown by a front-buffer copy. `tabletPresentUs` (and so ACK
  pacing and `presentHoldUs`) is the copy's GPU-fence completion, not the swap return.
- The session `hello` telemetry line carries `"present":"front"|"queue"`; flight uses it for the stream
  line and the bench labels front-mode glass as `glass*` (estimated until run C films it).

### High refresh (adaptive capture)

Behind the `highRefresh` setting (default off), the virtual display and the SCK capture run at
**120 Hz**, so a small UI change waits half as long for the composite. The extra captures are not
free on the tablet, so the session processes them adaptively:

- The display rate is 120 only when `highRefresh` is true, regions are active, HELLO `maxFps` is at
  least 120, `fps` is at least 60, and macOS did not refuse 120 Hz this session. Otherwise it is the
  stream rate, which is the old behaviour. `SIDETAB_DISPLAY_HZ`, `SIDETAB_CAPTURE_FPS` and
  `SIDETAB_FORCE_DISPLAY_HZ` stay debug overrides.
- A **rate governor** paces captures: fast mode processes every capture (120/s); slow mode admits
  one capture every ~14.7 ms (60/s). A capture becomes motion when it has hot or sticky blocks, a
  classified video set, a change of at least 7% of the canvas's blocks, or COPY rects. The first
  motion frame enters slow at once; 250 ms of quiet returns to fast.
- A deferred capture is processed when its deadline arrives unless a newer one was processed, so
  the last change before the screen goes quiet always goes out.
- With regions active, scaled video frames are submitted at most every 0.9 × 1/`fps`, and blocks
  the refused frame would have carried are marked dirty for the next processed capture.
- If macOS grants another refresh rate, the engine logs `virtual display refused X Hz (got Y)`,
  falls back to the stream rate once, and keeps streaming.

There is no wire-protocol change: CONFIG `fps` remains the H.264 rate and the tablet's panel
already runs at 120 Hz.

**Telemetry:** the `hello` line carries `displayHz` and `adaptive` (a governor is pacing captures).
Each mode change emits `{"t":"rate","tsUs":…,"mode":"fast"|"slow","why":"hot"|"video"|"area"|"copy"|"quiet","decimated":N}`.
Each `region` line carries the `rate` it was produced at (120 fast, 60 slow). Deferred captures
emit no `skip` line, since they are not lost frames.

### Client-side cursor (optional)

With the pointer baked into the video, every pointer move costs a capture, an encode, the wire and a decode before it shows (~85 ms to the tablet's glass on the TCL TAB A1 Plus). A client that draws the pointer itself gets it after one network hop instead (~35 ms to glass, ~5 ms to the tablet's draw).

- The tablet opts in with HELLO `"cursor":["png"]`. Without it the host keeps the pointer in the video and never sends CURSOR_SHAPE or CURSOR_POS. Hosts that don't implement it (the Windows engine today) ignore the field, so the client must still show the pointer from the video.
- When the client opted in, the host captures video **and stills** without the pointer.

**CURSOR_SHAPE `0x8B`** (host → client), sent when streaming starts and whenever the pointer image changes:

```
u16 hotspotX, u16 hotspotY   the click point inside the image, in image pixels
PNG bytes                    the pointer image, RGBA, in stream pixels (so it is drawn 1:1 at the picture's scale)
```

**CURSOR_POS `0x8C`** (host → client, 17 bytes), sent as soon as the pointer moves (the host polls every few ms and also right after injecting tablet input):

```
u8  flags              bit 0 = visible (the pointer is on this display)
f32 x, f32 y           position normalized to 0.0..1.0 in the picture, like POINTER
u64 hostTimeMicros     when the host sampled it (for latency telemetry)
```

**Tablet side.** Draw the image with its hotspot at (x, y), above the video and the stills overlay, without taking touches; hide it while `visible` is 0. Only the newest position matters. When telemetry is enabled, the client reports each position it shows with a PRESENTED whose `flags` bit 4 is set: `ptsMicros` = the CURSOR_POS `hostTimeMicros`, `tabletPresentUs` = when the position was applied, other fields 0.

### Latency telemetry (optional, benchmarking/diagnostics)

Both messages are optional and safely ignored by peers that do not implement them. When inactive, no telemetry messages are sent.

**TELEMETRY `0x8A`** (host → client):

```
u8  mode            0 = disable PRESENTED reports, 1 = enable PRESENTED reports,
                    2 = clock-sync probe (followed by u64 hostTimeMicros, total 9 bytes)
```

On `mode = 2`, the client replies immediately with `PRESENTED` (`flags` bit 2 set), copying `hostTimeMicros` into `ptsMicros` and placing its own monotonic clock (`System.nanoTime() / 1000`) into `tabletPresentUs`, so the host can map clocks using minimum-RTT samples.

**PRESENTED `0x09`** (client → host, 52 bytes big-endian):

```
u64 ptsMicros          frame/set pts (or echoed hostTimeMicros when flags bit 2 is set)
u64 tabletPresentUs    tablet monotonic clock (microseconds) when released to Surface
u64 tabletRecvFirstUs  tablet monotonic clock when the first tile/frame of this pts was read+decrypted
u32 recvSpanUs         microseconds between first and last tile arrival for this pts
u32 inputWaitUs        max microseconds spent waiting for a decoder input buffer across tiles
u32 decodeUs           max microseconds from queueInputBuffer to dequeueOutputBuffer across tiles
u32 presentHoldUs      microseconds from first tile decoded to releaseOutputBuffer in TilePresenter
u32 tabletDropped      cumulative decoder drops
u32 tabletIncomplete   cumulative incomplete sets in TilePresenter
u8  flags              bit 0 = incomplete set, bit 1 = keyframe, bit 2 = clock-sync reply, bit 3 = late drop,
                       bit 4 = client-side cursor draw (see "Client-side cursor"), bit 5 = scaled frame,
                       bit 6 = region update (see "Lossless regions"),
                       bit 7 = shown by a front-buffer copy (see "Front-buffer present")
u8  tilesPresented     number of tiles released to Surface for this set
u8  tilesExpected      popcount(tileMask) for this set (1 when untiled or scaled)
u8  inFlight           total in-flight frames across decoders (clamped to 255)
```

### Lifecycle

1. The tablet connects and sends HELLO.
2. The host creates the virtual display for that size, starts capture and sends CONFIG, then FRAMEs.
3. Each side sends a PING every second and answers the other side's PINGs with PONG. Each side measures RTT itself as now minus the time in the echoed payload.
4. On disconnect, from either side, the host removes the virtual display.

---

## 2. Control protocol (desktop app <-> engine)

The desktop app spawns `sidetab-engine --control-stdio`:

- **stdin:** one JSON object per line. These are commands from the app.
- **stdout:** one JSON object per line. These are events from the engine. The engine writes **nothing else** to stdout.
- **stderr:** free-form logs. The app may show the last lines in a log panel.

If stdin reaches EOF, the engine shuts down cleanly: it removes the display, closes the client and exits 0.

### Commands (app -> engine)

```json
{"cmd":"configure","scale":2.0,"fps":60,"bitrateMbps":50,"position":"auto","prefer":"sharpness","idleRefresh":true,"lossless":true,"dynamicResolution":true,"regions":true,"frontBuffer":false,"highRefresh":false}
{"cmd":"disconnect"}
{"cmd":"quit"}
```

- `configure` may arrive at any time. All fields are optional, and a missing field keeps its current value.
  - If a client is connected and `scale`, `fps`, `bitrateMbps`, `prefer`, `dynamicResolution`, `regions` or `highRefresh` changes, the engine rebuilds the display and stream for that client and sends a new CONFIG and a keyframe.
  - If only `position` changes, the engine just moves the display.
- `scale` is the HiDPI factor. It's always relative to the tablet's **physical screen** size (HELLO `widthPx` x `heightPx`), not the stream size:
  - `1.0`: the display is the screen's pixel size, not HiDPI.
  - `> 1.0`: the display is HiDPI and looks like `round(widthPx/scale) x round(heightPx/scale)` points. Its backing store is twice that in pixels. Capture is scaled to the chosen **stream** size.
  - Allowed values: 1.0, 1.25, 1.5, 2.0. Default: **2.0**. On a 2400x1600 tablet, 2.0 looks like 1200x800 and maps every pixel 1:1.
- `fps`: 30, 60 or 120. Default 60. The rate actually used can be lower; see stream mode selection.
- `bitrateMbps`: 10 to 80. Default **50**.
- `prefer`: `"sharpness"` (default) or `"smoothness"`.
- `idleRefresh`: bool, default true. Turns the idle high-quality keyframe on or off.
- `lossless`: bool, default true. Turns lossless stills on or off (see "Lossless stills").
- `dynamicResolution`: bool, default true. Turns the hybrid scaled stream on or off. A change rebuilds the pipeline, like `prefer`. The engine option `--no-dynamic-resolution` turns it off for a whole run.
- `regions`: bool, default true. Turns the exact lossless region path on or off (see "Lossless regions"). A change rebuilds the pipeline. It needs `lossless` and `dynamicResolution` on; otherwise the engine logs why and uses the old path. The engine option `--no-regions` forces it off for a whole run, and COPY ops are opt-in: set `SIDETAB_REGION_COPY=1` to negotiate them (`--no-region-copy` forces them off), for A/B benchmarks. There is no setting for copy in this version.
- `frontBuffer`: bool, default false. Asks a tablet that offered `present` in HELLO to draw into its scan-out buffer (see "Front-buffer present"). A change rebuilds the pipeline and sends a new CONFIG. The engine option `--front-buffer` forces it on for a whole run. Enabling front-buffer present does not turn on READY; the host sends `"pacing":"ready"` separately when it wants it.
- `highRefresh`: bool, default false. Runs the virtual display and SCK capture at 120 Hz while UI updates are small, and paces captures to 60/s while the screen moves (see "High refresh"). A change rebuilds the pipeline. The engine options `--high-refresh` and `--no-high-refresh` override it for a whole run.
- `position` is one of:
  - `"auto"`: leave the placement to macOS, which remembers it per display serial number. This is the default.
  - `"left"`: put the display to the left of the leftmost display, top-aligned with the main display.
  - `"right"`: put the display to the right of the rightmost display, top-aligned with the main display.
- `disconnect` sends BYE `{"reason":"disconnected by host"}` to the current client.
- `quit` shuts down cleanly and exits 0.

Defaults are used until the first `configure` arrives: scale 2.0, fps 60, bitrate 50 Mbps, position auto, prefer sharpness, idleRefresh true, lossless true, dynamicResolution true, regions true, frontBuffer false, highRefresh false.

### Events (engine -> app)

```json
{"event":"ready","port":7878,"service":"Ada's MacBook Pro"}
{"event":"permissions","screenRecording":true,"accessibility":false}
{"event":"airdrop","everyone":true}
{"event":"client","state":"connected","device":"TCL TAB A1 Plus","peer":"127.0.0.1:53211","transport":"usb","widthPx":2400,"heightPx":1600,"streamWidthPx":2400,"streamHeightPx":1600,"fps":30}
{"event":"display","displayId":4,"widthPt":1280,"heightPt":800,"x":-1280,"y":0}
{"event":"scale","scale":1.25}
{"event":"stats","fps":59.7,"mbps":11.2,"encodeMs":2.1,"rttMs":3.8,"skipped":0}
{"event":"client","state":"disconnected","reason":"connection closed"}
{"event":"error","message":"..."}
```

- `airdrop` comes at startup and whenever the Mac's AirDrop setting changes between "Everyone" and anything else (checked every 5 s). With "Everyone", the AWDL radio leaves the Wi-Fi channel often enough to stall a Wi-Fi stream (41 instead of 56 fps in the bench). The app should suggest "Contacts Only" or "No One" only while a client is connected over Wi-Fi, never over USB.

- `transport` is `"usb"` when the peer address is loopback, because adb reverse makes it so. Otherwise it's `"wifi"`.
- `scale` is sent when the user picks another size for the display in **System Settings → Displays**. It carries the closest preset (`1.0`, `1.25`, `1.5`, `2.0`) to the new point size, so the app can update its own setting. The display keeps the size the user picked; the engine rebuilds capture for it and sends a keyframe, and the stream size does not change. A `configure` that arrives with the scale that is already live does nothing, which keeps the two sides from bouncing the display back and forth.
- `permissions` is sent at startup and again every 5 s while either value is false.
- `stats` is sent once a second while a client is connected:
  - `fps`: frames sent in the last second
  - `skipped`: frames skipped for backpressure in the last second
  - `rttMs`: the RTT the engine measures itself. It sends PING `0x88` every second, and the tablet answers with PONG `0x07`.
