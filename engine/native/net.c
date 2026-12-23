// TCP sockets for the engine's server: thin POSIX/Winsock bindings behind platform.h.
#define _WIN32_WINNT 0x0600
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
typedef SOCKET Sock;
#define SOCK_BAD INVALID_SOCKET
#else
#include <arpa/inet.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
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

#ifdef _WIN32
static Sock g_early_v4 = INVALID_SOCKET;
static Sock g_early_v6 = INVALID_SOCKET;
static uint16_t g_early_port = 0;

static Sock bind_listener_once(int family, uint16_t port, uint16_t *out_port) {
    Sock sock = socket(family, SOCK_STREAM, IPPROTO_TCP);
    if (sock == INVALID_SOCKET) return INVALID_SOCKET;
    int one = 1;
    if (setsockopt(sock, SOL_SOCKET, SO_EXCLUSIVEADDRUSE, (const char *)&one, sizeof(one)) != 0) {
        closesocket(sock);
        return INVALID_SOCKET;
    }
    if (family == AF_INET6) {
        int only = 1;
        if (setsockopt(sock, IPPROTO_IPV6, IPV6_V6ONLY, (const char *)&only, sizeof(only)) != 0) {
            closesocket(sock);
            return INVALID_SOCKET;
        }
    }
    struct sockaddr_storage storage;
    memset(&storage, 0, sizeof(storage));
    socklen_t addrlen;
    if (family == AF_INET6) {
        struct sockaddr_in6 *sin6 = (struct sockaddr_in6 *)&storage;
        sin6->sin6_family = AF_INET6;
        sin6->sin6_addr = in6addr_any;
        sin6->sin6_port = htons(port);
        addrlen = (socklen_t)sizeof(*sin6);
    } else {
        struct sockaddr_in *sin = (struct sockaddr_in *)&storage;
        sin->sin_family = AF_INET;
        sin->sin_addr.s_addr = htonl(INADDR_ANY);
        sin->sin_port = htons(port);
        addrlen = (socklen_t)sizeof(*sin);
    }
    if (bind(sock, (const struct sockaddr *)&storage, addrlen) != 0) {
        closesocket(sock);
        return INVALID_SOCKET;
    }
    if (listen(sock, 128) != 0) {
        closesocket(sock);
        return INVALID_SOCKET;
    }
    struct sockaddr_storage bound;
    socklen_t boundlen = (socklen_t)sizeof(bound);
    memset(&bound, 0, sizeof(bound));
    if (getsockname(sock, (struct sockaddr *)&bound, &boundlen) != 0 || !out_port) {
        closesocket(sock);
        return INVALID_SOCKET;
    }
    if (family == AF_INET6) *out_port = ntohs(((struct sockaddr_in6 *)&bound)->sin6_port);
    else *out_port = ntohs(((struct sockaddr_in *)&bound)->sin_port);
    if (!set_nonblocking(sock, 1)) {
        closesocket(sock);
        return INVALID_SOCKET;
    }
    return sock;
}

static uint16_t early_command_line_port(void) {
    const char *line = GetCommandLineA();
    if (!line) return 0;
    const char *p = line;
    while (*p) {
        while (*p == ' ' || *p == '\t') p++;
        if (!*p) break;
        const char *start = p;
        int quoted = 0;
        while (*p) {
            if (*p == '"') quoted = !quoted;
            else if (!quoted && (*p == ' ' || *p == '\t')) break;
            p++;
        }
        size_t len = (size_t)(p - start);
        if (len == 6 && strncmp(start, "--port", 6) == 0) {
            while (*p == ' ' || *p == '\t') p++;
            if (*p == '"') p++;
            char *end = NULL;
            long value = strtol(p, &end, 10);
            if (end != p && value > 0 && value <= 65535) return (uint16_t)value;
            return 0;
        }
        if (len > 7 && strncmp(start, "--port=", 7) == 0) {
            char *end = NULL;
            long value = strtol(start + 7, &end, 10);
            if (end != start + 7 && value > 0 && value <= 65535) return (uint16_t)value;
            return 0;
        }
    }
    return 0;
}

static int early_bind_init(void) {
    uint16_t port = early_command_line_port();
    if (port == 0) return 0;
    ensure_wsa();
    uint16_t bound6 = 0;
    Sock v6 = bind_listener_once(AF_INET6, port, &bound6);
    if (v6 != INVALID_SOCKET && bound6 == port) {
        uint16_t bound4 = 0;
        Sock v4 = bind_listener_once(AF_INET, port, &bound4);
        if (v4 != INVALID_SOCKET && bound4 == port) {
            g_early_v6 = v6;
            g_early_v4 = v4;
            g_early_port = port;
            return 0;
        }
        if (v4 != INVALID_SOCKET) closesocket(v4);
        closesocket(v6);
        return 0;
    }
    if (v6 != INVALID_SOCKET) closesocket(v6);
    uint16_t bound4 = 0;
    Sock v4 = bind_listener_once(AF_INET, port, &bound4);
    if (v4 != INVALID_SOCKET && bound4 == port) {
        g_early_v4 = v4;
        g_early_port = port;
    } else if (v4 != INVALID_SOCKET) {
        closesocket(v4);
    }
    return 0;
}

#if defined(__clang__)
__attribute__((section(".CRT$XIU"), used))
#else
#pragma section(".CRT$XIU", long, read)
__declspec(allocate(".CRT$XIU"))
#endif
int (*g_early_bind_initializer)(void) = early_bind_init;
#pragma comment(linker, "/INCLUDE:g_early_bind_initializer")
#endif

StHandle st_tcp_listen(uint32_t ipv6, uint16_t port, uint16_t *out_port) {
#ifdef _WIN32
    if (port != 0 && port == g_early_port) {
        Sock early = ipv6 ? g_early_v6 : g_early_v4;
        if (early != INVALID_SOCKET) {
            if (ipv6) g_early_v6 = INVALID_SOCKET;
            else g_early_v4 = INVALID_SOCKET;
            if (out_port) *out_port = port;
            return (StHandle)(uintptr_t)early;
        }
    }
#endif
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
    if (ipv6) {
        struct sockaddr_in6 *sin6 = (struct sockaddr_in6 *)&storage;
        sin6->sin6_family = AF_INET6;
        sin6->sin6_addr = in6addr_any;
        sin6->sin6_port = htons(port);
        addrlen = (socklen_t)sizeof(*sin6);
    } else {
        struct sockaddr_in *sin = (struct sockaddr_in *)&storage;
        sin->sin_family = AF_INET;
        sin->sin_addr.s_addr = htonl(INADDR_ANY);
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
