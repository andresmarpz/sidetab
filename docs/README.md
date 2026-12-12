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
  computers per tablet.
- [windows.md](windows.md) — the Windows host design. **In progress.**
- [Windows testing](../windows/TESTING.md) — build and test the experimental Windows host.
- [Publishing a release](releases.md) — signing, packaging and download checks.
- [Benchmarks](benchmarks.md) — workloads, measurements and tradeoffs.
