#include "../platform.h"
#include "st_internal.h"

#import <Foundation/Foundation.h>
#import <Security/Security.h>

#include <CommonCrypto/CommonCryptor.h>
#include <math.h>
#include <stdlib.h>

// Exported by libcommonCrypto but not in the public SDK headers.
extern CCCryptorStatus CCCryptorGCMOneshotEncrypt(CCAlgorithm alg, const void *key, size_t keyLength,
    const void *iv, size_t ivLength, const void *aData, size_t aDataLength,
    const void *dataIn, size_t dataInLength, void *cipherOut, void *tagOut, size_t tagLength);
extern CCCryptorStatus CCCryptorGCMOneshotDecrypt(CCAlgorithm alg, const void *key, size_t keyLength,
    const void *iv, size_t ivLen, const void *aData, size_t aDataLen,
    const void *dataIn, size_t dataInLength, void *dataOut, const void *tagIn, size_t tagLength);

int32_t st_random(uint8_t *out, size_t len) {
    if (len == 0) return 1;
    if (!out) {
        st_logf("st_random: null output");
        return 0;
    }
    int status = SecRandomCopyBytes(kSecRandomDefault, len, out);
    if (status != errSecSuccess) {
        st_logf("st_random: SecRandomCopyBytes failed: %d", status);
        return 0;
    }
    return 1;
}

// ---- P-256 -------------------------------------------------------------------------------

// Little-endian 256-bit limbs, used only to take the square root of the curve equation.
typedef uint64_t Fe[4];

static const uint64_t P256_P[4] = {
    0xffffffffffffffffULL, 0x00000000ffffffffULL, 0x0000000000000000ULL, 0xffffffff00000001ULL,
};
static const uint64_t P256_N[4] = {
    0xf3b9cac2fc632551ULL, 0xbce6faada7179e84ULL, 0xffffffffffffffffULL, 0xffffffff00000000ULL,
};
static const uint64_t P256_B[4] = {
    0x3bce3c3e27d2604bULL, 0x651d06b0cc53b0f6ULL, 0xb3ebbd55769886bcULL, 0x5ac635d8aa3a93e7ULL,
};
// (p + 1) / 4 for the p = 3 (mod 4) field.
static const uint64_t P256_SQRT_EXP[4] = {
    0x0000000000000000ULL, 0x0000000040000000ULL, 0x4000000000000000ULL, 0x3fffffffc0000000ULL,
};

// The standard P-256 generator, standing in for the required public part of imported scalars.
static const uint8_t P256_G[65] = {
    0x04,
    0x6b, 0x17, 0xd1, 0xf2, 0xe1, 0x2c, 0x42, 0x47, 0xf8, 0xbc, 0xe6, 0xe5, 0x63, 0xa4, 0x40, 0xf2,
    0x77, 0x03, 0x7d, 0x81, 0x2d, 0xeb, 0x33, 0xa0, 0xf4, 0xa1, 0x39, 0x45, 0xd8, 0x98, 0xc2, 0x96,
    0x4f, 0xe3, 0x42, 0xe2, 0xfe, 0x1a, 0x7f, 0x9b, 0x8e, 0xe7, 0xeb, 0x4a, 0x7c, 0x0f, 0x9e, 0x16,
    0x2b, 0xce, 0x33, 0x57, 0x6b, 0x31, 0x5e, 0xce, 0xcb, 0xb6, 0x40, 0x68, 0x37, 0xbf, 0x51, 0xf5,
};

static void log_cf_error(const char *where, CFErrorRef error) {
    if (!error) {
        st_logf("%s: failed", where);
        return;
    }
    CFStringRef text = CFErrorCopyDescription(error);
    const char *description = text ? [(__bridge NSString *)text UTF8String] : NULL;
    if (description && description[0]) st_logf("%s: %ld %s", where, (long)CFErrorGetCode(error), description);
    else st_logf("%s: %ld", where, (long)CFErrorGetCode(error));
    if (text) CFRelease(text);
}

static uint64_t u256_add(uint64_t r[4], const uint64_t a[4], const uint64_t b[4]) {
    uint64_t carry = 0;
    for (int i = 0; i < 4; i++) {
        unsigned __int128 sum = (unsigned __int128)a[i] + b[i] + carry;
        r[i] = (uint64_t)sum;
        carry = (uint64_t)(sum >> 64);
    }
    return carry;
}

static uint64_t u256_sub(uint64_t r[4], const uint64_t a[4], const uint64_t b[4]) {
    uint64_t borrow = 0;
    for (int i = 0; i < 4; i++) {
        uint64_t ai = a[i];
        unsigned __int128 subtrahend = (unsigned __int128)b[i] + borrow;
        r[i] = (uint64_t)((unsigned __int128)ai - subtrahend);
        borrow = (unsigned __int128)ai < subtrahend ? 1 : 0;
    }
    return borrow;
}

static int u256_less_than(const uint64_t a[4], const uint64_t b[4]) {
    for (int i = 3; i >= 0; i--) {
        if (a[i] != b[i]) return a[i] < b[i];
    }
    return 0;
}

static void fe_add(uint64_t r[4], const uint64_t a[4], const uint64_t b[4]) {
    uint64_t carry = u256_add(r, a, b);
    if (carry || !u256_less_than(r, P256_P)) u256_sub(r, r, P256_P);
}

static void fe_sub(uint64_t r[4], const uint64_t a[4], const uint64_t b[4]) {
    uint64_t borrow = u256_sub(r, a, b);
    if (borrow) u256_add(r, r, P256_P);
}

static void fe_mul(uint64_t r[4], const uint64_t a[4], const uint64_t b[4]) {
    uint64_t acc[4] = {0, 0, 0, 0};
    for (int bit = 255; bit >= 0; bit--) {
        fe_add(acc, acc, acc);
        if ((b[bit >> 6] >> (bit & 63)) & 1) fe_add(acc, acc, a);
    }
    memcpy(r, acc, sizeof(acc));
}

static void fe_from_be(uint64_t out[4], const uint8_t in[32]) {
    for (int i = 0; i < 4; i++) {
        uint64_t limb = 0;
        for (int j = 0; j < 8; j++) limb = (limb << 8) | in[(3 - i) * 8 + j];
        out[i] = limb;
    }
}

static void fe_to_be(uint8_t out[32], const uint64_t in[4]) {
    for (int i = 0; i < 4; i++) {
        for (int j = 0; j < 8; j++) out[(3 - i) * 8 + j] = (uint8_t)(in[i] >> (56 - 8 * j));
    }
}

// Curve y^2 = x^3 - 3x + b: finds the root y for an x that came from a curve point.
static int p256_y_from_x(const uint8_t x_be[32], uint8_t y_be[32]) {
    uint64_t x[4], x2[4], three_x[4], rhs[4], result[4] = {1, 0, 0, 0}, check[4], b[4];
    memcpy(b, P256_B, sizeof(b));
    fe_from_be(x, x_be);
    fe_mul(x2, x, x);
    fe_mul(rhs, x2, x);
    fe_add(three_x, x, x);
    fe_add(three_x, three_x, x);
    fe_sub(rhs, rhs, three_x);
    fe_add(rhs, rhs, b);
    for (int bit = 255; bit >= 0; bit--) {
        fe_mul(result, result, result);
        if ((P256_SQRT_EXP[bit >> 6] >> (bit & 63)) & 1) fe_mul(result, result, rhs);
    }
    fe_mul(check, result, result);
    if (memcmp(check, rhs, sizeof(rhs)) != 0) return 0;
    fe_to_be(y_be, result);
    return 1;
}

static int p256_scalar_valid(const uint8_t *scalar) {
    uint64_t v[4];
    fe_from_be(v, scalar);
    if (v[0] == 0 && v[1] == 0 && v[2] == 0 && v[3] == 0) return 0;
    return u256_less_than(v, P256_N);
}

static NSDictionary *p256_private_attributes(void) {
    return @{
        (__bridge id)kSecAttrKeyType: (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
        (__bridge id)kSecAttrKeySizeInBits: @256,
        (__bridge id)kSecAttrKeyClass: (__bridge id)kSecAttrKeyClassPrivate,
    };
}

static NSDictionary *p256_public_attributes(void) {
    return @{
        (__bridge id)kSecAttrKeyType: (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
        (__bridge id)kSecAttrKeySizeInBits: @256,
        (__bridge id)kSecAttrKeyClass: (__bridge id)kSecAttrKeyClassPublic,
    };
}

// SecKeyCreateWithData requires 04||X||Y||K, which a stored raw scalar does not carry. Import it
// with the generator as its public half; ECDH and ECDSA use the scalar and ignore that half.
static SecKeyRef p256_key_from_scalar(const uint8_t scalar[32], CFErrorRef *error) {
    NSMutableData *blob = [NSMutableData dataWithLength:97];
    if (!blob) {
        st_logf("p256: out of memory");
        if (error) *error = NULL;
        return NULL;
    }
    uint8_t *bytes = blob.mutableBytes;
    memcpy(bytes, P256_G, 65);
    memcpy(bytes + 65, scalar, 32);
    SecKeyRef key = SecKeyCreateWithData((__bridge CFDataRef)blob,
                                         (__bridge CFDictionaryRef)p256_private_attributes(), error);
    st_wipe(bytes, 97);
    return key;
}

static SecKeyRef p256_public_key(const uint8_t point[65], CFErrorRef *error) {
    NSData *data = [NSData dataWithBytes:point length:65];
    if (!data) {
        st_logf("p256: out of memory");
        if (error) *error = NULL;
        return NULL;
    }
    return SecKeyCreateWithData((__bridge CFDataRef)data,
                                (__bridge CFDictionaryRef)p256_public_attributes(), error);
}

int32_t st_p256_generate(uint8_t *private_key, size_t private_len, uint8_t *public_key, size_t public_len) {
    if (!private_key || !public_key || private_len < 32 || public_len < 65) {
        st_logf("st_p256_generate: null or small output buffer");
        return 0;
    }
    CFErrorRef error = NULL;
    NSDictionary *attributes = @{
        (__bridge id)kSecAttrKeyType: (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
        (__bridge id)kSecAttrKeySizeInBits: @256,
        (__bridge id)kSecAttrIsPermanent: @NO,
    };
    SecKeyRef key = SecKeyCreateRandomKey((__bridge CFDictionaryRef)attributes, &error);
    if (!key) {
        log_cf_error("st_p256_generate: SecKeyCreateRandomKey", error);
        if (error) CFRelease(error);
        return 0;
    }
    CFDataRef representation = SecKeyCopyExternalRepresentation(key, &error);
    CFRelease(key);
    if (!representation) {
        log_cf_error("st_p256_generate: SecKeyCopyExternalRepresentation", error);
        if (error) CFRelease(error);
        return 0;
    }
    int ok = 0;
    if (CFDataGetLength(representation) == 97 && CFDataGetBytePtr(representation)[0] == 0x04 &&
        p256_scalar_valid(CFDataGetBytePtr(representation) + 65)) {
        memcpy(private_key, CFDataGetBytePtr(representation) + 65, 32);
        memcpy(public_key, CFDataGetBytePtr(representation), 65);
        ok = 1;
    } else {
        st_logf("st_p256_generate: unexpected key representation length %ld",
                (long)CFDataGetLength(representation));
    }
    CFRelease(representation);
    return ok;
}

int32_t st_p256_public(const uint8_t *private_key, size_t private_len, uint8_t *public_key, size_t public_len) {
    if (!private_key || !public_key || private_len != 32 || public_len < 65) {
        st_logf("st_p256_public: invalid arguments");
        return 0;
    }
    if (!p256_scalar_valid(private_key)) {
        st_logf("st_p256_public: private scalar out of range");
        return 0;
    }
    CFErrorRef error = NULL;
    SecKeyRef key = p256_key_from_scalar(private_key, &error);
    if (!key) {
        log_cf_error("st_p256_public: import scalar", error);
        if (error) CFRelease(error);
        return 0;
    }
    SecKeyRef generator = p256_public_key(P256_G, &error);
    if (!generator) {
        log_cf_error("st_p256_public: generator key", error);
        if (error) CFRelease(error);
        CFRelease(key);
        return 0;
    }
    // ECDH with the generator yields x(d*G), the public key's x coordinate.
    CFDataRef shared = SecKeyCopyKeyExchangeResult(key, kSecKeyAlgorithmECDHKeyExchangeStandard, generator,
        (__bridge CFDictionaryRef)@{}, &error);
    CFRelease(generator);
    if (!shared) {
        log_cf_error("st_p256_public: ECDH with generator", error);
        if (error) CFRelease(error);
        CFRelease(key);
        return 0;
    }
    int ok = 0;
    if (CFDataGetLength(shared) == 32) {
        uint8_t x[32], y1[32], y2[32], candidate1[65], candidate2[65];
        memcpy(x, CFDataGetBytePtr(shared), 32);
        if (p256_y_from_x(x, y1)) {
            uint64_t root[4], negated[4];
            fe_from_be(root, y1);
            if (root[0] == 0 && root[1] == 0 && root[2] == 0 && root[3] == 0) {
                memcpy(negated, root, sizeof(root));
            } else {
                u256_sub(negated, P256_P, root);
            }
            fe_to_be(y2, negated);
            candidate1[0] = 0x04;
            candidate2[0] = 0x04;
            memcpy(candidate1 + 1, x, 32);
            memcpy(candidate2 + 1, x, 32);
            memcpy(candidate1 + 33, y1, 32);
            memcpy(candidate2 + 33, y2, 32);

            // The curve equation has two roots; only the one belonging to d*G verifies a signature made with d.
            NSData *message = [NSData dataWithBytes:"sidetab p256 public verify" length:26];
            CFDataRef signature = SecKeyCreateSignature(key, kSecKeyAlgorithmECDSASignatureMessageX962SHA256,
                                                        (__bridge CFDataRef)message, &error);
            if (!signature) {
                log_cf_error("st_p256_public: sign for root check", error);
                if (error) CFRelease(error);
            } else {
                int verify1 = 0, verify2 = 0;
                CFErrorRef verifyError = NULL;
                SecKeyRef pub1 = p256_public_key(candidate1, NULL);
                if (pub1) {
                    verify1 = SecKeyVerifySignature(pub1, kSecKeyAlgorithmECDSASignatureMessageX962SHA256,
                                                    (__bridge CFDataRef)message, signature, &verifyError) ? 1 : 0;
                    CFRelease(pub1);
                    if (verifyError) { CFRelease(verifyError); verifyError = NULL; }
                }
                SecKeyRef pub2 = p256_public_key(candidate2, NULL);
                if (pub2) {
                    verify2 = SecKeyVerifySignature(pub2, kSecKeyAlgorithmECDSASignatureMessageX962SHA256,
                                                    (__bridge CFDataRef)message, signature, &verifyError) ? 1 : 0;
                    CFRelease(pub2);
                    if (verifyError) { CFRelease(verifyError); verifyError = NULL; }
                }
                if (verify1 != verify2) {
                    memcpy(public_key, verify1 ? candidate1 : candidate2, 65);
                    ok = 1;
                } else {
                    st_logf("st_p256_public: could not determine public point sign");
                }
                CFRelease(signature);
                st_wipe(candidate1, sizeof(candidate1));
                st_wipe(candidate2, sizeof(candidate2));
            }
            st_wipe(y1, sizeof(y1));
            st_wipe(y2, sizeof(y2));
        } else {
            st_logf("st_p256_public: public x is not on the curve");
        }
        st_wipe(x, sizeof(x));
    } else {
        st_logf("st_p256_public: unexpected shared secret length %ld", (long)CFDataGetLength(shared));
    }
    CFRelease(shared);
    CFRelease(key);
    return ok;
}

int32_t st_p256_shared(const uint8_t *private_key, size_t private_len, const uint8_t *peer_public, size_t peer_len,
                       uint8_t *secret, size_t secret_len) {
    if (!private_key || !peer_public || !secret || private_len != 32 || peer_len != 65 || secret_len < 32) {
        st_logf("st_p256_shared: invalid arguments");
        return 0;
    }
    if (!p256_scalar_valid(private_key)) {
        st_logf("st_p256_shared: private scalar out of range");
        return 0;
    }
    if (peer_public[0] != 0x04) {
        st_logf("st_p256_shared: peer public key is not an uncompressed point");
        return 0;
    }
    CFErrorRef error = NULL;
    SecKeyRef key = p256_key_from_scalar(private_key, &error);
    if (!key) {
        log_cf_error("st_p256_shared: import scalar", error);
        if (error) CFRelease(error);
        return 0;
    }
    SecKeyRef peer = p256_public_key(peer_public, &error);
    if (!peer) {
        log_cf_error("st_p256_shared: peer public key not on curve", error);
        if (error) CFRelease(error);
        CFRelease(key);
        return 0;
    }
    CFDataRef shared = SecKeyCopyKeyExchangeResult(key, kSecKeyAlgorithmECDHKeyExchangeStandard, peer,
        (__bridge CFDictionaryRef)@{}, &error);
    CFRelease(peer);
    CFRelease(key);
    if (!shared) {
        log_cf_error("st_p256_shared: SecKeyCopyKeyExchangeResult", error);
        if (error) CFRelease(error);
        return 0;
    }
    int ok = 0;
    if (CFDataGetLength(shared) == 32) {
        memcpy(secret, CFDataGetBytePtr(shared), 32);
        ok = 1;
    } else {
        st_logf("st_p256_shared: unexpected shared secret length %ld", (long)CFDataGetLength(shared));
    }
    CFRelease(shared);
    return ok;
}

int32_t st_p256_shared_public(const uint8_t *private_key, size_t private_len, const uint8_t *own_public,
                              size_t own_len, const uint8_t *peer_public, size_t peer_len,
                              uint8_t *secret, size_t secret_len) {
    (void)own_public;
    if (own_len != 65) {
        st_logf("st_p256_shared_public: invalid own public key length");
        return 0;
    }
    return st_p256_shared(private_key, private_len, peer_public, peer_len, secret, secret_len);
}


// ---- AES-256-GCM -------------------------------------------------------------------------

typedef struct Cipher {
    uint8_t key[32];
} Cipher;

StHandle st_cipher_new(const uint8_t *key, size_t key_len) {
    if (!key || key_len != 32) {
        st_logf("st_cipher_new: key must be 32 bytes");
        return 0;
    }
    Cipher *cipher = calloc(1, sizeof(Cipher));
    if (!cipher) {
        st_logf("st_cipher_new: out of memory");
        return 0;
    }
    memcpy(cipher->key, key, 32);
    return (StHandle)(uintptr_t)cipher;
}

void st_cipher_free(StHandle handle) {
    Cipher *cipher = (Cipher *)(uintptr_t)handle;
    if (!cipher) return;
    st_wipe(cipher->key, sizeof(cipher->key));
    free(cipher);
}

static const uint8_t empty_chunk[1] = {0};

int32_t st_cipher_seal(StHandle handle, const uint8_t *nonce, size_t nonce_len, const uint8_t *aad, size_t aad_len,
                       const uint8_t *plain, size_t plain_len, uint8_t *out, size_t out_len) {
    Cipher *cipher = (Cipher *)(uintptr_t)handle;
    if (!cipher || !nonce || nonce_len != 12) {
        st_logf("st_cipher_seal: invalid cipher or nonce");
        return 0;
    }
    if (plain_len > SIZE_MAX - 16 || out_len != plain_len + 16 || !out) {
        st_logf("st_cipher_seal: output length must be plaintext length plus 16");
        return 0;
    }
    if ((plain_len > 0 && !plain) || (aad_len > 0 && !aad)) {
        st_logf("st_cipher_seal: null input");
        return 0;
    }
    uint8_t tag[16];
    CCCryptorStatus status = CCCryptorGCMOneshotEncrypt(kCCAlgorithmAES, cipher->key, sizeof(cipher->key),
        nonce, nonce_len, aad_len ? aad : empty_chunk, aad_len,
        plain_len ? plain : empty_chunk, plain_len, out, tag, sizeof(tag));
    if (status != kCCSuccess) {
        st_logf("st_cipher_seal: CCCryptorGCMOneshotEncrypt failed: %d", (int)status);
        st_wipe(out, out_len);
        st_wipe(tag, sizeof(tag));
        return 0;
    }
    memcpy(out + plain_len, tag, sizeof(tag));
    st_wipe(tag, sizeof(tag));
    return 1;
}

int32_t st_cipher_open(StHandle handle, const uint8_t *nonce, size_t nonce_len, const uint8_t *aad, size_t aad_len,
                       const uint8_t *sealed, size_t sealed_len, uint8_t *out, size_t out_len) {
    Cipher *cipher = (Cipher *)(uintptr_t)handle;
    if (!cipher || !nonce || nonce_len != 12) {
        st_logf("st_cipher_open: invalid cipher or nonce");
        return 0;
    }
    if (!sealed || sealed_len < 16 || out_len != sealed_len - 16 || (out_len > 0 && !out)) {
        st_logf("st_cipher_open: sealed input or output length is invalid");
        return 0;
    }
    if (aad_len > 0 && !aad) {
        st_logf("st_cipher_open: null associated data");
        return 0;
    }
    uint8_t dummy = 0;
    CCCryptorStatus status = CCCryptorGCMOneshotDecrypt(kCCAlgorithmAES, cipher->key, sizeof(cipher->key),
        nonce, nonce_len, aad_len ? aad : empty_chunk, aad_len,
        sealed, out_len, out_len ? out : &dummy, sealed + out_len, 16);
    if (status != kCCSuccess) {
        st_logf("st_cipher_open: authentication failed: %d", (int)status);
        if (out && out_len > 0) st_wipe(out, out_len);
        return 0;
    }
    return 1;
}
