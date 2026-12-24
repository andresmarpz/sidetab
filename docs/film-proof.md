# Film proof screen

A debug-build screen to film how much sooner the front path lights the panel than the queue path.
It needs no engine. Front present must be available on the device; if it is not, the top half stays
black.

Build it with `cd android && ./gradlew assembleDebug` (signed with the release key when that key is
set up, so it installs over the app). Then, from the repo root:

```
cp android/app/build/outputs/apk/debug/app-debug.apk build/sidetab-film-debug.apk
adb install -r build/sidetab-film-debug.apk
adb shell am start -S -n com.andresmarpz.sidetab/.FilmProofActivity
```

To go back to the app, `adb install -r` the release APK.

1. Film the whole tablet at 240 fps for 10 s with both halves (FRONT on top, QUEUE below) and both counters sharp.
2. At each white flash, step frame by frame: film frames from the first white patch in FRONT to the same patch in QUEUE, times 4.17 ms, is the front gain; a counter that repeats, skips or goes back is a defect.

The halves are stacked because the panel scans along its long side, so both halves are lit at the
same point of a scan. Compare only patches in the same column. The counter is the source frame at
60 fps, not the panel refresh.
