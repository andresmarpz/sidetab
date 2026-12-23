// The event queue and byte buffers: the same on both systems.
#include "platform.h"

#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
typedef CRITICAL_SECTION Mutex;
typedef CONDITION_VARIABLE Condition;
#define mutex_init(m) InitializeCriticalSection(m)
#define mutex_free(m) DeleteCriticalSection(m)
#define mutex_lock(m) EnterCriticalSection(m)
#define mutex_unlock(m) LeaveCriticalSection(m)
#define condition_init(c) InitializeConditionVariable(c)
#define condition_free(c) ((void)(c))
#define condition_signal(c) WakeConditionVariable(c)
static void condition_wait(Condition *c, Mutex *m, int64_t us) { SleepConditionVariableCS(c, m, (DWORD)((us + 999) / 1000)); }
#else
#include <pthread.h>
#include <time.h>
typedef pthread_mutex_t Mutex;
typedef pthread_cond_t Condition;
#define mutex_init(m) pthread_mutex_init(m, NULL)
#define mutex_free(m) pthread_mutex_destroy(m)
#define mutex_lock(m) pthread_mutex_lock(m)
#define mutex_unlock(m) pthread_mutex_unlock(m)
#define condition_init(c) pthread_cond_init(c, NULL)
#define condition_free(c) pthread_cond_destroy(c)
#define condition_signal(c) pthread_cond_signal(c)
static void condition_wait(Condition *c, Mutex *m, int64_t us) {
    struct timespec wait = {us / 1000000, (us % 1000000) * 1000};
    pthread_cond_timedwait_relative_np(c, m, &wait);
}
#endif

typedef struct Bytes {
    size_t len;
    uint8_t data[];
} Bytes;

StHandle st_bytes_new(const uint8_t *data, size_t len) {
    Bytes *bytes = malloc(sizeof(Bytes) + len);
    if (!bytes) return 0;
    bytes->len = len;
    if (len) memcpy(bytes->data, data, len);
    return (StHandle)(uintptr_t)bytes;
}

size_t st_bytes_len(StHandle handle) { return handle ? ((Bytes *)(uintptr_t)handle)->len : 0; }

int32_t st_bytes_read(StHandle handle, uint8_t *out, size_t cap) {
    Bytes *bytes = (Bytes *)(uintptr_t)handle;
    if (!bytes || cap < bytes->len) return 0;
    if (bytes->len) memcpy(out, bytes->data, bytes->len);
    return 1;
}

void st_bytes_free(StHandle handle) { free((void *)(uintptr_t)handle); }

typedef struct Queue {
    Mutex mutex;
    Condition ready;
    StEvent *ring;
    size_t capacity, head, count;
    int wake_pending;
} Queue;

StHandle st_queue_new(void) {
    Queue *queue = calloc(1, sizeof(Queue));
    if (!queue) return 0;
    queue->capacity = 256;
    queue->ring = calloc(queue->capacity, sizeof(StEvent));
    if (!queue->ring) {
        free(queue);
        return 0;
    }
    mutex_init(&queue->mutex);
    condition_init(&queue->ready);
    return (StHandle)(uintptr_t)queue;
}

static void release_event(const StEvent *event) {
    if (!event->handle) return;
    if (event->kind == ST_EVENT_FRAME || event->kind == ST_EVENT_STILL) st_frame_release(event->handle);
    else st_bytes_free(event->handle);
}

void st_queue_free(StHandle handle) {
    Queue *queue = (Queue *)(uintptr_t)handle;
    if (!queue) return;
    for (size_t i = 0; i < queue->count; i++) release_event(&queue->ring[(queue->head + i) % queue->capacity]);
    condition_free(&queue->ready);
    mutex_free(&queue->mutex);
    free(queue->ring);
    free(queue);
}

static int grow(Queue *queue) {
    StEvent *ring = calloc(queue->capacity * 2, sizeof(StEvent));
    if (!ring) return 0;
    for (size_t i = 0; i < queue->count; i++) ring[i] = queue->ring[(queue->head + i) % queue->capacity];
    free(queue->ring);
    queue->ring = ring;
    queue->head = 0;
    queue->capacity *= 2;
    return 1;
}

void st_queue_post(StHandle handle, const StEvent *event) {
    Queue *queue = (Queue *)(uintptr_t)handle;
    mutex_lock(&queue->mutex);
    if (queue->count == queue->capacity && !grow(queue)) {
        mutex_unlock(&queue->mutex);
        release_event(event);
        return;
    }
    queue->ring[(queue->head + queue->count++) % queue->capacity] = *event;
    condition_signal(&queue->ready);
    mutex_unlock(&queue->mutex);
}

void st_queue_wake(StHandle handle) {
    Queue *queue = (Queue *)(uintptr_t)handle;
    mutex_lock(&queue->mutex);
    queue->wake_pending = 1;
    condition_signal(&queue->ready);
    mutex_unlock(&queue->mutex);
}

int32_t st_queue_wait(StHandle handle, StEvent *out, int64_t timeout_us) {
    Queue *queue = (Queue *)(uintptr_t)handle;
    int32_t got = 0;
    mutex_lock(&queue->mutex);
    if (!queue->count && !queue->wake_pending && timeout_us > 0) condition_wait(&queue->ready, &queue->mutex, timeout_us);
    if (queue->wake_pending) {
        queue->wake_pending = 0;
        *out = (StEvent){.kind = ST_EVENT_WAKE};
        got = 1;
    } else if (queue->count) {
        *out = queue->ring[queue->head];
        queue->head = (queue->head + 1) % queue->capacity;
        queue->count--;
        got = 1;
    }
    mutex_unlock(&queue->mutex);
    return got;
}
