// The event queue and byte buffers: the same on both systems.
#include "platform.h"

#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
typedef CRITICAL_SECTION Mutex;
#define mutex_init(m) InitializeCriticalSection(m)
#define mutex_free(m) DeleteCriticalSection(m)
#define mutex_lock(m) EnterCriticalSection(m)
#define mutex_unlock(m) LeaveCriticalSection(m)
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

typedef struct Entry {
    StEvent event;
    uint64_t posted_us;
} Entry;

typedef struct Queue {
    Mutex mutex;
#ifdef _WIN32
    HANDLE posted;
    HANDLE timer;
#else
    Condition ready;
#endif
    Entry *ring;
    size_t capacity, head, count;
    uint64_t taken_posted_us;
    int wake_pending;
} Queue;

StHandle st_queue_new(void) {
    Queue *queue = calloc(1, sizeof(Queue));
    if (!queue) return 0;
    queue->capacity = 256;
    queue->ring = calloc(queue->capacity, sizeof(Entry));
    if (!queue->ring) {
        free(queue);
        return 0;
    }
    mutex_init(&queue->mutex);
#ifdef _WIN32
    queue->posted = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (!queue->posted) {
        mutex_free(&queue->mutex);
        free(queue->ring);
        free(queue);
        return 0;
    }
    queue->timer = CreateWaitableTimerExW(NULL, NULL, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, TIMER_ALL_ACCESS);
    if (!queue->timer) queue->timer = CreateWaitableTimerW(NULL, FALSE, NULL);
#else
    condition_init(&queue->ready);
#endif
    return (StHandle)(uintptr_t)queue;
}

static void queue_signal(Queue *queue) {
#ifdef _WIN32
    SetEvent(queue->posted);
#else
    condition_signal(&queue->ready);
#endif
}

static void release_event(const StEvent *event) {
    if (!event->handle) return;
    if (event->kind == ST_EVENT_FRAME || event->kind == ST_EVENT_STILL) st_frame_release(event->handle);
    else st_bytes_free(event->handle);
}

void st_queue_free(StHandle handle) {
    Queue *queue = (Queue *)(uintptr_t)handle;
    if (!queue) return;
    for (size_t i = 0; i < queue->count; i++) release_event(&queue->ring[(queue->head + i) % queue->capacity].event);
#ifdef _WIN32
    if (queue->timer) CloseHandle(queue->timer);
    if (queue->posted) CloseHandle(queue->posted);
#else
    condition_free(&queue->ready);
#endif
    mutex_free(&queue->mutex);
    free(queue->ring);
    free(queue);
}

static int grow(Queue *queue) {
    Entry *ring = calloc(queue->capacity * 2, sizeof(Entry));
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
    int signal = queue->count == 0 && !queue->wake_pending;
    queue->ring[(queue->head + queue->count++) % queue->capacity] = (Entry){*event, st_now_us()};
    if (signal) queue_signal(queue);
    mutex_unlock(&queue->mutex);
}

void st_queue_wake(StHandle handle) {
    Queue *queue = (Queue *)(uintptr_t)handle;
    mutex_lock(&queue->mutex);
    int signal = !queue->wake_pending && queue->count == 0;
    queue->wake_pending = 1;
    if (signal) queue_signal(queue);
    mutex_unlock(&queue->mutex);
}

#ifdef _WIN32
static void queue_wait_timeout(Queue *queue, int64_t timeout_us) {
    if (queue->timer) {
        const int64_t max_wait_us = 365LL * 24 * 3600 * 1000000LL;
        if (timeout_us > max_wait_us) timeout_us = max_wait_us;
        LARGE_INTEGER due;
        due.QuadPart = -(timeout_us * 10LL);
        if (SetWaitableTimer(queue->timer, &due, 0, NULL, NULL, FALSE)) {
            HANDLE handles[2] = {queue->posted, queue->timer};
            WaitForMultipleObjects(2, handles, FALSE, INFINITE);
            return;
        }
    }
    DWORD ms = (DWORD)((timeout_us + 999) / 1000);
    if (ms == 0) ms = 1;
    if (ms > 0xFFFFFFFEul) ms = 0xFFFFFFFEul;
    WaitForSingleObject(queue->posted, ms);
}
#endif

int32_t st_queue_wait(StHandle handle, StEvent *out, int64_t timeout_us) {
    Queue *queue = (Queue *)(uintptr_t)handle;
    int32_t got = 0;
    mutex_lock(&queue->mutex);
    if (!queue->count && !queue->wake_pending && timeout_us != 0) {
#ifdef _WIN32
        ResetEvent(queue->posted);
        mutex_unlock(&queue->mutex);
        if (timeout_us < 0) WaitForSingleObject(queue->posted, INFINITE);
        else queue_wait_timeout(queue, timeout_us);
        mutex_lock(&queue->mutex);
#else
        if (timeout_us < 0) pthread_cond_wait(&queue->ready, &queue->mutex);
        else condition_wait(&queue->ready, &queue->mutex, timeout_us);
#endif
    }
    if (queue->wake_pending) {
        queue->wake_pending = 0;
        *out = (StEvent){.kind = ST_EVENT_WAKE};
        got = 1;
    } else if (queue->count) {
        *out = queue->ring[queue->head].event;
        queue->taken_posted_us = queue->ring[queue->head].posted_us;
        queue->head = (queue->head + 1) % queue->capacity;
        queue->count--;
        got = 1;
    }
    mutex_unlock(&queue->mutex);
    return got;
}

uint64_t st_queue_posted_us(StHandle handle) { return ((Queue *)(uintptr_t)handle)->taken_posted_us; }

// Detached OS thread for a long-lived engine loop. fn is a C-callable Blood callback.
#ifdef _WIN32
typedef struct ThreadStart {
    StHandle fn;
    StHandle arg;
} ThreadStart;
static DWORD WINAPI thread_start_trampoline(LPVOID param) {
    ThreadStart *start = (ThreadStart *)param;
    StHandle fn = start->fn;
    StHandle arg = start->arg;
    free(start);
    ((void (*)(StHandle))(uintptr_t)fn)(arg);
    return 0;
}
#else
typedef struct ThreadStart {
    StHandle fn;
    StHandle arg;
} ThreadStart;
static void *thread_start_trampoline(void *param) {
    ThreadStart *start = (ThreadStart *)param;
    StHandle fn = start->fn;
    StHandle arg = start->arg;
    free(start);
    ((void (*)(StHandle))(uintptr_t)fn)(arg);
    return NULL;
}
#endif
int32_t st_thread_start(StHandle fn, StHandle arg) {
    ThreadStart *start = (ThreadStart *)malloc(sizeof(ThreadStart));
    if (!start) return 0;
    start->fn = fn;
    start->arg = arg;
#ifdef _WIN32
    HANDLE thread = CreateThread(NULL, 0, thread_start_trampoline, start, 0, NULL);
    if (!thread) { free(start); return 0; }
    CloseHandle(thread);
#else
    pthread_t thread;
    pthread_attr_t attr;
    if (pthread_attr_init(&attr) != 0) { free(start); return 0; }
    pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
    int rc = pthread_create(&thread, &attr, thread_start_trampoline, start);
    pthread_attr_destroy(&attr);
    if (rc != 0) { free(start); return 0; }
#endif
    return 1;
}
