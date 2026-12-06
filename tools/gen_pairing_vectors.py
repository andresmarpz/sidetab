#!/usr/bin/env python3
"""Generates the cross-language test vectors for Sidetab wire protocol v3 pairing.

Every number in docs/test-vectors/pairing-v3.json comes from this file, computed with the
`cryptography` package (P-256 ECDH, AES-256-GCM) and the standard library (SHA-256, HMAC,
HKDF per RFC 5869). Swift, Rust, Kotlin and Python tests read the JSON and must reproduce
every value from the fixed inputs. docs/pairing.md is the normative description.

    python3 -m venv .venv && .venv/bin/pip install cryptography
    .venv/bin/python tools/gen_pairing_vectors.py            # rewrite the JSON
    .venv/bin/python tools/gen_pairing_vectors.py --check    # exit 1 if the JSON is stale

The generator also checks itself: it derives the session from the client's private keys and
again from the host's private keys, asserts both match, decrypts every frame it encrypts, and
cross-checks its hand-written HKDF against cryptography's HKDF.
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import struct
import sys

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.exceptions import InvalidTag
except ImportError:
    sys.exit(
        "gen_pairing_vectors.py needs the `cryptography` package:\n"
        "  python3 -m venv .venv && .venv/bin/pip install cryptography"
    )

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(REPO, "docs", "test-vectors", "pairing-v3.json")

# --- protocol constants (docs/pairing.md) ---
PROTOCOL = 3
D_COMMIT = b"sidetab v3 commit"
D_C2H = b"sidetab v3 client to host"
D_H2C = b"sidetab v3 host to client"
D_PAIR_CODE = b"sidetab v3 pair code"
D_QR = b"sidetab v3 qr pair"
MAX_COUNTER = 1 << 31

PAIR_REQUEST = 0x11
PAIR_CONFIRM = 0x12
HOST_CONFIRM = 0x92
PAIR_RESULT = 0x91

# --- fixed inputs ---
CLIENT_STATIC_SCALAR = bytes([0x11]) * 32
CLIENT_EPHEMERAL_SCALAR = bytes([0x22]) * 32
HOST_STATIC_SCALAR = bytes([0x33]) * 32
HOST_EPHEMERAL_SCALAR = bytes([0x44]) * 32
CLIENT_NONCE = bytes(range(0x00, 0x20))
HOST_NONCE = bytes(range(0x20, 0x40))
QR_TOKEN = bytes(range(0x40, 0x50))
CLIENT_NAME = "TCL TAB A1 Plus"
HOST_NAME = "Ada's MacBook Pro"
HOST_OS = "macos"
QR_ADDRESSES = ["192.168.1.42", "fd12:3456::1"]
QR_PORT = 7878


def b64(data):
    return base64.b64encode(data).decode("ascii")


def b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def private_key(scalar):
    return ec.derive_private_key(int.from_bytes(scalar, "big"), ec.SECP256R1())


def point(key):
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def public_key(encoded):
    if len(encoded) != 65 or encoded[0] != 0x04:
        raise ValueError("not a 65-byte uncompressed P-256 point")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), encoded)


def device_id(pub):
    return hashlib.sha256(pub).digest()[:16].hex()


def sha256(data):
    return hashlib.sha256(data).digest()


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
    return sha256(D_COMMIT + client_static + client_ephemeral + client_nonce)


def transcript_for(client_hello, host_hello):
    return sha256(
        struct.pack(">I", len(client_hello)) + client_hello
        + struct.pack(">I", len(host_hello)) + host_hello
    )


def pair_code_for(prk, client_nonce, host_nonce):
    okm = hkdf_expand(prk, D_PAIR_CODE + client_nonce + host_nonce, 8)
    value = int.from_bytes(okm, "big") % 1_000_000
    return okm, value, "%06d" % value, "%03d %03d" % (value // 1000, value % 1000)


def qr_proof_for(token, transcript):
    return hmac.new(token, D_QR + transcript, hashlib.sha256).digest()


def gcm_nonce(counter):
    if not 0 <= counter < MAX_COUNTER:
        raise ValueError("counter out of range")
    return b"\x00\x00\x00\x00" + struct.pack(">Q", counter)


def seal(key, counter, msg_type, plaintext):
    header = struct.pack(">BI", msg_type, len(plaintext) + 16)
    nonce = gcm_nonce(counter)
    body = AESGCM(key).encrypt(nonce, plaintext, header)
    opened = AESGCM(key).decrypt(nonce, body, header)
    assert opened == plaintext
    return header, nonce, body


def frame_entry(key, counter, msg_type, name, plaintext):
    header, nonce, body = seal(key, counter, msg_type, plaintext)
    return {
        "counter": counter,
        "type": "0x%02x" % msg_type,
        "name": name,
        "plaintextUtf8": plaintext.decode("utf-8"),
        "plaintextHex": plaintext.hex(),
        "headerHex": header.hex(),
        "nonceHex": nonce.hex(),
        "ciphertextAndTagHex": body.hex(),
        "wireHex": (header + body).hex(),
    }


def compact(obj):
    """The exact JSON the vectors put on the wire: insertion order, no spaces, ASCII."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def percent_encode(text):
    unreserved = set(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
    return "".join(chr(b) if b in unreserved else "%%%02X" % b for b in text.encode("utf-8"))


def derive(dh1, dh2, dh3, transcript):
    ikm = dh1 + dh2 + dh3
    prk = hkdf_extract(transcript, ikm)
    k_c2h = hkdf_expand(prk, D_C2H, 32)
    k_h2c = hkdf_expand(prk, D_H2C, 32)
    # Cross-check the hand-written HKDF against cryptography's one-shot HKDF.
    assert k_c2h == HKDF(hashes.SHA256(), 32, transcript, D_C2H).derive(ikm)
    assert k_h2c == HKDF(hashes.SHA256(), 32, transcript, D_H2C).derive(ikm)
    return ikm, prk, k_c2h, k_h2c


DESCRIPTION = [
    "Sidetab wire protocol v3 pairing test vectors. Normative spec: docs/pairing.md.",
    "Generated by tools/gen_pairing_vectors.py (run it with --check to verify this file).",
    "Encodings: every *Hex field is lowercase hex of raw bytes. *Utf8 fields are the same bytes",
    "as UTF-8 text. *B64 fields are standard base64 WITH padding (RFC 4648 section 4), the",
    "encoding of every key/commit/nonce field inside CLIENT_HELLO, HOST_HELLO and PAIR_REQUEST.",
    "*B64url fields are base64url WITHOUT padding (RFC 4648 section 5), used only for the QR",
    "token (URI parameter t) and PAIR_REQUEST.tokenProof.",
    "Schema: inputs = fixed private scalars (32-byte big-endian P-256 scalars), clientNonce,",
    "hostNonce, qrToken. keys = public points (65-byte SEC1 uncompressed) and ids",
    "(hex(SHA-256(point)[:16])). messages = the exact CLIENT_HELLO and HOST_HELLO payload bytes;",
    "consumers MUST hash these bytes verbatim and never re-serialize the JSON. derived = commit",
    "(with its 179-byte preimage), transcriptInput (u32be len || CH || u32be len || HH) and",
    "transcript, dh1/dh2/dh3, ikm, prk, kC2H, kH2C. pairCode = hkdfInfo, the 8-byte okm, its",
    "big-endian u64 value, value mod 1000000 as 6 digits and as the display form 'DDD DDD'.",
    "qr = token, the 50-byte HMAC message, tokenProof and the example pairing URI.",
    "frames = AES-256-GCM frames in order per direction: header (type || u32be(len+16)) is the",
    "AAD, nonce = 4 zero bytes || u64be(counter), ciphertextAndTag = ciphertext || 16-byte tag,",
    "wire = header || ciphertextAndTag. c2h uses kC2H, h2c uses kH2C. alternatives lists other",
    "valid first client frames (counter 0) for the usb and qr methods.",
    "negative = cases a receiver MUST reject, each with the expected outcome.",
    "gcmNonces = nonce bytes for sample counters; counters >= maxCounter (2^31) are never used:",
    "a sender or receiver reaching maxCounter closes the connection.",
]


def build():
    cs, ce = private_key(CLIENT_STATIC_SCALAR), private_key(CLIENT_EPHEMERAL_SCALAR)
    hs, he = private_key(HOST_STATIC_SCALAR), private_key(HOST_EPHEMERAL_SCALAR)
    cs_pub, ce_pub, hs_pub, he_pub = point(cs), point(ce), point(hs), point(he)
    client_id, host_id = device_id(cs_pub), device_id(hs_pub)

    commit_preimage = D_COMMIT + cs_pub + ce_pub + CLIENT_NONCE
    commit = commit_for(cs_pub, ce_pub, CLIENT_NONCE)
    assert len(commit_preimage) == 179

    client_hello = compact({
        "protocol": PROTOCOL,
        "id": client_id,
        "name": CLIENT_NAME,
        "publicKey": b64(cs_pub),
        "ephemeral": b64(ce_pub),
        "commit": b64(commit),
    })
    host_hello = compact({
        "protocol": PROTOCOL,
        "id": host_id,
        "name": HOST_NAME,
        "os": HOST_OS,
        "publicKey": b64(hs_pub),
        "ephemeral": b64(he_pub),
        "nonce": b64(HOST_NONCE),
    })
    transcript_input = (
        struct.pack(">I", len(client_hello)) + client_hello
        + struct.pack(">I", len(host_hello)) + host_hello
    )
    transcript = transcript_for(client_hello, host_hello)
    assert transcript == sha256(transcript_input)

    # Client side: its two private keys against the host's public points.
    c_dh1 = ce.exchange(ec.ECDH(), public_key(he_pub))
    c_dh2 = cs.exchange(ec.ECDH(), public_key(he_pub))
    c_dh3 = ce.exchange(ec.ECDH(), public_key(hs_pub))
    # Host side: its two private keys against the client's public points.
    h_dh1 = he.exchange(ec.ECDH(), public_key(ce_pub))
    h_dh2 = he.exchange(ec.ECDH(), public_key(cs_pub))
    h_dh3 = hs.exchange(ec.ECDH(), public_key(ce_pub))
    assert (c_dh1, c_dh2, c_dh3) == (h_dh1, h_dh2, h_dh3)
    ikm, prk, k_c2h, k_h2c = derive(c_dh1, c_dh2, c_dh3, transcript)
    assert derive(h_dh1, h_dh2, h_dh3, transcript)[1:] == (prk, k_c2h, k_h2c)

    # The host verifies the reveal against the commit from CLIENT_HELLO.
    assert hmac.compare_digest(commit_for(cs_pub, ce_pub, CLIENT_NONCE), commit)
    okm, code_value, code_digits, code_display = pair_code_for(prk, CLIENT_NONCE, HOST_NONCE)

    proof = qr_proof_for(QR_TOKEN, transcript)
    qr_message = D_QR + transcript
    assert len(qr_message) == 50
    uri = "sidetab://pair?v=1&id=%s&n=%s&a=%s&p=%d&t=%s" % (
        host_id, percent_encode(HOST_NAME), ",".join(QR_ADDRESSES), QR_PORT, b64url(QR_TOKEN)
    )

    pair_request_code = compact({"method": "code", "nonce": b64(CLIENT_NONCE)})
    pair_request_usb = compact({"method": "usb", "nonce": b64(CLIENT_NONCE)})
    pair_request_qr = compact({"method": "qr", "nonce": b64(CLIENT_NONCE), "tokenProof": b64url(proof)})
    pair_confirm = compact({"accept": True})
    host_confirm = compact({"known": False})
    pair_result = compact({"accept": True, "reason": "accepted"})

    c2h = [
        frame_entry(k_c2h, 0, PAIR_REQUEST, "PAIR_REQUEST", pair_request_code),
        frame_entry(k_c2h, 1, PAIR_CONFIRM, "PAIR_CONFIRM", pair_confirm),
    ]
    h2c = [
        frame_entry(k_h2c, 0, HOST_CONFIRM, "HOST_CONFIRM", host_confirm),
        frame_entry(k_h2c, 1, PAIR_RESULT, "PAIR_RESULT", pair_result),
    ]
    alternatives = [
        frame_entry(k_c2h, 0, PAIR_REQUEST, "PAIR_REQUEST (method usb)", pair_request_usb),
        frame_entry(k_c2h, 0, PAIR_REQUEST, "PAIR_REQUEST (method qr)", pair_request_qr),
    ]

    # --- negative cases ---
    bad_nonce = bytes([CLIENT_NONCE[0] ^ 0x01]) + CLIENT_NONCE[1:]
    bad_commit = commit_for(cs_pub, ce_pub, bad_nonce)
    assert bad_commit != commit
    _, _, bad_code_digits, _ = pair_code_for(prk, bad_nonce, HOST_NONCE)
    flipped_transcript = bytes([transcript[0] ^ 0x01]) + transcript[1:]
    proof_flipped_transcript = qr_proof_for(QR_TOKEN, flipped_transcript)
    wrong_token = bytes([QR_TOKEN[0] ^ 0x01]) + QR_TOKEN[1:]
    proof_wrong_token = qr_proof_for(wrong_token, transcript)
    assert proof_flipped_transcript != proof and proof_wrong_token != proof

    tampered = bytearray(bytes.fromhex(h2c[0]["ciphertextAndTagHex"]))
    tampered[-1] ^= 0x01
    header = bytes.fromhex(h2c[0]["headerHex"])
    try:
        AESGCM(k_h2c).decrypt(gcm_nonce(0), bytes(tampered), header)
        raise AssertionError("tampered frame decrypted")
    except InvalidTag:
        pass

    spoofed_host_hello = compact({
        "protocol": PROTOCOL,
        "id": "0" * 32,
        "name": HOST_NAME,
        "os": HOST_OS,
        "publicKey": b64(hs_pub),
        "ephemeral": b64(he_pub),
        "nonce": b64(HOST_NONCE),
    })
    short_nonce_host_hello = compact({
        "protocol": PROTOCOL,
        "id": host_id,
        "name": HOST_NAME,
        "os": HOST_OS,
        "publicKey": b64(hs_pub),
        "ephemeral": b64(he_pub),
        "nonce": b64(HOST_NONCE[:16]),
    })
    v2_host_hello = compact({
        "protocol": 2,
        "id": host_id,
        "name": HOST_NAME,
        "os": HOST_OS,
        "publicKey": b64(hs_pub),
        "ephemeral": b64(he_pub),
        "nonce": b64(HOST_NONCE[:16]),
        "known": False,
    })

    return {
        "description": DESCRIPTION,
        "version": 1,
        "protocol": PROTOCOL,
        "domainSeparators": {
            "commit": D_COMMIT.decode(),
            "clientToHost": D_C2H.decode(),
            "hostToClient": D_H2C.decode(),
            "pairCode": D_PAIR_CODE.decode(),
            "qrPair": D_QR.decode(),
        },
        "inputs": {
            "clientStaticScalarHex": CLIENT_STATIC_SCALAR.hex(),
            "clientEphemeralScalarHex": CLIENT_EPHEMERAL_SCALAR.hex(),
            "hostStaticScalarHex": HOST_STATIC_SCALAR.hex(),
            "hostEphemeralScalarHex": HOST_EPHEMERAL_SCALAR.hex(),
            "clientNonceHex": CLIENT_NONCE.hex(),
            "clientNonceB64": b64(CLIENT_NONCE),
            "hostNonceHex": HOST_NONCE.hex(),
            "hostNonceB64": b64(HOST_NONCE),
            "qrTokenHex": QR_TOKEN.hex(),
            "qrTokenB64url": b64url(QR_TOKEN),
            "clientName": CLIENT_NAME,
            "hostName": HOST_NAME,
            "hostOs": HOST_OS,
        },
        "keys": {
            "clientStaticPublicHex": cs_pub.hex(),
            "clientStaticPublicB64": b64(cs_pub),
            "clientEphemeralPublicHex": ce_pub.hex(),
            "clientEphemeralPublicB64": b64(ce_pub),
            "hostStaticPublicHex": hs_pub.hex(),
            "hostStaticPublicB64": b64(hs_pub),
            "hostEphemeralPublicHex": he_pub.hex(),
            "hostEphemeralPublicB64": b64(he_pub),
            "clientId": client_id,
            "hostId": host_id,
        },
        "messages": {
            "clientHelloUtf8": client_hello.decode("utf-8"),
            "clientHelloHex": client_hello.hex(),
            "clientHelloLength": len(client_hello),
            "hostHelloUtf8": host_hello.decode("utf-8"),
            "hostHelloHex": host_hello.hex(),
            "hostHelloLength": len(host_hello),
        },
        "derived": {
            "commitPreimageHex": commit_preimage.hex(),
            "commitHex": commit.hex(),
            "commitB64": b64(commit),
            "transcriptInputHex": transcript_input.hex(),
            "transcriptHex": transcript.hex(),
            "dh1Hex": c_dh1.hex(),
            "dh2Hex": c_dh2.hex(),
            "dh3Hex": c_dh3.hex(),
            "ikmHex": ikm.hex(),
            "prkHex": prk.hex(),
            "kC2HHex": k_c2h.hex(),
            "kH2CHex": k_h2c.hex(),
        },
        "pairCode": {
            "hkdfInfoHex": (D_PAIR_CODE + CLIENT_NONCE + HOST_NONCE).hex(),
            "okmHex": okm.hex(),
            "okmU64": str(int.from_bytes(okm, "big")),
            "value": code_value,
            "digits": code_digits,
            "display": code_display,
        },
        "qr": {
            "tokenHex": QR_TOKEN.hex(),
            "tokenB64url": b64url(QR_TOKEN),
            "hmacMessageHex": qr_message.hex(),
            "tokenProofHex": proof.hex(),
            "tokenProofB64url": b64url(proof),
            "addresses": QR_ADDRESSES,
            "port": QR_PORT,
            "uri": uri,
        },
        "plaintexts": {
            "hostConfirmKnownFalse": host_confirm.decode(),
            "hostConfirmKnownTrue": compact({"known": True}).decode(),
            "pairRequestCode": pair_request_code.decode(),
            "pairRequestUsb": pair_request_usb.decode(),
            "pairRequestQr": pair_request_qr.decode(),
            "pairConfirmAccept": pair_confirm.decode(),
            "pairResultAccepted": pair_result.decode(),
        },
        "frames": {
            "c2h": c2h,
            "h2c": h2c,
            "alternatives": alternatives,
        },
        "gcmNonces": {
            "maxCounter": MAX_COUNTER,
            "examples": [
                {"counter": c, "nonceHex": gcm_nonce(c).hex()}
                for c in (0, 1, 255, MAX_COUNTER - 1)
            ],
        },
        "negative": [
            {
                "name": "revealed nonce does not match the commit",
                "revealedClientNonceHex": bad_nonce.hex(),
                "recomputedCommitHex": bad_commit.hex(),
                "expected": "commit mismatch: the host closes the connection without BYE",
                "pairCodeWithThisNonceDigits": bad_code_digits,
            },
            {
                "name": "token proof over a transcript with byte 0 flipped",
                "transcriptHex": flipped_transcript.hex(),
                "tokenProofHex": proof_flipped_transcript.hex(),
                "tokenProofB64url": b64url(proof_flipped_transcript),
                "expected": "proof does not verify against the real transcript: PAIR_RESULT accept:false reason 'qr code expired or invalid', then BYE",
            },
            {
                "name": "token proof made with a token whose byte 0 is flipped",
                "tokenHex": wrong_token.hex(),
                "tokenProofHex": proof_wrong_token.hex(),
                "tokenProofB64url": b64url(proof_wrong_token),
                "expected": "proof does not verify: PAIR_RESULT accept:false reason 'qr code expired or invalid', then BYE; counts as one failed attempt",
            },
            {
                "name": "HOST_CONFIRM frame with the last tag byte flipped",
                "headerHex": h2c[0]["headerHex"],
                "nonceHex": h2c[0]["nonceHex"],
                "ciphertextAndTagHex": bytes(tampered).hex(),
                "expected": "AES-GCM authentication failure: the client closes the connection without BYE and adopts nothing",
            },
            {
                "name": "HOST_HELLO whose id is not SHA-256(publicKey)[:16]",
                "hostHelloUtf8": spoofed_host_hello.decode(),
                "expected": "reject before key derivation: close the socket, send nothing, record nothing",
            },
            {
                "name": "HOST_HELLO with a 16-byte nonce",
                "hostHelloUtf8": short_nonce_host_hello.decode(),
                "expected": "reject before key derivation: nonce must decode to exactly 32 bytes",
            },
            {
                "name": "HOST_HELLO from a protocol 2 host",
                "hostHelloUtf8": v2_host_hello.decode(),
                "expected": "not pairable: show '<host name> needs a Sidetab update' and close",
            },
        ],
    }


def render(vectors):
    return (json.dumps(vectors, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=DEFAULT_OUT, help="JSON path (default %(default)s)")
    parser.add_argument("--check", action="store_true",
                        help="do not write; exit 1 if the file differs from a fresh generation")
    args = parser.parse_args()

    data = render(build())
    if args.check:
        try:
            with open(args.out, "rb") as handle:
                current = handle.read()
        except OSError as error:
            print("FAIL: cannot read %s: %s" % (args.out, error))
            return 1
        if current != data:
            print("FAIL: %s is stale; rerun tools/gen_pairing_vectors.py" % args.out)
            return 1
        print("OK: %s matches the generator" % args.out)
        return 0

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "wb") as handle:
        handle.write(data)
    print("wrote %s (%d bytes)" % (args.out, len(data)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
