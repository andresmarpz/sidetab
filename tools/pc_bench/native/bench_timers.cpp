// Timer resolution, queue wait lateness and wake-up latency on this machine.
#include "bench_common.h"

#include <mmsystem.h>

#include <atomic>
#include <thread>

namespace bench {

namespace {

struct LegacyWait {
    CRITICAL_SECTION cs;
    CONDITION_VARIABLE cv;
};

void legacy_init(LegacyWait *wait) {
    InitializeCriticalSection(&wait->cs);
    InitializeConditionVariable(&wait->cv);
}

void legacy_destroy(LegacyWait *wait) { DeleteCriticalSection(&wait->cs); }

double legacy_wait_us(LegacyWait *wait, int64_t timeout_us) {
    EnterCriticalSection(&wait->cs);
    uint64_t start = qpc_now();
    DWORD ms = static_cast<DWORD>((timeout_us + 999) / 1000);
    if (ms == 0) ms = 1;
    SleepConditionVariableCS(&wait->cv, &wait->cs, ms);
    double elapsed = us_since(start);
    LeaveCriticalSection(&wait->cs);
    return elapsed;
}

double queue_wait_us(StHandle queue, int64_t timeout_us) {
    StEvent event;
    std::memset(&event, 0, sizeof(event));
    uint64_t start = qpc_now();
    st_queue_wait(queue, &event, timeout_us);
    return us_since(start);
}

std::string timer_resolution_json() {
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    if (!ntdll) ntdll = LoadLibraryW(L"ntdll.dll");
    if (!ntdll) return "null";
    typedef LONG(WINAPI * QueryTimerResolutionFn)(PULONG, PULONG, PULONG);
    auto fn = reinterpret_cast<QueryTimerResolutionFn>(
        GetProcAddress(ntdll, "NtQueryTimerResolution"));
    if (!fn) return "null";
    ULONG min_100ns = 0, max_100ns = 0, cur_100ns = 0;
    if (fn(&min_100ns, &max_100ns, &cur_100ns) != 0) return "null";
    std::string out = "{\"minimum_ms\":" + json_num(min_100ns / 10000.0, 4) +
                      ",\"maximum_ms\":" + json_num(max_100ns / 10000.0, 4) +
                      ",\"current_ms\":" + json_num(cur_100ns / 10000.0, 4) + "}";
    return out;
}

std::string now_resolution_json() {
    std::vector<double> deltas;
    uint64_t prev = st_now_us();
    for (int i = 0; i < 5000; ++i) {
        uint64_t now = st_now_us();
        if (now > prev) deltas.push_back(static_cast<double>(now - prev));
        prev = now;
    }
    return json_summary(deltas, false);
}

std::vector<double> measure_wait_lateness(int mode, int64_t target_us, int samples, LegacyWait &legacy,
                                          StHandle queue, bool &ok) {
    std::vector<double> late;
    late.reserve(static_cast<size_t>(samples));
    ok = true;
    for (int i = 0; i < samples; ++i) {
        double elapsed = 0.0;
        if (mode == 0 || mode == 1) {
            elapsed = legacy_wait_us(&legacy, target_us);
        } else {
            elapsed = queue_wait_us(queue, target_us);
        }
        late.push_back(elapsed - static_cast<double>(target_us));
    }
    return late;
}

std::string waits_for_target(int64_t target_us, int samples, LegacyWait &legacy, StHandle queue,
                             bool &ok) {
    std::vector<double> old_plain, old_1ms, new_plain, new_1ms;
    old_plain = measure_wait_lateness(0, target_us, samples, legacy, queue, ok);
    if (timeBeginPeriod(1) != TIMERR_NOERROR) ok = false;
    old_1ms = measure_wait_lateness(1, target_us, samples, legacy, queue, ok);
    new_1ms = measure_wait_lateness(3, target_us, samples, legacy, queue, ok);
    timeEndPeriod(1);
    new_plain = measure_wait_lateness(2, target_us, samples, legacy, queue, ok);
    std::string out = "{";
    out += "\"target_us\":" + json_int(target_us);
    out += ",\"old_default\":" + json_summary(old_plain, true);
    out += ",\"old_1ms\":" + json_summary(old_1ms, true);
    out += ",\"queue_default\":" + json_summary(new_plain, true);
    out += ",\"queue_1ms\":" + json_summary(new_1ms, true);
    out += "}";
    return out;
}

std::string measure_wake_condvar(int samples) {
    std::vector<double> wake;
    wake.reserve(static_cast<size_t>(samples));
    LegacyWait legacy;
    legacy_init(&legacy);
    HANDLE ready_event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    if (!ready_event) {
        legacy_destroy(&legacy);
        return json_summary(wake, true);
    }
    for (int i = 0; i < samples; ++i) {
        ResetEvent(ready_event);
        int woken = 0;
        std::atomic<uint64_t> wake_tick{0};
        std::thread waiter([&]() {
            EnterCriticalSection(&legacy.cs);
            SetEvent(ready_event);
            while (!woken) SleepConditionVariableCS(&legacy.cv, &legacy.cs, 1000);
            wake_tick.store(qpc_now(), std::memory_order_release);
            LeaveCriticalSection(&legacy.cs);
        });
        WaitForSingleObject(ready_event, INFINITE);
        EnterCriticalSection(&legacy.cs);
        uint64_t post = qpc_now();
        woken = 1;
        WakeConditionVariable(&legacy.cv);
        LeaveCriticalSection(&legacy.cs);
        waiter.join();
        uint64_t got = wake_tick.load(std::memory_order_acquire);
        if (got >= post)
            wake.push_back(static_cast<double>(got - post) * 1e6 / qpc_freq());
    }
    CloseHandle(ready_event);
    legacy_destroy(&legacy);
    return json_summary(wake, true);
}

std::string measure_wake_queue(StHandle queue, int samples) {
    std::vector<double> wake;
    wake.reserve(static_cast<size_t>(samples));
    for (int i = 0; i < samples; ++i) {
        std::atomic<uint64_t> wake_tick{0};
        std::atomic<int> woke{0};
        HANDLE ready = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        if (!ready) break;
        std::thread waiter([&]() {
            SetEvent(ready);
            StEvent event;
            std::memset(&event, 0, sizeof(event));
            int32_t got = st_queue_wait(queue, &event, 1000000);
            wake_tick.store(qpc_now(), std::memory_order_release);
            woke.store(got == 1 ? 1 : 0);
        });
        WaitForSingleObject(ready, INFINITE);
        CloseHandle(ready);
        Sleep(2);
        uint64_t post = qpc_now();
        StEvent posted;
        std::memset(&posted, 0, sizeof(posted));
        posted.kind = 1000;
        st_queue_post(queue, &posted);
        waiter.join();
        uint64_t got = wake_tick.load(std::memory_order_acquire);
        if (woke.load() && got >= post)
            wake.push_back(static_cast<double>(got - post) * 1e6 / qpc_freq());
    }
    return json_summary(wake, true);
}

std::string measure_wake_listeners(int samples) {
    std::vector<double> wake;
    wake.reserve(static_cast<size_t>(samples));
    for (int i = 0; i < samples; ++i) {
        StHandle wait = st_wait_new();
        if (!wait) break;
        std::atomic<uint64_t> wake_tick{0};
        std::atomic<int> woke{0};
        HANDLE ready = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        if (!ready) {
            st_wait_free(wait);
            break;
        }
        std::thread waiter([&]() {
            SetEvent(ready);
            int32_t bits = st_wait_listeners(wait, 0, 0, 1000000);
            wake_tick.store(qpc_now(), std::memory_order_release);
            woke.store((bits & ST_WAIT_WAKE) != 0 ? 1 : 0);
        });
        WaitForSingleObject(ready, INFINITE);
        CloseHandle(ready);
        Sleep(2);
        uint64_t post = qpc_now();
        st_wait_wake(wait);
        waiter.join();
        uint64_t got = wake_tick.load(std::memory_order_acquire);
        if (woke.load() && got >= post)
            wake.push_back(static_cast<double>(got - post) * 1e6 / qpc_freq());
        st_wait_free(wait);
    }
    return json_summary(wake, true);
}

}  // namespace

std::string run_timers_bench(const Args &args) {
    const int wait_samples = static_cast<int>(std::max(5.0, std::min(100.0, args.number(L"--wait-samples", 20))));
    const int wake_samples = static_cast<int>(std::max(10.0, std::min(200.0, args.number(L"--wake-samples", 80))));
    StHandle queue = st_queue_new();
    if (!queue) return "{\"ok\":false,\"error\":\"st_queue_new failed\"}";
    LegacyWait legacy;
    legacy_init(&legacy);
    bool ok = true;
    std::string result = "{";
    result += "\"timer_resolution\":" + timer_resolution_json();
    result += ",\"now_us_deltas\":" + now_resolution_json();
    result += ",\"waits\":{";
    const int64_t targets[5] = {250, 1000, 4000, 8333, 16667};
    for (int i = 0; i < 5; ++i) {
        if (i) result += ",";
        result += json_string(std::to_string(targets[i]) + "us") + ":";
        result += waits_for_target(targets[i], wait_samples, legacy, queue, ok);
    }
    result += "}";
    result += ",\"wake\":{";
    result += "\"old_condvar\":" + measure_wake_condvar(wake_samples);
    result += ",\"queue_post\":" + measure_wake_queue(queue, wake_samples);
    result += ",\"listeners_wake\":" + measure_wake_listeners(wake_samples);
    result += "}";
    result += ",\"ok\":" + json_bool(ok);
    result += "}";
    legacy_destroy(&legacy);
    st_queue_free(queue);
    return result;
}

}  // namespace bench
