<p align="center">
  <img src="docs/images/sidetab.png" width="100%" alt="Sidetab — one desktop across a Mac and an Android tablet">
</p>

<p align="center">
  <strong>Use your Android tablet as a second Mac display over Wi-Fi or USB.</strong>
</p>

<p align="center">
  <a href="https://github.com/andresmarpz/sidetab/releases/latest/download/Sidetab-macos-arm64.zip"><strong>Download for Mac</strong></a>
  &nbsp; · &nbsp;
  <a href="https://github.com/andresmarpz/sidetab/releases/latest/download/Sidetab-android.apk"><strong>Download Android APK</strong></a>
</p>

## Set up Sidetab

You need an Apple silicon Mac with macOS 14 or later and a tablet with Android 8 or later and hardware H.264 decoding.

1. **On your Mac**, unzip Sidetab, move it to Applications and open it. Allow **Screen Recording** for video and **Accessibility** for touch. Quit and reopen Sidetab.
2. **On your tablet**, scan the download code with the tablet’s camera or use the APK link above. Open the APK, allow installation if prompted and start Sidetab.
3. **For Wi-Fi**, connect both devices to the same network. Choose **Wi-Fi** on your Mac. On the tablet, tap **Scan QR code** in Sidetab and scan the pairing code on your Mac.

<details>
<summary>Connect over USB instead</summary>

1. Install [Android Platform Tools](https://developer.android.com/tools/releases/platform-tools) on your Mac and choose **USB** in Sidetab.
2. On the tablet, tap **Build number** seven times under **Settings → About tablet**, then enable **USB debugging** in **Developer options**.
3. Connect a USB data cable. Authorize your Mac on the tablet, then approve the tablet in Sidetab on your Mac.

</details>

<details>
<summary>macOS blocked the first launch?</summary>

The Mac build is ad-hoc signed and not notarized. After trying to open it, go to **System Settings → Privacy & Security** and choose **Open Anyway** for Sidetab.

</details>

## Arrange your displays

On your Mac, go to **System Settings → Displays → Arrange**. Drag the tablet to match its position on your desk, then drag a window across that edge.

On the tablet, tap to click, press and hold to right-click, or scroll with two fingers.

## Build from source

See [Contributing](CONTRIBUTING.md#development-setup) for Mac and Android builds. The [experimental Windows host](windows/TESTING.md) is available as source only.

[How it works](docs/architecture.md) · [Release notes](https://github.com/andresmarpz/sidetab/releases/latest) · [Security](SECURITY.md) · [MIT license](LICENSE)
