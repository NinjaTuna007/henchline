package io.github.ninjatuna007.henchline

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Test

/** PasswordSeal makes, byte for byte, the seal the laptop's call/password_requests.seal makes from the same inputs
 *  (tests/fixtures/password-seal.json): the laptop opens what the phone seals. */
class PasswordSealTest {
    private val vector = JSONObject(javaClass.classLoader!!.getResource("password-seal.json")!!.readText())
    private fun raw(name: String) = Canonical.unb64url(vector.getString(name))

    @Test fun associatedDataIsTheRequestIdAndTheCommandsDigest() {
        assertArrayEquals(raw("aad"), PasswordSeal.aad(vector.getString("request_id"), vector.getJSONArray("commands")))
    }

    @Test fun theSealIsTheLaptopsByteForByte() {
        val sealed = PasswordSeal.seal(raw("host_public"), vector.getString("password").toByteArray(), raw("aad"),
            raw("ephemeral_private"), raw("nonce"))
        assertEquals(vector.getString("sealed"), Canonical.b64url(sealed))
        assertArrayEquals(raw("ephemeral_public"), sealed.copyOfRange(0, 32))
    }

    @Test fun otherCommandsGiveOtherAssociatedData() {
        val other = JSONArray(vector.getJSONArray("commands").toString()).put(JSONArray().put("/usr/bin/id"))
        assertFalse(raw("aad").contentEquals(PasswordSeal.aad(vector.getString("request_id"), other)))
    }

    @Test fun eachSealIsFresh() {
        val password = "kite".toByteArray()
        val first = PasswordSeal.seal(raw("host_public"), password, raw("aad"))
        val second = PasswordSeal.seal(raw("host_public"), password, raw("aad"))
        assertEquals(32 + 12 + password.size + 16, first.size)
        assertNotEquals(Canonical.b64url(first), Canonical.b64url(second))
    }
}
