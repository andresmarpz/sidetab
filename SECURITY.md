# Security policy

## Supported versions

Security fixes go to `main` and the latest release. Update both devices together.

## Reporting a vulnerability

Please report security issues privately. Do not open a public issue with exploit details.

- Use GitHub's **private vulnerability reporting**: open the repository's **Security** tab,
  choose **Advisories**, then **Report a vulnerability**.
- If that is unavailable, open a minimal public issue asking for a private channel and do not
  include the details.

Include:

- what an attacker can do;
- the affected commit or version;
- whether the attack is over USB, Wi-Fi, or both;
- reproduction steps or a proof of concept, if you have one;
- any suggested fix.

You can expect an acknowledgement within a few days. Because this is a small, single-maintainer
project, there is no formal SLA or bounty.

## What the current protocol does and does not protect

Sidetab 0.2.0 uses [wire protocol v3](docs/pairing.md) over TCP port 7878.
The computer and tablet pair by comparing six digits, scanning a short-lived QR code,
or approving a USB connection on the computer. Only approve devices you recognize.

After the initial key exchange, Sidetab protects screen data and input with AES-256-GCM.
Discovery and the initial handshake still expose metadata, including device names and
public identifiers. USB uses an `adb reverse` tunnel. Plugging in a cable does not
disable the network listener.

Earlier protocols are incompatible. Update both ends before pairing.

## Operational guidance

- Do not expose TCP 7878 to the internet or to an untrusted VLAN.
- On untrusted Wi-Fi, use the USB cable. Guest networks with client isolation usually block
  discovery anyway.
- The macOS app requires **Screen Recording** and **Accessibility**. Both are powerful
  permissions: grant them only to a build you trust, and revoke them when you stop using it.
- The app is ad-hoc signed, not notarized. Verify the source and build it yourself if that
  matters to you.
- Keep the computer's `identity.key` and `trusted.json` private. Android wraps its
  identity key with Android Keystore and stores paired hosts in app-private storage.

## Scope

In scope: the macOS and Windows engines, the desktop app, the Android app, the wire and control protocols, the
build and release scripts, and the test tools in `tools/`.

Out of scope: vulnerabilities in macOS, Android, third-party libraries, or a user's network and
device configuration, unless Sidetab makes them materially worse.
