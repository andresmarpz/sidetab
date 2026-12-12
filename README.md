<p align="center">
  <img src="docs/images/sidetab.png" width="100%" alt="Sidetab — a Mac desktop extending onto an Android tablet">
</p>

<h1 align="center">Turn your Android tablet into a second screen</h1>

<p align="center">
  <a href="https://github.com/andresmarpz/sidetab/releases/latest/download/Sidetab-macos-arm64.zip"><strong>Download for Mac</strong></a> ·
  <a href="https://github.com/andresmarpz/sidetab/releases/latest/download/Sidetab-android.apk"><strong>Download Android APK</strong></a> ·
  <a href="windows/">Windows source</a>
</p>

Drag a window onto your tablet and keep working on your Mac. Sidetab extends your desktop over Wi-Fi or USB, so each screen can show something different. No account or subscription.

## Get connected

1. **On your Mac** (Apple silicon, macOS 14+), unzip Sidetab and move it to Applications. Grant **Screen Recording** for video and **Accessibility** for touch, then quit and reopen the app.
2. **On your tablet** (Android 8+ with hardware H.264 decoding), open the APK and allow installation from that source.
3. **On the same Wi-Fi network**, open Sidetab on both devices. Tap **Scan QR code** on the tablet and scan the pairing code on your Mac.

In **System Settings → Displays → Arrange**, put the tablet on the side where it sits on your desk. Move the pointer across that edge, or touch the screen directly. Tap to click, hold to right-click and scroll with two fingers.

<details>
<summary>Connect with a USB cable</summary>

Install [Android Platform Tools](https://developer.android.com/tools/releases/platform-tools) on your Mac for `adb`. On the tablet, tap **Build number** seven times under **Settings → About tablet**, then turn on **USB debugging** in **Developer options**. Connect a USB data cable and approve your Mac on the tablet. When Sidetab asks, approve the tablet on your Mac.

</details>

<details>
<summary>macOS blocked the first launch</summary>

The Mac build is ad-hoc signed and not notarized. After trying to open it, go to **System Settings → Privacy & Security** and choose **Open Anyway** for Sidetab.

</details>

## Build from source

See [Contributing](CONTRIBUTING.md) for prerequisites. From the repository root:

```sh
./scripts/build-android.sh          # dist/sidetab.apk
./scripts/build-mac.sh --no-install # dist/Sidetab.app
```

The [Windows host](windows/) is experimental and available as source only. Build it with [scripts/build-windows.ps1](scripts/build-windows.ps1) and follow the [Windows setup checklist](windows/TESTING.md).

[How it works](docs/architecture.md) · [Release notes](https://github.com/andresmarpz/sidetab/releases/latest) · [Security](SECURITY.md) · [MIT license](LICENSE)
