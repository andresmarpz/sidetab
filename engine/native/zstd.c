// Lossless regions use libzstd 1.6.0 (zstd/, compression only, verbatim). Blood's compressor takes about
// twice the CPU per byte, which was most of the engine's CPU during a window drag.
#include <stddef.h>
#include <stdint.h>

#include "zstd/zstd.h"

// One context per thread. Pool threads live as long as the program, so the contexts are never freed.
static _Thread_local ZSTD_CCtx *context;

uint64_t st_zstd_compress(const uint8_t *data, size_t data_len, uint8_t *out, size_t out_len) {
    if (!context) context = ZSTD_createCCtx();
    if (!context) return 0;
    size_t n = ZSTD_compressCCtx(context, out, out_len, data, data_len, 1);
    return ZSTD_isError(n) ? 0 : n;
}
