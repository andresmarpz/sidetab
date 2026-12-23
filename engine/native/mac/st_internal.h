// Private helpers shared by the macOS platform bindings.
#pragma once

#ifndef __STDC_WANT_LIB_EXT1__
#define __STDC_WANT_LIB_EXT1__ 1
#endif

#include <stddef.h>
#include <stdint.h>
#include <string.h>

#if defined(__cplusplus)
extern "C" {
#endif

// Writes one formatted line through st_log.
void st_logf(const char *format, ...) __attribute__((format(printf, 1, 2)));

// Wipes secrets so the compiler cannot remove the store.
void st_wipe(void *data, size_t len);

// Copies at most `cap` bytes and returns the full length.
size_t st_put_bytes(const uint8_t *data, size_t len, uint8_t *out, size_t cap);

#if defined(__cplusplus)
}
#endif
