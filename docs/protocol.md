# Sidetab protocols

There are two protocols:

1. **Wire protocol**: between the Mac engine (`engine/`, Swift) and the tablet app (`android/`, Kotlin). It runs over TCP.
2. **Control protocol**: between the desktop app (`app/`, Rust + Rune) and the engine. The engine runs as a child process and they talk over its stdin and stdout.

Both sides MUST follow this file exactly. If something is unclear, choose the simplest option and write it down in your final report.

---

## 1. Wire protocol (engine <-> tablet)

- The transport is TCP on port **7878**. The default can be changed.
- The engine listens on all interfaces and advertises itself with Bonjour/NSD:
  - service type: `_sidetab._tcp`
  - instance name: the Mac's computer name, for example "Andres's MacBook Pro"
- **USB:** the desktop app runs `adb reverse tcp:7878 tcp:7878`. The tablet then connects to `127.0.0.1:7878`, and adb carries that connection over the USB cable to the Mac.
- **Wi-Fi:** the tablet finds the Mac through NSD and connects to the IP address it resolves.
- Socket options: both sides set `TCP_NODELAY`.
- The engine serves **one client at a time**. When a new client connects, the engine closes the old one: it sends BYE `{"reason":"replaced"}`, then drops it.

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
| `0x05` | KEYFRAME_REQUEST | empty |
| `0x06` | PING | `u64 clientTimeMicros`. The host answers with PONG `0x86`. |
| `0x07` | PONG | the same 8 bytes as a host PING `0x88` |

HELLO JSON:

```json
{"protocol":1,"device":"TCL TAB A1 Plus","widthPx":2400,"heightPx":1600,"densityDpi":240,"maxFps":120,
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
| `0x86` | PONG | the same 8 bytes the PING carried |
| `0x87` | BYE | JSON `{"reason":"..."}`. The host closes the connection right after it. |
| `0x88` | PING | `u64 hostTimeMicros`. The tablet answers with PONG `0x07`. |

CONFIG JSON:

```json
{"protocol":1,"codec":"h264","widthPx":1920,"heightPx":1200,"fps":60,"host":"Andres's MacBook Pro"}
```

- `widthPx`, `heightPx` and `fps` are the chosen stream mode (see "Stream mode selection"). The tablet scales that size to its full screen.
- **Idle refresh:** when the screen hasn't produced a new frame for about 150 ms after a change, the host may send one extra **keyframe** of the same picture at much higher quality, so static text ends up crisp. To the tablet it's just another keyframe.
- Every FRAME carries one complete access unit in Annex-B format, with 4-byte start codes `00 00 00 01`.
- **Keyframes** start with the SPS and PPS NAL units, then the IDR slice(s).
- The first FRAME after a CONFIG is always a keyframe.
- When the tablet sends KEYFRAME_REQUEST, the next encoded frame is a keyframe.
- The stream has no B-frames, so decode order equals display order.
- The host may skip captured frames when the network falls behind. Skipping **before** encoding keeps the H.264 reference chain intact, so no keyframe is needed; a frame dropped **after** encoding forces the next frame to be a keyframe.
- The screen only produces frames when something on it changes. Long pauses with no FRAME are normal. The tablet keeps showing the last frame.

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
{"cmd":"configure","scale":1.5,"fps":60,"bitrateMbps":30,"position":"auto","prefer":"sharpness","idleRefresh":true}
{"cmd":"disconnect"}
{"cmd":"quit"}
```

- `configure` may arrive at any time. All fields are optional, and a missing field keeps its current value.
  - If a client is connected and `scale`, `fps`, `bitrateMbps` or `prefer` changes, the engine rebuilds the display and stream for that client and sends a new CONFIG and a keyframe.
  - If only `position` changes, the engine just moves the display.
- `scale` is the HiDPI factor. It's always relative to the tablet's **physical screen** size (HELLO `widthPx` x `heightPx`), not the stream size:
  - `1.0`: the display is the screen's pixel size, not HiDPI.
  - `> 1.0`: the display is HiDPI and looks like `round(widthPx/scale) x round(heightPx/scale)` points. Its backing store is twice that in pixels. Capture is scaled to the chosen **stream** size.
  - Allowed values: 1.0, 1.25, 1.5, 2.0. Default: **1.5**. On a 2400x1600 tablet, 1.5 looks like 1600x1067.
- `fps`: 30, 60 or 120. Default 60. The rate actually used can be lower; see stream mode selection.
- `bitrateMbps`: 10 to 80. Default **30**.
- `prefer`: `"sharpness"` (default) or `"smoothness"`.
- `idleRefresh`: bool, default true. Turns the idle high-quality keyframe on or off.
- `position` is one of:
  - `"auto"`: leave the placement to macOS, which remembers it per display serial number. This is the default.
  - `"left"`: put the display to the left of the leftmost display, top-aligned with the main display.
  - `"right"`: put the display to the right of the rightmost display, top-aligned with the main display.
- `disconnect` sends BYE `{"reason":"disconnected by host"}` to the current client.
- `quit` shuts down cleanly and exits 0.

Defaults are used until the first `configure` arrives: scale 1.5, fps 60, bitrate 30 Mbps, position auto, prefer sharpness, idleRefresh true.

### Events (engine -> app)

```json
{"event":"ready","port":7878,"service":"Andres's MacBook Pro"}
{"event":"permissions","screenRecording":true,"accessibility":false}
{"event":"client","state":"connected","device":"TCL TAB A1 Plus","peer":"127.0.0.1:53211","transport":"usb","widthPx":2400,"heightPx":1600,"streamWidthPx":2400,"streamHeightPx":1600,"fps":30}
{"event":"display","displayId":4,"widthPt":1280,"heightPt":800,"x":-1280,"y":0}
{"event":"scale","scale":1.25}
{"event":"stats","fps":59.7,"mbps":11.2,"encodeMs":2.1,"rttMs":3.8,"skipped":0}
{"event":"client","state":"disconnected","reason":"connection closed"}
{"event":"error","message":"..."}
```

- `transport` is `"usb"` when the peer address is loopback, because adb reverse makes it so. Otherwise it's `"wifi"`.
- `scale` is sent when the user picks another size for the display in **System Settings → Displays**. It carries the closest preset (`1.0`, `1.25`, `1.5`, `2.0`) to the new point size, so the app can update its own setting. The display keeps the size the user picked; the engine rebuilds capture for it and sends a keyframe, and the stream size does not change. A `configure` that arrives with the scale that is already live does nothing, which keeps the two sides from bouncing the display back and forth.
- `permissions` is sent at startup and again every 5 s while either value is false.
- `stats` is sent once a second while a client is connected:
  - `fps`: frames sent in the last second
  - `skipped`: frames skipped for backpressure in the last second
  - `rttMs`: the RTT the engine measures itself. It sends PING `0x88` every second, and the tablet answers with PONG `0x07`.
