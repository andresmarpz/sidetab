# present-lab

Standalone research APK that measures how long Sidetab's picture takes to reach the tablet panel,
comparing the normal double-buffered EGL path with Android front-buffer (single-buffer) rendering,
and how much a texture upload costs on the same GPU.

Not part of the app build. Build it with:

```sh
./research/present-lab/build.sh
```

That writes `research/present-lab/dist/presentlab.apk` (debug, application id
`com.andresmarpz.sidetab.presentlab`).

## Modes

One Activity, landscape, immersive, keep screen on, highest refresh rate display mode at the
current resolution. It draws into a single full-screen `SurfaceView` from its own render thread
(`THREAD_PRIORITY_URGENT_DISPLAY`, GLES 3.0, `eglSwapInterval(display, 0)`). Content per frame: dark
gray clear, a 400x400 square alternating white/black, and a 60 px green bar at the top whose width
is `frame mod 64`, so frames stay distinguishable on camera.

Each frame is signalled by the producer (a 60 Hz timer with 0-2 ms jitter, or touch input) and
drawn immediately, never on the next vsync. Per frame it records `signalledAt`, draw start, swap
start, swap return, and the time the GPU fence signals. Every 5 s it logs one `PresentLab` line with
the refresh rate, the frame count, p50/p95 of signal->drawStart, draw commands, drawStart->swapReturn,
signal->gpuDone and swap duration, plus the p50 of the frame's phase after the last Choreographer
vsync (`(gpuDone - lastVsync) mod vsyncPeriod`).

- `mode=double`: normal EGL window surface, `eglSwapInterval(display, 0)`, and
  `eglPresentationTimeANDROID(System.nanoTime())` before each swap. This is what production does.
  The queue delay up to the compositor's own deadline shows up in `signal->gpuDone`.
- `mode=single`: picks an EGL config that lists `EGL_MUTABLE_RENDER_BUFFER_BIT_KHR`, then sets
  `EGL_RENDER_BUFFER = EGL_SINGLE_BUFFER` and `EGL_FRONT_BUFFER_AUTO_REFRESH_ANDROID = EGL_TRUE`.
  The switch applies at the next swap, so it draws and swaps once, then logs the render buffer it
  actually got (`SINGLE_BUFFER` or `BACK_BUFFER`). Each frame is draw, `glFlush`, then
  `eglSwapBuffers` (a flush in single-buffer mode; its duration is logged per frame at debug level).
  Front-buffer rendering writes the buffer being scanned out, so the frame should reach the panel
  with only the GPU pipeline delay. Devices without the mutable-render-buffer config fall back to
  double buffering; the `render buffer =` line says which one ran.
- `mode=upload`: a timing-only benchmark on the same surface. It allocates one 2400x1600 RGBA8
  texture, then for each rect size (64x64, 256x256, 600x400, 1200x800, 2400x1600) times 50 reps of
  `glTexSubImage2D` + one textured quad + `glFinish`, first from a direct `ByteBuffer` and then
  through a `GL_PIXEL_UNPACK_BUFFER` (`glMapBufferRange` write, unmap, offset-0 upload). It logs
  p50/p95 ms and MB/s per path and size, then a 50-rep full-screen draw of the 2400x1600 texture,
  then `upload done`.

`trigger=timer` (default) drives `double` and `single`. `trigger=touch` calls
`requestUnbufferedDispatch` on touch down and signals a frame on down and every move; the 400x400
square is then always white at the touch point on a black screen, which a camera can time.

## Running it (tablet time required)

From the repo root, with the tablet attached:

```sh
adb install -r research/present-lab/dist/presentlab.apk
adb shell am start -n com.andresmarpz.sidetab.presentlab/.MainActivity --es mode double
adb logcat -s PresentLab
```

Capture the SurfaceFlinger layer name in a second shell while the app runs:

```sh
adb shell dumpsys SurfaceFlinger --list | grep presentlab
adb shell dumpsys SurfaceFlinger --latency '<the SurfaceView BLAST layer name from the list>'
```

The layer name looks like
`SurfaceView[com.andresmarpz.sidetab.presentlab/com.andresmarpz.sidetab.presentlab.MainActivity](BLAST)#0`;
quote it. Clear old rows with `adb shell dumpsys SurfaceFlinger --latency-clear '<layer name>'`
before measuring.

Repeat with the other modes:

```sh
adb shell am force-stop com.andresmarpz.sidetab.presentlab
adb shell am start -n com.andresmarpz.sidetab.presentlab/.MainActivity --es mode single
adb shell dumpsys SurfaceFlinger --list | grep presentlab
adb shell dumpsys SurfaceFlinger --latency '<layer name>'

adb shell am start -n com.andresmarpz.sidetab.presentlab/.MainActivity --es mode upload
```

Touch trigger, for the camera measurement, in both present modes:

```sh
adb shell am start -n com.andresmarpz.sidetab.presentlab/.MainActivity --es mode double --es trigger touch
adb shell am start -n com.andresmarpz.sidetab.presentlab/.MainActivity --es mode single --es trigger touch
```

Film the tablet at 240 fps while tapping the screen. The finger touching the glass is the trigger,
the white square appearing is the draw landing on the panel; count the camera frames between the
two and divide by 240. Do it a dozen times per mode, in the same screen position, and compare
`double` against `single`.

## Reading `dumpsys SurfaceFlinger --latency`

Each buffer row holds three timestamps in nanoseconds: desiredPresent, actualPresent and
frameReady. For normal double-buffered presentation the compositor-to-panel part of the latency is
`actualPresent - frameReady` per buffer; the app-side part is what `PresentLab` logs
(`signal->gpuDone`), and for `mode=single` the swap writes straight into the scanned-out buffer, so
the SurfaceFlinger numbers alone no longer describe the delay: use the camera counts.

Expect `mode=double` rows to sit around one to two refresh periods between frameReady and
actualPresent, and `mode=single` to show fewer frames dropped at the same signal rate, because the
app never waits for a buffer to free up.
