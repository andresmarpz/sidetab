# Porting Sidetab to Blood

Working rules for the port. The goal: every line of Swift and Rust gone, native code only as thin
bindings to OS APIs, everything else in Blood, with the same behaviour and speed as before.

## Layout

| Path | Package | What it holds |
|---|---|---|
| `core/` | `sidetab` | Pure logic: wire format, crypto, policies, codecs. No OS calls, no `ffi` imports. |
| `engine/*.blood` | `engine` | The host engine for macOS **and** Windows: server, session, control protocol. |
| `engine/native/mac/*.m`, `engine/native/win/*.cpp` | | Thin bindings behind `engine/native/platform.h`. No decisions in them. |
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
./dev check
./dev bench   # when it can change speed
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

### Threads and seams

```
stdin ──► control reader ─┐                          ┌─► OS capture, encoders, display
listener ─► per client:   ├─► engine loop ──► session loop ─► regions, stills workers
  reader ─────────────────┘   (clients,       (one stream)        │
  writer ◄── ClientLink ◄──────pairing) ◄── SessionNote ──────────┘
```

`client.blood` (owner: server). A `ClientLink` is one tablet's connection as the other loops see it.
`share()` gives another handle; every function is safe from any thread and never blocks on the network.

```blood
pub fn ClientLink.id(c: ClientLink) -> u64
pub fn ClientLink.peer(c: ClientLink) -> str
pub fn ClientLink.is_loopback(c: ClientLink) -> bool           // false with --treat-loopback-as-wifi
pub fn ClientLink.latest_rtt_ms(c: ClientLink) -> f64
pub fn ClientLink.backlog(c: ClientLink) -> Backlog            // { frames: i64, bytes: i64 }, wire bytes
pub fn ClientLink.send(c: ClientLink, kind: u8, move payload: std.bytes.Bytes)
// One or more messages encrypted into one write, counted as one frame. `token` comes back in SendDone.
pub fn ClientLink.send_set(c: ClientLink, move messages: Vec<OutMessage>, token: u64)
pub fn ClientLink.complete_handshake(c: ClientLink, move host_hello: std.bytes.Bytes, keys: sidetab.pairing.HandshakeKeys, move host_confirm: std.bytes.Bytes)
pub fn ClientLink.reject_handshake(c: ClientLink, move host_hello: std.bytes.Bytes)
pub fn ClientLink.close(c: ClientLink, reason: Option<str>)    // BYE first when there is a reason
pub fn ClientLink.attach(c: ClientLink, move session: Sender<SessionMail>)  // acks and send reports go there
pub fn ClientLink.detach(c: ClientLink)
pub fn ClientLink.share(c: ClientLink) -> ClientLink
pub fn ClientLink.release(move c: ClientLink)
```

`server.blood` (owner: server): `run_server(config, move to: Sender<EngineMail>, stop)` runs in a fork.

`mail.blood` (owner: server) holds what travels between the loops:

```blood
pub enum EngineMail {
    Command { command: sidetab.control.Command }
    ControlClosed
    ServerReady { port: u16 }
    ServerFailed { message: str }
    ClientOpened { link: ClientLink }
    ClientHello { client: u64, payload: Vec<u8> }
    ClientMessage { client: u64, kind: u8, payload: Vec<u8> }
    ClientClosed { client: u64, reason: str }
    Session { session: u64, note: SessionNote }
    TelemetryCommand { text: str }
    TelemetryActive { active: bool }
}
pub enum SessionNote {                                          // session -> engine
    Event { event: sidetab.control.Event }
    ScaleChanged { scale: f64 }
    StreamChanged { mode: sidetab.hello.StreamMode, fps: i64 }
    InputTarget { display: InputTarget }                        // where touches go; empty: nowhere
    Ended { reason: str }
    Stopped                                                      // the display is gone, the thread ends
}
pub enum SessionMail {                                          // engine, client and workers -> session
    Message { kind: u8, payload: Vec<u8> }
    Ack { pts_us: u64, stats: Option<sidetab.wire.AckStats> }
    Presented { payload: Vec<u8>, received_us: u64 }
    SendDone { token: u64, bytes: i64, start_us: i64, done_us: i64, waited: bool }
    Reconfigure { settings: sidetab.settings.Settings, rebuild: bool }
    HostName { name: str }
    Telemetry { active: bool }
    TelemetryCommand { text: str }
    StillsReady { generation: u64 }                              // the results wait in the stills worker
    Stop { reason: Option<str>, bye: bool, close: bool, deactivated: Option<str> }
}
```

`engine.blood` (owner: engine loop) keeps clients, pairing and the one session. It also injects
pointer, scroll and click input itself: it is never busy with frames, so touches do not wait.
`session.blood` and `session_*.blood` (owner: session): `run_session(config, link, mail, move to_engine)`.
