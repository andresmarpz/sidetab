package com.andresmarpz.sidetab

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyPermanentlyInvalidatedException
import android.security.keystore.KeyProperties
import java.security.KeyStore
import java.security.UnrecoverableKeyException
import javax.crypto.AEADBadTagException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** AES-256-GCM with a non-exportable key in Android Keystore. Blob = 12-byte IV || ciphertext+tag. */
class AndroidKeystoreWrapper(private val alias: String = ALIAS) : KeyWrapper {

    override fun wrap(plain: ByteArray, aad: ByteArray): ByteArray {
        val cipher = Cipher.getInstance(TRANSFORM)
        cipher.init(Cipher.ENCRYPT_MODE, key(create = true))
        cipher.updateAAD(aad)
        val iv = cipher.iv
        if (iv.size != IV_SIZE) throw IllegalStateException("unexpected GCM IV length ${iv.size}")
        val sealed = cipher.doFinal(plain)
        val out = ByteArray(iv.size + sealed.size)
        System.arraycopy(iv, 0, out, 0, iv.size)
        System.arraycopy(sealed, 0, out, iv.size, sealed.size)
        return out
    }

    /**
     * Only a missing/unusable key or a failed GCM tag is reported as [WrappedKeyLost]; anything
     * else (a keystore2 binder hiccup after an OTA, say) propagates so the caller retries rather
     * than replacing the tablet's identity.
     */
    override fun unwrap(blob: ByteArray, aad: ByteArray): ByteArray {
        if (blob.size <= IV_SIZE + TAG_SIZE) throw WrappedKeyLost("identity blob is too short")
        val key = try {
            key(create = false)
        } catch (e: UnrecoverableKeyException) {
            throw WrappedKeyLost("identity wrap key is unrecoverable", e)
        } ?: throw WrappedKeyLost("identity wrap key missing")
        val cipher = Cipher.getInstance(TRANSFORM)
        try {
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, blob.copyOfRange(0, IV_SIZE)))
            cipher.updateAAD(aad)
            return cipher.doFinal(blob, IV_SIZE, blob.size - IV_SIZE)
        } catch (e: KeyPermanentlyInvalidatedException) {
            throw WrappedKeyLost("identity wrap key was invalidated", e)
        } catch (e: AEADBadTagException) {
            throw WrappedKeyLost("identity blob failed authentication", e)
        }
    }

    private fun key(create: Boolean): SecretKey? {
        val store = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        (store.getKey(alias, null) as? SecretKey)?.let { return it }
        if (!create) return null
        // No user-auth requirement: the app must reconnect unattended.
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        generator.init(
            KeyGenParameterSpec.Builder(
                alias,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build(),
        )
        return generator.generateKey()
    }

    companion object {
        const val ALIAS = "sidetab-identity-wrap"
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val TRANSFORM = "AES/GCM/NoPadding"
        private const val IV_SIZE = 12
        private const val TAG_SIZE = 16
    }
}
