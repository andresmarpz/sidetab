// Machine summary for the Windows benchmark: OS, CPU, memory, GPUs, displays, power.
#include "bench_common.h"

#include <dxgi1_2.h>

#include <map>

namespace bench {

namespace {

bool reg_string(HKEY root, const wchar_t *subkey, const wchar_t *name, std::wstring &out) {
    HKEY key = nullptr;
    if (RegOpenKeyExW(root, subkey, 0, KEY_READ | KEY_WOW64_64KEY, &key) != ERROR_SUCCESS) return false;
    DWORD type = 0;
    DWORD bytes = 0;
    LONG rc = RegQueryValueExW(key, name, nullptr, &type, nullptr, &bytes);
    if (rc != ERROR_SUCCESS || (type != REG_SZ && type != REG_EXPAND_SZ) || bytes == 0 ||
        bytes > 16384) {
        RegCloseKey(key);
        return false;
    }
    std::vector<wchar_t> buf(bytes / sizeof(wchar_t) + 1, L'\0');
    rc = RegQueryValueExW(key, name, nullptr, &type, reinterpret_cast<BYTE *>(buf.data()), &bytes);
    RegCloseKey(key);
    if (rc != ERROR_SUCCESS) return false;
    size_t len = wcsnlen(buf.data(), buf.size());
    out.assign(buf.data(), len);
    return true;
}

bool reg_dword(HKEY root, const wchar_t *subkey, const wchar_t *name, DWORD &out) {
    HKEY key = nullptr;
    if (RegOpenKeyExW(root, subkey, 0, KEY_READ | KEY_WOW64_64KEY, &key) != ERROR_SUCCESS) return false;
    DWORD type = 0;
    DWORD bytes = sizeof(DWORD);
    LONG rc = RegQueryValueExW(key, name, nullptr, &type, reinterpret_cast<BYTE *>(&out), &bytes);
    RegCloseKey(key);
    return rc == ERROR_SUCCESS && type == REG_DWORD && bytes == sizeof(DWORD);
}

std::string wide_trim_utf8(const std::wstring &text) {
    size_t start = 0, end = text.size();
    while (start < end && (text[start] == L' ' || text[start] == L'\t' || text[start] == L'\r' ||
                           text[start] == L'\n')) start++;
    while (end > start && (text[end - 1] == L' ' || text[end - 1] == L'\t' ||
                           text[end - 1] == L'\r' || text[end - 1] == L'\n')) end--;
    return wide_to_utf8(text.c_str() + start, end - start);
}

struct OsInfo {
    std::wstring product_name;
    std::wstring display_version;
    std::wstring build_label;
    DWORD major = 0, minor = 0, build = 0, ubr = 0;
    std::string arch = "x64";
};

OsInfo collect_os() {
    OsInfo info;
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    if (!ntdll) ntdll = LoadLibraryW(L"ntdll.dll");
    if (ntdll) {
        typedef LONG(WINAPI * RtlGetVersionFn)(PRTL_OSVERSIONINFOW);
        auto fn = reinterpret_cast<RtlGetVersionFn>(GetProcAddress(ntdll, "RtlGetVersion"));
        RTL_OSVERSIONINFOW v{};
        v.dwOSVersionInfoSize = sizeof(v);
        if (fn && fn(&v) == 0) {
            info.major = v.dwMajorVersion;
            info.minor = v.dwMinorVersion;
            info.build = v.dwBuildNumber;
        }
    }
    const wchar_t *cv = L"SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion";
    DWORD ubr = 0;
    if (reg_dword(HKEY_LOCAL_MACHINE, cv, L"UBR", ubr)) info.ubr = ubr;
    reg_string(HKEY_LOCAL_MACHINE, cv, L"ProductName", info.product_name);
    reg_string(HKEY_LOCAL_MACHINE, cv, L"DisplayVersion", info.display_version);
    reg_string(HKEY_LOCAL_MACHINE, cv, L"CurrentBuildNumber", info.build_label);
    SYSTEM_INFO si{};
    GetNativeSystemInfo(&si);
    if (si.wProcessorArchitecture == PROCESSOR_ARCHITECTURE_AMD64) info.arch = "x64";
    else if (si.wProcessorArchitecture == PROCESSOR_ARCHITECTURE_ARM64) info.arch = "arm64";
    else if (si.wProcessorArchitecture == PROCESSOR_ARCHITECTURE_INTEL) info.arch = "x86";
    return info;
}

std::string windows_label(const OsInfo &os) {
    std::string product = wide_trim_utf8(os.product_name);
    if (os.build >= 22000 && product.rfind("Windows 10", 0) == 0) {
        product = "Windows 11" + product.substr(10);
    }
    std::string version = wide_trim_utf8(os.display_version);
    std::string build = wide_trim_utf8(os.build_label);
    if (os.build != 0 && build.empty()) build = std::to_string(os.build);
    std::string out = product.empty() ? "Windows" : product;
    if (!version.empty()) out += " " + version;
    if (!build.empty()) {
        out += " (build " + build;
        if (os.ubr != 0) out += "." + std::to_string(os.ubr);
        out += ")";
    }
    return out;
}

struct DriverEntry {
    std::string desc;
    std::string version;
    std::string date;
    std::string hwid;
};

std::vector<DriverEntry> display_drivers() {
    std::vector<DriverEntry> out;
    const wchar_t *cls = L"SYSTEM\\CurrentControlSet\\Control\\Class\\{4d36e968-e325-11ce-bfc1-08002be10318}";
    HKEY root = nullptr;
    if (RegOpenKeyExW(HKEY_LOCAL_MACHINE, cls, 0, KEY_READ | KEY_WOW64_64KEY, &root) != ERROR_SUCCESS)
        return out;
    for (DWORD index = 0;; index++) {
        wchar_t name[256];
        DWORD name_len = 256;
        LONG rc = RegEnumKeyExW(root, index, name, &name_len, nullptr, nullptr, nullptr, nullptr);
        if (rc != ERROR_SUCCESS) break;
        std::wstring sub = std::wstring(cls) + L"\\" + name;
        DriverEntry e;
        std::wstring value;
        if (reg_string(HKEY_LOCAL_MACHINE, sub.c_str(), L"DriverDesc", value))
            e.desc = wide_trim_utf8(value);
        if (reg_string(HKEY_LOCAL_MACHINE, sub.c_str(), L"DriverVersion", value))
            e.version = wide_trim_utf8(value);
        if (reg_string(HKEY_LOCAL_MACHINE, sub.c_str(), L"DriverDate", value))
            e.date = wide_trim_utf8(value);
        if (reg_string(HKEY_LOCAL_MACHINE, sub.c_str(), L"MatchingDeviceId", value))
            e.hwid = wide_trim_utf8(value);
        if (!e.desc.empty() || !e.version.empty()) out.push_back(std::move(e));
    }
    RegCloseKey(root);
    return out;
}

std::string lower_ascii(std::string s) {
    for (char &c : s) {
        if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
    }
    return s;
}

const DriverEntry *find_driver(const std::vector<DriverEntry> &drivers, const std::string &gpu_desc) {
    std::string target = lower_ascii(gpu_desc);
    for (const auto &d : drivers) {
        if (lower_ascii(d.desc) == target) return &d;
    }
    for (const auto &d : drivers) {
        if (!d.desc.empty() && target.find(lower_ascii(d.desc)) != std::string::npos) return &d;
    }
    return nullptr;
}

std::string gpu_list_json(const std::vector<DriverEntry> &drivers) {
    std::string out = "[";
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1),
                                    reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) return out + "]";
    bool first = true;
    for (UINT index = 0;; ++index) {
        ComPtr<IDXGIAdapter1> adapter;
        if (FAILED(factory->EnumAdapters1(index, adapter.GetAddressOf())) || !adapter) break;
        DXGI_ADAPTER_DESC1 desc{};
        if (FAILED(adapter->GetDesc1(&desc))) continue;
        size_t len = wcsnlen(desc.Description, 128);
        std::string name = wide_to_utf8(desc.Description, len);
        bool software = (desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) != 0;
        UINT outputs = 0;
        for (UINT oi = 0;; ++oi) {
            ComPtr<IDXGIOutput> output;
            if (FAILED(adapter->EnumOutputs(oi, output.GetAddressOf())) || !output) break;
            outputs++;
        }
        const DriverEntry *driver = find_driver(drivers, name);
        if (!first) out += ",";
        first = false;
        out += "{";
        out += "\"name\":" + json_string(name);
        out += ",\"vendor_id\":\"0x" + [&]() {
            char b[16];
            std::snprintf(b, sizeof(b), "%04X", static_cast<unsigned>(desc.VendorId));
            return std::string(b);
        }() + "\"";
        out += ",\"device_id\":\"0x" + [&]() {
            char b[16];
            std::snprintf(b, sizeof(b), "%04X", static_cast<unsigned>(desc.DeviceId));
            return std::string(b);
        }() + "\"";
        out += ",\"dedicated_vram_mb\":" + json_num(static_cast<double>(desc.DedicatedVideoMemory) /
                                                   (1024.0 * 1024.0), 0);
        out += ",\"shared_memory_mb\":" + json_num(static_cast<double>(desc.SharedSystemMemory) /
                                                  (1024.0 * 1024.0), 0);
        out += ",\"software\":" + json_bool(software);
        out += ",\"outputs\":" + json_int(outputs);
        if (driver) {
            out += ",\"driver_version\":" + json_string(driver->version);
            out += ",\"driver_date\":" + json_string(driver->date);
        }
        out += "}";
    }
    out += "]";
    return out;
}

struct DisplayEntry {
    std::string device;
    bool primary = false;
    int x = 0, y = 0, width = 0, height = 0;
    int work_width = 0, work_height = 0;
    int refresh_hz = 0, bits = 0, orientation = 0;
    double scale = 1.0;
};

BOOL CALLBACK monitor_proc(HMONITOR monitor, HDC, LPRECT, LPARAM data) {
    auto *list = reinterpret_cast<std::vector<DisplayEntry> *>(data);
    MONITORINFOEXW info{};
    info.cbSize = sizeof(info);
    if (!GetMonitorInfoW(monitor, &info)) return TRUE;
    DisplayEntry e;
    e.device = wide_to_utf8(info.szDevice, wcsnlen(info.szDevice, CCHDEVICENAME));
    e.primary = (info.dwFlags & MONITORINFOF_PRIMARY) != 0;
    e.x = info.rcMonitor.left;
    e.y = info.rcMonitor.top;
    e.width = info.rcMonitor.right - info.rcMonitor.left;
    e.height = info.rcMonitor.bottom - info.rcMonitor.top;
    e.work_width = info.rcWork.right - info.rcWork.left;
    e.work_height = info.rcWork.bottom - info.rcWork.top;
    DEVMODEW mode{};
    mode.dmSize = sizeof(mode);
    if (EnumDisplaySettingsExW(info.szDevice, ENUM_CURRENT_SETTINGS, &mode, 0)) {
        e.refresh_hz = static_cast<int>(mode.dmDisplayFrequency);
        e.bits = static_cast<int>(mode.dmBitsPerPel);
        e.orientation = static_cast<int>(mode.dmDisplayOrientation);
        if (e.width == 0 || e.height == 0) {
            e.width = static_cast<int>(mode.dmPelsWidth);
            e.height = static_cast<int>(mode.dmPelsHeight);
        }
    }
    HMODULE shcore = GetModuleHandleW(L"shcore.dll");
    if (!shcore) shcore = LoadLibraryW(L"shcore.dll");
    if (shcore) {
        typedef HRESULT(WINAPI * GetDpiForMonitorFn)(HMONITOR, int, UINT *, UINT *);
        auto fn = reinterpret_cast<GetDpiForMonitorFn>(GetProcAddress(shcore, "GetDpiForMonitor"));
        UINT dx = 0, dy = 0;
        if (fn && SUCCEEDED(fn(monitor, 0, &dx, &dy)) && dx > 0) e.scale = dx / 96.0;
    }
    list->push_back(e);
    return TRUE;
}

std::string displays_json() {
    std::vector<DisplayEntry> list;
    EnumDisplayMonitors(nullptr, nullptr, monitor_proc, reinterpret_cast<LPARAM>(&list));
    std::string out = "[";
    for (size_t i = 0; i < list.size(); ++i) {
        const DisplayEntry &e = list[i];
        if (i) out += ",";
        out += "{";
        out += "\"device\":" + json_string(e.device);
        out += ",\"primary\":" + json_bool(e.primary);
        out += ",\"x\":" + json_int(e.x) + ",\"y\":" + json_int(e.y);
        out += ",\"pixel_width\":" + json_int(e.width) + ",\"pixel_height\":" + json_int(e.height);
        out += ",\"work_width\":" + json_int(e.work_width) + ",\"work_height\":" + json_int(e.work_height);
        out += ",\"refresh_hz\":" + json_int(e.refresh_hz);
        out += ",\"bits_per_pel\":" + json_int(e.bits);
        out += ",\"orientation\":" + json_int(e.orientation);
        out += ",\"scale\":" + json_num(e.scale, 3);
        out += "}";
    }
    out += "]";
    return out;
}

std::string power_json() {
    SYSTEM_POWER_STATUS status{};
    bool have_status = GetSystemPowerStatus(&status) != FALSE;
    std::string scheme_name;
    std::string scheme_guid;
    HMODULE powrprof = GetModuleHandleW(L"powrprof.dll");
    if (!powrprof) powrprof = LoadLibraryW(L"powrprof.dll");
    if (powrprof) {
        typedef DWORD(WINAPI * PowerGetActiveSchemeFn)(HKEY, GUID **);
        typedef DWORD(WINAPI * PowerReadFriendlyNameFn)(HKEY, const GUID *, const GUID *, const GUID *,
                                                       UCHAR *, DWORD *);
        auto get_scheme = reinterpret_cast<PowerGetActiveSchemeFn>(
            GetProcAddress(powrprof, "PowerGetActiveScheme"));
        auto read_name = reinterpret_cast<PowerReadFriendlyNameFn>(
            GetProcAddress(powrprof, "PowerReadFriendlyName"));
        if (get_scheme) {
            GUID *guid = nullptr;
            if (get_scheme(nullptr, &guid) == ERROR_SUCCESS && guid) {
                char buf[64];
                std::snprintf(buf, sizeof(buf),
                              "%08lx-%04x-%04x-%02x%02x-%02x%02x%02x%02x%02x%02x",
                              static_cast<unsigned long>(guid->Data1), guid->Data2, guid->Data3,
                              guid->Data4[0], guid->Data4[1], guid->Data4[2], guid->Data4[3],
                              guid->Data4[4], guid->Data4[5], guid->Data4[6], guid->Data4[7]);
                scheme_guid = buf;
                if (read_name) {
                    DWORD bytes = 0;
                    if (read_name(nullptr, guid, nullptr, nullptr, nullptr, &bytes) == ERROR_SUCCESS &&
                        bytes > 0 && bytes < 4096) {
                        std::vector<UCHAR> name(bytes);
                        if (read_name(nullptr, guid, nullptr, nullptr, name.data(), &bytes) ==
                            ERROR_SUCCESS) {
                            std::wstring wname(reinterpret_cast<wchar_t *>(name.data()), bytes / 2);
                            if (!wname.empty() && wname.back() == L'\0') wname.pop_back();
                            scheme_name = wide_trim_utf8(wname);
                        }
                    }
                }
                LocalFree(guid);
            }
        }
    }
    std::string out = "{";
    out += "\"ac_online\":" + json_bool(have_status && status.ACLineStatus == 1);
    if (have_status && status.BatteryFlag != 128 && status.BatteryLifePercent <= 100)
        out += ",\"battery_percent\":" + json_int(status.BatteryLifePercent);
    else
        out += ",\"battery_percent\":null";
    out += ",\"scheme_name\":" + json_string(scheme_name);
    out += ",\"scheme_guid\":" + json_string(scheme_guid);
    out += "}";
    return out;
}

std::string cpu_json(const OsInfo &os) {
    (void)os;
    std::wstring name;
    reg_string(HKEY_LOCAL_MACHINE, L"HARDWARE\\DESCRIPTION\\System\\CentralProcessor\\0",
               L"ProcessorNameString", name);
    DWORD logical = GetActiveProcessorCount(ALL_PROCESSOR_GROUPS);
    DWORD physical = 0;
    DWORD sockets = 0;
    DWORD size = 0;
    GetLogicalProcessorInformationEx(RelationProcessorCore, nullptr, &size);
    if (size > 0) {
        std::vector<BYTE> buf(size);
        if (GetLogicalProcessorInformationEx(RelationProcessorCore,
                                             reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(
                                                 buf.data()),
                                             &size)) {
            size_t at = 0;
            while (at + sizeof(SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX) <= buf.size()) {
                auto *e = reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(buf.data() + at);
                if (e->Relationship == RelationProcessorCore) physical++;
                if (e->Size == 0) break;
                at += e->Size;
            }
        }
    }
    size = 0;
    GetLogicalProcessorInformationEx(RelationProcessorPackage, nullptr, &size);
    if (size > 0) {
        std::vector<BYTE> buf(size);
        if (GetLogicalProcessorInformationEx(RelationProcessorPackage,
                                             reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(
                                                 buf.data()),
                                             &size)) {
            size_t at = 0;
            while (at + sizeof(SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX) <= buf.size()) {
                auto *e = reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(buf.data() + at);
                if (e->Relationship == RelationProcessorPackage) sockets++;
                if (e->Size == 0) break;
                at += e->Size;
            }
        }
    }
    MEMORYSTATUSEX mem{};
    mem.dwLength = sizeof(mem);
    GlobalMemoryStatusEx(&mem);
    std::string out = "{";
    out += "\"name\":" + json_string(wide_trim_utf8(name));
    out += ",\"physical_cores\":" + json_int(physical);
    out += ",\"logical_cores\":" + json_int(logical);
    out += ",\"sockets\":" + json_int(sockets);
    out += ",\"total_memory_mb\":" +
           json_num(static_cast<double>(mem.ullTotalPhys) / (1024.0 * 1024.0), 0);
    out += "}";
    return out;
}

}  // namespace

std::string collect_system_info_json() {
    set_dpi_awareness();
    OsInfo os = collect_os();
    std::vector<DriverEntry> drivers = display_drivers();
    DWORD session = 0;
    ProcessIdToSessionId(GetCurrentProcessId(), &session);
    std::string out = "{";
    out += "\"windows\":{\"version\":" + json_string(windows_label(os)) +
           ",\"major\":" + json_int(os.major) + ",\"minor\":" + json_int(os.minor) +
           ",\"build\":" + json_int(os.build) + ",\"ubr\":" + json_int(os.ubr) +
           ",\"display_version\":" + json_string(wide_trim_utf8(os.display_version)) +
           ",\"product\":" + json_string(wide_trim_utf8(os.product_name)) +
           ",\"architecture\":" + json_string(os.arch) + "}";
    out += ",\"cpu\":" + cpu_json(os);
    out += ",\"gpus\":" + gpu_list_json(drivers);
    out += ",\"displays\":" + displays_json();
    out += ",\"power\":" + power_json();
    out += ",\"process\":{\"session_id\":" + json_int(static_cast<long long>(session)) +
           ",\"remote_session\":" + json_bool(GetSystemMetrics(SM_REMOTESESSION) != 0) + "}";
    out += "}";
    return out;
}

}  // namespace bench
