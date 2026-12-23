// Windows system services self-test: roles, scheduling, timers and sockets.
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <windows.h>
#include <mmsystem.h>
#include <ws2tcpip.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <string>
#include <thread>
#include <vector>

#include "../platform.h"
#include "win.h"
#include "win_internal.h"

static bool sys_check(const char *name, bool ok) {
    printf("%s: %s\n", name, ok ? "ok" : "FAIL");
    return ok;
}

static LARGE_INTEGER qpc_now(void) {
    LARGE_INTEGER counter;
    QueryPerformanceCounter(&counter);
    return counter;
}

static double qpc_ns_between(LARGE_INTEGER start, LARGE_INTEGER end) {
    static LARGE_INTEGER frequency = []() {
        LARGE_INTEGER f;
        QueryPerformanceFrequency(&f);
        return f;
    }();
    if (frequency.QuadPart <= 0) return 0.0;
    return static_cast<double>(end.QuadPart - start.QuadPart) * 1e9 / static_cast<double>(frequency.QuadPart);
}

struct TimingStats {
    double p50;
    double p95;
    double max;
};

static TimingStats timing_stats(std::vector<double> values) {
    std::sort(values.begin(), values.end());
    TimingStats out{0.0, 0.0, 0.0};
    if (values.empty()) return out;
    out.p50 = values[values.size() / 2];
    size_t p95_index = (values.size() * 95) / 100;
    if (p95_index >= values.size()) p95_index = values.size() - 1;
    out.p95 = values[p95_index];
    out.max = values.back();
    return out;
}

struct LegacyWait {
    CRITICAL_SECTION cs;
    CONDITION_VARIABLE cv;
};

static void legacy_wait_init(LegacyWait *wait) {
    InitializeCriticalSection(&wait->cs);
    InitializeConditionVariable(&wait->cv);
}

static void legacy_wait_destroy(LegacyWait *wait) {
    DeleteCriticalSection(&wait->cs);
}

static double measure_legacy_wait_us(LegacyWait *wait, int64_t timeout_us) {
    EnterCriticalSection(&wait->cs);
    LARGE_INTEGER start = qpc_now();
    SleepConditionVariableCS(&wait->cv, &wait->cs, static_cast<DWORD>((timeout_us + 999) / 1000));
    LARGE_INTEGER end = qpc_now();
    LeaveCriticalSection(&wait->cs);
    return qpc_ns_between(start, end) / 1000.0;
}

static bool exercise_queue_timing(void) {
    const int64_t targets[] = {250, 1000, 4000, 8300};
    const int target_count = static_cast<int>(sizeof(targets) / sizeof(targets[0]));
    const int samples = 100;
    bool ok = true;
    LegacyWait legacy;
    legacy_wait_init(&legacy);
    StHandle queue = st_queue_new();
    if (!queue) {
        sys_check("queue_timing_queue", false);
        legacy_wait_destroy(&legacy);
        return false;
    }
    struct TargetTiming {
        std::vector<double> old_late;
        std::vector<double> old_1ms_late;
        std::vector<double> new_late;
    };
    std::vector<TargetTiming> results(static_cast<size_t>(target_count));
    for (int t = 0; t < target_count; ++t) {
        results[static_cast<size_t>(t)].old_late.reserve(samples);
    }
    for (int t = 0; t < target_count; ++t) {
        int64_t target_us = targets[t];
        for (int i = 0; i < samples; ++i) {
            results[static_cast<size_t>(t)].old_late.push_back(
                measure_legacy_wait_us(&legacy, target_us) - static_cast<double>(target_us));
        }
    }
    if (timeBeginPeriod(1) != TIMERR_NOERROR) ok = false;
    for (int t = 0; t < target_count; ++t) {
        int64_t target_us = targets[t];
        results[static_cast<size_t>(t)].old_1ms_late.reserve(samples);
        for (int i = 0; i < samples; ++i) {
            results[static_cast<size_t>(t)].old_1ms_late.push_back(
                measure_legacy_wait_us(&legacy, target_us) - static_cast<double>(target_us));
        }
    }
    timeEndPeriod(1);
    for (int t = 0; t < target_count; ++t) {
        int64_t target_us = targets[t];
        results[static_cast<size_t>(t)].new_late.reserve(samples);
        for (int i = 0; i < samples; ++i) {
            StEvent event;
            memset(&event, 0, sizeof(event));
            LARGE_INTEGER start = qpc_now();
            int32_t got = st_queue_wait(queue, &event, target_us);
            LARGE_INTEGER end = qpc_now();
            if (got != 0) ok = false;
            results[static_cast<size_t>(t)].new_late.push_back(
                qpc_ns_between(start, end) / 1000.0 - static_cast<double>(target_us));
        }
    }
    for (int t = 0; t < target_count; ++t) {
        int64_t target_us = targets[t];
        TargetTiming &r = results[static_cast<size_t>(t)];
        TimingStats old_stats = timing_stats(r.old_late);
        TimingStats old_1ms_stats = timing_stats(r.old_1ms_late);
        TimingStats new_stats = timing_stats(r.new_late);
        printf("wait %lldus lateness: old p50 %.1f p95 %.1f max %.1f us; old+1ms p50 %.1f p95 %.1f max %.1f us; new p50 %.1f p95 %.1f max %.1f us\n",
               static_cast<long long>(target_us), old_stats.p50, old_stats.p95, old_stats.max,
               old_1ms_stats.p50, old_1ms_stats.p95, old_1ms_stats.max,
               new_stats.p50, new_stats.p95, new_stats.max);
    }
    ok = sys_check("queue_wait_timeout", ok) && ok;

    const int wake_samples = 20;
    std::vector<double> old_wake;
    std::vector<double> new_wake;
    old_wake.reserve(wake_samples);
    new_wake.reserve(wake_samples);

    HANDLE ready_event = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (!ready_event) ok = false;
    for (int i = 0; i < wake_samples && ready_event; ++i) {
        ResetEvent(ready_event);
        int woken = 0;
        std::atomic<long long> wake_ticks{0};
        std::atomic<int> wake_ok{0};
        std::thread waiter([&]() {
            EnterCriticalSection(&legacy.cs);
            SetEvent(ready_event);
            while (!woken) SleepConditionVariableCS(&legacy.cv, &legacy.cs, 1000);
            LeaveCriticalSection(&legacy.cs);
            LARGE_INTEGER wake = qpc_now();
            wake_ticks.store(wake.QuadPart);
            wake_ok.store(1);
        });
        WaitForSingleObject(ready_event, INFINITE);
        EnterCriticalSection(&legacy.cs);
        LARGE_INTEGER post = qpc_now();
        woken = 1;
        WakeConditionVariable(&legacy.cv);
        LeaveCriticalSection(&legacy.cs);
        waiter.join();
        LARGE_INTEGER wake;
        wake.QuadPart = wake_ticks.load();
        if (wake_ok.load()) old_wake.push_back(qpc_ns_between(post, wake) / 1000.0);
    }
    if (ready_event) CloseHandle(ready_event);

    for (int i = 0; i < wake_samples; ++i) {
        std::atomic<long long> wake_ticks{0};
        std::atomic<int> wake_ok{0};
        HANDLE ready = CreateEventW(NULL, TRUE, FALSE, NULL);
        if (!ready) {
            ok = false;
            break;
        }
        std::thread waiter([&]() {
            SetEvent(ready);
            StEvent event;
            memset(&event, 0, sizeof(event));
            int32_t got = st_queue_wait(queue, &event, 1000000);
            LARGE_INTEGER wake = qpc_now();
            wake_ticks.store(wake.QuadPart);
            wake_ok.store(got == 1 ? 1 : 0);
        });
        WaitForSingleObject(ready, INFINITE);
        CloseHandle(ready);
        Sleep(2);
        LARGE_INTEGER post = qpc_now();
        StEvent posted;
        memset(&posted, 0, sizeof(posted));
        posted.kind = 1000;
        st_queue_post(queue, &posted);
        waiter.join();
        LARGE_INTEGER wake;
        wake.QuadPart = wake_ticks.load();
        if (wake_ok.load()) new_wake.push_back(qpc_ns_between(post, wake) / 1000.0);
        else ok = false;
    }
    TimingStats old_wake_stats = timing_stats(old_wake);
    TimingStats new_wake_stats = timing_stats(new_wake);
    printf("post to wake: old p50 %.1f p95 %.1f max %.1f us; new p50 %.1f p95 %.1f max %.1f us\n",
           old_wake_stats.p50, old_wake_stats.p95, old_wake_stats.max,
           new_wake_stats.p50, new_wake_stats.p95, new_wake_stats.max);
    ok = sys_check("queue_post_wake", ok) && ok;
    st_queue_free(queue);
    legacy_wait_destroy(&legacy);
    return ok;
}

static bool exercise_queue_events(void) {
    StHandle queue = st_queue_new();
    if (!queue) return sys_check("queue_new", false);
    StEvent event;
    memset(&event, 0, sizeof(event));
    bool ok = true;
    st_queue_wake(queue);
    st_queue_wake(queue);
    memset(&event, 0, sizeof(event));
    int32_t got = st_queue_wait(queue, &event, 0);
    ok = (got == 1 && event.kind == ST_EVENT_WAKE) && ok;
    got = st_queue_wait(queue, &event, 0);
    ok = (got == 0) && ok;
    for (uint32_t i = 0; i < 4; ++i) {
        memset(&event, 0, sizeof(event));
        event.kind = 200 + i;
        st_queue_post(queue, &event);
    }
    for (uint32_t i = 0; i < 4; ++i) {
        memset(&event, 0, sizeof(event));
        got = st_queue_wait(queue, &event, 100000);
        ok = (got == 1 && event.kind == 200 + i) && ok;
    }
    const int total = 200;
    std::thread producer([q = queue]() {
        for (int i = 0; i < total; ++i) {
            StEvent item;
            memset(&item, 0, sizeof(item));
            item.kind = 400 + static_cast<uint32_t>(i);
            st_queue_post(q, &item);
            if ((i % 17) == 0) Sleep(1);
        }
    });
    int received = 0;
    while (received < total) {
        memset(&event, 0, sizeof(event));
        got = st_queue_wait(queue, &event, 100000);
        if (got != 1) {
            ok = false;
            break;
        }
        if (event.kind != 400 + static_cast<uint32_t>(received)) ok = false;
        received++;
    }
    producer.join();
    ok = sys_check("queue_events_and_no_lost_wake", ok) && ok;
    st_queue_free(queue);
    return ok;
}

// The priority the scheduler uses now. MMCSS raises it outside what GetThreadPriority reports.
static LONG scheduler_priority(void) {
    struct BasicInfo {
        LONG exit_status;
        void *teb;
        HANDLE ids[2];
        ULONG_PTR affinity;
        LONG priority;
        LONG base_priority;
    };
    typedef LONG(NTAPI * QueryFn)(HANDLE, int, void *, ULONG, ULONG *);
    static QueryFn query = reinterpret_cast<QueryFn>(
        reinterpret_cast<void *>(GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "NtQueryInformationThread")));
    BasicInfo info{};
    if (!query || query(GetCurrentThread(), 0, &info, sizeof(info), nullptr) < 0) return -1;
    return info.priority;
}

// MMCSS lowers its threads for part of each period, so the peak is what counts.
static LONG peak_priority(void) {
    LONG peak = -1;
    for (int i = 0; i < 30; ++i) {
        LONG now = scheduler_priority();
        if (now > peak) peak = now;
        Sleep(1);
    }
    return peak;
}

static bool exercise_role_scheduling(void) {
    bool ok = true;
    std::thread thread([&ok]() {
        SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_BELOW_NORMAL);

        st_thread_role(ST_THREAD_ROLE_STREAM);
        ok = sys_check("thread_role_default_is_priorities",
                       win_thread_role_task() == nullptr &&
                           GetThreadPriority(GetCurrentThread()) == THREAD_PRIORITY_HIGHEST) && ok;
        st_thread_role(ST_THREAD_ROLE_NORMAL);

        win_thread_role_set_task(L"Capture");
        st_thread_role(ST_THREAD_ROLE_STREAM);
        HANDLE stream_task = win_thread_role_task();
        LONG stream = peak_priority();
        st_thread_role(ST_THREAD_ROLE_CAPTURE);
        HANDLE capture_task = win_thread_role_task();
        LONG capture = peak_priority();
        st_thread_role(ST_THREAD_ROLE_NORMAL);
        LONG normal = scheduler_priority();
        printf("mmcss priorities: stream=%ld capture=%ld normal=%ld\n", stream, capture, normal);
        ok = sys_check("thread_role_stream_joins_mmcss", stream_task != nullptr && stream >= 16) && ok;
        ok = sys_check("thread_role_change_keeps_task", capture_task == stream_task && capture >= 16) && ok;
        ok = sys_check("thread_role_normal_leaves_mmcss", win_thread_role_task() == nullptr && normal < 16) && ok;
        ok = sys_check("thread_role_normal_restores_after_mmcss",
                       GetThreadPriority(GetCurrentThread()) == THREAD_PRIORITY_BELOW_NORMAL) && ok;

        const wchar_t *without_task[] = {L"SidetabNoSuchTask", nullptr};
        for (const wchar_t *task : without_task) {
            win_thread_role_set_task(task);
            st_thread_role(ST_THREAD_ROLE_STREAM);
            int stream_level = GetThreadPriority(GetCurrentThread());
            st_thread_role(ST_THREAD_ROLE_CAPTURE);
            int capture_level = GetThreadPriority(GetCurrentThread());
            HANDLE handle = win_thread_role_task();
            st_thread_role(ST_THREAD_ROLE_NORMAL);
            ok = sys_check(task ? "thread_role_fallback_when_mmcss_fails" : "thread_role_priority_only",
                           handle == nullptr && stream_level == THREAD_PRIORITY_HIGHEST &&
                               capture_level == THREAD_PRIORITY_ABOVE_NORMAL &&
                               GetThreadPriority(GetCurrentThread()) == THREAD_PRIORITY_BELOW_NORMAL) && ok;
        }
        win_thread_role_set_task(nullptr);
    });
    thread.join();
    return ok;
}

static bool exercise_power_throttling(void) {
    st_streaming(1);
    PROCESS_POWER_THROTTLING_STATE state;
    memset(&state, 0, sizeof(state));
    state.Version = PROCESS_POWER_THROTTLING_CURRENT_VERSION;
    BOOL got = GetProcessInformation(GetCurrentProcess(), ProcessPowerThrottling, &state, sizeof(state));
    st_streaming(0);
    if (!got) {
        printf("power_throttling: query unavailable (%lu)\n", (unsigned long)GetLastError());
        return true;
    }
    unsigned long throttled = state.StateMask &
        (PROCESS_POWER_THROTTLING_EXECUTION_SPEED | PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION);
    printf("power_throttling streaming: control=0x%lx state=0x%lx\n",
           (unsigned long)state.ControlMask, (unsigned long)state.StateMask);
    return sys_check("power_throttling_streaming_unthrottled", throttled == 0);
}

// `powercfg /requests` lists every power request with its reason. It needs an elevated shell.
static bool read_power_requests(std::string &out) {
    FILE *pipe = _popen("powercfg /requests 2>&1", "r");
    if (!pipe) return false;
    char buffer[512];
    out.clear();
    while (fgets(buffer, sizeof(buffer), pipe)) out += buffer;
    return _pclose(pipe) == 0;
}

static bool exercise_display_awake(void) {
    const char *reason = "Sidetab is showing this screen on a tablet";
    std::string before, during, after;
    if (!read_power_requests(before)) {
        printf("display_awake: powercfg /requests unavailable (not elevated)\n");
        return true;
    }
    st_streaming(1);
    st_streaming(1);
    st_streaming(0);
    bool read_during = read_power_requests(during);
    st_streaming(0);
    bool read_after = read_power_requests(after);
    size_t display = during.find("DISPLAY:");
    size_t entry = during.find(reason);
    bool held = read_during && display != std::string::npos && entry != std::string::npos && entry > display &&
        entry < during.find("SYSTEM:");
    bool ok = sys_check("display_awake_while_a_session_streams", held && before.find(reason) == std::string::npos);
    ok = sys_check("display_awake_released_after_the_last_session",
                   read_after && after.find(reason) == std::string::npos) && ok;
    if (!ok) printf("%s", during.c_str());
    return ok;
}

static bool exercise_gpu_scheduling(void) {
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    D3D_FEATURE_LEVEL level = D3D_FEATURE_LEVEL_11_0;
    HRESULT hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, 0, nullptr, 0,
                                   D3D11_SDK_VERSION, device.GetAddressOf(), &level, context.GetAddressOf());
    if (FAILED(hr) || !device) {
        printf("gpu_scheduling: WARP device unavailable (0x%08lx)\n", (unsigned long)hr);
        return true;
    }
    win_apply_gpu_scheduling(device.Get());
    win_apply_gpu_scheduling(device.Get());
    st_remove_gpu_profile();
    return sys_check("gpu_scheduling_helper_runs", true);
}

struct SocketBurstResult {
    bool ok;
    double ms;
    double blocked_ms;
    size_t bytes;
};

static SocketBurstResult run_socket_burst(bool fixed_sndbuf) {
    const size_t total = 1024 * 1024;
    const size_t chunk = 16 * 1024;
    SocketBurstResult result{false, 0.0, 0.0, 0};
    uint16_t port = 0;
    StHandle listener = st_tcp_listen(0u, 0u, &port);
    if (!listener) return result;
    SOCKET proxy = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (proxy == INVALID_SOCKET) {
        st_tcp_close(listener);
        return result;
    }
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons(port);
    if (connect(proxy, reinterpret_cast<const sockaddr *>(&address), sizeof(address)) != 0) {
        closesocket(proxy);
        st_tcp_close(listener);
        return result;
    }
    StHandle sock = 0;
    for (int i = 0; i < 1000 && sock == 0; ++i) {
        sock = st_tcp_accept(listener);
        if (!sock) Sleep(1);
    }
    st_tcp_close(listener);
    if (!sock) {
        closesocket(proxy);
        return result;
    }
    if (fixed_sndbuf) {
        int sndbuf = 64 * 1024;
        setsockopt(static_cast<SOCKET>(sock), SOL_SOCKET, SO_SNDBUF,
                   reinterpret_cast<const char *>(&sndbuf), sizeof(sndbuf));
    }
    u_long nonblocking = 1;
    ioctlsocket(proxy, FIONBIO, &nonblocking);

    std::atomic<size_t> received{0};
    std::atomic<int> sender_ok{0};
    std::atomic<long long> sender_ns{0};
    std::atomic<long long> blocked_ns{0};
    std::atomic<int> proxy_ok{0};

    std::thread proxy_thread([&]() {
        size_t got = 0;
        bool good = true;
        ULONGLONG deadline = GetTickCount64() + 5000;
        while (got < total && GetTickCount64() < deadline) {
            Sleep(10);
            char buffer[8192];
            for (;;) {
                int n = recv(proxy, buffer, sizeof(buffer), 0);
                if (n > 0) {
                    got += static_cast<size_t>(n);
                    if (got >= total) break;
                } else if (n == 0) {
                    break;
                } else {
                    int err = WSAGetLastError();
                    if (err == WSAEWOULDBLOCK) break;
                    good = false;
                    break;
                }
            }
            if (!good) break;
        }
        received.store(got);
        proxy_ok.store(good ? 1 : 0);
    });

    std::vector<uint8_t> payload(chunk, 0x5a);
    std::thread sender_thread([&]() {
        size_t sent = 0;
        long long blocked = 0;
        bool good = true;
        LARGE_INTEGER started = qpc_now();
        while (sent < total) {
            size_t take = total - sent < chunk ? total - sent : chunk;
            LARGE_INTEGER before = qpc_now();
            int32_t ok = st_tcp_send(sock, payload.data(), take);
            LARGE_INTEGER after = qpc_now();
            if (ok != 1) {
                good = false;
                break;
            }
            double call_ns = qpc_ns_between(before, after);
            if (call_ns > 200000.0) blocked += static_cast<long long>(call_ns);
            sent += take;
        }
        LARGE_INTEGER ended = qpc_now();
        sender_ns.store(static_cast<long long>(qpc_ns_between(started, ended)));
        blocked_ns.store(blocked);
        sender_ok.store(good ? 1 : 0);
    });
    sender_thread.join();
    proxy_thread.join();
    result.ok = sender_ok.load() && proxy_ok.load() && received.load() == total;
    result.ms = static_cast<double>(sender_ns.load()) / 1e6;
    result.blocked_ms = static_cast<double>(blocked_ns.load()) / 1e6;
    result.bytes = received.load();
    st_tcp_close(sock);
    closesocket(proxy);
    return result;
}

static bool exercise_sockets(void) {
    SocketBurstResult fixed = run_socket_burst(true);
    SocketBurstResult automatic = run_socket_burst(false);
    printf("socket burst 1 MiB, proxy holds data back: fixed64k ok=%d %.1f ms blocked %.1f ms (%.2f MB/s); auto ok=%d %.1f ms blocked %.1f ms (%.2f MB/s)\n",
           fixed.ok ? 1 : 0, fixed.ms, fixed.blocked_ms,
           fixed.ms > 0.0 ? 1.0 / (fixed.ms / 1000.0) : 0.0,
           automatic.ok ? 1 : 0, automatic.ms, automatic.blocked_ms,
           automatic.ms > 0.0 ? 1.0 / (automatic.ms / 1000.0) : 0.0);
    bool ok = fixed.ok && automatic.ok;
    ok = sys_check("socket_burst_integrity", ok) && ok;
    ok = sys_check("socket_burst_backpressure_visible", automatic.blocked_ms > 0.0) && ok;
    return ok;
}

// A peer that does not read, so the send queue fills. Loopback does not lose packets.
static bool exercise_tcp_stats(void) {
    uint16_t port = 0;
    StHandle listener = st_tcp_listen(0u, 0u, &port);
    SOCKET peer = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons(port);
    // A small receive window: without it loopback moves the unread data to the peer's buffer.
    int window = 8 * 1024;
    setsockopt(peer, SOL_SOCKET, SO_RCVBUF, reinterpret_cast<const char *>(&window), sizeof(window));
    bool connected = listener && peer != INVALID_SOCKET &&
        connect(peer, reinterpret_cast<const sockaddr *>(&address), sizeof(address)) == 0;
    StHandle sock = 0;
    for (int i = 0; connected && i < 1000 && sock == 0; ++i) {
        sock = st_tcp_accept(listener);
        if (!sock) Sleep(1);
    }
    if (listener) st_tcp_close(listener);
    if (!sock) {
        if (peer != INVALID_SOCKET) closesocket(peer);
        return sys_check("tcp_stats_connect", false);
    }

    const size_t total = 8 * 1024 * 1024;
    const size_t chunk = 64 * 1024;
    std::vector<uint8_t> payload(chunk, 0x5a);
    std::atomic<uint64_t> written{0};
    std::thread sender([&]() {
        while (written.load() < total && st_tcp_send(sock, payload.data(), chunk) == 1) written += chunk;
    });
    Sleep(500);
    uint64_t blocked[5] = {};
    uint64_t blocked_written = written.load();
    bool got_blocked = st_tcp_stats(sock, blocked, 5) == 1;

    std::vector<char> buffer(chunk);
    for (size_t got = 0; got < total;) {
        int n = recv(peer, buffer.data(), static_cast<int>(buffer.size()), 0);
        if (n <= 0) break;
        got += static_cast<size_t>(n);
    }
    sender.join();
    uint64_t drained[5] = {};
    bool got_drained = st_tcp_stats(sock, drained, 5) == 1;

    uint64_t start = st_now_us();
    uint64_t scratch[5];
    for (int i = 0; i < 1000; ++i) st_tcp_stats(sock, scratch, 5);
    double call_us = static_cast<double>(st_now_us() - start) / 1000.0;

    long long unsent = static_cast<long long>(blocked_written) -
        static_cast<long long>(blocked[0] - blocked[1]);
    printf("tcp_stats peer not reading: written=%llu bytes_out=%llu unsent=%lld inflight=%llu; "
           "after drain: bytes_out=%llu retrans=%llu; %.2f us per call\n",
           (unsigned long long)blocked_written, (unsigned long long)blocked[0], unsent,
           (unsigned long long)blocked[2], (unsigned long long)drained[0], (unsigned long long)drained[1], call_us);
    bool ok = sys_check("tcp_stats_available", got_blocked && got_drained);
    ok = sys_check("tcp_stats_counts_unsent_data", unsent > 0 && unsent < static_cast<long long>(total)) && ok;
    ok = sys_check("tcp_stats_bytes_out_matches_sent", drained[0] - drained[1] == total) && ok;
    closesocket(peer);
    st_tcp_close(sock);
    return ok;
}

static bool exercise_wait(void) {
    bool ok = true;
    StHandle wait = st_wait_new();
    if (!wait) return sys_check("wait_new", false);
    StHandle shared = st_wait_share(wait);
    ok = sys_check("wait_share", shared != 0) && ok;

    st_wait_wake(wait);
    LARGE_INTEGER start = qpc_now();
    int32_t bits = st_wait_listeners(wait, 0, 0, 2000000);
    double early_us = qpc_ns_between(start, qpc_now()) / 1000.0;
    ok = sys_check("wait_sticky_wake_before_wait", bits == ST_WAIT_WAKE && early_us < 500000.0) && ok;

    start = qpc_now();
    bits = st_wait_listeners(wait, 0, 0, 20000);
    double timeout_us = qpc_ns_between(start, qpc_now()) / 1000.0;
    ok = sys_check("wait_consumes_wake_and_times_out",
                   bits == ST_WAIT_TIMEOUT && timeout_us >= 10000.0) && ok;

    st_wait_free(wait);
    st_wait_wake(shared);
    bits = st_wait_listeners(shared, 0, 0, 500000);
    ok = sys_check("wait_shared_survives_first_free", bits == ST_WAIT_WAKE) && ok;
    st_wait_free(shared);

    wait = st_wait_new();
    uint16_t port = 0;
    StHandle listener = st_tcp_listen(0, 0, &port);
    if (!wait || !listener) {
        ok = sys_check("wait_listener_setup", false) && ok;
    } else {
        SOCKET client = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        sockaddr_in address{};
        address.sin_family = AF_INET;
        address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        address.sin_port = htons(port);
        bool connected = client != INVALID_SOCKET &&
                         connect(client, reinterpret_cast<const sockaddr *>(&address), sizeof(address)) == 0;
        bits = connected ? st_wait_listeners(wait, listener, 0, 2000000) : ST_WAIT_ERROR;
        StHandle accepted = connected && (bits & ST_WAIT_FIRST) ? st_tcp_accept(listener) : 0;
        ok = sys_check("wait_listener_readable", connected && (bits & ST_WAIT_FIRST) != 0 && accepted != 0) && ok;
        if (accepted) st_tcp_close(accepted);
        if (client != INVALID_SOCKET) closesocket(client);
        st_tcp_close(listener);
    }
    if (wait) st_wait_free(wait);
    return ok;
}

bool exercise_system(void) {
    bool ok = true;
    ok = exercise_role_scheduling() && ok;
    ok = exercise_power_throttling() && ok;
    ok = exercise_display_awake() && ok;
    ok = exercise_gpu_scheduling() && ok;
    ok = exercise_queue_events() && ok;
    ok = exercise_queue_timing() && ok;
    ok = exercise_sockets() && ok;
    ok = exercise_tcp_stats() && ok;
    ok = exercise_wait() && ok;
    return ok;
}
