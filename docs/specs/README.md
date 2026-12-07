# Implementation specs

These specs implement the first migration stages of the
[architecture review](../architecture-review.md). Implement them in order; each stage is its
own branch with its own acceptance.

| Spec | Stages | Gate |
|---|---|---|
| [01 Lossless regions](01-lossless-regions.md) | 1A UI regions (landed, measured), 1B video classification, 1W Windows port (later) | 1A met on the tablet (`research/results/stage1a-device.md`) |
| [02 Front-buffered present](02-front-buffer.md) | One stage, default off; optional 2b scan-line avoidance | Duplication test §8.1 and production bench; run C (240 fps filming, with the user) before the default turns on |
| [03 120 Hz display, adaptive capture](03-virtual-display-120hz.md) | One stage behind `highRefresh` | Bench §7 before the default turns on; depends on 01 |
| [04 Region COPY](04-region-copy.md) | 01's stage 1C: scroll and move detection | Bench §10 on USB and Wi-Fi |
| [05 Link budget](05-link-budget.md) | One stage: link meter, region token bucket, chunked settle, progressive refresh on Wi-Fi, video bitrate from the link | Bench §9 on Wi-Fi; USB unchanged |
| [06 night-0607 fixes](06-night-fixes.md) | R1–R5 regression fixes from Neon's `night-0607` validation, one branch each; defaults for the next build | Per-section acceptance on USB (and Wi-Fi for R4) |

Rules for every stage:

- Old peers keep the current path. Every feature is negotiated in HELLO/CONFIG and has a
  setting to turn it off.
- Windows keeps working unchanged until its port stage.
- Acceptance runs on USB with the panel at 120 Hz, back to back against the previous build,
  recorded in `docs/benchmarks.md`.
- Test APKs use their own package. Never uninstall the Sidetab APK or clear its data.
