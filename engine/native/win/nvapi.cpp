// NVIDIA DRS profile tuning for this executable: Prefer Maximum Performance.
// IDs: NVIDIA/nvapi nvapi_interface.h; layouts: nvapi.h NVDRS_* and NvApiDriverSettings.h (R620).
#include "win.h"
#include "win_internal.h"

#include <cstddef>
#include <cwchar>
#include <memory>

namespace {

using NvApiStatus = int32_t;
using NvU16 = uint16_t;
using NvU32 = uint32_t;
using NvU64 = uint64_t;
using NvF32 = float;

constexpr NvU32 kMaxUnicodeChars = 2048;
constexpr NvU32 kMaxBinaryData = 4096;

struct NvDrsSessionHandle__ { int unused; };
struct NvDrsProfileHandle__ { int unused; };
using NvDRSSessionHandle = NvDrsSessionHandle__ *;
using NvDRSProfileHandle = NvDrsProfileHandle__ *;

struct NvDrsBinarySetting {
    NvU32 valueLength;
    uint8_t valueData[kMaxBinaryData];
};

#pragma pack(push, 4)
struct NvDrsSetting {
    NvU32 version;
    NvU16 settingName[kMaxUnicodeChars];
    NvU32 settingId;
    NvU32 settingType;
    NvU32 settingLocation;
    NvU32 isCurrentPredefined;
    NvU32 isPredefinedValid;
    union {
        NvU32 u32PredefinedValue;
        NvDrsBinarySetting binaryPredefinedValue;
        NvU16 wszPredefinedValue[kMaxUnicodeChars];
        NvU64 u64PredefinedValue;
        NvF32 f32PredefinedValue;
    } predefined;
    union {
        NvU32 u32CurrentValue;
        NvDrsBinarySetting binaryCurrentValue;
        NvU16 wszCurrentValue[kMaxUnicodeChars];
        NvU64 u64CurrentValue;
        NvF32 f32CurrentValue;
    } current;
};
#pragma pack(pop)

struct NvDrsProfile {
    NvU32 version;
    NvU16 profileName[kMaxUnicodeChars];
    NvU32 gpuSupport;
    NvU32 isPredefined;
    NvU32 numOfApps;
    NvU32 numOfSettings;
};

struct NvDrsApplication {
    NvU32 version;
    NvU32 isPredefined;
    NvU16 appName[kMaxUnicodeChars];
    NvU16 userFriendlyName[kMaxUnicodeChars];
    NvU16 launcher[kMaxUnicodeChars];
    NvU16 fileInFolder[kMaxUnicodeChars];
    NvU32 flags;
    NvU16 commandLine[kMaxUnicodeChars];
};

static_assert(sizeof(NvDrsBinarySetting) == 4100, "NVDRS_BINARY_SETTING layout");
static_assert(sizeof(NvDrsSetting) == 12320, "NVDRS_SETTING_V1 layout");
static_assert(offsetof(NvDrsSetting, settingId) == 4100, "NVDRS_SETTING_V1 settingId offset");
static_assert(offsetof(NvDrsSetting, current) == 8220, "NVDRS_SETTING_V1 current value offset");
static_assert(sizeof(NvDrsProfile) == 4116, "NVDRS_PROFILE_V1 layout");
static_assert(sizeof(NvDrsApplication) == 20492, "NVDRS_APPLICATION_V4 layout");

constexpr NvU32 MakeVersion(size_t size, NvU32 version) {
    return static_cast<NvU32>(size) | (version << 16);
}

constexpr NvU32 kNvApiInitialize = 0x0150e828u;
constexpr NvU32 kNvApiUnload = 0xd22bdd7eu;
constexpr NvU32 kNvDrsCreateSession = 0x0694d52eu;
constexpr NvU32 kNvDrsDestroySession = 0xdad9cff8u;
constexpr NvU32 kNvDrsLoadSettings = 0x375dbd6bu;
constexpr NvU32 kNvDrsSaveSettings = 0xfcbc7e14u;
constexpr NvU32 kNvDrsCreateProfile = 0xcc176068u;
constexpr NvU32 kNvDrsFindProfileByName = 0x7e4a9a0bu;
constexpr NvU32 kNvDrsCreateApplication = 0x4347a9deu;
constexpr NvU32 kNvDrsGetApplicationInfo = 0xed1f8c69u;
constexpr NvU32 kNvDrsFindApplicationByName = 0xeee566b2u;
constexpr NvU32 kNvDrsSetSetting = 0x577dd202u;
constexpr NvU32 kNvDrsGetSetting = 0x73bf8338u;
constexpr NvU32 kNvDrsDeleteProfile = 0x17093206u;
constexpr NvU32 kNvDrsEnumApplications = 0x7fa2173au;

constexpr NvU32 kPreferredPstateId = 0x1057eb71u;
constexpr NvU32 kPreferredPstatePreferMax = 1u;
constexpr NvU32 kNvDrsDwordType = 0u;
constexpr NvU32 kNvDrsCurrentProfileLocation = 0u;

constexpr NvApiStatus kNvApiOk = 0;
constexpr NvApiStatus kNvApiNvidiaDeviceNotFound = -6;
constexpr NvApiStatus kNvApiLibraryNotFound = -2;
constexpr NvApiStatus kNvApiSettingNotFound = -160;
constexpr NvApiStatus kNvApiProfileNotFound = -163;
constexpr NvApiStatus kNvApiExecutableNotFound = -166;
constexpr NvApiStatus kNvApiExecutableAlreadyInUse = -167;
constexpr NvApiStatus kNvApiExecutablePathIsAmbiguous = -182;

using NvAPI_QueryInterface_t = void *(__cdecl *)(NvU32);
using NvAPI_Initialize_t = NvApiStatus(__cdecl *)();
using NvAPI_Unload_t = NvApiStatus(__cdecl *)();
using NvAPI_DRS_CreateSession_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle *);
using NvAPI_DRS_DestroySession_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle);
using NvAPI_DRS_LoadSettings_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle);
using NvAPI_DRS_SaveSettings_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle);
using NvAPI_DRS_CreateProfile_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle, NvDrsProfile *, NvDRSProfileHandle *);
using NvAPI_DRS_FindProfileByName_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle, const NvU16 *, NvDRSProfileHandle *);
using NvAPI_DRS_CreateApplication_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle, NvDRSProfileHandle,
                                                              NvDrsApplication *);
using NvAPI_DRS_GetApplicationInfo_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle, NvDRSProfileHandle,
                                                               const NvU16 *, NvDrsApplication *);
using NvAPI_DRS_FindApplicationByName_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle, const NvU16 *,
                                                                 NvDRSProfileHandle *, NvDrsApplication *);
using NvAPI_DRS_SetSetting_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle, NvDRSProfileHandle, NvDrsSetting *);
using NvAPI_DRS_GetSetting_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle, NvDRSProfileHandle, NvU32,
                                                       NvDrsSetting *);
using NvAPI_DRS_DeleteProfile_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle, NvDRSProfileHandle);
using NvAPI_DRS_EnumApplications_t = NvApiStatus(__cdecl *)(NvDRSSessionHandle, NvDRSProfileHandle, NvU32,
                                                              NvU32 *, NvDrsApplication *);

struct NvApi {
    HMODULE module = nullptr;
    NvAPI_QueryInterface_t query = nullptr;
    NvAPI_Initialize_t initialize = nullptr;
    NvAPI_Unload_t unload = nullptr;
    NvAPI_DRS_CreateSession_t createSession = nullptr;
    NvAPI_DRS_DestroySession_t destroySession = nullptr;
    NvAPI_DRS_LoadSettings_t loadSettings = nullptr;
    NvAPI_DRS_SaveSettings_t saveSettings = nullptr;
    NvAPI_DRS_CreateProfile_t createProfile = nullptr;
    NvAPI_DRS_FindProfileByName_t findProfileByName = nullptr;
    NvAPI_DRS_CreateApplication_t createApplication = nullptr;
    NvAPI_DRS_GetApplicationInfo_t getApplicationInfo = nullptr;
    NvAPI_DRS_FindApplicationByName_t findApplicationByName = nullptr;
    NvAPI_DRS_SetSetting_t setSetting = nullptr;
    NvAPI_DRS_GetSetting_t getSetting = nullptr;
    NvAPI_DRS_DeleteProfile_t deleteProfile = nullptr;
    NvAPI_DRS_EnumApplications_t enumApplications = nullptr;

    template <typename T>
    bool resolve(NvU32 id, T &out) {
        out = reinterpret_cast<T>(query(id));
        return out != nullptr;
    }

    bool load() {
        module = LoadLibraryExW(L"nvapi64.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
        if (!module) return false;
        query = reinterpret_cast<NvAPI_QueryInterface_t>(GetProcAddress(module, "nvapi_QueryInterface"));
        if (!query) return false;
        bool ok = resolve(kNvApiInitialize, initialize) && resolve(kNvApiUnload, unload) &&
            resolve(kNvDrsCreateSession, createSession) &&
            resolve(kNvDrsDestroySession, destroySession) &&
            resolve(kNvDrsLoadSettings, loadSettings) &&
            resolve(kNvDrsSaveSettings, saveSettings) &&
            resolve(kNvDrsCreateProfile, createProfile) &&
            resolve(kNvDrsFindProfileByName, findProfileByName) &&
            resolve(kNvDrsCreateApplication, createApplication) &&
            resolve(kNvDrsGetApplicationInfo, getApplicationInfo) &&
            resolve(kNvDrsFindApplicationByName, findApplicationByName) &&
            resolve(kNvDrsSetSetting, setSetting) &&
            resolve(kNvDrsGetSetting, getSetting);
        if (!ok) return false;
        resolve(kNvDrsDeleteProfile, deleteProfile);
        resolve(kNvDrsEnumApplications, enumApplications);
        return true;
    }

    ~NvApi() {
        if (module) FreeLibrary(module);
    }
};

void clear_unicode(NvU16 *target) {
    memset(target, 0, kMaxUnicodeChars * sizeof(NvU16));
}

bool profile_disabled() {
    char value[8] = {};
    DWORD len = GetEnvironmentVariableA("SIDETAB_NO_GPU_PROFILE", value, sizeof(value));
    return len == 1 && value[0] == '1';
}

void set_unicode(NvU16 *target, const wchar_t *text) {
    clear_unicode(target);
    size_t i = 0;
    while (i + 1 < kMaxUnicodeChars && text[i] != 0) {
        target[i] = static_cast<NvU16>(text[i]);
        i++;
    }
}

bool unicode_equals_wide(const NvU16 *unicode, const wchar_t *wide) {
    size_t i = 0;
    while (i < kMaxUnicodeChars && wide[i] != 0) {
        if (unicode[i] != static_cast<NvU16>(wide[i])) return false;
        i++;
    }
    return i < kMaxUnicodeChars && unicode[i] == 0 && wide[i] == 0;
}

void log_profile_created(const wchar_t *exe_name) {
    uint8_t utf8[512];
    size_t len = win_wide_to_utf8(exe_name, win_wide_len(exe_name, 512), utf8, sizeof(utf8));
    if (len >= sizeof(utf8)) len = sizeof(utf8) - 1;
    win_log("[nvapi] created DRS profile \"Sidetab Engine\" for %.*s (power management mode: Prefer Maximum Performance)",
            static_cast<int>(len), reinterpret_cast<const char *>(utf8));
}

bool executable_name(wchar_t *name, size_t cap) {
    wchar_t path[4096];
    DWORD len = GetModuleFileNameW(nullptr, path, static_cast<DWORD>(sizeof(path) / sizeof(path[0])));
    if (len == 0 || len >= sizeof(path) / sizeof(path[0])) return false;
    const wchar_t *base = path;
    for (DWORD i = 0; i < len; ++i) {
        if (path[i] == L'\\' || path[i] == L'/') base = path + i + 1;
    }
    size_t nameLen = static_cast<size_t>(path + len - base);
    if (nameLen == 0 || nameLen >= cap) return false;
    memcpy(name, base, (nameLen + 1) * sizeof(wchar_t));
    return true;
}

void tune_profile(NvApi &api, NvDRSSessionHandle session, const wchar_t *exe_name,
                  const wchar_t *profile_name) {
    NvU16 profileName[kMaxUnicodeChars];
    NvU16 appName[kMaxUnicodeChars];
    set_unicode(profileName, profile_name);
    set_unicode(appName, exe_name);

    NvDRSProfileHandle profile = nullptr;
    NvApiStatus status = api.findProfileByName(session, profileName, &profile);
    bool profile_found = status == kNvApiOk;
    if (!profile_found && status != kNvApiProfileNotFound) {
        win_log("[nvapi] FindProfileByName failed: %d", static_cast<int>(status));
        return;
    }

    bool settingAlreadyMax = false;
    if (profile_found) {
        NvDrsSetting existing{};
        existing.version = MakeVersion(sizeof(NvDrsSetting), 1);
        status = api.getSetting(session, profile, kPreferredPstateId, &existing);
        if (status == kNvApiOk) {
            if (existing.settingType == kNvDrsDwordType &&
                existing.current.u32CurrentValue == kPreferredPstatePreferMax) {
                settingAlreadyMax = true;
            } else {
                // The user or an administrator chose another value: leave it untouched.
                return;
            }
        } else if (status != kNvApiSettingNotFound) {
            win_log("[nvapi] GetSetting failed: %d", static_cast<int>(status));
            return;
        }
    }

    bool app_in_profile = false;
    bool app_in_other_profile = false;
    if (profile_found) {
        auto existingApp = std::make_unique<NvDrsApplication>();
        existingApp->version = MakeVersion(sizeof(NvDrsApplication), 4);
        status = api.getApplicationInfo(session, profile, appName, existingApp.get());
        if (status == kNvApiOk) {
            app_in_profile = true;
        } else if (status != kNvApiExecutableNotFound) {
            // Fall through to the global lookup only when this profile has no entry for us.
            auto foundApp = std::make_unique<NvDrsApplication>();
            foundApp->version = MakeVersion(sizeof(NvDrsApplication), 4);
            NvDRSProfileHandle foundProfile = nullptr;
            NvApiStatus found = api.findApplicationByName(session, appName, &foundProfile, foundApp.get());
            if (found == kNvApiOk) {
                if (foundProfile == profile) {
                    app_in_profile = true;
                } else {
                    app_in_other_profile = true;
                }
            } else if (found == kNvApiExecutableNotFound || found == kNvApiProfileNotFound) {
                (void)0;
            } else if (found == kNvApiExecutablePathIsAmbiguous) {
                app_in_other_profile = true;
            } else {
                win_log("[nvapi] FindApplicationByName failed: %d", static_cast<int>(found));
                return;
            }
        }
    } else {
        auto foundApp = std::make_unique<NvDrsApplication>();
        foundApp->version = MakeVersion(sizeof(NvDrsApplication), 4);
        NvDRSProfileHandle foundProfile = nullptr;
        NvApiStatus found = api.findApplicationByName(session, appName, &foundProfile, foundApp.get());
        if (found == kNvApiOk) {
            app_in_other_profile = true;
        } else if (found == kNvApiExecutableNotFound || found == kNvApiProfileNotFound) {
            (void)0;
        } else if (found == kNvApiExecutablePathIsAmbiguous) {
            app_in_other_profile = true;
        } else {
            win_log("[nvapi] FindApplicationByName failed: %d", static_cast<int>(found));
            return;
        }
    }

    if (app_in_other_profile) return;

    bool changed = false;
    bool profile_created = false;
    if (!profile_found) {
        auto createdProfile = std::make_unique<NvDrsProfile>();
        createdProfile->version = MakeVersion(sizeof(NvDrsProfile), 1);
        set_unicode(createdProfile->profileName, profile_name);
        status = api.createProfile(session, createdProfile.get(), &profile);
        if (status != kNvApiOk || !profile) {
            win_log("[nvapi] CreateProfile failed: %d", static_cast<int>(status));
            return;
        }
        profile_found = true;
        changed = true;
        profile_created = true;
    }

    if (!app_in_profile) {
        auto createdApp = std::make_unique<NvDrsApplication>();
        createdApp->version = MakeVersion(sizeof(NvDrsApplication), 4);
        set_unicode(createdApp->appName, exe_name);
        status = api.createApplication(session, profile, createdApp.get());
        if (status == kNvApiExecutableAlreadyInUse) return;
        if (status != kNvApiOk) {
            win_log("[nvapi] CreateApplication failed: %d", static_cast<int>(status));
            return;
        }
        app_in_profile = true;
        changed = true;
    }

    if (!settingAlreadyMax) {
        NvDrsSetting setting{};
        setting.version = MakeVersion(sizeof(NvDrsSetting), 1);
        setting.settingId = kPreferredPstateId;
        setting.settingType = kNvDrsDwordType;
        setting.settingLocation = kNvDrsCurrentProfileLocation;
        setting.current.u32CurrentValue = kPreferredPstatePreferMax;
        status = api.setSetting(session, profile, &setting);
        if (status != kNvApiOk) {
            win_log("[nvapi] SetSetting failed: %d", static_cast<int>(status));
            return;
        }
        changed = true;
    }

    if (changed) {
        status = api.saveSettings(session);
        if (status != kNvApiOk) {
            win_log("[nvapi] SaveSettings failed: %d", static_cast<int>(status));
        } else if (profile_created) {
            log_profile_created(exe_name);
        }
    }
}

void remove_our_profile(NvApi &api, NvDRSSessionHandle session, const wchar_t *exe_name,
                        const wchar_t *profile_name) {
    if (!api.deleteProfile || !api.enumApplications) return;
    NvU16 profileName[kMaxUnicodeChars];
    set_unicode(profileName, profile_name);
    NvDRSProfileHandle profile = nullptr;
    NvApiStatus status = api.findProfileByName(session, profileName, &profile);
    if (status == kNvApiProfileNotFound) return;
    if (status != kNvApiOk || !profile) {
        win_log("[nvapi] FindProfileByName failed: %d", static_cast<int>(status));
        return;
    }
    NvDrsSetting setting{};
    setting.version = MakeVersion(sizeof(NvDrsSetting), 1);
    status = api.getSetting(session, profile, kPreferredPstateId, &setting);
    if (status != kNvApiOk || setting.settingType != kNvDrsDwordType ||
        setting.current.u32CurrentValue != kPreferredPstatePreferMax) {
        // The profile is not ours or the user changed its value: leave it untouched.
        return;
    }
    std::unique_ptr<NvDrsApplication[]> apps(new NvDrsApplication[2]());
    apps[0].version = MakeVersion(sizeof(NvDrsApplication), 4);
    apps[1].version = MakeVersion(sizeof(NvDrsApplication), 4);
    NvU32 count = 2;
    status = api.enumApplications(session, profile, 0, &count, apps.get());
    if (status != kNvApiOk || count != 1 || !unicode_equals_wide(apps[0].appName, exe_name)) return;
    status = api.deleteProfile(session, profile);
    if (status != kNvApiOk) {
        win_log("[nvapi] DeleteProfile failed: %d", static_cast<int>(status));
        return;
    }
    status = api.saveSettings(session);
    if (status != kNvApiOk) {
        win_log("[nvapi] SaveSettings after DeleteProfile failed: %d", static_cast<int>(status));
        return;
    }
    win_log("[nvapi] removed DRS profile \"Sidetab Engine\"");
}

}  // namespace

void win_nvapi_drs_apply(void) {
    if (profile_disabled()) {
        win_log("[nvapi] skipped: SIDETAB_NO_GPU_PROFILE=1");
        return;
    }
    wchar_t exe_name[512];
    if (!executable_name(exe_name, sizeof(exe_name) / sizeof(exe_name[0]))) return;
    NvApi api;
    if (!api.load()) return;
    NvApiStatus status = api.initialize();
    if (status != kNvApiOk) {
        if (status != kNvApiNvidiaDeviceNotFound && status != kNvApiLibraryNotFound) {
            win_log("[nvapi] Initialize failed: %d", static_cast<int>(status));
        }
        return;
    }
    NvDRSSessionHandle session = nullptr;
    status = api.createSession(&session);
    if (status != kNvApiOk || !session) {
        if (status != kNvApiNvidiaDeviceNotFound && status != kNvApiLibraryNotFound &&
            status != kNvApiProfileNotFound) {
            win_log("[nvapi] CreateSession failed: %d", static_cast<int>(status));
        }
        api.unload();
        return;
    }
    status = api.loadSettings(session);
    if (status == kNvApiOk) {
        tune_profile(api, session, exe_name, L"Sidetab Engine");
    } else if (status != kNvApiNvidiaDeviceNotFound) {
        win_log("[nvapi] LoadSettings failed: %d", static_cast<int>(status));
    }
    api.destroySession(session);
    api.unload();
}

void st_remove_gpu_profile(void) {
    if (profile_disabled()) {
        win_log("[nvapi] removal skipped: SIDETAB_NO_GPU_PROFILE=1");
        return;
    }
    wchar_t exe_name[512];
    if (!executable_name(exe_name, sizeof(exe_name) / sizeof(exe_name[0]))) return;
    NvApi api;
    if (!api.load()) return;
    NvApiStatus status = api.initialize();
    if (status != kNvApiOk) {
        if (status != kNvApiNvidiaDeviceNotFound && status != kNvApiLibraryNotFound) {
            win_log("[nvapi] Initialize failed: %d", static_cast<int>(status));
        }
        return;
    }
    NvDRSSessionHandle session = nullptr;
    status = api.createSession(&session);
    if (status != kNvApiOk || !session) {
        if (status != kNvApiNvidiaDeviceNotFound && status != kNvApiLibraryNotFound &&
            status != kNvApiProfileNotFound) {
            win_log("[nvapi] CreateSession failed: %d", static_cast<int>(status));
        }
        api.unload();
        return;
    }
    status = api.loadSettings(session);
    if (status == kNvApiOk) {
        remove_our_profile(api, session, exe_name, L"Sidetab Engine");
    } else if (status != kNvApiNvidiaDeviceNotFound) {
        win_log("[nvapi] LoadSettings failed: %d", static_cast<int>(status));
    }
    api.destroySession(session);
    api.unload();
}
