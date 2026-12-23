// TCP sockets for the engine's server: thin POSIX/Winsock bindings behind platform.h.
#ifndef _CRT_SECURE_NO_WARNINGS
#define _CRT_SECURE_NO_WARNINGS
#endif
#ifdef _WIN32
// SIO_TCP_INFO is declared from Windows 10 1703; older systems refuse the call.
#define _WIN32_WINNT 0x0A00
#define NTDDI_VERSION 0x0A000003
#endif
#include "platform.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <winsock2.h>
#include <ws2tcpip.h>
#include <mstcpip.h>
typedef SOCKET Sock;
#define SOCK_BAD INVALID_SOCKET
#else
#include <arpa/inet.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <stdatomic.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
typedef int Sock;
#define SOCK_BAD (-1)
#endif

// Keep unsent bytes bounded so a blocking write reflects the link, not a deep kernel queue.
// Loopback measurement on macOS with a non-reading peer (SO_NWRITE with a blocked 16 KiB send):
// default TCP_NOTSENT_LOWAT 0 held 657080 B; TCP_NOTSENT_LOWAT 32768 held 279680 B (~56 ms at
// 40 Mb/s), while SO_SNDBUF=16384 held 16384 B but caps throughput. Windows has no
// TCP_NOTSENT_LOWAT; leaving SO_SNDBUF unset keeps Windows' dynamic send buffering, which grows
// with the connection's bandwidth-delay product (a fixed 64 KiB cap throttles high-RTT Wi-Fi).
static void tune_stream(Sock sock) {
    int one = 1;
    setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, (const char *)&one, sizeof(one));
#ifndef _WIN32
#ifdef SO_NOSIGPIPE
    setsockopt(sock, SOL_SOCKET, SO_NOSIGPIPE, (const char *)&one, sizeof(one));
#endif
#ifdef TCP_NOTSENT_LOWAT
    int lowat = 32 * 1024;
    setsockopt(sock, IPPROTO_TCP, TCP_NOTSENT_LOWAT, (const char *)&lowat, sizeof(lowat));
#elif defined(__APPLE__)
    int lowat = 32 * 1024;
    setsockopt(sock, IPPROTO_TCP, 513, (const char *)&lowat, sizeof(lowat));
#endif
#endif
}

static void log_fail(const char *what) {
    char line[160];
    int n;
#ifdef _WIN32
    int err = WSAGetLastError();
    n = snprintf(line, sizeof(line), "st_tcp: %s failed: %d", what, err);
#else
    int err = errno;
    n = snprintf(line, sizeof(line), "st_tcp: %s failed: %s", what, strerror(err));
#endif
    if (n > 0) st_log((const uint8_t *)line, (size_t)n);
}

#ifdef _WIN32
static INIT_ONCE wsa_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK wsa_init(PINIT_ONCE once, PVOID param, PVOID *ctx) {
    (void)once; (void)param; (void)ctx;
    WSADATA data;
    WSAStartup(MAKEWORD(2, 2), &data);
    return TRUE;
}
static void ensure_wsa(void) { InitOnceExecuteOnce(&wsa_once, wsa_init, NULL, NULL); }
#else
static void ensure_wsa(void) {}
#endif

static int set_nonblocking(Sock sock, int on) {
#ifdef _WIN32
    u_long mode = on ? 1u : 0u;
    return ioctlsocket(sock, FIONBIO, &mode) == 0 ? 1 : 0;
#else
    int flags = fcntl(sock, F_GETFL, 0);
    if (flags < 0) return 0;
    if (on) flags |= O_NONBLOCK;
    else flags &= ~O_NONBLOCK;
    return fcntl(sock, F_SETFL, flags) == 0 ? 1 : 0;
#endif
}

// ---- Listener wait -----------------------------------------------------------------------

#ifdef _WIN32

typedef struct Wait {
    volatile LONG refs;
    CRITICAL_SECTION lock;
    int pending;
    HANDLE wake_event;
    Sock sock[2];
    HANDLE sock_event[2];
    int has_sock[2];
} Wait;

static int bind_wait_listener(Wait *wait, int slot, Sock sock) {
    if (wait->has_sock[slot] && wait->sock[slot] == sock) return 1;
    if (wait->has_sock[slot]) {
        WSAEventSelect(wait->sock[slot], NULL, 0);
        if (wait->sock_event[slot]) CloseHandle(wait->sock_event[slot]);
        wait->sock_event[slot] = NULL;
        wait->sock[slot] = 0;
        wait->has_sock[slot] = 0;
    }
    if (sock == 0 || sock == INVALID_SOCKET) return 1;
    HANDLE event = WSACreateEvent();
    if (!event) {
        log_fail("WSACreateEvent");
        return 0;
    }
    if (WSAEventSelect(sock, event, FD_ACCEPT) != 0) {
        log_fail("WSAEventSelect");
        CloseHandle(event);
        return 0;
    }
    wait->sock[slot] = sock;
    wait->sock_event[slot] = event;
    wait->has_sock[slot] = 1;
    return 1;
}

#else

typedef struct Wait {
    _Atomic int refs;
    pthread_mutex_t lock;
    int pending;
    int pipe_read;
    int pipe_write;
} Wait;

static uint64_t mono_ns(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000000000ull + (uint64_t)now.tv_nsec;
}

static void drain_wake_pipe(Wait *wait) {
    char bytes[64];
    for (;;) {
        ssize_t n = read(wait->pipe_read, bytes, sizeof(bytes));
        if (n > 0) continue;
        if (n < 0 && errno == EINTR) continue;
        break;
    }
}

#endif

StHandle st_wait_new(void) {
    ensure_wsa();
    Wait *wait = calloc(1, sizeof(Wait));
    if (!wait) return 0;
#ifdef _WIN32
    wait->refs = 1;
    InitializeCriticalSection(&wait->lock);
    wait->wake_event = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (!wait->wake_event) {
        log_fail("CreateEventW");
        DeleteCriticalSection(&wait->lock);
        free(wait);
        return 0;
    }
#else
    atomic_init(&wait->refs, 1);
    if (pthread_mutex_init(&wait->lock, NULL) != 0) {
        free(wait);
        return 0;
    }
    int fds[2];
    if (pipe(fds) != 0) {
        log_fail("pipe");
        pthread_mutex_destroy(&wait->lock);
        free(wait);
        return 0;
    }
    if (!set_nonblocking(fds[0], 1) || !set_nonblocking(fds[1], 1)) {
        log_fail("pipe nonblocking");
        close(fds[0]);
        close(fds[1]);
        pthread_mutex_destroy(&wait->lock);
        free(wait);
        return 0;
    }
    wait->pipe_read = fds[0];
    wait->pipe_write = fds[1];
#endif
    return (StHandle)(uintptr_t)wait;
}

StHandle st_wait_share(StHandle handle) {
    Wait *wait = (Wait *)(uintptr_t)handle;
    if (!wait) return 0;
#ifdef _WIN32
    InterlockedIncrement(&wait->refs);
#else
    atomic_fetch_add(&wait->refs, 1);
#endif
    return handle;
}

void st_wait_free(StHandle handle) {
    Wait *wait = (Wait *)(uintptr_t)handle;
    if (!wait) return;
#ifdef _WIN32
    if (InterlockedDecrement(&wait->refs) != 0) return;
    for (int i = 0; i < 2; i++) {
        if (wait->sock_event[i]) CloseHandle(wait->sock_event[i]);
    }
    if (wait->wake_event) CloseHandle(wait->wake_event);
    DeleteCriticalSection(&wait->lock);
#else
    if (atomic_fetch_sub(&wait->refs, 1) != 1) return;
    if (wait->pipe_read >= 0) close(wait->pipe_read);
    if (wait->pipe_write >= 0) close(wait->pipe_write);
    pthread_mutex_destroy(&wait->lock);
#endif
    free(wait);
}

void st_wait_wake(StHandle handle) {
    Wait *wait = (Wait *)(uintptr_t)handle;
    if (!wait) return;
#ifdef _WIN32
    EnterCriticalSection(&wait->lock);
    int signal = !wait->pending;
    wait->pending = 1;
    if (signal) SetEvent(wait->wake_event);
    LeaveCriticalSection(&wait->lock);
#else
    pthread_mutex_lock(&wait->lock);
    int signal = !wait->pending;
    wait->pending = 1;
    pthread_mutex_unlock(&wait->lock);
    if (signal) {
        char byte = 1;
        for (;;) {
            ssize_t n = write(wait->pipe_write, &byte, 1);
            if (n == 1) break;
            if (n < 0 && errno == EINTR) continue;
            break;
        }
    }
#endif
}

int32_t st_wait_listeners(StHandle handle, StHandle first_handle, StHandle second_handle, int64_t timeout_us) {
    Wait *wait = (Wait *)(uintptr_t)handle;
    if (!wait) return ST_WAIT_ERROR;
#ifdef _WIN32
    Sock first = (Sock)(uintptr_t)first_handle;
    Sock second = (Sock)(uintptr_t)second_handle;
    if (!bind_wait_listener(wait, 0, first) || !bind_wait_listener(wait, 1, second)) {
        return ST_WAIT_ERROR;
    }
    uint64_t deadline = 0;
    if (timeout_us >= 0) {
        uint64_t ms = ((uint64_t)timeout_us + 999ull) / 1000ull;
        deadline = GetTickCount64() + ms;
    }
    for (;;) {
        EnterCriticalSection(&wait->lock);
        if (wait->pending) {
            wait->pending = 0;
            ResetEvent(wait->wake_event);
            LeaveCriticalSection(&wait->lock);
            return ST_WAIT_WAKE;
        }
        LeaveCriticalSection(&wait->lock);
        HANDLE handles[3];
        int slots[3];
        DWORD count = 1;
        handles[0] = wait->wake_event;
        slots[0] = -1;
        for (int i = 0; i < 2; i++) {
            if (wait->has_sock[i] && wait->sock_event[i]) {
                handles[count] = wait->sock_event[i];
                slots[count] = i;
                count += 1;
            }
        }
        DWORD wait_ms = INFINITE;
        if (timeout_us >= 0) {
            uint64_t now = GetTickCount64();
            if (now >= deadline) wait_ms = 0;
            else {
                uint64_t left = deadline - now;
                wait_ms = left > 0xFFFFFFFEull ? 0xFFFFFFFEul : (DWORD)left;
            }
        }
        DWORD result = WaitForMultipleObjects(count, handles, FALSE, wait_ms);
        if (result == WAIT_TIMEOUT) return ST_WAIT_TIMEOUT;
        if (result == WAIT_FAILED) {
            log_fail("WaitForMultipleObjects");
            return ST_WAIT_ERROR;
        }
        if (result >= WAIT_OBJECT_0 && result < WAIT_OBJECT_0 + count) {
            DWORD index = result - WAIT_OBJECT_0;
            if (slots[index] < 0) {
                EnterCriticalSection(&wait->lock);
                int got = wait->pending;
                if (got) {
                    wait->pending = 0;
                    ResetEvent(wait->wake_event);
                }
                LeaveCriticalSection(&wait->lock);
                if (got) return ST_WAIT_WAKE;
                continue;
            }
            int slot = slots[index];
            WSANETWORKEVENTS network;
            memset(&network, 0, sizeof(network));
            if (WSAEnumNetworkEvents(wait->sock[slot], wait->sock_event[slot], &network) != 0) {
                log_fail("WSAEnumNetworkEvents");
                return ST_WAIT_ERROR;
            }
            return slot == 0 ? ST_WAIT_FIRST : ST_WAIT_SECOND;
        }
        continue;
    }
#else
    int first = (int)(uintptr_t)first_handle;
    int second = (int)(uintptr_t)second_handle;
    uint64_t deadline = 0;
    if (timeout_us >= 0) deadline = mono_ns() + (uint64_t)timeout_us * 1000ull;
    for (;;) {
        pthread_mutex_lock(&wait->lock);
        if (wait->pending) {
            wait->pending = 0;
            pthread_mutex_unlock(&wait->lock);
            return ST_WAIT_WAKE;
        }
        pthread_mutex_unlock(&wait->lock);
        struct pollfd fds[3];
        int first_index = -1;
        int second_index = -1;
        nfds_t count = 0;
        fds[count].fd = wait->pipe_read;
        fds[count].events = POLLIN;
        fds[count].revents = 0;
        count += 1;
        if (first != 0) {
            first_index = (int)count;
            fds[count].fd = first;
            fds[count].events = POLLIN;
            fds[count].revents = 0;
            count += 1;
        }
        if (second != 0) {
            second_index = (int)count;
            fds[count].fd = second;
            fds[count].events = POLLIN;
            fds[count].revents = 0;
            count += 1;
        }
        int timeout_ms = -1;
        if (timeout_us >= 0) {
            uint64_t now = mono_ns();
            if (now >= deadline) {
                timeout_ms = 0;
            } else {
                uint64_t left = (deadline - now + 999999ull) / 1000000ull;
                timeout_ms = left > 2147483647ull ? 2147483647 : (int)left;
            }
        }
        int rc = poll(fds, count, timeout_ms);
        if (rc < 0) {
            if (errno == EINTR) continue;
            log_fail("poll");
            return ST_WAIT_ERROR;
        }
        if (rc == 0) {
            if (timeout_us >= 0 && mono_ns() >= deadline) return ST_WAIT_TIMEOUT;
            continue;
        }
        int32_t mask = 0;
        if (fds[0].revents & (POLLIN | POLLHUP | POLLERR)) {
            drain_wake_pipe(wait);
            pthread_mutex_lock(&wait->lock);
            int got = wait->pending;
            if (got) wait->pending = 0;
            pthread_mutex_unlock(&wait->lock);
            if (got) mask |= ST_WAIT_WAKE;
        }
        if (first_index >= 0) {
            short revents = fds[first_index].revents;
            if (revents & POLLNVAL) return ST_WAIT_ERROR;
            if (revents & (POLLIN | POLLHUP | POLLERR)) mask |= ST_WAIT_FIRST;
        }
        if (second_index >= 0) {
            short revents = fds[second_index].revents;
            if (revents & POLLNVAL) return ST_WAIT_ERROR;
            if (revents & (POLLIN | POLLHUP | POLLERR)) mask |= ST_WAIT_SECOND;
        }
        if (mask != 0) return mask;
    }
#endif
}

StHandle st_tcp_listen(uint32_t ipv6, uint16_t port, uint16_t *out_port) {
    ensure_wsa();
    int family = ipv6 ? AF_INET6 : AF_INET;
    Sock sock = socket(family, SOCK_STREAM, IPPROTO_TCP);
    if (sock == SOCK_BAD) { log_fail("socket"); return 0; }
    int one = 1;
#ifdef _WIN32
    if (setsockopt(sock, SOL_SOCKET, SO_EXCLUSIVEADDRUSE, (const char *)&one, sizeof(one)) != 0) {
        log_fail("SO_EXCLUSIVEADDRUSE");
        closesocket(sock);
        return 0;
    }
#else
    if (setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, (const char *)&one, sizeof(one)) != 0) {
        log_fail("SO_REUSEADDR");
        close(sock);
        return 0;
    }
#endif
    if (ipv6) {
        int only = 1;
        if (setsockopt(sock, IPPROTO_IPV6, IPV6_V6ONLY, (const char *)&only, sizeof(only)) != 0) {
            log_fail("IPV6_V6ONLY");
#ifdef _WIN32
            closesocket(sock);
#else
            close(sock);
#endif
            return 0;
        }
    }
    struct sockaddr_storage storage;
    memset(&storage, 0, sizeof(storage));
    socklen_t addrlen;
    const char *loopback_env = getenv("SIDETAB_BIND_LOOPBACK");
    int loopback_only = loopback_env && loopback_env[0] == '1' && loopback_env[1] == 0;
    if (ipv6) {
        struct sockaddr_in6 *sin6 = (struct sockaddr_in6 *)&storage;
        sin6->sin6_family = AF_INET6;
        sin6->sin6_addr = loopback_only ? in6addr_loopback : in6addr_any;
        sin6->sin6_port = htons(port);
        addrlen = (socklen_t)sizeof(*sin6);
    } else {
        struct sockaddr_in *sin = (struct sockaddr_in *)&storage;
        sin->sin_family = AF_INET;
        sin->sin_addr.s_addr = htonl(loopback_only ? INADDR_LOOPBACK : INADDR_ANY);
        sin->sin_port = htons(port);
        addrlen = (socklen_t)sizeof(*sin);
    }
    if (bind(sock, (const struct sockaddr *)&storage, addrlen) != 0) {
        log_fail("bind");
#ifdef _WIN32
        closesocket(sock);
#else
        close(sock);
#endif
        return 0;
    }
    if (listen(sock, 128) != 0) {
        log_fail("listen");
#ifdef _WIN32
        closesocket(sock);
#else
        close(sock);
#endif
        return 0;
    }
    struct sockaddr_storage bound;
    socklen_t boundlen = (socklen_t)sizeof(bound);
    memset(&bound, 0, sizeof(bound));
    if (getsockname(sock, (struct sockaddr *)&bound, &boundlen) != 0 || !out_port) {
        log_fail("getsockname");
#ifdef _WIN32
        closesocket(sock);
#else
        close(sock);
#endif
        return 0;
    }
    if (ipv6) *out_port = ntohs(((struct sockaddr_in6 *)&bound)->sin6_port);
    else *out_port = ntohs(((struct sockaddr_in *)&bound)->sin_port);
    if (!set_nonblocking(sock, 1)) {
        log_fail("nonblocking");
#ifdef _WIN32
        closesocket(sock);
#else
        close(sock);
#endif
        return 0;
    }
    return (StHandle)(uintptr_t)sock;
}

StHandle st_tcp_accept(StHandle listener) {
    Sock lsock = (Sock)(uintptr_t)listener;
    if (lsock == SOCK_BAD) return 0;
    Sock sock;
    for (;;) {
#ifdef _WIN32
        sock = accept(lsock, NULL, NULL);
        if (sock == INVALID_SOCKET) {
            int err = WSAGetLastError();
            if (err == WSAEWOULDBLOCK || err == WSAEINTR || err == WSAECONNRESET) return 0;
            log_fail("accept");
            return 0;
        }
        break;
#else
        sock = accept(lsock, NULL, NULL);
        if (sock < 0) {
            if (errno == EINTR) continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK || errno == ECONNABORTED) return 0;
            log_fail("accept");
            return 0;
        }
        break;
#endif
    }
#ifdef _WIN32
    // A listening socket registered with WSAEventSelect passes its event association to
    // accepted sockets; clear it so the accepted socket can switch back to blocking mode.
    WSAEventSelect(sock, NULL, 0);
#endif
    if (!set_nonblocking(sock, 0)) log_fail("blocking");
    tune_stream(sock);
    return (StHandle)(uintptr_t)sock;
}

size_t st_tcp_peer_host(StHandle handle, uint8_t *out, size_t cap) {
    Sock sock = (Sock)(uintptr_t)handle;
    struct sockaddr_storage peer;
    socklen_t len = (socklen_t)sizeof(peer);
    memset(&peer, 0, sizeof(peer));
    if (getpeername(sock, (struct sockaddr *)&peer, &len) != 0) return 0;
    char text[INET6_ADDRSTRLEN];
    if (peer.ss_family == AF_INET) {
        if (!inet_ntop(AF_INET, &((struct sockaddr_in *)&peer)->sin_addr, text, sizeof(text))) return 0;
    } else if (peer.ss_family == AF_INET6) {
        if (!inet_ntop(AF_INET6, &((struct sockaddr_in6 *)&peer)->sin6_addr, text, sizeof(text))) return 0;
    } else {
        return 0;
    }
    size_t n = strlen(text);
    if (out && cap > 0) {
        size_t take = n < cap ? n : cap;
        memcpy(out, text, take);
    }
    return n;
}

uint16_t st_tcp_peer_port(StHandle handle) {
    Sock sock = (Sock)(uintptr_t)handle;
    struct sockaddr_storage peer;
    socklen_t len = (socklen_t)sizeof(peer);
    memset(&peer, 0, sizeof(peer));
    if (getpeername(sock, (struct sockaddr *)&peer, &len) != 0) return 0;
    if (peer.ss_family == AF_INET) return ntohs(((struct sockaddr_in *)&peer)->sin_port);
    if (peer.ss_family == AF_INET6) return ntohs(((struct sockaddr_in6 *)&peer)->sin6_port);
    return 0;
}

// Waits for readability with a deadline. Returns 1 ready, 0 timeout, -1 error.
static int wait_readable(Sock sock, int64_t timeout_us) {
    if (timeout_us < 0) return 1;
    int ms = timeout_us >= 2147483647LL ? 2147483647 : (int)((timeout_us + 999) / 1000);
#ifdef _WIN32
    WSAPOLLFD pfd;
    pfd.fd = sock;
    pfd.events = POLLRDNORM;
    pfd.revents = 0;
    int rc = WSAPoll(&pfd, 1, ms);
    if (rc > 0) return 1;
    if (rc == 0) return 0;
    int err = WSAGetLastError();
    if (err == WSAEINTR) return 1;
    return -1;
#else
    struct pollfd pfd;
    pfd.fd = sock;
    pfd.events = POLLIN;
    pfd.revents = 0;
    for (;;) {
        int rc = poll(&pfd, 1, ms);
        if (rc > 0) return 1;
        if (rc == 0) return 0;
        if (errno == EINTR) continue;
        return -1;
    }
#endif
}

int64_t st_tcp_recv(StHandle handle, uint8_t *out, size_t cap, int64_t timeout_us) {
    Sock sock = (Sock)(uintptr_t)handle;
    if (cap == 0) return 0;
    int ready = wait_readable(sock, timeout_us);
    if (ready == 0) return -2;
    if (ready < 0) return -1;
    for (;;) {
#ifdef _WIN32
        int want = cap > 0x7fffffff ? 0x7fffffff : (int)cap;
        int n = recv(sock, (char *)out, want, 0);
        if (n > 0) return n;
        if (n == 0) return 0;
        int err = WSAGetLastError();
        if (err == WSAEINTR) continue;
        return -1;
#else
        ssize_t n = recv(sock, out, cap, 0);
        if (n > 0) return (int64_t)n;
        if (n == 0) return 0;
        if (errno == EINTR) continue;
        return -1;
#endif
    }
}

int32_t st_tcp_send(StHandle handle, const uint8_t *data, size_t len) {
    Sock sock = (Sock)(uintptr_t)handle;
    size_t sent = 0;
    while (sent < len) {
#ifdef _WIN32
        size_t left = len - sent;
        int chunk = left > 0x7fffffff ? 0x7fffffff : (int)left;
        int n = send(sock, (const char *)data + sent, chunk, 0);
        if (n <= 0) {
            int err = WSAGetLastError();
            if (n < 0 && err == WSAEINTR) continue;
            return 0;
        }
        sent += (size_t)n;
#else
        int flags = 0;
#ifdef MSG_NOSIGNAL
        flags = MSG_NOSIGNAL;
#endif
        ssize_t n = send(sock, data + sent, len - sent, flags);
        if (n < 0) {
            if (errno == EINTR) continue;
            return 0;
        }
        if (n == 0) return 0;
        sent += (size_t)n;
#endif
    }
    return 1;
}

int32_t st_tcp_stats(StHandle handle, uint64_t *out, size_t cap) {
#ifdef _WIN32
    Sock sock = (Sock)(uintptr_t)handle;
    if (sock == SOCK_BAD || !out || cap < 5) return 0;
    DWORD version = 0, returned = 0;
    TCP_INFO_v0 info;
    if (WSAIoctl(sock, SIO_TCP_INFO, &version, sizeof(version), &info, sizeof(info), &returned, NULL, NULL) != 0) {
        return 0;
    }
    out[0] = info.BytesOut;
    out[1] = info.BytesRetrans;
    out[2] = info.BytesInFlight;
    out[3] = info.RttUs;
    out[4] = info.Cwnd;
    return 1;
#else
    (void)handle;
    (void)out;
    (void)cap;
    return 0;
#endif
}

void st_tcp_shutdown(StHandle handle) {
    Sock sock = (Sock)(uintptr_t)handle;
    if (sock == SOCK_BAD) return;
#ifdef _WIN32
    shutdown(sock, SD_BOTH);
#else
    shutdown(sock, SHUT_RDWR);
#endif
}

void st_tcp_close(StHandle handle) {
    Sock sock = (Sock)(uintptr_t)handle;
    if (sock == SOCK_BAD) return;
#ifdef _WIN32
    closesocket(sock);
#else
    close(sock);
#endif
}
