#!/usr/bin/env python3
"""A tiny fake Sidetab v3 host for testing the tablet or probe without a computer engine.

It implements `docs/pairing.md` (wire protocol v3): commit-reveal CLIENT_HELLO, HOST_HELLO,
HOST_CONFIRM as the first encrypted frame, AES-256-GCM framing, and the three pairing methods
(`code`, `usb`, `qr`) with the real rules. On top of that it speaks everything from
`docs/protocol.md`: it picks a stream mode from HELLO, generates (or loads) an Annex-B H.264
file at that size, sends CONFIG, then loops the file as FRAME or TILE messages at the stream
rate. `--stills` sends the optional pixel-exact PNG stills and DIRTY rectangles.

Several fake hosts can run at once on different ports and identity directories, which is how
the tablet's three-finger switching is tested:

    python3 -m venv .venv
    .venv/bin/pip install cryptography

    # host A over USB: adb reverse tcp:7878 tcp:7878
    .venv/bin/python tools/fakehost.py --port 7878 --name "Host A" --id-dir /tmp/host-a --stills
    # host B over Wi-Fi: add 10.0.2.2:7880 in the tablet, then Pair
    .venv/bin/python tools/fakehost.py --port 7880 --name "Host B" --id-dir /tmp/host-b --stills

The identity directory holds `identity.key` (PKCS#8 PEM, mode 0600) and `trusted.json`, so a
test can pair once and reconnect as a known device. Delete the directory to become a new
computer. `--pair accept|prompt|reject` decides the host side: `accept` answers yes for code
and usb, `prompt` prints the request and reads y/n lines on stdin, `reject` answers no. A usb
request is only accepted from a loopback peer unless `--treat-loopback-as-wifi` is set.

`--qr-token auto` (or an explicit 22-character token) creates a QR token and prints
`QR_URI <uri>` on stdout. QR pairing needs no stdin answer. The code, the token and the URI
never go to stderr.

The test pattern is made with ffmpeg (testsrc2) on first use and cached in the temp directory.
Pass `--size WxH` to force a stream size, for example one smaller than the tablet screen.
Taps, drags, long presses, scrolls, PINGs and ACTIVATE transitions are logged, so touch and
switching can be checked without a real computer.

`--hybrid` runs the §9.1 hybrid stream when the HELLO offers a valid `hybrid` ladder and
`"stills":["png"]`: a prime SCALED_FRAME, then a 2 s native tile set, 2 s on each of the first
two scaled rungs and 2 s of stills, repeating. The canvas is the HELLO screen size.

`--regions` runs the lossless region path when the HELLO offers a valid `hybrid` ladder and a
`regions` key with the `raw` codec: CONFIG has no native stream, then a full refresh REGION and
a stream of REGIONs for the blocks a 64 px block moves through. The canvas is the HELLO screen
size, and every ACK's `decodeUs` is logged.
"""
import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import queue
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand
except ImportError:
    sys.exit(
        "fakehost.py needs the `cryptography` package. Create a venv:\n"
        "  python3 -m venv .venv && .venv/bin/pip install cryptography\n"
        "then run it with .venv/bin/python tools/fakehost.py ..."
    )

HELLO, POINTER, SCROLL, RIGHT_CLICK, KEYFRAME_REQUEST, PING, PONG = 1, 2, 3, 4, 5, 6, 7
ACTIVATE, PRESENTED_ACK = 0x08, 0x0A
CLIENT_HELLO, PAIR_REQUEST, PAIR_CONFIRM = 0x10, 0x11, 0x12
CONFIG, FRAME, TILE, STILL, DIRTY, HOST_PONG, BYE, HOST_PING = 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88
DEACTIVATED, HOST_HELLO, PAIR_RESULT, HOST_CONFIRM = 0x89, 0x90, 0x91, 0x92
SCALED_FRAME = 0x8D

STILL_BLOCK = 64
STILL_FORMAT_PNG = 1
STILL_VERSION = 3
REGION = 0x8E
REGION_CODEC_RAW = 0
REGION_FLAG_REFRESH = 0x01
REGION_CHUNK_RAW = 262144
REGION_MAX_CHUNKS = 64
HYBRID_VERSION = 1
HYBRID_SECONDS = 2.0
UNACKED_EXPIRY = 0.5
HYBRID_ARGS = [
    "-c:v", "libx264", "-profile:v", "high", "-preset", "veryfast", "-bf", "0",
    "-tune", "zerolatency", "-g", "30", "-x264-params", "aud=1",
    "-pix_fmt", "yuv420p", "-f", "h264",
]
GCM_TAG = 16

PROTOCOL = 3
COMMIT_LABEL = b"sidetab v3 commit"
INFO_C2H = b"sidetab v3 client to host"
INFO_H2C = b"sidetab v3 host to client"
PAIR_CODE_LABEL = b"sidetab v3 pair code"
QR_PROOF_LABEL = b"sidetab v3 qr pair"
NONCE_LEN = 32
MAX_COUNTER = 1 << 31
MAX_HANDSHAKE = 65536
MAX_ENC_FRAME = 4 * 1024 * 1024 + 16
PAIR_TIMEOUT = 60.0


class AuthFailed(Exception):
    """A frame did not decrypt: fatal, close without BYE."""


def recv_exact(sock, size):
    buffer = bytearray()
    while len(buffer) < size:
        chunk = sock.recv(size - len(buffer))
        if not chunk:
            raise EOFError("connection closed")
        buffer += chunk
    return bytes(buffer)


def send_plain(sock, kind, payload=b""):
    sock.sendall(struct.pack(">BI", kind, len(payload)) + payload)


def recv_plain(sock, max_len=MAX_HANDSHAKE):
    header = recv_exact(sock, 5)
    kind, length = struct.unpack(">BI", header)
    if length > max_len:
        raise ValueError("frame too long")
    return kind, recv_exact(sock, length), header


def hkdf_expand(prk, info, length):
    return HKDFExpand(algorithm=hashes.SHA256(), length=length, info=info).derive(prk)


def b64(data):
    return base64.b64encode(data).decode()


def unb64(data):
    return base64.b64decode(data)


def b64url(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def point(key):
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def public_key(encoded):
    if len(encoded) != 65 or encoded[0] != 0x04:
        raise ValueError("not a 65-byte uncompressed P-256 point")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), encoded)



def transcript_for(client_hello, host_hello):
    return hashlib.sha256(
        struct.pack(">I", len(client_hello)) + client_hello
        + struct.pack(">I", len(host_hello)) + host_hello
    ).digest()


def commit_for(client_static, client_ephemeral, client_nonce):
    return hashlib.sha256(
        COMMIT_LABEL + client_static + client_ephemeral + client_nonce
    ).digest()


def code_from(prk, client_nonce, host_nonce):
    okm = hkdf_expand(prk, PAIR_CODE_LABEL + client_nonce + host_nonce, 8)
    value = int.from_bytes(okm, "big") % 1_000_000
    return "%03d %03d" % (value // 1000, value % 1000)


def gcm_nonce(counter):
    if not 0 <= counter < MAX_COUNTER:
        raise ValueError("frame counter out of range")
    return b"\x00\x00\x00\x00" + struct.pack(">Q", counter)


def is_json_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def decode_b64_exact(value, length):
    if not isinstance(value, str):
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, TypeError):
        return None
    return raw if len(raw) == length else None


def decode_b64url_32(text):
    if not isinstance(text, str) or len(text) != 43:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", text):
        return None
    try:
        return base64.urlsafe_b64decode(text + "=")
    except (ValueError, TypeError):
        return None


def percent_encode(text):
    unreserved = set(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
    return "".join(chr(byte) if byte in unreserved else "%%%02X" % byte for byte in text.encode("utf-8"))


def truncate_utf8(text, limit=48):
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", "ignore")


def parse_pair_request(payload):
    """{"method","nonce"[,"tokenProof"]} or None when malformed."""
    try:
        request = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(request, dict):
        return None
    method = request.get("method")
    if method not in ("code", "usb", "qr"):
        return None
    nonce = decode_b64_exact(request.get("nonce"), NONCE_LEN)
    if nonce is None:
        return None
    proof = None
    if method == "qr":
        proof = decode_b64url_32(request.get("tokenProof"))
        if proof is None:
            return None
    return method, nonce, proof



class Identity:
    """The host's long-term P-256 key, kept in the identity directory as PKCS#8 PEM."""

    def __init__(self, directory):
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "identity.key")
        if os.path.exists(path):
            with open(path, "rb") as handle:
                self.private = serialization.load_pem_private_key(handle.read(), password=None)
        else:
            self.private = ec.generate_private_key(ec.SECP256R1())
            payload = self.private.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            temporary = path + ".tmp"
            handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(handle, "wb") as out:
                out.write(payload)
            os.replace(temporary, path)
        self.public = self.private.public_key()
        self.public_bytes = self.public.public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        self.public_b64 = b64(self.public_bytes)
        self.id = hashlib.sha256(self.public_bytes).digest()[:16].hex()

    def ephemeral(self):
        key = ec.generate_private_key(ec.SECP256R1())
        encoded = key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        return key, b64(encoded)


class TrustedStore:
    def __init__(self, directory):
        self.path = os.path.join(directory, "trusted.json")
        self.lock = threading.Lock()
        self.clients = []
        if os.path.exists(self.path):
            try:
                with open(self.path) as handle:
                    self.clients = json.load(handle).get("clients", [])
            except (OSError, ValueError):
                self.clients = []

    def find(self, client_id):
        with self.lock:
            for client in self.clients:
                if client.get("id") == client_id:
                    return client
            return None

    def has(self, client_id, public_key_b64):
        client = self.find(client_id)
        return client is not None and client.get("publicKey") == public_key_b64

    def add(self, client_id, name, public_key_b64):
        with self.lock:
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            existing = next((c for c in self.clients if c.get("id") == client_id), None)
            if existing is None:
                self.clients.append({
                    "id": client_id,
                    "name": name,
                    "publicKey": public_key_b64,
                    "pairedAt": now,
                    "lastSeen": now,
                })
            else:
                existing.update({"name": name, "publicKey": public_key_b64, "lastSeen": now})
            self.save()

    def touch(self, client_id):
        with self.lock:
            client = next((c for c in self.clients if c.get("id") == client_id), None)
            if client is not None:
                client["lastSeen"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self.save()

    def save(self):
        payload = json.dumps({"clients": self.clients}, indent=2).encode()
        temporary = self.path + ".tmp"
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(handle, "wb") as out:
            out.write(payload)
        os.replace(temporary, self.path)

    def snapshot(self):
        with self.lock:
            return list(self.clients)


class FrameLink:
    """The encrypted record layer for one client: per-direction u64 counters."""

    def __init__(self, sock, client_to_host, host_to_client):
        self.sock = sock
        self.encrypt_key = bytes(host_to_client)
        self.encrypt = AESGCM(host_to_client)
        self.decrypt = AESGCM(client_to_host)
        self.send_counter = 0
        self.receive_counter = 0
        self.lock = threading.Lock()

    def send(self, kind, payload=b""):
        with self.lock:
            if self.send_counter >= MAX_COUNTER:
                raise RuntimeError("frame counter exhausted")
            counter = self.send_counter
            self.send_counter += 1
            header = struct.pack(">BI", kind, len(payload) + GCM_TAG)
            ciphertext = self.encrypt.encrypt(gcm_nonce(counter), payload, header)
            self.sock.sendall(header + ciphertext)

    def send_with_bad_key(self, kind, payload=b""):
        """HOST_CONFIRM with key byte 0 flipped (--bad-host-confirm)."""
        with self.lock:
            if self.send_counter >= MAX_COUNTER:
                raise RuntimeError("frame counter exhausted")
            counter = self.send_counter
            self.send_counter += 1
            raw = self.encrypt_key
            bad = bytes([raw[0] ^ 0x01]) + bytes(raw[1:])
            header = struct.pack(">BI", kind, len(payload) + GCM_TAG)
            ciphertext = AESGCM(bad).encrypt(gcm_nonce(counter), payload, header)
            self.sock.sendall(header + ciphertext)

    def recv(self):
        header = recv_exact(self.sock, 5)
        kind, length = struct.unpack(">BI", header)
        if length < GCM_TAG or length > MAX_ENC_FRAME:
            raise ValueError("bad frame length %d" % length)
        ciphertext = recv_exact(self.sock, length)
        if self.receive_counter >= MAX_COUNTER:
            raise RuntimeError("frame counter exhausted")
        counter = self.receive_counter
        self.receive_counter += 1
        try:
            plaintext = self.decrypt.decrypt(gcm_nonce(counter), ciphertext, header)
        except InvalidTag:
            raise AuthFailed("AES-GCM authentication failed")
        return kind, plaintext



def nal_units(data):
    """(type, start, end) for every NAL in an Annex-B buffer."""
    units, start, i = [], None, 0
    size = len(data)
    while i + 2 < size:
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            if start is not None:
                units.append((data[start + 3] & 0x1F, start, i))
            start = i
            i += 3
        else:
            i += 1
    if start is not None and start + 3 < size:
        units.append((data[start + 3] & 0x1F, start, size))
    return units


def split_access_units(data):
    """Access units without their AUD NALs, each a list of (type, bytes)."""
    units = nal_units(data)
    aus, current = [], []
    for kind, start, end in units:
        if kind == 9:
            if current:
                aus.append(current)
            current = []
            continue
        chunk = data[start:end]
        if chunk.startswith(b"\x00\x00\x01"):
            chunk = b"\x00" + chunk
        current.append((kind, chunk))
    if current:
        aus.append(current)
    return aus


def load_aus(path):
    with open(path, "rb") as handle:
        data = handle.read()
    aus = split_access_units(data)
    out = []
    for au in aus:
        keyframe = any(kind == 5 for kind, _ in au)
        payload = b"".join(chunk for _, chunk in au)
        out.append((payload, keyframe))
    return out


def mode_area(mode):
    return int(mode.get("widthPx", 0)) * int(mode.get("heightPx", 0))


def mode_tiles(mode):
    return int(mode.get("tilesX", 1)), int(mode.get("tilesY", 1))


def choose_stream(hello, prefer, desired):
    """docs/protocol.md, "Stream mode selection". Returns width, height, fps, tilesX, tilesY."""
    modes = hello.get("modes") or []
    if not modes:
        width = int(hello.get("widthPx", 1920))
        height = int(hello.get("heightPx", 1200))
        return width, height, min(desired, 60), 1, 1
    if prefer == "smoothness":
        smooth = [mode for mode in modes if int(mode.get("maxFps", 0)) >= desired]
        if smooth:
            mode = max(smooth, key=mode_area)
        else:
            mode = max(modes, key=lambda m: (int(m.get("maxFps", 0)), mode_area(m)))
        tiles_x, tiles_y = mode_tiles(mode)
        return int(mode["widthPx"]), int(mode["heightPx"]), int(mode["maxFps"]), tiles_x, tiles_y
    mode = max(modes, key=mode_area)
    tiles_x, tiles_y = mode_tiles(mode)
    return (
        int(mode["widthPx"]),
        int(mode["heightPx"]),
        min(desired, int(mode.get("maxFps", desired))),
        tiles_x,
        tiles_y,
    )


def parse_size(text, desired, hello):
    try:
        width, height = (int(part) for part in text.lower().split("x"))
    except ValueError:
        raise SystemExit("--size must look like 1280x800")
    width -= width % 2
    height -= height % 2
    if width <= 0 or height <= 0:
        raise SystemExit("--size must be positive and even")
    fps = min(desired, 60)
    for mode in hello.get("modes") or []:
        if int(mode.get("widthPx", 0)) == width and int(mode.get("heightPx", 0)) == height:
            fps = min(desired, int(mode.get("maxFps", fps)))
            break
    return width, height, fps, 1, 1


def parse_tiles(text):
    try:
        tiles_x, tiles_y = (int(part) for part in text.lower().split("x"))
    except ValueError:
        raise SystemExit("--tiles must look like 2x2")
    if tiles_x < 1 or tiles_y < 1:
        raise SystemExit("--tiles must be positive")
    return tiles_x, tiles_y


def tile_grid(width, height, tiles_x, tiles_y):
    if width % tiles_x or height % tiles_y:
        raise SystemExit("%dx%d does not divide into %dx%d tiles" % (width, height, tiles_x, tiles_y))
    tile_w, tile_h = width // tiles_x, height // tiles_y
    if tile_w % 2 or tile_h % 2:
        raise SystemExit("tile size %dx%d is not even" % (tile_w, tile_h))
    return tile_w, tile_h


def encode(ffmpeg, fps, size, seconds, extra, path):
    width, height = size
    command = [
        ffmpeg, "-y",
        "-f", "lavfi",
        "-i", "testsrc2=size=%dx%d:rate=%d" % (width, height, fps),
        "-t", str(seconds),
    ]
    command += extra
    command += [
        "-c:v", "libx264", "-profile:v", "high", "-bf", "0", "-g", "30",
        "-x264-params", "aud=1", "-pix_fmt", "yuv420p",
        "-f", "h264", path,
    ]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def ensure_stream(ffmpeg, width, height, fps, seconds=3):
    path = os.path.join(
        tempfile.gettempdir(), "sidetab-testsrc-%dx%d-%d.h264" % (width, height, fps)
    )
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    print("generating %dx%d @ %d with ffmpeg" % (width, height, fps), flush=True)
    encode(ffmpeg, fps, (width, height), seconds, [], path)
    return path


def ensure_tile_streams(ffmpeg, width, height, fps, tiles_x, tiles_y, seconds=3):
    """One H.264 file per tile, each cropped from the same full-size testsrc2 picture."""
    tile_w, tile_h = tile_grid(width, height, tiles_x, tiles_y)
    paths = []
    for row in range(tiles_y):
        for column in range(tiles_x):
            path = os.path.join(
                tempfile.gettempdir(),
                "sidetab-testsrc2-%dx%d-%d-%dx%d-%d.h264"
                % (width, height, fps, tiles_x, tiles_y, row * tiles_x + column),
            )
            if not os.path.exists(path) or os.path.getsize(path) == 0:
                print(
                    "generating %dx%d @ %d tile %d,%d of %dx%d" % (width, height, fps, column, row, tiles_x, tiles_y),
                    flush=True,
                )
                crop = "crop=%d:%d:%d:%d" % (tile_w, tile_h, column * tile_w, row * tile_h)
                encode(ffmpeg, fps, (width, height), seconds, ["-vf", crop], path)
            paths.append(path)
    return [load_aus(path) for path in paths]


def load_stream(args, cache, cache_lock, ffmpeg, width, height, fps, tiles_x, tiles_y):
    with cache_lock:
        if args.file:
            key = ("file", args.file)
            if key not in cache:
                cache[key] = [load_aus(args.file)]
            return cache[key]
        if tiles_x * tiles_y > 1:
            key = ("tiles", width, height, fps, tiles_x, tiles_y)
            if key not in cache:
                cache[key] = ensure_tile_streams(ffmpeg, width, height, fps, tiles_x, tiles_y)
            return cache[key]
        key = (width, height, fps)
        if key not in cache:
            path = ensure_stream(ffmpeg, width, height, fps)
            cache[key] = [load_aus(path)]
        return cache[key]


# --- lossless stills test source ---
#
# The picture is drawn here, in plain Python, so the PNGs sent as STILL carry the exact pixels
# the screen must end up with. The video is encoded from the same PNGs, with the ball overlaid
# by ffmpeg at the same integer positions, so the only difference the tablet sees between the
# video and the stills is what H.264 4:2:0 does to the colors. The host name is drawn into the
# picture so two fake hosts are distinguishable on screen and in a pixel comparison.

FONT = {
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "B": ("####.", "#...#", "####.", "#...#", "#...#", "#...#", "####."),
    "C": (".####", "#....", "#....", "#....", "#....", "#....", ".####"),
    "D": ("####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."),
    "E": ("#####", "#....", "####.", "#....", "#....", "#....", "#####"),
    "F": ("#####", "#....", "####.", "#....", "#....", "#....", "#...."),
    "G": (".###.", "#...#", "#....", "#.###", "#...#", "#...#", ".###."),
    "H": ("#...#", "#...#", "#####", "#...#", "#...#", "#...#", "#...#"),
    "I": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "#####"),
    "J": ("..###", "...#.", "...#.", "...#.", "#..#.", "#..#.", ".##.."),
    "K": ("#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"),
    "L": ("#....", "#....", "#....", "#....", "#....", "#....", "#####"),
    "M": ("#...#", "##.##", "#.#.#", "#...#", "#...#", "#...#", "#...#"),
    "N": ("#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"),
    "O": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "P": ("####.", "#...#", "#...#", "####.", "#....", "#....", "#...."),
    "Q": (".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"),
    "R": ("####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"),
    "S": (".####", "#....", "#....", ".###.", "....#", "....#", "####."),
    "T": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."),
    "U": ("#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "V": ("#...#", "#...#", "#...#", "#...#", "#...#", ".#.#.", "..#.."),
    "W": ("#...#", "#...#", "#...#", "#.#.#", "#.#.#", "##.##", "#...#"),
    "X": ("#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"),
    "Y": ("#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."),
    "Z": ("#####", "....#", "...#.", "..#..", ".#...", "#....", "#####"),
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": ("..#..", ".##..", "..#..", "..#..", "..#..", "..#..", "#####"),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": ("####.", "....#", "....#", ".###.", "....#", "....#", "####."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": (".###.", "#....", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "....#", ".###."),
    " ": (".....", ".....", ".....", ".....", ".....", ".....", "....."),
    ".": (".....", ".....", ".....", ".....", ".....", ".....", "..#.."),
    ",": (".....", ".....", ".....", ".....", ".....", "..#..", ".#..."),
    ":": (".....", "..#..", ".....", ".....", ".....", "..#..", "....."),
    "-": (".....", ".....", ".....", ".###.", ".....", ".....", "....."),
    "+": (".....", "..#..", "..#..", "#####", "..#..", "..#..", "....."),
    "/": ("....#", "...#.", "...#.", "..#..", ".#...", ".#...", "#...."),
    "#": (".#.#.", ".#.#.", "#####", ".#.#.", "#####", ".#.#.", ".#.#."),
    "(": ("...#.", "..#..", ".#...", ".#...", ".#...", "..#..", "...#."),
    ")": (".#...", "..#..", "...#.", "...#.", "...#.", "..#..", ".#..."),
    "!": ("..#..", "..#..", "..#..", "..#..", "..#..", ".....", "..#.."),
    "?": (".###.", "#...#", "....#", "...#.", "..#..", ".....", "..#.."),
}

BALL = 40


def fill_rect(buffer, width, height, x, y, rect_width, rect_height, color):
    left = max(0, x)
    right = min(width, x + rect_width)
    if right <= left:
        return
    row = bytes(color) * (right - left)
    size = (right - left) * 3
    for row_index in range(max(0, y), min(height, y + rect_height)):
        start = (row_index * width + left) * 3
        buffer[start:start + size] = row


def draw_text(buffer, width, height, x, y, text, color, scale=1):
    cursor = x
    for character in text:
        glyph = FONT.get(character.upper(), FONT["?"])
        for row_index, row in enumerate(glyph):
            for column_index, pixel in enumerate(row):
                if pixel == "#":
                    fill_rect(
                        buffer, width, height,
                        cursor + column_index * scale,
                        y + row_index * scale,
                        scale, scale, color,
                    )
        cursor += 6 * scale
    return cursor


def render_pattern(width, height, label):
    """White page, 1-px saturated lines, fine colored text and small saturated shapes."""
    buffer = bytearray(b"\xff" * (width * height * 3))
    colors = [
        (255, 0, 0), (0, 150, 0), (0, 0, 255), (220, 0, 220),
        (0, 170, 170), (200, 120, 0), (0, 0, 0),
    ]
    for column in range(0, width, 17):
        color = colors[(column // 17) % len(colors)]
        fill_rect(buffer, width, height, column + 3, 0, 1, height, color)
    for row in range(0, height, 23):
        color = colors[(row // 23 + 3) % len(colors)]
        fill_rect(buffer, width, height, 0, row + 5, width, 1, color)

    fill_rect(buffer, width, height, 0, 0, width, 46, (16, 42, 120))
    draw_text(buffer, width, height, 18, 12, "SIDETAB STILL TEST", (255, 255, 255), 3)
    if label:
        text = label.upper()[:28]
        text_width = len(text) * 12
        draw_text(
            buffer, width, height,
            max(20, width - text_width - 24), 16, text, (255, 255, 255), 2,
        )
    draw_text(buffer, width, height, 18, 56, "PIXEL EXACT 1PX TEXT ABC 0123", (200, 0, 0))
    draw_text(buffer, width, height, 18, 72, "COLORED GLYPHS M W 8 9 !?", (0, 130, 0))
    draw_text(buffer, width, height, 18, 88, "H264 420 BLURS THE THIN COLORS", (0, 0, 200))
    draw_text(buffer, width, height, 18, 104, "THE PNG STILL RESTORES THEM", (190, 90, 0))

    for index in range(48):
        x = 18 + index * 13
        y = 132
        color = colors[index % len(colors)]
        fill_rect(buffer, width, height, x, y, 3, 3, color)
        fill_rect(buffer, width, height, x + 5, y, 7, 1, color)
        fill_rect(buffer, width, height, x + 5, y + 4, 1, 7, color)

    # 1-px diagonals and circles leave the most obvious chroma smear.
    for step in range(180):
        fill_rect(buffer, width, height, 24 + step, 190 + step, 1, 1, colors[step % 3])
    for angle_step in range(64):
        x = int(260 + 70 * math.cos(angle_step * math.pi / 32))
        y = int(300 + 70 * math.sin(angle_step * math.pi / 32))
        fill_rect(buffer, width, height, x, y, 1, 1, (255, 0, 180))

    # 1-px gray ramp, then saturated color steps: unsigned bytes make off-by-one obvious.
    for index in range(256):
        shade = index
        fill_rect(buffer, width, height, 20 + index * 2, 400, 2, 40, (shade, shade, shade))
    for index in range(64):
        red = min(255, index * 5)
        green = min(255, (64 - index) * 4)
        blue = 255 - min(255, index * 3)
        fill_rect(buffer, width, height, 20 + index * 6, 460, 6, 40, (red, green, blue))
    return buffer


def ball_image():
    size = BALL
    buffer = bytearray(size * size * 3)
    for y in range(size):
        for x in range(size):
            edge = 2
            if x < edge or y < edge or x >= size - edge or y >= size - edge:
                color = (0, 0, 0)
            elif x == size // 2 or y == size // 2:
                color = (255, 255, 255)
            else:
                color = (0, 200, 255)
            start = (y * size + x) * 3
            buffer[start:start + 3] = bytes(color)
    return buffer


def paste_ball(buffer, width, height, ball, ball_x, ball_y):
    left = max(0, ball_x)
    right = min(width, ball_x + BALL)
    if right <= left:
        return
    row_size = (right - left) * 3
    for row_index in range(max(0, ball_y), min(height, ball_y + BALL)):
        ball_offset = ((row_index - ball_y) * BALL + (left - ball_x)) * 3
        start = (row_index * width + left) * 3
        buffer[start:start + row_size] = ball[ball_offset:ball_offset + row_size]


def paste_ball_into(buffer, rect, ball, ball_x, ball_y):
    """Pastes the ball into a rectangle's own pixels, clipped to it."""
    x, y, width, height = rect
    left = max(x, ball_x)
    right = min(x + width, ball_x + BALL)
    top = max(y, ball_y)
    bottom = min(y + height, ball_y + BALL)
    if right <= left or bottom <= top:
        return
    row_size = (right - left) * 3
    for row in range(top, bottom):
        source = ((row - ball_y) * BALL + (left - ball_x)) * 3
        target = ((row - y) * width + (left - x)) * 3
        buffer[target:target + row_size] = ball[source:source + row_size]


def ball_positions(width, height, frames):
    x0 = max(40, min(160, width // 4))
    y0 = max(60, min(300, height // 3))
    span = max(1, width - x0 - BALL - x0)
    step_x = max(1, span // max(1, frames - 1))
    step_y = 2
    return [(x0 + index * step_x, y0 + index * step_y) for index in range(frames)]


def png_bytes(width, height, rgb):
    rows = bytearray()
    stride = width * 3
    for row in range(height):
        rows.append(0)
        rows += rgb[row * stride:(row + 1) * stride]

    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data +
            struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n" +
        chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) +
        chunk(b"IDAT", zlib.compress(bytes(rows), 6)) +
        chunk(b"IEND", b"")
    )


def write_png(path, width, height, rgb):
    with open(path, "wb") as handle:
        handle.write(png_bytes(width, height, rgb))


H264_ARGS = [
    "-c:v", "libx264", "-profile:v", "high", "-preset", "veryfast", "-bf", "0",
    "-g", "30", "-x264-params", "aud=1", "-pix_fmt", "yuv420p", "-f", "h264",
]


def encode_looped_image(ffmpeg, image, fps, frames, path, crop=None):
    command = [ffmpeg, "-y", "-framerate", str(fps), "-loop", "1", "-i", image]
    if crop:
        command += ["-vf", "crop=%d:%d:%d:%d" % crop]
    command += ["-frames:v", str(frames)] + H264_ARGS + [path]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def encode_ball_overlay(ffmpeg, background, ball, fps, frames, path, positions, crop=None):
    start = positions[0]
    step_x = positions[1][0] - positions[0][0]
    step_y = positions[1][1] - positions[0][1]
    filters = "overlay=x='%d+n*%d':y='%d+n*%d':eval=frame" % (
        start[0], step_x, start[1], step_y,
    )
    if crop:
        filters += ",crop=%d:%d:%d:%d" % crop
    command = [
        ffmpeg, "-y",
        "-framerate", str(fps), "-loop", "1", "-i", background,
        "-framerate", str(fps), "-loop", "1", "-i", ball,
        "-filter_complex", "[0:v][1:v]" + filters + "[v]",
        "-map", "[v]", "-frames:v", str(frames),
    ] + H264_ARGS + [path]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def ensure_stills_source(ffmpeg, width, height, fps, tiles_x, tiles_y, label):
    """Builds (or reuses) the stills test source. Returns directory, base, ball, positions,
    phase frame counts and streams[phase][tile] lists of access units."""
    safe_label = "".join(c if c.isalnum() else "-" for c in label.lower())[:24] or "host"
    directory = os.path.join(
        tempfile.gettempdir(),
        "sidetab-stills-v%d-%dx%d-%d-%dx%d-%s"
        % (STILL_VERSION, width, height, fps, tiles_x, tiles_y, safe_label),
    )
    os.makedirs(directory, exist_ok=True)
    base_path = os.path.join(directory, "base.png")
    ball_path = os.path.join(directory, "ball.png")
    rest_path = os.path.join(directory, "rest.png")
    marker = os.path.join(directory, "done")

    base = render_pattern(width, height, label)
    ball = ball_image()
    if os.path.exists(marker):
        with open(marker) as handle:
            base_frames, anim_frames, rest_frames = (int(part) for part in handle.read().split())
    else:
        base_frames = max(1, round(3.0 * fps))
        anim_frames = max(2, round(2.0 * fps))
        rest_frames = max(1, round(3.0 * fps))
        positions = ball_positions(width, height, anim_frames)
        rest = bytearray(base)
        paste_ball(rest, width, height, ball, positions[-1][0], positions[-1][1])
        print("building stills test source in %s" % directory, flush=True)
        write_png(base_path, width, height, base)
        write_png(ball_path, BALL, BALL, ball)
        write_png(rest_path, width, height, rest)
        tile_w, tile_h = tile_grid(width, height, tiles_x, tiles_y)
        for row in range(tiles_y):
            for column in range(tiles_x):
                crop = (tile_w, tile_h, column * tile_w, row * tile_h)
                suffix = "%dx%d-%d-%d" % (tiles_x, tiles_y, column, row)
                encode_looped_image(ffmpeg, base_path, fps, base_frames,
                                    os.path.join(directory, "base-%s.h264" % suffix), crop)
                encode_ball_overlay(ffmpeg, base_path, ball_path, fps, anim_frames,
                                    os.path.join(directory, "anim-%s.h264" % suffix),
                                    positions, crop)
                encode_looped_image(ffmpeg, rest_path, fps, rest_frames,
                                    os.path.join(directory, "rest-%s.h264" % suffix), crop)
        with open(marker, "w") as handle:
            handle.write("%d %d %d\n" % (base_frames, anim_frames, rest_frames))
        print("stills test source ready", flush=True)
    positions = ball_positions(width, height, anim_frames)
    streams = []
    for name in ("base", "anim", "rest"):
        tile_streams = []
        for row in range(tiles_y):
            for column in range(tiles_x):
                suffix = "%dx%d-%d-%d" % (tiles_x, tiles_y, column, row)
                tile_streams.append(
                    load_aus(os.path.join(directory, "%s-%s.h264" % (name, suffix)))
                )
        streams.append(tile_streams)
    return directory, base, ball, positions, (base_frames, anim_frames, rest_frames), streams


def choose_hybrid_rungs(hello, width, height):
    """docs/protocol.md §9.1: validate the HELLO hybrid ladder. Returns [(widthPx, heightPx)]."""
    stills = hello.get("stills")
    if not isinstance(stills, list) or "png" not in stills:
        return []
    hybrid = hello.get("hybrid")
    if not isinstance(hybrid, dict):
        return []
    entries = hybrid.get("scaled")
    if not isinstance(entries, list) or not entries:
        return []
    if width <= 0 or height <= 0:
        return []
    aspect = width / height
    rungs = []
    for entry in entries[:4]:
        if not isinstance(entry, dict):
            continue
        rung_width, rung_height = entry.get("widthPx"), entry.get("heightPx")
        max_fps = entry.get("maxFps")
        if not (is_json_int(rung_width) and is_json_int(rung_height) and is_json_int(max_fps)):
            continue
        if rung_width <= 0 or rung_height <= 0 or rung_width > 4096 or rung_height > 4096:
            continue
        if rung_width % 8 or rung_height % 8:
            continue
        if rung_width * rung_height >= width * height:
            continue
        if abs(rung_width / rung_height - aspect) / aspect > 0.01:
            continue
        if max_fps < 30:
            continue
        rungs.append((rung_width, rung_height))
    return rungs


def hybrid_tiles(requested, width, height):
    """Native tile grid for hybrid: --tiles, else 2x2 when the canvas divides cleanly."""
    if requested:
        tiles_x, tiles_y = parse_tiles(requested)
        if width % tiles_x or height % tiles_y:
            raise SystemExit("--tiles %dx%d does not divide the %dx%d canvas" % (tiles_x, tiles_y, width, height))
        if (width // tiles_x) % 2 or (height // tiles_y) % 2:
            raise SystemExit("--tiles %dx%d gives odd tile sizes" % (tiles_x, tiles_y))
        return tiles_x, tiles_y
    tiles_x, tiles_y = 2, 2
    if width % tiles_x or height % tiles_y:
        return 1, 1
    if (width // tiles_x) % 2 or (height // tiles_y) % 2:
        return 1, 1
    return tiles_x, tiles_y


def encode_hybrid_pattern(ffmpeg, background, ball, fps, frames, path, positions,
                          canvas_width, canvas_height, crop=None, scale=None):
    x0, y0 = positions[0]
    if len(positions) > 1:
        step_x = positions[1][0] - x0
        step_y = positions[1][1] - y0
    else:
        step_x, step_y = 0, 0
    if scale:
        target_width, target_height = scale
        x0 = int(round(x0 * target_width / canvas_width))
        y0 = int(round(y0 * target_height / canvas_height))
        step_x = max(1, int(round(step_x * target_width / canvas_width)))
        step_y = max(1, int(round(step_y * target_height / canvas_height)))
        ball_width = max(2, int(round(BALL * target_width / canvas_width)))
        ball_height = max(2, int(round(BALL * target_height / canvas_height)))
        filters = (
            "[0:v]scale=%d:%d[bg];[1:v]scale=%d:%d[ball];[bg][ball]"
            % (target_width, target_height, ball_width, ball_height)
        )
    else:
        filters = "[0:v][1:v]"
    filters += "overlay=x='%d+n*%d':y='%d+n*%d':eval=frame" % (x0, step_x, y0, step_y)
    if crop:
        filters += ",crop=%d:%d:%d:%d" % crop
    command = [
        ffmpeg, "-y",
        "-framerate", str(fps), "-loop", "1", "-i", background,
        "-framerate", str(fps), "-loop", "1", "-i", ball,
        "-filter_complex", filters + "[v]", "-map", "[v]",
        "-frames:v", str(frames),
    ] + HYBRID_ARGS + [path]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def ensure_hybrid_source(ffmpeg, width, height, fps, tiles_x, tiles_y, rungs, label):
    """Native tile streams plus one scaled stream per rung, all with the same moving pattern."""
    safe_label = "".join(c if c.isalnum() else "-" for c in label.lower())[:24] or "host"
    rung_text = "-".join("%dx%d" % rung for rung in rungs[:2])
    directory = os.path.join(
        tempfile.gettempdir(),
        "sidetab-hybrid-v%d-%dx%d-%d-%dx%d-%s-%s"
        % (HYBRID_VERSION, width, height, fps, tiles_x, tiles_y, rung_text, safe_label),
    )
    os.makedirs(directory, exist_ok=True)
    base_path = os.path.join(directory, "base.png")
    ball_path = os.path.join(directory, "ball.png")
    rest_path = os.path.join(directory, "rest.png")
    marker = os.path.join(directory, "done")
    frames = max(1, int(round(HYBRID_SECONDS * fps)))
    if os.path.exists(marker):
        with open(marker) as handle:
            frames = int(handle.read().strip() or frames)
    else:
        base = render_pattern(width, height, label)
        ball = ball_image()
        positions = ball_positions(width, height, frames)
        rest = bytearray(base)
        paste_ball(rest, width, height, ball, positions[-1][0], positions[-1][1])
        print("building hybrid test source in %s" % directory, flush=True)
        write_png(base_path, width, height, base)
        write_png(ball_path, BALL, BALL, ball)
        write_png(rest_path, width, height, rest)
        tile_width, tile_height = tile_grid(width, height, tiles_x, tiles_y)
        for row in range(tiles_y):
            for column in range(tiles_x):
                encode_hybrid_pattern(
                    ffmpeg, base_path, ball_path, fps, frames,
                    os.path.join(directory, "n-%d-%d.h264" % (column, row)),
                    positions, width, height,
                    crop=(tile_width, tile_height, column * tile_width, row * tile_height),
                )
        for index, (rung_width, rung_height) in enumerate(rungs[:2]):
            encode_hybrid_pattern(
                ffmpeg, base_path, ball_path, fps, frames,
                os.path.join(directory, "s%d.h264" % index),
                positions, width, height,
                scale=(rung_width, rung_height),
            )
        with open(marker, "w") as handle:
            handle.write("%d\n" % frames)
        print("hybrid test source ready", flush=True)

    n_streams = []
    for row in range(tiles_y):
        for column in range(tiles_x):
            n_streams.append(load_aus(os.path.join(directory, "n-%d-%d.h264" % (column, row))))
    s_streams = []
    for index in range(min(2, len(rungs))):
        s_streams.append(load_aus(os.path.join(directory, "s%d.h264" % index)))
    if len(s_streams) == 1:
        s_streams.append(s_streams[0])
    with open(rest_path, "rb") as handle:
        rest_png = handle.read()
    return {"frames": frames, "n": n_streams, "s": s_streams, "rest": rest_png}


def load_hybrid_source(args, cache, lock, ffmpeg, width, height, fps, tiles_x, tiles_y, rungs, label):
    key = ("hybrid", width, height, fps, tiles_x, tiles_y, tuple(rungs), label)
    with lock:
        if key not in cache:
            cache[key] = ensure_hybrid_source(
                ffmpeg, width, height, fps, tiles_x, tiles_y, rungs, label)
        return cache[key]


class StillsSender:
    """Tracks settled blocks and sends DIRTY before changed pictures and STILL for quiet ones."""

    QUIET_SECONDS = 0.2

    def __init__(self, width, height, phases, base, ball, positions, streams, tiled):
        self.width = width
        self.height = height
        self.phases = phases
        self.base = base
        self.ball = ball
        self.positions = positions
        self.streams = streams
        self.tiled = tiled
        self.blocks_x = (width + STILL_BLOCK - 1) // STILL_BLOCK
        self.blocks_y = (height + STILL_BLOCK - 1) // STILL_BLOCK
        self.last_change = [[0.0] * self.blocks_x for _ in range(self.blocks_y)]
        self.settled = [[False] * self.blocks_x for _ in range(self.blocks_y)]
        self.phase = 0
        self.index = 0
        self.last_ball = None
        self.full_dirty = True
        self.stills_sent = 0
        self.dirty_sent = 0
        self.keyframes = 0
        self.keyframe_pending = False
        self.last_phase_name = None

    def reset(self):
        self.phase = 0
        self.index = 0
        self.last_ball = None
        self.full_dirty = True
        self.keyframe_pending = True
        self.last_phase_name = None
        self.settled = [[False] * self.blocks_x for _ in range(self.blocks_y)]

    def request_keyframe(self):
        self.keyframe_pending = True

    def tick(self, link, now, pts):
        frames = self.phases[self.phase]
        name = ("base", "anim", "rest")[self.phase]
        if name != self.last_phase_name:
            print("phase %s at %.2fs" % (name, time.time()), flush=True)
            self.last_phase_name = name
        keyframe = self.keyframe_pending
        self.keyframe_pending = False
        if keyframe and name == "anim":
            # The first frame of the animated phase is a keyframe; restart the path there.
            self.index = 0
            self.last_ball = None
            self.full_dirty = True
        if name == "base":
            ball = None
        elif name == "anim":
            ball = self.positions[min(self.index, len(self.positions) - 1)]
        else:
            ball = self.positions[-1]

        dirty = []
        if self.full_dirty:
            dirty = [(0, 0, self.width, self.height)]
        else:
            if self.last_ball is not None and ball != self.last_ball:
                dirty.append(self.block_rect(*self.last_ball))
            if ball is not None and ball != self.last_ball:
                dirty.append(self.block_rect(*ball))
        if dirty:
            self.send_dirty(link, pts, dirty)
            for rect in dirty:
                self.mark(rect, now)
        self.full_dirty = False
        self.last_ball = ball

        # A static phase's first frame shows the same picture, so a keyframe request is answered
        # with it and no DIRTY.
        index = 0 if keyframe else self.index
        tile_streams = self.streams[self.phase]
        if self.tiled:
            mask = (1 << len(tile_streams)) - 1
            for tile, stream in enumerate(tile_streams):
                payload, is_keyframe = stream[min(index, len(stream) - 1)]
                if tile == 0 and is_keyframe:
                    self.keyframes += 1
                link.send(TILE, struct.pack(">QBBB", pts, 1 if is_keyframe else 0, tile, mask) + payload)
        else:
            stream = tile_streams[0]
            payload, is_keyframe = stream[min(index, len(stream) - 1)]
            if is_keyframe:
                self.keyframes += 1
            link.send(FRAME, struct.pack(">QB", pts, 1 if is_keyframe else 0) + payload)

        self.send_stills(link, now, pts, ball)
        self.index += 1
        if self.index >= frames:
            self.index = 0
            self.phase = (self.phase + 1) % len(self.phases)

    def block_rect(self, ball_x, ball_y):
        x0 = max(0, (ball_x // STILL_BLOCK) * STILL_BLOCK)
        y0 = max(0, (ball_y // STILL_BLOCK) * STILL_BLOCK)
        x1 = min(self.width, ((ball_x + BALL + STILL_BLOCK - 1) // STILL_BLOCK) * STILL_BLOCK)
        y1 = min(self.height, ((ball_y + BALL + STILL_BLOCK - 1) // STILL_BLOCK) * STILL_BLOCK)
        return (x0, y0, x1 - x0, y1 - y0)

    def mark(self, rect, now):
        x, y, rect_width, rect_height = rect
        for block_y in range(y // STILL_BLOCK, (y + rect_height - 1) // STILL_BLOCK + 1):
            for block_x in range(x // STILL_BLOCK, (x + rect_width - 1) // STILL_BLOCK + 1):
                if block_y >= self.blocks_y or block_x >= self.blocks_x:
                    continue
                self.last_change[block_y][block_x] = now
                self.settled[block_y][block_x] = False

    def send_dirty(self, link, pts, rects):
        payload = struct.pack(">QH", pts, len(rects))
        for rect in rects:
            payload += struct.pack(">HHHH", *rect)
        link.send(DIRTY, payload)
        self.dirty_sent += 1

    def send_stills(self, link, now, pts, ball):
        for block_y in range(self.blocks_y):
            block_x = 0
            while block_x < self.blocks_x:
                quiet = (
                    not self.settled[block_y][block_x] and
                    now - self.last_change[block_y][block_x] >= self.QUIET_SECONDS
                )
                if not quiet:
                    block_x += 1
                    continue
                start = block_x
                while block_x < self.blocks_x and (
                    not self.settled[block_y][block_x] and
                    now - self.last_change[block_y][block_x] >= self.QUIET_SECONDS
                ):
                    block_x += 1
                rect = self.row_run(start, block_x, block_y)
                if rect is None:
                    continue
                self.send_still(link, pts, ball, rect)
                for column in range(start, block_x):
                    self.settled[block_y][column] = True

    def row_run(self, start_block, end_block, block_y):
        left = start_block * STILL_BLOCK
        top = block_y * STILL_BLOCK
        right = min(self.width, end_block * STILL_BLOCK)
        bottom = min(self.height, (block_y + 1) * STILL_BLOCK)
        if right <= left or bottom <= top:
            return None
        return (left, top, right - left, bottom - top)

    def send_still(self, link, pts, ball, rect):
        x, y, width, height = rect
        image = bytearray(width * height * 3)
        stride = self.width * 3
        for row in range(height):
            source = ((y + row) * self.width + x) * 3
            image[row * width * 3:(row + 1) * width * 3] = self.base[source:source + width * 3]
        if ball is not None:
            paste_ball_into(image, rect, self.ball, ball[0], ball[1])
        link.send(
            STILL,
            struct.pack(">QHHHHB", pts, x, y, width, height, STILL_FORMAT_PNG) +
            png_bytes(width, height, image),
        )
        self.stills_sent += 1


def region_payload(pts, flags, rects, chunks):
    """A raw-codec REGION payload: header, rects, chunk table, chunk bytes (§3.1)."""
    out = bytearray(struct.pack(">QBBH", pts, flags, REGION_CODEC_RAW, len(rects)))
    for rect in rects:
        out += struct.pack(">HHHH", *rect)
    out += struct.pack(">H", len(chunks))
    for chunk in chunks:
        out += struct.pack(">II", len(chunk), len(chunk))
    for chunk in chunks:
        out += chunk
    return bytes(out)


def split_region_chunks(raw):
    """Cuts the raw pixel stream into chunks, 262,144 bytes each unless the count would grow."""
    if not raw:
        return [b""]
    size = REGION_CHUNK_RAW
    if (len(raw) + size - 1) // size > REGION_MAX_CHUNKS:
        size = (len(raw) + REGION_MAX_CHUNKS - 1) // REGION_MAX_CHUNKS
    return [raw[index:index + size] for index in range(0, len(raw), size)]


def region_rect_pixels(base, width, rect, ball, ball_xy):
    """One rect's RGB24 pixels from the base picture with the ball pasted on top."""
    x, y, rect_width, rect_height = rect
    image = bytearray(rect_width * rect_height * 3)
    for row in range(rect_height):
        source = ((y + row) * width + x) * 3
        image[row * rect_width * 3:(row + 1) * rect_width * 3] = base[source:source + rect_width * 3]
    paste_ball_into(image, rect, ball, ball_xy[0], ball_xy[1])
    return image


class RegionsSender:
    """Sends raw-codec REGIONs: a full refresh, then the blocks the moving ball touches."""

    def __init__(self, width, height, base, ball, positions):
        self.width = width
        self.height = height
        self.base = base
        self.ball = ball
        self.positions = positions
        self.blocks_x = (width + STILL_BLOCK - 1) // STILL_BLOCK
        self.blocks_y = (height + STILL_BLOCK - 1) // STILL_BLOCK
        self.index = 0
        self.last_ball = None
        self.refresh = True
        self.regions_sent = 0
        self.refreshes = 0
        self.rects_sent = 0
        self.bytes_sent = 0

    def reset(self):
        self.index = 0
        self.last_ball = None
        self.refresh = True

    def request(self, target):
        if target & 0x04:
            self.refresh = True

    def tick(self, link, pts):
        ball = self.positions[self.index]
        self.index = (self.index + 1) % len(self.positions)
        if self.refresh:
            self.refresh = False
            self.refreshes += 1
            rects = [
                (0, y, self.width, min(STILL_BLOCK, self.height - y))
                for y in range(0, self.height, STILL_BLOCK)
            ]
            self.send(link, pts, REGION_FLAG_REFRESH, rects, ball)
            self.last_ball = ball
            return
        if ball == self.last_ball:
            return
        blocks = set()
        for x, y in (self.last_ball, ball):
            for block_x in range(x // STILL_BLOCK, (x + BALL - 1) // STILL_BLOCK + 1):
                for block_y in range(y // STILL_BLOCK, (y + BALL - 1) // STILL_BLOCK + 1):
                    if 0 <= block_x < self.blocks_x and 0 <= block_y < self.blocks_y:
                        blocks.add((block_x, block_y))
        if not blocks:
            return
        rects = [
            (
                block_x * STILL_BLOCK,
                block_y * STILL_BLOCK,
                min(STILL_BLOCK, self.width - block_x * STILL_BLOCK),
                min(STILL_BLOCK, self.height - block_y * STILL_BLOCK),
            )
            for block_y, block_x in sorted((y, x) for x, y in blocks)
        ]
        self.send(link, pts, 0, rects, ball)
        self.last_ball = ball

    def send(self, link, pts, flags, rects, ball):
        raw = bytearray()
        for rect in rects:
            raw += region_rect_pixels(self.base, self.width, rect, self.ball, ball)
        chunks = split_region_chunks(raw)
        payload = region_payload(pts, flags, rects, chunks)
        link.send(REGION, payload)
        self.regions_sent += 1
        self.rects_sent += len(rects)
        self.bytes_sent += len(payload)
        if flags & REGION_FLAG_REFRESH:
            print("REGION refresh pts=%d rects=%d raw=%d bytes=%d" % (
                pts, len(rects), len(raw), len(payload)), flush=True)


class HybridSender:
    """docs/protocol.md §9.1: prime, native tile sets, two scaled rungs, stills at rest."""

    PHASES = (("n", None), ("s", 0), ("s", 1), ("rest", None))

    def __init__(self, width, height, fps, tiles_x, tiles_y, rungs, source):
        self.width = width
        self.height = height
        self.fps = fps
        self.tiles_x = tiles_x
        self.tiles_y = tiles_y
        self.rungs = rungs
        self.phase_frames = max(1, int(round(HYBRID_SECONDS * fps)))
        self.n_streams = source["n"]
        self.s_streams = source["s"]
        self.rest_png = source["rest"]
        self.tile_mask = (1 << len(self.n_streams)) - 1
        self.reset()

    def reset(self):
        self.phase = 0
        self.phase_index = 0
        self.n_index = 0
        self.s_index = [0, 0]
        self.force_n_key = False
        self.force_s_idr = False
        self.rest_sent = False
        self.pts_index = 0
        self.scaled = 0
        self.dirty = 0
        self.stills = 0
        self.keyframes = 0
        self.pending = []      # (pts, sent_at) for units sent but not acked

    def take_pts(self):
        pts = int(self.pts_index * 1_000_000 / self.fps)
        self.pts_index += 1
        return pts

    def start(self, link):
        self.reset()
        pts = self.take_pts()
        payload, _ = self.s_streams[0][0]
        rung_width, rung_height = self.rungs[0]
        link.send(
            SCALED_FRAME,
            struct.pack(">QBBHH", pts, 0x03, 0, rung_width, rung_height) + payload,
        )
        self.keyframes += 1
        print("hybrid prime pts=%d rung=0 %dx%d bytes=%d" % (
            pts, rung_width, rung_height, len(payload)), flush=True)

    def send_dirty(self, link, pts):
        link.send(DIRTY, struct.pack(">QH", pts, 1) + struct.pack(">HHHH", 0, 0, self.width, self.height))
        self.dirty += 1

    def ack(self, pts):
        self.pending = [entry for entry in self.pending if entry[0] > pts]

    def has_room(self, limit, now):
        self.pending = [entry for entry in self.pending if now - entry[1] <= UNACKED_EXPIRY]
        return len(self.pending) < limit

    def tick(self, link, now):
        name, rung = self.PHASES[self.phase]
        if name in ("n", "s") and not self.has_room(4 if name == "n" else 3, now):
            return False
        if name == "s":
            rung = min(rung, len(self.rungs) - 1)
        pts = self.take_pts()
        if name == "n":
            first = self.phase_index == 0
            index = 0 if (first or self.force_n_key) else self.n_index
            self.force_n_key = False
            self.send_dirty(link, pts)
            if len(self.n_streams) == 1:
                payload, keyframe = self.n_streams[0][min(index, len(self.n_streams[0]) - 1)]
                link.send(FRAME, struct.pack(">QB", pts, 1 if keyframe else 0) + payload)
            else:
                for tile, stream in enumerate(self.n_streams):
                    payload, keyframe = stream[min(index, len(stream) - 1)]
                    link.send(TILE, struct.pack(">QBBB", pts, 1 if keyframe else 0, tile, self.tile_mask) + payload)
            if keyframe:
                self.keyframes += 1
            if first:
                print("hybrid N set pts=%d keyframe=%s tiles=%d" % (
                    pts, keyframe, len(self.n_streams)), flush=True)
            self.n_index = (index + 1) % len(self.n_streams[0])
            self.pending.append((pts, now))
        elif name == "s":
            first = self.phase_index == 0
            index = 0 if (first or self.force_s_idr) else self.s_index[rung]
            self.force_s_idr = False
            stream = self.s_streams[rung]
            payload, keyframe = stream[min(index, len(stream) - 1)]
            self.send_dirty(link, pts)
            rung_width, rung_height = self.rungs[rung]
            link.send(
                SCALED_FRAME,
                struct.pack(">QBBHH", pts, 1 if keyframe else 0, rung, rung_width, rung_height) + payload,
            )
            self.s_index[rung] = (index + 1) % len(stream)
            self.scaled += 1
            if keyframe:
                self.keyframes += 1
            self.pending.append((pts, now))
            if first:
                print("hybrid S%d pts=%d keyframe=%s %dx%d" % (
                    rung, pts, keyframe, rung_width, rung_height), flush=True)
        elif not self.rest_sent:
            self.rest_sent = True
            link.send(
                STILL,
                struct.pack(">QHHHHB", pts, 0, 0, self.width, self.height, STILL_FORMAT_PNG)
                + self.rest_png,
            )
            self.stills += 1
        self.phase_index += 1
        if self.phase_index >= self.phase_frames:
            self.phase_index = 0
            self.phase = (self.phase + 1) % len(self.PHASES)
            next_name, next_rung = self.PHASES[self.phase]
            if next_name == "n":
                self.n_index = 0
            elif next_name == "s":
                self.s_index[next_rung] = 0
            elif next_name == "rest":
                self.rest_sent = False
        return True

    def request(self, target):
        if target & 0x01:
            self.force_n_key = True
        if target & 0x02:
            self.force_s_idr = True


class StreamSession:
    """Everything needed to stream to one client at the size chosen from its HELLO."""

    def __init__(self, connection, hello):
        self.connection = connection
        self.hello = hello
        args = connection.server.args
        self.hybrid = None
        self.regions = None
        self.region_rungs = []
        hybrid_rungs = []
        canvas_width = int(hello.get("widthPx", 1920))
        canvas_height = int(hello.get("heightPx", 1200))
        region_rungs = []
        if args.regions:
            offered = hello.get("regions")
            codecs = offered.get("codecs") if isinstance(offered, dict) else None
            region_rungs = choose_hybrid_rungs(hello, canvas_width, canvas_height)
            if not region_rungs or not isinstance(codecs, list) or "raw" not in codecs:
                print(
                    "regions requested but the HELLO does not qualify "
                    "(needs png stills, a valid hybrid ladder and a raw region codec); "
                    "streaming normally",
                    flush=True,
                )
                region_rungs = []
        if args.hybrid:
            hybrid_rungs = choose_hybrid_rungs(hello, canvas_width, canvas_height)
            if not hybrid_rungs:
                print(
                    "hybrid requested but the HELLO does not qualify "
                    "(needs png stills and a valid ladder); streaming normally",
                    flush=True,
                )
        if region_rungs:
            self.width, self.height = canvas_width, canvas_height
            self.tiles_x, self.tiles_y = 1, 1
            self.fps = min(args.fps, int(hello.get("maxFps", args.fps)))
            self.tiled = False
            self.region_rungs = region_rungs
            if args.size:
                print("regions use the HELLO canvas %dx%d; --size ignored" % (
                    self.width, self.height), flush=True)
            base = render_pattern(self.width, self.height, args.label or args.name)
            self.regions = RegionsSender(
                self.width, self.height, base, ball_image(),
                ball_positions(self.width, self.height, max(2, round(4.0 * self.fps))),
            )
            self.stills = None
            self.streams = []
            print(
                "regions stream %dx%d @ %d fps codec raw rungs %s"
                % (self.width, self.height, self.fps, region_rungs),
                flush=True,
            )
        elif hybrid_rungs:
            self.width, self.height = canvas_width, canvas_height
            self.tiles_x, self.tiles_y = hybrid_tiles(args.tiles, self.width, self.height)
            self.fps = min(args.fps, int(hello.get("maxFps", args.fps)))
            self.tiled = self.tiles_x * self.tiles_y > 1
            if args.size:
                print("hybrid uses the HELLO canvas %dx%d; --size ignored" % (
                    self.width, self.height), flush=True)
            print(
                "hybrid stream %dx%d @ %d fps tiles %dx%d rungs %s"
                % (self.width, self.height, self.fps, self.tiles_x, self.tiles_y, hybrid_rungs),
                flush=True,
            )
            source = load_hybrid_source(
                args, connection.server.stream_cache, connection.server.cache_lock,
                args.ffmpeg, self.width, self.height, self.fps,
                self.tiles_x, self.tiles_y, hybrid_rungs, args.label or args.name,
            )
            self.hybrid = HybridSender(
                self.width, self.height, self.fps, self.tiles_x, self.tiles_y,
                hybrid_rungs, source,
            )
            self.stills = None
            self.streams = []
        else:
            if args.size:
                self.width, self.height, self.fps, self.tiles_x, self.tiles_y = parse_size(
                    args.size, args.fps, hello
                )
            else:
                self.width, self.height, self.fps, self.tiles_x, self.tiles_y = choose_stream(
                    hello, args.prefer, args.fps
                )
            if args.tiles:
                self.tiles_x, self.tiles_y = parse_tiles(args.tiles)
            self.tiled = self.tiles_x * self.tiles_y > 1
            if self.tiled and args.file:
                raise SystemExit("--file does not work with tiles")
            print(
                "stream %dx%d @ %d fps tiles %dx%d (prefer=%s desired=%d)"
                % (self.width, self.height, self.fps, self.tiles_x, self.tiles_y, args.prefer, args.fps),
                flush=True,
            )
            self.stills = None
            if args.stills:
                directory, base, ball, positions, frames, still_streams = ensure_stills_source(
                    args.ffmpeg, self.width, self.height, self.fps, self.tiles_x, self.tiles_y,
                    args.label or args.name,
                )
                self.stills = StillsSender(
                    self.width, self.height, frames, base, ball, positions, still_streams, self.tiled
                )
                print("stills source %s" % directory, flush=True)
                self.streams = still_streams[0]
            else:
                self.streams = load_stream(
                    args, connection.server.stream_cache, connection.server.cache_lock,
                    args.ffmpeg, self.width, self.height, self.fps, self.tiles_x, self.tiles_y,
                )
            if not self.streams or not self.streams[0]:
                raise ValueError("no access units for %dx%d" % (self.width, self.height))
            if self.tiled:
                lengths = {len(stream) for stream in self.streams}
                if len(lengths) != 1:
                    raise ValueError("tiles have different lengths: %s" % sorted(lengths))
                print("tile %dx%d" % tile_grid(self.width, self.height, self.tiles_x, self.tiles_y), flush=True)
        if self.regions is not None:
            self.mask = 0
        else:
            self.mask = self.hybrid.tile_mask if self.hybrid is not None else (1 << len(self.streams)) - 1
        self.index = 0
        self.pace_start = time.time()
        self.pace_sent = 0
        self.started = time.time()
        self.switched = False
        self.sent = 0
        self.keyframes = 0
        self.last_report = time.time()
        self.last_ping = 0.0
        self.rtts = []

    def config(self):
        config = {
            "protocol": PROTOCOL,
            "codec": "h264",
            "widthPx": self.width,
            "heightPx": self.height,
            "fps": self.fps,
            "host": self.connection.server.args.name,
        }
        if self.tiled:
            config["tilesX"] = self.tiles_x
            config["tilesY"] = self.tiles_y
        if self.regions is not None:
            config["acks"] = True
            config["hybrid"] = {
                "native": False,
                "scaled": [{"widthPx": width, "heightPx": height}
                           for width, height in self.region_rungs],
            }
            config["regions"] = {"codec": "raw"}
        elif self.hybrid is not None:
            config["acks"] = True
            config["hybrid"] = {
                "native": True,
                "scaled": [{"widthPx": width, "heightPx": height}
                           for width, height in self.hybrid.rungs],
            }
        return config

    def activate(self, link):
        if self.connection.server.args.delay_config > 0:
            time.sleep(self.connection.server.args.delay_config)
        if self.regions is not None:
            self.regions.reset()
        elif self.stills is not None:
            self.stills.reset()
        self.index = 0
        self.pace_sent = 0
        self.pace_start = time.time()
        self.started = time.time()
        self.switched = False
        self.sent = 0
        self.keyframes = 0
        self.last_report = time.time()
        link.send(CONFIG, json.dumps(self.config()).encode())
        print("CONFIG", self.config(), flush=True)
        if self.hybrid is not None:
            self.hybrid.start(link)

    def tick(self, link, now):
        args = self.connection.server.args
        if self.hybrid is not None:
            sent = self.hybrid.tick(link, now)
            self.pace_sent += 1
            if sent:
                self.sent += 1
                self.keyframes = self.hybrid.keyframes
            return 0.0
        if self.regions is not None:
            due = self.pace_start + self.pace_sent / self.fps
            if now < due:
                return due - now
            pts = int(self.pace_sent * 1_000_000 / self.fps)
            self.regions.tick(link, pts)
            self.pace_sent += 1
            self.sent += 1
            return 0.0
        if args.then_size and not self.switched and now - self.started >= args.then_after:
            self.switched = True
            self.width, self.height, self.fps, self.tiles_x, self.tiles_y = parse_size(
                args.then_size, args.fps, self.hello
            )
            if args.then_tiles:
                self.tiles_x, self.tiles_y = parse_tiles(args.then_tiles)
            self.tiled = self.tiles_x * self.tiles_y > 1
            self.streams = load_stream(
                args, self.connection.server.stream_cache, self.connection.server.cache_lock,
                args.ffmpeg, self.width, self.height, self.fps, self.tiles_x, self.tiles_y,
            )
            self.mask = (1 << len(self.streams)) - 1
            self.index = 0
            self.pace_sent = 0
            self.pace_start = time.time()
            link.send(CONFIG, json.dumps(self.config()).encode())
            print("CONFIG again", self.config(), flush=True)
        due = self.pace_start + self.pace_sent / self.fps
        if now < due:
            return due - now
        pts = int(self.pace_sent * 1_000_000 / self.fps)
        if self.stills is not None:
            self.stills.tick(link, now, pts)
            self.keyframes = self.stills.keyframes
        elif self.tiled:
            for tile, stream in enumerate(self.streams):
                payload, keyframe = stream[self.index]
                header = struct.pack(">QBBB", pts, 1 if keyframe else 0, tile, self.mask)
                link.send(TILE, header + payload)
            if self.index == 0:
                print(
                    "first TILE set: tiles=%d bytes=%d"
                    % (len(self.streams), sum(len(s[self.index][0]) for s in self.streams)),
                    flush=True,
                )
            self.index = (self.index + 1) % len(self.streams[0])
            if keyframe:
                self.keyframes += 1
        else:
            payload, keyframe = self.streams[0][self.index]
            link.send(FRAME, struct.pack(">QB", pts, 1 if keyframe else 0) + payload)
            if self.index == 0:
                print("first FRAME: keyframe=%s bytes=%d" % (keyframe, len(payload)), flush=True)
            self.index = (self.index + 1) % len(self.streams[0])
            if keyframe:
                self.keyframes += 1
        self.sent += 1
        self.pace_sent += 1
        return 0.0

    def report(self, now):
        if now - self.last_report < 1.0:
            return
        self.last_report = now
        elapsed = now - self.started
        rtt = ("%.1f ms" % (min(self.rtts[-10:]) / 1000.0)) if self.rtts else "n/a"
        line = "sent=%d keyframes=%d fps=%.1f rtt=%s" % (
            self.sent, self.keyframes, self.sent / max(elapsed, 0.001), rtt,
        )
        if self.hybrid is not None:
            line += " scaled=%d stills=%d dirty=%d" % (
                self.hybrid.scaled, self.hybrid.stills, self.hybrid.dirty)
        elif self.regions is not None:
            line += " regions=%d refresh=%d rects=%d" % (
                self.regions.regions_sent, self.regions.refreshes, self.regions.rects_sent)
        elif self.stills is not None:
            line += " stills=%d dirty=%d" % (self.stills.stills_sent, self.stills.dirty_sent)
        print(line, flush=True)


class ClientConnection(threading.Thread):
    def __init__(self, server, sock, peer):
        super().__init__(daemon=True)
        self.server = server
        self.sock = sock
        self.peer = peer
        address = ipaddress.ip_address(peer[0].split("%")[0])
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        self.peer_loopback = address.is_loopback
        self.client_id = None
        self.client_name = "tablet"
        self.client_public = None
        self.client_static = None
        self.client_ephemeral = None
        self.commit = None
        self.host_nonce = None
        self.transcript = None
        self.prk = None
        self.known = False
        self.revealed = False
        self.pairing_finished = False
        self.link = None
        self.stream = None
        self.active = False
        self.closed = False
        self.moves = 0
        self.received = 0

    def log(self, message):
        print("[%s] %s" % (self.server.args.name, message), flush=True)

    def run(self):
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock.settimeout(15)
            self.handshake()
        except (EOFError, OSError, ValueError, RuntimeError, AuthFailed) as error:
            if not self.closed:
                self.log("client error: %s" % error)
        finally:
            self.closed = True
            self.server.cancel_pairing(self, "disconnected")
            self.server.client_gone(self)
            try:
                self.sock.close()
            except OSError:
                pass

    def transport_usb(self):
        return self.peer_loopback and not self.server.args.treat_loopback_as_wifi

    def send_cleartext_bye(self, reason, include_protocol=True):
        payload = {"protocol": PROTOCOL, "reason": reason} if include_protocol else {"reason": reason}
        try:
            send_plain(self.sock, BYE, json.dumps(payload, separators=(",", ":")).encode())
        except OSError:
            pass
        self.closed = True

    def send_version_mismatch(self, protocol, name):
        host_hello = {
            "protocol": PROTOCOL,
            "id": self.server.identity.id,
            "name": self.server.args.name,
            "os": self.server.args.os,
            "publicKey": self.server.identity.public_b64,
            "ephemeral": self.server.identity.public_b64,
            "nonce": b64(b"\x00" * 16),
            "known": False,
            "error": "update Sidetab on this tablet",
        }
        try:
            send_plain(self.sock, HOST_HELLO,
                       json.dumps(host_hello, separators=(",", ":")).encode())
        except OSError:
            pass
        self.server.emit({"event": "outdatedClient", "name": name, "protocol": protocol})
        self.log("outdated client %s (protocol %s)" % (name, protocol))
        self.closed = True

    def handshake(self):
        kind, payload, _ = recv_plain(self.sock, MAX_HANDSHAKE)
        if self.server.args.proto == 2:
            self.send_cleartext_bye("invalid handshake", include_protocol=False)
            return
        if kind != CLIENT_HELLO:
            raise ValueError("first message was not CLIENT_HELLO (0x%02x)" % kind)
        if not 1 <= len(payload) <= MAX_HANDSHAKE:
            self.closed = True
            return
        try:
            hello = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.send_cleartext_bye("invalid handshake")
            return
        if not isinstance(hello, dict):
            self.send_cleartext_bye("invalid handshake")
            return
        protocol = hello.get("protocol")
        if not is_json_int(protocol):
            self.send_cleartext_bye("invalid handshake")
            return
        if protocol != PROTOCOL:
            name = hello.get("name")
            name = name.strip()[:64] if isinstance(name, str) else "a tablet"
            self.send_version_mismatch(protocol, name or "a tablet")
            return

        client_id = hello.get("id")
        client_public = decode_b64_exact(hello.get("publicKey"), 65)
        ephemeral_bytes = decode_b64_exact(hello.get("ephemeral"), 65)
        commit = decode_b64_exact(hello.get("commit"), 32)
        if (not isinstance(client_id, str) or client_public is None or client_public[0] != 0x04
                or ephemeral_bytes is None or ephemeral_bytes[0] != 0x04 or commit is None):
            self.send_cleartext_bye("invalid handshake")
            return
        try:
            client_ephemeral_pub = ec.EllipticCurvePublicKey.from_encoded_point(
                ec.SECP256R1(), ephemeral_bytes)
            client_static_pub = ec.EllipticCurvePublicKey.from_encoded_point(
                ec.SECP256R1(), client_public)
        except ValueError:
            self.send_cleartext_bye("invalid handshake")
            return
        if client_id != hashlib.sha256(client_public).digest()[:16].hex():
            self.send_cleartext_bye("invalid handshake")
            return
        name = hello.get("name", "tablet")
        if not isinstance(name, str):
            self.send_cleartext_bye("invalid handshake")
            return
        self.client_id = client_id
        self.client_name = name.strip()[:64] or "tablet"
        self.client_public = client_public
        self.client_static = client_public
        self.client_ephemeral = ephemeral_bytes
        self.commit = commit

        self.host_nonce = os.urandom(16 if self.server.args.short_nonce else NONCE_LEN)
        ephemeral, ephemeral_b64 = self.server.identity.ephemeral()
        host_hello = {
            "protocol": PROTOCOL,
            "id": "0" * 32 if self.server.args.spoof_id else self.server.identity.id,
            "name": self.server.args.name,
            "os": self.server.args.os,
            "publicKey": self.server.identity.public_b64,
            "ephemeral": ephemeral_b64,
            "nonce": b64(self.host_nonce),
        }
        host_payload = json.dumps(host_hello, separators=(",", ":")).encode()
        send_plain(self.sock, HOST_HELLO, host_payload)

        dh1 = ephemeral.exchange(ec.ECDH(), client_ephemeral_pub)
        dh2 = ephemeral.exchange(ec.ECDH(), client_static_pub)
        dh3 = self.server.identity.private.exchange(ec.ECDH(), client_ephemeral_pub)
        self.transcript = transcript_for(payload, host_payload)
        self.prk = hmac.new(self.transcript, dh1 + dh2 + dh3, hashlib.sha256).digest()
        client_to_host = hkdf_expand(self.prk, INFO_C2H, 32)
        host_to_client = hkdf_expand(self.prk, INFO_H2C, 32)
        self.link = FrameLink(self.sock, client_to_host, host_to_client)

        self.known = self.server.trusted.has(self.client_id, b64(self.client_public))
        confirm = b'{"known":true}' if self.known else b'{"known":false}'
        if self.server.args.bad_host_confirm:
            self.link.send_with_bad_key(HOST_CONFIRM, confirm)
        else:
            self.link.send(HOST_CONFIRM, confirm)
        self.server.emit({
            "event": "clientHello",
            "id": self.client_id,
            "name": self.client_name,
            "known": self.known,
            "transport": "usb" if self.transport_usb() else "wifi",
        })
        self.sock.settimeout(None)
        self.await_hello_or_pair()

    def await_hello_or_pair(self):
        while not self.closed:
            try:
                kind, payload = self.link.recv()
            except (EOFError, OSError):
                return
            except (ValueError, RuntimeError, AuthFailed) as error:
                self.log("closed: %s" % error)
                return
            if kind == PAIR_REQUEST:
                if self.revealed:
                    self.closed = True
                    return
                self.revealed = True
                if not self.pair(payload):
                    return
                continue
            if kind == HELLO:
                if not self.server.trusted.has(self.client_id, b64(self.client_public)):
                    self.bye("not paired")
                    return
                try:
                    hello = json.loads(payload.decode())
                except (ValueError, UnicodeDecodeError):
                    self.bye("invalid HELLO")
                    return
                self.start_session(hello)
                return
            if kind == PING:
                self.link.send(HOST_PONG, payload)
                continue
            if kind == PONG:
                continue
            if kind == PAIR_CONFIRM:
                if not self.server.trusted.has(self.client_id, b64(self.client_public)):
                    self.bye("not paired")
                    return
                continue
            self.bye("not paired")
            return

    def pair(self, payload):
        request = parse_pair_request(payload)
        if request is None:
            self.log("invalid PAIR_REQUEST from %s" % self.client_id)
            self.closed = True
            return False
        method, nonce, proof = request
        expected = commit_for(self.client_static, self.client_ephemeral, nonce)
        if not hmac.compare_digest(expected, self.commit):
            self.log("invalid PAIR_REQUEST from %s" % self.client_id)
            self.closed = True
            return False
        if method == "code":
            return self.pair_code(nonce)
        if method == "usb":
            return self.pair_usb()
        return self.pair_qr(proof)

    def pair_code(self, nonce):
        if self.server.claim_pairing(self, "code") == "busy":
            self.bye("busy pairing")
            return False
        code = code_from(self.prk, nonce, self.host_nonce)
        self.server.emit({
            "event": "pairRequest",
            "id": self.client_id,
            "name": self.client_name,
            "code": code,
            "transport": "usb" if self.transport_usb() else "wifi",
        })
        if self.server.args.pair == "prompt":
            print("PAIR_REQUEST id=%s name=%s method=code code=%s" % (
                self.client_id, self.client_name, code), flush=True)
        return self.interactive_pairing("code", time.time() + PAIR_TIMEOUT)

    def pair_usb(self):
        if not self.transport_usb():
            reason = "usb pairing is only allowed over usb"
            try:
                self.link.send(PAIR_RESULT, json.dumps({"accept": False, "reason": reason}).encode())
            except (OSError, ValueError, RuntimeError):
                pass
            self.bye(reason)
            return False
        if self.server.claim_pairing(self, "usb") == "busy":
            self.bye("busy pairing")
            return False
        self.server.emit({
            "event": "usbPairRequest",
            "id": self.client_id,
            "name": self.client_name,
        })
        if self.server.args.pair == "prompt":
            print("PAIR_REQUEST id=%s name=%s method=usb code=" % (
                self.client_id, self.client_name), flush=True)
        return self.interactive_pairing("usb", time.time() + PAIR_TIMEOUT)

    def pair_qr(self, proof):
        token = self.server.qr_token()
        if token is not None:
            expected = hmac.new(token, QR_PROOF_LABEL + self.transcript, hashlib.sha256).digest()
            if not hmac.compare_digest(expected, proof):
                self.server.qr_failed()
                token = None
        if token is None:
            return self.finish_pair(False, "qr code expired or invalid", "qr")
        self.server.qr_consumed()
        self.server.cancel_pairing_for_id(self.client_id, self)
        self.server.replace_other_connections(self)
        return self.finish_pair(True, "qr", "qr")

    def interactive_pairing(self, method, deadline):
        host_accepted = None
        client_accepted = None
        while time.time() < deadline and not self.closed:
            if host_accepted is None:
                if self.server.args.pair == "prompt":
                    answer = self.server.read_answer(0.02)
                    if answer is not None:
                        host_accepted = answer
                else:
                    host_accepted = self.server.args.pair == "accept"
            try:
                readable, _, _ = select.select([self.sock], [], [], 0.02)
            except (OSError, ValueError):
                return False
            if readable:
                try:
                    kind, payload = self.link.recv()
                except (EOFError, OSError):
                    return False
                except (ValueError, RuntimeError, AuthFailed):
                    return False
                if kind == PING:
                    self.link.send(HOST_PONG, payload)
                elif kind == PONG:
                    pass
                elif kind == BYE:
                    return False
                elif kind == PAIR_CONFIRM:
                    try:
                        client_accepted = bool(json.loads(payload.decode()).get("accept", False))
                    except (ValueError, UnicodeDecodeError):
                        client_accepted = False
                elif kind == PAIR_REQUEST:
                    self.closed = True
                    return False
            if host_accepted is False:
                return self.finish_pair(False, "declined by host", method)
            if client_accepted is False:
                return self.finish_pair(False, "declined by tablet", method)
            if method == "usb" and host_accepted is True:
                return self.finish_pair(True, "accepted", method)
            if method == "code" and host_accepted is True and client_accepted is True:
                return self.finish_pair(True, "accepted", method)
        return self.finish_pair(False, "timed out", method)

    def finish_pair(self, accept, reason, method):
        self.pairing_finished = True
        self.server.release_pairing(self)
        if accept:
            self.server.trusted.add(self.client_id, self.client_name, b64(self.client_public))
            self.server.emit({"event": "trusted", "clients": self.server.trusted.snapshot()})
        self.server.emit({
            "event": "pairDone",
            "id": self.client_id,
            "name": self.client_name,
            "accept": accept,
            "reason": reason,
            "method": method,
        })
        try:
            self.link.send(PAIR_RESULT, json.dumps({"accept": accept, "reason": reason}).encode())
        except (OSError, ValueError, RuntimeError):
            pass
        if not accept:
            self.bye(reason)
        return accept

    def cancel_pairing(self, reason):
        if self.pairing_finished:
            return
        self.finish_pair(False, reason, self.server.pending_method(self) or "code")

    def start_session(self, hello):
        if int(hello.get("protocol", 0)) != PROTOCOL:
            self.bye("bad protocol")
            return
        self.server.trusted.touch(self.client_id)
        self.server.register(self)
        self.stream = StreamSession(self, hello)
        self.active = bool(hello.get("active", False))
        self.log(
            "HELLO active=%s modes=%d stills=%s"
            % (self.active, len(hello.get("modes") or []), hello.get("stills"))
        )
        if self.active:
            self.server.set_active(self)
            self.stream.activate(self.link)
        self.loop()

    def activate(self, on):
        if on:
            if self.server.set_active(self):
                self.stream.activate(self.link)
                self.active = True
                self.log("ACTIVATE true")
            else:
                self.bye("busy")
        else:
            if self.server.clear_active(self):
                self.active = False
                self.log("ACTIVATE false")

    def activate_stream(self):
        self.stream.activate(self.link)

    def loop(self):
        args = self.server.args
        deadline = time.time() + args.seconds if args.seconds > 0 else None
        start = time.time()
        try:
            while not self.closed:
                now = time.time()
                if deadline is not None and now >= deadline:
                    self.bye("fake host done")
                    return
                wait = 0.05
                if self.active and self.stream is not None:
                    due = self.stream.pace_start + self.stream.pace_sent / self.stream.fps
                    wait = max(0.0, min(due - now, 0.02))
                readable, _, _ = select.select([self.sock], [], [], wait)
                if readable:
                    kind, payload = self.link.recv()
                    self.handle(kind, payload)
                    continue
                now = time.time()
                if self.active and self.stream is not None:
                    self.stream.tick(self.link, now)
                    self.stream.report(now)
                if now - self.stream.last_ping >= 1.0:
                    self.stream.last_ping = now
                    self.link.send(HOST_PING, struct.pack(">Q", int(now * 1e6)))
        except (EOFError, OSError, ValueError, RuntimeError, AuthFailed) as error:
            if not self.closed:
                self.log("closed: %s" % error)

    def handle(self, kind, payload):
        self.received += 1
        if kind == PING:
            self.link.send(HOST_PONG, payload)
        elif kind == PONG:
            if len(payload) >= 8:
                echoed = struct.unpack(">Q", payload[:8])[0]
                self.stream.rtts.append(time.time() * 1e6 - echoed)
        elif kind == KEYFRAME_REQUEST:
            self.log("KEYFRAME_REQUEST %s" % payload.hex())
            if self.stream is not None:
                if self.stream.hybrid is not None:
                    target = payload[0] if payload else 0x03
                    self.stream.hybrid.request(target)
                elif self.stream.regions is not None:
                    target = payload[0] if payload else 0x03
                    self.stream.regions.request(target)
                elif self.stream.stills is not None:
                    self.stream.stills.request_keyframe()
        elif kind == PRESENTED_ACK:
            if len(payload) >= 8:
                pts = struct.unpack(">Q", payload[:8])[0]
                if self.stream is not None and self.stream.hybrid is not None:
                    self.stream.hybrid.ack(pts)
                if len(payload) >= 16:
                    tablet_us, decode_us = struct.unpack(">II", payload[8:16])
                    self.log("PRESENTED_ACK pts=%d tabletUs=%d decodeUs=%d" % (
                        pts, tablet_us, decode_us))
                else:
                    self.log("PRESENTED_ACK pts=%d bytes=%d" % (pts, len(payload)))
        elif kind == POINTER:
            phase, x, y = struct.unpack(">Bff", payload)
            if phase == 0:
                self.log("POINTER down %.3f,%.3f" % (x, y))
            elif phase == 1:
                self.moves += 1
            elif phase == 2:
                self.log("POINTER up %.3f,%.3f" % (x, y))
        elif kind == SCROLL:
            self.log("SCROLL %.1f,%.1f" % struct.unpack(">ff", payload))
        elif kind == RIGHT_CLICK:
            self.log("RIGHT_CLICK %.3f,%.3f" % struct.unpack(">ff", payload))
        elif kind == ACTIVATE:
            try:
                on = bool(json.loads(payload.decode()).get("active", False))
            except ValueError:
                return
            self.activate(on)
        elif kind == BYE:
            self.closed = True

    def bye(self, reason):
        try:
            self.link.send(BYE, json.dumps({"reason": reason}).encode())
        except (OSError, ValueError, RuntimeError):
            pass
        self.closed = True


class FakeHost:
    def __init__(self, args):
        self.args = args
        self.identity = Identity(args.id_dir)
        self.trusted = TrustedStore(args.id_dir)
        self.lock = threading.Lock()
        self.slot_lock = threading.Lock()
        self.pending = None
        self.clients = []
        self.active = None
        self.stream_cache = {}
        self.cache_lock = threading.Lock()
        self.answers = queue.Queue()
        self.qr_lock = threading.Lock()
        self.qr = None
        if args.qr_token is not None:
            token = os.urandom(16) if args.qr_token == "auto" else decode_qr_token(args.qr_token)
            self.qr = {
                "bytes": token,
                "expires_at": time.monotonic() + args.qr_ttl,
                "failed": 0,
            }
        threading.Thread(target=self._read_stdin, daemon=True).start()

    def _read_stdin(self):
        while True:
            line = sys.stdin.readline()
            if not line:
                self.answers.put(None)
                return
            self.answers.put(line.strip().lower())

    def read_answer(self, timeout):
        """True/False for a y/n line, None when the queue is empty."""
        try:
            line = self.answers.get(timeout=timeout)
        except queue.Empty:
            return None
        if line is None:
            return False
        return line in ("y", "yes")

    def emit(self, obj):
        print(json.dumps(obj, separators=(",", ":")), flush=True)

    def qr_uri(self):
        token = self.qr["bytes"] if self.qr is not None else None
        if token is None:
            return None
        addresses = self.args.qr_addr
        if addresses is None:
            addresses = self.args.host if self.args.host != "0.0.0.0" else "127.0.0.1"
        name = percent_encode(truncate_utf8(self.args.name, 48))
        return "sidetab://pair?v=1&id=%s&n=%s&a=%s&p=%d&t=%s" % (
            self.identity.id, name, addresses, self.args.port, b64url(token))

    def qr_token(self):
        expired = False
        with self.qr_lock:
            if self.qr is None:
                return None
            if time.monotonic() >= self.qr["expires_at"]:
                self.qr = None
                expired = True
            else:
                return self.qr["bytes"]
        if expired:
            self.emit({"event": "pairQR", "expired": True, "reason": "timed out"})
        return None

    def qr_failed(self):
        reason = None
        with self.qr_lock:
            if self.qr is None:
                return
            self.qr["failed"] += 1
            if self.qr["failed"] >= self.args.qr_max_attempts:
                self.qr = None
                reason = "too many failed attempts"
        if reason is not None:
            self.emit({"event": "pairQR", "expired": True, "reason": reason})

    def qr_consumed(self):
        with self.qr_lock:
            self.qr = None

    def claim_pairing(self, client, method):
        old = None
        with self.slot_lock:
            pending = self.pending
            if pending is not None and pending["conn"] is not client:
                if pending["id"] == client.client_id:
                    old = pending["conn"]
                    self.pending = None
                else:
                    return "busy"
            self.pending = {"id": client.client_id, "conn": client, "method": method}
        if old is not None:
            old.cancel_pairing("replaced")
        return "ok"

    def release_pairing(self, client):
        with self.slot_lock:
            if self.pending is not None and self.pending["conn"] is client:
                self.pending = None

    def pending_method(self, client):
        with self.slot_lock:
            if self.pending is not None and self.pending["conn"] is client:
                return self.pending["method"]
            return None

    def cancel_pairing(self, client, reason):
        if client.pairing_finished:
            return
        method = self.pending_method(client)
        if method is None:
            return
        client.finish_pair(False, reason, method)

    def cancel_pairing_for_id(self, client_id, keep):
        old = None
        with self.slot_lock:
            if self.pending is not None and self.pending["id"] == client_id and self.pending["conn"] is not keep:
                old = self.pending["conn"]
                self.pending = None
        if old is not None:
            old.cancel_pairing("replaced")

    def replace_other_connections(self, keep):
        with self.lock:
            others = [c for c in self.clients if c is not keep and c.client_id == keep.client_id]
        for other in others:
            other.bye("replaced")

    def register(self, client):
        with self.lock:
            self.clients.append(client)

    def client_gone(self, client):
        with self.lock:
            if client in self.clients:
                self.clients.remove(client)
            if self.active is client:
                self.active = None
        client.active = False

    def set_active(self, client):
        with self.lock:
            if self.active is not None and self.active is not client:
                previous = self.active
                previous.active = False
                try:
                    previous.link.send(
                        DEACTIVATED,
                        json.dumps({"reason": "another tablet took over"}).encode(),
                    )
                    print("[%s] DEACTIVATED %s" % (self.args.name, previous.client_name), flush=True)
                except (OSError, ValueError, RuntimeError):
                    pass
            self.active = client
            return True

    def clear_active(self, client):
        with self.lock:
            if self.active is client:
                self.active = None
            client.active = False
            return True

    def serve(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((self.args.host, self.args.port))
        listener.listen(8)
        print(
            "listening on %s:%d name=%r id=%s os=%s data=%s"
            % (self.args.host, self.args.port, self.args.name,
               self.identity.id, self.args.os, self.args.id_dir),
            flush=True,
        )
        if self.args.delay_config > 0:
            print("delaying CONFIG by %.1fs" % self.args.delay_config, flush=True)
        uri = self.qr_uri()
        if uri is not None:
            print("QR_URI %s" % uri, flush=True)
        try:
            while True:
                conn, peer = listener.accept()
                print("client %s:%d" % peer, flush=True)
                client = ClientConnection(self, conn, peer)
                client.start()
                if self.args.once:
                    client.join()
                    break
        except KeyboardInterrupt:
            pass
        finally:
            listener.close()
            with self.lock:
                clients = list(self.clients)
            for client in clients:
                client.closed = True
                try:
                    client.sock.close()
                except OSError:
                    pass


def decode_qr_token(text):
    if len(text) != 22 or not re.fullmatch(r"[A-Za-z0-9_-]{22}", text):
        raise SystemExit("--qr-token must be 'auto' or 22 characters of unpadded base64url")
    return base64.urlsafe_b64decode(text + "==")


def vector_fail(step):
    print("VECTORS FAIL: %s" % step, flush=True)
    return 1


def run_self_test_vectors(path):
    step = "load"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            vectors = json.load(handle)

        inputs = vectors["inputs"]
        keys = vectors["keys"]
        derived = vectors["derived"]
        messages = vectors["messages"]

        step = "keys"
        client_static = ec.derive_private_key(int(inputs["clientStaticScalarHex"], 16), ec.SECP256R1())
        client_ephemeral = ec.derive_private_key(int(inputs["clientEphemeralScalarHex"], 16), ec.SECP256R1())
        host_static = ec.derive_private_key(int(inputs["hostStaticScalarHex"], 16), ec.SECP256R1())
        host_ephemeral = ec.derive_private_key(int(inputs["hostEphemeralScalarHex"], 16), ec.SECP256R1())
        cS, cE = point(client_static), point(client_ephemeral)
        hS, hE = point(host_static), point(host_ephemeral)
        if cS.hex() != keys["clientStaticPublicHex"] or cE.hex() != keys["clientEphemeralPublicHex"]:
            return vector_fail(step)
        if hS.hex() != keys["hostStaticPublicHex"] or hE.hex() != keys["hostEphemeralPublicHex"]:
            return vector_fail(step)

        step = "ids"
        if hashlib.sha256(cS).digest()[:16].hex() != keys["clientId"]:
            return vector_fail(step)
        if hashlib.sha256(hS).digest()[:16].hex() != keys["hostId"]:
            return vector_fail(step)

        step = "client hello"
        client_hello = bytes.fromhex(messages["clientHelloHex"])
        parsed = json.loads(client_hello.decode("utf-8"))
        if parsed.get("protocol") != PROTOCOL or parsed.get("id") != keys["clientId"]:
            return vector_fail(step)
        if decode_b64_exact(parsed.get("publicKey"), 65) != cS:
            return vector_fail(step)
        if decode_b64_exact(parsed.get("ephemeral"), 65) != cE:
            return vector_fail(step)
        if decode_b64_exact(parsed.get("commit"), 32) is None:
            return vector_fail(step)

        step = "commit"
        client_nonce = bytes.fromhex(inputs["clientNonceHex"])
        host_nonce = bytes.fromhex(inputs["hostNonceHex"])
        commit = commit_for(cS, cE, client_nonce)
        if commit.hex() != derived["commitHex"]:
            return vector_fail(step)

        step = "transcript"
        host_hello = bytes.fromhex(messages["hostHelloHex"])
        transcript = transcript_for(client_hello, host_hello)
        if transcript.hex() != derived["transcriptHex"]:
            return vector_fail(step)

        step = "keys"
        dh1 = host_ephemeral.exchange(ec.ECDH(), public_key(cE))
        dh2 = host_ephemeral.exchange(ec.ECDH(), public_key(cS))
        dh3 = host_static.exchange(ec.ECDH(), public_key(cE))
        prk = hmac.new(transcript, dh1 + dh2 + dh3, hashlib.sha256).digest()
        if prk.hex() != derived["prkHex"]:
            return vector_fail(step)
        k_c2h = hkdf_expand(prk, INFO_C2H, 32)
        k_h2c = hkdf_expand(prk, INFO_H2C, 32)
        if k_c2h.hex() != derived["kC2HHex"] or k_h2c.hex() != derived["kH2CHex"]:
            return vector_fail(step)

        step = "pair code"
        if code_from(prk, client_nonce, host_nonce) != vectors["pairCode"]["display"]:
            return vector_fail(step)

        step = "qr proof"
        token = bytes.fromhex(inputs["qrTokenHex"])
        proof = hmac.new(token, QR_PROOF_LABEL + transcript, hashlib.sha256).digest()
        if proof.hex() != vectors["qr"]["tokenProofHex"]:
            return vector_fail(step)
        for case in vectors["negative"]:
            if "tokenProofHex" not in case:
                continue
            if "transcriptHex" in case:
                flipped = bytes.fromhex(case["transcriptHex"])
                if hmac.new(token, QR_PROOF_LABEL + flipped, hashlib.sha256).digest().hex() != case["tokenProofHex"]:
                    return vector_fail(step)
            if "tokenHex" in case:
                wrong = bytes.fromhex(case["tokenHex"])
                if hmac.new(wrong, QR_PROOF_LABEL + transcript, hashlib.sha256).digest().hex() != case["tokenProofHex"]:
                    return vector_fail(step)
            if hmac.compare_digest(bytes.fromhex(case["tokenProofHex"]), proof):
                return vector_fail(step)

        step = "frames"
        for direction, key in (("c2h", k_c2h), ("h2c", k_h2c)):
            for entry in vectors["frames"][direction]:
                msg_type = int(entry["type"], 16)
                plaintext = bytes.fromhex(entry["plaintextHex"])
                header = struct.pack(">BI", msg_type, len(plaintext) + GCM_TAG)
                body = AESGCM(key).encrypt(gcm_nonce(entry["counter"]), plaintext, header)
                if (header + body).hex() != entry["wireHex"]:
                    return vector_fail(step + " " + entry["name"])
                if AESGCM(key).decrypt(
                        gcm_nonce(entry["counter"]), body, header).hex() != entry["plaintextHex"]:
                    return vector_fail(step + " " + entry["name"])

        step = "tampered host confirm"
        for case in vectors["negative"]:
            if "ciphertextAndTagHex" in case and "headerHex" in case:
                try:
                    AESGCM(k_h2c).decrypt(
                        gcm_nonce(0), bytes.fromhex(case["ciphertextAndTagHex"]),
                        bytes.fromhex(case["headerHex"]))
                    return vector_fail(step)
                except InvalidTag:
                    pass
    except Exception as exc:  # any exception is a vector failure
        print("VECTORS FAIL: %s (%s)" % (step, exc), flush=True)
        return 1
    print("VECTORS OK", flush=True)
    return 0


def main():
    default_dir = os.path.expanduser("~/.cache/sidetab/fakehost")
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Fake Sidetab v3 host for tablet and probe testing.",
        epilog=(
            "Requires the cryptography package:\n"
            "  python3 -m venv .venv && .venv/bin/pip install cryptography\n"
            "  .venv/bin/python tools/fakehost.py --port 7880\n\n"
            "Identity and trusted clients live in --id-dir (default %s/port-<port>);\n"
            "delete that directory to make the host a new computer.\n"
            % default_dir
        ),
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7880)
    parser.add_argument("--name", default=None, help="display name, default 'Fakehost <port>'")
    parser.add_argument("--os", choices=("macos", "windows"), default="macos")
    parser.add_argument("--id-dir", "--data-dir", dest="id_dir", default=None,
                        help="identity directory; default %s/port-<port>" % default_dir)
    parser.add_argument("--pair", choices=("auto", "accept", "prompt", "reject"), default="prompt",
                        help="host answer for code and usb pairing (auto is an alias of accept)")
    parser.add_argument("--proto", type=int, choices=[2, 3], default=3,
                        help="2 behaves like a v2 host and refuses every v3 CLIENT_HELLO")
    parser.add_argument("--treat-loopback-as-wifi", action="store_true",
                        help="treat 127.0.0.1 as a Wi-Fi peer (refuses usb pairing)")
    parser.add_argument("--qr-token", default=None, metavar="auto|TOKEN",
                        help="create a QR token; 'auto' generates one, or pass 22 base64url chars")
    parser.add_argument("--qr-addr", default=None,
                        help="comma-separated addresses to put in the QR URI")
    parser.add_argument("--qr-ttl", type=float, default=120.0,
                        help="QR token lifetime in seconds")
    parser.add_argument("--qr-max-attempts", type=int, default=5,
                        help="failed QR proofs before the token is cleared")
    parser.add_argument("--bad-host-confirm", action="store_true",
                        help="encrypt HOST_CONFIRM with a key whose first byte is flipped")
    parser.add_argument("--spoof-id", action="store_true",
                        help="HOST_HELLO id of 32 zeros")
    parser.add_argument("--short-nonce", action="store_true",
                        help="send a 16-byte host nonce")
    parser.add_argument("--self-test-vectors", default=None, metavar="PATH",
                        help="check fakehost's crypto against docs/test-vectors/pairing-v3.json")
    parser.add_argument("--size", default=None, help="force the stream size, for example 1280x800")
    parser.add_argument("--tiles", default=None, help="split the stream into a grid, for example 2x2")
    parser.add_argument("--prefer", choices=("sharpness", "smoothness"), default="sharpness")
    parser.add_argument("--fps", type=int, default=60, help="desired fps, capped by the mode")
    parser.add_argument("--file", default=None, help="use this H.264 file instead of ffmpeg testsrc")
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "ffmpeg")
    parser.add_argument("--seconds", type=float, default=0, help="0 loops until stopped")
    parser.add_argument("--then-size", default=None,
                        help="send a second CONFIG of this size after --then-after seconds")
    parser.add_argument("--then-after", type=float, default=5.0, help="seconds before --then-size")
    parser.add_argument("--then-tiles", default=None, help="grid for the second CONFIG, for example 2x2")
    parser.add_argument("--stills", action="store_true",
                        help="test lossless stills: a pixel-exact pattern, STILL and DIRTY messages")
    parser.add_argument("--hybrid", action="store_true",
                        help="test hybrid: a prime, a native tile stream and two scaled rungs, "
                             "when the HELLO offers hybrid and png stills")
    parser.add_argument("--regions", action="store_true",
                        help="test lossless regions: an exact moving block as raw-codec REGIONs, "
                             "when the HELLO offers hybrid and a raw region codec")
    parser.add_argument("--label", default=None,
                        help="draw this label into the stills pattern (default: the host name)")
    parser.add_argument("--delay-config", type=float, default=0.0,
                        help="wait this many seconds between HELLO and CONFIG")
    parser.add_argument("--once", action="store_true", help="exit after the first client")
    args = parser.parse_args()

    if args.self_test_vectors:
        return run_self_test_vectors(args.self_test_vectors)
    if args.pair == "auto":
        args.pair = "accept"
    if args.name is None:
        args.name = "Fakehost %d" % args.port
    if args.id_dir is None:
        args.id_dir = os.path.join(default_dir, "port-%d" % args.port)
    os.makedirs(args.id_dir, exist_ok=True)
    if args.qr_token is not None:
        if args.qr_token != "auto":
            decode_qr_token(args.qr_token)
    if args.qr_ttl <= 0:
        parser.error("--qr-ttl must be positive")
    if args.qr_max_attempts < 1:
        parser.error("--qr-max-attempts must be at least 1")
    if args.stills and (args.file or args.then_size):
        parser.error("--stills does not combine with --file or --then-size")
    if args.hybrid and (args.file or args.then_size):
        parser.error("--hybrid does not combine with --file or --then-size")
    if args.regions and (args.file or args.then_size or args.stills or args.hybrid):
        parser.error("--regions does not combine with --file, --then-size, --stills or --hybrid")

    FakeHost(args).serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
