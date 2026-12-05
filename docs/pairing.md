# Pairing, encryption and multiple computers (wire protocol v2)

Version 2 of the wire protocol adds three things to `protocol.md`:

1. **Pairing:** a computer only streams to tablets the user has approved, and a tablet only shows computers it has paired with.
2. **Encryption:** after a short handshake, every message is authenticated and encrypted, so nobody else on the network can watch the screen or inject input.
3. **Several computers:** a tablet keeps a quiet connection to every paired computer it can reach and switches between them with a swipe.

Everything in `protocol.md` still applies (framing, message types, tiles, stills, control protocol). The only exception is where this file says otherwise. HELLO and CONFIG carry `"protocol":2`. There is no v1 fallback: both ends ship together.

The "host" is the computer (Mac engine `engine/`, Windows engine `windows/`). The "client" is the tablet.

---

## 1. Identities

- Every host and every client has one long-term **identity key**: an ECDSA/ECDH key pair on **P-256** (secp256r1). It is created on first run and never changes unless the user resets Sidetab.
- **Public key encoding:** SEC1 uncompressed point (65 bytes: `04 || X || Y`).
- **Device id:** the first 16 bytes of `SHA-256(public key)`, as 32 lowercase hex characters.
- **Where keys are stored:**
  - Mac and Windows engines keep `identity.key` (PKCS#8 DER or the raw 32-byte scalar, the implementer's choice, documented in code) and `trusted.json` in the **data directory** given by `--data-dir <path>`. The app passes:
    - macOS: `~/Library/Application Support/Sidetab`
    - Windows: `%APPDATA%\Sidetab`
    - Files are written atomically (write a temp file, then rename) and readable only by the user: mode 0600 on macOS, the default per-user ACL under `%APPDATA%` on Windows.
  - The Android app keeps its key pair and its list of paired hosts in app-private storage (`Context.getFilesDir()` / SharedPreferences, `MODE_PRIVATE`).
- **`trusted.json`** (host side): `{"clients":[{"id":"…","name":"TCL TAB A1 Plus","publicKey":"<base64>","pairedAt":"2026-12-05T18:00:00Z","lastSeen":"…"}]}`.
- **Android paired hosts:** `{id, name, publicKey, lastAddress, lastPort, pairedAt, lastSeen}` per host.

## 2. Handshake

The handshake uses the normal framing from `protocol.md`, unencrypted, with two new message types:

| Type | Direction | Name | Payload |
| --- | --- | --- | --- |
| `0x10` | client → host | CLIENT_HELLO | JSON |
| `0x90` | host → client | HOST_HELLO | JSON |

1. The client connects and sends CLIENT_HELLO:

   ```json
   {"protocol":2,"id":"<client id>","name":"TCL TAB A1 Plus","publicKey":"<base64 static>","ephemeral":"<base64 ephemeral>","nonce":"<base64 16 random bytes>"}
   ```

2. The host answers with HOST_HELLO:

   ```json
   {"protocol":2,"id":"<host id>","name":"Ada's MacBook Pro","os":"macos","publicKey":"<base64 static>","ephemeral":"<base64 ephemeral>","nonce":"<base64 16 random bytes>","known":true}
   ```

   - `os` is `"macos"` or `"windows"`.
   - `known` says whether this client's public key is already in the host's `trusted.json`.
   - The ephemeral keys are fresh P-256 key pairs, one per connection.

3. Both sides compute three P-256 ECDH shared secrets, each the 32-byte X coordinate:
   - `dh1 = ECDH(client ephemeral, host ephemeral)`
   - `dh2 = ECDH(client static, host ephemeral)`
   - `dh3 = ECDH(client ephemeral, host static)`

   Then:
   - `transcript = SHA-256(CLIENT_HELLO payload bytes || HOST_HELLO payload bytes)`, using the exact bytes sent on the wire.
   - `prk = HKDF-Extract(salt = transcript, ikm = dh1 || dh2 || dh3)` with HKDF-SHA256.
   - `kC2H = HKDF-Expand(prk, "sidetab v2 client to host", 32)`
   - `kH2C = HKDF-Expand(prk, "sidetab v2 host to client", 32)`
   - `pairCode = HKDF-Expand(prk, "sidetab v2 pair code", 4)` read as a big-endian u32 mod 1 000 000, shown as two groups of three digits, for example `042 917`.

   Only the holders of both static private keys can derive these keys. That authenticates both identities without signatures, provided each side checks the other's static public key against its trust list (below).

4. From the next message on, **every frame in both directions is encrypted** (section 3).

5. **Trust decision.** The client sends its first encrypted message:
   - **Both sides already trust each other.** The host has the client's key, and the client has the host's key with a matching id. The client sends HELLO (`0x01`, now with `"protocol":2` and `"active"`), and the session continues as in `protocol.md`.
   - **Otherwise, pairing (section 4).** The client sends PAIR_REQUEST.
   - If the host does not trust the client and the client sends anything other than PAIR_REQUEST, PING or PONG, the host sends BYE `{"reason":"not paired"}` and closes.
   - A device id is derived from its public key, so a host that regenerated its key (a reset) simply shows up as a **new, unpaired host** with a new id; the old entry stays offline until the user forgets it. The client must verify `id == first 16 bytes of SHA-256(publicKey)` for every HOST_HELLO and close the connection if it doesn't match (a peer lying about its id).

## 3. Encrypted frames

After the handshake, a frame is:

```
u8   type                 (cleartext)
u32  length               (cleartext; = ciphertext length + 16)
u8[] ciphertext || tag    AES-256-GCM
```

- The key is `kC2H` for client → host and `kH2C` for host → client.
- The nonce is 12 bytes: 4 zero bytes, then a u64 big-endian per-direction counter. The counter starts at 0 and increments by one per frame.
- AAD is the 5 cleartext header bytes.
- A frame that fails authentication is fatal: close the connection without BYE.
- The counter must never wrap. Close the connection long before it gets close.
- Performance target: AES-GCM with hardware acceleration.
  - macOS: CryptoKit.
  - Android: `javax.crypto` `AES/GCM/NoPadding`. The provider is Conscrypt/ARMv8 crypto extensions. Reuse the `Cipher` instance.
  - Windows: the Rust `aes-gcm` crate with AES-NI.
  - 80 Mbps must cost under ~5% of one core on each side.

## 4. Pairing

New encrypted message types:

| Type | Direction | Name | Payload |
| --- | --- | --- | --- |
| `0x11` | client → host | PAIR_REQUEST | empty |
| `0x12` | client → host | PAIR_CONFIRM | JSON `{"accept":true|false}`, the user's answer on the tablet |
| `0x91` | host → client | PAIR_RESULT | JSON `{"accept":true|false,"reason":"…"}`, the host's final answer |

The flow is a numeric comparison, like Bluetooth pairing. It protects against an attacker in the middle because both screens show a code derived from both identities.

1. The client sends PAIR_REQUEST and shows: "Pair with **Ada's MacBook Pro**? Check that your computer shows **042 917**", with the buttons [Pair] [Cancel].
2. The host emits the control event `{"event":"pairRequest","id":"…","name":"TCL TAB A1 Plus","code":"042 917","transport":"wifi"}`. The desktop app shows the same code with [Pair] [Don't pair].
3. The user confirms on both devices, in either order:
   - The tablet sends PAIR_CONFIRM.
   - The app sends the control command `{"cmd":"pair","id":"…","accept":true}`.
4. When the host has both answers (or one `false`), it sends PAIR_RESULT.
   - **Accepted:** the host adds the client to `trusted.json`, the client stores the host, and the client then sends HELLO. The session continues normally on the same connection.
   - **Rejected:** PAIR_RESULT `accept:false` and BYE. The client shows "Pairing was declined".
5. A pairing request expires after **60 s**: the host sends PAIR_RESULT `{"accept":false,"reason":"timed out"}` and BYE. The host keeps at most **one** pairing request open at a time. While one is open, it refuses others with BYE `{"reason":"busy pairing"}`.
6. **USB auto-pair.** When the client connected through `127.0.0.1` (the adb reverse tunnel) and the host sees the peer as loopback, both sides skip the user prompts and accept immediately.
   - The cable plus adb's own USB-debugging authorization is the trust decision.
   - The host still emits `pairRequest` with `"transport":"usb","auto":true`, followed by `pairDone`, so the app can show "Paired with TCL TAB A1 Plus over USB". (The completion event is `pairDone`, see §6.)

## 5. Several computers on one tablet

- **Discovery.**
  - Hosts advertise `_sidetab._tcp` with TXT records `id=<host id>`, `name=<display name>`, `os=macos|windows`, `proto=2`.
  - The client resolves every instance it sees.
  - USB is the reverse tunnel at `127.0.0.1:7878`, whose identity is known only after the handshake.
  - The same host id reached over both USB and Wi-Fi is **one** host, and USB wins.
- **Standby connections.** The client keeps a handshaken, encrypted connection to every **paired** host it can reach.
  - Exactly one of them is **active** at a time. The others are in **standby**: no virtual display, no capture, only PING/PONG every 2 s.
  - Unpaired hosts are only connected when the user taps "Pair" on one.
- **ACTIVATE.** A new client → host message:

  | Type | Name | Payload |
  | --- | --- | --- |
  | `0x08` | ACTIVATE | JSON `{"active":true|false}` |

  - HELLO carries `"active"` for the initial state.
  - `active:true` makes the host create the virtual display, start capture and send CONFIG plus a keyframe, exactly like the first HELLO in v1.
  - `active:false` makes the host stop capture and **remove the virtual display**. macOS and Windows move the windows on it back to the remaining displays. The host keeps the connection and answers PINGs.
  - A host has at most one active client. If another client activates, the previous one goes to standby: the host sends it **DEACTIVATED** (`0x89`, host → client, JSON `{"reason":"another tablet took over"}`) and keeps its connection. The new client then gets the display. Standby connections from other tablets are allowed and cost nothing. (v1's "replaced" BYE now only applies to a second connection from the **same** client id, which closes the older connection.)
- **Switching on the tablet.**
  - A **three-finger horizontal swipe** moves to the previous or next online paired host, in a stable order: the order the user arranged, by default the order they were paired.
  - Sequence: send `ACTIVATE false` to the current host, then `ACTIVATE true` to the next. Show a small overlay with the host's name and OS icon for about 1 s, and a dimmed last frame until the new CONFIG and keyframe arrive. The target is under 1.5 s from swipe to picture.
  - A **three-finger swipe down** opens the host list.
  - None of these gestures generate POINTER or SCROLL. The tablet must recognize three fingers before it sends any input for that gesture. If POINTER down was already sent for the first finger, it sends POINTER up first, as with long press.
- **Host list screen.** It shows when no host is active, and on a three-finger swipe down.
  - Paired hosts: name, OS, online/offline, USB or Wi-Fi, and which one is active.
  - "Available to pair": unpaired hosts found by NSD.
  - Long-press a paired host → Forget, Rename, Move left/right.
  - Tapping an online host activates it.
- **Auto-activate.** On launch, the client activates the host it used last if it's online, then the first online one by the user's order. A host that appears over USB while nothing is active is activated automatically.
- **Host going away.** If the active host disconnects, the client shows the host list with the dimmed last frame and reconnects in the background, exactly as today. It never switches to another host by itself while the user is working.

## 6. Control protocol additions (app ↔ engine)

- **CLI:** `--data-dir <path>`, required with `--control-stdio`. The engine creates the directory if needed.
- **Events:**
  - `{"event":"identity","id":"…","name":"…"}` at startup.
  - `{"event":"pairRequest","id":"…","name":"…","code":"042 917","transport":"wifi|usb","auto":false}`
  - `{"event":"pairDone","id":"…","name":"…","accept":true,"reason":"…"}` when a pairing finishes either way.
  - `{"event":"trusted","clients":[{"id":"…","name":"…","pairedAt":"…","lastSeen":"…"}]}` at startup and after every change.
  - `client` events gain `"id"` and `"state":"standby"`, for a paired client connected but not active.
- **Commands:**
  - `{"cmd":"pair","id":"…","accept":true|false}`
  - `{"cmd":"forget","id":"…"}`: removes the client from `trusted.json`. If that client is connected, the engine sends it BYE `{"reason":"unpaired"}` and closes.
  - `{"cmd":"rename","name":"…"}`: the host's display name in HOST_HELLO and Bonjour. The default is the computer name.

## 7. Testing tools

- `tools/probe.py` and `tools/fakehost.py` implement v2: the handshake, AES-GCM framing and pairing. They use `cryptography` from a venv; document how in the tool's `--help`.
- Both keep their identity in a directory given by `--data-dir`, so a test can pair once and then reconnect as a known device.
- `probe.py --pair auto|accept|reject` answers pairing.
- `fakehost.py --name X --id-dir D` lets several fake hosts run at once on different ports, for testing switching.
