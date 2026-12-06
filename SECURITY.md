# Security policy

## Supported versions

Sidetab is pre-1.0. Security fixes land on `main` and in the latest 0.1.x build. Older builds are
not supported.

| Version | Supported |
| --- | --- |
| `main` / 0.1.x | Yes |
| Older | No |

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

The 0.1.0 code speaks **wire protocol v1** over TCP port 7878:

- Over USB, the traffic goes through an `adb reverse` tunnel on loopback.
- Over Wi-Fi, the Mac listens on all interfaces and advertises `_sidetab._tcp` with Bonjour.
- **There is no pairing, authentication or encryption yet.** Anyone who can reach port 7878 can
  connect while a session is active, receive the screen and inject pointer input. Treat the
  network as trusted, or use USB.

Wire protocol v3, designed in [docs/pairing.md](docs/pairing.md), adds:

- long-term P-256 identities and three ways to pair: a 6-digit numeric comparison protected by
  commit-reveal, one click in the desktop app over USB, or a short-lived single-use QR code;
- key confirmation before the tablet records anything, and a rate limit on handshakes from
  unknown devices;
- AES-256-GCM frames with per-direction keys derived from an ephemeral ECDH handshake;
- trust lists (`trusted.json` on the host, app-private storage on the tablet);
- standby connections to several paired computers.

It is being implemented on `main`. Until a release ships it and the README says so, assume a
download or a build behaves like 0.1.0: unencrypted and unauthenticated. When v3 ships, this
file and the README will be updated.

## Operational guidance

- Do not expose TCP 7878 to the internet or to an untrusted VLAN.
- On untrusted Wi-Fi, use the USB cable. Guest networks with client isolation usually block
  discovery anyway.
- The macOS app requires **Screen Recording** and **Accessibility**. Both are powerful
  permissions: grant them only to a build you trust, and revoke them when you stop using it.
- The app is ad-hoc signed, not notarized. Verify the source and build it yourself if that
  matters to you.
- On Android, the app keeps its data in app-private storage. The 0.1.0 app does not store
  long-term keys because pairing is not implemented; the v3 work adds an identity and the
  paired-host list there.

## Scope

In scope: the macOS engine, the desktop app, the Android app, the wire and control protocols, the
build and release scripts, and the test tools in `tools/`.

Out of scope: vulnerabilities in macOS, Android, third-party libraries, or a user's network and
device configuration, unless Sidetab makes them materially worse.
