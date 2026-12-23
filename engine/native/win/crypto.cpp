// Cryptography through Windows CNG (BCrypt / NCrypt).
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <bcrypt.h>
#include <ncrypt.h>

#include "../platform.h"
#include "win.h"
#include "win_internal.h"

#ifndef BCRYPT_KEY_VALIDATION_REGENERATE
#define BCRYPT_KEY_VALIDATION_REGENERATE 0x00000020
#endif

static bool nt_ok(LONG status) {
    return status >= 0;
}

static void log_status(const char *what, LONG status) {
    win_log("[crypto] %s failed (0x%08lX)", what, (unsigned long)(uint32_t)status);
}

int32_t st_random(uint8_t *out, size_t len) {
    if (!out && len > 0) {
        win_log("[crypto] random requires an output buffer");
        return 0;
    }
    size_t offset = 0;
    while (offset < len) {
        size_t remaining = len - offset;
        ULONG chunk = remaining > 0xffffffffu ? 0xffffffffu : (ULONG)remaining;
        NTSTATUS status = BCryptGenRandom(NULL, out + offset, chunk, BCRYPT_USE_SYSTEM_PREFERRED_RNG);
        if (!nt_ok(status)) {
            log_status("BCryptGenRandom", status);
            return 0;
        }
        offset += chunk;
    }
    return 1;
}

// ---- P-256 ---------------------------------------------------------------------------------

static void store_public_sec1(uint8_t public_key[65], const uint8_t x[32], const uint8_t y[32]) {
    public_key[0] = 0x04;
    memcpy(public_key + 1, x, 32);
    memcpy(public_key + 33, y, 32);
}

static bool export_public_xy(BCRYPT_KEY_HANDLE key, uint8_t x[32], uint8_t y[32]) {
    uint8_t blob[128];
    ULONG needed = 0;
    NTSTATUS status = BCryptExportKey(key, NULL, BCRYPT_ECCPUBLIC_BLOB, blob, sizeof(blob), &needed, 0);
    if (!nt_ok(status) || needed != 72) {
        if (!nt_ok(status)) log_status("BCryptExportKey(public)", status);
        return false;
    }
    const BCRYPT_ECCKEY_BLOB *header = (const BCRYPT_ECCKEY_BLOB *)blob;
    if (header->cbKey != 32 ||
        (header->dwMagic != BCRYPT_ECDH_PUBLIC_P256_MAGIC && header->dwMagic != BCRYPT_ECDSA_PUBLIC_P256_MAGIC)) {
        win_log("[crypto] exported public key has unexpected header 0x%08lX/%lu",
            (unsigned long)header->dwMagic, (unsigned long)header->cbKey);
        return false;
    }
    memcpy(x, blob + 8, 32);
    memcpy(y, blob + 40, 32);
    bool nonzero = false;
    for (int i = 0; i < 32; i++) {
        if (x[i] || y[i]) {
            nonzero = true;
            break;
        }
    }
    if (!nonzero) return false;
    return true;
}

struct NcryptApi {
    HMODULE module = NULL;
    SECURITY_STATUS (WINAPI *open_provider)(NCRYPT_PROV_HANDLE *, LPCWSTR, DWORD) = NULL;
    SECURITY_STATUS (WINAPI *import_key)(NCRYPT_PROV_HANDLE, NCRYPT_KEY_HANDLE, LPCWSTR,
        NCryptBufferDesc *, NCRYPT_KEY_HANDLE *, PBYTE, DWORD, DWORD) = NULL;
    SECURITY_STATUS (WINAPI *export_key)(NCRYPT_KEY_HANDLE, NCRYPT_KEY_HANDLE, LPCWSTR,
        NCryptBufferDesc *, PBYTE, DWORD, DWORD *, DWORD) = NULL;
    SECURITY_STATUS (WINAPI *free_object)(NCRYPT_HANDLE) = NULL;
};

static NcryptApi &ncrypt_api() {
    static NcryptApi api;
    static INIT_ONCE once = INIT_ONCE_STATIC_INIT;
    InitOnceExecuteOnce(&once, [](PINIT_ONCE, PVOID, PVOID *) -> BOOL {
        api.module = LoadLibraryW(L"ncrypt.dll");
        if (api.module) {
            api.open_provider = reinterpret_cast<decltype(api.open_provider)>(
                GetProcAddress(api.module, "NCryptOpenStorageProvider"));
            api.import_key = reinterpret_cast<decltype(api.import_key)>(
                GetProcAddress(api.module, "NCryptImportKey"));
            api.export_key = reinterpret_cast<decltype(api.export_key)>(
                GetProcAddress(api.module, "NCryptExportKey"));
            api.free_object = reinterpret_cast<decltype(api.free_object)>(
                GetProcAddress(api.module, "NCryptFreeObject"));
        }
        return TRUE;
    }, NULL, NULL);
    return api;
}

// Imports a raw 32-byte scalar through PKCS#8; ECPrivateKey omits the optional public key, so
// CNG derives the point from the private scalar.
static bool public_from_pkcs8(const uint8_t scalar[32], uint8_t x[32], uint8_t y[32], LONG *why) {
    static const uint8_t prefix[] = {
        0x30, 0x4d,                   // SEQUENCE PrivateKeyInfo
        0x02, 0x01, 0x00,             // version 0
        0x30, 0x13,                   // AlgorithmIdentifier
        0x06, 0x07, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x02, 0x01,  // id-ecPublicKey
        0x06, 0x08, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x03, 0x01, 0x07,  // prime256v1
        0x04, 0x33,                   // OCTET STRING ECPrivateKey
        0x30, 0x31,                   // SEQUENCE
        0x02, 0x01, 0x01,             // version 1
        0x04, 0x20                    // OCTET STRING privateKey
    };
    uint8_t blob[sizeof(prefix) + 32 + 12];
    size_t at = 0;
    memcpy(blob + at, prefix, sizeof(prefix));
    at += sizeof(prefix);
    memcpy(blob + at, scalar, 32);
    at += 32;
    static const uint8_t parameters[] = {
        0xa0, 0x0a, 0x06, 0x08, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x03, 0x01, 0x07
    };
    memcpy(blob + at, parameters, sizeof(parameters));
    at += sizeof(parameters);
    if (at != sizeof(blob)) {
        SecureZeroMemory(blob, sizeof(blob));
        return false;
    }

    NCRYPT_PROV_HANDLE provider = 0;
    NCRYPT_KEY_HANDLE key = 0;
    bool ok = false;
    NcryptApi &ncrypt = ncrypt_api();
    if (!ncrypt.module || !ncrypt.open_provider || !ncrypt.import_key || !ncrypt.export_key || !ncrypt.free_object) {
        SecureZeroMemory(blob, sizeof(blob));
        return false;
    }
    SECURITY_STATUS status = ncrypt.open_provider(&provider, L"Microsoft Software Key Storage Provider", 0);
    if (status == 0) {
        status = ncrypt.import_key(provider, 0, NCRYPT_PKCS8_PRIVATE_KEY_BLOB, NULL, &key, blob, (DWORD)sizeof(blob), 0);
        if (status == 0) {
            uint8_t public_blob[128];
            DWORD needed = 0;
            status = ncrypt.export_key(key, 0, BCRYPT_ECCPUBLIC_BLOB, NULL, public_blob, sizeof(public_blob), &needed, 0);
            if (status == 0 && needed == 72) {
                const BCRYPT_ECCKEY_BLOB *header = (const BCRYPT_ECCKEY_BLOB *)public_blob;
                if (header->cbKey == 32 &&
                    (header->dwMagic == BCRYPT_ECDH_PUBLIC_P256_MAGIC ||
                     header->dwMagic == BCRYPT_ECDSA_PUBLIC_P256_MAGIC)) {
                    memcpy(x, public_blob + 8, 32);
                    memcpy(y, public_blob + 40, 32);
                    ok = true;
                } else {
                    status = NTE_BAD_DATA;
                }
            } else if (status == 0) {
                status = NTE_BAD_DATA;
            }
            SecureZeroMemory(public_blob, sizeof(public_blob));
        }
        if (key) ncrypt.free_object(key);
        if (provider) ncrypt.free_object(provider);
    }
    if (!ok && why) *why = status;
    SecureZeroMemory(blob, sizeof(blob));
    return ok;
}

// Last-resort import paths; a Windows build that accepts the legacy blob with regenerated or
// unvalidated public coordinates also yields the correct point after export.
static bool public_from_legacy_blob(const uint8_t scalar[32], uint8_t x[32], uint8_t y[32], ULONG flags,
                                    LONG *why) {
    uint8_t blob[104];
    memset(blob, 0, sizeof(blob));
    BCRYPT_ECCKEY_BLOB *header = (BCRYPT_ECCKEY_BLOB *)blob;
    header->dwMagic = BCRYPT_ECDH_PRIVATE_P256_MAGIC;
    header->cbKey = 32;
    // X and Y are left zero; d is the last 32 bytes.
    memcpy(blob + 72, scalar, 32);

    BCRYPT_ALG_HANDLE alg = NULL;
    BCRYPT_KEY_HANDLE key = NULL;
    bool ok = false;
    NTSTATUS status = BCryptOpenAlgorithmProvider(&alg, BCRYPT_ECDH_P256_ALGORITHM, NULL, 0);
    if (nt_ok(status)) {
        status = BCryptImportKeyPair(alg, NULL, BCRYPT_ECCPRIVATE_BLOB, &key, blob, (ULONG)sizeof(blob), flags);
        if (nt_ok(status)) {
            ok = export_public_xy(key, x, y);
            if (!ok) status = NTE_BAD_DATA;
            BCryptDestroyKey(key);
        }
        BCryptCloseAlgorithmProvider(alg, 0);
    }
    if (!ok && why) *why = status;
    SecureZeroMemory(blob, sizeof(blob));
    return ok;
}

static thread_local bool g_public_valid = false;
static thread_local uint8_t g_public_scalar[32];
static thread_local uint8_t g_public_x[32];
static thread_local uint8_t g_public_y[32];

static bool public_from_scalar(const uint8_t scalar[32], uint8_t x[32], uint8_t y[32]) {
    bool all_zero = true;
    for (int i = 0; i < 32; i++) {
        if (scalar[i]) {
            all_zero = false;
            break;
        }
    }
    if (all_zero) {
        win_log("[crypto] P-256 private scalar is zero");
        return false;
    }
    if (g_public_valid && memcmp(g_public_scalar, scalar, 32) == 0) {
        memcpy(x, g_public_x, 32);
        memcpy(y, g_public_y, 32);
        return true;
    }
    LONG why = 0;
    bool ok = public_from_legacy_blob(scalar, x, y, BCRYPT_KEY_VALIDATION_REGENERATE, &why);
    if (!ok) ok = public_from_pkcs8(scalar, x, y, &why);
    if (!ok) ok = public_from_legacy_blob(scalar, x, y, BCRYPT_NO_KEY_VALIDATION, &why);
    if (!ok) {
        win_log("[crypto] could not derive P-256 public key from the private scalar (0x%08lX)",
            (unsigned long)(uint32_t)why);
        return false;
    }
    memcpy(g_public_scalar, scalar, 32);
    memcpy(g_public_x, x, 32);
    memcpy(g_public_y, y, 32);
    g_public_valid = true;
    return true;
}

int32_t st_p256_generate(uint8_t *private_key, size_t private_len, uint8_t *public_key, size_t public_len) {
    if (!private_key || !public_key || private_len != 32 || public_len != 65) {
        win_log("[crypto] p256_generate requires 32-byte private and 65-byte public buffers");
        return 0;
    }
    BCRYPT_ALG_HANDLE alg = NULL;
    BCRYPT_KEY_HANDLE key = NULL;
    uint8_t blob[128];
    memset(blob, 0, sizeof(blob));
    ULONG needed = 0;
    int ok = 0;

    NTSTATUS status = BCryptOpenAlgorithmProvider(&alg, BCRYPT_ECDH_P256_ALGORITHM, NULL, 0);
    if (!nt_ok(status)) {
        log_status("BCryptOpenAlgorithmProvider(ECDH_P256)", status);
        goto cleanup;
    }
    status = BCryptGenerateKeyPair(alg, &key, 256, 0);
    if (!nt_ok(status)) {
        log_status("BCryptGenerateKeyPair", status);
        goto cleanup;
    }
    status = BCryptFinalizeKeyPair(key, 0);
    if (!nt_ok(status)) {
        log_status("BCryptFinalizeKeyPair", status);
        goto cleanup;
    }
    status = BCryptExportKey(key, NULL, BCRYPT_ECCPRIVATE_BLOB, blob, sizeof(blob), &needed, 0);
    if (!nt_ok(status) || needed < 104) {
        if (!nt_ok(status)) log_status("BCryptExportKey(private)", status);
        else win_log("[crypto] BCryptExportKey(private) returned %lu bytes", (unsigned long)needed);
        goto cleanup;
    }
    {
        const BCRYPT_ECCKEY_BLOB *header = (const BCRYPT_ECCKEY_BLOB *)blob;
        if (header->dwMagic != BCRYPT_ECDH_PRIVATE_P256_MAGIC || header->cbKey != 32) {
            win_log("[crypto] generated key has unexpected header 0x%08lX/%lu",
                (unsigned long)header->dwMagic, (unsigned long)header->cbKey);
            goto cleanup;
        }
        memcpy(private_key, blob + 72, 32);
        store_public_sec1(public_key, blob + 8, blob + 40);
        ok = 1;
    }

cleanup:
    if (key) BCryptDestroyKey(key);
    if (alg) BCryptCloseAlgorithmProvider(alg, 0);
    SecureZeroMemory(blob, sizeof(blob));
    if (!ok) {
        SecureZeroMemory(private_key, 32);
    }
    return ok;
}

int32_t st_p256_public(const uint8_t *private_key, size_t private_len, uint8_t *public_key, size_t public_len) {
    if (!private_key || !public_key || private_len != 32 || public_len != 65) {
        win_log("[crypto] p256_public requires 32-byte private and 65-byte public buffers");
        return 0;
    }
    uint8_t x[32], y[32];
    if (!public_from_scalar(private_key, x, y)) return 0;
    store_public_sec1(public_key, x, y);
    return 1;
}

int32_t st_p256_shared(const uint8_t *private_key, size_t private_len, const uint8_t *peer_public, size_t peer_len,
                       uint8_t *secret, size_t secret_len) {
    if (!private_key || !peer_public || !secret || private_len != 32 || peer_len != 65 || secret_len < 32) {
        win_log("[crypto] p256_shared requires 32-byte private, 65-byte peer, and 32-byte secret buffers");
        return 0;
    }
    if (peer_public[0] != 0x04) {
        win_log("[crypto] peer public key is not uncompressed SEC1");
        return 0;
    }
    uint8_t own_x[32], own_y[32];
    if (!public_from_scalar(private_key, own_x, own_y)) return 0;

    uint8_t own_blob[104];
    uint8_t peer_blob[72];
    uint8_t raw[64];
    memset(own_blob, 0, sizeof(own_blob));
    memset(peer_blob, 0, sizeof(peer_blob));
    memset(raw, 0, sizeof(raw));
    BCRYPT_ECCKEY_BLOB *own_header = (BCRYPT_ECCKEY_BLOB *)own_blob;
    own_header->dwMagic = BCRYPT_ECDH_PRIVATE_P256_MAGIC;
    own_header->cbKey = 32;
    memcpy(own_blob + 8, own_x, 32);
    memcpy(own_blob + 40, own_y, 32);
    memcpy(own_blob + 72, private_key, 32);
    BCRYPT_ECCKEY_BLOB *peer_header = (BCRYPT_ECCKEY_BLOB *)peer_blob;
    peer_header->dwMagic = BCRYPT_ECDH_PUBLIC_P256_MAGIC;
    peer_header->cbKey = 32;
    memcpy(peer_blob + 8, peer_public + 1, 32);
    memcpy(peer_blob + 40, peer_public + 33, 32);

    BCRYPT_ALG_HANDLE alg = NULL;
    BCRYPT_KEY_HANDLE own_key = NULL;
    BCRYPT_KEY_HANDLE peer_key = NULL;
    BCRYPT_SECRET_HANDLE agreement = NULL;
    ULONG raw_len = 0;
    int ok = 0;
    NTSTATUS status = BCryptOpenAlgorithmProvider(&alg, BCRYPT_ECDH_P256_ALGORITHM, NULL, 0);
    if (!nt_ok(status)) {
        log_status("BCryptOpenAlgorithmProvider(ECDH_P256)", status);
        goto cleanup;
    }
    status = BCryptImportKeyPair(alg, NULL, BCRYPT_ECCPRIVATE_BLOB, &own_key, own_blob, (ULONG)sizeof(own_blob), 0);
    if (!nt_ok(status)) {
        log_status("BCryptImportKeyPair(private)", status);
        goto cleanup;
    }
    status = BCryptImportKeyPair(alg, NULL, BCRYPT_ECCPUBLIC_BLOB, &peer_key, peer_blob, (ULONG)sizeof(peer_blob), 0);
    if (!nt_ok(status)) {
        log_status("BCryptImportKeyPair(peer)", status);
        goto cleanup;
    }
    status = BCryptSecretAgreement(own_key, peer_key, &agreement, 0);
    if (!nt_ok(status)) {
        log_status("BCryptSecretAgreement", status);
        goto cleanup;
    }
    status = BCryptDeriveKey(agreement, BCRYPT_KDF_RAW_SECRET, NULL, raw, 32, &raw_len, 0);
    if (!nt_ok(status)) {
        log_status("BCryptDeriveKey(RAW_SECRET)", status);
        goto cleanup;
    }
    if (raw_len != 32) {
        win_log("[crypto] BCryptDeriveKey(RAW_SECRET) returned %lu bytes", (unsigned long)raw_len);
        goto cleanup;
    }
    // BCRYPT_KDF_RAW_SECRET returns the X coordinate in little-endian byte order.
    for (int i = 0; i < 32; i++) secret[i] = raw[31 - i];
    ok = 1;

cleanup:
    if (agreement) BCryptDestroySecret(agreement);
    if (peer_key) BCryptDestroyKey(peer_key);
    if (own_key) BCryptDestroyKey(own_key);
    if (alg) BCryptCloseAlgorithmProvider(alg, 0);
    SecureZeroMemory(own_blob, sizeof(own_blob));
    SecureZeroMemory(raw, sizeof(raw));
    if (!ok) SecureZeroMemory(secret, secret_len < 32 ? secret_len : 32);
    return ok;
}

// ---- AES-256-GCM ---------------------------------------------------------------------------

struct Cipher {
    BCRYPT_ALG_HANDLE alg;
    BCRYPT_KEY_HANDLE key;
    PUCHAR object;
    ULONG object_len;
};

StHandle st_cipher_new(const uint8_t *key, size_t key_len) {
    if (!key || key_len != 32) {
        win_log("[cipher] AES-256-GCM requires a 32-byte key");
        return 0;
    }
    Cipher *cipher = (Cipher *)calloc(1, sizeof(Cipher));
    if (!cipher) {
        win_log("[cipher] out of memory allocating cipher");
        return 0;
    }
    NTSTATUS status = BCryptOpenAlgorithmProvider(&cipher->alg, BCRYPT_AES_ALGORITHM, NULL, 0);
    if (!nt_ok(status)) {
        log_status("BCryptOpenAlgorithmProvider(AES)", status);
        free(cipher);
        return 0;
    }
    status = BCryptSetProperty(cipher->alg, BCRYPT_CHAINING_MODE, (PUCHAR)BCRYPT_CHAIN_MODE_GCM,
        (ULONG)sizeof(BCRYPT_CHAIN_MODE_GCM), 0);
    if (!nt_ok(status)) {
        log_status("BCryptSetProperty(GCM)", status);
        BCryptCloseAlgorithmProvider(cipher->alg, 0);
        free(cipher);
        return 0;
    }
    ULONG object_len = 0;
    ULONG result_len = 0;
    status = BCryptGetProperty(cipher->alg, BCRYPT_OBJECT_LENGTH, (PUCHAR)&object_len,
        (ULONG)sizeof(object_len), &result_len, 0);
    if (!nt_ok(status) || result_len != sizeof(object_len)) {
        if (!nt_ok(status)) log_status("BCryptGetProperty(ObjectLength)", status);
        else win_log("[cipher] BCryptGetProperty(ObjectLength) returned %lu bytes", (unsigned long)result_len);
        BCryptCloseAlgorithmProvider(cipher->alg, 0);
        free(cipher);
        return 0;
    }
    cipher->object_len = object_len;
    cipher->object = (PUCHAR)calloc(1, object_len ? object_len : 1);
    if (!cipher->object) {
        win_log("[cipher] out of memory allocating key object");
        BCryptCloseAlgorithmProvider(cipher->alg, 0);
        free(cipher);
        return 0;
    }
    status = BCryptGenerateSymmetricKey(cipher->alg, &cipher->key, cipher->object, object_len,
        (PUCHAR)key, (ULONG)key_len, 0);
    if (!nt_ok(status)) {
        log_status("BCryptGenerateSymmetricKey", status);
        SecureZeroMemory(cipher->object, object_len);
        free(cipher->object);
        BCryptCloseAlgorithmProvider(cipher->alg, 0);
        free(cipher);
        return 0;
    }
    return (StHandle)(uintptr_t)cipher;
}

void st_cipher_free(StHandle handle) {
    Cipher *cipher = (Cipher *)(uintptr_t)handle;
    if (!cipher) return;
    if (cipher->key) {
        NTSTATUS status = BCryptDestroyKey(cipher->key);
        if (!nt_ok(status)) log_status("BCryptDestroyKey", status);
    }
    if (cipher->alg) {
        NTSTATUS status = BCryptCloseAlgorithmProvider(cipher->alg, 0);
        if (!nt_ok(status)) log_status("BCryptCloseAlgorithmProvider", status);
    }
    if (cipher->object) {
        SecureZeroMemory(cipher->object, cipher->object_len);
        free(cipher->object);
    }
    SecureZeroMemory(cipher, sizeof(*cipher));
    free(cipher);
}

static bool cipher_seal_open(Cipher *cipher, bool seal, const uint8_t *nonce, size_t nonce_len,
                             const uint8_t *aad, size_t aad_len, const uint8_t *input, size_t input_len,
                             uint8_t *out, size_t out_len) {
    if (!cipher || !cipher->key) {
        win_log("[cipher] invalid cipher handle");
        return false;
    }
    if (!nonce || nonce_len != 12) {
        win_log("[cipher] AES-GCM requires a 12-byte nonce");
        return false;
    }
    if ((!aad && aad_len > 0) || (!input && input_len > 0) || (!out && out_len > 0)) {
        win_log("[cipher] missing input buffer");
        return false;
    }
    if (input_len > 0xffffffffu || aad_len > 0xffffffffu) {
        win_log("[cipher] input exceeds CNG ULONG length");
        return false;
    }

    BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO info;
    BCRYPT_INIT_AUTH_MODE_INFO(info);
    info.pbNonce = (PUCHAR)nonce;
    info.cbNonce = (ULONG)nonce_len;
    info.pbAuthData = (PUCHAR)aad;
    info.cbAuthData = (ULONG)aad_len;
    info.cbTag = 16;

    uint8_t dummy = 0;
    PUCHAR input_ptr = (PUCHAR)(input ? input : &dummy);
    PUCHAR output_ptr = (PUCHAR)(out ? out : &dummy);
    ULONG produced = 0;
    NTSTATUS status;

    if (seal) {
        info.pbTag = (PUCHAR)(out + input_len);
        status = BCryptEncrypt(cipher->key, input_ptr, (ULONG)input_len, &info, NULL, 0, output_ptr,
            (ULONG)input_len, &produced, 0);
    } else {
        info.pbTag = (PUCHAR)(input + input_len);
        status = BCryptDecrypt(cipher->key, input_ptr, (ULONG)input_len, &info, NULL, 0, output_ptr,
            (ULONG)input_len, &produced, 0);
    }
    if (!nt_ok(status)) {
        log_status(seal ? "BCryptEncrypt" : "BCryptDecrypt", status);
        return false;
    }
    if (produced != input_len) {
        win_log("[cipher] CNG produced %lu of %zu bytes", (unsigned long)produced, input_len);
        return false;
    }
    return true;
}

int32_t st_cipher_seal(StHandle handle, const uint8_t *nonce, size_t nonce_len, const uint8_t *aad, size_t aad_len,
                       const uint8_t *plain, size_t plain_len, uint8_t *out, size_t out_len) {
    if (plain_len > (size_t)-1 - 16 || out_len != plain_len + 16) {
        win_log("[cipher] seal output length must be plain length + 16");
        return 0;
    }
    if (!out) {
        win_log("[cipher] seal requires an output buffer");
        return 0;
    }
    return cipher_seal_open((Cipher *)(uintptr_t)handle, true, nonce, nonce_len, aad, aad_len, plain, plain_len,
               out, out_len) ? 1 : 0;
}

int32_t st_cipher_open(StHandle handle, const uint8_t *nonce, size_t nonce_len, const uint8_t *aad, size_t aad_len,
                       const uint8_t *sealed, size_t sealed_len, uint8_t *out, size_t out_len) {
    if (!sealed || sealed_len < 16) {
        win_log("[cipher] open input is shorter than the 16-byte tag");
        return 0;
    }
    size_t plain_len = sealed_len - 16;
    if (out_len != plain_len) {
        win_log("[cipher] open output length must be sealed length - 16");
        return 0;
    }
    return cipher_seal_open((Cipher *)(uintptr_t)handle, false, nonce, nonce_len, aad, aad_len, sealed, plain_len,
               out, out_len) ? 1 : 0;
}
