package com.andresmarpz.sidetab

import android.content.Context
import android.util.Log
import java.io.IOException
import java.math.BigInteger
import java.security.AlgorithmParameters
import java.security.KeyFactory
import java.security.KeyPairGenerator
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.interfaces.ECPrivateKey
import java.security.interfaces.ECPublicKey
import java.security.spec.ECGenParameterSpec
import java.security.spec.ECParameterSpec
import java.security.spec.ECPoint
import java.security.spec.ECPrivateKeySpec
import java.security.spec.ECPublicKeySpec
import java.security.spec.PKCS8EncodedKeySpec
import java.util.Base64
import java.util.Locale
import javax.crypto.Cipher
import javax.crypto.KeyAgreement
import javax.crypto.Mac
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

/**
 * P-256 identities, the pairing handshake and the AES-256-GCM record layer of docs/pairing.md.
 * Only javax.crypto/java.security are used, so the platform providers do the heavy lifting.
 */
object Crypto {

    const val KEY_SIZE = 32
    const val POINT_SIZE = 65
    const val TAG_SIZE = 16
    const val HEADER_SIZE = 5
    const val NONCE_SIZE = 12

    const val PROTOCOL_VERSION = 3
    const val NONCE_LEN = 32
    const val COMMIT_LEN = 32
    const val QR_TOKEN_LEN = 16
    const val QR_PROOF_LEN = 32
    const val HOST_CONFIRM_TIMEOUT_MS = 5_000

    private val COMMIT_LABEL = "sidetab v3 commit".toByteArray(Charsets.UTF_8)
    private val INFO_C2H = "sidetab v3 client to host".toByteArray(Charsets.UTF_8)
    private val INFO_H2C = "sidetab v3 host to client".toByteArray(Charsets.UTF_8)
    private val PAIR_CODE_LABEL = "sidetab v3 pair code".toByteArray(Charsets.UTF_8)
    private val QR_PROOF_LABEL = "sidetab v3 qr pair".toByteArray(Charsets.UTF_8)

    private const val CURVE = "secp256r1"
    private const val P_HEX = "FFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF"
    private const val B_HEX = "5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B"
    private val P = BigInteger(P_HEX, 16)
    private val B = BigInteger(B_HEX, 16)
    private val THREE = BigInteger.valueOf(3)
    private val random = SecureRandom()

    private val params: ECParameterSpec by lazy {
        val parameters = AlgorithmParameters.getInstance("EC")
        parameters.init(ECGenParameterSpec(CURVE))
        parameters.getParameterSpec(ECParameterSpec::class.java)
    }

    // --- bytes ---

    fun randomBytes(size: Int): ByteArray = ByteArray(size).also { random.nextBytes(it) }

    fun sha256(data: ByteArray): ByteArray =
        MessageDigest.getInstance("SHA-256").digest(data)

    fun hex(data: ByteArray): String {
        val out = StringBuilder(data.size * 2)
        for (byte in data) out.append("%02x".format(byte.toInt() and 0xFF))
        return out.toString()
    }

    fun b64(data: ByteArray): String =
        Base64.getEncoder().encodeToString(data)

    fun unb64(text: String): ByteArray? = try {
        Base64.getDecoder().decode(text)
    } catch (t: Throwable) {
        null
    }

    // --- P-256 ---

    fun generateKeyPair(): java.security.KeyPair {
        val generator = KeyPairGenerator.getInstance("EC")
        generator.initialize(ECGenParameterSpec(CURVE), random)
        return generator.generateKeyPair()
    }

    /** SEC1 uncompressed point: 0x04 || X || Y. */
    fun encodePoint(publicKey: ECPublicKey): ByteArray {
        require(publicKey.params.curve == params.curve) { "not a P-256 key" }
        val size = (publicKey.params.curve.field.fieldSize + 7) / 8
        val out = ByteArray(1 + 2 * size)
        out[0] = 4
        val point = publicKey.w
        writeFixed(point.affineX, out, 1, size)
        writeFixed(point.affineY, out, 1 + size, size)
        return out
    }

    /**
     * Parses and validates a peer point. Rejecting points off the curve keeps an invalid-curve
     * attack from leaking the static key through the ECDH result.
     */
    fun decodePoint(encoded: ByteArray): ECPublicKey? {
        if (encoded.size != POINT_SIZE || encoded[0] != 4.toByte()) return null
        val x = BigInteger(1, encoded.copyOfRange(1, 33))
        val y = BigInteger(1, encoded.copyOfRange(33, 65))
        if (x >= P || y >= P) return null
        val left = y.multiply(y).mod(P)
        val right = x.multiply(x).multiply(x).subtract(THREE.multiply(x)).add(B).mod(P)
        if (left != right) return null
        return try {
            KeyFactory.getInstance("EC")
                .generatePublic(ECPublicKeySpec(ECPoint(x, y), params)) as ECPublicKey
        } catch (t: Throwable) {
            null
        }
    }

    fun ecdh(privateKey: ECPrivateKey, peer: ECPublicKey): ByteArray {
        val agreement = KeyAgreement.getInstance("ECDH")
        agreement.init(privateKey)
        agreement.doPhase(peer, true)
        return fixedLength(agreement.generateSecret(), KEY_SIZE)
    }

    private fun fixedLength(value: ByteArray, size: Int): ByteArray = when {
        value.size == size -> value
        value.size < size -> ByteArray(size).also {
            System.arraycopy(value, 0, it, size - value.size, value.size)
        }
        value.size == size + 1 && value[0] == 0.toByte() -> value.copyOfRange(1, value.size)
        else -> throw IllegalStateException("unexpected ECDH output length ${value.size}")
    }

    private fun writeFixed(value: BigInteger, out: ByteArray, offset: Int, size: Int) {
        val bytes = value.toByteArray()
        val start = if (bytes.size > size) bytes.size - size else 0
        val length = bytes.size - start
        System.arraycopy(bytes, start, out, offset + size - length, length)
    }

    // --- HKDF-SHA256 ---

    fun hkdfExtract(salt: ByteArray, ikm: ByteArray): ByteArray {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(if (salt.isEmpty()) ByteArray(32) else salt, "HmacSHA256"))
        return mac.doFinal(ikm)
    }

    fun hkdfExpand(prk: ByteArray, info: String, length: Int): ByteArray =
        hkdfExpand(prk, info.toByteArray(Charsets.UTF_8), length)

    fun hkdfExpand(prk: ByteArray, info: ByteArray, length: Int): ByteArray {
        val out = ByteArray(length)
        var previous = ByteArray(0)
        var offset = 0
        var counter = 1
        while (offset < length) {
            val mac = Mac.getInstance("HmacSHA256")
            mac.init(SecretKeySpec(prk, "HmacSHA256"))
            mac.update(previous)
            mac.update(info)
            mac.update(counter.toByte())
            previous = mac.doFinal()
            val take = minOf(previous.size, length - offset)
            System.arraycopy(previous, 0, out, offset, take)
            offset += take
            counter++
        }
        return out
    }

    fun commit(staticPub: ByteArray, ephemeralPub: ByteArray, nonce: ByteArray): ByteArray {
        val digest = MessageDigest.getInstance("SHA-256")
        digest.update(COMMIT_LABEL)
        digest.update(staticPub)
        digest.update(ephemeralPub)
        digest.update(nonce)
        return digest.digest()
    }

    fun qrTokenProof(token: ByteArray, transcript: ByteArray): ByteArray {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(token, "HmacSHA256"))
        mac.update(QR_PROOF_LABEL)
        mac.update(transcript)
        return mac.doFinal()
    }

    fun pairCode(prk: ByteArray, clientNonce: ByteArray, hostNonce: ByteArray): String {
        val info = ByteArray(PAIR_CODE_LABEL.size + clientNonce.size + hostNonce.size)
        System.arraycopy(PAIR_CODE_LABEL, 0, info, 0, PAIR_CODE_LABEL.size)
        System.arraycopy(clientNonce, 0, info, PAIR_CODE_LABEL.size, clientNonce.size)
        System.arraycopy(
            hostNonce,
            0,
            info,
            PAIR_CODE_LABEL.size + clientNonce.size,
            hostNonce.size,
        )
        val okm = hkdfExpand(prk, info, 8)
        var value = 0L
        for (index in 0 until 8) value = (value shl 8) or (okm[index].toLong() and 0xFF)
        val code = java.lang.Long.remainderUnsigned(value, 1_000_000L).toInt()
        return String.format(Locale.US, "%03d %03d", code / 1000, code % 1000)
    }

    fun idFor(publicKeyBytes: ByteArray): String =
        hex(sha256(publicKeyBytes).copyOf(16))

    // --- frame header ---

    fun header(type: Int, length: Int): ByteArray = ByteArray(HEADER_SIZE).also {
        it[0] = type.toByte()
        it[1] = (length ushr 24).toByte()
        it[2] = (length ushr 16).toByte()
        it[3] = (length ushr 8).toByte()
        it[4] = length.toByte()
    }

    fun readLength(header: ByteArray): Int =
        ((header[1].toInt() and 0xFF) shl 24) or
            ((header[2].toInt() and 0xFF) shl 16) or
            ((header[3].toInt() and 0xFF) shl 8) or
            (header[4].toInt() and 0xFF)

    // --- record layer ---

    /** One direction of a connection: a reused Cipher and a per-direction u64 counter. */
    class AesGcmBox(keyBytes: ByteArray) {
        private val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        private val key = SecretKeySpec(keyBytes, "AES")
        private val nonce = ByteArray(NONCE_SIZE)
        private val headerBuf = ByteArray(HEADER_SIZE)
        private var counter = 0L

        init {
            require(keyBytes.size == KEY_SIZE) { "AES-256 needs 32 key bytes" }
        }

        private fun init(mode: Int) {
            if (counter >= MAX_FRAMES) throw IOException("frame counter exhausted")
            val n = counter++
            nonce.fill(0)
            val at = nonce.size - 8
            var value = n
            for (index in 0 until 8) {
                nonce[at + 7 - index] = (value and 0xFF).toByte()
                value = value ushr 8
            }
            cipher.init(mode, key, GCMParameterSpec(128, nonce))
        }

        fun seal(type: Int, payload: ByteArray): ByteArray {
            val out = ByteArray(HEADER_SIZE + payload.size + TAG_SIZE)
            sealInto(type, payload, 0, payload.size, out)
            return out
        }

        /** Seals a payload into [out] without allocating; returns the wire length (header + tag). */
        fun sealInto(type: Int, payload: ByteArray, offset: Int, length: Int, out: ByteArray): Int {
            val wire = length + TAG_SIZE
            val header = headerBuf
            header[0] = type.toByte()
            header[1] = (wire ushr 24).toByte()
            header[2] = (wire ushr 16).toByte()
            header[3] = (wire ushr 8).toByte()
            header[4] = wire.toByte()
            init(Cipher.ENCRYPT_MODE)
            cipher.updateAAD(header)
            System.arraycopy(header, 0, out, 0, HEADER_SIZE)
            val written = cipher.doFinal(payload, offset, length, out, HEADER_SIZE)
            check(written == wire) { "GCM wrote $written of $wire" }
            return HEADER_SIZE + wire
        }

        /** Decrypts into [plain] and returns the payload length. Authentication failure throws. */
        fun openInto(
            type: Int,
            header: ByteArray,
            ciphertext: ByteArray,
            cipherLength: Int,
            plain: ByteArray,
        ): Int {
            init(Cipher.DECRYPT_MODE)
            cipher.updateAAD(header)
            return cipher.doFinal(ciphertext, 0, cipherLength, plain, 0)
        }
    }

    class SecureChannel(clientToHost: ByteArray, hostToClient: ByteArray) {
        private val outgoing = AesGcmBox(clientToHost)
        private val incoming = AesGcmBox(hostToClient)

        fun seal(type: Int, payload: ByteArray): ByteArray = outgoing.seal(type, payload)

        fun sealInto(type: Int, payload: ByteArray, offset: Int, length: Int, out: ByteArray): Int =
            outgoing.sealInto(type, payload, offset, length, out)

        fun openInto(
            type: Int,
            header: ByteArray,
            ciphertext: ByteArray,
            cipherLength: Int,
            plain: ByteArray,
        ): Int = incoming.openInto(type, header, ciphertext, cipherLength, plain)
    }

    // --- handshake ---

    class SessionKeys(
        val clientToHost: ByteArray,
        val hostToClient: ByteArray,
        val pairCode: String,
        val transcript: ByteArray,
    )

    fun deriveSession(
        identity: Identity,
        ephemeralPrivate: ECPrivateKey,
        clientHelloPayload: ByteArray,
        hostHelloPayload: ByteArray,
        hostPublicKey: ByteArray,
        hostEphemeralKey: ByteArray,
        clientNonce: ByteArray,
        hostNonce: ByteArray,
    ): SessionKeys? = deriveSessionWith(
        staticPrivate = identity.privateKey,
        ephemeralPrivate = ephemeralPrivate,
        clientHelloPayload = clientHelloPayload,
        hostHelloPayload = hostHelloPayload,
        hostPublicKey = hostPublicKey,
        hostEphemeralKey = hostEphemeralKey,
        clientNonce = clientNonce,
        hostNonce = hostNonce,
    )

    fun deriveSessionWith(
        staticPrivate: ECPrivateKey,
        ephemeralPrivate: ECPrivateKey,
        clientHelloPayload: ByteArray,
        hostHelloPayload: ByteArray,
        hostPublicKey: ByteArray,
        hostEphemeralKey: ByteArray,
        clientNonce: ByteArray,
        hostNonce: ByteArray,
    ): SessionKeys? {
        val hostStatic = decodePoint(hostPublicKey) ?: return null
        val hostEphemeral = decodePoint(hostEphemeralKey) ?: return null
        val dh1 = ecdh(ephemeralPrivate, hostEphemeral)
        val dh2 = ecdh(staticPrivate, hostEphemeral)
        val dh3 = ecdh(ephemeralPrivate, hostStatic)
        val ikm = ByteArray(dh1.size + dh2.size + dh3.size)
        System.arraycopy(dh1, 0, ikm, 0, dh1.size)
        System.arraycopy(dh2, 0, ikm, dh1.size, dh2.size)
        System.arraycopy(dh3, 0, ikm, dh1.size + dh2.size, dh3.size)
        val transcript = sha256(
            u32be(clientHelloPayload.size) + clientHelloPayload +
                u32be(hostHelloPayload.size) + hostHelloPayload,
        )
        val prk = hkdfExtract(transcript, ikm)
        try {
            return SessionKeys(
                clientToHost = hkdfExpand(prk, INFO_C2H, KEY_SIZE),
                hostToClient = hkdfExpand(prk, INFO_H2C, KEY_SIZE),
                pairCode = pairCode(prk, clientNonce, hostNonce),
                transcript = transcript,
            )
        } finally {
            ikm.fill(0)
            prk.fill(0)
            dh1.fill(0)
            dh2.fill(0)
            dh3.fill(0)
        }
    }

    private fun u32be(value: Int): ByteArray = byteArrayOf(
        (value ushr 24).toByte(),
        (value ushr 16).toByte(),
        (value ushr 8).toByte(),
        value.toByte(),
    )

    fun privateKeyFromScalar(scalar: ByteArray): ECPrivateKey =
        KeyFactory.getInstance("EC")
            .generatePrivate(ECPrivateKeySpec(BigInteger(1, scalar), params)) as ECPrivateKey

    /** Decrypt cost for 64 KB frames, for the emulator measurement in logcat. */
    fun benchmark(): String {
        val payload = ByteArray(64 * 1024) { (it * 31).toByte() }
        val key = ByteArray(KEY_SIZE) { (it * 7).toByte() }
        val sender = AesGcmBox(key)
        val receiver = AesGcmBox(key)
        val header = header(Protocol.FRAME, payload.size + TAG_SIZE)
        val plain = ByteArray(payload.size)
        repeat(40) {
            val frame = sender.seal(Protocol.FRAME, payload)
            val cipher = frame.copyOfRange(HEADER_SIZE, frame.size)
            receiver.openInto(Protocol.FRAME, header, cipher, cipher.size, plain)
        }
        val frames = 300
        val sealed = ArrayList<ByteArray>(frames)
        val sealStarted = System.nanoTime()
        repeat(frames) {
            val frame = sender.seal(Protocol.FRAME, payload)
            val cipher = ByteArray(frame.size - HEADER_SIZE)
            System.arraycopy(frame, HEADER_SIZE, cipher, 0, cipher.size)
            sealed.add(cipher)
        }
        val sealNs = System.nanoTime() - sealStarted
        val decryptStarted = System.nanoTime()
        for (cipher in sealed) {
            val written = receiver.openInto(Protocol.FRAME, header, cipher, cipher.size, plain)
            if (written != payload.size) throw IllegalStateException("short decrypt")
        }
        val decryptNs = System.nanoTime() - decryptStarted
        val perFrameUs = decryptNs / 1000.0 / frames
        val mbPerSecond = frames * payload.size / (decryptNs / 1e9) / (1024.0 * 1024.0)
        val corePercent = if (mbPerSecond > 0) 10.0 / mbPerSecond * 100.0 else -1.0
        return String.format(
            Locale.US,
            "crypto: decrypt %d x 64 KB in %.1f ms, %.1f us per frame, %.1f MB/s, " +
                "80 Mbps uses %.2f%% of a core; seal %.1f ms",
            frames,
            decryptNs / 1e6,
            perFrameUs,
            mbPerSecond,
            corePercent,
            sealNs / 1e6,
        )
    }

    private const val MAX_FRAMES = 1L shl 31
}

/** The tablet's long-term P-256 identity. The private key is stored wrapped by an Android Keystore AES key. */
class Identity(val privateKey: ECPrivateKey, val publicKey: ECPublicKey) {

    val publicKeyBytes: ByteArray = Crypto.encodePoint(publicKey)
    val publicKeyBase64: String = Crypto.b64(publicKeyBytes)
    val id: String = Crypto.idFor(publicKeyBytes)

    companion object {
        private const val PREFS = "sidetab_identity"

        /**
         * The stored identity (migrating or creating it as needed).
         * Throws [IdentityUnavailable] when it exists but cannot be read right now.
         */
        fun load(context: Context): Identity = fromKeys(vault(context).load())

        /** Replaces the identity: only on an explicit user choice, computers must pair again. */
        fun reset(context: Context): Identity = fromKeys(vault(context).reset())

        private fun vault(context: Context): IdentityVault {
            val shared = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            val prefs = object : IdentityPrefs {
                override fun get(key: String): String? = shared.getString(key, null)

                override fun edit(put: Map<String, String>, remove: Set<String>): Boolean {
                    val editor = shared.edit()
                    for ((key, value) in put) editor.putString(key, value)
                    for (key in remove) editor.remove(key)
                    return editor.commit()
                }
            }
            return IdentityVault(prefs, AndroidKeystoreWrapper(), log = { Log.w("Sidetab", it) })
        }

        private fun fromKeys(keys: IdentityVault.Keys): Identity {
            val privateKey = KeyFactory.getInstance("EC")
                .generatePrivate(PKCS8EncodedKeySpec(keys.privatePkcs8)) as ECPrivateKey
            val publicKey = Crypto.decodePoint(keys.publicPoint)
                ?: throw IllegalStateException("stored identity has an invalid public key")
            return Identity(privateKey, publicKey)
        }

        fun create(): Identity {
            val pair = Crypto.generateKeyPair()
            return Identity(pair.private as ECPrivateKey, pair.public as ECPublicKey)
        }
    }
}


