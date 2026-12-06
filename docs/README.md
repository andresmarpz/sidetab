# Documentation

Sidetab's documentation is split between user-facing material in the repository root and the
technical contracts here.

## Start here

- [README](../README.md) — what Sidetab is, requirements, build and first-run instructions.
- [CONTRIBUTING](../CONTRIBUTING.md) — development setup, test commands, pull-request rules.
- [SECURITY](../SECURITY.md) — reporting a vulnerability, and what the current protocol does
  and does not protect.

## Architecture and contracts

- [architecture.md](architecture.md) — how the engine, desktop app and tablet app fit together.
  Start here before changing the implementation.
- [protocol.md](protocol.md) — the wire protocol between the Mac/Windows engine and the tablet,
  and the control protocol between the desktop app and the engine.
- [pairing.md](pairing.md) — wire protocol v3: pairing, AES-GCM encryption and multiple
  computers per tablet. **In progress; not part of the 0.1.0 release.**
- [windows.md](windows.md) — the Windows host design. **In progress.**

## Images

`images/` holds headless snapshots of the desktop app, rendered from the app's built-in scenes.
Regenerate them after UI changes:

```sh
cd app
cargo run -- --snap ../docs/images/connected-usb.png --scene connected-usb --size 460x412
```

The fake state currently uses a personal computer name in the Tablets section, so crop the
render above that section (the checked-in images keep the top 690 px of a 920 px-wide render).
Do not publish a snapshot that shows a real computer name, device serial or other personal
content.
