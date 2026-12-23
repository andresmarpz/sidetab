# What Sidetab can learn from Moonlight and Sunshine

Source reading, December 2026. Nothing was built, run or measured for this report.

**Labels.** `[code]` seen in source. `[docs]` stated by their docs, issues or pull requests.
`[ours]` measured in this repo. `[infer]` our reasoning, not tested. An idea has no gain figure
unless a source gives one; the experiment is what decides.

## Summary

- Their main lesson is restraint: one stream, no scheduled keyframes, an absolute capture clock, and
  no waiting on the client. Several Sidetab stutter suspects are places where we do something extra.
- The best first steps are small and are in our own code:
  1. Stop sending a forced keyframe every 10 s. TCP does not lose frames, and one costs about 35 ms
     to decode on the scaled stream against about 8.6 ms for a normal frame.
  2. Fix the Windows thread-priority bug: our capture and stream threads never join MMCSS.
  3. Detect the end of motion sooner, so the picture is sharp before 150-220 ms.
  4. Let one more frame be in flight during short jitter, but not during a standing queue.
  5. On Windows, measure how much video is stuck in the TCP buffer. Today we cannot see it.
- Bad Wi-Fi: mark the video as video traffic. Changing to UDP is not justified yet: their FEC repairs
  lost packets, not a radio that stops for 100 ms.
- Nothing here removes the 16-18 ms swap-to-light floor, and nothing there explains the ~100 ms
  outliers. `port/latency-lab` traced most of those to startup and cut them; merge that first.
- Two design ideas go beyond settings: keep region work from holding back finished video frames (A),
  and give the cursor and control their own connection (B). Both need one measurement first.
- Sidetab is already ahead on lossless text, measuring, the client-drawn cursor and not flooding a
  slow tablet.

## Sources

| Project | Commit | Short name |
|---|---|---|
| Sidetab (`blood-port`) | `75f967d` | plain paths |
| Sunshine | `63ef8c9` | `S/` = `src/` |
| moonlight-common-c | `b926036` | `M/` = `src/` |
| moonlight-android | `3946df1` | `A/` = `app/src/main/java/com/limelight/` |
| moonlight-qt | `552bc3b` | `Q/` = `app/` |
| Apollo (Sunshine fork) | `adc5c5a` | `P/` = `src/` |

In the Sidetab columns, `W/` = `engine/native/win/` and `T/` =
`android/app/src/main/java/com/andresmarpz/sidetab/`.

**Licence.** All five projects are GPL-3.0 and Sidetab is MIT. This report holds facts and ideas in
our own words. Write each change from platform documentation and our own tests, with their source
closed. Items marked **(L)** need extra care, because the natural code would look like theirs.

## How their streaming works, and what the design teaches

```text
capture thread --[1 slot, newest wins]--> encode thread --[queue]--> send thread --UDP--> receive thread
                                                ^                                            |
                                                '---- "send a keyframe" / "these are lost" --'
                                                                                             v
                                       screen <-- output thread, newest frame wins <-- hardware decoder
```

- **Setup.** HTTPS for pairing, RTSP to agree on size, codec and bitrate, then three separate UDP
  paths: video, audio, and an ENet control path that carries input (`S/stream.h:19-21`) `[code]`.
- **Host.** Capture, encode and send are different threads. Capture leaves its picture in one slot,
  and a newer picture replaces an unread one (`S/video.cpp:3218`, `S/thread_safe.h`) `[code]`.
- **Every frame is a video frame.** One H.264, HEVC or AV1 stream carries text, video and cursor.
- **Repair.** The client reports lost frames or asks for a keyframe; the host never waits for it.
- **Client.** On devices that allow it, the receive thread feeds the decoder directly. The output
  thread keeps only the newest decoded frame in its lowest-latency mode, and gives it straight to the
  display layer (`A/binding/video/MediaCodecDecoderRenderer.java:1015-1055,1755`) `[code]`.

| Design choice | Theirs | Ours | Verdict |
|---|---|---|---|
| Picture model | one video stream | exact regions plus video | keep ours: exact text, no video decode for small changes |
| Newest frame wins | one slot before the encoder | the same (`latest_frame`) | equal |
| Slow client | keeps sending, client drops | acks hold capture | keep ours; tune it (item 4) |
| Host threads | one job per thread | one session thread does most of it | **learn: A** |
| Network paths | video apart from control | everything on one TCP connection | **learn: B** |
| Tablet output | decoder to display layer | decoder to GL canvas to display | ours costs ~4.8 ms, but regions need the canvas |

### A. Do not let region work hold back a finished video frame

- **We:** one session thread receives captures, finished H.264 frames, acks and timers
  (`engine/session.blood:876-960,1104-1130`). It also runs the region diff, waits for the GPU
  (`waitUntilCompleted` in `engine/native/mac/regions.m`) and compresses, before it reads the next
  event (`engine/session_regions.blood:820`) `[code]`.
- **Why:** a video frame that finishes encoding during that work waits for it. So does an ack that
  would free a slot. Region encoding in a drag took 5.1 ms p50 and 8.6 ms p95 in the
  `port/mac-capture` log `[ours]`, so the wait could reach that size in mixed content `[infer]`.
- **Idea:** a region worker with a one-slot, newest-wins input. The session thread only orders and
  sends. Effort M-L. Risk: regions and video must still reach the tablet in the right order.
- **Prove it first:** log the time from "encoder done" to "session thread picks it up", on
  `video_window` and `mix`. If p95 is under 1 ms, drop the idea. Mac first: regions are off by
  default on Windows.

### B. A second connection for the cursor and control

- **We:** cursor, control and video share one TCP connection. An urgent message can pass video in our
  own queue, but not video already in the kernel: 279,680 bytes in our loopback test, about 56 ms at
  40 Mb/s (`engine/native/net.c`) `[ours]`. After a lost packet, TCP also holds everything behind it.
- **They:** keep control on its own path, so late video cannot delay it `[code]`.
- **Idea:** a second small TCP connection for cursor, acks, ping and keyframe requests. This takes the
  useful part of their design without UDP. Effort L: the protocol now treats a second connection
  from the same tablet as a replacement (`docs/protocol.md:23`), and pairing must bind the two.
- **Limit:** it does not help when the radio stops, because both connections stop.
- **Prove it first:** record cursor send-to-arrival time in the `badwifi` profile during `fullvideo`
  and with no video. The difference is the most this can win. It may already be small after
  `port/control-path`.

## Ranked ideas

Ordered by expected effect on smoothness and latency, then by cost `[infer]`. Effort: S = a few
lines in one place, M = one module, L = protocol or several modules.

| # | Idea | Problem it targets | Effort | Risk | Where |
|---|---|---|---|---|---|
| 1 | Keyframes only on request | stutter, first motion after a pause | S | low-medium | all |
| 2 | Fix MMCSS registration | Windows outliers under load | S | low | Windows |
| 3 | Earlier end-of-motion | 150-220 ms until sharp | M | medium | Mac, Windows |
| 4 | Ack window that tolerates a burst | 55-59 fps | S-M | medium | all |
| 5 | See and bound the Windows send queue | bad Wi-Fi p95 | M | low to measure | Windows |
| 6 | Mark video traffic | bad Wi-Fi p95 | S-M | low-medium | all |
| 7 | Real capture time and an absolute grid | Windows pacing | M | medium | Windows |
| 8 | NVENC two-pass, larger VBV | motion quality, settle size | S | medium | Windows (NVIDIA) |
| 9 | Process and Wi-Fi settings on the host | Windows outliers | S | low | Windows |
| 10 | VideoToolbox: no LTR, revisit rate cap | Mac freezes and drops | S | low | Mac |
| 11 | Ask for 120 Hz per surface | smoothness | S | low | tablet |
| 12 | Tap grace period; pen and touch injection | control feel | M / L | medium | tablet, Windows |
| 13 | Virtual display faster than the stream | Windows capture wait | S to test | medium | Windows |
| 14 | SPS buffering hints | decode delay on other tablets | S | low | Windows, tablet |
| 15 | RTT spread and stall count in the overlay | field diagnosis | S | low | all |

### 1. Keyframes only on request

- **They:** infinite GOP; an IDR is made when the client asks (`S/nvenc/nvenc_base.cpp:258,362`) `[code]`.
- **We:** the scaled stream forces an IDR after 10 s (`engine/session_policy.blood:4,372`), tiles
  take turns every 10 s (`engine/session_native.blood:354`), and the Mac GOP is 30 s
  (`engine/native/mac/encoder.m:307`) `[code]`.
- **Why:** an IDR takes about 35 ms to decode on the scaled stream and 87-130 ms per tile, against
  about 8.6 ms for a P-frame `[ours]`. At 60 fps that is two frames or more. The timer uses wall
  time, so the first motion frame after a pause longer than 10 s is always an IDR `[code]`. This may
  be part of the slower onset: 49.7 / 63.4 ms against 36.4 / 41.0 ms in steady drag
  (`docs/benchmarks.md:190,195`) `[infer]`. TCP does not lose frames, and `KEYFRAME_REQUEST` exists.
- **Risk:** a decoder fault with no error now heals within 10 s. Keep the request path, and ask for
  an IDR on every decoder error or restart.
- **Prove it:** first count telemetry keyframes with `why: "periodic"` that sit on a latency spike.
  Then run `latency_lab.py --compare` on `fullvideo` and `video_window`. Default runs last 3.4 s, so
  use `--seconds 40` or no periodic IDR will occur. Add an onset test with a 12 s pause.

### 2. Fix MMCSS registration on Windows

- **They:** raise the capture thread to critical (`S/video.cpp:1934`) and turn on MMCSS for DWM
  (`S/platform/windows/misc.cpp:1247`) `[code]`.
- **We:** intend to join the MMCSS "Capture" task, but `st_thread_role` first saves the old
  priority and sets `thread_role_priority_saved`, then registers only if that flag is still 0
  (`W/system.cpp:117-129`). Registration is therefore skipped, and threads get the ordinary
  priority fallback `[code]`.
- **Why:** under a game or a build, ordinary priority is weaker protection than intended `[infer]`.
- **Risk:** the fix changes scheduling we have already benchmarked, so all four modes need a rerun.
- **Prove it:** log the task handle once per thread. Then compare capture-to-send p95 and p99 in the
  Windows bench, idle and with all cores loaded.

### 3. Detect the end of motion earlier

- **They:** do not have this problem in our form: there is no lossless pass. They re-encode the last
  frame at no less than half the frame rate, so quality climbs by itself (`S/video.cpp:2775-2818`)
  `[code]`.
- **We:** wait 100 ms on USB or 200 ms on Wi-Fi (`engine/session_pipeline.blood:1811`), then add a
  poll of up to 25 ms (`engine/session_regions.blood:1520`) `[code]`.
- **Why:** this wait is most of the 150-220 ms, and our lab already ranks it as the largest
  avoidable one (`docs/research-log.md:117`) `[ours]`.
- **Idea, ours:** separate "this block is quiet" from "the screen has stopped". If no capture at all
  arrives for about 50 ms, motion has stopped: 24 fps video leaves only 41.7 ms gaps. Settle then,
  from a deadline and not a poll. Keep the longer wait while any capture still arrives `[infer]`.
- **Risk:** slower animations would trigger settles, which take an ack slot and may cost frames. The
  log records this harm. Pacing settles was already tried and reverted; this is a different change.
- **Prove it:** the lab's "exact after motion stops" metric on `window_drag` and `page_scroll`, with
  `video_window` and `fullvideo` fps as the guard.

### 4. An ack window that tolerates a burst

- **They:** Sunshine never waits for the client to show a frame. The Qt client bounds its own queue
  with memory: it allows a queue of 3, and cuts to 1 only when the queue has stayed above 1 through
  a 500 ms window (`Q/streaming/video/ffmpeg-renderers/pacer/pacer.cpp:236-265`) `[code]`.
- **We:** use a fixed limit: 4 tile sets, 3 of everything else
  (`engine/session_native.blood:347`) `[code]`.
- **Why:** 3 slots at 60 fps allow a 50 ms round trip. One late swap then costs a capture. The test
  that rejected 5 was for tiles (`docs/benchmarks.md:87`); I found no test of 4 for the single stream.
- **Idea:** allow 4, and return to 3 if the count has stayed at the limit for about 500 ms. The rule
  is simple enough to write from this sentence **(L)**.
- **Overlap:** `port/tablet-ready` proposes a READY message that frees the slot at decode. It
  attacks the same wait and may be the better answer. Test both; do not ship both blindly.
- **Prove it:** three-way device run (3, adaptive 4, READY) on `fullvideo` and `video_window`.
  Accept only if fps rises and p95 does not.

### 5. See and bound the Windows send queue

- **They:** pace UDP batches by time, at about 80% of 1 Gbps (`S/stream.cpp:1766-1935`) `[code]`.
- **We:** limit unsent data on macOS with `TCP_NOTSENT_LOWAT`. Windows has no such option, and we
  set no bound there (`engine/native/net.c:33-56`). Our backlog count falls when `send` returns
  (`engine/client.blood`, near line 971) `[code]`.
- **Why:** on Windows `send` can return while the data still waits in the kernel. The backlog rule
  would then see an empty queue on a bad link and keep encoding `[infer]`.
- **Idea:** read `SIO_TCP_INFO` (it reports RTT, bytes in flight and bytes retransmitted) a few
  times per second, and compute unsent bytes from what we wrote and what left. Skip captures on
  that number. Do not use a small fixed `SO_SNDBUF`: `net.c` explains why it throttles Wi-Fi.
- **Prove it:** log unsent bytes next to our backlog in the `badwifi` profile and on real weak
  Wi-Fi. If they agree, stop here. The same log answers "stall or loss?", which item 6 and any
  future UDP discussion need.

### 6. Mark video traffic

- **They:** Windows uses qWAVE with the audio/video class (`S/platform/windows/misc.cpp:1735-1812`);
  macOS sets the video service type and DSCP 40 (`S/platform/macos/misc.mm:804-865`); the client
  marks its own socket (`M/PlatformSockets.c:242-287`) `[code]`.
- **We:** no marking on either side `[code]`.
- **Why:** on a busy network, Wi-Fi can give marked packets earlier airtime. Host marking is what
  counts for video going to the tablet, and the router must respect it `[infer]`.
- **Risk:** Sunshine #5508 reports burst loss with the *voice* class on some routers `[docs]`. Use
  the video class only, make it switchable, and keep it off for USB.
- **Care:** Sunshine marks UDP. The `QOSAddSocketToFlow` page discusses TCP sockets, but confirm
  with a packet capture that the mark leaves the PC. Write from Microsoft's page **(L)**.
- **Prove it:** real Wi-Fi, alternating marked and unmarked runs, with a second device downloading.
  Compare p95 and stall count. The lab's simulated link cannot show this.

### 7. Real capture time and an absolute grid

- **They:** keep a grid from the first frame's present time and a rational frame rate, and restart
  it after 200 ms without frames (`S/platform/windows/display_base.cpp:205-330`) `[code]`. PR #1288
  says per-frame sleeps overshot by 0.5 ms on average and up to 1.5 ms, and added up `[docs]`.
- **We:** use a token bucket at 1.02 x fps with half a frame of grace
  (`engine/session_pipeline.blood:868-905`). We tell the engine that Desktop Duplication has no
  display time (`W/capture.cpp:1486`), although we read `LastPresentTime` at line 1401 `[code]`.
- **Why:** without the present time, Windows telemetry misses the wait between present and capture,
  and pacing works from arrival jitter `[infer]`.
- **Risk:** our log shows a tighter grace held back good frames with the 144 Hz primary. Do the
  time stamp first; change pacing only if the data asks for it.
- **Prove it:** pass the present time through, then plot present intervals and present-to-acquire
  delay with the 144 Hz primary active and idle. Write the pacer from the grid idea alone **(L)**.

### 8. NVENC two-pass and a larger VBV

- **They:** P1 and ultra-low latency like us, but with a quarter-resolution first pass by default
  (`S/nvenc/nvenc_config.h:35`) and an optional VBV increase of 0-400% `[code]`.
- **We:** single pass, a one-frame VBV, CAVLC and max QP 36-40 (`W/nvenc.cpp:434-490`) `[code]`.
- **Why:** a one-frame VBV forces a scene change into one frame's bits, so it looks soft. A first
  pass spends those bits better `[infer]`. CAVLC needs about 10% more bitrate for the same quality
  `[docs]`; keep it, because our own note values it at 0.5-1 ms.
- **Risk:** a larger VBV means larger frames, which is bad on weak Wi-Fi. Allow it on USB only.
- **Prove it:** Windows bench on the RTX 2070 SUPER, scaled stream: encode p50/p95, largest frame,
  and PSNR of the first three frames after a scene change. Try two-pass, then VBV +100%, separately.

### 9. Windows host settings we do not use

- **DWM MMCSS and process class.** Sunshine sets both when streaming starts
  (`S/platform/windows/misc.cpp:1247-1261`) `[code]`. Test after item 2, one at a time.
- **WLAN media streaming mode** on connected adapters (`S/platform/windows/misc.cpp:1273-1290`) `[code]`. It aims to cut
  background scans and matters only when the PC itself is on Wi-Fi.
- **Keep the display awake** during capture (`S/platform/windows/display_base.cpp:258`) `[code]`. We
  have this on the Mac and not on Windows. It is a reliability fix, not a speed one.
- **Our own gap:** `wait_capture_gpu_query` spins and gives up silently after 100 ms
  (`W/capture.cpp:860-872`) `[code]`. Log it, since it would look exactly like a 100 ms outlier.
- **Prove it:** Windows bench with load for the first; scan-period spikes on Wi-Fi for the second.

### 10. VideoToolbox

- **No long-term references.** Sunshine sets `EnableLTR` to false for low-latency H.264, because
  some client decoders freeze (`S/platform/macos/vt_encoder.mm:501-507`, PR #6086) `[code]` `[docs]`.
  We leave the default. Add it and check the encoder accepts it.
- **Rate cap.** They avoid `DataRateLimits` in low-latency mode, since it drops frames `[code]`. We
  set 1.5 x the normal rate on bitrate changes (`engine/native/mac/encoder.m:773-778`) and later raise only the
  average `[code]`. Count dropped encodes on `fullvideo` over Wi-Fi, with and without the cap.
- **Colour tags.** Theirs are explicit and ours are absent on the Mac. Add BT.709 limited range, and
  check with the lab's pixel comparison.

### 11. Ask for 120 Hz per surface

- **They:** call `setFrameRate` with the *display* rate, not the stream rate (`A/Game.java:2566-2596`)
  `[code]`. **We:** set only the preferred mode, and avoid `setFrameRate(60)` because it held the
  panel at 60 Hz (`T/MainActivity.kt:979-994`) `[code]`.
- **Why:** passing 120 is the case our note does not cover. The TCL smart refresh mode may still win.
- **Prove it:** log the active display mode for a whole `fullvideo` run, with and without the call.

### 12. Control feel

- **Already moving:** `port/control-path` merges queued moves, never drops button-up, and releases
  the button when Android cancels a touch. The base commit has all three faults. Merge it.
- **Tap grace.** We send button-down at first contact, so a two-finger scroll or a long press
  probably left-clicks first (`T/TouchInput.kt:93-103,200`) `[infer]`. Moonlight holds the press for
  100 ms or 20 px (`A/binding/input/touch/AbsoluteTouchContext.java:66-67`) `[code]`. That delay is
  too long for us. Try sending *movement* at once and holding only the *button* for 30-40 ms.
  Prove it by counting stray clicks in 50 two-finger scrolls, and by timing click latency.
- **Pen and touch.** Moonlight sends pressure, tilt, hover, contact size and tool
  (`A/Game.java:1540-1720`). Apollo injects them through Windows synthetic pointers and repeats the
  state every 50 ms, because Windows otherwise cancels it (`P/platform/windows/input.cpp:690-845`)
  `[code]`. We inject a mouse only. The API needs Windows 10 1809. This is the one large feature
  worth taking, for drawing. Design it from Microsoft's docs **(L)**. Drawing needs every sample, so
  it must bypass move merging. Prove it with a pressure ramp and sample count in a test window.

### 13. Virtual display faster than the stream

- Apollo has a "Double Refresh Rate" option (`P/process.cpp:287`) `[code]`. Its owner says Windows
  sometimes takes two frame intervals to capture one frame (issue #956) `[docs]`, without figures.
- We tried 120 Hz virtual displays on the *Mac*, and the log closes that. I found no Windows result.
- **Prove it:** after item 7, set the Windows virtual display to 120 Hz, still send 60, and compare
  present-to-acquire delay and GPU load. Drop it if the first does not move.

### 14. SPS buffering hints

- Moonlight rewrites the SPS to state no reordering and a small decode buffer
  (`A/binding/video/MediaCodecDecoderRenderer.java:1474-1517`); Sunshine's NVENC also emits the
  restriction flag `[code]`. We emit none and pass the SPS through `[code]`.
- Our Qualcomm key may already hide the effect. Set it in NVENC, not by rewriting bytes, and compare
  `decodeUs` on the current tablet. It matters more for tablets without a Qualcomm decoder.

### 15. Field diagnosis

- Moonlight shows RTT variance, drops by network and by jitter, and host time `[code]`. Our overlay
  shows one RTT and one decode number (`T/MainActivity.kt:1337`) `[code]`. Add RTT spread, longest gap
  between arrivals, and a stall count, so a bad-Wi-Fi report can be read without a trace.

## Bad Wi-Fi: what the evidence says

- **UDP with FEC.** Defaults are 20% parity and at least 2 parity packets per block
  (`S/config.cpp:821`, `M/SdpGenerator.c:303`) `[code]`. FEC repairs isolated loss with no round
  trip. A radio stall delays UDP and TCP alike, and our lossless regions need every byte `[infer]`.
  Look at retransmits from item 5 first. Only if tails match retransmits, and not gaps in arrival, is
  a UDP video path worth a prototype.
- **Bitrate adaptation.** They have none: the client's rate is fixed for the session, and loss
  reports are only logged (`M/SdpGenerator.c:238-248`, `S/stream.cpp:1224`) `[code]`. Ours is ahead.
- **Things outside the app.** Users and a contributor report that Apple's AWDL (AirDrop) causes
  jitter, and that Wi-Fi channel 149 or 44 helps (qt #1427, #159). A maintainer ties drops to Wi-Fi
  scans by a location service (qt #752) `[docs]`. Worth a line in our user docs, after one test:
  120 s of idle ping with AWDL up and down.
- **USB.** `adb` forwarding adds a userspace relay, and we have seen receive stalls of 25-30 ms
  about twice a second (`docs/benchmarks.md`, step 6a) `[ours]`. USB tethering avoids the relay; one
  user says it works well (android #362), with no numbers `[docs]`. Our host would treat the link as
  Wi-Fi, because only loopback counts as USB. Prove it with a raw 25 KB / 60 Hz echo over both paths.
  Android accessory mode was not studied enough to recommend.

## Where Sidetab is already better

- **Lossless text.** Exact regions and exact stills. Their static picture stays a video frame.
- **Measuring.** Frame-by-frame presented times, a flight recorder, a seeded lab with paired
  comparison, and glass tests. Their figures exclude input and the display, and their "network
  latency" is the control channel's RTT, not video delay (`M/ControlStream.c:1519`) `[code]`.
- **Never flooding the tablet.** Presentation acks stop a standing queue at the source.
- **Skip before encode.** Their loss recovery (reference invalidation) repairs broken chains
  (`S/nvenc/nvenc_base.cpp:799-831`). Ours never break, since we drop before encoding `[code]`.
- **Client-drawn cursor.** They keep the host cursor in the video. Ours costs one network hop. The
  Windows engine also appears to support it now (`engine/session_pipeline.blood:708`,
  `W/input.cpp:127,231`) `[code]`; `docs/protocol.md` still says it does not. Check on a device, then
  correct that page.
- **Link-aware rate,** NVIDIA maximum-performance profile, unbuffered touch and two-axis scroll.

## What does not fit

| Their choice | Why not for us |
|---|---|
| HEVC, AV1, HDR, 10-bit | The target tablet's HEVC dropped frames in our tests and AV1 is software only (`docs/research-log.md:40-43`). We capture 8-bit and have no HDR path; it would add bandwidth, not smoothness `[infer]`. |
| 4:4:4 and full-range video | They improve moving text. Our lossless regions already give exact text, and 4:4:4 H.264 needs decoder support that tablets rarely have `[infer]`. |
| Windows Graphics Capture | Not their default either. PR #4424 claims lower latency but gives no numbers. Revisit only if item 7 shows Desktop Duplication is late. |
| Realtime GPU priority | Their default, but their own docs warn of NVENC freezes near full VRAM. We use HIGH. Keep it. |
| Reference invalidation, intra refresh | They repair packet loss. We have none after encode. |
| More slices per frame | They serve software and multi-core decoding. Ours is a hardware decoder that takes whole frames `[infer]`. |
| Hybrid-GPU hooks | They hook a system DLL so capture works on laptops with two GPUs (`S/platform/windows/display_base.cpp:445-484`). Too fragile. We already pick the adapter that owns the output (`W/capture.cpp:882`). |
| Bundled virtual display changes | Apollo uses its own driver. Changing ours gives no known latency gain. |
| Decoder straight to a video layer | Our docs rejected it: it breaks the single canvas, and does not move the 16-18 ms floor. |
| ENet itself, gamepad, relative mouse | They serve a game stream over UDP. The separate control path is worth taking: idea B. |
| Scroll inertia | They have none. It would be our own design. |

AMD and Intel: Sunshine runs AMF at ultra-low latency with latency-bound VBR and VBAQ
(`S/config.cpp:743-756`), and sets a "display remoting" scenario on the Media Foundation path it uses
for Qualcomm PCs (`S/video.cpp:1284-1291`) `[code]`. We set no scenario on our own Media Foundation
fallback. It is a small trial for whoever has AMD or Intel hardware.

## Suggested order

1. Merge `port/latency-lab` and `port/control-path`, so the baseline is clean.
2. Items 1 and 2: small, separate, each with its own comparison.
3. Add the measurements in items 5, 7 and 9 before changing any behaviour there.
4. Item 4 against READY, then item 3. Both touch the ack slots, so never test them together.
5. Item 6 on real Wi-Fi, then items 8, 10 and 11.

## Limits of this report

- Everything about their projects is from reading. No side-by-side latency exists, so "better" above
  means design, not a measured race.
- Issue and pull-request claims are repeated as claims. The issue search was not exhaustive.
- Not studied in depth: Intel Quick Sync options, Android accessory mode, `libvirtualhid` (Sunshine's
  new input layer), and Apollo's display driver.
- Sidetab statements are for `75f967d`. Unmerged branches were checked only where named.
