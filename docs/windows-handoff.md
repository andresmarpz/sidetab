# Windows brief: make Sidetab as fast as it can be on this PC

You take over the Windows side from a thread on the owner's Mac. The port to Blood is finished and works on this PC
(RTX 2070 SUPER, Windows 11, tablet over USB). Now find and prove speed improvements on the real hardware, which the Mac
could never measure.

**Goal, in the owner's words:** streaming and control should "feel smooth", with "high perf, low latency, high quality".
Mainly Windows. The app window matters less for now.

Judge in this order: delay from a change on the PC to light on the tablet (typical and slowest 5%), late or dropped
frames, touch and pointer delay, exact pixels when the picture is still, then CPU, GPU and memory.

## Set up once

Blood has no Windows release yet, so build in WSL and run and measure in Windows. Tested on a clean Ubuntu 24.04.

1. In Windows: Git, GitHub CLI and Python 3.12. `wsl --install -d Ubuntu-24.04` needs administrator rights and a restart:
   ask the owner. So does `gh auth login`: ask the owner to sign in, never handle the password or token yourself.
2. Clone to `C:\dev\sidetab`, branch `blood-port`, then `git switch -c windows-perf` (or continue it if it exists).
3. In WSL, from `/mnt/c/dev/sidetab`:

   ```bash
   sudo apt-get update && sudo apt-get install -y curl git unzip zip python3 python3-venv clang-19 lld-19 llvm-19
   ./scripts/install-blood.sh && ./scripts/install-xwin.sh
   export PATH="$HOME/.local/bin:$HOME/.blood/bin:$PATH"
   source scripts/windows-sdk.sh && blood pkg fetch
   ```

4. In Windows: `python -m pip install cryptography zstandard lz4 av pillow`.
5. The original Rust engine and a ready benchmark, both to compare with:
   `gh run download 51509000541 --repo andresmarpz/sidetab -n package -D C:\dev\sidetab-bench`
   (the zip's SHA-256 is `c49a7ef470188ba77476ea34845e97da95dfd3a3238062f19449b4a5973c5535`). The original engine is
   `engines\sidetab-engine-old.exe` inside it. Keep a copy: GitHub deletes the file in March 2027.

## The loop

| Step | Command |
|---|---|
| Build the engine (WSL) | `cd engine && blood build engine.main --release --opt s --lto full --target x86_64-pc-windows-msvc -o ../build/sidetab-engine.exe` |
| Check the code (WSL) | `blood check && blood test core --release` |
| Every stream mode (Windows) | `python tools/dev.py streams --engine build/sidetab-engine.exe --parallel 1` |
| Tiles, exact pixels, moves (Windows) | `python tools/pc_bench/copy_part.py --engine build/sidetab-engine.exe` |
| Pointer (Windows) | `python tools/cursor_check.py --engine build/sidetab-engine.exe --port 7963` |
| Complete app (WSL) | `./scripts/build-windows.sh`, after copying the installed `sidetab.apk` to `dist/` |
| Complete benchmark (WSL) | `./scripts/build-windows-bench.sh --old-engine <original engine>` |

- On Linux one core test fails for a known reason (`the task pool has room for every blocking loop`), and the engine tests
  do not link. Both pass on the Mac. `./dev` is for the Mac and does not work here yet.
- To try an engine with the tablet, quit Sidetab from its tray icon and replace `sidetab-engine.exe` in
  `%LOCALAPPDATA%\Programs\Sidetab`. Keep the working one beside it.
- Never run two builds or two measurements at once. WSL uses the CPU: run `wsl --shutdown` before measuring.

## Do this first

1. **Run the ready benchmark** (8 to 10 minutes, nobody touches the PC, Sidetab closed). Read it with
   `python tools/read_windows_bench.py <sidetab-benchmark-result.zip>`. It decides:
   - the capture variant;
   - thread priorities or MMCSS. Then remove the loser's code (`SIDETAB_THREAD_ROLE`);
   - tiles, exact pixels, or exact pixels with moves (`REGIONS_DEFAULT` in `core/settings.blood`, `SIDETAB_REGION_COPY=1`).
     It covers scrolling and dragging only, so measure typing and video too before you change that default.
2. **Make `python tools/dev.py bench` work on Windows.** It runs two engines side by side on a simulated tablet and says
   better, worse or same. It needs `.exe` names and a way to take a prebuilt baseline. Use
   `SIDETAB_FAKE_GPU_FRAMES=1`, so that NVENC does the encoding. Use the engine of the commit you start from as a fixed
   baseline, so progress adds up. Compare the original engine now and then as well.
   Test the tool with the same engine on both sides: it must say "same".
3. **Measure the real path.** The Mac tablet harness does not run here. The engine's `[perf]` line has the times of real
   capture, encoding and acknowledgement (`docs/windows.md`). Build the smallest tool that makes a repeatable moving test
   window on the tablet's display and compares two engines, interleaved, at least 5 runs each.

## Leads, best first

- **NVENC ran at 121-125 frames a second** in the first real session, on one 1200x800 session. The tablet's display was
  set to 60 Hz. Find out whether frames are encoded twice or the source really runs at 120.
- Five NVENC sessions are open. Four tiles plus one scaled stream explain the number, but not yet the need for all of
  them.
- Moves for scrolling and dragging: 10 to 20 ms less delay in the Mac simulator. Never measured on a real Windows GPU.
- Time from desktop present to encoder: waits, copies between devices, locks, thread wake-ups.
- Slow Wi-Fi: the link meter does not go below 8 Mbit/s and the video target not below 6, so a 5 Mbit/s link overflows.
- One check failed once on a slow GitHub machine: with tiles, the time inside a picture was 10 ms older than its label.
  If it happens here, it is a bug.

Dead already, do not repeat: `port/win-backlog`, polling the pointer every 1 ms, a cross-device `ID3D11Fence`, more than 3
unacknowledged frames, a separate region worker. The numbers are in `docs/research-log.md`.

## How to work

- One idea at a time: say what you expect, measure before and after, keep it only when it is clearly better and nothing
  else got worse. Undo the rest. "Same" means undo, unless the code got simpler.
- Every experiment gets an entry in `docs/research-log.md`: hypothesis, numbers, verdict.
- One commit for each kept change, pushed to `windows-perf`. Do not push to `blood-port` or `main`, do not tag or release.
  The Mac merges, because shared engine code must also pass its tests and speed comparison there.
- Moonlight and Sunshine are GPL: ideas only, no code.
- Keep going without asking which idea is next. Tell the owner about results in short, plain sentences: what got better,
  what got worse, what is not proven. When three different ideas in a row bring nothing, report and ask.

## Never

- Uninstall or clear the tablet app, or install one built here. It must be signed with a key that is only on the Mac.
  When an idea needs a change in the tablet app, write it down for the Mac.
- Send `%APPDATA%\Sidetab` anywhere: it holds private pairing keys.
- Change drivers, firewall, registry or power settings without the owner's yes.
- Move the mouse, open windows or run a benchmark while the owner uses the PC. Ask once for a free period.
