<p align="center">
  <img src="docs/images/sidetab.png" width="100%" alt="Sidetab — one desktop across a Mac and an Android tablet">
</p>

<p align="center">
  <strong>Use your Android tablet as a second display for your Mac.</strong><br>
  Drag windows across screens over Wi-Fi or USB. No account or subscription.
</p>

<p align="center">
  <a href="https://github.com/andresmarpz/sidetab/releases/latest/download/Sidetab-macos-arm64.zip"><strong>Download for Mac</strong></a>
  &nbsp; · &nbsp;
  <a href="https://github.com/andresmarpz/sidetab/releases/latest/download/Sidetab-android.apk"><strong>Download Android APK</strong></a>
  &nbsp; · &nbsp;
  <a href="windows/">Windows source</a>
</p>

## Get connected

You’ll need an Apple silicon Mac running macOS 14 or later and an Android 8+ tablet with hardware H.264 decoding.

1. **Mac** — Unzip Sidetab, move it to Applications and open it. Allow **Screen Recording** for video and **Accessibility** for touch, then quit and reopen Sidetab.
2. **Tablet** — Open the APK, allow installs from that source and launch Sidetab.
3. **Pair** — Connect both devices to the same Wi-Fi network. Tap **Scan QR code** on the tablet and scan the pairing code on your Mac.

<details>
<summary>Prefer a USB cable?</summary>

1. Install [Android Platform Tools](https://developer.android.com/tools/releases/platform-tools) on your Mac for `adb`.
2. On the tablet, tap **Build number** seven times under **Settings → About tablet**, then enable **USB debugging** in **Developer options**.
3. Connect a USB data cable and authorize your Mac on the tablet. When Sidetab asks, approve the tablet on your Mac.

</details>

<details>
<summary>macOS blocked the first launch?</summary>

The Mac build is ad-hoc signed and not notarized. After trying to open it, go to **System Settings → Privacy & Security** and choose **Open Anyway** for Sidetab.

</details>

## Use both screens

In **System Settings → Displays → Arrange**, drag the tablet to the side where it sits on your desk. Move your pointer across that edge or drag a window onto the tablet.

You can also use touch. Tap to click, press and hold to right-click, or scroll with two fingers.

## Build from source

See [Contributing](CONTRIBUTING.md) for prerequisites. From the repository root:

```sh
./scripts/build-android.sh          # dist/sidetab.apk
./scripts/build-mac.sh --no-install # dist/Sidetab.app
```

The [Windows host](windows/) is experimental and available as source only. Build it with [scripts/build-windows.ps1](scripts/build-windows.ps1) and follow the [Windows setup checklist](windows/TESTING.md).

[How it works](docs/architecture.md) · [Release notes](https://github.com/andresmarpz/sidetab/releases/latest) · [Security](SECURITY.md) · [MIT license](LICENSE)
