#!/usr/bin/env python3
"""Extract the x64 Visual C++ runtime DLLs from Microsoft's redistributable.

Microsoft's Visual C++ Redistributable license allows shipping these runtime DLLs beside an
application. The redistributable is downloaded from Microsoft's pinned release URL and checked
against its SHA-256 before the three DLLs Blood's Windows binaries import are extracted and
checked. Usage: fetch-vcredist.py OUT_DIR
"""
import hashlib
import os
import struct
import sys
import urllib.request
import zlib
from pathlib import Path

URL = (
    "https://download.visualstudio.microsoft.com/download/pr/"
    "ced55bd0-7b56-4221-832d-ba87f2f40e8c/"
    "CC0FF0EB1DC3F5188AE6300FAEF32BF5BEEBA4BDD6E8E445A9184072096B713B/"
    "VC_redist.x64.exe"
)
REDIST_SHA256 = "cc0ff0eb1dc3f5188ae6300faef32bf5beeba4bdd6e8e445a9184072096b713b"
DLLS = {
    "msvcp140.dll": ("msvcp140.dll_amd64", "0f885b509a685d2bbfa652fed26b5fb31d88fbdab0a978c641d1c7b8aa460aa9"),
    "vcruntime140.dll": ("vcruntime140.dll_amd64", "d5e4d9a3e835fa679450145d6a7d94e36573a509317111904d9b3712c30d9066"),
    "vcruntime140_1.dll": ("vcruntime140_1.dll_amd64", "1f2d41c4aa5db0bc33ebf7b66d72943a817d7ce6cbe880502a9403823633093f"),
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_cab(data: bytes, offset: int = 0):
    fields = struct.unpack_from("<4sIIIIIBBHHHHH", data, offset)
    if fields[0] != b"MSCF":
        raise ValueError("not a cabinet")
    _, _, _, _, coff_files, _, _, _, n_folders, n_files, flags, _, _ = fields
    pos = offset + 36
    if flags & 4:
        cb_header, cb_folder, cb_data = struct.unpack_from("<HBB", data, pos)
        pos += 4 + cb_header
    else:
        cb_folder, cb_data = 4, 4
    folders = []
    for _ in range(n_folders):
        coff, n_data, compression = struct.unpack_from("<IHH", data, pos)
        pos += 4 + cb_folder
        folders.append((coff, n_data, compression))
    pos = offset + coff_files
    files = []
    for _ in range(n_files):
        size, uoff, folder, _, _, _ = struct.unpack_from("<IIHHHH", data, pos)
        pos += 16
        end = data.index(b"\0", pos)
        name = data[pos:end].decode("utf-8", "replace")
        pos = end + 1
        files.append((name, size, uoff, folder))
    return folders, files


def extract_cab(data: bytes, offset: int = 0):
    folders, files = parse_cab(data, offset)
    out = bytearray()
    for coff, n_data, compression in folders:
        if compression != 1:
            raise ValueError(f"unsupported cabinet compression {compression:#x}")
        pos = offset + coff
        for i in range(n_data):
            _, cb_data, cb_uncomp = struct.unpack_from("<IHH", data, pos)
            block = data[pos + 8 : pos + 8 + cb_data]
            pos += 8 + cb_data
            if block[:2] != b"CK":
                raise ValueError("bad MSZIP block")
            if i == 0:
                chunk = zlib.decompress(block[2:], -15)
            else:
                dec = zlib.decompressobj(-15, zdict=bytes(out[-32768:]))
                chunk = dec.decompress(block[2:]) + dec.flush()
            if len(chunk) != cb_uncomp:
                raise ValueError("bad MSZIP block size")
            out += chunk
    return {name: bytes(out[uoff : uoff + size]) for name, size, uoff, _ in files}


def load_redist(cache: Path) -> bytes:
    if cache.is_file():
        data = cache.read_bytes()
        if sha256(data) == REDIST_SHA256:
            return data
    print(f"downloading Visual C++ redistributable to {cache}", file=sys.stderr)
    cache.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(URL, timeout=120) as response:
        data = response.read()
    if sha256(data) != REDIST_SHA256:
        sys.exit("downloaded vc_redist.x64.exe has the wrong SHA-256")
    tmp = cache.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, cache)
    return data


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: fetch-vcredist.py OUT_DIR")
    out_dir = Path(sys.argv[1])
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = Path(os.environ.get("SIDETAB_VCREDIST_CACHE", Path.home() / ".cache/sidetab-vcredist"))
    redist = load_redist(cache_dir / "vc_redist.x64.exe")
    pos = 0
    while True:
        at = redist.find(b"MSCF", pos)
        if at < 0:
            sys.exit("payload cabinet not found in vc_redist.x64.exe")
        pos = at + 1
        try:
            _, files = parse_cab(redist, at)
        except Exception:
            continue
        if not any(name == "a12" for name, _, _, _ in files):
            continue
        payload = extract_cab(redist, at)
        for blob in payload.values():
            if blob[:4] != b"MSCF":
                continue
            try:
                _, inner_files = parse_cab(blob)
            except Exception:
                continue
            names = {name for name, _, _, _ in inner_files}
            if not all(src in names for src, _ in DLLS.values()):
                continue
            inner = extract_cab(blob)
            for dst, (src, want) in DLLS.items():
                data = inner[src]
                if sha256(data) != want:
                    sys.exit(f"{src} has the wrong SHA-256")
                (out_dir / dst).write_bytes(data)
            return
        sys.exit("x64 runtime cabinet not found in vc_redist.x64.exe")


if __name__ == "__main__":
    main()
