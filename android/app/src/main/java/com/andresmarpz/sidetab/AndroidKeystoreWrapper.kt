package com.andresmarpz.sidetab

import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyPermanentlyInvalidatedException
import android.security.keystore.KeyProperties
import java.security.KeyStore
import javax.crypto.AEADBadTagException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** AES-256-GCM with non-exportable keys in Android Keystore. Blob = 12-byte IV || ciphertext+tag. */
class AndroidKeystoreWrapper : KeyWrapper {

    override fun wrap(alias: String, plain: ByteArray, aad: ByteArray): ByteArray {
        val cipher = Cipher.getInstance(TRANSFORM)
        cipher.init(Cipher.ENCRYPT_MODE, existingKey(alias) ?: createKey(alias))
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
     * Reports [WrappedKeyLost] only for a failed GCM tag, an invalidated key, or a missing key.
     * Everything else propagates as a transient failure, including UnrecoverableKeyException:
     * keystore2 (API 31+) turns every getKey error, "could not connect to Keystore" included, into
     * that exception, and these keys have no user-auth binding that could make it permanent.
     * Below API 31 a Keystore that cannot be reached reports the key as absent, so "missing" is
     * only certain from API 31 on; the vault confirms an uncertain loss over several launches.
     */
    override fun unwrap(alias: String, blob: ByteArray, aad: ByteArray): ByteArray {
        if (blob.size <= IV_SIZE + TAG_SIZE) throw WrappedKeyLost("identity blob is too short")
        val key = existingKey(alias) ?: throw WrappedKeyLost(
            "identity wrap key $alias missing",
            certain = Build.VERSION.SDK_INT >= Build.VERSION_CODES.S,
        )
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

    private fun existingKey(alias: String): SecretKey? {
        val store = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        return store.getKey(alias, null) as? SecretKey
    }

    private fun createKey(alias: String): SecretKey {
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

    private companion object {
        const val ANDROID_KEYSTORE = "AndroidKeyStore"
        const val TRANSFORM = "AES/GCM/NoPadding"
        const val IV_SIZE = 12
        const val TAG_SIZE = 16
    }
}
