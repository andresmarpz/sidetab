Sidetab PC benchmark
====================

This package measures the old Rust engine and the new Blood engine on this PC, thread
priorities against MMCSS, capture variants, lossless regions on the GPU (alone and
against tiles, with and without copy), hardware encoders and timers. It only
runs benchmark processes and writes numbers and hashes inside this folder.

How to run (3 steps)
--------------------
1. If Sidetab is running, quit it from its tray icon. The benchmark never kills it.
2. Double-click Run-Sidetab-Bench.cmd.
   If Windows SmartScreen appears, choose More info, then Run anyway.
3. Wait about 8 to 10 minutes. Close games and other heavy programs first. Twice the
   benchmark keeps all CPU cores busy on purpose for short moments, so the PC feels slow.
   Do not move the mouse or type during the capture test.
   When it finishes, send back sidetab-benchmark-result.zip in this folder.

What it does
------------
- Runs both engines on loopback only (127.0.0.1 / ::1), so Windows Firewall does not ask.
- No administrator rights, no installation, no registry writes, no autostart entry,
  no display mode changes and no NVIDIA driver profile writes. The runner sets
  SIDETAB_NO_GPU_PROFILE=1 for every engine and uses no virtual display driver.
- Keeps the display awake while it runs and restores the normal sleep behavior at the end.
- Opens one own borderless test window on the main display for the capture test. It
  animates, says so on screen before it starts, and closes itself at the end.
- Saves no screenshots and no pictures of the desktop: only timings, sizes and hashes.
- Writes results after every part. A failed part is recorded and the rest continue.
- A Windows job object ends all child processes if this console window is closed.

Files
-----
- Run-Sidetab-Bench.cmd   double-click this
- sidetab-benchmark-result.zip  created at the end (the one file to send back)
- python/                 bundled embeddable Python runtime with pinned wheels
- runner/                 benchmark runner and probe
- engines/                new Blood engine and old Rust engine
- native/                 capture, regions, encoder and timer helper

The tiles / regions / copy test feeds the engine a scripted scrolling page and a dragged
window as GPU textures, and a simulated tablet decodes and checks every picture. Its CPU
time per frame includes drawing the scripted scene, the same in all three.
