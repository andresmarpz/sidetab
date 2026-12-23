# Flight recorder viewer — implementation spec

Build `tools/flight/flight.py`: one self-contained Python 3.9+ script, **stdlib only** (no numpy,
no pandas, no pip). Executable (`#!/usr/bin/env python3`, chmod +x). It also gets a tiny wrapper
`tools/flight/flight` (bash: `exec python3 "$(dirname "$0")/flight.py" "$@"`).

## Input data

The Sidetab engine writes JSONL recordings to `~/Library/Logs/Sidetab/flight/flight-YYYYMMDD-HHMMSS.jsonl`
(rotated at 20 MB; older files may be deleted). One JSON object per line, key `t` is the type.
Lines may be truncated at the end of a file (engine killed) — skip lines that fail to parse.
Unknown types and unknown keys must be ignored. All `*Us` host values are microseconds on the
Mac's monotonic clock (uptime). `tablet*` values are microseconds on the tablet's clock.

Line types (fields you need):

| t | fields | meaning |
| --- | --- | --- |
| `rec` | tsUs, event ("open"/"off") | recorder file opened/closed |
| `clock` | tsUs, wallMs | wall clock (ms since epoch) at host time tsUs. Every 10 s and at file open. Map host µs → wall time with the nearest clock line: `wallMs + (us - tsUs)/1000`. |
| `hello` | tsUs, transport, widthPx, heightPx, tilesX, tilesY, fps, displayHz, adaptive, hybrid, dynamic, rungs (["1632x1088",...]), present ("front"/"queue"), tabMax, tabUp, encMax, latMax (µs) | stream/pipeline config; re-emitted on settings change. `displayHz` is the virtual display and capture rate, `adaptive` says a rate governor is pacing captures |
| `app` | tsUs, name, bundle | frontmost Mac app changed |
| `mark` | tsUs, wallMs, text | user marker |
| `cap` | ptsUs, dispUs, cbUs | SCK capture: frame pts, composite (display) time, callback time |
| `dec` | tsUs (drain time), capUs, scPtsUs, nRects, area (sum of dirty rect areas / canvas, may exceed 1), bb (bounding box fraction), box ([x,y,w,h] or null), full (bool: a single rect ≥95% of canvas), unk (bool: SCK gave no dirty rects → unknown), p (tiles touched), a (64px-block coverage 0..1), cls (0-3), rep ("n","s0","s1","s2"), why (policy reason), blBytes, pN ([tab,enc,lat] µs predictions for native, or null), pS ([[tab,enc,lat] per rung]), wire, skips, blBad | one per policy decision (hybrid only) |
| `switch` | tsUs, from, to, reason | representation changed (rep labels as above) |
| `rung` | tsUs, rung, why ("link"/"skips"/"backlog"/"up") | the Wi-Fi region video rung changed (spec 05 §5.5) |
| `sent` | pts, scPtsUs, capUs, encStartUs, cutDoneUs, encDoneUs, sendStartUs, sendDoneUs, bytes, wireBytes, dirtyBytes, mask, key, blFrames, blBytes, rep (optional; "s0".. for scaled; "r" for a lossless region; native lines may have no rep, or rep "n"), scaleUs (optional) | a frame/tile set handed to the socket |
| `region` | pts, capUs, rate, refresh, rects, blocksL, blocksV, blocksS, rawBytes, compBytes, diffUs, packUs, compUs, codec, why ("capture"/"settle"/"refresh"); with COPY negotiated also copies, copyPx, shift (null or [dx,dy]), detectUs, verifies, segs | one line per REGION queued (lossless region path). The copy fields are absent when that frame's change was too small to run detection; `rate` is 120 in fast mode, 60 in slow |
| `link` | tsUs, linkMbps, sampleMbps (or null), goodputMbps, capMbps, rttMs, minRttMs, videoMbps, regionMbps, rateMbps, tokens, encMbps, backlogLimit, overflow, overflowBytes, settleBlocks | once per second while streaming on Wi-Fi; counts are since the previous line. `goodputMbps` is the last four windows of delivered bytes, `capMbps` is the estimate's growth cap (1.5× the best goodput, spec 06 R4b) |
| `rate` | tsUs, mode ("fast"/"slow"), why ("hot"/"video"/"area"/"copy"/"quiet"), decimated | the capture rate governor changed mode (only while `hello.adaptive`); `decimated` is the running total of deferred captures |
| `pres` | pts, ackRecvUs, tabPresentUs, tabRecvFirstUs, recvSpanUs, inputWaitUs, decodeUs, presentHoldUs, inc, key, late, flags, tilesPres, tilesExp, inFlight | tablet presented frame `pts` (tablet clock for tab* fields); `flags` bit 7 = shown by a front-buffer copy |
| `sync` | hostSendUs, tabletUs, hostRecvUs, rttUs | clock sync sample (about 1/s) |
| `ping` | tsUs, rttMs | |
| `skip` | tsUs, reason, count | frames skipped before encode |
| `drop` | tsUs, pts, reason | |
| `keyframe` | tsUs, pts, reason, bytes | |
| `still` | tsUs, pts, rects, bytes | lossless still PNGs sent |
| `cur` | tsUs, ph ("move"/"away"), n, x, y | Mac cursor moved on the Sidetab display (bucketed: ≤1 line/100 ms, n = moves since last line; x,y normalized 0..1) |
| `touch` | tsUs, ph ("down","up","move","scroll","right"), n, x, y | tablet touch input (moves/scroll bucketed like cur; for scroll x,y are deltas in px) |

### Clock mapping (tablet → host)
For each sync line: `offset = tabletUs - (hostSendUs + hostRecvUs)/2`. Use only good samples:
within a 60 s sliding window around the frame, take samples whose rttUs is within the lowest 25%
(at least 1), and use the median offset. Simpler acceptable implementation: split the recording
into 30 s buckets, per bucket compute that median from samples in [bucket-30s, bucket+60s];
`hostUs = tabletUs - offset`. If no sync samples, tablet-side mapped stages are null.

### Joining a frame
Key: `sent.pts` == `pres.pts`. `sent.scPtsUs` == `cap.ptsUs` == `dec.scPtsUs`. A pts can appear in
more than one `pres` (incomplete sets) — use the first. Keep frames without `pres` (count them as
"not presented").

Per-frame stages (ms, null when an input is missing):
- `capLag` = cap.cbUs − cap.dispUs
- `queue` = dec.tsUs − dec.capUs (capture callback → drain on engine queue)
- `cut` = sent.cutDoneUs − sent.encStartUs (tiles only; 0 for scaled)
- `scale` = sent.scaleUs/1000 (scaled only)
- `encode` = sent.encDoneUs − sent.cutDoneUs
- `send` = sent.sendDoneUs − sent.encDoneUs
- `wire` = map(pres.tabRecvFirstUs) − sent.sendStartUs
- `recvSpan` = pres.recvSpanUs, `inputWait` = pres.inputWaitUs, `decode` = pres.decodeUs, `composite` = pres.presentHoldUs (all /1000)
- `e2e` = map(pres.tabPresentUs) − sent.capUs
- `glass` = map(pres.tabPresentUs) − cap.dispUs (if no cap line, null). For a front frame (`flags` bit 7)
  `tabPresentUs` is the GPU-fence completion, so `glass` is `glass*`: the same formula plus half a refresh
  period (the average wait to the middle of the panel).
- `rep` = sent.rep or "n" when missing; `bytes`, `key`, `blBytes` from sent. For `rep:"r"`, `encode` is `encDoneUs - cutDoneUs` like every other rep; since 2026-12-23 that covers diff, pack, compress and message build, and older recordings still parse (their `encode` only covered pack and compress). `decode` is the ACK's `decodeUs`.
Discard stage values that are negative by more than 2 ms or > 5000 ms (clock glitch) by setting them null.

## CLI

```
flight on | off | status         # send "record on|off|status" to the engine socket and print the JSON reply
flight mark <text...>            # send "mark <text>" (prints "marked")
flight files                     # list recordings with size and time range (wall clock)
flight summary [RANGE] [--file F ...]
flight view    [RANGE] [--file F ...] [-o out.html] [--open]
flight frames  [RANGE] [--file F ...] [--csv]   # per-frame joined table (TSV or CSV) for ad-hoc analysis
```
Socket: AF_UNIX stream at `~/Library/Application Support/Sidetab/telemetry.sock`. Commands are
newline-terminated. For `status/on/off` read one line reply with a 2 s timeout. If connect fails,
print a clear error ("engine not running?"). Note: connecting a socket client makes the engine
start per-frame tablet reports; that is fine.

RANGE options (all optional; default = last 10 minutes of recorded data):
- `--last 5m` (s/m/h units), relative to the end of the data
- `--from HH:MM[:SS]` `--to HH:MM[:SS]` local wall time, today (or date of the recording; accept `YYYY-MM-DD HH:MM[:SS]` too)
- `--around HH:MM:SS --window 30s` (centered)
- `--mark TEXT` : centered on the latest mark whose text contains TEXT, window default ±30 s
Files: by default read all `flight-*.jsonl` in the folder whose time range overlaps (use file mtime and the
name's start time to skip irrelevant files; then filter lines by time). `--file` overrides (globs ok),
and may point to any JSONL with these line types (e.g. old recordings without `clock` lines:
then assume the last line's wall time is the file mtime and map host µs relative to the max tsUs seen).

## `summary` output (plain text, stable format, ≤ ~60 lines)
1. Range (wall clock), duration, files, transport/stream from latest hello.
2. Presented fps: overall (presented frames / duration of active periods) and p50/p5 of per-second presented counts over seconds with ≥1 frame.
   Then a `rates:` line: governor switches/min and the share of the range spent in fast and slow
   (when `hello.adaptive`), and `capture interval p50/p95` per mode from consecutive `cap` lines.
3. Stage table: rows = stages above in order capLag, queue, cut, scale, encode, send, wire, recvSpan, inputWait, decode, composite, e2e, glass; columns = n, p50, p95, max — computed overall and per rep (n, s0, s1, s2, r) as separate column groups (or separate small tables). When both present modes appear, add `front` and `queue` column groups so their glass can be compared.
4. Rep share: % of sent frames per rep. Bytes per frame p50/p95 per rep. Skips by reason, drops, keyframes by reason, stills bytes.
5. Link (when `link` lines exist): L p10/p50, rtt p50, overflow per minute, max `blBytes`, and settle convergence (from the last video frame before a settle to that settle's pts).
6. Switches: total, per minute, count by `from→to (reason)`.
7. **Suspicious switches**: for each `switch` whose `to` is scaled (s*), classify the context in the
   500 ms before it (dec lines): 
   - `still`: no dec lines other than ones with nRects==0? — define precisely: a window is *still* if no `touch` line and no `cur` line within ±500 ms AND the dec lines in the previous 500 ms number ≤ 3;
   - `cursor-only`: ≥1 `cur` line within ±300 ms, no `touch` within ±500 ms;
   - `touch`: a touch line within ±500 ms;
   - `content`: otherwise.
   Print counts by class, and for each switch to scaled print one line: wall time, from→to, reason,
   class, and the triggering dec's fields (nRects, area, bb, full, unk, p, a, cls, pN, pS[chosen]).
   Also print a histogram of dec input kinds over the whole range: count of dec lines with unk=true, full=true,
   area≥0.5, else small; and the same split restricted to dec lines that chose a scaled rep.
8. Context: app activations (time + name), marks (time + text), touch/cursor active seconds.

## `view` output: one self-contained HTML file
No external resources (no CDN). Inline CSS + JS, data embedded as JSON. Use `<canvas>` or inline
SVG drawn by small hand-written JS. Default output `~/Library/Logs/Sidetab/flight/view-<start>.html`;
`--open` runs `open` on it. Works in light and dark (prefers-color-scheme). Must stay usable for
30 min of data at 60 fps (~100k frames): aggregate in Python into time buckets where noted, and pass
per-frame arrays only as compact column arrays (round to 0.1 ms).

Shared x axis = wall time over the range; a zoom (drag to select a range on any track, double-click to reset)
and a hover crosshair that shows a tooltip with the values of all tracks at that time. Tracks, top to bottom:
1. **Markers & apps**: vertical lines with labels for marks; app name segments as a colored band.
2. **Presented fps** per 1 s bucket (line), with a dashed 60 line.
3. **Glass latency** p50 and p95 per 250 ms bucket (two lines), also e2e p50 faint.
4. **Stage breakdown**: stacked area/bars per 250 ms bucket of the mean of each stage for presented frames: capLag, queue, cut+scale, encode, send, wire, decode, composite (inputWait+recvSpan as "tablet wait"). Legend.
5. **Rep band**: per frame (or per 100 ms bucket: majority rep) colored band: n = green, s0 = blue, s1 = amber, s2 = red. Switch events drawn as ticks; hovering shows from→to and reason.
6. **Dirty input**: per dec line, area (0..1, plotted as line/points) plus markers for unk=true (purple dot) and full=true (red dot); p (tiles) as a secondary faint step line.
7. **Activity**: cursor moves (bar height = n per bucket), touch (different color; down/up as ticks), scroll.
8. **Network**: backlog bytes (sent.blBytes), ping rtt, skips (ticks by reason), keyframes (ticks), drops.
Header shows the summary's key numbers (fps, glass p50/p95, switch count, suspicious switch counts).

## Quality bar
- Single file, readable functions, no dead code. Parse each file once, streaming line by line.
- Test with the real recordings in `~/Library/Logs/Sidetab/flight/` if present, and with the older
  socket capture `~/Library/Logs/Sidetab/flight/flight-*.jsonl` (no clock lines, no dec lines) — it must not crash.
- Add `tools/flight/test_flight.py` (unittest, stdlib) with a small synthetic JSONL fixture generated in the test
  that checks: clock mapping, frame join + stage math, range parsing, switch classification (one still,
  one cursor-only, one touch case), and that `view` writes an HTML file containing the embedded data.
- Also write `tools/flight/README.md` (short: how to turn on, mark, view, summary; line format table can link to SPEC.md).
- Do not modify anything outside `tools/flight/`. Do not commit; the reviewer commits.
