// Windows implementation of the engine's system services.
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <windows.h>
#include <ws2tcpip.h>
#include <iphlpapi.h>
#include <windns.h>
#include <mmsystem.h>
#include <avrt.h>
#include <winternl.h>
#include <d3dkmthk.h>
#include <wctype.h>

#include <stdio.h>
#include <mutex>

#include "../platform.h"
#include "win.h"
#include "win_internal.h"

struct Advertise;

// ---- GPU scheduling -----------------------------------------------------------------------

static std::once_flag g_gpu_process_once;
static std::once_flag g_gpu_log_once;

static void gpu_scheduling_fail(const char *what, unsigned long code) {
    std::call_once(g_gpu_log_once, [what, code]() {
        win_log("[gpu] %s failed (0x%lx); continuing without GPU priority", what, code);
    });
}

static void apply_process_gpu_scheduling(void) {
    HANDLE token = NULL;
    if (OpenProcessToken(GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, &token)) {
        LUID luid;
        if (LookupPrivilegeValueW(NULL, L"SeIncreaseBasePriorityPrivilege", &luid)) {
            TOKEN_PRIVILEGES privileges;
            memset(&privileges, 0, sizeof(privileges));
            privileges.PrivilegeCount = 1;
            privileges.Privileges[0].Luid = luid;
            privileges.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED;
            AdjustTokenPrivileges(token, FALSE, &privileges, sizeof(privileges), NULL, NULL);
        }
        CloseHandle(token);
    }
    HMODULE gdi32 = GetModuleHandleW(L"gdi32.dll");
    if (!gdi32) gdi32 = LoadLibraryW(L"gdi32.dll");
    if (!gdi32) {
        gpu_scheduling_fail("load gdi32", (unsigned long)GetLastError());
        return;
    }
    typedef NTSTATUS(APIENTRY *SetProcessPriorityFn)(HANDLE, D3DKMT_SCHEDULINGPRIORITYCLASS);
    SetProcessPriorityFn set_priority = reinterpret_cast<SetProcessPriorityFn>(
        GetProcAddress(gdi32, "D3DKMTSetProcessSchedulingPriorityClass"));
    if (!set_priority) {
        gpu_scheduling_fail("D3DKMTSetProcessSchedulingPriorityClass", (unsigned long)GetLastError());
        return;
    }
    // HIGH rather than REALTIME: realtime can freeze NVIDIA encoders, especially with HAGS.
    NTSTATUS status = set_priority(GetCurrentProcess(), D3DKMT_SCHEDULINGPRIORITYCLASS_HIGH);
    if (status < 0) gpu_scheduling_fail("D3DKMTSetProcessSchedulingPriorityClass", (unsigned long)status);
}

void win_apply_gpu_scheduling(ID3D11Device *device) {
    if (!device) return;
    std::call_once(g_gpu_process_once, apply_process_gpu_scheduling);
    IDXGIDevice *dxgi_device = NULL;
    HRESULT hr = device->QueryInterface(__uuidof(IDXGIDevice), reinterpret_cast<void **>(&dxgi_device));
    if (FAILED(hr) || !dxgi_device) {
        gpu_scheduling_fail("QueryInterface(IDXGIDevice)", (unsigned long)hr);
        return;
    }
    hr = dxgi_device->SetGPUThreadPriority(7);
    dxgi_device->Release();
    if (FAILED(hr)) gpu_scheduling_fail("IDXGIDevice::SetGPUThreadPriority", (unsigned long)hr);
}

// ---- CPU scheduling ----------------------------------------------------------------------

static _Thread_local uint32_t thread_role_current = ST_THREAD_ROLE_NORMAL;
static _Thread_local int thread_role_saved_priority = THREAD_PRIORITY_NORMAL;
static _Thread_local int thread_role_priority_saved = 0;
static _Thread_local HANDLE thread_role_task = NULL;

// The MMCSS task that roles join. NULL, the default, means thread priorities only: with a busy CPU,
// MMCSS was not better on the CI runners (docs/research-log.md). "Capture" is its task for this work.
static const wchar_t *g_role_task = NULL;
static std::once_flag g_role_config_once;
static std::once_flag g_role_log_once;

static void role_read_config(void) {
    std::call_once(g_role_config_once, []() {
        wchar_t value[16];
        DWORD length = GetEnvironmentVariableW(L"SIDETAB_THREAD_ROLE", value, 16);
        if (length == 0 || length >= 16) return;
        if (wcscmp(value, L"priority") == 0) g_role_task = NULL;
        else if (wcscmp(value, L"mmcss") == 0) g_role_task = L"Capture";
    });
}

uint32_t win_thread_role_current(void) {
    return thread_role_current;
}

HANDLE win_thread_role_task(void) {
    return thread_role_task;
}

void win_thread_role_set_task(const wchar_t *task) {
    role_read_config();
    g_role_task = task;
}

static void role_join_mmcss(void) {
    role_read_config();
    const wchar_t *name = g_role_task;
    if (!name) {
        std::call_once(g_role_log_once, []() { win_log("[role] using thread priorities"); });
        return;
    }
    DWORD task_index = 0;
    thread_role_task = AvSetMmThreadCharacteristicsW(name, &task_index);
    DWORD error = thread_role_task ? 0 : GetLastError();
    std::call_once(g_role_log_once, [name, error]() {
        if (error) win_log("[role] MMCSS task %ls failed (%lu); using thread priorities", name, (unsigned long)error);
        else win_log("[role] using MMCSS task %ls", name);
    });
}

static void role_leave_mmcss(void) {
    if (thread_role_task) {
        if (!AvRevertMmThreadCharacteristics(thread_role_task)) {
            win_log("[role] AvRevertMmThreadCharacteristics failed (%lu)", (unsigned long)GetLastError());
        }
        thread_role_task = NULL;
    }
    if (thread_role_priority_saved) {
        if (!SetThreadPriority(GetCurrentThread(), thread_role_saved_priority)) {
            win_log("[role] SetThreadPriority restore failed (%lu)", (unsigned long)GetLastError());
        }
        thread_role_priority_saved = 0;
    }
}

void st_thread_role(uint32_t role) {
    if (role > ST_THREAD_ROLE_CAPTURE) {
        win_log("[role] unknown role %u", (unsigned)role);
        return;
    }
    if (role == thread_role_current) return;
    if (role == ST_THREAD_ROLE_NORMAL) {
        role_leave_mmcss();
        thread_role_current = ST_THREAD_ROLE_NORMAL;
        return;
    }
    if (!thread_role_priority_saved && !thread_role_task) {
        int priority = GetThreadPriority(GetCurrentThread());
        if (priority != THREAD_PRIORITY_ERROR_RETURN) {
            thread_role_saved_priority = priority;
            thread_role_priority_saved = 1;
        }
    }
    if (!thread_role_task) role_join_mmcss();
    AVRT_PRIORITY priority = role == ST_THREAD_ROLE_STREAM ? AVRT_PRIORITY_CRITICAL : AVRT_PRIORITY_HIGH;
    if (thread_role_task) {
        if (!AvSetMmThreadPriority(thread_role_task, priority)) {
            win_log("[role] AvSetMmThreadPriority failed (%lu)", (unsigned long)GetLastError());
        }
    } else {
        int fallback = role == ST_THREAD_ROLE_STREAM ? THREAD_PRIORITY_HIGHEST : THREAD_PRIORITY_ABOVE_NORMAL;
        if (!SetThreadPriority(GetCurrentThread(), fallback)) {
            win_log("[role] SetThreadPriority failed (%lu)", (unsigned long)GetLastError());
        }
    }
    thread_role_current = role;
}

// ---- Process main loop ---------------------------------------------------------------------

static SRWLOCK g_main_lock = SRWLOCK_INIT;
static HANDLE g_main_event = NULL;

static HANDLE main_event(void) {
    AcquireSRWLockExclusive(&g_main_lock);
    if (!g_main_event) {
        g_main_event = CreateEventW(NULL, TRUE, FALSE, NULL);
        if (!g_main_event) {
            win_log("[system] CreateEventW for main loop failed (%lu)", (unsigned long)GetLastError());
        }
    }
    HANDLE event = g_main_event;
    ReleaseSRWLockExclusive(&g_main_lock);
    return event;
}

void st_main_run(void) {
    HANDLE event = main_event();
    if (event) WaitForSingleObject(event, INFINITE);
}

void st_main_quit(void) {
    HANDLE event = main_event();
    if (event) SetEvent(event);
}

// ---- Clock ---------------------------------------------------------------------------------

static uint64_t qpc_frequency(void) {
    static const uint64_t frequency = []() -> uint64_t {
        LARGE_INTEGER f;
        if (!QueryPerformanceFrequency(&f) || f.QuadPart <= 0) {
            win_log("[system] QueryPerformanceFrequency failed (%lu)", (unsigned long)GetLastError());
            return 0;
        }
        return (uint64_t)f.QuadPart;
    }();
    return frequency;
}

uint64_t st_now_us(void) {
    uint64_t frequency = qpc_frequency();
    if (frequency == 0) return 0;
    LARGE_INTEGER counter;
    if (!QueryPerformanceCounter(&counter) || counter.QuadPart < 0) {
        win_log("[system] QueryPerformanceCounter failed (%lu)", (unsigned long)GetLastError());
        return 0;
    }
    return win_qpc_to_us((uint64_t)counter.QuadPart);
}

uint64_t win_qpc_to_us(uint64_t ticks) {
    uint64_t frequency = qpc_frequency();
    if (frequency == 0) return 0;
    uint64_t seconds = ticks / frequency;
    uint64_t remainder = ticks % frequency;
    // Whole seconds apart from the rest, so the multiplication cannot overflow.
    return seconds * 1000000u + remainder * 1000000u / frequency;
}

// ---- DPI awareness -------------------------------------------------------------------------

static INIT_ONCE g_dpi_once = INIT_ONCE_STATIC_INIT;

static BOOL CALLBACK dpi_awareness_init(PINIT_ONCE once, PVOID param, PVOID *context) {
    (void)once;
    (void)param;
    (void)context;
    if (!SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)) {
        DWORD err = GetLastError();
        // ERROR_ACCESS_DENIED means the manifest or an earlier call already set it.
        if (err != ERROR_ACCESS_DENIED) {
            win_log("[system] SetProcessDpiAwarenessContext failed (%lu)", (unsigned long)err);
        }
    }
    return TRUE;
}

void win_ensure_dpi_awareness(void) {
    InitOnceExecuteOnce(&g_dpi_once, dpi_awareness_init, NULL, NULL);
}

// ---- Bonjour / DNS-SD ----------------------------------------------------------------------

static void advertise_free(Advertise *service);

typedef struct AdvOp {
    HANDLE event;
    DWORD status;
    volatile LONG refs;
} AdvOp;

static void adv_op_release(AdvOp *op) {
    if (InterlockedDecrement(&op->refs) == 0) {
        if (op->event) CloseHandle(op->event);
        free(op);
    }
}

static VOID WINAPI advertise_complete(DWORD status, PVOID context, PDNS_SERVICE_INSTANCE instance) {
    AdvOp *op = (AdvOp *)context;
    if (instance) DnsServiceFreeInstance(instance);
    if (op) {
        op->status = status;
        if (op->event) SetEvent(op->event);
        // Drop the pending-callback reference after signaling so the waiter never touches freed memory.
        adv_op_release(op);
    }
}

static AdvOp *adv_op_new(void) {
    AdvOp *op = (AdvOp *)calloc(1, sizeof(AdvOp));
    if (!op) return NULL;
    op->event = CreateEventW(NULL, FALSE, FALSE, NULL);
    if (!op->event) {
        win_log("[mdns] CreateEventW failed (%lu)", (unsigned long)GetLastError());
        free(op);
        return NULL;
    }
    op->refs = 2;  // caller + completion callback
    return op;
}

struct Advertise {
    DNS_SERVICE_REGISTER_REQUEST req;
    DNS_SERVICE_INSTANCE inst;
    wchar_t *instance_name;
    wchar_t *host_name;
    wchar_t **keys;
    wchar_t **values;
    wchar_t **strings;
    size_t string_count;
};

static void advertise_free(Advertise *service) {
    if (!service) return;
    for (size_t i = 0; i < service->string_count; i++) free(service->strings[i]);
    free(service->strings);
    free(service->keys);
    free(service->values);
    free(service->instance_name);
    free(service->host_name);
    free(service);
}

static bool is_ascii_space(uint8_t c) {
    return c == ' ' || c == '\t' || c == '\r' || c == '\n';
}

StHandle st_advertise(const uint8_t *name, size_t name_len, const uint8_t *type, size_t type_len, uint16_t port,
                      const uint8_t *txt, size_t txt_len) {
    if (!name || name_len == 0 || !type || type_len == 0) {
        win_log("[mdns] advertise requires a service name and type");
        return 0;
    }
    if (memchr(name, 0, name_len) || memchr(type, 0, type_len) || (txt && txt_len && memchr(txt, 0, txt_len))) {
        win_log("[mdns] advertise rejected embedded NUL in text");
        return 0;
    }

    // Build "<name>.<type>.local" in UTF-8, normalizing the type suffix the API requires.
    size_t trimmed_type = type_len;
    while (trimmed_type > 0 && type[trimmed_type - 1] == '.') trimmed_type--;
    bool has_local = false;
    if (trimmed_type >= 6) {
        const uint8_t *tail = type + trimmed_type - 6;
        has_local = tail[0] == '.' &&
            (tail[1] == 'l' || tail[1] == 'L') && (tail[2] == 'o' || tail[2] == 'O') &&
            (tail[3] == 'c' || tail[3] == 'C') && (tail[4] == 'a' || tail[4] == 'A') &&
            (tail[5] == 'l' || tail[5] == 'L');
    }
    const char *local_suffix = has_local ? "" : ".local";
    size_t instance_len = name_len + 1 + trimmed_type + strlen(local_suffix);
    uint8_t *instance_utf8 = (uint8_t *)malloc(instance_len);
    if (!instance_utf8) {
        win_log("[mdns] out of memory building instance name");
        return 0;
    }
    memcpy(instance_utf8, name, name_len);
    instance_utf8[name_len] = '.';
    memcpy(instance_utf8 + name_len + 1, type, trimmed_type);
    if (local_suffix[0]) memcpy(instance_utf8 + name_len + 1 + trimmed_type, local_suffix, strlen(local_suffix));

    // Host label: ASCII letters, digits and hyphens from the display name, up to 48 characters.
    char host_label[64];
    size_t host_len = 0;
    for (size_t i = 0; i < name_len && host_len < 48; i++) {
        uint8_t c = name[i];
        if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-') {
            host_label[host_len++] = (char)c;
        }
    }
    host_label[host_len] = 0;
    if (host_len == 0) {
        memcpy(host_label, "sidetab-windows", 16);
        host_len = 15;
    }
    size_t host_utf8_len = host_len + 6;  // ".local"
    uint8_t *host_utf8 = (uint8_t *)malloc(host_utf8_len);
    if (!host_utf8) {
        free(instance_utf8);
        win_log("[mdns] out of memory building host name");
        return 0;
    }
    memcpy(host_utf8, host_label, host_len);
    memcpy(host_utf8 + host_len, ".local", 6);

    // Count key=value lines.
    size_t line_count = 0;
    if (txt && txt_len) {
        size_t i = 0;
        while (i < txt_len) {
            size_t end = i;
            while (end < txt_len && txt[end] != '\n') end++;
            size_t len = end - i;
            if (len > 0 && txt[i + len - 1] == '\r') len--;
            size_t start = i;
            while (len > 0 && is_ascii_space(txt[start])) {
                start++;
                len--;
            }
            if (len > 0) line_count++;
            i = end < txt_len ? end + 1 : end;
        }
    }

    Advertise *service = (Advertise *)calloc(1, sizeof(Advertise));
    if (!service) {
        free(instance_utf8);
        free(host_utf8);
        win_log("[mdns] out of memory allocating service");
        return 0;
    }
    DWORD conv_err = 0;
    service->instance_name = win_utf8_to_wide(instance_utf8, instance_len, &conv_err);
    service->host_name = win_utf8_to_wide(host_utf8, host_utf8_len, &conv_err);
    free(instance_utf8);
    free(host_utf8);
    if (!service->instance_name || !service->host_name) {
        win_log("[mdns] instance or host name is not valid UTF-8 (%lu)", (unsigned long)conv_err);
        advertise_free(service);
        return 0;
    }

    if (line_count > 0) {
        service->keys = (wchar_t **)calloc(line_count, sizeof(wchar_t *));
        service->values = (wchar_t **)calloc(line_count, sizeof(wchar_t *));
        service->strings = (wchar_t **)calloc(line_count * 2, sizeof(wchar_t *));
        if (!service->keys || !service->values || !service->strings) {
            win_log("[mdns] out of memory allocating TXT record");
            advertise_free(service);
            return 0;
        }
        size_t prop = 0;
        size_t i = 0;
        while (i < txt_len && prop < line_count) {
            size_t end = i;
            while (end < txt_len && txt[end] != '\n') end++;
            size_t len = end - i;
            size_t start = i;
            if (len > 0 && txt[i + len - 1] == '\r') len--;
            while (len > 0 && is_ascii_space(txt[start])) {
                start++;
                len--;
            }
            if (len > 0) {
                const uint8_t *line = txt + start;
                const uint8_t *eq = (const uint8_t *)memchr(line, '=', len);
                if (!eq || eq == line) {
                    win_log("[mdns] TXT line is not key=value");
                    advertise_free(service);
                    return 0;
                }
                size_t key_len = (size_t)(eq - line);
                const uint8_t *value = eq + 1;
                size_t value_len = len - key_len - 1;
                wchar_t *key = win_utf8_to_wide(line, key_len, &conv_err);
                wchar_t *val = win_utf8_to_wide(value, value_len, &conv_err);
                if (!key || !val) {
                    free(key);
                    free(val);
                    win_log("[mdns] TXT entry is not valid UTF-8 (%lu)", (unsigned long)conv_err);
                    advertise_free(service);
                    return 0;
                }
                service->keys[prop] = key;
                service->values[prop] = val;
                service->strings[service->string_count++] = key;
                service->strings[service->string_count++] = val;
                prop++;
            }
            i = end < txt_len ? end + 1 : end;
        }
        service->inst.dwPropertyCount = (DWORD)line_count;
        service->inst.keys = service->keys;
        service->inst.values = service->values;
    } else {
        // A zero-length TXT record is invalid RFC 1035; one null pair makes Windows send one empty string.
        service->keys = (wchar_t **)calloc(1, sizeof(wchar_t *));
        service->values = (wchar_t **)calloc(1, sizeof(wchar_t *));
        if (!service->keys || !service->values) {
            win_log("[mdns] out of memory allocating empty TXT record");
            advertise_free(service);
            return 0;
        }
        service->inst.dwPropertyCount = 1;
        service->inst.keys = service->keys;
        service->inst.values = service->values;
    }

    service->inst.pszInstanceName = service->instance_name;
    service->inst.pszHostName = service->host_name;
    service->inst.ip4Address = NULL;
    service->inst.ip6Address = NULL;
    service->inst.wPort = port;
    service->inst.wPriority = 0;
    service->inst.wWeight = 0;
    service->inst.dwInterfaceIndex = 0;

    service->req.Version = DNS_QUERY_REQUEST_VERSION1;
    service->req.InterfaceIndex = 0;
    service->req.pServiceInstance = &service->inst;
    service->req.pRegisterCompletionCallback = advertise_complete;
    service->req.pQueryContext = NULL;
    service->req.hCredentials = NULL;
    service->req.unicastEnabled = FALSE;

    AdvOp *op = adv_op_new();
    if (!op) {
        advertise_free(service);
        return 0;
    }
    service->req.pQueryContext = op;
    DWORD status = DnsServiceRegister(&service->req, NULL);
    if (status != DNS_REQUEST_PENDING) {
        win_log("[mdns] DnsServiceRegister failed (%lu)", (unsigned long)status);
        // No completion callback will arrive on an immediate error.
        adv_op_release(op);
        adv_op_release(op);
        advertise_free(service);
        return 0;
    }
    DWORD wait = WaitForSingleObject(op->event, 10000);
    if (wait != WAIT_OBJECT_0) {
        win_log("[mdns] DnsServiceRegister did not complete (%lu)", (unsigned long)wait);
        AdvOp *cancel_op = adv_op_new();
        if (cancel_op) {
            service->req.pQueryContext = cancel_op;
            DWORD cancel_status = DnsServiceDeRegister(&service->req, NULL);
            if (cancel_status == DNS_REQUEST_PENDING) {
                WaitForSingleObject(cancel_op->event, 10000);
                adv_op_release(cancel_op);
            } else {
                adv_op_release(cancel_op);
                adv_op_release(cancel_op);
            }
        }
        adv_op_release(op);
        advertise_free(service);
        return 0;
    }
    status = op->status;
    adv_op_release(op);
    if (status != 0) {
        win_log("[mdns] DnsServiceRegister failed (%lu)", (unsigned long)status);
        advertise_free(service);
        return 0;
    }
    return (StHandle)(uintptr_t)service;
}

void st_advertise_stop(StHandle handle) {
    Advertise *service = (Advertise *)(uintptr_t)handle;
    if (!service) return;
    AdvOp *op = adv_op_new();
    if (op) {
        service->req.pQueryContext = op;
        DWORD status = DnsServiceDeRegister(&service->req, NULL);
        if (status != DNS_REQUEST_PENDING) {
            win_log("[mdns] DnsServiceDeRegister failed (%lu)", (unsigned long)status);
            adv_op_release(op);
            adv_op_release(op);
        } else {
            DWORD wait = WaitForSingleObject(op->event, 10000);
            if (wait != WAIT_OBJECT_0) {
                win_log("[mdns] DnsServiceDeRegister did not complete (%lu)", (unsigned long)wait);
            } else if (op->status != 0) {
                win_log("[mdns] DnsServiceDeRegister failed (%lu)", (unsigned long)op->status);
            }
            adv_op_release(op);
        }
    }
    advertise_free(service);
}

static DWORD WINAPI advertise_stop_thread(LPVOID arg) {
    st_advertise_stop((StHandle)(uintptr_t)arg);
    return 0;
}

void st_advertise_stop_async(StHandle handle) {
    if (!handle) return;
    HANDLE thread = CreateThread(NULL, 0, advertise_stop_thread, (LPVOID)(uintptr_t)handle, 0, NULL);
    if (thread) {
        CloseHandle(thread);
    } else {
        st_advertise_stop(handle);
    }
}

// ---- Network interfaces --------------------------------------------------------------------

static bool is_ipv4_loopback(const struct in_addr *address) {
    uint32_t value = ntohl(address->s_addr);
    return (value >> 24) == 127;
}

static bool is_ipv6_loopback(const struct in6_addr *address) {
    for (int i = 0; i < 15; i++) {
        if (address->s6_addr[i] != 0) return false;
    }
    return address->s6_addr[15] == 1;
}

size_t st_interfaces(uint8_t *out, size_t cap) {
    ULONG size = 0;
    DWORD result = GetAdaptersAddresses(AF_UNSPEC, GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST |
        GAA_FLAG_SKIP_DNS_SERVER, NULL, NULL, &size);
    if (result != ERROR_BUFFER_OVERFLOW) {
        if (result == ERROR_NO_DATA) return 0;
        win_log("[system] GetAdaptersAddresses size query failed (%lu)", (unsigned long)result);
        return 0;
    }
    IP_ADAPTER_ADDRESSES *adapters = NULL;
    for (int attempt = 0; attempt < 4; attempt++) {
        if (size == 0) {
            win_log("[system] GetAdaptersAddresses returned empty size");
            return 0;
        }
        IP_ADAPTER_ADDRESSES *next = (IP_ADAPTER_ADDRESSES *)malloc(size);
        if (!next) {
            free(adapters);
            win_log("[system] out of memory listing network interfaces");
            return 0;
        }
        free(adapters);
        adapters = next;
        result = GetAdaptersAddresses(AF_UNSPEC, GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST |
            GAA_FLAG_SKIP_DNS_SERVER, NULL, adapters, &size);
        if (result != ERROR_BUFFER_OVERFLOW) break;
    }
    if (result != NO_ERROR || !adapters) {
        if (result != ERROR_NO_DATA) win_log("[system] GetAdaptersAddresses failed (%lu)", (unsigned long)result);
        free(adapters);
        return 0;
    }

    WinOut w;
    win_out_init(&w, out, cap);
    for (IP_ADAPTER_ADDRESSES *adapter = adapters; adapter; adapter = adapter->Next) {
        if (adapter->OperStatus != IfOperStatusUp) continue;
        const wchar_t *name = adapter->FriendlyName ? adapter->FriendlyName : adapter->Description;
        if (!name) name = L"";
        size_t name_len = win_wide_len(name, 256);
        for (IP_ADAPTER_UNICAST_ADDRESS *ua = adapter->FirstUnicastAddress; ua; ua = ua->Next) {
            if (!ua->Address.lpSockaddr || ua->Address.iSockaddrLength <= 0) continue;
            const SOCKADDR *sa = ua->Address.lpSockaddr;
            wchar_t text[80];
            bool loopback = false;
            if (sa->sa_family == AF_INET && ua->Address.iSockaddrLength >= (int)sizeof(SOCKADDR_IN)) {
                const SOCKADDR_IN *v4 = (const SOCKADDR_IN *)sa;
                if (!InetNtopW(AF_INET, (LPVOID)&v4->sin_addr, text, 80)) continue;
                loopback = is_ipv4_loopback(&v4->sin_addr);
            } else if (sa->sa_family == AF_INET6 && ua->Address.iSockaddrLength >= (int)sizeof(SOCKADDR_IN6)) {
                const SOCKADDR_IN6 *v6 = (const SOCKADDR_IN6 *)sa;
                if (!InetNtopW(AF_INET6, (LPVOID)&v6->sin6_addr, text, 80)) continue;
                loopback = is_ipv6_loopback(&v6->sin6_addr);
            } else {
                continue;
            }
            win_out_wide(&w, name, name_len);
            win_out_bytes(&w, " ", 1);
            win_out_wide(&w, text, win_wide_len(text, 80));
            win_out_bytes(&w, loopback ? " 1\n" : " 0\n", 3);
        }
    }
    free(adapters);
    return w.len;
}

// ---- Host name, data directory, permissions ------------------------------------------------

static wchar_t *get_env_wide(const wchar_t *name) {
    DWORD needed = GetEnvironmentVariableW(name, NULL, 0);
    if (needed == 0) return NULL;
    wchar_t *buffer = (wchar_t *)malloc((size_t)needed * sizeof(wchar_t));
    if (!buffer) return NULL;
    DWORD written = GetEnvironmentVariableW(name, buffer, needed);
    if (written == 0 || written >= needed) {
        free(buffer);
        return NULL;
    }
    return buffer;
}

static bool wide_is_space(wchar_t c) {
    return c == L' ' || c == L'\t' || c == L'\n' || c == L'\r' || c == 0x3000 || iswspace(c) != 0;
}

static void trim_wide(const wchar_t *src, size_t len, size_t *start, size_t *out_len) {
    size_t begin = 0;
    size_t end = len;
    while (begin < end && wide_is_space(src[begin])) begin++;
    while (end > begin && wide_is_space(src[end - 1])) end--;
    *start = begin;
    *out_len = end - begin;
}

size_t st_host_name(uint8_t *out, size_t cap) {
    wchar_t stack[256];
    wchar_t *name = stack;
    DWORD size = 256;
    bool ok = GetComputerNameExW(ComputerNamePhysicalDnsHostname, stack, &size) != FALSE;
    if (!ok) {
        DWORD err = GetLastError();
        if (err == ERROR_MORE_DATA && size > 0) {
            name = (wchar_t *)malloc((size_t)size * sizeof(wchar_t));
            if (name) {
                DWORD size2 = size;
                ok = GetComputerNameExW(ComputerNamePhysicalDnsHostname, name, &size2) != FALSE;
                if (ok) size = size2;
            }
        }
        if (!ok) {
            win_log("[system] GetComputerNameExW failed (%lu)", (unsigned long)GetLastError());
        }
    }
    if (ok && size > 0) {
        size_t start = 0, len = 0;
        trim_wide(name, size, &start, &len);
        if (len > 0) {
            size_t result = win_wide_to_utf8(name + start, len, out, cap);
            if (name != stack) {
                free(name);
                name = stack;
            }
            if (result > 0) return result;
        }
    }
    if (name != stack) free(name);

    wchar_t *env_name = get_env_wide(L"COMPUTERNAME");
    if (env_name) {
        size_t start = 0, len = 0;
        trim_wide(env_name, win_wide_len(env_name, 256), &start, &len);
        if (len > 0) {
            size_t result = win_wide_to_utf8(env_name + start, len, out, cap);
            free(env_name);
            if (result > 0) return result;
        } else {
            free(env_name);
        }
    }
    static const char fallback[] = "Windows PC";
    return win_copy_out(out, cap, fallback, sizeof(fallback) - 1);
}

static wchar_t *get_temp_path_wide(void) {
    DWORD size = GetTempPathW(0, NULL);
    if (size == 0) return NULL;
    for (int attempt = 0; attempt < 2; attempt++) {
        wchar_t *buffer = (wchar_t *)malloc((size_t)size * sizeof(wchar_t));
        if (!buffer) return NULL;
        DWORD written = GetTempPathW(size, buffer);
        if (written == 0) {
            free(buffer);
            return NULL;
        }
        if (written < size) return buffer;
        free(buffer);
        size = written + 1;
    }
    return NULL;
}

size_t st_data_dir(uint8_t *out, size_t cap) {
    wchar_t *appdata = get_env_wide(L"APPDATA");
    if (appdata) {
        size_t len = win_wide_len(appdata, 4096);
        bool blank = true;
        for (size_t i = 0; i < len; i++) {
            if (!wide_is_space(appdata[i])) {
                blank = false;
                break;
            }
        }
        if (!blank) {
            static const wchar_t suffix[] = L"Sidetab";
            size_t need = len + 1 + sizeof(suffix) / sizeof(suffix[0]);
            wchar_t *path = (wchar_t *)malloc(need * sizeof(wchar_t));
            if (path) {
                memcpy(path, appdata, len * sizeof(wchar_t));
                size_t at = len;
                if (at == 0 || (path[at - 1] != L'\\' && path[at - 1] != L'/')) path[at++] = L'\\';
                memcpy(path + at, suffix, sizeof(suffix));
                size_t result = win_wide_to_utf8(path, at + 7, out, cap);
                free(path);
                free(appdata);
                if (result > 0) return result;
                win_log("[system] could not encode data directory");
                return 0;
            }
            free(appdata);
            win_log("[system] out of memory building data directory");
            return 0;
        }
        free(appdata);
    }
    wchar_t *temp = get_temp_path_wide();
    if (!temp) {
        win_log("[system] GetTempPathW failed (%lu)", (unsigned long)GetLastError());
        return 0;
    }
    size_t len = win_wide_len(temp, 4096);
    static const wchar_t suffix[] = L"Sidetab";
    size_t need = len + 9;
    wchar_t *path = (wchar_t *)malloc(need * sizeof(wchar_t));
    if (!path) {
        free(temp);
        win_log("[system] out of memory building data directory");
        return 0;
    }
    memcpy(path, temp, len * sizeof(wchar_t));
    size_t at = len;
    if (at == 0 || (path[at - 1] != L'\\' && path[at - 1] != L'/')) path[at++] = L'\\';
    memcpy(path + at, suffix, sizeof(suffix));
    size_t result = win_wide_to_utf8(path, at + 7, out, cap);
    free(path);
    free(temp);
    if (result == 0) win_log("[system] could not encode data directory");
    return result;
}

uint32_t st_permissions(uint32_t request) {
    (void)request;
    // Windows has no capture or input permission prompt and no AirDrop.
    return ST_CAN_CAPTURE | ST_CAN_INPUT;
}

// ---- System watcher, streaming timer, logging ----------------------------------------------

static PVOID g_watch_queue = NULL;

static BOOL WINAPI console_ctrl_handler(DWORD ctrl_type) {
    switch (ctrl_type) {
        case CTRL_C_EVENT:
        case CTRL_BREAK_EVENT:
        case CTRL_CLOSE_EVENT:
        case CTRL_LOGOFF_EVENT:
        case CTRL_SHUTDOWN_EVENT: {
            StHandle queue = (StHandle)(uintptr_t)InterlockedCompareExchangePointer(&g_watch_queue, NULL, NULL);
            if (queue) {
                StEvent event;
                memset(&event, 0, sizeof(event));
                event.kind = ST_EVENT_QUIT;
                st_queue_post(queue, &event);
            }
            return TRUE;
        }
        default:
            return FALSE;
    }
}

static std::once_flag g_nvapi_once;

void st_watch_system(StHandle queue) {
    win_ensure_dpi_awareness();
    std::call_once(g_nvapi_once, win_nvapi_drs_apply);
    InterlockedExchangePointer(&g_watch_queue, (PVOID)(uintptr_t)queue);
    if (!SetConsoleCtrlHandler(console_ctrl_handler, TRUE)) {
        win_log("[system] SetConsoleCtrlHandler failed (%lu)", (unsigned long)GetLastError());
    }
}

static volatile LONG g_streaming_refs = 0;

// The request object counts set and clear calls, so overlapping sessions stay balanced.
static HANDLE display_request(void) {
    static HANDLE request = []() -> HANDLE {
        static wchar_t text[] = L"Sidetab is showing this screen on a tablet";
        REASON_CONTEXT reason{};
        reason.Version = POWER_REQUEST_CONTEXT_VERSION;
        reason.Flags = POWER_REQUEST_CONTEXT_SIMPLE_STRING;
        reason.Reason.SimpleReasonString = text;
        HANDLE handle = PowerCreateRequest(&reason);
        if (handle == INVALID_HANDLE_VALUE) {
            win_log("[system] PowerCreateRequest failed (%lu)", (unsigned long)GetLastError());
        }
        return handle;
    }();
    return request;
}

// Windows needs the system request too, or the display request does not stop sleep.
static void set_display_awake(uint32_t awake) {
    HANDLE request = display_request();
    if (request == INVALID_HANDLE_VALUE) return;
    const POWER_REQUEST_TYPE types[] = {PowerRequestDisplayRequired, PowerRequestSystemRequired};
    for (POWER_REQUEST_TYPE type : types) {
        BOOL ok = awake ? PowerSetRequest(request, type) : PowerClearRequest(request, type);
        if (!ok) win_log("[system] power request %d failed (%lu)", (int)type, (unsigned long)GetLastError());
    }
}

static void set_power_throttling(uint32_t streaming) {
    static LONG logged = 0;
    PROCESS_POWER_THROTTLING_STATE state;
    memset(&state, 0, sizeof(state));
    state.Version = PROCESS_POWER_THROTTLING_CURRENT_VERSION;
    if (streaming) {
        state.ControlMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED |
            PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION;
        state.StateMask = 0;
    } else {
        // Return the process to system-managed throttling.
        state.ControlMask = 0;
        state.StateMask = 0;
    }
    if (!SetProcessInformation(GetCurrentProcess(), ProcessPowerThrottling, &state, sizeof(state))) {
        if (InterlockedCompareExchange(&logged, 1, 0) == 0) {
            win_log("[system] SetProcessInformation(ProcessPowerThrottling) failed (%lu)",
                    (unsigned long)GetLastError());
        }
    }
}

void st_streaming(uint32_t active) {
    if (active) {
        LONG previous = InterlockedIncrement(&g_streaming_refs);
        if (previous == 1) {
            // Allow timer resolution and keep the process out of EcoQoS while streaming.
            std::call_once(g_nvapi_once, win_nvapi_drs_apply);
            set_power_throttling(1);
            set_display_awake(1);
            MMRESULT result = timeBeginPeriod(1);
            if (result != TIMERR_NOERROR) {
                win_log("[system] timeBeginPeriod(1) failed (%u)", (unsigned)result);
            }
        }
    } else {
        LONG remaining = InterlockedDecrement(&g_streaming_refs);
        if (remaining == 0) {
            MMRESULT result = timeEndPeriod(1);
            if (result != TIMERR_NOERROR) {
                win_log("[system] timeEndPeriod(1) failed (%u)", (unsigned)result);
            }
            set_power_throttling(0);
            set_display_awake(0);
        } else if (remaining < 0) {
            InterlockedExchange(&g_streaming_refs, 0);
        }
    }
}

static SRWLOCK g_log_lock = SRWLOCK_INIT;

void st_log(const uint8_t *text, size_t len) {
    FILETIME ft;
    GetSystemTimePreciseAsFileTime(&ft);
    uint64_t ticks = ((uint64_t)ft.dwHighDateTime << 32) | (uint64_t)ft.dwLowDateTime;
    uint64_t ms = 0;
    const uint64_t unix_epoch_ticks = 116444736000000000ULL;
    if (ticks > unix_epoch_ticks) ms = (ticks - unix_epoch_ticks) / 10000ULL;
    uint64_t secs = (ms / 1000ULL) % 86400ULL;
    unsigned hours = (unsigned)(secs / 3600ULL);
    unsigned mins = (unsigned)((secs % 3600ULL) / 60ULL);
    unsigned sec = (unsigned)(secs % 60ULL);
    unsigned millis = (unsigned)(ms % 1000ULL);
    char prefix[40];
    int prefix_len = snprintf(prefix, sizeof(prefix), "[%02u:%02u:%02u.%03u] ", hours, mins, sec, millis);
    if (prefix_len < 0) prefix_len = 0;

    AcquireSRWLockExclusive(&g_log_lock);
    HANDLE err = GetStdHandle(STD_ERROR_HANDLE);
    if (err && err != INVALID_HANDLE_VALUE) {
        DWORD written = 0;
        if (prefix_len > 0) WriteFile(err, prefix, (DWORD)prefix_len, &written, NULL);
        size_t offset = 0;
        while (offset < len) {
            size_t chunk = len - offset;
            if (chunk > 0x7fffffff) chunk = 0x7fffffff;
            if (!WriteFile(err, text + offset, (DWORD)chunk, &written, NULL) || written == 0) break;
            offset += written;
        }
        WriteFile(err, "\n", 1, &written, NULL);
    }
    ReleaseSRWLockExclusive(&g_log_lock);
}
