package com.andresmarpz.sidetab

import java.security.KeyFactory
import java.security.Signature
import java.security.interfaces.ECPrivateKey
import java.security.interfaces.ECPublicKey
import java.security.spec.PKCS8EncodedKeySpec
import java.util.Base64

/** Encrypts/decrypts small secrets. Android: AndroidKeystoreWrapper. Tests: a software AES-GCM key. */
interface KeyWrapper {
    fun wrap(plain: ByteArray, aad: ByteArray): ByteArray
    fun unwrap(blob: ByteArray, aad: ByteArray): ByteArray // throws on any failure
}

/** The few SharedPreferences operations the vault needs; edit() must persist synchronously (commit). */
interface IdentityPrefs {
    fun get(key: String): String?

    /** Applies all puts and removes in one synchronous commit. False when it did not persist. */
    fun edit(put: Map<String, String> = emptyMap(), remove: Set<String> = emptySet()): Boolean
}

class IdentityVault(
    private val prefs: IdentityPrefs,
    private val wrapper: KeyWrapper,
    private val log: (String) -> Unit = {},
) {
    class Keys(val privatePkcs8: ByteArray, val publicPoint: ByteArray)

    /** Returns the tablet's key pair, migrating a legacy plaintext key or creating one. */
    fun load(): Keys {
        val pub = prefs.get(KEY_PUBLIC)?.let(::decode)
        val wrapped = prefs.get(KEY_WRAPPED)?.let(::decode)
        val plain = prefs.get(KEY_PRIVATE)?.let(::decode)

        if (pub != null && wrapped != null) {
            val priv = try {
                wrapper.unwrap(wrapped, aad(pub)).takeIf { matches(it, pub) }
            } catch (t: Throwable) {
                null
            }
            if (priv != null) {
                if (prefs.get(KEY_PRIVATE) != null) prefs.edit(remove = setOf(KEY_PRIVATE))
                return Keys(priv, pub)
            }
            log("wrapped identity key unusable: falling back to the plaintext key or a new identity")
        }

        if (pub != null && plain != null && matches(plain, pub)) {
            try {
                val blob = wrapper.wrap(plain, aad(pub))
                val ok = prefs.edit(put = mapOf(KEY_WRAPPED to encode(blob)))
                val again = prefs.get(KEY_WRAPPED)?.let(::decode)
                val verified = ok && again != null &&
                    wrapper.unwrap(again, aad(pub)).contentEquals(plain)
                if (verified) {
                    prefs.edit(remove = setOf(KEY_PRIVATE))
                    log("identity key moved into Android Keystore wrapping")
                } else {
                    log("identity key did not survive wrapping; keeping the plaintext copy")
                }
            } catch (t: Throwable) {
                log("identity key could not be wrapped: ${t.message}")
            }
            return Keys(plain, pub)
        }

        if (wrapped != null) {
            log("stored identity key is unreadable; creating a new identity, paired computers will need to pair again")
        }
        val keys = generate()
        try {
            val blob = wrapper.wrap(keys.privatePkcs8, aad(keys.publicPoint))
            prefs.edit(
                put = mapOf(
                    KEY_PUBLIC to encode(keys.publicPoint),
                    KEY_WRAPPED to encode(blob),
                ),
                remove = setOf(KEY_PRIVATE),
            )
        } catch (t: Throwable) {
            log("Android Keystore is unusable, storing the identity key in plaintext: ${t.message}")
            prefs.edit(
                put = mapOf(
                    KEY_PUBLIC to encode(keys.publicPoint),
                    KEY_PRIVATE to encode(keys.privatePkcs8),
                ),
                remove = setOf(KEY_WRAPPED),
            )
        }
        return keys
    }

    private fun encode(bytes: ByteArray): String = Base64.getEncoder().encodeToString(bytes)

    /** The old values came from android.util.Base64 NO_WRAP, which the MIME decoder accepts. */
    private fun decode(text: String): ByteArray? = try {
        Base64.getMimeDecoder().decode(text)
    } catch (t: Throwable) {
        null
    }

    companion object {
        const val KEY_PRIVATE = "private" // legacy plaintext PKCS#8, base64
        const val KEY_PUBLIC = "public" // SEC1 point, base64 (unchanged format)
        const val KEY_WRAPPED = "private_wrapped" // KeyWrapper blob, base64

        /** AAD binds the wrapped private key to its public key. */
        fun aad(publicPoint: ByteArray): ByteArray =
            "sidetab identity v1".toByteArray(Charsets.US_ASCII) + publicPoint

        /** True when the PKCS#8 private key parses and is the private half of publicPoint. */
        fun matches(privatePkcs8: ByteArray, publicPoint: ByteArray): Boolean {
            return try {
                val privateKey = KeyFactory.getInstance("EC")
                    .generatePrivate(PKCS8EncodedKeySpec(privatePkcs8)) as ECPrivateKey
                val publicKey = Crypto.decodePoint(publicPoint) ?: return false
                val message = Crypto.randomBytes(32)
                val signer = Signature.getInstance("SHA256withECDSA")
                signer.initSign(privateKey)
                signer.update(message)
                val signature = signer.sign()
                val verifier = Signature.getInstance("SHA256withECDSA")
                verifier.initVerify(publicKey)
                verifier.update(message)
                verifier.verify(signature)
            } catch (t: Throwable) {
                false
            }
        }

        /** A fresh P-256 pair as bytes. */
        fun generate(): Keys {
            val pair = Crypto.generateKeyPair()
            return Keys(pair.private.encoded, Crypto.encodePoint(pair.public as ECPublicKey))
        }
    }
}
