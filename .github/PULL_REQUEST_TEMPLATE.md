## What changed

<!-- One or two sentences. What does this do, and why? -->

## Why

<!-- The problem this solves. Link the issue if there is one. -->

Closes #

## How it was tested

<!-- Commands, devices, and what you saw. "Not tested" is an acceptable answer. -->

- [ ] `blood check && blood test --release` (if shared code, engine or panel changed)
- [ ] `BLOOD_TARGET=x86_64-pc-windows-msvc blood check` (if the Windows target changed)
- [ ] `./scripts/build-mac.sh --no-install` (if the Mac app changed)
- [ ] `./scripts/build-windows.sh` (if the Windows app changed)
- [ ] `./gradlew testDebugUnitTest assembleDebug` in `android/` (if the tablet app changed)
- [ ] Tested with a tablet over USB
- [ ] Tested with a tablet over Wi-Fi
- [ ] Not tested on hardware

## Screenshots

<!-- For UI changes, a headless snapshot or a photo of the tablet. Remove if not applicable. -->

## Checklist

- [ ] The change is focused and does not include unrelated formatting.
- [ ] The wire or control protocol changed → `docs/protocol.md` and both sides are updated.
- [ ] The architecture changed → `docs/architecture.md` is updated.
- [ ] New or changed behavior has a test that fails without the change, where practical.
- [ ] No secrets, personal data, build output or `dist/` files are included.
