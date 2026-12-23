// Windows system services self-test: roles, scheduling, timers and sockets.
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <windows.h>
#include <ws2tcpip.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <thread>
#include <vector>

#include "../platform.h"

static bool sys_check(const char *name, bool ok) {
    printf("%s: %s\n", name, ok ? "ok" : "FAIL");
    return ok;
}

static bool exercise_thread_roles(void) {
    int original = GetThreadPriority(GetCurrentThread());
    st_thread_role(ST_THREAD_ROLE_STREAM);
    int stream_priority = GetThreadPriority(GetCurrentThread());
    st_thread_role(ST_THREAD_ROLE_CAPTURE);
    int capture_priority = GetThreadPriority(GetCurrentThread());
    st_thread_role(ST_THREAD_ROLE_NORMAL);
    int restored = GetThreadPriority(GetCurrentThread());
    bool ok = true;
    ok = sys_check("thread_role_stream_not_realtime", stream_priority != THREAD_PRIORITY_TIME_CRITICAL) && ok;
    ok = sys_check("thread_role_capture_not_realtime", capture_priority != THREAD_PRIORITY_TIME_CRITICAL) && ok;
    ok = sys_check("thread_role_restores_priority", restored == original) && ok;
    return ok;
}

bool exercise_system(void) {
    bool ok = true;
    ok = exercise_thread_roles() && ok;
    return ok;
}
