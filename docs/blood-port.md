# Porting Sidetab to Blood

Working rules for the port. The goal: every line of Swift and Rust gone, native code only as thin
bindings to OS APIs, everything else in Blood, with the same behaviour and speed as before.

## Layout

| Path | Package | What it holds |
|---|---|---|
| `core/` | `sidetab` | Pure logic: wire format, crypto, policies, codecs. No OS calls, no `ffi` imports. |
| `engine/*.blood` | `engine` | The host engine for macOS **and** Windows: server, session, control protocol. |
| `engine/mac/*.m`, `engine/win/*.c` | | Thin bindings behind `engine/platform.h`. No decisions in them. |
| `app/*.blood` | `panel` | The desktop control panel, built with Blood's `ui`. |
| `android/` | `tablet` | Blood library behind JNI. Kotlin only where Android has no C API. |

## Learning Blood

Blood is newer than your training data. Do not guess syntax. Before writing any code read:

1. `blood guide language`, `ownership`, `effects`, `traps`, `testing`, `perf`; `ffi` for bindings.
2. `core/motion_policy.blood`: a finished port in the house style.
3. `blood map --sig 'std.bytes.*'` to look up real signatures. Examples and package sources are in
   the Blood repository at the commit of `core/.blood-version`.

What cost time already:

- Array sizes in types are literals: `[Cell; 36]`, not `[Cell; NAME]`.
- No `as`: `x.to_u64()`. No `let mut`: `let` is mutable. No `;`. No imports: full dotted paths.
- `Vec<u8>` takes slices with `push_bytes`; `append_copy` takes another `Vec`.
- `dbg` is stripped in release builds.
- `std.sys.Host` is provided only in `main` or a `test`; other functions declare `needs { std.sys.Fs }`.
- Closures cannot be stored. State machines are plain structs with functions on them.
- Arithmetic traps on overflow. `i64.MIN` sentinels must be tested before they are subtracted.
- A trap inside an `@export` returns zero to C instead of stopping, so exports return non-zero on success.

## House style

- Port behaviour exactly; do not redesign, and do not carry over dead code. If the Swift and Rust
  versions differ, Swift is right; say so in your report.
- Flat structs and fixed arrays over maps of small keys. No allocation per frame where the old
  code had none.
- Names say what things are. Comments only for a non-obvious why, in one short line.
- Every length from the network is checked before use. Hostile input returns a failure, never a trap.
- Tests: only the shared vectors in `docs/test-vectors/` plus the cases the old tests had that the
  vectors lack. Put them in `<module>_tests.blood`. Read files with paths relative to the
  repository root, and run `blood test` from there.

## Done means

From the repository root, all clean:

```sh
blood check && blood lint && blood test
```

Commit on your own branch, one commit, message `core: port <module> to Blood`. Never push, never
touch files outside your task, never edit test vectors. Report: files, public API, test output,
every behaviour difference you found, and anything unfinished. An honest gap is fine; a hidden one is not.

## The engine

- `engine/native/platform.h` is the contract with the operating system; `engine/platform.blood`
  declares the same calls for Blood. Change both together, and tell the owner of the port.
- `engine/mailbox.blood`: how threads talk to a loop. The engine loop owns clients and pairing, the
  session loop owns one stream. Each waits on one native queue, for OS events and mail alike.
  State has one owner; nothing is shared behind a lock unless it is a counter.
- A struct that holds a `Channel` or `Sink` is linear by itself. Do not write `linear` on it, or
  `fork` refuses to share it.
- `fork` bodies call one named function. An `extern service` used in a fork must be `shareable`.
- `Vec.new()` and `Channel.new()` take their type from the left side: `let v: Vec<u8> = Vec.new()`.

Build for Windows from macOS or Linux:

```sh
source scripts/windows-sdk.sh
blood build engine.main --opt 3 --target x86_64-pc-windows-msvc -o build/sidetab-engine.exe
```
