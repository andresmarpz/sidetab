// The JNI table and foreign-thread scratch slot C must provide for Blood.
#include <stdint.h>
#include <stddef.h>
#include <pthread.h>

typedef int32_t (*decode_fn)(
    int32_t codec,
    const uint8_t *src, size_t src_size, int32_t src_off, int32_t src_len,
    const int32_t *chunks, size_t chunks_size,
    uint8_t *dst, size_t dst_size);

typedef int32_t (*get_array_length_fn)(void *env, void *array);
typedef void *(*get_primitive_array_critical_fn)(void *env, void *array, void *is_copy);
typedef void (*release_primitive_array_critical_fn)(void *env, void *array, void *carry, int32_t mode);
typedef void *(*get_direct_buffer_address_fn)(void *env, void *buf);
typedef int64_t (*get_direct_buffer_capacity_fn)(void *env, void *buf);

static void *jni_slot(void *env, uint32_t slot) {
    void **table = *(void ***)env;
    return table[slot];
}

// One scratch behind a lock, shared by every calling thread; dispatch holds the lock across decode.
static pthread_mutex_t decode_lock = PTHREAD_MUTEX_INITIALIZER;
static uint64_t scratch_handle = 0;

uint64_t sidetab_scratch_get(void) { return scratch_handle; }
void sidetab_scratch_set(uint64_t handle) { scratch_handle = handle; }

// Calls `decode` with the Java arrays pinned and the direct buffer's memory as slices.
int32_t sidetab_jni_dispatch(
    uint64_t env_raw, int32_t codec, uint64_t src_raw, int32_t src_off, int32_t src_len,
    uint64_t chunks_raw, uint64_t dst_raw, decode_fn decode) {
    if (env_raw == 0 || decode == 0) { return -2; }
    void *env = (void *)(uintptr_t)env_raw;
    void *src = (void *)(uintptr_t)src_raw;
    void *chunks = (void *)(uintptr_t)chunks_raw;
    void *dst = (void *)(uintptr_t)dst_raw;

    get_array_length_fn array_length = (get_array_length_fn)jni_slot(env, 171u);
    int32_t src_size = src != 0 ? array_length(env, src) : 0;
    int32_t chunks_size = chunks != 0 ? array_length(env, chunks) : 0;
    if (src_size < 0 || chunks_size < 0) { return -2; }

    void *dst_addr = 0;
    int64_t dst_cap = 0;
    if (dst != 0) {
        get_direct_buffer_address_fn direct_address = (get_direct_buffer_address_fn)jni_slot(env, 230u);
        get_direct_buffer_capacity_fn direct_capacity = (get_direct_buffer_capacity_fn)jni_slot(env, 231u);
        dst_addr = direct_address(env, dst);
        dst_cap = direct_capacity(env, dst);
    }
    if (dst_addr == 0 || dst_cap < 0) { dst_addr = 0; dst_cap = 0; }

    get_primitive_array_critical_fn pin = (get_primitive_array_critical_fn)jni_slot(env, 222u);
    release_primitive_array_critical_fn unpin = (release_primitive_array_critical_fn)jni_slot(env, 223u);
    const void *src_ptr = 0;
    const void *chunks_ptr = 0;
    pthread_mutex_lock(&decode_lock);
    if (src_size > 0 && src != 0) {
        src_ptr = pin(env, src, 0);
        if (src_ptr == 0) { pthread_mutex_unlock(&decode_lock); return -2; }
    }
    if (chunks_size > 0 && chunks != 0) {
        chunks_ptr = pin(env, chunks, 0);
        if (chunks_ptr == 0) {
            if (src_ptr != 0) { unpin(env, src, (void *)src_ptr, 2); }
            pthread_mutex_unlock(&decode_lock);
            return -2;
        }
    }

    int32_t result = decode(
        codec,
        (const uint8_t *)src_ptr, (size_t)src_size, src_off, src_len,
        (const int32_t *)chunks_ptr, (size_t)chunks_size,
        (uint8_t *)dst_addr, (size_t)dst_cap);

    if (chunks_ptr != 0) { unpin(env, chunks, (void *)chunks_ptr, 2); }
    if (src_ptr != 0) { unpin(env, src, (void *)src_ptr, 2); }
    pthread_mutex_unlock(&decode_lock);
    return result;
}
