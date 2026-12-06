package com.andresmarpz.sidetab

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import javax.crypto.AEADBadTagException

class PairingV3VectorsTest {

    private val vectors: JSONObject by lazy {
        val file = findVectors()
        JSONObject(file.readText(Charsets.UTF_8))
    }

    private fun findVectors(): File {
        var dir: File? = File(System.getProperty("user.dir") ?: ".").absoluteFile
        while (dir != null) {
            val candidate = File(dir, "docs/test-vectors/pairing-v3.json")
            if (candidate.isFile) return candidate
            dir = dir.parentFile
        }
        val fallback = File("../../docs/test-vectors/pairing-v3.json")
        assertTrue("pairing-v3.json not found from ${System.getProperty("user.dir")}", fallback.isFile)
        return fallback
    }

    private fun hex(value: String): ByteArray {
        require(value.length % 2 == 0) { "odd hex length" }
        return ByteArray(value.length / 2) {
            ((Character.digit(value[it * 2], 16) shl 4) or
                Character.digit(value[it * 2 + 1], 16)).toByte()
        }
    }

    private fun valueAt(objectValue: JSONObject, key: String): ByteArray =
        hex(objectValue.getString(key))

    private fun framePlaintext(entry: JSONObject): ByteArray = hex(entry.getString("plaintextHex"))

    private fun frameType(entry: JSONObject): Int =
        entry.getString("type").removePrefix("0x").toInt(16)

    private fun openWire(box: Crypto.AesGcmBox, entry: JSONObject): ByteArray {
        val wire = hex(entry.getString("wireHex"))
        val header = wire.copyOfRange(0, Crypto.HEADER_SIZE)
        val body = wire.copyOfRange(Crypto.HEADER_SIZE, wire.size)
        val plain = ByteArray(body.size - Crypto.TAG_SIZE)
        val size = box.openInto(frameType(entry), header, body, body.size, plain)
        return plain.copyOf(size)
    }

    @Test
    fun `derived values match the vectors`() {
        val inputs = vectors.getJSONObject("inputs")
        val keysJson = vectors.getJSONObject("keys")
        val messages = vectors.getJSONObject("messages")
        val derived = vectors.getJSONObject("derived")

        val clientStatic = Crypto.privateKeyFromScalar(valueAt(inputs, "clientStaticScalarHex"))
        val clientEphemeral = Crypto.privateKeyFromScalar(valueAt(inputs, "clientEphemeralScalarHex"))
        val clientNonce = valueAt(inputs, "clientNonceHex")
        val hostNonce = valueAt(inputs, "hostNonceHex")
        val clientStaticPublic = valueAt(keysJson, "clientStaticPublicHex")
        val clientEphemeralPublic = valueAt(keysJson, "clientEphemeralPublicHex")
        val hostStaticPublic = valueAt(keysJson, "hostStaticPublicHex")
        val hostEphemeralPublic = valueAt(keysJson, "hostEphemeralPublicHex")

        val commit = Crypto.commit(clientStaticPublic, clientEphemeralPublic, clientNonce)
        assertEquals(derived.getString("commitHex"), Crypto.hex(commit))
        assertEquals(Crypto.b64(commit), derived.getString("commitB64"))

        val session = Crypto.deriveSessionWith(
            staticPrivate = clientStatic,
            ephemeralPrivate = clientEphemeral,
            clientHelloPayload = valueAt(messages, "clientHelloHex"),
            hostHelloPayload = valueAt(messages, "hostHelloHex"),
            hostPublicKey = hostStaticPublic,
            hostEphemeralKey = hostEphemeralPublic,
            clientNonce = clientNonce,
            hostNonce = hostNonce,
        )
        assertNotNull(session)
        session!!

        assertEquals(derived.getString("transcriptHex"), Crypto.hex(session.transcript))
        assertEquals(derived.getString("kC2HHex"), Crypto.hex(session.clientToHost))
        assertEquals(derived.getString("kH2CHex"), Crypto.hex(session.hostToClient))

        val pairCode = vectors.getJSONObject("pairCode")
        assertEquals(pairCode.getString("display"), session.pairCode)

        val qr = vectors.getJSONObject("qr")
        val proof = Crypto.qrTokenProof(valueAt(qr, "tokenHex"), session.transcript)
        assertEquals(qr.getString("tokenProofHex"), Crypto.hex(proof))
        assertEquals(qr.getString("tokenProofB64url"), PairUriParser.encodeBase64UrlNoPad(proof))
    }

    @Test
    fun `frames seal and open at the vector counters`() {
        val keys = vectors.getJSONObject("derived")
        val frames = vectors.getJSONObject("frames")

        val c2h = Crypto.AesGcmBox(valueAt(keys, "kC2HHex"))
        val c2hFrames = frames.getJSONArray("c2h")
        for (index in 0 until c2hFrames.length()) {
            val entry = c2hFrames.getJSONObject(index)
            val sealed = c2h.seal(frameType(entry), framePlaintext(entry))
            assertEquals("c2h frame $index", entry.getString("wireHex"), Crypto.hex(sealed))
        }

        val h2c = Crypto.AesGcmBox(valueAt(keys, "kH2CHex"))
        val h2cFrames = frames.getJSONArray("h2c")
        for (index in 0 until h2cFrames.length()) {
            val entry = h2cFrames.getJSONObject(index)
            val sealed = h2c.seal(frameType(entry), framePlaintext(entry))
            assertEquals("h2c frame $index", entry.getString("wireHex"), Crypto.hex(sealed))
        }

        val opener = Crypto.AesGcmBox(valueAt(keys, "kC2HHex"))
        for (index in 0 until c2hFrames.length()) {
            val entry = c2hFrames.getJSONObject(index)
            assertTrue(
                "open c2h frame $index",
                framePlaintext(entry).contentEquals(openWire(opener, entry)),
            )
        }
    }

    @Test
    fun `tampered host confirm fails authentication`() {
        val keys = vectors.getJSONObject("derived")
        val negative = vectors.getJSONArray("negative")
        var entry: JSONObject? = null
        for (index in 0 until negative.length()) {
            val candidate = negative.getJSONObject(index)
            if (candidate.getString("name").contains("HOST_CONFIRM frame")) {
                entry = candidate
                break
            }
        }
        assertNotNull(entry)
        val header = hex(entry!!.getString("headerHex"))
        val body = hex(entry.getString("ciphertextAndTagHex"))
        val plain = ByteArray(body.size - Crypto.TAG_SIZE)
        val box = Crypto.AesGcmBox(valueAt(keys, "kH2CHex"))
        try {
            box.openInto(Protocol.HOST_CONFIRM, header, body, body.size, plain)
            throw AssertionError("tampered HOST_CONFIRM opened")
        } catch (_: AEADBadTagException) {
            // expected
        }
    }

    @Test
    fun `host hello rejects a spoofed id and a short nonce`() {
        val negative = vectors.getJSONArray("negative")
        for (index in 0 until negative.length()) {
            val entry = negative.getJSONObject(index)
            val name = entry.getString("name")
            if (!entry.has("hostHelloUtf8")) continue
            val hello = entry.getString("hostHelloUtf8").toByteArray(Charsets.UTF_8)
            if (name.contains("spoofed") || name.contains("id is not")) {
                assertNull("spoofed id must be rejected", Protocol.parseHostHello(hello))
            }
            if (name.contains("16-byte nonce")) {
                assertNull("short nonce must be rejected", Protocol.parseHostHello(hello))
            }
        }
    }

    @Test
    fun `a protocol 2 host is reported as outdated`() {
        val negative = vectors.getJSONArray("negative")
        for (index in 0 until negative.length()) {
            val entry = negative.getJSONObject(index)
            if (!entry.getString("name").contains("protocol 2")) continue
            val hello = Protocol.parseHostHello(
                entry.getString("hostHelloUtf8").toByteArray(Charsets.UTF_8),
            )
            assertNotNull(hello)
            assertEquals(2, hello!!.protocol)
            assertNotEquals(Protocol.VERSION, hello.protocol)
        }
    }

    @Test
    fun `the real host hello parses`() {
        val messages = vectors.getJSONObject("messages")
        val keysJson = vectors.getJSONObject("keys")
        val hello = Protocol.parseHostHello(valueAt(messages, "hostHelloHex"))
        assertNotNull(hello)
        assertEquals(keysJson.getString("hostId"), hello!!.id)
        assertEquals(3, hello.protocol)
        assertEquals(32, hello.nonce.size)
        assertTrue(hello.name.isNotEmpty())
    }

    @Test
    fun `host confirm parses only a json boolean`() {
        val plaintexts = vectors.getJSONObject("plaintexts")
        assertEquals(
            false,
            Protocol.parseHostConfirm(
                plaintexts.getString("hostConfirmKnownFalse").toByteArray(Charsets.UTF_8),
            )!!,
        )
        assertEquals(
            true,
            Protocol.parseHostConfirm(
                plaintexts.getString("hostConfirmKnownTrue").toByteArray(Charsets.UTF_8),
            )!!,
        )
        assertNull(Protocol.parseHostConfirm("{}".toByteArray(Charsets.UTF_8)))
        assertNull(Protocol.parseHostConfirm("{\"known\":\"yes\"}".toByteArray(Charsets.UTF_8)))
        assertNull(Protocol.parseHostConfirm("not json".toByteArray(Charsets.UTF_8)))
    }

    @Test
    fun `pair request payloads match the vectors`() {
        val inputs = vectors.getJSONObject("inputs")
        val plaintexts = vectors.getJSONObject("plaintexts")
        val nonce = valueAt(inputs, "clientNonceHex")
        val proof = valueAt(vectors.getJSONObject("qr"), "tokenProofHex")

        assertEquals(
            plaintexts.getString("pairRequestCode"),
            Protocol.pairRequest("code", nonce).payload.toString(Charsets.UTF_8),
        )
        assertEquals(
            plaintexts.getString("pairRequestUsb"),
            Protocol.pairRequest("usb", nonce).payload.toString(Charsets.UTF_8),
        )
        assertEquals(
            plaintexts.getString("pairRequestQr"),
            Protocol.pairRequest("qr", nonce, proof).payload.toString(Charsets.UTF_8),
        )
    }

    @Test
    fun `cleartext bye keeps its protocol key`() {
        val withProtocol = Protocol.parseCleartextBye(
            "{\"protocol\":3,\"reason\":\"invalid handshake\"}".toByteArray(Charsets.UTF_8),
        )
        assertEquals(3, withProtocol.first)
        assertEquals("invalid handshake", withProtocol.second)

        val withoutProtocol = Protocol.parseCleartextBye(
            "{\"reason\":\"invalid handshake\"}".toByteArray(Charsets.UTF_8),
        )
        assertNull(withoutProtocol.first)
        assertEquals("invalid handshake", withoutProtocol.second)
    }

    @Test
    fun `qr uri from the vectors parses`() {
        val uri = vectors.getJSONObject("qr")
        val result = PairUriParser.parse(uri.getString("uri"))
        assertTrue(result is PairUriResult.Ok)
        val parsed = (result as PairUriResult.Ok).uri
        assertEquals(vectors.getJSONObject("keys").getString("hostId"), parsed.hostId)
        assertEquals("Ada's MacBook Pro", parsed.name)
        assertEquals(uri.getInt("port"), parsed.port)
        assertEquals(
            uri.getJSONArray("addresses").let { array ->
                (0 until array.length()).map { array.getString(it) }
            },
            parsed.addresses,
        )
        assertTrue(parsed.tokenBytes.contentEquals(valueAt(uri, "tokenHex")))
    }
}
