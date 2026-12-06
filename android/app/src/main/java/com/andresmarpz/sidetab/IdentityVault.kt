package com.andresmarpz.sidetab

import java.security.KeyFactory
import java.security.Signature
import java.security.interfaces.ECPrivateKey
import java.security.interfaces.ECPublicKey
import java.security.spec.InvalidKeySpecException
import java.security.spec.PKCS8EncodedKeySpec
import java.util.Base64

/**
 * Encrypts/decrypts small secrets with the key stored under [alias]. Android:
 * AndroidKeystoreWrapper. Tests: software AES-GCM keys.
 */
interface KeyWrapper {
    /** Uses the alias's key, creating it when it does not exist. */
    fun wrap(alias: String, plain: ByteArray, aad: ByteArray): ByteArray

    /**
     * Throws [WrappedKeyLost] when the blob looks unrecoverable (no key under the alias, or the
     * blob fails authentication). Any other exception means "not right now" (a Keystore hiccup).
     * Never creates a key.
     */
    fun unwrap(alias: String, blob: ByteArray, aad: ByteArray): ByteArray
}

/**
 * The wrapped secret cannot be opened. [certain] is false when the platform cannot tell a missing
 * key from an unreachable Keystore (API 30 and below), so the caller must see it repeatedly first.
 */
class WrappedKeyLost(
    message: String,
    cause: Throwable? = null,
    val certain: Boolean = true,
) : Exception(message, cause)

/**
 * The tablet has an identity but it cannot be read right now. The identity is never replaced
 * automatically for this; the user can retry, or reset it explicitly.
 */
class IdentityUnavailable(message: String, cause: Throwable?) : Exception(message, cause)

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
    private val pause: (Long) -> Unit = { Thread.sleep(it) },
) {
    class Keys(val privatePkcs8: ByteArray, val publicPoint: ByteArray)

    /**
     * Returns the tablet's key pair, migrating a legacy plaintext key or creating one.
     *
     * A new identity makes every paired computer see "identity changed", so it is only created
     * when no key exists or the wrapped key is unrecoverable (for an uncertain loss, only after
     * [LOST_STRIKES] loads in a row saw it). Otherwise this throws [IdentityUnavailable].
     */
    fun load(): Keys {
        val pub = prefs.get(KEY_PUBLIC)?.let(::decode)
        val wrapped = prefs.get(KEY_WRAPPED)?.let(::decode)
        val plain = prefs.get(KEY_PRIVATE)?.let(::decode)
        val plainMatches = pub != null && plain != null && verify(plain, pub) == true

        if (pub != null && wrapped != null) {
            var lost: WrappedKeyLost? = null
            var transient: Throwable? = null
            var attempt = 0
            while (lost == null && attempt < UNWRAP_ATTEMPTS) {
                if (attempt > 0) pause(UNWRAP_RETRY_MS)
                attempt++
                try {
                    val priv = wrapper.unwrap(currentAlias(), wrapped, aad(pub))
                    when (verify(priv, pub)) {
                        true -> {
                            val stale = setOf(KEY_PRIVATE, KEY_LOST_STRIKES).filter { prefs.get(it) != null }
                            if (stale.isNotEmpty()) prefs.edit(remove = stale.toSet())
                            return Keys(priv, pub)
                        }
                        false -> lost = WrappedKeyLost("unwrapped key does not match the public key")
                        null -> transient = IllegalStateException("could not check the unwrapped key")
                    }
                } catch (e: WrappedKeyLost) {
                    // An uncertain loss may be a Keystore hiccup: retry it like one.
                    if (e.certain) lost = e else transient = e
                } catch (t: Throwable) {
                    transient = t
                }
            }
            val uncertain = transient as? WrappedKeyLost
            if (lost == null && uncertain != null) {
                val strikes = (prefs.get(KEY_LOST_STRIKES)?.toIntOrNull() ?: 0) + 1
                if (strikes < LOST_STRIKES) {
                    prefs.edit(put = mapOf(KEY_LOST_STRIKES to strikes.toString()))
                } else {
                    log("wrap key reported missing on $strikes loads in a row")
                    lost = uncertain
                }
            }
            if (lost == null) {
                log("Android Keystore could not unwrap the identity key: ${describe(transient)}")
                if (plainMatches) return Keys(plain!!, pub)
                throw IdentityUnavailable("the identity key cannot be read right now", transient)
            }
            log("wrapped identity key is unrecoverable (${describe(lost)})")
        }

        if (plainMatches) return migrate(plain!!, pub!!)
        return createNew()
    }

    /**
     * Replaces the identity. Only for an explicit user choice (paired computers must pair again);
     * the replaced blob is kept for recovery like any other replacement.
     */
    fun reset(): Keys {
        log("identity reset by the user")
        return createNew()
    }

    private fun currentAlias(): String = prefs.get(KEY_WRAP_ALIAS) ?: DEFAULT_ALIAS

    /** Wraps a legacy plaintext key; deletes the plaintext only after a verified round trip. */
    private fun migrate(plain: ByteArray, pub: ByteArray): Keys {
        val alias = currentAlias()
        try {
            val blob = wrapper.wrap(alias, plain, aad(pub))
            val ok = prefs.edit(put = mapOf(KEY_WRAPPED to encode(blob)))
            val again = prefs.get(KEY_WRAPPED)?.let(::decode)
            val verified = ok && again != null &&
                wrapper.unwrap(alias, again, aad(pub)).contentEquals(plain)
            if (verified) {
                prefs.edit(remove = setOf(KEY_PRIVATE, KEY_LOST_STRIKES))
                log("identity key moved into Android Keystore wrapping")
            } else {
                log("identity key did not survive wrapping; keeping the plaintext copy")
            }
        } catch (t: Throwable) {
            log("identity key could not be wrapped: ${describe(t)}")
        }
        return Keys(plain, pub)
    }

    private fun createNew(): Keys {
        val oldBlob = prefs.get(KEY_WRAPPED)
        val keep = HashMap<String, String>()
        var alias = currentAlias()
        if (oldBlob != null) {
            log("creating a new identity; paired computers will need to pair again")
            // Keep the first replaced identity (the one computers knew) with the public key its
            // AAD is bound to and its wrap key's alias, so it can still be recovered by hand.
            if (prefs.get(KEY_WRAPPED_OLD) == null) {
                keep[KEY_WRAPPED_OLD] = oldBlob
                prefs.get(KEY_PUBLIC)?.let { keep[KEY_PUBLIC_OLD] = it }
                keep[KEY_WRAP_ALIAS_OLD] = alias
            }
            // A fresh alias, so creating the new key can never replace the one the old blob needs
            // (below API 31 a Keystore hiccup can make an existing key look missing).
            alias = "$DEFAULT_ALIAS-${Crypto.hex(Crypto.randomBytes(8))}"
        }
        val keys = generate()
        try {
            val blob = wrapper.wrap(alias, keys.privatePkcs8, aad(keys.publicPoint))
            prefs.edit(
                put = keep + mapOf(
                    KEY_PUBLIC to encode(keys.publicPoint),
                    KEY_WRAPPED to encode(blob),
                    KEY_WRAP_ALIAS to alias,
                ),
                remove = setOf(KEY_PRIVATE, KEY_LOST_STRIKES),
            )
        } catch (t: Throwable) {
            log("Android Keystore is unusable, storing the identity key in plaintext: ${describe(t)}")
            prefs.edit(
                put = keep + mapOf(
                    KEY_PUBLIC to encode(keys.publicPoint),
                    KEY_PRIVATE to encode(keys.privatePkcs8),
                ),
                remove = setOf(KEY_WRAPPED, KEY_LOST_STRIKES),
            )
        }
        return keys
    }

    private fun describe(t: Throwable?): String =
        if (t == null) "unknown error" else "${t.javaClass.simpleName}: ${t.message}"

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
        const val KEY_WRAP_ALIAS = "wrap_alias" // Keystore alias of KEY_WRAPPED's key; absent = DEFAULT_ALIAS
        const val KEY_WRAPPED_OLD = "private_wrapped_old" // first replaced blob, kept for recovery
        const val KEY_PUBLIC_OLD = "public_old" // the public key KEY_WRAPPED_OLD is bound to
        const val KEY_WRAP_ALIAS_OLD = "wrap_alias_old" // the alias KEY_WRAPPED_OLD needs
        const val KEY_LOST_STRIKES = "wrap_lost_strikes" // loads in a row that saw an uncertain loss

        const val DEFAULT_ALIAS = "sidetab-identity-wrap"
        const val UNWRAP_ATTEMPTS = 3
        const val UNWRAP_RETRY_MS = 200L
        const val LOST_STRIKES = 3

        /** AAD binds the wrapped private key to its public key. */
        fun aad(publicPoint: ByteArray): ByteArray =
            "sidetab identity v1".toByteArray(Charsets.US_ASCII) + publicPoint

        /** True when the PKCS#8 private key parses and is the private half of publicPoint. */
        fun matches(privatePkcs8: ByteArray, publicPoint: ByteArray): Boolean =
            verify(privatePkcs8, publicPoint) == true

        /**
         * True/false for a definite answer (false also for bytes that do not parse as keys);
         * null when the check itself failed (a provider glitch), which proves nothing.
         */
        private fun verify(privatePkcs8: ByteArray, publicPoint: ByteArray): Boolean? {
            val publicKey = Crypto.decodePoint(publicPoint) ?: return false
            val privateKey = try {
                KeyFactory.getInstance("EC").generatePrivate(PKCS8EncodedKeySpec(privatePkcs8)) as? ECPrivateKey
                    ?: return false
            } catch (e: InvalidKeySpecException) {
                return false
            } catch (t: Throwable) {
                return null
            }
            return try {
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
                null
            }
        }

        /** A fresh P-256 pair as bytes. */
        fun generate(): Keys {
            val pair = Crypto.generateKeyPair()
            return Keys(pair.private.encoded, Crypto.encodePoint(pair.public as ECPublicKey))
        }
    }
}
