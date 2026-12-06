# Implementation specs

These specs implement the first migration stages of the
[architecture review](../architecture-review.md). Implement them in order; each stage is its
own branch with its own acceptance.

| Spec | Stages | Gate |
|---|---|---|
| [01 Lossless regions](01-lossless-regions.md) | 1A UI regions, 1B video classification, 1C scroll COPY (sketch), 1W Windows port (later) | Tablet run A (on-device decode and upload timing) refines the numbers. Implementation can start now. |
| [02 Front-buffered present](02-front-buffer.md) | One stage; optional 2b scan-line avoidance | Tablet run B before the default turns on; run C (240 fps filming, with the user) for the tearing review |
| [03 120 Hz virtual display](03-virtual-display-120hz.md) | One stage | Run D before the default turns on; depends on 01 |

Rules for every stage:

- Old peers keep the current path. Every feature is negotiated in HELLO/CONFIG and has a
  setting to turn it off.
- Windows keeps working unchanged until its port stage.
- Acceptance runs on USB with the panel at 120 Hz, back to back against the previous build,
  recorded in `docs/benchmarks.md`.
- Test APKs use their own package. Never uninstall the Sidetab APK or clear its data.
