#!/usr/bin/env python3
"""Headless Sidetab wire-protocol v3 client: tests an engine or fakehost without a tablet.

Requires the `cryptography` package (install in a venv):

    python3 -m venv .venv
    .venv/bin/pip install cryptography
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-data

Pairing is v3 only: commit-reveal CLIENT_HELLO, HOST_HELLO, HOST_CONFIRM, then one of the
three methods (`code`, `usb`, `qr`). There is no automatic pairing.

Usage examples:
    # Basic encrypted stream against an engine that already trusts this probe
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-data --seconds 5

    # Tiled 2400x1600 stream with lossless stills
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-data --size 2400x1600 \\
        --stills --modes '[{"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2}]'

    # Numeric comparison over Wi-Fi (engine with --treat-loopback-as-wifi --control-stdio)
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-wifi --pair accept

    # QR pairing with the URI printed by fakehost or the app
    .venv/bin/python tools/probe.py --qr-uri 'sidetab://pair?v=1&...'

    # Hybrid: the scaled ladder plus PNG stills (canvas 2400x1600 unless --size is given)
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-data --hybrid --seconds 10

    # Standby then activate, or two-client handoff test
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-data --standby --seconds 3
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-data --activate-after 2 --seconds 4
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-two --two-clients

    # Negative paths
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-data --tamper
    .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-data --proto 2
    .venv/bin/python tools/probe.py --port 7879 --burst 20
    .venv/bin/python tools/probe.py --self-test-vectors docs/test-vectors/pairing-v3.json

Exit codes:
    0 OK; 1 other failure; 2 missing dependency; 3 identity mismatch or QR wrong host;
    4 PAIR_RESULT reject; 5 closed without BYE; 6 handshake refused or version mismatch;
    7 BYE during pairing; 8 the host forgot us; 9 we rejected the host's handshake.
"""
import argparse
import base64
import datetime
import hashlib
import hmac
import io
import ipaddress
import json
import os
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
import urllib.parse

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    sys.stderr.write(
        "ERROR: missing Python package 'cryptography'.\n"
        "Set up a venv and run with it:\n"
        "  python3 -m venv .venv\n"
        "  .venv/bin/pip install cryptography\n"
        "  .venv/bin/python tools/probe.py ...\n"
    )
    sys.exit(2)

try:
    from PIL import Image
except ImportError:
    Image = None

HELLO = 0x01
POINTER = 0x02
SCROLL = 0x03
RIGHT_CLICK = 0x04
KEYFRAME_REQUEST = 0x05
PING = 0x06
PONG = 0x07
ACTIVATE = 0x08
PRESENTED = 0x09
PRESENTED_ACK = 0x0A
CLIENT_HELLO = 0x10
PAIR_REQUEST = 0x11
PAIR_CONFIRM = 0x12

CONFIG = 0x81
FRAME = 0x82
TILE = 0x83
STILL = 0x84
DIRTY = 0x85
HOST_PONG = 0x86
BYE = 0x87
HOST_PING = 0x88
DEACTIVATED = 0x89
TELEMETRY = 0x8A
CURSOR_SHAPE = 0x8B
CURSOR_POS = 0x8C
SCALED_FRAME = 0x8D
REGION = 0x8E
HOST_HELLO = 0x90
PAIR_RESULT = 0x91
HOST_CONFIRM = 0x92

BLOCK_SIZE = 64
PNG_SIG = b"\x89PNG\r\n\x1a\n"

HYBRID_SCALED = [
    {"widthPx": 1632, "heightPx": 1088, "maxFps": 60},
    {"widthPx": 1440, "heightPx": 960, "maxFps": 60},
    {"widthPx": 1200, "heightPx": 800, "maxFps": 60},
]
MAX_UNACKED_TILE = 4
MAX_UNACKED_SINGLE = 3
UNACKED_EXPIRY = 0.5
ACK_TABLET_US = 8000
ACK_DECODE_US = 5000

PROTOCOL = 3
COMMIT_LABEL = b"sidetab v3 commit"
INFO_C2H = b"sidetab v3 client to host"
INFO_H2C = b"sidetab v3 host to client"
PAIR_CODE_LABEL = b"sidetab v3 pair code"
QR_PROOF_LABEL = b"sidetab v3 qr pair"
NONCE_LEN = 32
MAX_COUNTER = 1 << 31
MAX_HANDSHAKE = 65536

# Monotonic timestamps for --timings (client-side connection and stream measurements).
def shared_monotonic_ns():
    if hasattr(time, "clock_gettime_ns"):
        try:
            return time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        except (AttributeError, OSError):
            pass
    return time.perf_counter_ns()


_TIMING = {"tcp_connected": None}
MAX_ENC_FRAME = 16 * 1024 * 1024 + 16
HOST_CONFIRM_TIMEOUT = 5.0


class AuthFailed(Exception):
    """A frame did not decrypt: fatal, close without BYE."""


class WrongHost(Exception):
    """HOST_HELLO answered with an id other than the one we expected."""



def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write(path, data, mode=0o600, durable=True):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if durable:
                os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def device_id_from_pubkey(pub_bytes):
    return hashlib.sha256(pub_bytes).digest()[:16].hex()


def pubkey_x963(private_key):
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )


def parse_x963_pubkey(pub_bytes):
    if len(pub_bytes) != 65 or pub_bytes[0] != 0x04:
        raise ValueError("public key must be 65-byte uncompressed SEC1 point")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub_bytes)


def is_json_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def b64(data):
    return base64.b64encode(data).decode("ascii")


def hkdf_extract(salt, ikm):
    return hmac.new(salt, ikm, hashlib.sha256).digest()


def hkdf_expand(prk, info, length):
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def commit_for(client_static, client_ephemeral, client_nonce):
    return hashlib.sha256(
        COMMIT_LABEL + client_static + client_ephemeral + client_nonce
    ).digest()


def transcript_for(client_hello, host_hello):
    return hashlib.sha256(
        struct.pack(">I", len(client_hello)) + client_hello
        + struct.pack(">I", len(host_hello)) + host_hello
    ).digest()


def pair_code_for(prk, client_nonce, host_nonce):
    okm = hkdf_expand(prk, PAIR_CODE_LABEL + client_nonce + host_nonce, 8)
    value = int.from_bytes(okm, "big") % 1_000_000
    return "%03d %03d" % (value // 1000, value % 1000)


def qr_token_proof(token, transcript):
    return hmac.new(token, QR_PROOF_LABEL + transcript, hashlib.sha256).digest()


def encode_b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def decode_b64url(text, raw_length):
    encoded_length = (raw_length * 4 + 2) // 3
    if not isinstance(text, str) or len(text) != encoded_length:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{%d}" % encoded_length, text):
        return None
    try:
        return base64.urlsafe_b64decode(text + "=" * (-encoded_length % 4))
    except (ValueError, TypeError):
        return None


def decode_b64url_32(text):
    return decode_b64url(text, 32)


def decode_b64_exact(value, length):
    if not isinstance(value, str):
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, TypeError):
        return None
    return raw if len(raw) == length else None


def flip_first(data):
    return bytes([data[0] ^ 0x01]) + bytes(data[1:])


def gcm_nonce(counter):
    if not 0 <= counter < MAX_COUNTER:
        raise ValueError("frame counter out of range")
    return b"\x00\x00\x00\x00" + struct.pack(">Q", counter)


def seal_frame(key, counter, msg_type, plaintext):
    header = struct.pack(">BI", msg_type, len(plaintext) + 16)
    return header + AESGCM(key).encrypt(gcm_nonce(counter), plaintext, header)


def open_frame(key, counter, msg_type, body):
    header = struct.pack(">BI", msg_type, len(body))
    try:
        return AESGCM(key).decrypt(gcm_nonce(counter), body, header)
    except InvalidTag:
        raise AuthFailed("AES-GCM authentication failed")


class EphemeralIdentity:
    """A throwaway client identity that never touches disk (--burst)."""

    def __init__(self):
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.public_key_bytes = pubkey_x963(self.private_key)
        self.public_key_b64 = b64(self.public_key_bytes)
        self.id = device_id_from_pubkey(self.public_key_bytes)



class ClientIdentityStore:
    def __init__(self, data_dir):
        self.data_dir = os.path.expanduser(data_dir)
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        self.key_path = os.path.join(self.data_dir, "identity.key")
        self.hosts_path = os.path.join(self.data_dir, "hosts.json")
        self.private_key = self._load_or_create_key()
        self.public_key_bytes = pubkey_x963(self.private_key)
        self.public_key_b64 = base64.b64encode(self.public_key_bytes).decode("ascii")
        self.id = device_id_from_pubkey(self.public_key_bytes)
        self.hosts = self._load_hosts()

    def _load_or_create_key(self):
        if os.path.exists(self.key_path):
            with open(self.key_path, "rb") as handle:
                raw = handle.read()
            if len(raw) != 32:
                raise ValueError("identity.key must be 32 raw P-256 scalar bytes")
            return ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
        key = ec.generate_private_key(ec.SECP256R1())
        raw = key.private_numbers().private_value.to_bytes(32, "big")
        atomic_write(self.key_path, raw, 0o600)
        return key

    def _load_hosts(self):
        if not os.path.exists(self.hosts_path):
            return []
        with open(self.hosts_path, "r", encoding="utf-8") as handle:
            obj = json.load(handle)
        return list(obj.get("hosts", []))

    def _save_hosts(self, durable=True):
        data = json.dumps({"hosts": self.hosts}, sort_keys=True, indent=2).encode("utf-8")
        atomic_write(self.hosts_path, data, 0o600, durable=durable)

    def find_by_id(self, host_id):
        for entry in self.hosts:
            if entry.get("id") == host_id:
                return entry
        return None

    def find_by_endpoint(self, address, port):
        for entry in self.hosts:
            if entry.get("lastAddress") == address and entry.get("lastPort") == port:
                return entry
        return None

    def save_host(self, host_id, name, public_key_b64, address, port):
        now = utc_now_iso()
        for entry in self.hosts:
            if entry.get("id") == host_id:
                entry["name"] = name
                entry["publicKey"] = public_key_b64
                entry["lastAddress"] = address
                entry["lastPort"] = port
                entry["lastSeen"] = now
                self._save_hosts()
                return
        self.hosts.append({
            "id": host_id,
            "name": name,
            "publicKey": public_key_b64,
            "lastAddress": address,
            "lastPort": port,
            "pairedAt": now,
            "lastSeen": now,
        })
        self._save_hosts()

    def touch_host(self, host_id, name, address, port):
        for entry in self.hosts:
            if entry.get("id") == host_id:
                entry["name"] = name
                entry["lastAddress"] = address
                entry["lastPort"] = port
                entry["lastSeen"] = utc_now_iso()
                # Reconnect bookkeeping is not crash-critical; keep it off the fsync path.
                self._save_hosts(durable=False)
                return


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("connection closed")
        buf.extend(chunk)
    return bytes(buf)


def send_raw(sock, msg_type, payload=b""):
    sock.sendall(struct.pack(">BI", msg_type, len(payload)) + payload)


def recv_raw(sock, max_len=MAX_HANDSHAKE):
    header = recv_exact(sock, 5)
    msg_type, length = struct.unpack(">BI", header)
    if length > max_len:
        raise ValueError("frame too long")
    payload = recv_exact(sock, length) if length > 0 else b""
    return msg_type, payload


class EncryptedConnection:
    def __init__(self, sock, send_key, recv_key, host_hello, known, transcript, prk,
                 client_nonce, host_nonce):
        self.sock = sock
        self._send_aead = AESGCM(send_key)
        self._recv_aead = AESGCM(recv_key)
        self.send_counter = 0
        self.recv_counter = 0
        self.host_hello = host_hello
        self.known = known
        self.transcript = transcript
        self.prk = prk
        self.client_nonce = client_nonce
        self.host_nonce = host_nonce
        self.pair_code = pair_code_for(prk, client_nonce, host_nonce)
        self.closed = False

    def fileno(self):
        return self.sock.fileno()

    def _nonce(self, counter):
        return b"\x00\x00\x00\x00" + struct.pack(">Q", counter)

    def send(self, msg_type, payload=b""):
        if self.send_counter >= MAX_COUNTER:
            raise RuntimeError("frame counter exhausted")
        counter = self.send_counter
        self.send_counter += 1
        header = struct.pack(">BI", msg_type, len(payload) + 16)
        ct = self._send_aead.encrypt(self._nonce(counter), payload, header)
        self.sock.sendall(header + ct)

    def send_tampered(self, msg_type, payload=b""):
        if self.send_counter >= MAX_COUNTER:
            raise RuntimeError("frame counter exhausted")
        counter = self.send_counter
        self.send_counter += 1
        header = struct.pack(">BI", msg_type, len(payload) + 16)
        ct = bytearray(self._send_aead.encrypt(self._nonce(counter), payload, header))
        ct[-1] ^= 0x01
        self.sock.sendall(header + bytes(ct))

    def recv(self, timeout=None):
        if timeout is not None:
            self.sock.settimeout(timeout)
        header = recv_exact(self.sock, 5)
        msg_type, length = struct.unpack(">BI", header)
        if length < 16:
            raise ValueError("encrypted frame length %d < 16" % length)
        if length > MAX_ENC_FRAME:
            raise ValueError("frame too long")
        body = recv_exact(self.sock, length)
        if self.recv_counter >= MAX_COUNTER:
            raise RuntimeError("frame counter exhausted")
        counter = self.recv_counter
        self.recv_counter += 1
        try:
            plaintext = self._recv_aead.decrypt(self._nonce(counter), body, header)
        except InvalidTag:
            raise AuthFailed("AES-GCM authentication failed")
        return msg_type, plaintext

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.sock.close()
            except OSError:
                pass


class IdentityMismatchError(RuntimeError):
    pass


def reject_handshake(line, code):
    print(line, flush=True)
    sys.exit(code)


def _read_reason(payload):
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, payload.decode("utf-8", "replace")
    if isinstance(obj, dict):
        reason = obj.get("reason")
        return obj, reason if isinstance(reason, str) else ""
    return None, payload.decode("utf-8", "replace")


def _parse_client_reply(host_hello_bytes, expect_host_id):
    """Run every client HOST_HELLO check in docs/pairing.md §2. Returns the parsed fields."""
    try:
        host_hello = json.loads(host_hello_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("not a JSON object")
    if not isinstance(host_hello, dict):
        raise ValueError("not a JSON object")
    protocol = host_hello.get("protocol")
    if not is_json_int(protocol):
        raise ValueError("protocol is not an integer")
    host_id = host_hello.get("id")
    if not isinstance(host_id, str):
        raise ValueError("id is not a string")
    host_pub_bytes = decode_b64_exact(host_hello.get("publicKey"), 65)
    if host_pub_bytes is None:
        raise ValueError("publicKey is not 65 bytes of base64")
    try:
        parse_x963_pubkey(host_pub_bytes)
    except ValueError:
        raise ValueError("publicKey is not a valid point")
    host_eph_bytes = decode_b64_exact(host_hello.get("ephemeral"), 65)
    if host_eph_bytes is None:
        raise ValueError("ephemeral is not 65 bytes of base64")
    try:
        host_eph_pub = parse_x963_pubkey(host_eph_bytes)
    except ValueError:
        raise ValueError("ephemeral is not a valid point")
    host_nonce = decode_b64_exact(host_hello.get("nonce"), NONCE_LEN)
    if host_nonce is None:
        raise ValueError("nonce is not %d bytes" % NONCE_LEN)
    if host_id != device_id_from_pubkey(host_pub_bytes):
        raise ValueError("id does not match publicKey")
    os_name = host_hello.get("os")
    name = host_hello.get("name")
    if not isinstance(os_name, str):
        raise ValueError("os is not a string")
    if not isinstance(name, str):
        raise ValueError("name is not a string")
    if expect_host_id is not None and host_id != expect_host_id:
        raise WrongHost("host id %s != expected %s" % (host_id, expect_host_id))
    return host_hello, host_id, host_pub_bytes, host_eph_bytes, host_eph_pub, host_nonce, os_name, name or "computer"


def connect_once_refused(address, timeout=5.0):
    """Windows retries a refused connect for 500 ms; without retries it shows when the port opens."""
    if os.name != "nt":
        return socket.create_connection(address, timeout=timeout)
    import ctypes
    from ctypes import wintypes

    class InitialRto(ctypes.Structure):
        _fields_ = [("Rtt", ctypes.c_ushort), ("MaxSynRetransmissions", ctypes.c_ubyte)]

    family, kind, proto, _, target = socket.getaddrinfo(address[0], address[1], 0, socket.SOCK_STREAM)[0]
    sock = socket.socket(family, kind, proto)
    params = InitialRto(0xFFFF, 0xFE)  # default RTT, no SYN retransmissions
    returned = wintypes.DWORD(0)
    sio_tcp_initial_rto = 0x98000011
    ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
    ws2.WSAIoctl.argtypes = [
        ctypes.c_size_t, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p]
    if ws2.WSAIoctl(sock.fileno(), sio_tcp_initial_rto, ctypes.byref(params), ctypes.sizeof(params),
                    None, 0, ctypes.byref(returned), None, None) != 0:
        sock.close()
        raise RuntimeError("SIO_TCP_INITIAL_RTO failed: %d" % ctypes.get_last_error())
    sock.settimeout(timeout)
    try:
        sock.connect(target)
    except OSError:
        sock.close()
        raise
    return sock


def connect_when_listening(address, limit_s=15.0):
    """Connects as soon as the port opens.

    On Windows a refused connect can take a timer tick (about 11 ms) to fail, which charged that
    wait to any engine that opens its port late. So a new attempt starts every millisecond.
    """
    won, lock = [], threading.Lock()

    def attempt():
        try:
            sock = connect_once_refused(address)
        except OSError:
            return
        with lock:
            if won:
                sock.close()
            else:
                won.append(sock)

    deadline = time.perf_counter() + limit_s
    while not won:
        if time.perf_counter() >= deadline:
            raise OSError("port %d did not open" % address[1])
        if os.name == "nt":
            threading.Thread(target=attempt, daemon=True).start()
            time.sleep(0.001)
        else:
            attempt()
            time.sleep(0.0005)
    return won[0]


def connect_and_handshake(host, port, store, client_name, allow_new_host=False,
                          expect_host_id=None, proto=PROTOCOL):
    start_ns = _TIMING.get("start_ns")
    if start_ns is None:
        sock = socket.create_connection((host, port), timeout=5)
    else:
        sock = connect_when_listening((host, port))
    _TIMING["tcp_connected"] = time.perf_counter()
    _TIMING["connected_ns"] = shared_monotonic_ns()
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(10)

    if proto == 2:
        hello_v2 = {
            "protocol": 2,
            "id": store.id,
            "name": client_name,
            "publicKey": store.public_key_b64,
            "ephemeral": b64(pubkey_x963(ec.generate_private_key(ec.SECP256R1()))),
            "nonce": b64(os.urandom(16)),
        }
        send_raw(sock, CLIENT_HELLO, json.dumps(hello_v2, separators=(",", ":")).encode("utf-8"))
        msg_type, reply = recv_raw(sock, MAX_HANDSHAKE)
        sock.close()
        if msg_type == HOST_HELLO:
            try:
                obj = json.loads(reply.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                obj = {}
            if isinstance(obj, dict) and obj.get("protocol") == 3 and isinstance(obj.get("error"), str):
                reject_handshake("VERSION_MISMATCH host_protocol=3 error=%s" % obj["error"], 6)
        elif msg_type == BYE:
            _, reason = _read_reason(reply)
            reject_handshake("HANDSHAKE_BYE reason=%s" % reason, 6)
        reject_handshake("ERROR: unexpected v2 handshake reply type 0x%02x" % msg_type, 1)

    client_nonce = os.urandom(NONCE_LEN)
    eph_priv = ec.generate_private_key(ec.SECP256R1())
    eph_pub = pubkey_x963(eph_priv)
    commit = commit_for(store.public_key_bytes, eph_pub, client_nonce)

    client_hello = {
        "protocol": PROTOCOL,
        "id": store.id,
        "name": client_name,
        "publicKey": store.public_key_b64,
        "ephemeral": b64(eph_pub),
        "commit": b64(commit),
    }
    client_hello_bytes = json.dumps(client_hello, separators=(",", ":")).encode("utf-8")
    send_raw(sock, CLIENT_HELLO, client_hello_bytes)

    try:
        msg_type, reply = recv_raw(sock, MAX_HANDSHAKE)
    except (EOFError, ConnectionResetError, OSError):
        sock.close()
        reject_handshake("HANDSHAKE_FAILED reason=connection closed", 1)
    except ValueError as exc:
        sock.close()
        reject_handshake("HOST_HELLO_REJECTED reason=%s" % exc, 9)

    if msg_type == BYE:
        obj, reason = _read_reason(reply)
        sock.close()
        if isinstance(obj, dict) and obj.get("protocol") == 3:
            reject_handshake("HANDSHAKE_BYE reason=%s" % reason, 6)
        reject_handshake("VERSION_MISMATCH host_protocol=unknown error=%s" % reason, 6)
    if msg_type != HOST_HELLO:
        sock.close()
        reject_handshake("HOST_HELLO_REJECTED reason=unexpected type 0x%02x" % msg_type, 9)
    _TIMING["protocol_reply_ns"] = shared_monotonic_ns()

    try:
        raw_protocol = json.loads(reply.decode("utf-8")).get("protocol") if reply else None
    except (ValueError, UnicodeDecodeError, AttributeError):
        raw_protocol = None
    if is_json_int(raw_protocol) and raw_protocol != PROTOCOL:
        error = ""
        try:
            error = json.loads(reply.decode("utf-8")).get("error") or ""
        except (ValueError, UnicodeDecodeError, AttributeError):
            pass
        sock.close()
        reject_handshake("VERSION_MISMATCH host_protocol=%d error=%s" % (raw_protocol, error), 6)

    try:
        (host_hello, host_id, host_pub_bytes, host_eph_bytes, host_eph_pub,
         host_nonce, os_name, host_name) = _parse_client_reply(reply, expect_host_id)
    except WrongHost:
        sock.close()
        raise
    except ValueError as exc:
        sock.close()
        reject_handshake("HOST_HELLO_REJECTED reason=%s" % exc, 9)

    host_pub_b64 = b64(host_pub_bytes)
    host_static_pub = parse_x963_pubkey(host_pub_bytes)

    existing_by_id = store.find_by_id(host_id)
    if existing_by_id is not None and existing_by_id.get("publicKey") != host_pub_b64:
        sock.close()
        raise IdentityMismatchError(
            "stored key for id %s does not match the host's public key" % host_id
        )

    if existing_by_id is None and not allow_new_host:
        existing_at_endpoint = store.find_by_endpoint(host, port)
        if existing_at_endpoint is not None and existing_at_endpoint.get("publicKey") != host_pub_b64:
            sock.close()
            raise IdentityMismatchError(
                "host identity changed at %s:%d: expected id=%s (%s), got id=%s (%s)" % (
                    host, port,
                    existing_at_endpoint.get("id"), existing_at_endpoint.get("name"),
                    host_id, host_hello.get("name"),
                )
            )

    dh1 = eph_priv.exchange(ec.ECDH(), host_eph_pub)
    dh2 = store.private_key.exchange(ec.ECDH(), host_eph_pub)
    dh3 = eph_priv.exchange(ec.ECDH(), host_static_pub)
    ikm = dh1 + dh2 + dh3
    transcript = transcript_for(client_hello_bytes, reply)
    prk = hkdf_extract(transcript, ikm)
    del ikm
    k_c2h = hkdf_expand(prk, INFO_C2H, 32)
    k_h2c = hkdf_expand(prk, INFO_H2C, 32)

    conn = EncryptedConnection(sock, k_c2h, k_h2c, host_hello, False, transcript, prk,
                               client_nonce, host_nonce)

    try:
        frame_type, confirm = conn.recv(timeout=HOST_CONFIRM_TIMEOUT)
    except socket.timeout:
        conn.close()
        reject_handshake("HOST_CONFIRM_FAILED reason=timed out", 9)
    except (EOFError, ConnectionResetError):
        conn.close()
        reject_handshake("HOST_CONFIRM_FAILED reason=connection closed", 9)
    except AuthFailed:
        conn.close()
        reject_handshake("HOST_CONFIRM_FAILED reason=authentication failed", 9)
    except (ValueError, RuntimeError) as exc:
        conn.close()
        reject_handshake("HOST_CONFIRM_FAILED reason=%s" % exc, 9)
    if frame_type != HOST_CONFIRM:
        conn.close()
        reject_handshake("HOST_CONFIRM_FAILED reason=unexpected type 0x%02x" % frame_type, 9)
    try:
        confirm_obj = json.loads(confirm.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        confirm_obj = None
    if not isinstance(confirm_obj, dict) or not isinstance(confirm_obj.get("known"), bool):
        conn.close()
        reject_handshake("HOST_CONFIRM_FAILED reason=malformed HOST_CONFIRM", 9)
    conn.known = confirm_obj["known"]
    conn.host_hello = dict(host_hello, name=host_name)

    locally_trusted = existing_by_id is not None and existing_by_id.get("publicKey") == host_pub_b64
    return conn, locally_trusted


def drain_bye(conn, timeout=1.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            frame_type, _ = conn.recv(timeout=max(0.05, deadline - time.time()))
        except (socket.timeout, EOFError, ConnectionResetError, AuthFailed, ValueError, RuntimeError):
            return
        if frame_type == BYE:
            return


def ensure_paired(conn, store, host, port, locally_trusted, pair_mode, pair_method="code",
                  confirm_delay=0.0, pair_timeout=70.0, force_pair=False,
                  qr=None, bad_commit=False, malformed=False):
    """Pair per docs/pairing.md §4, or exit with the documented code."""
    if pair_mode == "auto":
        pair_mode = "accept"
    host_hello = conn.host_hello
    known = conn.known
    host_id = host_hello["id"]
    host_name = host_hello.get("name", "host")
    host_pub_b64 = host_hello["publicKey"]

    print("HANDSHAKE client_id=%s host_id=%s host_name=%r os=%s known=%s local_trust=%s" % (
        store.id, host_id, host_name, host_hello.get("os"), known, locally_trusted
    ), flush=True)

    if locally_trusted and known and not force_pair:
        store.touch_host(host_id, host_name, host, port)
        print("already paired with %r (%s), skipping pairing" % (host_name, host_id), flush=True)
        return True

    if locally_trusted and not known and pair_mode == "none":
        print("HOST_FORGOT host_id=%s" % host_id, flush=True)
        sys.exit(8)

    if pair_mode == "none":
        print("skipping PAIR_REQUEST (--pair none)", flush=True)
        return True

    if malformed:
        payload = b'{"method":"code"}'
    else:
        nonce = conn.client_nonce
        if bad_commit:
            nonce = flip_first(nonce)
        request = {"method": pair_method, "nonce": b64(nonce)}
        if pair_method == "qr":
            if not qr or not qr.get("token"):
                print("ERROR: QR pairing needs a token (--qr-uri)", flush=True)
                sys.exit(1)
            token = qr["token"]
            transcript = conn.transcript
            if qr.get("bad_token"):
                token = flip_first(token)
            if qr.get("wrong_transcript"):
                transcript = flip_first(transcript)
            request["tokenProof"] = encode_b64url(qr_token_proof(token, transcript))
        payload = json.dumps(request, separators=(",", ":")).encode("utf-8")

    try:
        conn.send(PAIR_REQUEST, payload)
    except OSError:
        print("CLOSED_WITHOUT_BYE", flush=True)
        sys.exit(5)
    print("sent PAIR_REQUEST method=%s" % pair_method, flush=True)
    if pair_method == "code" and not malformed:
        print("PAIR_CODE %s" % conn.pair_code, flush=True)

    if pair_method == "code" and not malformed and pair_mode in ("accept", "reject"):
        if confirm_delay > 0:
            time.sleep(confirm_delay)
        try:
            conn.send(PAIR_CONFIRM, json.dumps({"accept": pair_mode == "accept"}).encode("utf-8"))
            print("sent PAIR_CONFIRM accept=%s" % (pair_mode == "accept"), flush=True)
        except OSError:
            pass
    elif pair_method == "usb" and pair_mode == "reject":
        if confirm_delay > 0:
            time.sleep(confirm_delay)
        try:
            conn.send(PAIR_CONFIRM, b'{"accept":false}')
            print("sent PAIR_CONFIRM accept=False", flush=True)
        except OSError:
            pass

    deadline = time.time() + pair_timeout
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            print("PAIR_TIMEOUT waiting for PAIR_RESULT", flush=True)
            sys.exit(1)
        try:
            frame_type, reply = conn.recv(timeout=min(remaining, 1.0))
        except socket.timeout:
            continue
        except (EOFError, ConnectionResetError):
            print("CLOSED_WITHOUT_BYE", flush=True)
            sys.exit(5)
        except AuthFailed:
            print("CLOSED_WITHOUT_BYE", flush=True)
            sys.exit(5)
        except (ValueError, RuntimeError):
            print("CLOSED_WITHOUT_BYE", flush=True)
            sys.exit(5)

        if frame_type == HOST_PING:
            conn.send(PONG, reply)
            continue
        if frame_type == HOST_PONG:
            continue
        if frame_type == PAIR_RESULT:
            try:
                result = json.loads(reply.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                result = {}
            if not isinstance(result, dict):
                result = {}
            if result.get("accept") is True:
                reason = result.get("reason", "")
                print("PAIRED host_id=%s method=%s reason=%s" % (host_id, pair_method, reason), flush=True)
                store.save_host(host_id, host_name, host_pub_b64, host, port)
                return True
            print("PAIR_REJECTED reason=%s" % result.get("reason", "unknown"), flush=True)
            drain_bye(conn)
            sys.exit(4)
        if frame_type == BYE:
            _, reason = _read_reason(reply)
            print("BYE reason=%s" % reason, flush=True)
            sys.exit(7)
        print("ERROR: unexpected message 0x%02x while pairing" % frame_type, flush=True)
        sys.exit(1)


def parse_pair_uri(uri, allow_loopback=True):
    """sidetab://pair?v=1&id=…&n=…&a=…&p=…&t=… -> (host_id, name, addresses, port, token)."""
    parsed = urllib.parse.urlsplit(uri.strip())
    if parsed.scheme != "sidetab" or parsed.netloc != "pair":
        raise ValueError("not a sidetab://pair URI")
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    version = query.get("v", [""])[0]
    if version != "1":
        raise ValueError("unsupported QR version %r" % version)
    host_id = query.get("id", [""])[0].lower()
    if not re.fullmatch(r"[0-9a-f]{32}", host_id):
        raise ValueError("QR id must be 32 lowercase hex characters")
    name = query.get("n", [""])[0]
    raw_addresses = query.get("a", [""])[0]
    addresses = [part for part in raw_addresses.split(",") if part]
    if not 1 <= len(addresses) <= 8:
        raise ValueError("QR a= must list 1 to 8 addresses")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise ValueError("QR address %r is not an IP literal" % address)
        if ip.is_loopback and not allow_loopback:
            raise ValueError("QR address %r is loopback" % address)
    port_text = query.get("p", ["7878"])[0]
    try:
        port = int(port_text)
    except ValueError:
        raise ValueError("QR port is not a number")
    if not 1 <= port <= 65535:
        raise ValueError("QR port is out of range")
    token = decode_b64url(query.get("t", [""])[0], 16)
    if token is None:
        raise ValueError("QR t= must be 22 characters of unpadded base64url")
    return host_id, name, addresses, port, token


def compute_qr_token_proof(token, transcript):
    return encode_b64url(qr_token_proof(token, transcript))


def resolve_target(a):
    """(expected host id or None, addresses, port, qr token bytes or None)."""
    if a.qr_uri:
        try:
            host_id, name, addresses, port, token = parse_pair_uri(a.qr_uri, allow_loopback=True)
        except ValueError as exc:
            print("ERROR: bad --qr-uri: %s" % exc, flush=True)
            sys.exit(1)
        if a.host:
            addresses = [a.host]
        if a.port:
            port = a.port
        return host_id, addresses, port, token
    return None, [a.host or "127.0.0.1"], a.port or 7878, None


def dial(a, store, client_name, target, expect_host_id=None):
    host_id, addresses, port, token = target
    wrong_hosts = 0
    errors = []
    for address in addresses:
        try:
            conn, locally_trusted = connect_and_handshake(
                address, port, store, client_name,
                allow_new_host=a.allow_new_host,
                expect_host_id=host_id if host_id is not None else expect_host_id,
                proto=a.proto,
            )
            return conn, locally_trusted, address, port
        except WrongHost as exc:
            wrong_hosts += 1
            errors.append(str(exc))
        except IdentityMismatchError as exc:
            print("ERROR: IDENTITY_MISMATCH: %s" % exc, flush=True)
            sys.exit(3)
        except SystemExit:
            raise
        except (OSError, ValueError) as exc:
            errors.append("%s:%d %s" % (address, port, exc))
    if host_id is not None and wrong_hosts == len(addresses):
        print("QR_WRONG_HOST", flush=True)
        sys.exit(3)
    print("ERROR: could not connect: %s" % "; ".join(errors), flush=True)
    sys.exit(1)


def run_burst_test(a):
    host = a.host or "127.0.0.1"
    port = a.port or 7878
    ok = limited = other = 0
    for _ in range(a.burst):
        sock = None
        try:
            identity = EphemeralIdentity()
            sock = socket.create_connection((host, port), timeout=5)
            sock.settimeout(10)
            client_nonce = os.urandom(NONCE_LEN)
            eph_priv = ec.generate_private_key(ec.SECP256R1())
            eph_pub = pubkey_x963(eph_priv)
            hello = {
                "protocol": PROTOCOL,
                "id": identity.id,
                "name": "burst",
                "publicKey": identity.public_key_b64,
                "ephemeral": b64(eph_pub),
                "commit": b64(commit_for(identity.public_key_bytes, eph_pub, client_nonce)),
            }
            send_raw(sock, CLIENT_HELLO, json.dumps(hello, separators=(",", ":")).encode("utf-8"))
            msg_type, reply = recv_raw(sock, MAX_HANDSHAKE)
            if msg_type == HOST_HELLO:
                ok += 1
            elif msg_type == BYE:
                _, reason = _read_reason(reply)
                if reason == "too many pairing attempts":
                    limited += 1
                else:
                    other += 1
            else:
                other += 1
        except (OSError, ValueError, EOFError):
            other += 1
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    print("BURST ok=%d limited=%d other=%d" % (ok, limited, other), flush=True)
    return 0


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
        cS, cE = pubkey_x963(client_static), pubkey_x963(client_ephemeral)
        hS, hE = pubkey_x963(host_static), pubkey_x963(host_ephemeral)
        if cS.hex() != keys["clientStaticPublicHex"] or cE.hex() != keys["clientEphemeralPublicHex"]:
            return vector_fail(step)
        if hS.hex() != keys["hostStaticPublicHex"] or hE.hex() != keys["hostEphemeralPublicHex"]:
            return vector_fail(step)

        step = "ids"
        if device_id_from_pubkey(cS) != keys["clientId"] or device_id_from_pubkey(hS) != keys["hostId"]:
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
        dh1 = client_ephemeral.exchange(ec.ECDH(), parse_x963_pubkey(hE))
        dh2 = client_static.exchange(ec.ECDH(), parse_x963_pubkey(hE))
        dh3 = client_ephemeral.exchange(ec.ECDH(), parse_x963_pubkey(hS))
        prk = hkdf_extract(transcript, dh1 + dh2 + dh3)
        if prk.hex() != derived["prkHex"]:
            return vector_fail(step)
        k_c2h = hkdf_expand(prk, INFO_C2H, 32)
        k_h2c = hkdf_expand(prk, INFO_H2C, 32)
        if k_c2h.hex() != derived["kC2HHex"] or k_h2c.hex() != derived["kH2CHex"]:
            return vector_fail(step)

        step = "pair code"
        if pair_code_for(prk, client_nonce, host_nonce) != vectors["pairCode"]["display"]:
            return vector_fail(step)

        step = "qr proof"
        token = bytes.fromhex(inputs["qrTokenHex"])
        proof = qr_token_proof(token, transcript)
        if proof.hex() != vectors["qr"]["tokenProofHex"]:
            return vector_fail(step)
        for case in vectors["negative"]:
            if "tokenProofHex" not in case:
                continue
            if "transcriptHex" in case:
                flipped = bytes.fromhex(case["transcriptHex"])
                if qr_token_proof(token, flipped).hex() != case["tokenProofHex"]:
                    return vector_fail(step)
            if "tokenHex" in case:
                if qr_token_proof(bytes.fromhex(case["tokenHex"]), transcript).hex() != case["tokenProofHex"]:
                    return vector_fail(step)
            if hmac.compare_digest(bytes.fromhex(case["tokenProofHex"]), proof):
                return vector_fail(step)

        step = "frames"
        for direction, key in (("c2h", k_c2h), ("h2c", k_h2c)):
            for entry in vectors["frames"][direction]:
                wire = seal_frame(key, entry["counter"], int(entry["type"], 16),
                                  bytes.fromhex(entry["plaintextHex"]))
                if wire.hex() != entry["wireHex"]:
                    return vector_fail(step + " " + entry["name"])
                body = wire[5:]
                if open_frame(key, entry["counter"], int(entry["type"], 16), body).hex() != entry["plaintextHex"]:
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


def nal_types(data):
    types, i = [], 0
    while True:
        i = data.find(b"\x00\x00\x01", i)
        if i < 0 or i + 3 >= len(data):
            return types
        types.append(data[i + 3] & 0x1F)
        i += 3


def popcount(value):
    return bin(value).count("1")


def tile_path(base, index):
    stem, ext = os.path.splitext(base)
    return "%s.tile%d%s" % (stem, index, ext or ".h264")


def validate_block_rect(x, y, w, h, stream_w, stream_h, label):
    if x % BLOCK_SIZE != 0 or y % BLOCK_SIZE != 0:
        return "%s rect (%d,%d,%d,%d) origin is not 64px aligned" % (label, x, y, w, h)
    if w <= 0 or h <= 0:
        return "%s rect (%d,%d,%d,%d) has non-positive size" % (label, x, y, w, h)
    if x + w > stream_w or y + h > stream_h:
        return "%s rect (%d,%d,%d,%d) exceeds stream %dx%d" % (label, x, y, w, h, stream_w, stream_h)
    if (w % BLOCK_SIZE != 0 and x + w != stream_w) or (h % BLOCK_SIZE != 0 and y + h != stream_h):
        return "%s rect (%d,%d,%d,%d) edge is not 64px aligned or clamped to %dx%d" % (
            label, x, y, w, h, stream_w, stream_h)
    return None


MAX_COPIES = 64


def parse_region_payload(payload, canvas_w, canvas_h, max_raw, copy_enabled=False):
    """Validates a REGION 0x8E payload (docs/protocol.md, "Lossless regions").

    With copy negotiated the layout carries copy ops and the rects keep only the x rules
    (docs/specs/04-region-copy.md §4).
    """
    if len(payload) < 12:
        raise ValueError("header shorter than 12 bytes")
    pts, flags, codec = struct.unpack(">QBB", payload[:10])
    has_copies = bool(flags & 2)
    if has_copies and not copy_enabled:
        raise ValueError("copies without the copy layout negotiated")
    if has_copies and flags & 1:
        raise ValueError("a refresh REGION carries copies")
    if codec not in (0, 1, 2):
        raise ValueError("unknown codec %d" % codec)
    offset = 10
    copies = []
    if has_copies:
        if len(payload) < offset + 2:
            raise ValueError("truncated copy table")
        (copy_count,) = struct.unpack(">H", payload[offset:offset + 2])
        offset += 2
        if not 1 <= copy_count <= MAX_COPIES:
            raise ValueError("copyCount %d out of range" % copy_count)
        if len(payload) < offset + copy_count * 12:
            raise ValueError("truncated copy table")
        for _ in range(copy_count):
            copies.append(struct.unpack(">HHHHHH", payload[offset:offset + 12]))
            offset += 12
        for sx, sy, dx, dy, cw, ch in copies:
            if cw < 1 or ch < 1:
                raise ValueError("copy %d,%d has zero size" % (sx, sy))
            if sx + cw > canvas_w or sy + ch > canvas_h:
                raise ValueError("copy source %d,%d,%d,%d is outside the canvas" % (sx, sy, cw, ch))
            if dx + cw > canvas_w or dy + ch > canvas_h:
                raise ValueError("copy destination %d,%d,%d,%d is outside the canvas" % (dx, dy, cw, ch))
        for i in range(len(copies)):
            for j in range(i + 1, len(copies)):
                _, _, ax, ay, aw, ah = copies[i]
                _, _, bx, by, bw, bh = copies[j]
                if ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah:
                    raise ValueError("overlapping copy destinations")
    if len(payload) < offset + 2:
        raise ValueError("truncated rect table")
    (rect_count,) = struct.unpack(">H", payload[offset:offset + 2])
    offset += 2
    if rect_count > 2048:
        raise ValueError("rectCount %d out of range" % rect_count)
    if rect_count == 0 and not has_copies:
        raise ValueError("rectCount 0 without copies")
    if len(payload) < offset + rect_count * 8 + 2:
        raise ValueError("truncated rect table")
    rects = []
    for _ in range(rect_count):
        rects.append(struct.unpack(">HHHH", payload[offset:offset + 8]))
        offset += 8
    (chunk_count,) = struct.unpack(">H", payload[offset:offset + 2])
    offset += 2
    if rect_count == 0:
        if chunk_count != 0:
            raise ValueError("chunkCount %d on a copy-only REGION" % chunk_count)
    elif not 1 <= chunk_count <= 64:
        raise ValueError("chunkCount %d out of range" % chunk_count)
    if len(payload) < offset + chunk_count * 8:
        raise ValueError("truncated chunk table")
    chunks = []
    for _ in range(chunk_count):
        raw_len, comp_len = struct.unpack(">II", payload[offset:offset + 8])
        offset += 8
        if raw_len > 1048576:
            raise ValueError("chunk rawLen %d over 1 MiB" % raw_len)
        chunks.append((raw_len, comp_len))
    data_len = len(payload) - offset
    if sum(comp for _, comp in chunks) != data_len:
        raise ValueError("sum compLen %d != %d data bytes" % (
            sum(comp for _, comp in chunks), data_len))
    pixel_bytes = sum(w * h * 3 for _, _, w, h in rects)
    raw_total = sum(raw for raw, _ in chunks)
    if raw_total != pixel_bytes:
        raise ValueError("sum rawLen %d != %d pixel bytes" % (raw_total, pixel_bytes))
    if raw_total > max_raw:
        raise ValueError("sum rawLen %d over maxRawBytes %d" % (raw_total, max_raw))
    if codec == 0:
        for raw_len, comp_len in chunks:
            if raw_len != comp_len:
                raise ValueError("raw chunk compLen %d != rawLen %d" % (comp_len, raw_len))

    blocks_x = (canvas_w + BLOCK_SIZE - 1) // BLOCK_SIZE
    blocks_y = (canvas_h + BLOCK_SIZE - 1) // BLOCK_SIZE
    covered = set()
    if copy_enabled:
        segments = set()
        for x, y, rw, rh in rects:
            if rw < 1 or rh < 1:
                raise ValueError("rect %d,%d,%d,%d has zero size" % (x, y, rw, rh))
            if x % BLOCK_SIZE:
                raise ValueError("rect x %d is not block aligned" % x)
            if x + rw > canvas_w or y + rh > canvas_h:
                raise ValueError("rect %d,%d,%d,%d is outside the canvas" % (x, y, rw, rh))
            if x + rw != canvas_w and rw % BLOCK_SIZE:
                raise ValueError("rect width %d is not a block multiple" % rw)
            c0 = x // BLOCK_SIZE
            c1 = (x + rw + BLOCK_SIZE - 1) // BLOCK_SIZE
            for row in range(y, y + rh):
                for col in range(c0, c1):
                    segment = row * blocks_x + col
                    if segment in segments:
                        raise ValueError("overlapping rects")
                    segments.add(segment)
                    covered.add((row // BLOCK_SIZE) * blocks_x + col)
    else:
        for x, y, rw, rh in rects:
            if rw < 1 or rh < 1:
                raise ValueError("rect %d,%d,%d,%d has zero size" % (x, y, rw, rh))
            if x % BLOCK_SIZE or y % BLOCK_SIZE:
                raise ValueError("rect %d,%d is not block aligned" % (x, y))
            if x + rw > canvas_w or y + rh > canvas_h:
                raise ValueError("rect %d,%d,%d,%d is outside the canvas" % (x, y, rw, rh))
            if x + rw != canvas_w and rw % BLOCK_SIZE:
                raise ValueError("rect width %d is not a block multiple" % rw)
            if y + rh != canvas_h and rh % BLOCK_SIZE:
                raise ValueError("rect height %d is not a block multiple" % rh)
            c0, r0 = x // BLOCK_SIZE, y // BLOCK_SIZE
            c1 = (x + rw + BLOCK_SIZE - 1) // BLOCK_SIZE
            r1 = (y + rh + BLOCK_SIZE - 1) // BLOCK_SIZE
            for row in range(r0, r1):
                for col in range(c0, c1):
                    index = row * blocks_x + col
                    if index in covered:
                        raise ValueError("overlapping rects")
                    covered.add(index)
    return {"pts": pts, "flags": flags, "codec": codec, "copies": copies, "rects": rects,
            "chunks": chunks, "rawBytes": raw_total, "covered": covered,
            "blocks": blocks_x * blocks_y}


def parse_png_dimensions(data):
    if len(data) < 33 or not data.startswith(PNG_SIG):
        return None
    chunk_len, chunk_type = struct.unpack(">I4s", data[8:16])
    if chunk_len != 13 or chunk_type != b"IHDR":
        return None
    w, h = struct.unpack(">II", data[16:24])
    return (w, h)


def decode_tile(annexb, png):
    return subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", annexb,
                           "-update", "1", "-frames:v", "100000", png],
                          capture_output=True, text=True)


def stitch(tile_pngs, tiles_x, tiles_y, out):
    inputs = []
    for path in tile_pngs:
        inputs += ["-i", path]
    if len(tile_pngs) == 1:
        return subprocess.run(["ffmpeg", "-loglevel", "error", "-y"] + inputs + [out],
                              capture_output=True, text=True)
    parts, labels = [], []
    for row in range(tiles_y):
        ids = [str(row * tiles_x + column) for column in range(tiles_x)]
        if tiles_x == 1:
            labels.append(ids[0])
            continue
        parts.append("".join("[%s]" % i for i in ids) + "hstack=inputs=%d[r%d]" % (tiles_x, row))
        labels.append("r%d" % row)
    if tiles_y == 1:
        final = labels[0]
    else:
        parts.append("".join("[%s]" % label for label in labels) + "vstack=inputs=%d[out]" % tiles_y)
        final = "out"
    command = ["ffmpeg", "-loglevel", "error", "-y"] + inputs + [
        "-filter_complex", ";".join(parts), "-map", "[%s]" % final, out]
    return subprocess.run(command, capture_output=True, text=True)


def decode_png_rgb_ffmpeg(png_bytes, expected_w, expected_h):
    r = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "png_pipe", "-i", "pipe:0",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        input=png_bytes,
        capture_output=True,
    )
    if r.returncode != 0:
        return None, r.stderr.decode("utf-8", errors="replace")[-300:]
    expected = expected_w * expected_h * 3
    if len(r.stdout) != expected:
        return None, "decoded %d bytes != expected %d (%dx%dx3)" % (
            len(r.stdout), expected, expected_w, expected_h)
    return r.stdout, None


def composite_overlay(base_png, out_png, stream_w, stream_h, block_owner, still_store):
    active_ids = set()
    for row in block_owner:
        for cell in row:
            if cell is not None:
                active_ids.add(cell[1])
    if not active_ids:
        return None

    if Image is not None:
        base = Image.open(base_png).convert("RGB")
        if base.size != (stream_w, stream_h):
            return "base video PNG size %s != stream %dx%d" % (base.size, stream_w, stream_h)
        decoded = {}
        for sid in active_ids:
            sx, sy, sw, sh, png_bytes = still_store[sid]
            img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
            if img.size != (sw, sh):
                return "STILL PNG decoded size %s != %dx%d" % (img.size, sw, sh)
            decoded[sid] = img
        for row_idx, row in enumerate(block_owner):
            by = row_idx * BLOCK_SIZE
            bh = min(BLOCK_SIZE, stream_h - by)
            for col_idx, cell in enumerate(row):
                if cell is None:
                    continue
                _, sid = cell
                sx, sy, _, _, _ = still_store[sid]
                bx = col_idx * BLOCK_SIZE
                bw = min(BLOCK_SIZE, stream_w - bx)
                crop = decoded[sid].crop((bx - sx, by - sy, bx - sx + bw, by - sy + bh))
                base.paste(crop, (bx, by))
        base.save(out_png, "PNG")
        return None

    r = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", base_png,
         "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        capture_output=True,
    )
    if r.returncode != 0:
        return "ffmpeg base decode failed: %s" % r.stderr.decode("utf-8", errors="replace")[-300:]
    if len(r.stdout) != stream_w * stream_h * 3:
        return "base video RGB size %d != %dx%dx3" % (len(r.stdout), stream_w, stream_h)
    canvas = bytearray(r.stdout)

    decoded = {}
    for sid in active_ids:
        sx, sy, sw, sh, png_bytes = still_store[sid]
        raw, err = decode_png_rgb_ffmpeg(png_bytes, sw, sh)
        if err:
            return "STILL PNG decode failed: %s" % err
        decoded[sid] = raw

    stride = stream_w * 3
    for row_idx, row in enumerate(block_owner):
        by = row_idx * BLOCK_SIZE
        bh = min(BLOCK_SIZE, stream_h - by)
        for col_idx, cell in enumerate(row):
            if cell is None:
                continue
            _, sid = cell
            sx, sy, sw, _, _ = still_store[sid]
            src = decoded[sid]
            src_stride = sw * 3
            bx = col_idx * BLOCK_SIZE
            bw = min(BLOCK_SIZE, stream_w - bx)
            row_bytes = bw * 3
            src_x_off = (bx - sx) * 3
            dst_x_off = bx * 3
            for dy in range(bh):
                s_off = (by - sy + dy) * src_stride + src_x_off
                d_off = (by + dy) * stride + dst_x_off
                canvas[d_off:d_off + row_bytes] = src[s_off:s_off + row_bytes]

    enc = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", "%dx%d" % (stream_w, stream_h), "-i", "pipe:0", "-frames:v", "1", out_png],
        input=bytes(canvas),
        capture_output=True,
    )
    if enc.returncode != 0:
        return "ffmpeg composite PNG encode failed: %s" % enc.stderr.decode("utf-8", errors="replace")[-300:]
    return None


def make_hello(name, w, h, modes_json, stills, active, hybrid=False, regions=False, copy=False, front=False, cursor=True, hybrid_scaled=None):
    hello = {
        "protocol": PROTOCOL,
        "device": name,
        "widthPx": w,
        "heightPx": h,
        "densityDpi": 240,
        "maxFps": 60,
        "active": active,
    }
    if modes_json:
        hello["modes"] = json.loads(modes_json)
    if stills or hybrid:
        hello["stills"] = ["png"]
    if hybrid:
        hello["hybrid"] = {"scaled": json.loads(hybrid_scaled) if hybrid_scaled else HYBRID_SCALED, "adaptive": True}
    if regions:
        hello["regions"] = {"codecs": ["raw"], "maxRawBytes": w * h * 3}
        if copy:
            hello["regions"]["copy"] = 1
    if front:
        hello["present"] = ["front"]
    # Like the current tablet: ask for the client-side cursor. A host that doesn't draw it
    # must ignore the key and keep the pointer in the video.
    if cursor:
        hello["cursor"] = ["png"]
    return json.dumps(hello).encode("utf-8")


def run_tamper_test(a):
    store = ClientIdentityStore(a.data_dir)
    target = resolve_target(a)
    conn, locally_trusted, host, port = dial(a, store, a.name, target)
    try:
        ensure_paired(
            conn, store, host, port, locally_trusted, a.pair,
            pair_method=pair_method_for(a), confirm_delay=a.confirm_delay,
            pair_timeout=a.pair_timeout, force_pair=a.force_pair, qr=qr_options(a),
            bad_commit=a.bad_commit, malformed=a.malformed_pair_request
        )
        conn.send_tampered(PING, struct.pack(">Q", int(time.time() * 1e6)))
        print("sent tampered ciphertext frame, expecting immediate close without BYE", flush=True)
        deadline = time.time() + 3.0
        while time.time() < deadline:
            try:
                t, p = conn.recv(timeout=max(0.1, deadline - time.time()))
                if t == BYE:
                    print("ERROR: host sent BYE on tampered frame (spec requires close without BYE):", p)
                    return 1
                print("ERROR: host sent unexpected message 0x%02x after tampered frame" % t)
                return 1
            except (EOFError, ConnectionResetError, BrokenPipeError, AuthFailed):
                print("PASS: host closed connection immediately without BYE after tampered ciphertext")
                return 0
            except socket.timeout:
                continue
        print("ERROR: host did not close connection after tampered ciphertext")
        return 1
    finally:
        conn.close()


def pair_method_for(a):
    return a.pair_method or ("qr" if a.qr_uri else "code")


def qr_options(a):
    target = resolve_target(a)
    token = target[3]
    if token is None:
        return None
    return {
        "token": token,
        "bad_token": a.qr_bad_token,
        "wrong_transcript": a.qr_wrong_transcript,
    }



def run_two_clients_test(a):
    w, h = map(int, a.size.split("x"))
    dir_a = os.path.join(a.data_dir, "client-a") if not a.data_dir_b else a.data_dir
    dir_b = a.data_dir_b or os.path.join(a.data_dir, "client-b")
    store_a = ClientIdentityStore(dir_a)
    store_b = ClientIdentityStore(dir_b)
    if store_a.id == store_b.id:
        print("ERROR: two-client test requires two distinct client identities")
        return 1

    ok = True

    def fail(msg):
        nonlocal ok
        print("ERROR:", msg, flush=True)
        ok = False

    conn_a = None
    conn_b = None
    try:
        target = resolve_target(a)
        conn_a, trust_a, host_a, port_a = dial(a, store_a, "tablet-A", target)
        ensure_paired(conn_a, store_a, host_a, port_a, trust_a, a.pair,
                      pair_method=pair_method_for(a), pair_timeout=a.pair_timeout,
                      qr=qr_options(a), bad_commit=a.bad_commit,
                      malformed=a.malformed_pair_request)

        conn_a.send(HELLO, make_hello("tablet-A", w, h, a.modes, a.stills, active=True))
        state = {
            "A": {"configs": 0, "frames": 0, "keys": 0, "pongs": 0, "deactivated": 0, "frames_after_deact": 0, "expect_standby": False},
            "B": {"configs": 0, "frames": 0, "keys": 0, "pongs": 0, "deactivated": 0, "frames_after_deact": 0, "expect_standby": True},
        }
        conns = {"A": conn_a}

        def pump(duration, stop_fn=None):
            end = time.time() + duration
            last_ping = 0.0
            while time.time() < end:
                now = time.time()
                if now - last_ping >= 0.5:
                    for label, c in list(conns.items()):
                        c.send(PING, struct.pack(">Q", int(now * 1e6)))
                    last_ping = now
                rlist = [c for c in conns.values()]
                ready, _, _ = select.select(rlist, [], [], 0.05)
                for c in ready:
                    label = "A" if c is conn_a else "B"
                    try:
                        t, p = c.recv(timeout=2.0)
                    except EOFError:
                        fail("client %s closed unexpectedly" % label)
                        return
                    st = state[label]
                    if t == HOST_PING:
                        c.send(PONG, p)
                    elif t == HOST_PONG:
                        st["pongs"] += 1
                    elif t == CONFIG:
                        cfg = json.loads(p.decode("utf-8"))
                        if cfg.get("protocol") != PROTOCOL:
                            fail("client %s CONFIG protocol != 3: %r" % (label, cfg))
                        st["configs"] += 1
                        print("[%s] CONFIG #%d %s" % (label, st["configs"], cfg), flush=True)
                        if st["expect_standby"]:
                            fail("client %s received CONFIG while in standby" % label)
                    elif t in (FRAME, TILE):
                        flags = p[8]
                        is_key = bool(flags & 1)
                        st["frames"] += 1
                        if is_key:
                            st["keys"] += 1
                        if st["expect_standby"]:
                            st["frames_after_deact"] += 1
                    elif t in (STILL, DIRTY):
                        if st["expect_standby"]:
                            st["frames_after_deact"] += 1
                    elif t == DEACTIVATED:
                        info = json.loads(p.decode("utf-8"))
                        st["deactivated"] += 1
                        st["expect_standby"] = True
                        print("[%s] DEACTIVATED %s" % (label, info), flush=True)
                    elif t == BYE:
                        fail("client %s received unexpected BYE %s" % (label, p.decode("utf-8", "replace")))
                if stop_fn and stop_fn():
                    return

        # 1. Wait for A to become active and receive frames
        pump(4.0, stop_fn=lambda: state["A"]["configs"] >= 1 and state["A"]["frames"] >= 2)
        if state["A"]["configs"] < 1 or state["A"]["frames"] < 1 or state["A"]["keys"] < 1:
            fail("client A did not get CONFIG+keyframe: %s" % state["A"])
            return 1
        print("STEP 1 PASS: A active (%s)" % state["A"], flush=True)

        # 2. Connect B in standby
        conn_b, trust_b, host_b, port_b = dial(a, store_b, "tablet-B", target)
        ensure_paired(conn_b, store_b, host_b, port_b, trust_b, a.pair,
                      pair_method=pair_method_for(a), pair_timeout=a.pair_timeout,
                      qr=qr_options(a), bad_commit=a.bad_commit,
                      malformed=a.malformed_pair_request)
        conn_b.send(HELLO, make_hello("tablet-B", w, h, a.modes, a.stills, active=False))
        conns["B"] = conn_b
        pump(1.5)
        if state["B"]["configs"] != 0 or state["B"]["frames"] != 0 or state["B"]["pongs"] < 1:
            fail("client B standby violated: %s" % state["B"])
            return 1
        print("STEP 2 PASS: B in standby with PING/PONG and zero video (%s)" % state["B"], flush=True)

        # 3. B activates -> A must get DEACTIVATED, B must get CONFIG + keyframe + frames
        a_pongs_before = state["A"]["pongs"]
        state["B"]["expect_standby"] = False
        conn_b.send(ACTIVATE, json.dumps({"active": True}).encode("utf-8"))
        print("[B] sent ACTIVATE true", flush=True)
        pump(5.0, stop_fn=lambda: state["A"]["deactivated"] >= 1 and state["B"]["configs"] >= 1 and state["B"]["frames"] >= 2)
        if state["A"]["deactivated"] != 1:
            fail("client A expected 1 DEACTIVATED, got %d" % state["A"]["deactivated"])
        if state["B"]["configs"] < 1 or state["B"]["frames"] < 1 or state["B"]["keys"] < 1:
            fail("client B did not receive stream after activation: %s" % state["B"])
        # Keep pumping 1.2s to verify A stays in standby with zero frames and working PING/PONG
        pump(1.2)
        if state["A"]["frames_after_deact"] != 0:
            fail("client A received %d video messages after DEACTIVATED" % state["A"]["frames_after_deact"])
        if state["A"]["pongs"] <= a_pongs_before:
            fail("client A PING/PONG stopped working in standby after DEACTIVATED")
        print("STEP 3 PASS: B took over, A got DEACTIVATED and stayed alive in standby", flush=True)

        # 4. A re-activates -> B must get DEACTIVATED, A gets fresh CONFIG + frames
        a_configs_before = state["A"]["configs"]
        a_frames_before = state["A"]["frames"]
        b_pongs_before = state["B"]["pongs"]
        state["A"]["expect_standby"] = False
        conn_a.send(ACTIVATE, json.dumps({"active": True}).encode("utf-8"))
        print("[A] sent ACTIVATE true (re-activate)", flush=True)
        pump(5.0, stop_fn=lambda: state["B"]["deactivated"] >= 1 and state["A"]["configs"] > a_configs_before and state["A"]["frames"] > a_frames_before)
        if state["B"]["deactivated"] != 1:
            fail("client B expected 1 DEACTIVATED, got %d" % state["B"]["deactivated"])
        if state["A"]["configs"] <= a_configs_before or state["A"]["frames"] <= a_frames_before:
            fail("client A did not resume streaming after re-activation: %s" % state["A"])
        pump(1.2)
        if state["B"]["frames_after_deact"] != 0:
            fail("client B received %d video messages after DEACTIVATED" % state["B"]["frames_after_deact"])
        if state["B"]["pongs"] <= b_pongs_before:
            fail("client B PING/PONG stopped working after DEACTIVATED")
        print("STEP 4 PASS: A re-activated, B got DEACTIVATED and stayed alive in standby", flush=True)

        # 5. A deactivates itself -> stays alive in standby
        a_pongs_before = state["A"]["pongs"]
        state["A"]["expect_standby"] = True
        conn_a.send(ACTIVATE, json.dumps({"active": False}).encode("utf-8"))
        print("[A] sent ACTIVATE false", flush=True)
        pump(1.2)
        if state["A"]["pongs"] <= a_pongs_before:
            fail("client A PING/PONG failed after self-deactivate")
        print("STEP 5 PASS: A deactivated to standby cleanly", flush=True)
    finally:
        if conn_a:
            conn_a.close()
        if conn_b:
            conn_b.close()

    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(
        description="Sidetab v3 headless wire-protocol probe. Requires `cryptography` (see module docstring for venv setup).",
        epilog=(
            "Venv setup:\n"
            "  python3 -m venv .venv\n"
            "  .venv/bin/pip install cryptography\n"
            "  .venv/bin/python tools/probe.py --port 7879 --data-dir /tmp/probe-data"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--host", default=None, help="host address (default 127.0.0.1, or overridden by --qr-uri)")
    ap.add_argument("--port", type=int, default=None, help="host port (default 7878, or from --qr-uri)")
    default_tmp = tempfile.gettempdir()
    ap.add_argument("--data-dir", default=os.path.join(default_tmp, "sidetab-probe-data"),
                    help="directory storing probe identity.key and hosts.json")
    ap.add_argument("--data-dir-b", default=None,
                    help="second client data-dir for --two-clients")
    ap.add_argument("--name", default="probe", help="client display name")
    ap.add_argument("--pair", choices=["auto", "accept", "reject", "wait", "none"], default="accept",
                    help="pairing behavior when not yet paired (auto is an alias of accept)")
    ap.add_argument("--pair-method", choices=["code", "usb", "qr"], default=None,
                    help="pairing method (default qr with --qr-uri, else code)")
    ap.add_argument("--bad-commit", action="store_true",
                    help="reveal a clientNonce that does not match the commit")
    ap.add_argument("--malformed-pair-request", action="store_true",
                    help="send a PAIR_REQUEST with no nonce")
    ap.add_argument("--proto", type=int, choices=[2, 3], default=3,
                    help="CLIENT_HELLO protocol to send (2 exercises version mismatch)")
    ap.add_argument("--qr-uri", default=None, help="sidetab://pair URI to scan")
    ap.add_argument("--qr-bad-token", action="store_true",
                    help="compute the QR proof with a token whose first byte is flipped")
    ap.add_argument("--qr-wrong-transcript", action="store_true",
                    help="compute the QR proof over a transcript whose first byte is flipped")
    ap.add_argument("--burst", type=int, default=0,
                    help="open N handshakes with fresh identities and report the rate limit")
    ap.add_argument("--self-test-vectors", default=None, metavar="PATH",
                    help="check probe's crypto against docs/test-vectors/pairing-v3.json")
    ap.add_argument("--confirm-delay", type=float, default=0.0,
                    help="delay in seconds before sending PAIR_CONFIRM")
    ap.add_argument("--pair-timeout", type=float, default=70.0,
                    help="max seconds to wait for PAIR_RESULT")
    ap.add_argument("--force-pair", action="store_true",
                    help="send PAIR_REQUEST even when already paired")
    ap.add_argument("--allow-new-host", action="store_true",
                    help="allow connecting to a different host identity at the same host:port")
    ap.add_argument("--standby", action="store_true",
                    help="connect in standby (active:false) and assert no display/video arrives")
    ap.add_argument("--activate-after", type=float, default=None,
                    help="connect in standby, then send ACTIVATE true after N seconds")
    ap.add_argument("--deactivate-after", type=float, default=None,
                    help="connect active, then send ACTIVATE false after N seconds and remain in standby")
    ap.add_argument("--tamper", action="store_true",
                    help="send a tampered ciphertext frame and assert immediate close without BYE")
    ap.add_argument("--two-clients", action="store_true",
                    help="open two distinct clients (A active, B standby) and test handoff/re-activation")
    ap.add_argument("--seconds", type=float, default=5)
    ap.add_argument("--first-frame-grace", type=float, default=0.0,
                    help="max extra seconds to wait for a late first frame (a stalled host disk)")
    ap.add_argument("--size", default=None,
                    help="screen size in the HELLO (default 1920x1200, or 2400x1600 with --hybrid)")
    ap.add_argument("--hybrid", action="store_true",
                    help='offer the §9.1 scaled ladder plus "stills":["png"] and check hybrid frames')
    ap.add_argument("--hybrid-scaled", default=None,
                    help="JSON scaled ladder offered in HELLO (implies --hybrid)")
    ap.add_argument("--allow-unprimed-scaled", action="store_true",
                    help="accept a first SCALED_FRAME keyframe without the prime bit (scaled-only switch measurement)")
    ap.add_argument("--switch-measure", action="store_true",
                    help="hybrid run that only measures rung switches without prime/keyframe checks")
    ap.add_argument("--out", default=os.path.join(default_tmp, "sidetab-probe.h264"))
    ap.add_argument("--png", default=os.path.join(default_tmp, "sidetab-probe.png"))
    ap.add_argument("--video-png", default=None, help="optional path to save un-composited video PNG")
    ap.add_argument("--stills", action="store_true", help='send "stills":["png"] in HELLO and validate/composite stills')
    ap.add_argument("--regions", action="store_true",
                    help='offer lossless regions (raw codec) with hybrid and validate REGION stream')
    ap.add_argument("--copy", action="store_true",
                    help='offer region COPY ops (implies --regions) and validate the copy layout')
    ap.add_argument("--front", action="store_true",
                    help='offer front-buffer present and require CONFIG "present":"front"')
    ap.add_argument("--tap", default=None, help="x,y normalized: send a tap after 1s")
    ap.add_argument("--no-acks", action="store_true",
                    help="never send PRESENTED_ACK even when CONFIG has \"acks\": true (an older tablet)")
    ap.add_argument("--modes", default=None, help="JSON array used as HELLO modes")
    ap.add_argument("--keyframe-request-at", type=float, default=None,
                    help="send KEYFRAME_REQUEST (0x05) at N seconds and assert a full keyframe arrives within 500 ms")
    ap.add_argument("--expect-configs", type=int, default=1,
                    help="minimum number of CONFIG messages expected")
    ap.add_argument("--no-cursor", action="store_true",
                    help="do not offer client-side cursor drawing in HELLO")
    ap.add_argument("--timings", default=None,
                    help="write client-side connection and frame timing JSON to this path")
    ap.add_argument("--ready-file", default=None,
                    help="write this file just before dialing, so the harness knows the probe is ready")
    ap.add_argument("--start-file", default=None,
                    help="wait for this file and read the engine start perf_counter before dialing")
    a = ap.parse_args()
    if a.copy:
        a.regions = True
    if a.hybrid_scaled:
        a.hybrid = True
    if a.regions:
        a.hybrid = True
    if a.size is None:
        a.size = "2400x1600" if a.hybrid else "1920x1200"
    if a.switch_measure:
        a.hybrid = True
        a.allow_unprimed_scaled = True

    if a.self_test_vectors:
        sys.exit(run_self_test_vectors(a.self_test_vectors))
    if a.burst:
        sys.exit(run_burst_test(a))
    if a.tamper:
        sys.exit(run_tamper_test(a))
    if a.two_clients:
        sys.exit(run_two_clients_test(a))

    w, h = map(int, a.size.split("x"))
    _TIMING.clear()
    _TIMING["tcp_connected"] = None
    store = ClientIdentityStore(a.data_dir)
    target = resolve_target(a)
    if a.ready_file:
        with open(a.ready_file, "w", encoding="utf-8") as handle:
            handle.write("ready\n")
    if a.start_file:
        wait_deadline = time.perf_counter() + 20.0
        while True:
            try:
                with open(a.start_file, "r", encoding="utf-8") as handle:
                    text = handle.read().strip()
                if text:
                    _TIMING["start_ns"] = int(text)
                    break
            except (OSError, ValueError):
                pass
            if time.perf_counter() >= wait_deadline:
                print("ERROR: start file was not readable", flush=True)
                sys.exit(1)
            time.sleep(0.0005)
    conn, locally_trusted, host, port = dial(a, store, a.name, target)
    _TIMING["handshake_done_ns"] = shared_monotonic_ns()

    ensure_paired(
        conn, store, host, port, locally_trusted, a.pair,
        pair_method=pair_method_for(a), confirm_delay=a.confirm_delay,
        pair_timeout=a.pair_timeout, force_pair=a.force_pair, qr=qr_options(a),
        bad_commit=a.bad_commit, malformed=a.malformed_pair_request
    )
    _TIMING["paired_ns"] = shared_monotonic_ns()

    initial_active = not (a.standby or a.activate_after is not None)
    conn.send(HELLO, make_hello(a.name, w, h, a.modes, a.stills, active=initial_active,
                                hybrid=a.hybrid, regions=a.regions, copy=a.copy, front=a.front,
                                cursor=not a.no_cursor, hybrid_scaled=a.hybrid_scaled))
    _TIMING["client_hello_ns"] = shared_monotonic_ns()
    print("sent HELLO protocol=3 active=%s hybrid=%s regions=%s front=%s" % (
        initial_active, a.hybrid, a.regions, a.front), flush=True)
    if a.hybrid and abs(3 / 2 - w / h) / (w / h) > 0.01:
        print("note: the hybrid ladder is 3:2; a host may reject it for a %dx%d canvas" % (w, h), flush=True)
    if a.hybrid and a.keyframe_request_at is not None:
        print("note: hybrid times KEYFRAME_REQUEST [0x02] from the first non-prime "
              "SCALED_FRAME; --keyframe-request-at is ignored", flush=True)

    frames, keyframes, total, ok = 0, 0, 0, True

    def fail(message):
        nonlocal ok
        print("ERROR:", message, flush=True)
        ok = False

    first_checked, rtts = False, []
    config = None
    configs_seen = 0
    acks_on = False          # CONFIG "acks": true -> PRESENTED_ACK every shown set, like the tablet
    acks_sent = 0
    presented_sent = False   # one unsolicited PRESENTED: hosts must ignore it
    cursor_msgs = 0
    stills_offered = a.stills or a.hybrid

    hybrid_config = None     # CONFIG hybrid.scaled as [(widthPx, heightPx)]
    hybrid_native = None
    first_scaled_checked = False
    prime_pts = None
    scaled_frames = 0
    nonprime_scaled = 0
    tiles_seen = 0
    frames_seen = 0
    last_hybrid_pts = None
    last_scaled_rung = None
    rung_changes = []
    unacked = []             # [(pts, received_at)] for hybrid pacing checks
    max_unacked = 0
    kr_scaled_at = None
    kr_scaled_next = False
    kr_scaled_ok = None
    regions_active = False
    regions_codec = None
    regions_copy = False
    region_msgs = 0
    region_bytes = 0
    region_refresh_count = 0
    region_copy_msgs = 0
    region_copy_ops = 0
    region_copy_px = 0
    first_region_checked = False
    kr_region_sent_at = None
    kr_region_satisfied_ms = None

    def ack(pts, scaled=False, region=False):
        nonlocal acks_sent, presented_sent
        unacked[:] = [entry for entry in unacked if entry[0] != pts]
        if acks_on and not a.no_acks:
            if a.hybrid:
                conn.send(PRESENTED_ACK, struct.pack(">QII", pts, ACK_TABLET_US, ACK_DECODE_US))
            else:
                conn.send(PRESENTED_ACK, struct.pack(">Q", pts))
            acks_sent += 1
        if not presented_sent:
            flags = 0x40 if region else (0x20 if scaled else 0)
            conn.send(PRESENTED, struct.pack(">QQQ6IBBBB", pts, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, flags))
            presented_sent = True

    def note_hybrid_pts(pts, label):
        nonlocal last_hybrid_pts
        if not a.hybrid:
            return
        if last_hybrid_pts is not None and pts <= last_hybrid_pts:
            fail("hybrid video PTS did not ascend (%d <= %d, %s)" % (pts, last_hybrid_pts, label))
        last_hybrid_pts = pts

    def note_unacked(pts, limit, label):
        nonlocal max_unacked
        if not (a.hybrid and acks_on and not a.no_acks):
            return
        now = time.time()
        unacked[:] = [entry for entry in unacked if now - entry[1] <= UNACKED_EXPIRY]
        unacked.append((pts, now))
        if len(unacked) > max_unacked:
            max_unacked = len(unacked)
        if len(unacked) > limit:
            fail("more than %d unacked %s (pts=%d)" % (limit, label, pts))
    stream_w, stream_h = 0, 0
    tiles_x, tiles_y = 1, 1
    start = time.time()
    stream_start_mono = time.perf_counter()
    stream_start = start if initial_active else None
    last_ping = 0.0
    tapped = False
    kr_sent_at = None
    kr_satisfied_ms = None
    activated_sent = initial_active
    deactivated_sent = False
    is_currently_active = initial_active
    standby_pongs = 0
    handles = {}
    tile_info = {}
    sets = 0
    full_sets = 0
    partial_sets = 0
    set_pts = None
    set_mask = None
    set_indices = []
    set_all_keyframes = True
    set_all_sps_pps = True
    set_dirty = None
    prev_set_pts = None
    prev_frame_pts = None
    last_set_incomplete = None
    config_first_set_checked = True
    bye_reason = None

    grid_cols, grid_rows = 0, 0
    block_owner = []
    still_store = {}
    still_refs = {}
    next_still_id = 1
    pending_dirty = None
    still_msgs = 0
    still_bytes = 0
    dirty_msgs = 0
    dirty_rects_total = 0
    still_timestamps = []
    dirty_log = []
    last_video_before_first_still = None
    first_still_at = None
    first_still_latency_ms = None
    first_frame_mono = None
    first_still_mono = None
    frame_times = []

    def note_frame(mono):
        nonlocal first_frame_mono
        if first_frame_mono is None:
            first_frame_mono = mono
        frame_times.append(mono)

    def reset_overlay(width, height):
        nonlocal grid_cols, grid_rows, block_owner, still_store, still_refs, pending_dirty, set_dirty
        grid_cols = (width + BLOCK_SIZE - 1) // BLOCK_SIZE
        grid_rows = (height + BLOCK_SIZE - 1) // BLOCK_SIZE
        block_owner = [[None] * grid_cols for _ in range(grid_rows)]
        still_store = {}
        still_refs = {}
        pending_dirty = None
        set_dirty = None

    def clear_cell(row, col):
        cell = block_owner[row][col]
        if cell is None:
            return
        _, sid = cell
        block_owner[row][col] = None
        remaining = still_refs.get(sid, 0) - 1
        if remaining <= 0:
            still_refs.pop(sid, None)
            still_store.pop(sid, None)
        else:
            still_refs[sid] = remaining

    def apply_still(s_pts, x, y, rw, rh, png_bytes):
        nonlocal next_still_id
        sid = next_still_id
        next_still_id += 1
        still_store[sid] = (x, y, rw, rh, png_bytes)
        c0 = x // BLOCK_SIZE
        r0 = y // BLOCK_SIZE
        c1 = (x + rw + BLOCK_SIZE - 1) // BLOCK_SIZE
        r1 = (y + rh + BLOCK_SIZE - 1) // BLOCK_SIZE
        refs = 0
        for row in range(r0, r1):
            for col in range(c0, c1):
                clear_cell(row, col)
                block_owner[row][col] = (s_pts, sid)
                refs += 1
        still_refs[sid] = refs

    def apply_dirty(d_pts, rects):
        cleared = 0
        for x, y, rw, rh in rects:
            c0 = x // BLOCK_SIZE
            r0 = y // BLOCK_SIZE
            c1 = (x + rw + BLOCK_SIZE - 1) // BLOCK_SIZE
            r1 = (y + rh + BLOCK_SIZE - 1) // BLOCK_SIZE
            for row in range(r0, r1):
                for col in range(c0, c1):
                    cell = block_owner[row][col]
                    if cell is not None and cell[0] < d_pts:
                        clear_cell(row, col)
                        cleared += 1
        return cleared

    def close_handles():
        for handle in handles.values():
            handle.close()
        handles.clear()

    def close_set(final=False):
        nonlocal sets, full_sets, partial_sets, last_set_incomplete, prev_set_pts
        nonlocal config_first_set_checked, kr_satisfied_ms, set_dirty
        if set_pts is None:
            return
        full_mask = (1 << (tiles_x * tiles_y)) - 1
        complete = len(set_indices) == popcount(set_mask)
        sets += 1
        if set_mask == full_mask:
            full_sets += 1
        else:
            partial_sets += 1
        if prev_set_pts is not None and set_pts <= prev_set_pts:
            fail("tile set PTS did not ascend (%d <= %d)" % (set_pts, prev_set_pts))
        prev_set_pts = set_pts
        if not config_first_set_checked and complete:
            config_first_set_checked = True
            if set_mask != full_mask or not set_all_keyframes or not set_all_sps_pps:
                fail("first tile set after CONFIG must be a full keyframe set with SPS+PPS (mask=0x%02x keys=%s sps_pps=%s)"
                     % (set_mask, set_all_keyframes, set_all_sps_pps))
        if kr_sent_at is not None and kr_satisfied_ms is None and complete:
            if set_mask == full_mask and set_all_keyframes and set_all_sps_pps:
                kr_satisfied_ms = (time.time() - kr_sent_at) * 1000.0
        if complete and set_dirty is not None:
            apply_dirty(set_dirty[0], set_dirty[1])
            set_dirty = None
        if not final and not complete:
            last_set_incomplete = (set_pts, set_mask, len(set_indices))
        if final:
            set_dirty = None

    frames_write = None
    total_duration = a.seconds + (a.activate_after or 0.0)

    while True:
        now = time.time()
        elapsed = now - start
        if a.first_frame_grace:
            if first_frame_mono is None:
                total_duration = a.seconds + a.first_frame_grace
            else:
                first_frame_s = first_frame_mono - stream_start_mono
                total_duration = max(a.seconds, first_frame_s + min(a.seconds, 1.0))
        if elapsed >= total_duration:
            if (pending_dirty is None and set_pts is None) or elapsed >= total_duration + 0.25:
                break
        if a.activate_after is not None and not activated_sent and elapsed >= a.activate_after:
            conn.send(ACTIVATE, json.dumps({"active": True}).encode("utf-8"))
            activated_sent = True
            is_currently_active = True
            stream_start = now
            print("sent ACTIVATE true at %.2fs" % elapsed, flush=True)
        if a.deactivate_after is not None and not deactivated_sent and elapsed >= a.deactivate_after:
            close_set(final=True)
            set_pts, set_mask, set_indices = None, None, []
            conn.send(ACTIVATE, json.dumps({"active": False}).encode("utf-8"))
            deactivated_sent = True
            is_currently_active = False
            print("sent ACTIVATE false at %.2fs" % elapsed, flush=True)
        ping_interval = 1.0 if is_currently_active else 0.8
        if now - last_ping >= ping_interval:
            conn.send(PING, struct.pack(">Q", int(now * 1e6)))
            last_ping = now
        if a.tap and is_currently_active and not tapped and elapsed > 1:
            x, y = map(float, a.tap.split(","))
            conn.send(POINTER, struct.pack(">Bff", 0, x, y))
            conn.send(POINTER, struct.pack(">Bff", 2, x, y))
            tapped = True
        if (a.keyframe_request_at is not None and not a.hybrid and is_currently_active
                and kr_sent_at is None and elapsed >= a.keyframe_request_at):
            conn.send(KEYFRAME_REQUEST, b"")
            kr_sent_at = time.time()
            print("sent KEYFRAME_REQUEST at %.2fs" % (kr_sent_at - start), flush=True)
        if (a.regions and regions_active and is_currently_active
                and kr_region_sent_at is None and region_msgs >= 1 and elapsed >= 1.0):
            conn.send(KEYFRAME_REQUEST, b"\x04")
            kr_region_sent_at = time.time()
            print("sent KEYFRAME_REQUEST [0x04] at %.2fs" % (kr_region_sent_at - start), flush=True)
        try:
            timeout = 0.05 if (a.keyframe_request_at is not None or kr_region_sent_at is not None
                               or elapsed >= total_duration) else 0.2
            t, p = conn.recv(timeout=timeout)
        except socket.timeout:
            continue
        except (EOFError, ConnectionResetError, BrokenPipeError):
            break
        except AuthFailed:
            fail("AES-GCM authentication failed on incoming frame")
            break

        recv_time = time.time()
        recv_mono = time.perf_counter()
        if pending_dirty is not None and t not in (FRAME, TILE, SCALED_FRAME):
            fail("DIRTY (pts=%d) was not immediately followed by FRAME, TILE or SCALED_FRAME (got 0x%02x)"
                 % (pending_dirty[0], t))
            pending_dirty = None

        if t == CONFIG:
            if not is_currently_active:
                fail("received CONFIG while in standby")
                continue
            close_set(final=True)
            set_pts, set_mask, set_indices = None, None, []
            config = json.loads(p)
            if config.get("protocol") != PROTOCOL:
                fail("CONFIG protocol != 3: %r" % config.get("protocol"))
            configs_seen += 1
            stream_w = int(config.get("widthPx", 0))
            stream_h = int(config.get("heightPx", 0))
            tiles_x = int(config.get("tilesX", 1))
            tiles_y = int(config.get("tilesY", 1))
            acks_on = bool(config.get("acks", False))
            hybrid_config = None
            hybrid_native = None
            first_scaled_checked = False
            prime_pts = None
            last_hybrid_pts = None
            tiles_seen = 0
            frames_seen = 0
            unacked = []
            if a.hybrid:
                hybrid = config.get("hybrid")
                if not isinstance(hybrid, dict):
                    fail("CONFIG has no hybrid object")
                else:
                    if stream_w != w or stream_h != h:
                        fail("hybrid canvas %dx%d != HELLO %dx%d" % (stream_w, stream_h, w, h))
                    hybrid_native = hybrid.get("native")
                    if not isinstance(hybrid_native, bool):
                        fail("CONFIG hybrid.native is not a boolean")
                    scaled = hybrid.get("scaled")
                    if not isinstance(scaled, list) or not scaled:
                        fail("CONFIG hybrid.scaled is missing or empty")
                    else:
                        hybrid_config = []
                        for index, entry in enumerate(scaled):
                            if not isinstance(entry, dict):
                                fail("CONFIG hybrid.scaled[%d] is not an object" % index)
                                continue
                            rw, rh = entry.get("widthPx"), entry.get("heightPx")
                            if not (is_json_int(rw) and is_json_int(rh) and rw > 0 and rh > 0):
                                fail("CONFIG hybrid.scaled[%d] has no valid size" % index)
                                continue
                            hybrid_config.append((rw, rh))
            elif isinstance(config.get("hybrid"), dict):
                fail("CONFIG has hybrid but HELLO did not offer hybrid")
            region_config = config.get("regions")
            regions_active = isinstance(region_config, dict)
            regions_codec = None
            regions_copy = False
            if a.regions:
                if not regions_active:
                    fail("CONFIG has no regions but HELLO offered them")
                else:
                    regions_codec = region_config.get("codec")
                    if regions_codec not in ("raw",):
                        fail("CONFIG regions codec %r was not offered" % (regions_codec,))
                    regions_copy = region_config.get("copy") is True
                    if a.copy and not regions_copy:
                        fail("CONFIG regions.copy is missing though HELLO offered copy")
                    if not a.copy and "copy" in region_config:
                        fail("CONFIG regions.copy %r but HELLO did not offer copy" % (
                            region_config.get("copy"),))
                    if hybrid_native is not False:
                        fail("CONFIG hybrid.native must be false when regions run")
                    if tiles_x * tiles_y != 1:
                        fail("CONFIG tiles must be 1x1 when regions run")
            elif regions_active:
                fail("CONFIG has regions but HELLO did not offer them")
            present_config = config.get("present")
            if a.front:
                if present_config != "front":
                    fail("CONFIG present is %r but HELLO offered front" % (present_config,))
            elif present_config not in (None, "queue"):
                fail("CONFIG has present %r but HELLO did not offer front" % (present_config,))
            first_region_checked = False
            reset_overlay(stream_w, stream_h)
            first_checked = False
            config_first_set_checked = False
            for info in tile_info.values():
                info["checked"] = False
            close_handles()
            if frames_write:
                frames_write.close()
                frames_write = None
            if "config_ns" not in _TIMING:
                _TIMING["config_ns"] = shared_monotonic_ns()
            print("CONFIG #%d" % configs_seen, config, flush=True)
            if a.modes and (tiles_x * tiles_y) > 1:
                print("tiled stream: %dx%d, %dx%d total" % (
                    tiles_x, tiles_y, stream_w, stream_h), flush=True)
        elif t == DIRTY:
            if not is_currently_active:
                if not deactivated_sent:
                    fail("received DIRTY while in standby")
                continue
            if not stills_offered:
                fail("received DIRTY 0x85 without stills in HELLO")
                continue
            if config is None:
                fail("received DIRTY before CONFIG")
                continue
            if set_pts is not None:
                fail("DIRTY interleaved inside TILE set pts=%d" % set_pts)
                continue
            if len(p) < 10:
                fail("DIRTY payload too short (%d bytes)" % len(p))
                continue
            d_pts, count = struct.unpack(">QH", p[:10])
            if count == 0 or len(p) != 10 + count * 8:
                fail("DIRTY bad count=%d for payload len=%d" % (count, len(p)))
                continue
            rects = []
            rect_ok = True
            for i in range(count):
                rx, ry, rw, rh = struct.unpack(">HHHH", p[10 + i * 8:18 + i * 8])
                err = validate_block_rect(rx, ry, rw, rh, stream_w, stream_h, "DIRTY")
                if err:
                    fail(err)
                    rect_ok = False
                rects.append((rx, ry, rw, rh))
            if rect_ok:
                pending_dirty = (d_pts, rects)
            dirty_msgs += 1
            dirty_rects_total += count
            dirty_log.append((recv_time - start, d_pts, rects))
        elif t == REGION:
            if not is_currently_active:
                if not deactivated_sent:
                    fail("received REGION while in standby")
                continue
            if not a.regions:
                fail("received REGION 0x8E without --regions")
                continue
            if not regions_active:
                fail("received REGION without regions in CONFIG")
                continue
            if config is None:
                fail("received REGION before CONFIG")
                continue
            if set_pts is not None:
                fail("REGION interleaved inside TILE set pts=%d" % set_pts)
                continue
            try:
                info = parse_region_payload(p, stream_w, stream_h, w * h * 3,
                                            copy_enabled=regions_copy)
            except ValueError as exc:
                fail("REGION: %s" % exc)
                continue
            pts = info["pts"]
            note_hybrid_pts(pts, "REGION")
            if not first_region_checked:
                first_region_checked = True
                if not (info["flags"] & 1):
                    fail("first REGION after CONFIG must have the refresh flag")
                if len(info["covered"]) != info["blocks"]:
                    fail("first REGION refresh covers %d of %d blocks" % (
                        len(info["covered"]), info["blocks"]))
            if info["flags"] & 1:
                region_refresh_count += 1
                if len(info["covered"]) != info["blocks"]:
                    fail("refresh REGION covers %d of %d blocks" % (
                        len(info["covered"]), info["blocks"]))
                if kr_region_sent_at is not None and kr_region_satisfied_ms is None:
                    kr_region_satisfied_ms = (time.time() - kr_region_sent_at) * 1000.0
                    print("refresh REGION after KEYFRAME_REQUEST [0x04] in %.1f ms" % (
                        kr_region_satisfied_ms), flush=True)
            if info["copies"]:
                region_copy_msgs += 1
                region_copy_ops += len(info["copies"])
                region_copy_px += sum(cw * ch for _, _, _, _, cw, ch in info["copies"])
            region_msgs += 1
            region_bytes += len(p)
            note_frame(recv_mono)
            ack(pts, region=True)
        elif t == STILL:
            if not is_currently_active:
                if not deactivated_sent:
                    fail("received STILL while in standby")
                continue
            if not stills_offered:
                fail("received STILL 0x84 without stills in HELLO")
                continue
            if regions_active:
                fail("received STILL 0x84 while regions run")
                continue
            if config is None:
                fail("received STILL before CONFIG")
                continue
            if set_pts is not None:
                fail("STILL interleaved inside TILE set pts=%d" % set_pts)
                continue
            if len(p) < 17:
                fail("STILL payload too short (%d bytes)" % len(p))
                continue
            s_pts, sx, sy, sw, sh, fmt = struct.unpack(">QHHHHB", p[:17])
            img_bytes = p[17:]
            if fmt != 1:
                fail("STILL unsupported format %d" % fmt)
                continue
            err = validate_block_rect(sx, sy, sw, sh, stream_w, stream_h, "STILL")
            if err:
                fail(err)
                continue
            dims = parse_png_dimensions(img_bytes)
            if dims is None:
                fail("STILL (%d,%d,%d,%d) payload is not a valid PNG" % (sx, sy, sw, sh))
                continue
            if dims != (sw, sh):
                fail("STILL PNG size %dx%d != rect %dx%d" % (dims[0], dims[1], sw, sh))
                continue
            apply_still(s_pts, sx, sy, sw, sh, img_bytes)
            still_msgs += 1
            if first_still_mono is None:
                first_still_mono = recv_mono
            wire_bytes = len(p) + 5 + 16
            still_bytes += wire_bytes
            still_timestamps.append((recv_time, wire_bytes))
            if first_still_at is None:
                first_still_at = recv_time
                if last_video_before_first_still is not None:
                    first_still_latency_ms = (first_still_at - last_video_before_first_still) * 1000.0
        elif t == FRAME:
            if not is_currently_active:
                if not deactivated_sent:
                    fail("received FRAME while in standby")
                continue
            if tiles_x * tiles_y > 1:
                fail("FRAME 0x82 in a tiled stream")
                continue
            if a.hybrid and hybrid_native is False:
                fail("FRAME 0x82 after CONFIG hybrid.native=false")
                continue
            pts, flags = struct.unpack(">QB", p[:9])
            data = p[9:]
            frames_seen += 1
            note_frame(recv_mono)
            note_hybrid_pts(pts, "FRAME")
            note_unacked(pts, MAX_UNACKED_SINGLE, "frames")
            ack(pts)
            if pending_dirty is not None:
                d_pts, d_rects = pending_dirty
                pending_dirty = None
                if d_pts != pts:
                    fail("DIRTY pts %d != following FRAME pts %d" % (d_pts, pts))
                else:
                    apply_dirty(d_pts, d_rects)
            if prev_frame_pts is not None and pts <= prev_frame_pts:
                fail("frame PTS did not ascend (%d <= %d)" % (pts, prev_frame_pts))
            prev_frame_pts = pts
            frames += 1
            total += len(data)
            is_key = bool(flags & 1)
            if is_key:
                keyframes += 1
            if first_still_at is None:
                last_video_before_first_still = recv_time
            if not first_checked:
                first_checked = True
                types = nal_types(data)
                print("first frame after CONFIG #%d: keyframe=%s nal_types=%s bytes=%d" % (
                    configs_seen, is_key, types[:6], len(data)), flush=True)
                if not is_key or types[:2] != [7, 8] or not data.startswith(b"\x00\x00\x00\x01"):
                    fail("first frame after CONFIG #%d must be a keyframe starting with 00000001 SPS PPS" % configs_seen)
            if kr_sent_at is not None and kr_satisfied_ms is None and is_key:
                types = nal_types(data)
                if types[:2] == [7, 8] and data.startswith(b"\x00\x00\x00\x01"):
                    kr_satisfied_ms = (time.time() - kr_sent_at) * 1000.0
            if frames_write is None:
                frames_write = open(a.out, "wb")
            frames_write.write(data)
        elif t == TILE:
            if not is_currently_active:
                if not deactivated_sent:
                    fail("received TILE while in standby")
                continue
            if tiles_x * tiles_y == 1:
                fail("TILE 0x83 in an untiled stream")
                continue
            if a.hybrid and hybrid_native is False:
                fail("TILE 0x83 after CONFIG hybrid.native=false")
                continue
            if len(p) < 11:
                fail("TILE payload too short")
                continue
            pts, flags, index, mask = struct.unpack(">QBBB", p[:11])
            data = p[11:]
            tiles_seen += 1
            count = tiles_x * tiles_y
            if index >= count:
                fail("tile index %d out of range for %dx%d" % (index, tiles_x, tiles_y))
                continue
            if not (mask & (1 << index)):
                fail("tile %d is missing from its own mask 0x%02x" % (index, mask))
            info = tile_info.setdefault(index, {"frames": 0, "keys": 0, "checked": False})
            info["frames"] += 1
            total += len(data)
            is_key = bool(flags & 1)
            if is_key:
                info["keys"] += 1
            types = nal_types(data) if (is_key or not info["checked"]) else []
            has_sps_pps = is_key and types[:2] == [7, 8] and data.startswith(b"\x00\x00\x00\x01")
            if not info["checked"]:
                info["checked"] = True
                if not has_sps_pps:
                    fail("tile %d: first message after CONFIG #%d must be a keyframe starting with 00000001 SPS PPS (got keyframe=%s types=%s)"
                         % (index, configs_seen, is_key, types[:4]))
            if pts != set_pts:
                note_hybrid_pts(pts, "tile set")
                note_unacked(pts, MAX_UNACKED_TILE, "tile sets")
                close_set()
                set_pts, set_mask, set_indices = pts, mask, []
                set_all_keyframes = True
                set_all_sps_pps = True
                if pending_dirty is not None:
                    d_pts, d_rects = pending_dirty
                    pending_dirty = None
                    if d_pts != pts:
                        fail("DIRTY pts %d != following first TILE pts %d" % (d_pts, pts))
                    else:
                        set_dirty = (d_pts, d_rects)
                else:
                    set_dirty = None
            else:
                if pending_dirty is not None:
                    fail("DIRTY (pts=%d) interleaved inside TILE set pts=%d" % (pending_dirty[0], pts))
                    pending_dirty = None
                if mask != set_mask:
                    fail("tile %d changed the mask for pts %d (0x%02x != 0x%02x)" % (index, pts, mask, set_mask))
            if set_indices and index <= set_indices[-1]:
                fail("tile %d arrived after %d for pts %d (must ascend)" % (index, set_indices[-1], pts))
            if index in set_indices:
                fail("tile %d sent twice for pts %d" % (index, pts))
            set_all_keyframes = set_all_keyframes and is_key
            set_all_sps_pps = set_all_sps_pps and has_sps_pps
            set_indices.append(index)
            if len(set_indices) == popcount(mask):
                note_frame(recv_mono)
                ack(pts)
                if first_still_at is None:
                    last_video_before_first_still = recv_time
                close_set()
                set_pts, set_mask, set_indices = None, None, []
            handle = handles.get(index)
            if handle is None:
                handle = open(tile_path(a.out, index), "wb")
                handles[index] = handle
            handle.write(data)
        elif t == SCALED_FRAME:
            if not is_currently_active:
                if not deactivated_sent:
                    fail("received SCALED_FRAME while in standby")
                continue
            if not a.hybrid:
                fail("received SCALED_FRAME 0x8D without --hybrid")
                continue
            if config is None:
                fail("received SCALED_FRAME before CONFIG")
                continue
            if set_pts is not None:
                fail("SCALED_FRAME interleaved inside TILE set pts=%d" % set_pts)
                continue
            if len(p) < 14:
                fail("SCALED_FRAME payload too short (%d bytes)" % len(p))
                continue
            pts, flags, rung, rw, rh = struct.unpack(">QBBHH", p[:14])
            data = p[14:]
            is_key = bool(flags & 1)
            is_prime = bool(flags & 2)
            if flags & ~0x03:
                fail("SCALED_FRAME flags 0x%02x have reserved bits set" % flags)
            note_hybrid_pts(pts, "SCALED_FRAME")
            note_frame(recv_mono)
            if last_scaled_rung != rung:
                at_ms = round((recv_mono - stream_start_mono) * 1000.0, 2)
                rung_changes.append({
                    "at_ms": at_ms,
                    "frame": len(frame_times) - 1,
                    "rung": rung,
                    "pts": pts,
                })
                print("SCALED_FRAME rung switch to %d at %.2fms frame %d" % (
                    rung, at_ms, len(frame_times) - 1), flush=True)
                last_scaled_rung = rung
            if hybrid_config is None or rung >= len(hybrid_config):
                fail("SCALED_FRAME rung %d has no CONFIG hybrid.scaled entry" % rung)
                continue
            if (rw, rh) != hybrid_config[rung]:
                fail("SCALED_FRAME %dx%d != CONFIG rung %d %dx%d" % (
                    rw, rh, rung, hybrid_config[rung][0], hybrid_config[rung][1]))
            if not first_scaled_checked:
                first_scaled_checked = True
                prime_pts = pts
                scaled_frames += 1
                if tiles_seen or frames_seen:
                    fail("first SCALED_FRAME arrived after native video")
                if not a.switch_measure:
                    if not ((is_prime or a.allow_unprimed_scaled) and is_key):
                        fail("first SCALED_FRAME must be keyframe|prime (flags=0x%02x)" % flags)
                    if rung != 0:
                        fail("first SCALED_FRAME must use rung 0 (S0), got %d" % rung)
                    if pending_dirty is not None:
                        fail("first SCALED_FRAME was preceded by DIRTY (pts=%d)" % pending_dirty[0])
                        pending_dirty = None
                    types = nal_types(data)
                    if not (is_key and types[:2] == [7, 8] and data.startswith(b"\x00\x00\x00\x01")):
                        fail("first SCALED_FRAME must be a keyframe starting with 00000001 SPS PPS")
                    else:
                        print("prime SCALED_FRAME pts=%d rung=%d %dx%d nal_types=%s bytes=%d" % (
                            pts, rung, rw, rh, types[:4], len(data)), flush=True)
                else:
                    if pending_dirty is not None:
                        pending_dirty = None
                continue
            if is_prime:
                fail("SCALED_FRAME pts=%d is prime after the first one" % pts)
                continue
            if pending_dirty is not None:
                d_pts, d_rects = pending_dirty
                pending_dirty = None
                if d_pts != pts:
                    fail("DIRTY pts %d != following SCALED_FRAME pts %d" % (d_pts, pts))
                else:
                    apply_dirty(d_pts, d_rects)
            note_unacked(pts, MAX_UNACKED_SINGLE, "scaled frames")
            ack(pts, scaled=True)
            scaled_frames += 1
            nonprime_scaled += 1
            if kr_scaled_at is not None and not kr_scaled_next:
                kr_scaled_next = True
                kr_scaled_ok = is_key
                if not is_key:
                    fail("SCALED_FRAME after KEYFRAME_REQUEST was not a keyframe (pts=%d, flags=0x%02x)"
                         % (pts, flags))
                else:
                    print("scaled KEYFRAME_REQUEST satisfied in %.1f ms" % (
                        (time.time() - kr_scaled_at) * 1000.0), flush=True)
            if kr_scaled_at is None and nonprime_scaled == 1 and not a.switch_measure:
                conn.send(KEYFRAME_REQUEST, b"\x02")
                kr_scaled_at = time.time()
                print("sent KEYFRAME_REQUEST [0x02] at %.2fs" % (kr_scaled_at - start), flush=True)
        elif t == HOST_PONG:
            (sent,) = struct.unpack(">Q", p)
            rtts.append((time.time() * 1e6 - sent) / 1000)
            if not is_currently_active:
                standby_pongs += 1
        elif t == HOST_PING:
            conn.send(PONG, p)
        elif t in (CURSOR_SHAPE, CURSOR_POS, TELEMETRY):
            cursor_msgs += 1
        elif t == DEACTIVATED:
            print("DEACTIVATED", p.decode("utf-8", "replace"), flush=True)
            is_currently_active = False
        elif t == BYE:
            bye_reason = p.decode("utf-8", "replace")
            print("BYE", bye_reason, flush=True)
            break
        else:
            print("unknown type 0x%02x len %d" % (t, len(p)), flush=True)

    stream_end_mono = time.perf_counter()
    if a.timings:
        tcp_connected = _TIMING.get("tcp_connected")
        start_ns = _TIMING.get("start_ns")
        protocol_reply_ns = _TIMING.get("protocol_reply_ns")
        intervals = []
        for i in range(1, len(frame_times)):
            intervals.append(round((frame_times[i] - frame_times[i - 1]) * 1000.0, 4))
        stream_seconds = max(0.0, stream_end_mono - stream_start_mono)
        switch_intervals = []
        for change in rung_changes:
            if change.get("rung", 0) > 0:
                center = int(change.get("frame", 0))
                for idx in range(max(0, center - 3), min(len(intervals), center + 4)):
                    switch_intervals.append(intervals[idx])
        def phase_ms(key):
            value = _TIMING.get(key)
            if value is None or start_ns is None:
                return None
            return round((value - start_ns) / 1_000_000.0, 4)
        timing = {
            "handshake_done_ms": phase_ms("handshake_done_ns"),
            "paired_ms": phase_ms("paired_ns"),
            "client_hello_ms": phase_ms("client_hello_ns"),
            "config_received_ms": phase_ms("config_ns"),
            "first_frame_ms": round((first_frame_mono - tcp_connected) * 1000.0, 4)
                if tcp_connected is not None and first_frame_mono is not None else None,
            "first_still_ms": round((first_still_mono - tcp_connected) * 1000.0, 4)
                if tcp_connected is not None and first_still_mono is not None else None,
            "protocol_reply_ms": round((protocol_reply_ns - start_ns) / 1_000_000.0, 4)
                if start_ns is not None and protocol_reply_ns is not None else None,
            "listen_ms": round((_TIMING.get("connected_ns") - start_ns) / 1_000_000.0, 4)
                if start_ns is not None and _TIMING.get("connected_ns") is not None else None,
            "stream_seconds": round(stream_seconds, 6),
            "frame_count": len(frame_times),
            "max_frame_interval_ms": round(max(intervals), 4) if intervals else None,
            "switch_frame_intervals_ms": switch_intervals,
            "switch_max_frame_interval_ms": round(max(switch_intervals), 4) if switch_intervals else None,
            "rung_changes": rung_changes,
            "still_count": still_msgs,
            "frame_intervals_ms": intervals,
        }
        with open(a.timings, "w", encoding="utf-8") as handle:
            json.dump(timing, handle)
    conn.close()
    if frames_write:
        frames_write.close()
    close_handles()
    print("acks: config=%s sent=%d presented_sent=%s cursor/telemetry msgs=%d" % (
        acks_on, acks_sent, presented_sent, cursor_msgs), flush=True)
    el = max(0.001, time.time() - (stream_start or start))

    if a.standby:
        print("standby complete: pongs=%d configs=%d frames=%d rtt_ms=%s" % (
            standby_pongs, configs_seen, frames,
            ("%.1f" % (sum(rtts) / len(rtts))) if rtts else "n/a"
        ))
        if standby_pongs == 0:
            fail("no PONGs received during standby")
        if configs_seen > 0 or frames > 0 or still_msgs > 0:
            fail("received stream output during standby")
        sys.exit(0 if ok else 1)

    if pending_dirty is not None:
        fail("dangling DIRTY (pts=%d) with no following FRAME, TILE or SCALED_FRAME" % pending_dirty[0])

    if a.hybrid:
        if kr_scaled_at is not None:
            if not kr_scaled_next:
                print("KEYFRAME_REQUEST (scaled) not exercised: no SCALED_FRAME arrived after it")
            elif not kr_scaled_ok:
                fail("no keyframe SCALED_FRAME after KEYFRAME_REQUEST")
        if not first_scaled_checked:
            fail("no SCALED_FRAME 0x8D after hybrid CONFIG")
        elif not nonprime_scaled:
            print("hybrid: no non-prime SCALED_FRAME in this run")
        if hybrid_native is True and not tiles_seen and not frames_seen:
            fail("no native video after hybrid CONFIG")
        print("hybrid: canvas=%dx%d native=%s rungs=%s prime_pts=%s scaled=%d max_unacked=%d acks=%d" % (
            stream_w, stream_h, hybrid_native, hybrid_config, prime_pts,
            scaled_frames, max_unacked, acks_sent))
    if a.regions:
        if not regions_active:
            fail("no regions in CONFIG")
        if region_msgs == 0:
            fail("no REGION 0x8E after regions CONFIG")
        if kr_region_sent_at is None:
            fail("could not exercise KEYFRAME_REQUEST bit 2")
        elif kr_region_satisfied_ms is None:
            fail("no refresh REGION after KEYFRAME_REQUEST bit 2")
        elif kr_region_satisfied_ms > 200.0:
            fail("refresh REGION after KEYFRAME_REQUEST took %.1f ms (> 200 ms)" % kr_region_satisfied_ms)
        print("regions: codec=%s count=%d refresh=%d bytes=%d kr_ms=%s" % (
            regions_codec, region_msgs, region_refresh_count, region_bytes,
            ("%.1f" % kr_region_satisfied_ms) if kr_region_satisfied_ms is not None else "n/a"))
        if a.copy:
            print("region copies: msgs=%d ops=%d px=%d" % (
                region_copy_msgs, region_copy_ops, region_copy_px))
            if region_copy_msgs == 0:
                print("region copies: no REGION carried a copy in this run (content may not scroll)")
    if a.front:
        if config is None or config.get("present") != "front":
            fail("no front present in CONFIG")
        else:
            print("present: front")
    if not a.hybrid and a.keyframe_request_at is not None:
        if kr_sent_at is None:
            fail("never reached --keyframe-request-at %.2fs" % a.keyframe_request_at)
        elif kr_satisfied_ms is None:
            fail("no full keyframe arrived after KEYFRAME_REQUEST")
        elif kr_satisfied_ms > 500.0:
            fail("keyframe after KEYFRAME_REQUEST took %.1f ms (> 500 ms)" % kr_satisfied_ms)
        else:
            print("KEYFRAME_REQUEST satisfied in %.1f ms" % kr_satisfied_ms)

    if configs_seen < a.expect_configs:
        fail("expected at least %d CONFIG(s), got %d" % (a.expect_configs, configs_seen))

    tiled = tiles_x * tiles_y > 1
    if tiled:
        close_set(final=True)
        print("tiles: " + " ".join(
            "#%d %d frames %d keys" % (i, tile_info.get(i, {}).get("frames", 0), tile_info.get(i, {}).get("keys", 0))
            for i in range(tiles_x * tiles_y)))
        print("sets=%d full=%d partial=%d" % (sets, full_sets, partial_sets))
        if last_set_incomplete:
            fail("incomplete set pts=%d mask=0x%02x (%d of %d tiles)"
                 % (last_set_incomplete[0], last_set_incomplete[1],
                    last_set_incomplete[2], popcount(last_set_incomplete[1])))
        if not config_first_set_checked:
            fail("no complete tile set arrived after CONFIG #%d" % configs_seen)
        if sets < 2 and bye_reason is None and not deactivated_sent:
            fail("expected several sets, got %d" % sets)
        if total == 0:
            fail("no TILE payloads")
        if not all(tile_info.get(i, {}).get("keys", 0) for i in range(tiles_x * tiles_y)):
            fail("some tile never got a keyframe")
    else:
        print("frames=%d keyframes=%d avg_fps=%.1f mbps=%.2f rtt_ms=%s" % (
            frames, keyframes, frames / el, total * 8 / el / 1e6,
            ("%.1f" % (sum(rtts) / len(rtts))) if rtts else "n/a"))
        native = not (a.hybrid and hybrid_native is False)
        if config is None or (frames == 0 and native):
            fail("no CONFIG or no frames")
        if native and not first_checked:
            fail("no frame arrived after CONFIG #%d" % configs_seen)

    if a.stills or still_msgs > 0 or dirty_msgs > 0:
        total_blocks = grid_cols * grid_rows
        settled_blocks = sum(1 for row in block_owner for cell in row if cell is not None)
        max_1s_bytes = 0
        j = 0
        running = 0
        for i, (ts, b) in enumerate(still_timestamps):
            running += b
            while ts - still_timestamps[j][0] > 1.0:
                running -= still_timestamps[j][1]
                j += 1
            if running > max_1s_bytes:
                max_1s_bytes = running
        lat_text = ("%.0fms" % first_still_latency_ms) if first_still_latency_ms is not None else "n/a"
        print("stills=%d dirty=%d dirty_rects=%d still_bytes=%d max_1s_still_mb=%.2f settled=%d/%d first_still_after_video=%s" % (
            still_msgs, dirty_msgs, dirty_rects_total, still_bytes,
            max_1s_bytes / 1e6, settled_blocks, total_blocks, lat_text))

    if a.deactivate_after is not None and standby_pongs == 0:
        fail("no PONGs received after deactivating to standby")

    if config is None:
        fail("no CONFIG")
    if ok and shutil.which("ffmpeg") and not (a.hybrid and hybrid_native is False):
        video_png_path = a.video_png or a.png
        video_ok = False
        if tiled:
            pngs = []
            for index in range(tiles_x * tiles_y):
                path = tile_path(a.out, index)
                png = tile_path(a.png, index)
                if not os.path.exists(path) or os.path.getsize(path) == 0:
                    fail("tile %d has no data" % index)
                    break
                r = decode_tile(path, png)
                if r.returncode != 0:
                    fail("ffmpeg could not decode tile %d: %s" % (index, r.stderr[-300:]))
                    break
                pngs.append(png)
            if ok and len(pngs) == tiles_x * tiles_y:
                r = stitch(pngs, tiles_x, tiles_y, video_png_path)
                if r.returncode != 0:
                    fail("ffmpeg could not stitch tiles: %s" % r.stderr[-300:])
                else:
                    print("stitched %dx%d tiles ->" % (tiles_x, tiles_y), video_png_path)
                    video_ok = True
        else:
            r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", a.out,
                                "-update", "1", "-frames:v", "100000", video_png_path],
                               capture_output=True, text=True)
            if r.returncode != 0:
                fail("ffmpeg could not decode: %s" % r.stderr[-500:])
            else:
                print("decoded last frame ->", video_png_path)
                video_ok = True
        if video_ok and a.stills:
            settled_blocks = sum(1 for row in block_owner for cell in row if cell is not None)
            if settled_blocks > 0:
                err = composite_overlay(video_png_path, a.png, stream_w, stream_h, block_owner, still_store)
                if err:
                    fail("stills composite failed: %s" % err)
                else:
                    print("composited %d settled blocks -> %s" % (settled_blocks, a.png))
            elif video_png_path != a.png:
                shutil.copyfile(video_png_path, a.png)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
