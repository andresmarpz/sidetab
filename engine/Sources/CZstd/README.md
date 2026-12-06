# CZstd

Vendored zstd 1.5.6 single-file library, used by the lossless region codec
(`docs/specs/01-lossless-regions.md` §4.1).

- Source tarball: `https://github.com/facebook/zstd/releases/download/v1.5.6/zstd-1.5.6.tar.gz`
- SHA-256 of the tarball: `8c29e06cf42aacc1eafc4077ae2ec6c6fcb96a626157e0593d5e82a34fd403c1`
- `zstd.c` was generated with the release's `build/single_file_libs/create_single_file_library.sh`,
  then line 47 was commented out so `ZSTD_MULTITHREAD` stays undefined as the spec requires.
- `include/zstd.h` is the release's `lib/zstd.h`.
- `LICENSE` is the release's BSD license.
