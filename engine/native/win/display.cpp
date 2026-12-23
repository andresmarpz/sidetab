// Virtual Display Driver (VDD) control: detection, attach/detach, mode, scale and position.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

#include <math.h>
#include <mutex>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../platform.h"
#include "win.h"
#include "win_internal.h"

#ifndef DISPLAYCONFIG_PATH_ACTIVE
#define DISPLAYCONFIG_PATH_ACTIVE 0x00000001
#endif

static const wchar_t PIPE_NAME[] = L"\\\\.\\pipe\\MTTVirtualDisplayPipe";
static const wchar_t DRIVER_DLL[] = L"C:\\Windows\\System32\\drivers\\UMDF\\MttVDD.dll";
static const wchar_t DEFAULT_CONF_DIR[] = L"C:\\VirtualDisplayDriver";
static const wchar_t OWNER_MUTEX[] = L"Local\\SidetabVddActive";
static const wchar_t REG_SUBKEY[] = L"SOFTWARE\\MikeTheTech\\VirtualDisplayDriver";
static const wchar_t REG_VALUE[] = L"VDDPATH";

// Undocumented but standard Windows CCD DPI scale request types.
static const DISPLAYCONFIG_DEVICE_INFO_TYPE GET_DPI_SCALE = (DISPLAYCONFIG_DEVICE_INFO_TYPE)(-3);
static const DISPLAYCONFIG_DEVICE_INFO_TYPE SET_DPI_SCALE = (DISPLAYCONFIG_DEVICE_INFO_TYPE)(-4);
static const uint32_t DPI_VALS[12] = {100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500};

typedef struct ConfigGetDpiScale {
    DISPLAYCONFIG_DEVICE_INFO_HEADER header;
    int32_t min_scale_rel;
    int32_t cur_scale_rel;
    int32_t max_scale_rel;
} ConfigGetDpiScale;

typedef struct ConfigSetDpiScale {
    DISPLAYCONFIG_DEVICE_INFO_HEADER header;
    int32_t scale_rel;
} ConfigSetDpiScale;

typedef struct VddTargetId {
    LUID adapter_luid;
    uint32_t target_id;
} VddTargetId;

typedef struct Geometry {
    uint32_t display_id;
    wchar_t device_name[32];
    int32_t x;
    int32_t y;
    uint32_t pixel_width;
    uint32_t pixel_height;
    double scale;
    double refresh_hz;
} Geometry;

typedef struct ConfigPaths {
    DISPLAYCONFIG_PATH_INFO *paths;
    UINT32 path_count;
    DISPLAYCONFIG_MODE_INFO *modes;
    UINT32 mode_count;
} ConfigPaths;

static std::mutex g_display_adapter_mutex;
static ComPtr<IDXGIAdapter1> g_display_adapter;

static bool same_luid(LUID a, LUID b) {
    return a.LowPart == b.LowPart && a.HighPart == b.HighPart;
}

static void copy_wide32(wchar_t out[32], const wchar_t *src) {
    size_t i = 0;
    for (; i < 31 && src[i]; i++) out[i] = src[i];
    out[i] = 0;
}

static uint32_t round_positive(double value) {
    if (!(value > 0.0)) return 0;
    if (value > 4294967295.0) return 0xffffffffu;
    return (uint32_t)(value + 0.5);
}

static uint32_t round_scale_percent(double scale) {
    if (!(scale > 0.0)) return 0;
    double value = scale * 100.0;
    if (value > 4294967295.0) return 0xffffffffu;
    return (uint32_t)(value + 0.5);
}

static void config_paths_free(ConfigPaths *config) {
    free(config->paths);
    free(config->modes);
    memset(config, 0, sizeof(*config));
}

static bool query_all_display_config(ConfigPaths *out) {
    memset(out, 0, sizeof(*out));
    for (;;) {
        UINT32 path_count = 0;
        UINT32 mode_count = 0;
        LONG err = GetDisplayConfigBufferSizes(QDC_ALL_PATHS, &path_count, &mode_count);
        if (err != ERROR_SUCCESS) {
            win_log("[vdd] GetDisplayConfigBufferSizes failed (%ld)", (long)err);
            return false;
        }
        size_t path_alloc = path_count ? (size_t)path_count : 1;
        size_t mode_alloc = mode_count ? (size_t)mode_count : 1;
        DISPLAYCONFIG_PATH_INFO *paths = (DISPLAYCONFIG_PATH_INFO *)calloc(path_alloc, sizeof(DISPLAYCONFIG_PATH_INFO));
        DISPLAYCONFIG_MODE_INFO *modes = (DISPLAYCONFIG_MODE_INFO *)calloc(mode_alloc, sizeof(DISPLAYCONFIG_MODE_INFO));
        if (!paths || !modes) {
            free(paths);
            free(modes);
            win_log("[vdd] out of memory reading display config");
            return false;
        }
        err = QueryDisplayConfig(QDC_ALL_PATHS, &path_count, paths, &mode_count, modes, NULL);
        if (err == ERROR_INSUFFICIENT_BUFFER) {
            free(paths);
            free(modes);
            continue;
        }
        if (err != ERROR_SUCCESS) {
            win_log("[vdd] QueryDisplayConfig failed (%ld)", (long)err);
            free(paths);
            free(modes);
            return false;
        }
        out->paths = paths;
        out->path_count = path_count;
        out->modes = modes;
        out->mode_count = mode_count;
        return true;
    }
}

static bool target_friendly_name(LUID adapter_id, uint32_t target_id, wchar_t *out, size_t cap) {
    DISPLAYCONFIG_TARGET_DEVICE_NAME info;
    memset(&info, 0, sizeof(info));
    info.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME;
    info.header.size = sizeof(info);
    info.header.adapterId = adapter_id;
    info.header.id = target_id;
    if (DisplayConfigGetDeviceInfo(&info.header) != 0) return false;
    size_t len = win_wide_len(info.monitorFriendlyDeviceName, 64);
    if (len == 0 || cap == 0) return false;
    size_t copy = len < cap - 1 ? len : cap - 1;
    memcpy(out, info.monitorFriendlyDeviceName, copy * sizeof(wchar_t));
    out[copy] = 0;
    return true;
}

static bool adapter_device_path(LUID adapter_id, wchar_t *out, size_t cap) {
    DISPLAYCONFIG_ADAPTER_NAME info;
    memset(&info, 0, sizeof(info));
    info.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_ADAPTER_NAME;
    info.header.size = sizeof(info);
    info.header.adapterId = adapter_id;
    info.header.id = 0;
    if (DisplayConfigGetDeviceInfo(&info.header) != 0) return false;
    size_t len = win_wide_len(info.adapterDevicePath, 128);
    if (len == 0 || cap == 0) return false;
    size_t copy = len < cap - 1 ? len : cap - 1;
    memcpy(out, info.adapterDevicePath, copy * sizeof(wchar_t));
    out[copy] = 0;
    return true;
}

static bool source_gdi_name(LUID adapter_id, uint32_t source_id, wchar_t out[32]) {
    DISPLAYCONFIG_SOURCE_DEVICE_NAME info;
    memset(&info, 0, sizeof(info));
    info.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME;
    info.header.size = sizeof(info);
    info.header.adapterId = adapter_id;
    info.header.id = source_id;
    if (DisplayConfigGetDeviceInfo(&info.header) != 0) return false;
    if (win_wide_len(info.viewGdiDeviceName, 32) == 0) return false;
    copy_wide32(out, info.viewGdiDeviceName);
    return true;
}

static bool is_vdd_gdi_device(const wchar_t *gdi_name) {
    DISPLAY_DEVICEW dev;
    for (DWORD idx = 0;; idx++) {
        memset(&dev, 0, sizeof(dev));
        dev.cb = sizeof(dev);
        if (!EnumDisplayDevicesW(NULL, idx, &dev, 0)) break;
        if (win_wide_eq_ci(dev.DeviceName, gdi_name)) {
            if (win_wide_contains_ci(dev.DeviceString, "virtual display driver") ||
                win_wide_contains_ci(dev.DeviceString, "iddsample") ||
                win_wide_contains_ci(dev.DeviceString, "mttvdd")) {
                return true;
            }
        }
    }
    return false;
}

static bool find_vdd_target(VddTargetId *out) {
    ConfigPaths config;
    if (!query_all_display_config(&config)) return false;
    bool found = false;
    for (UINT32 i = 0; i < config.path_count && !found; i++) {
        const DISPLAYCONFIG_PATH_INFO *path = &config.paths[i];
        LUID adapter_id = path->targetInfo.adapterId;
        uint32_t target_id = path->targetInfo.id;
        wchar_t friendly[128];
        if (target_friendly_name(adapter_id, target_id, friendly, 128)) {
            if (win_wide_contains_ci(friendly, "vdd by mtt") || win_wide_contains_ci(friendly, "virtual display")) {
                out->adapter_luid = adapter_id;
                out->target_id = target_id;
                found = true;
                break;
            }
        }
        wchar_t adapter_path[256];
        if (adapter_device_path(adapter_id, adapter_path, 256)) {
            if (win_wide_contains_ci(adapter_path, "mttvdd") || win_wide_contains_ci(adapter_path, "iddsample")) {
                out->adapter_luid = adapter_id;
                out->target_id = target_id;
                found = true;
                break;
            }
        }
        wchar_t gdi[32];
        if (source_gdi_name(path->sourceInfo.adapterId, path->sourceInfo.id, gdi)) {
            if (is_vdd_gdi_device(gdi)) {
                out->adapter_luid = adapter_id;
                out->target_id = target_id;
                found = true;
                break;
            }
        }
    }
    config_paths_free(&config);
    return found;
}

static bool active_source_for_target(VddTargetId target, wchar_t gdi[32], uint32_t *source_id) {
    ConfigPaths config;
    if (!query_all_display_config(&config)) return false;
    bool found = false;
    for (UINT32 i = 0; i < config.path_count; i++) {
        const DISPLAYCONFIG_PATH_INFO *path = &config.paths[i];
        if ((path->flags & DISPLAYCONFIG_PATH_ACTIVE) == 0) continue;
        if (!same_luid(path->targetInfo.adapterId, target.adapter_luid) || path->targetInfo.id != target.target_id) continue;
        wchar_t name[32];
        if (source_gdi_name(path->sourceInfo.adapterId, path->sourceInfo.id, name)) {
            copy_wide32(gdi, name);
            *source_id = path->sourceInfo.id;
            found = true;
            break;
        }
    }
    config_paths_free(&config);
    return found;
}

static bool resolve_display_adapter(const Geometry *geometry, const VddTargetId *target,
                                    ComPtr<IDXGIAdapter1> &out) {
    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), reinterpret_cast<void **>(factory.GetAddressOf()));
    if (FAILED(hr) || !factory) {
        win_log("[vdd] CreateDXGIFactory1 failed: 0x%08lX", static_cast<unsigned long>(hr));
        return false;
    }
    ComPtr<IDXGIAdapter1> luid_match;
    for (UINT adapter_index = 0;; adapter_index++) {
        ComPtr<IDXGIAdapter1> adapter;
        hr = factory->EnumAdapters1(adapter_index, adapter.GetAddressOf());
        if (FAILED(hr) || !adapter) break;
        DXGI_ADAPTER_DESC1 adapter_desc{};
        if (SUCCEEDED(adapter->GetDesc1(&adapter_desc)) &&
            same_luid(adapter_desc.AdapterLuid, target->adapter_luid) && !luid_match) {
            luid_match = adapter;
        }
        for (UINT output_index = 0;; output_index++) {
            ComPtr<IDXGIOutput> output;
            hr = adapter->EnumOutputs(output_index, output.GetAddressOf());
            if (FAILED(hr) || !output) break;
            DXGI_OUTPUT_DESC output_desc{};
            if (SUCCEEDED(output->GetDesc(&output_desc))) {
                wchar_t name[32];
                copy_wide32(name, output_desc.DeviceName);
                if (win_wide_eq_ci(name, geometry->device_name)) {
                    out = adapter;
                    return true;
                }
            }
        }
    }
    // Fall back to the CCD target's adapter LUID when DXGI output names lag a mode change.
    if (luid_match) {
        out = luid_match;
        return true;
    }
    return false;
}

static void forget_display_adapter() {
    std::lock_guard<std::mutex> lock(g_display_adapter_mutex);
    g_display_adapter.Reset();
}

static void remember_display_adapter(const Geometry *geometry, const VddTargetId *target) {
    ComPtr<IDXGIAdapter1> adapter;
    if (!resolve_display_adapter(geometry, target, adapter)) {
        win_log("[vdd] could not find the DXGI adapter owning the display output");
        forget_display_adapter();
        return;
    }
    std::lock_guard<std::mutex> lock(g_display_adapter_mutex);
    g_display_adapter = adapter;
}

static bool attach_target(VddTargetId target) {
    ConfigPaths config;
    if (!query_all_display_config(&config)) return false;
    bool already_active = false;
    for (UINT32 i = 0; i < config.path_count; i++) {
        const DISPLAYCONFIG_PATH_INFO *path = &config.paths[i];
        if ((path->flags & DISPLAYCONFIG_PATH_ACTIVE) != 0 &&
            same_luid(path->targetInfo.adapterId, target.adapter_luid) &&
            path->targetInfo.id == target.target_id) {
            already_active = true;
            break;
        }
    }
    if (already_active) {
        config_paths_free(&config);
        return true;
    }

    DISPLAYCONFIG_PATH_INFO *active = (DISPLAYCONFIG_PATH_INFO *)calloc((size_t)config.path_count + 1,
        sizeof(DISPLAYCONFIG_PATH_INFO));
    if (!active) {
        config_paths_free(&config);
        win_log("[vdd] out of memory attaching display target");
        return false;
    }
    UINT32 active_count = 0;
    for (UINT32 i = 0; i < config.path_count; i++) {
        if ((config.paths[i].flags & DISPLAYCONFIG_PATH_ACTIVE) != 0) active[active_count++] = config.paths[i];
    }

    const DISPLAYCONFIG_PATH_INFO *candidate = NULL;
    for (UINT32 i = 0; i < config.path_count; i++) {
        const DISPLAYCONFIG_PATH_INFO *path = &config.paths[i];
        if (!same_luid(path->targetInfo.adapterId, target.adapter_luid) || path->targetInfo.id != target.target_id)
            continue;
        bool source_used = false;
        for (UINT32 j = 0; j < active_count; j++) {
            if (same_luid(active[j].sourceInfo.adapterId, target.adapter_luid) &&
                active[j].sourceInfo.id == path->sourceInfo.id) {
                source_used = true;
                break;
            }
        }
        if (!source_used && !candidate) candidate = path;
    }
    if (!candidate) {
        for (UINT32 i = 0; i < config.path_count; i++) {
            const DISPLAYCONFIG_PATH_INFO *path = &config.paths[i];
            if (same_luid(path->targetInfo.adapterId, target.adapter_luid) && path->targetInfo.id == target.target_id) {
                candidate = path;
                break;
            }
        }
    }
    if (!candidate) {
        win_log("[vdd] VDD target disappeared from DisplayConfig");
        free(active);
        config_paths_free(&config);
        return false;
    }
    DISPLAYCONFIG_PATH_INFO picked = *candidate;
    picked.flags |= DISPLAYCONFIG_PATH_ACTIVE;
    // Let Windows choose or restore mode indices from its display database.
    picked.sourceInfo.modeInfoIdx = UINT32_MAX;
    picked.targetInfo.modeInfoIdx = UINT32_MAX;
    active[active_count++] = picked;

    LONG status = SetDisplayConfig(active_count, active, config.mode_count, config.modes,
        SDC_APPLY | SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_ALLOW_CHANGES | SDC_SAVE_TO_DATABASE);
    free(active);
    config_paths_free(&config);
    if (status != 0) {
        win_log("[vdd] SetDisplayConfig(attach) failed with error %ld", (long)status);
        return false;
    }
    return true;
}

typedef enum DetachOutcome {
    DETACH_DETACHED,
    DETACH_NOT_ACTIVE,
    DETACH_ONLY_DISPLAY,
    DETACH_FAILED,
} DetachOutcome;

static DetachOutcome detach_target(VddTargetId target) {
    ConfigPaths config;
    if (!query_all_display_config(&config)) return DETACH_FAILED;
    DISPLAYCONFIG_PATH_INFO *remaining = (DISPLAYCONFIG_PATH_INFO *)calloc((size_t)config.path_count + 1,
        sizeof(DISPLAYCONFIG_PATH_INFO));
    if (!remaining) {
        config_paths_free(&config);
        win_log("[vdd] out of memory detaching display target");
        return DETACH_FAILED;
    }
    UINT32 active_count = 0;
    UINT32 remaining_count = 0;
    for (UINT32 i = 0; i < config.path_count; i++) {
        const DISPLAYCONFIG_PATH_INFO *path = &config.paths[i];
        if ((path->flags & DISPLAYCONFIG_PATH_ACTIVE) == 0) continue;
        active_count++;
        if (!(same_luid(path->targetInfo.adapterId, target.adapter_luid) && path->targetInfo.id == target.target_id)) {
            remaining[remaining_count++] = *path;
        }
    }
    if (remaining_count == active_count) {
        free(remaining);
        config_paths_free(&config);
        return DETACH_NOT_ACTIVE;
    }
    // Never detach the only active display (headless PC safety).
    if (remaining_count == 0) {
        free(remaining);
        config_paths_free(&config);
        return DETACH_ONLY_DISPLAY;
    }
    LONG status = SetDisplayConfig(remaining_count, remaining, config.mode_count, config.modes,
        SDC_APPLY | SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_ALLOW_CHANGES | SDC_SAVE_TO_DATABASE);
    free(remaining);
    config_paths_free(&config);
    if (status != 0) {
        win_log("[vdd] SetDisplayConfig(detach) returned %ld", (long)status);
        return DETACH_FAILED;
    }
    win_log("[vdd] virtual display detached cleanly");
    return DETACH_DETACHED;
}

static void detach_target_by_id(uint32_t luid_low, int32_t luid_high, uint32_t target_id) {
    VddTargetId target;
    target.adapter_luid.LowPart = luid_low;
    target.adapter_luid.HighPart = luid_high;
    target.target_id = target_id;
    (void)detach_target(target);
}

static bool position_target(VddTargetId target, int32_t x, int32_t y) {
    ConfigPaths config;
    if (!query_all_display_config(&config)) return false;
    DISPLAYCONFIG_PATH_INFO *active = (DISPLAYCONFIG_PATH_INFO *)calloc((size_t)config.path_count + 1,
        sizeof(DISPLAYCONFIG_PATH_INFO));
    if (!active) {
        config_paths_free(&config);
        win_log("[vdd] out of memory positioning display target");
        return false;
    }
    UINT32 active_count = 0;
    for (UINT32 i = 0; i < config.path_count; i++) {
        if ((config.paths[i].flags & DISPLAYCONFIG_PATH_ACTIVE) != 0) active[active_count++] = config.paths[i];
    }
    bool found = false;
    UINT32 vdd_mode_idx = 0;
    for (UINT32 i = 0; i < active_count; i++) {
        UINT32 idx = active[i].sourceInfo.modeInfoIdx;
        if (idx >= config.mode_count) continue;
        if (config.modes[idx].infoType != DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE) continue;
        if (same_luid(active[i].targetInfo.adapterId, target.adapter_luid) &&
            active[i].targetInfo.id == target.target_id) {
            vdd_mode_idx = idx;
            found = true;
        }
    }
    if (!found) {
        win_log("[vdd] active VDD source mode not found");
        free(active);
        config_paths_free(&config);
        return false;
    }
    config.modes[vdd_mode_idx].sourceMode.position.x = (LONG)x;
    config.modes[vdd_mode_idx].sourceMode.position.y = (LONG)y;
    LONG status = SetDisplayConfig(active_count, active, config.mode_count, config.modes,
        SDC_APPLY | SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_ALLOW_CHANGES | SDC_SAVE_TO_DATABASE);
    free(active);
    config_paths_free(&config);
    if (status != 0) {
        win_log("[vdd] SetDisplayConfig(position) failed: %ld", (long)status);
        return false;
    }
    return true;
}

static bool has_display_mode(const wchar_t *device_name, uint32_t width, uint32_t height, uint32_t hz) {
    for (UINT32 i = 0;; i++) {
        DEVMODEW dm;
        memset(&dm, 0, sizeof(dm));
        dm.dmSize = sizeof(DEVMODEW);
        if (!EnumDisplaySettingsExW(device_name, i, &dm, 0)) break;
        if (dm.dmPelsWidth == width && dm.dmPelsHeight == height && (hz == 0 || dm.dmDisplayFrequency == hz)) {
            return true;
        }
        if (i == UINT32_MAX) break;
    }
    return false;
}

static uint64_t abs_diff_u32(uint32_t a, uint32_t b) {
    return a > b ? (uint64_t)(a - b) : (uint64_t)(b - a);
}

static void apply_best_display_mode(const wchar_t *device_name, uint32_t width, uint32_t height, uint32_t hz) {
    bool has_best = false;
    DEVMODEW best;
    memset(&best, 0, sizeof(best));
    uint64_t best_score = 0;
    for (UINT32 i = 0;; i++) {
        DEVMODEW dm;
        memset(&dm, 0, sizeof(dm));
        dm.dmSize = sizeof(DEVMODEW);
        if (!EnumDisplaySettingsExW(device_name, i, &dm, 0)) break;
        uint64_t dw = abs_diff_u32(dm.dmPelsWidth, width);
        uint64_t dh = abs_diff_u32(dm.dmPelsHeight, height);
        uint64_t df = abs_diff_u32(dm.dmDisplayFrequency, hz);
        uint64_t score = (dw + dh) * 1000 + df;
        if (!has_best || score < best_score) {
            has_best = true;
            best_score = score;
            best = dm;
        }
        if (i == UINT32_MAX) break;
    }
    if (!has_best) return;
    best.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY;
    LONG r1 = ChangeDisplaySettingsExW(device_name, &best, NULL, CDS_UPDATEREGISTRY | CDS_NORESET, NULL);
    LONG r2 = ChangeDisplaySettingsExW(NULL, NULL, NULL, 0, NULL);
    if (r1 != DISP_CHANGE_SUCCESSFUL || r2 != DISP_CHANGE_SUCCESSFUL) {
        win_log("[vdd] ChangeDisplaySettingsExW(%lux%lu@%lu) returned %ld/%ld", (unsigned long)best.dmPelsWidth,
            (unsigned long)best.dmPelsHeight, (unsigned long)best.dmDisplayFrequency, (long)r1, (long)r2);
    }
}

static bool get_dpi_scale_percent(LUID adapter_id, uint32_t source_id, uint32_t *out) {
    ConfigGetDpiScale request;
    memset(&request, 0, sizeof(request));
    request.header.type = GET_DPI_SCALE;
    request.header.size = sizeof(request);
    request.header.adapterId = adapter_id;
    request.header.id = source_id;
    LONG status = DisplayConfigGetDeviceInfo(&request.header);
    if (status != 0) return false;
    int64_t rec_idx = -(int64_t)request.min_scale_rel;
    if (rec_idx < 0) rec_idx = 0;
    int64_t cur_idx = rec_idx + (int64_t)request.cur_scale_rel;
    if (cur_idx < 0) cur_idx = 0;
    if (cur_idx > 11) cur_idx = 11;
    *out = DPI_VALS[cur_idx];
    return true;
}

static bool set_dpi_scale(LUID adapter_id, uint32_t source_id, uint32_t percent) {
    ConfigGetDpiScale get;
    memset(&get, 0, sizeof(get));
    get.header.type = GET_DPI_SCALE;
    get.header.size = sizeof(get);
    get.header.adapterId = adapter_id;
    get.header.id = source_id;
    LONG status = DisplayConfigGetDeviceInfo(&get.header);
    if (status != 0) {
        win_log("[vdd] GET_DPI_SCALE failed (%ld)", (long)status);
        return false;
    }
    int64_t rec_idx = -(int64_t)get.min_scale_rel;
    if (rec_idx < 0) rec_idx = 0;
    int64_t max_idx = rec_idx + (int64_t)get.max_scale_rel;
    if (max_idx < 0) max_idx = 0;
    if (max_idx > 11) max_idx = 11;
    uint32_t desired_idx = 0;
    uint64_t best = UINT64_MAX;
    for (uint32_t i = 0; i < 12; i++) {
        uint64_t diff = DPI_VALS[i] > percent ? DPI_VALS[i] - percent : percent - DPI_VALS[i];
        if (diff < best) {
            best = diff;
            desired_idx = i;
        }
    }
    if ((int64_t)desired_idx > max_idx) desired_idx = (uint32_t)max_idx;
    int64_t rel64 = (int64_t)desired_idx - rec_idx;
    if (rel64 < INT32_MIN) rel64 = INT32_MIN;
    if (rel64 > INT32_MAX) rel64 = INT32_MAX;

    ConfigSetDpiScale set;
    memset(&set, 0, sizeof(set));
    set.header.type = SET_DPI_SCALE;
    set.header.size = sizeof(set);
    set.header.adapterId = adapter_id;
    set.header.id = source_id;
    set.scale_rel = (int32_t)rel64;
    status = DisplayConfigSetDeviceInfo(&set.header);
    if (status != 0) {
        win_log("[vdd] SET_DPI_SCALE(%lu) failed (%ld)", (unsigned long)percent, (long)status);
        return false;
    }
    return true;
}

static bool query_geometry_for_target(VddTargetId target, Geometry *out) {
    wchar_t device_name[32];
    uint32_t source_id = 0;
    if (!active_source_for_target(target, device_name, &source_id)) return false;
    DEVMODEW dm;
    memset(&dm, 0, sizeof(dm));
    dm.dmSize = sizeof(DEVMODEW);
    if (!EnumDisplaySettingsExW(device_name, ENUM_CURRENT_SETTINGS, &dm, 0)) return false;
    if (dm.dmPelsWidth == 0 || dm.dmPelsHeight == 0) return false;
    uint32_t percent = 100;
    double scale = get_dpi_scale_percent(target.adapter_luid, source_id, &percent) ? (double)percent / 100.0 : 1.0;
    memset(out, 0, sizeof(*out));
    out->display_id = target.target_id;
    copy_wide32(out->device_name, device_name);
    out->x = (int32_t)dm.dmPosition.x;
    out->y = (int32_t)dm.dmPosition.y;
    out->pixel_width = (uint32_t)dm.dmPelsWidth;
    out->pixel_height = (uint32_t)dm.dmPelsHeight;
    out->scale = scale;
    out->refresh_hz = (double)dm.dmDisplayFrequency;
    return true;
}

// ---- Registry, pipe and driver status ------------------------------------------------------

static void trim_wide_copy(const wchar_t *src, size_t len, const wchar_t **start, size_t *out_len) {
    size_t begin = 0;
    size_t end = len;
    while (begin < end && (src[begin] == L' ' || src[begin] == L'\t' || src[begin] == L'\r' || src[begin] == L'\n'))
        begin++;
    while (end > begin && (src[end - 1] == L' ' || src[end - 1] == L'\t' || src[end - 1] == L'\r' || src[end - 1] == L'\n'))
        end--;
    *start = src + begin;
    *out_len = end - begin;
}

static wchar_t *conf_dir(void) {
    HKEY key = NULL;
    wchar_t buffer[520];
    bool have_registry = false;
    if (RegOpenKeyExW(HKEY_LOCAL_MACHINE, REG_SUBKEY, 0, KEY_READ, &key) == ERROR_SUCCESS) {
        DWORD type = 0;
        DWORD bytes = (DWORD)sizeof(buffer);
        LONG result = RegQueryValueExW(key, REG_VALUE, NULL, &type, (LPBYTE)buffer, &bytes);
        RegCloseKey(key);
        if (result == ERROR_SUCCESS && type == REG_SZ && bytes >= 2) {
            size_t chars = (size_t)bytes / sizeof(wchar_t);
            size_t len = win_wide_len(buffer, chars);
            const wchar_t *start = NULL;
            size_t trimmed = 0;
            trim_wide_copy(buffer, len, &start, &trimmed);
            if (trimmed > 0) {
                wchar_t *path = (wchar_t *)malloc((trimmed + 1) * sizeof(wchar_t));
                if (path) {
                    memcpy(path, start, trimmed * sizeof(wchar_t));
                    path[trimmed] = 0;
                    have_registry = true;
                    return path;
                }
            }
        }
    }
    (void)have_registry;
    size_t len = win_wide_len(DEFAULT_CONF_DIR, 256);
    wchar_t *fallback = (wchar_t *)malloc((len + 1) * sizeof(wchar_t));
    if (!fallback) return NULL;
    memcpy(fallback, DEFAULT_CONF_DIR, (len + 1) * sizeof(wchar_t));
    return fallback;
}

typedef enum PipePing {
    PIPE_ABSENT,
    PIPE_CONNECTED,
    PIPE_PONG,
} PipePing;

static bool bytes_contain(const uint8_t *data, size_t len, const char *needle) {
    size_t nlen = strlen(needle);
    if (len < nlen) return false;
    for (size_t i = 0; i + nlen <= len; i++) {
        if (memcmp(data + i, needle, nlen) == 0) return true;
    }
    return false;
}

// CallNamedPipeW writes and reads in one transaction: the driver disconnects right after sending
// PONG, so a plain write-then-read loses the reply to the disconnect race.
static PipePing pipe_ping(void) {
    static const wchar_t command[] = {'P', 'I', 'N', 'G'};
    uint8_t reply[512];
    DWORD read = 0;
    if (CallNamedPipeW(PIPE_NAME, (LPVOID)command, (DWORD)sizeof(command), reply, (DWORD)sizeof(reply), &read, 500)) {
        return bytes_contain(reply, read < sizeof(reply) ? (size_t)read : sizeof(reply), "PONG") ? PIPE_PONG
                                                                                              : PIPE_CONNECTED;
    }
    if (WaitNamedPipeW(PIPE_NAME, 500)) {
        HANDLE pipe = CreateFileW(PIPE_NAME, GENERIC_READ | GENERIC_WRITE, 0, NULL, OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL, NULL);
        if (pipe != INVALID_HANDLE_VALUE) {
            DWORD written = 0;
            BOOL ok = WriteFile(pipe, command, (DWORD)sizeof(command), &written, NULL);
            FlushFileBuffers(pipe);
            CloseHandle(pipe);
            if (ok) return PIPE_CONNECTED;
        }
    }
    return PIPE_ABSENT;
}

int32_t st_display_driver(uint8_t *detail, size_t cap, size_t *len) {
    win_ensure_dpi_awareness();
    if (!len) {
        win_log("[vdd] display_driver requires a length output");
        return 0;
    }
    *len = 0;
    if (!detail && cap > 0) {
        win_log("[vdd] display_driver requires a detail buffer when cap is %zu", cap);
        cap = 0;
    }
    PipePing ping = pipe_ping();
    bool pipe_ok = ping != PIPE_ABSENT;
    const char *pipe_desc = ping == PIPE_PONG ? "pipe PONG" : "pipe";
    VddTargetId target;
    bool has_target = find_vdd_target(&target);
    DWORD attrs = GetFileAttributesW(DRIVER_DLL);
    bool dll_exists = attrs != INVALID_FILE_ATTRIBUTES;
    bool installed = pipe_ok || has_target || dll_exists;
    char text[512];
    int n = 0;
    if (pipe_ok && has_target) {
        n = snprintf(text, sizeof(text), "Virtual Display Driver online (%s + display target present)", pipe_desc);
    } else if (has_target) {
        n = snprintf(text, sizeof(text), "Virtual Display Driver display target present");
    } else if (pipe_ok) {
        n = snprintf(text, sizeof(text), "Virtual Display Driver %s responding", pipe_desc);
    } else if (dll_exists) {
        n = snprintf(text, sizeof(text), "Virtual Display Driver DLL found (device offline or disabled)");
    } else {
        n = snprintf(text, sizeof(text), "Virtual Display Driver not installed");
    }
    if (n < 0) n = 0;
    if ((size_t)n >= sizeof(text)) n = (int)sizeof(text) - 1;
    *len = (size_t)n;
    if (detail && cap) memcpy(detail, text, (size_t)n < cap ? (size_t)n : cap);
    return installed ? 1 : 0;
}

size_t st_display_driver_dir(uint8_t *out, size_t cap) {
    wchar_t *dir = conf_dir();
    if (!dir) {
        win_log("[vdd] out of memory reading driver config directory");
        return 0;
    }
    size_t len = win_wide_len(dir, 512);
    size_t result = win_wide_to_utf8(dir, len, out, cap);
    free(dir);
    if (result == 0 && len > 0) win_log("[vdd] could not encode driver config directory");
    return result;
}

// ---- Display handle ------------------------------------------------------------------------

struct Display {
    StHandle queue;
    VddTargetId target;
    bool has_target;
    StDisplayRequest request;
    Geometry geom;
    bool has_geom;
    HANDLE watchdog_event;
    HANDLE owner_mutex;
    HANDLE stop_event;
    HANDLE watcher;
    CRITICAL_SECTION lock;
};

static bool geometry_equal(const Geometry *a, const Geometry *b) {
    if (a->x != b->x || a->y != b->y || a->pixel_width != b->pixel_width || a->pixel_height != b->pixel_height ||
        a->display_id != b->display_id || !win_wide_eq_ci(a->device_name, b->device_name)) {
        return false;
    }
    double scale_diff = a->scale > b->scale ? a->scale - b->scale : b->scale - a->scale;
    double refresh_diff = a->refresh_hz > b->refresh_hz ? a->refresh_hz - b->refresh_hz : b->refresh_hz - a->refresh_hz;
    return scale_diff < 0.000001 && refresh_diff < 0.01;
}

static DWORD WINAPI display_watcher_thread(LPVOID param) {
    Display *display = (Display *)param;
    for (;;) {
        // CCD has no change notification without a window, so poll like the old 1 s session tick.
        DWORD wait = WaitForSingleObject(display->stop_event, 1000);
        if (wait == WAIT_OBJECT_0) break;
        if (wait != WAIT_TIMEOUT) {
            win_log("[vdd] display watcher wait failed (%lu)", (unsigned long)GetLastError());
            break;
        }
        Geometry geometry;
        if (!query_geometry_for_target(display->target, &geometry)) continue;
        bool changed = false;
        EnterCriticalSection(&display->lock);
        if (!display->has_geom || !geometry_equal(&display->geom, &geometry)) changed = true;
        display->geom = geometry;
        display->has_geom = true;
        LeaveCriticalSection(&display->lock);
        if (changed) {
            remember_display_adapter(&geometry, &display->target);
            StEvent event;
            memset(&event, 0, sizeof(event));
            event.kind = ST_EVENT_DISPLAY_CHANGED;
            st_queue_post(display->queue, &event);
        }
    }
    return 0;
}

static HANDLE spawn_watchdog(VddTargetId target) {
    wchar_t *exe = NULL;
    DWORD cap = 1024;
    for (int attempt = 0; attempt < 5; attempt++) {
        exe = (wchar_t *)malloc((size_t)cap * sizeof(wchar_t));
        if (!exe) {
            win_log("[vdd] out of memory getting executable path");
            return NULL;
        }
        DWORD written = GetModuleFileNameW(NULL, exe, cap);
        if (written > 0 && written < cap) break;
        free(exe);
        exe = NULL;
        cap *= 2;
    }
    if (!exe) {
        win_log("[vdd] GetModuleFileNameW failed (%lu)", (unsigned long)GetLastError());
        return NULL;
    }

    DWORD pid = GetCurrentProcessId();
    uint32_t nonce = 0;
    if (!st_random((uint8_t *)&nonce, sizeof(nonce))) {
        nonce = (uint32_t)GetTickCount64() ^ pid;
    }
    wchar_t event_name[128];
    int event_len = swprintf_s(event_name, 128, L"Local\\SidetabVddDisarm_%lu_%lu", (unsigned long)pid,
        (unsigned long)nonce);
    if (event_len <= 0) {
        win_log("[vdd] could not build watchdog event name");
        free(exe);
        return NULL;
    }
    HANDLE disarm = CreateEventW(NULL, TRUE, FALSE, event_name);
    if (!disarm) {
        win_log("[vdd] CreateEventW failed (%lu)", (unsigned long)GetLastError());
        free(exe);
        return NULL;
    }

    size_t exe_len = win_wide_len(exe, 32768);
    size_t command_cap = exe_len + win_wide_len(event_name, 128) + 256;
    wchar_t *command = (wchar_t *)malloc(command_cap * sizeof(wchar_t));
    if (!command) {
        win_log("[vdd] out of memory building watchdog command");
        CloseHandle(disarm);
        free(exe);
        return NULL;
    }
    if (swprintf_s(command, command_cap, L"\"%ls\" --watchdog-detach %lu %lu %ld %lu %ls", exe, (unsigned long)pid,
            (unsigned long)target.adapter_luid.LowPart, (long)target.adapter_luid.HighPart,
            (unsigned long)target.target_id, event_name) < 0) {
        win_log("[vdd] could not build watchdog command line");
        CloseHandle(disarm);
        free(command);
        free(exe);
        return NULL;
    }

    STARTUPINFOW startup;
    PROCESS_INFORMATION process;
    memset(&startup, 0, sizeof(startup));
    memset(&process, 0, sizeof(process));
    startup.cb = sizeof(startup);
    BOOL spawned = CreateProcessW(exe, command, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, NULL, &startup, &process);
    DWORD spawn_error = GetLastError();
    free(command);
    free(exe);
    if (!spawned) {
        win_log("[vdd] could not spawn crash-cleanup watchdog: error %lu", (unsigned long)spawn_error);
        CloseHandle(disarm);
        return NULL;
    }
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return disarm;
}

StHandle st_display_create(StHandle queue, const StDisplayRequest *request, const StPointSize *modes, size_t mode_count) {
    win_ensure_dpi_awareness();
    if (!request || request->pixel_width == 0 || request->pixel_height == 0 || !queue) {
        win_log("[vdd] display_create requires a queue and a valid request");
        return 0;
    }
    double scale = request->scale;
    if (!(scale > 0.0) || !isfinite(scale)) {
        win_log("[vdd] display_create rejected scale %f", scale);
        return 0;
    }
    if (mode_count > 0 && !modes) {
        win_log("[vdd] display_create requires a modes array");
        return 0;
    }
    (void)modes;
    (void)mode_count;
    VddTargetId target;
    if (!find_vdd_target(&target)) {
        win_log("[vdd] Virtual Display Driver target not found. Install and enable Virtual Display Driver.");
        return 0;
    }

    Display *display = (Display *)calloc(1, sizeof(Display));
    if (!display) {
        win_log("[vdd] out of memory allocating display");
        return 0;
    }
    display->queue = queue;
    display->target = target;
    display->has_target = true;
    display->request = *request;
    InitializeCriticalSection(&display->lock);

    display->owner_mutex = CreateMutexW(NULL, FALSE, OWNER_MUTEX);
    if (!display->owner_mutex) {
        win_log("[vdd] CreateMutexW failed (%lu)", (unsigned long)GetLastError());
    }

    if (!attach_target(target)) {
        if (display->owner_mutex) CloseHandle(display->owner_mutex);
        DeleteCriticalSection(&display->lock);
        free(display);
        return 0;
    }

    wchar_t device_name[32];
    uint32_t source_id = 0;
    bool found_source = false;
    for (int attempt = 0; attempt < 20; attempt++) {
        if (active_source_for_target(target, device_name, &source_id)) {
            found_source = true;
            break;
        }
        Sleep(50);
    }
    if (!found_source) {
        win_log("[vdd] VDD display attached but did not expose a GDI device name");
        (void)detach_target(target);
        if (display->owner_mutex) CloseHandle(display->owner_mutex);
        DeleteCriticalSection(&display->lock);
        free(display);
        return 0;
    }

    if (!has_display_mode(device_name, request->pixel_width, request->pixel_height, request->refresh_hz)) {
        win_log("[vdd] mode %ux%u@%u not currently exposed by VDD",
            (unsigned)request->pixel_width, (unsigned)request->pixel_height, (unsigned)request->refresh_hz);
    }
    apply_best_display_mode(device_name, request->pixel_width, request->pixel_height, request->refresh_hz);

    if (active_source_for_target(target, device_name, &source_id)) {
        uint32_t target_pct = round_scale_percent(scale);
        (void)set_dpi_scale(target.adapter_luid, source_id, target_pct);
    }

    display->watchdog_event = spawn_watchdog(target);

    if (!query_geometry_for_target(target, &display->geom)) {
        win_log("[vdd] could not query geometry of active VDD display");
        (void)detach_target(target);
        if (display->watchdog_event) {
            SetEvent(display->watchdog_event);
            CloseHandle(display->watchdog_event);
        }
        if (display->owner_mutex) CloseHandle(display->owner_mutex);
        DeleteCriticalSection(&display->lock);
        free(display);
        return 0;
    }
    display->has_geom = true;
    remember_display_adapter(&display->geom, &display->target);

    display->stop_event = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (display->stop_event) {
        display->watcher = CreateThread(NULL, 0, display_watcher_thread, display, 0, NULL);
        if (!display->watcher) {
            win_log("[vdd] could not start display watcher (%lu)", (unsigned long)GetLastError());
            CloseHandle(display->stop_event);
            display->stop_event = NULL;
        }
    } else {
        win_log("[vdd] CreateEventW for watcher failed (%lu)", (unsigned long)GetLastError());
    }
    return (StHandle)(uintptr_t)display;
}

void st_display_destroy(StHandle handle) {
    Display *display = (Display *)(uintptr_t)handle;
    if (!display) return;
    if (display->stop_event) SetEvent(display->stop_event);
    if (display->watcher) {
        WaitForSingleObject(display->watcher, INFINITE);
        CloseHandle(display->watcher);
        display->watcher = NULL;
    }
    if (display->stop_event) {
        CloseHandle(display->stop_event);
        display->stop_event = NULL;
    }

    EnterCriticalSection(&display->lock);
    if (display->has_target) {
        (void)detach_target(display->target);
        display->has_target = false;
    }
    if (display->watchdog_event) {
        SetEvent(display->watchdog_event);
        CloseHandle(display->watchdog_event);
        display->watchdog_event = NULL;
    }
    if (display->owner_mutex) {
        CloseHandle(display->owner_mutex);
        display->owner_mutex = NULL;
    }
    display->has_geom = false;
    LeaveCriticalSection(&display->lock);
    forget_display_adapter();

    DeleteCriticalSection(&display->lock);
    free(display);
}

int32_t st_display_reapply(StHandle handle) {
    Display *display = (Display *)(uintptr_t)handle;
    if (!display) {
        win_log("[vdd] display_reapply called with no display");
        return 0;
    }
    EnterCriticalSection(&display->lock);
    if (!display->has_target) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] display_reapply has no VDD target");
        return 0;
    }
    wchar_t device_name[32];
    uint32_t source_id = 0;
    if (!active_source_for_target(display->target, device_name, &source_id)) {
        if (!attach_target(display->target)) {
            LeaveCriticalSection(&display->lock);
            return 0;
        }
        if (!active_source_for_target(display->target, device_name, &source_id)) {
            LeaveCriticalSection(&display->lock);
            win_log("[vdd] display_reapply could not find active source after attach");
            return 0;
        }
    }
    // Reapply the requested mode and scale, as macOS re-applies its creation settings.
    apply_best_display_mode(device_name, display->request.pixel_width, display->request.pixel_height,
        display->request.refresh_hz);
    if (display->request.scale > 0.0) {
        (void)set_dpi_scale(display->target.adapter_luid, source_id, round_scale_percent(display->request.scale));
    }
    Geometry geometry;
    bool ok = query_geometry_for_target(display->target, &geometry);
    if (ok) {
        display->geom = geometry;
        display->has_geom = true;
    } else {
        win_log("[vdd] could not query geometry after display_reapply");
    }
    LeaveCriticalSection(&display->lock);
    if (ok) remember_display_adapter(&geometry, &display->target);
    return ok ? 1 : 0;
}

static void fill_display_mode(const Geometry *geometry, StDisplayMode *out) {
    memset(out, 0, sizeof(*out));
    double scale = geometry->scale > 1.0 ? geometry->scale : 1.0;
    out->display_id = geometry->display_id;
    out->active = 1;
    out->x = geometry->x;
    out->y = geometry->y;
    out->pixel_width = geometry->pixel_width;
    out->pixel_height = geometry->pixel_height;
    out->point_width = round_positive((double)geometry->pixel_width / scale);
    out->point_height = round_positive((double)geometry->pixel_height / scale);
    out->refresh_hz = geometry->refresh_hz;
    out->scale = geometry->scale > 0.0 ? geometry->scale : 1.0;
}

int32_t st_display_mode(StHandle handle, StDisplayMode *out) {
    Display *display = (Display *)(uintptr_t)handle;
    if (!display || !out) {
        win_log("[vdd] display_mode requires a display and an output");
        return 0;
    }
    EnterCriticalSection(&display->lock);
    Geometry geometry;
    if (!display->has_target || !query_geometry_for_target(display->target, &geometry)) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] could not query VDD display mode");
        return 0;
    }
    display->geom = geometry;
    display->has_geom = true;
    fill_display_mode(&geometry, out);
    LeaveCriticalSection(&display->lock);
    remember_display_adapter(&geometry, &display->target);
    return 1;
}

int32_t st_display_select(StHandle handle, const StDisplayMode *wanted) {
    Display *display = (Display *)(uintptr_t)handle;
    if (!display || !wanted) {
        win_log("[vdd] display_select requires a display and a wanted mode");
        return 0;
    }
    EnterCriticalSection(&display->lock);
    if (!display->has_target) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] display_select has no VDD target");
        return 0;
    }
    double scale = wanted->scale;
    if (!(scale > 0.0) || !isfinite(scale)) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] display_select rejected scale %f", scale);
        return 0;
    }
    wchar_t device_name[32];
    uint32_t source_id = 0;
    if (!active_source_for_target(display->target, device_name, &source_id)) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] active VDD source not found for display_select");
        return 0;
    }
    uint32_t want_point_w = wanted->point_width;
    uint32_t want_point_h = wanted->point_height;
    if ((want_point_w == 0 || want_point_h == 0) && wanted->pixel_width > 0 && wanted->pixel_height > 0) {
        double clamp_scale = scale > 1.0 ? scale : 1.0;
        want_point_w = round_positive((double)wanted->pixel_width / clamp_scale);
        want_point_h = round_positive((double)wanted->pixel_height / clamp_scale);
    }
    if (want_point_w == 0 || want_point_h == 0) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] display_select wanted mode has no usable size");
        return 0;
    }

    bool has_best = false;
    DEVMODEW best;
    memset(&best, 0, sizeof(best));
    int best_tier = 3;
    uint64_t best_pdist = UINT64_MAX;
    uint64_t best_rdiff = UINT64_MAX;
    uint64_t best_pixdist = UINT64_MAX;
    double clamp_scale = scale > 1.0 ? scale : 1.0;
    for (UINT32 i = 0;; i++) {
        DEVMODEW dm;
        memset(&dm, 0, sizeof(dm));
        dm.dmSize = sizeof(DEVMODEW);
        if (!EnumDisplaySettingsExW(device_name, i, &dm, 0)) break;
        uint32_t pw = round_positive((double)dm.dmPelsWidth / clamp_scale);
        uint32_t ph = round_positive((double)dm.dmPelsHeight / clamp_scale);
        bool exact_points = pw == want_point_w && ph == want_point_h;
        double freq = (double)dm.dmDisplayFrequency;
        double rate_diff = freq > wanted->refresh_hz ? freq - wanted->refresh_hz : wanted->refresh_hz - freq;
        bool same_rate = wanted->refresh_hz <= 0.0 || rate_diff <= 1.0;
        int tier = exact_points ? (same_rate ? 0 : 1) : 2;
        uint64_t pdist = (pw > want_point_w ? pw - want_point_w : want_point_w - pw) +
            (ph > want_point_h ? ph - want_point_h : want_point_h - ph);
        uint64_t rdiff = (uint64_t)(rate_diff * 1000.0 + 0.5);
        uint64_t pixdist = abs_diff_u32(dm.dmPelsWidth, wanted->pixel_width) +
            abs_diff_u32(dm.dmPelsHeight, wanted->pixel_height);
        bool better = !has_best;
        if (has_best) {
            if (tier != best_tier) better = tier < best_tier;
            else if (pdist != best_pdist) better = pdist < best_pdist;
            else if (rdiff != best_rdiff) better = rdiff < best_rdiff;
            else if (pixdist != best_pixdist) better = pixdist < best_pixdist;
        }
        if (better) {
            has_best = true;
            best_tier = tier;
            best_pdist = pdist;
            best_rdiff = rdiff;
            best_pixdist = pixdist;
            best = dm;
        }
        if (i == UINT32_MAX) break;
    }
    if (!has_best) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] no display modes found for display_select");
        return 0;
    }
    best.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY;
    LONG r1 = ChangeDisplaySettingsExW(device_name, &best, NULL, CDS_UPDATEREGISTRY | CDS_NORESET, NULL);
    LONG r2 = ChangeDisplaySettingsExW(NULL, NULL, NULL, 0, NULL);
    if (r1 != DISP_CHANGE_SUCCESSFUL || r2 != DISP_CHANGE_SUCCESSFUL) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] display_select ChangeDisplaySettingsExW returned %ld/%ld", (long)r1, (long)r2);
        return 0;
    }
    uint32_t percent = round_scale_percent(scale);
    if (!set_dpi_scale(display->target.adapter_luid, source_id, percent)) {
        LeaveCriticalSection(&display->lock);
        return 0;
    }
    Geometry geometry;
    if (!query_geometry_for_target(display->target, &geometry)) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] could not query geometry after display_select");
        return 0;
    }
    display->geom = geometry;
    display->has_geom = true;
    LeaveCriticalSection(&display->lock);
    remember_display_adapter(&geometry, &display->target);
    return 1;
}

int32_t st_display_move(StHandle handle, int32_t x, int32_t y) {
    Display *display = (Display *)(uintptr_t)handle;
    if (!display) {
        win_log("[vdd] display_move called with no display");
        return 0;
    }
    EnterCriticalSection(&display->lock);
    if (!display->has_target) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] display_move has no VDD target");
        return 0;
    }
    if (!position_target(display->target, x, y)) {
        LeaveCriticalSection(&display->lock);
        return 0;
    }
    Geometry geometry;
    if (!query_geometry_for_target(display->target, &geometry)) {
        LeaveCriticalSection(&display->lock);
        win_log("[vdd] could not query geometry after display_move");
        return 0;
    }
    display->geom = geometry;
    display->has_geom = true;
    LeaveCriticalSection(&display->lock);
    remember_display_adapter(&geometry, &display->target);
    return 1;
}

size_t st_displays(StDisplayMode *out, size_t cap) {
    win_ensure_dpi_awareness();
    if (!out && cap > 0) {
        win_log("[vdd] displays requires an output buffer when cap is %zu", cap);
        cap = 0;
    }
    ConfigPaths config;
    if (!query_all_display_config(&config)) return 0;
    StDisplayMode *entries = (StDisplayMode *)calloc((size_t)config.path_count + 1, sizeof(StDisplayMode));
    if (!entries) {
        config_paths_free(&config);
        win_log("[vdd] out of memory listing displays");
        return 0;
    }
    size_t count = 0;
    for (UINT32 i = 0; i < config.path_count; i++) {
        const DISPLAYCONFIG_PATH_INFO *path = &config.paths[i];
        if ((path->flags & DISPLAYCONFIG_PATH_ACTIVE) == 0) continue;
        wchar_t gdi[32];
        if (!source_gdi_name(path->sourceInfo.adapterId, path->sourceInfo.id, gdi)) continue;
        DEVMODEW dm;
        memset(&dm, 0, sizeof(dm));
        dm.dmSize = sizeof(DEVMODEW);
        if (!EnumDisplaySettingsExW(gdi, ENUM_CURRENT_SETTINGS, &dm, 0)) continue;
        if (dm.dmPelsWidth == 0 || dm.dmPelsHeight == 0) continue;
        uint32_t percent = 100;
        double scale = get_dpi_scale_percent(path->targetInfo.adapterId, path->sourceInfo.id, &percent)
            ? (double)percent / 100.0
            : 1.0;
        Geometry geometry;
        memset(&geometry, 0, sizeof(geometry));
        geometry.display_id = path->targetInfo.id;
        copy_wide32(geometry.device_name, gdi);
        geometry.x = (int32_t)dm.dmPosition.x;
        geometry.y = (int32_t)dm.dmPosition.y;
        geometry.pixel_width = (uint32_t)dm.dmPelsWidth;
        geometry.pixel_height = (uint32_t)dm.dmPelsHeight;
        geometry.scale = scale;
        geometry.refresh_hz = (double)dm.dmDisplayFrequency;
        fill_display_mode(&geometry, &entries[count++]);
    }
    config_paths_free(&config);

    // The main display is the one at the origin.
    size_t main_index = count;
    for (size_t i = 0; i < count; i++) {
        if (entries[i].x == 0 && entries[i].y == 0) {
            main_index = i;
            break;
        }
    }
    if (main_index < count && main_index != 0) {
        StDisplayMode primary = entries[main_index];
        for (size_t i = main_index; i > 0; i--) entries[i] = entries[i - 1];
        entries[0] = primary;
    }
    if (out && cap > 0) {
        size_t copy = count < cap ? count : cap;
        memcpy(out, entries, copy * sizeof(StDisplayMode));
    }
    free(entries);
    return count;
}

int32_t st_display_detach_stale(void) {
    win_ensure_dpi_awareness();
    VddTargetId target;
    if (!find_vdd_target(&target)) return 0;
    wchar_t gdi[32];
    uint32_t source_id = 0;
    if (!active_source_for_target(target, gdi, &source_id)) return 0;
    char name_utf8[128];
    size_t n = win_wide_to_utf8(gdi, win_wide_len(gdi, 32), (uint8_t *)name_utf8, sizeof(name_utf8) - 1);
    if (n >= sizeof(name_utf8)) n = sizeof(name_utf8) - 1;
    name_utf8[n] = 0;

    HANDLE mutex = OpenMutexW(SYNCHRONIZE, FALSE, OWNER_MUTEX);
    if (mutex) {
        CloseHandle(mutex);
        win_log("[vdd] virtual display %s is attached by another running engine; leaving it", name_utf8);
        return 0;
    }
    DetachOutcome outcome = detach_target(target);
    switch (outcome) {
        case DETACH_DETACHED:
            win_log("[vdd] detached stale virtual display %s left by a previous run", name_utf8);
            return 1;
        case DETACH_ONLY_DISPLAY:
            win_log("[vdd] stale virtual display %s is the only active display; not detaching", name_utf8);
            return 1;
        case DETACH_NOT_ACTIVE:
            return 0;
        case DETACH_FAILED:
        default:
            win_log("[vdd] could not detach stale virtual display %s", name_utf8);
            return 1;
    }
}

// ---- Watchdog process ----------------------------------------------------------------------

static bool parse_u32_token(const char **cursor, uint32_t *out) {
    const char *p = *cursor;
    while (*p == ' ' || *p == '\t') p++;
    if (*p < '0' || *p > '9') return false;
    uint64_t value = 0;
    while (*p >= '0' && *p <= '9') {
        value = value * 10 + (uint64_t)(*p - '0');
        if (value > 0xffffffffu) return false;
        p++;
    }
    if (*p != 0 && *p != ' ' && *p != '\t') return false;
    *out = (uint32_t)value;
    *cursor = p;
    return true;
}

static bool parse_i32_token(const char **cursor, int32_t *out) {
    const char *p = *cursor;
    while (*p == ' ' || *p == '\t') p++;
    bool negative = false;
    if (*p == '-') {
        negative = true;
        p++;
    } else if (*p == '+') {
        p++;
    }
    if (*p < '0' || *p > '9') return false;
    uint64_t value = 0;
    while (*p >= '0' && *p <= '9') {
        value = value * 10 + (uint64_t)(*p - '0');
        if (value > 2147483648ULL) return false;
        p++;
    }
    if (*p != 0 && *p != ' ' && *p != '\t') return false;
    if (negative) {
        if (value > 2147483648ULL) return false;
        *out = value == 2147483648ULL ? INT32_MIN : -(int32_t)value;
    } else {
        if (value > 2147483647ULL) return false;
        *out = (int32_t)value;
    }
    *cursor = p;
    return true;
}

void st_display_watchdog(const uint8_t *arguments, size_t len) {
    win_ensure_dpi_awareness();
    if (!arguments && len > 0) {
        win_log("[watchdog] missing arguments");
        return;
    }
    char *text = (char *)malloc(len + 1);
    if (!text) {
        win_log("[watchdog] out of memory reading arguments");
        return;
    }
    if (len) memcpy(text, arguments, len);
    text[len] = 0;
    const char *cursor = text;
    while (*cursor == ' ' || *cursor == '\t') cursor++;
    if (strncmp(cursor, "--watchdog-detach", 17) == 0 &&
        (cursor[17] == 0 || cursor[17] == ' ' || cursor[17] == '\t')) {
        cursor += 17;
    }
    uint32_t parent_pid = 0;
    uint32_t luid_low = 0;
    int32_t luid_high = 0;
    uint32_t target_id = 0;
    if (!parse_u32_token(&cursor, &parent_pid) || !parse_u32_token(&cursor, &luid_low) ||
        !parse_i32_token(&cursor, &luid_high) || !parse_u32_token(&cursor, &target_id)) {
        win_log("[watchdog] invalid arguments");
        free(text);
        return;
    }
    while (*cursor == ' ' || *cursor == '\t') cursor++;
    const char *event_start = cursor;
    size_t event_len = strlen(event_start);
    while (event_len > 0 && (event_start[event_len - 1] == ' ' || event_start[event_len - 1] == '\t' ||
                             event_start[event_len - 1] == '\r' || event_start[event_len - 1] == '\n')) {
        event_len--;
    }
    if (event_len == 0) {
        win_log("[watchdog] missing disarm event name");
        free(text);
        return;
    }
    DWORD conv_err = 0;
    wchar_t *event_wide = win_utf8_to_wide((const uint8_t *)event_start, event_len, &conv_err);
    free(text);
    if (!event_wide) {
        win_log("[watchdog] invalid disarm event name (%lu)", (unsigned long)conv_err);
        return;
    }

    HANDLE parent = OpenProcess(SYNCHRONIZE, FALSE, parent_pid);
    if (!parent) {
        DWORD error = GetLastError();
        win_log("[watchdog] OpenProcess(%lu) failed (%lu); detaching VDD target %lu",
            (unsigned long)parent_pid, (unsigned long)error, (unsigned long)target_id);
        detach_target_by_id(luid_low, luid_high, target_id);
        free(event_wide);
        return;
    }
    HANDLE disarm = OpenEventW(SYNCHRONIZE, FALSE, event_wide);
    if (!disarm) {
        win_log("[watchdog] OpenEventW failed (%lu)", (unsigned long)GetLastError());
    }
    free(event_wide);

    HANDLE handles[2];
    handles[0] = parent;
    handles[1] = disarm;
    DWORD count = disarm ? 2 : 1;
    DWORD wait = WaitForMultipleObjects(count, handles, FALSE, INFINITE);
    if (disarm) CloseHandle(disarm);
    CloseHandle(parent);
    if (wait == WAIT_OBJECT_0) {
        win_log("[watchdog] parent pid %lu exited unexpectedly; detaching VDD target %lu",
            (unsigned long)parent_pid, (unsigned long)target_id);
        detach_target_by_id(luid_low, luid_high, target_id);
    } else if (wait == WAIT_FAILED) {
        win_log("[watchdog] WaitForMultipleObjects failed (%lu)", (unsigned long)GetLastError());
    }
}

bool win_display_device_name(StHandle handle, wchar_t out[32]) {
    Display *display = (Display *)(uintptr_t)handle;
    if (!display || !out) return false;
    EnterCriticalSection(&display->lock);
    bool ok = display->has_geom && display->geom.device_name[0] != 0;
    if (ok) copy_wide32(out, display->geom.device_name);
    LeaveCriticalSection(&display->lock);
    return ok;
}

bool win_display_adapter(ComPtr<IDXGIAdapter1> &out) {
    std::lock_guard<std::mutex> lock(g_display_adapter_mutex);
    if (!g_display_adapter) return false;
    out = g_display_adapter;
    return true;
}
