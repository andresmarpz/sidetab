package com.andresmarpz.sidetab

import java.util.Base64
import javax.crypto.AEADBadTagException
import javax.crypto.Cipher
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class IdentityVaultTest {

    private fun b64(data: ByteArray): String = Base64.getEncoder().encodeToString(data)

    private fun seed(keys: IdentityVault.Keys): MutableMap<String, String> = mutableMapOf(
        IdentityVault.KEY_PRIVATE to b64(keys.privatePkcs8),
        IdentityVault.KEY_PUBLIC to b64(keys.publicPoint),
    )

    private fun wrappedEntry(keys: IdentityVault.Keys, wrapper: KeyWrapper): String =
        b64(wrapper.wrap(keys.privatePkcs8, IdentityVault.aad(keys.publicPoint)))

    @Test
    fun `legacy plaintext key migrates to a wrapped key`() {
        val seeded = IdentityVault.generate()
        val prefs = MapPrefs(seed(seeded))
        val wrapper = SoftwareWrapper()

        val loaded = IdentityVault(prefs, wrapper).load()

        assertArrayEquals(seeded.publicPoint, loaded.publicPoint)
        assertEquals(Crypto.idFor(seeded.publicPoint), Crypto.idFor(loaded.publicPoint))
        assertArrayEquals(seeded.privatePkcs8, loaded.privatePkcs8)
        assertNotNull(prefs.values[IdentityVault.KEY_WRAPPED])
        assertNull(prefs.values[IdentityVault.KEY_PRIVATE])
        assertEquals(b64(seeded.publicPoint), prefs.values[IdentityVault.KEY_PUBLIC])

        val again = IdentityVault(prefs, wrapper).load()
        assertArrayEquals(seeded.privatePkcs8, again.privatePkcs8)
        assertArrayEquals(seeded.publicPoint, again.publicPoint)
    }

    @Test
    fun `migration keeps the plaintext key when wrapping fails`() {
        val seeded = IdentityVault.generate()
        val prefs = MapPrefs(seed(seeded))

        val loaded = IdentityVault(prefs, FailingWrapper()).load()

        assertArrayEquals(seeded.privatePkcs8, loaded.privatePkcs8)
        assertArrayEquals(seeded.publicPoint, loaded.publicPoint)
        assertNotNull(prefs.values[IdentityVault.KEY_PRIVATE])
        assertNull(prefs.values[IdentityVault.KEY_WRAPPED])
    }

    @Test
    fun `migration keeps the plaintext key when the round trip is corrupt`() {
        val seeded = IdentityVault.generate()
        val prefs = MapPrefs(seed(seeded))

        val loaded = IdentityVault(prefs, CorruptingWrapper()).load()

        assertArrayEquals(seeded.privatePkcs8, loaded.privatePkcs8)
        assertArrayEquals(seeded.publicPoint, loaded.publicPoint)
        assertNotNull(prefs.values[IdentityVault.KEY_PRIVATE])
    }

    @Test
    fun `migration keeps the plaintext key when the write does not persist`() {
        val seeded = IdentityVault.generate()
        val prefs = MapPrefs(seed(seeded), persist = false)

        val loaded = IdentityVault(prefs, SoftwareWrapper()).load()

        assertArrayEquals(seeded.privatePkcs8, loaded.privatePkcs8)
        assertNotNull(prefs.values[IdentityVault.KEY_PRIVATE])
    }

    @Test
    fun `interrupted migration finishes by removing the plaintext key`() {
        val seeded = IdentityVault.generate()
        val wrapper = SoftwareWrapper()
        val prefs = MapPrefs(seed(seeded).apply {
            put(IdentityVault.KEY_WRAPPED, wrappedEntry(seeded, wrapper))
        })

        val loaded = IdentityVault(prefs, wrapper).load()

        assertArrayEquals(seeded.privatePkcs8, loaded.privatePkcs8)
        assertArrayEquals(seeded.publicPoint, loaded.publicPoint)
        assertNull(prefs.values[IdentityVault.KEY_PRIVATE])
    }

    @Test
    fun `fresh install creates a wrapped identity that reloads unchanged`() {
        val prefs = MapPrefs()
        val wrapper = SoftwareWrapper()

        val keys = IdentityVault(prefs, wrapper).load()

        assertNotNull(prefs.values[IdentityVault.KEY_PUBLIC])
        assertNotNull(prefs.values[IdentityVault.KEY_WRAPPED])
        assertNull(prefs.values[IdentityVault.KEY_PRIVATE])
        assertTrue(IdentityVault.matches(keys.privatePkcs8, keys.publicPoint))

        val again = IdentityVault(prefs, wrapper).load()
        assertEquals(Crypto.idFor(keys.publicPoint), Crypto.idFor(again.publicPoint))
        assertArrayEquals(keys.privatePkcs8, again.privatePkcs8)
    }

    @Test
    fun `fresh install without a keystore falls back to plaintext and migrates later`() {
        val prefs = MapPrefs()

        val keys = IdentityVault(prefs, FailingWrapper()).load()

        assertNotNull(prefs.values[IdentityVault.KEY_PUBLIC])
        assertNotNull(prefs.values[IdentityVault.KEY_PRIVATE])
        assertNull(prefs.values[IdentityVault.KEY_WRAPPED])
        val oldId = Crypto.idFor(keys.publicPoint)

        val again = IdentityVault(prefs, SoftwareWrapper()).load()

        assertEquals(oldId, Crypto.idFor(again.publicPoint))
        assertArrayEquals(keys.privatePkcs8, again.privatePkcs8)
        assertNotNull(prefs.values[IdentityVault.KEY_WRAPPED])
        assertNull(prefs.values[IdentityVault.KEY_PRIVATE])
    }

    @Test
    fun `a wrapped key does not unwrap against another public key`() {
        val prefs = MapPrefs()
        val wrapper = SoftwareWrapper()
        val first = IdentityVault(prefs, wrapper).load()
        val replacement = IdentityVault.generate()

        prefs.values[IdentityVault.KEY_PUBLIC] = b64(replacement.publicPoint)
        assertNull(prefs.values[IdentityVault.KEY_PRIVATE])

        val second = IdentityVault(prefs, wrapper).load()

        assertNotEquals(Crypto.idFor(first.publicPoint), Crypto.idFor(second.publicPoint))
        assertTrue(IdentityVault.matches(second.privatePkcs8, second.publicPoint))
    }

    @Test
    fun `a transient unwrap failure never replaces the identity`() {
        val prefs = MapPrefs()
        val software = SoftwareWrapper()
        IdentityVault(prefs, software).load()
        val before = HashMap(prefs.values)
        val flaky = FlakyWrapper(software, failures = Int.MAX_VALUE)

        val thrown = try {
            IdentityVault(prefs, flaky, pause = {}).load()
            null
        } catch (e: IllegalStateException) {
            e
        }

        assertNotNull(thrown)
        assertEquals(IdentityVault.UNWRAP_ATTEMPTS, flaky.unwrapCalls)
        assertEquals(before, prefs.values)
    }

    @Test
    fun `a transient unwrap failure is retried`() {
        val prefs = MapPrefs()
        val software = SoftwareWrapper()
        val first = IdentityVault(prefs, software).load()
        val pauses = ArrayList<Long>()

        val again = IdentityVault(prefs, FlakyWrapper(software, failures = 2), pause = { pauses.add(it) }).load()

        assertArrayEquals(first.publicPoint, again.publicPoint)
        assertArrayEquals(first.privatePkcs8, again.privatePkcs8)
        assertEquals(2, pauses.size)
    }

    @Test
    fun `a transient unwrap failure falls back to a leftover plaintext key`() {
        val seeded = IdentityVault.generate()
        val software = SoftwareWrapper()
        val values = seed(seeded)
        values[IdentityVault.KEY_WRAPPED] = wrappedEntry(seeded, software)
        val prefs = MapPrefs(values)

        val loaded = IdentityVault(prefs, FlakyWrapper(software, failures = Int.MAX_VALUE), pause = {}).load()

        assertArrayEquals(seeded.privatePkcs8, loaded.privatePkcs8)
        assertNotNull(prefs.values[IdentityVault.KEY_PRIVATE])
        assertNotNull(prefs.values[IdentityVault.KEY_WRAPPED])
    }

    @Test
    fun `a lost wrap key creates a new identity and keeps the old blob`() {
        val prefs = MapPrefs()
        val software = SoftwareWrapper()
        val first = IdentityVault(prefs, software).load()
        val oldBlob = prefs.values[IdentityVault.KEY_WRAPPED]
        val oldPublic = prefs.values[IdentityVault.KEY_PUBLIC]
        val gone = FlakyWrapper(software, failures = Int.MAX_VALUE) { WrappedKeyLost("alias missing") }

        val second = IdentityVault(prefs, gone, pause = {}).load()

        assertEquals(1, gone.unwrapCalls)
        assertNotEquals(Crypto.idFor(first.publicPoint), Crypto.idFor(second.publicPoint))
        assertEquals(oldBlob, prefs.values[IdentityVault.KEY_WRAPPED_OLD])
        assertEquals(oldPublic, prefs.values[IdentityVault.KEY_PUBLIC_OLD])
        assertNotEquals(oldBlob, prefs.values[IdentityVault.KEY_WRAPPED])
    }

    @Test
    fun `matches rejects a mismatched pair and garbage`() {
        val first = IdentityVault.generate()
        val second = IdentityVault.generate()

        assertTrue(IdentityVault.matches(first.privatePkcs8, first.publicPoint))
        assertFalse(IdentityVault.matches(first.privatePkcs8, second.publicPoint))
        assertFalse(IdentityVault.matches(ByteArray(8), first.publicPoint))
        assertFalse(IdentityVault.matches(first.privatePkcs8, ByteArray(65)))
    }

    private class MapPrefs(
        val values: MutableMap<String, String> = HashMap(),
        var persist: Boolean = true,
    ) : IdentityPrefs {
        override fun get(key: String): String? = values[key]

        override fun edit(put: Map<String, String>, remove: Set<String>): Boolean {
            if (!persist) return false
            values.putAll(put)
            values.keys.removeAll(remove)
            return true
        }
    }

    /** The same blob format as the Android wrapper: 12-byte IV || ciphertext+tag. */
    private class SoftwareWrapper : KeyWrapper {
        private val key = SecretKeySpec(Crypto.randomBytes(32), "AES")

        override fun wrap(plain: ByteArray, aad: ByteArray): ByteArray {
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.ENCRYPT_MODE, key)
            cipher.updateAAD(aad)
            return cipher.iv + cipher.doFinal(plain)
        }

        override fun unwrap(blob: ByteArray, aad: ByteArray): ByteArray {
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, blob.copyOfRange(0, 12)))
            cipher.updateAAD(aad)
            try {
                return cipher.doFinal(blob, 12, blob.size - 12)
            } catch (e: AEADBadTagException) {
                throw WrappedKeyLost("bad tag", e) // as AndroidKeystoreWrapper does
            }
        }
    }

    /** Wraps with [inner]; unwrap fails [failures] times with [error] before delegating. */
    private class FlakyWrapper(
        private val inner: KeyWrapper,
        var failures: Int,
        private val error: () -> Throwable = { IllegalStateException("keystore2 binder died") },
    ) : KeyWrapper {
        var unwrapCalls = 0

        override fun wrap(plain: ByteArray, aad: ByteArray): ByteArray = inner.wrap(plain, aad)

        override fun unwrap(blob: ByteArray, aad: ByteArray): ByteArray {
            unwrapCalls++
            if (failures > 0) {
                failures--
                throw error()
            }
            return inner.unwrap(blob, aad)
        }
    }

    private class FailingWrapper : KeyWrapper {
        override fun wrap(plain: ByteArray, aad: ByteArray): ByteArray =
            throw IllegalStateException("keystore unavailable")

        override fun unwrap(blob: ByteArray, aad: ByteArray): ByteArray =
            throw IllegalStateException("keystore unavailable")
    }

    private class CorruptingWrapper : KeyWrapper {
        override fun wrap(plain: ByteArray, aad: ByteArray): ByteArray = plain.copyOf()

        override fun unwrap(blob: ByteArray, aad: ByteArray): ByteArray = blob.copyOf().also {
            it[0] = (it[0].toInt() xor 1).toByte()
        }
    }
}
