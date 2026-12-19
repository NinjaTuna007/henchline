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

    /** The vector as GET /api/v1/password-requests would list it. */
    private fun request() = JSONObject().put("id", vector.getString("request_id"))
        .put("commands", JSONArray(vector.getJSONArray("commands").toString()))
        .put("folder", vector.getString("folder"))
        .put("mode", vector.getString("mode")).put("prompt", vector.getString("prompt"))

    @Test fun associatedDataIsTheRequestIdAndTheCardsDigest() {
        assertArrayEquals(raw("aad"), PasswordSeal.aad(request()))
    }

    @Test fun theSealIsTheLaptopsByteForByte() {
        val sealed = PasswordSeal.seal(raw("host_public"), vector.getString("password").toByteArray(), raw("aad"),
            raw("ephemeral_private"), raw("nonce"))
        assertEquals(vector.getString("sealed"), Canonical.b64url(sealed))
        assertArrayEquals(raw("ephemeral_public"), sealed.copyOfRange(0, 32))
    }

    @Test fun anythingElseOnTheCardGivesOtherAssociatedData() {
        val changes = listOf<(JSONObject) -> Unit>(
            { it.getJSONArray("commands").put(JSONArray().put("/usr/bin/id")) },
            { it.put("folder", "/tmp") }, { it.put("mode", "stdin") }, { it.put("prompt", "Password:") })
        for (change in changes) assertFalse(raw("aad").contentEquals(PasswordSeal.aad(request().also(change))))
    }

    @Test fun eachSealIsFresh() {
        val password = "kite".toByteArray()
        val first = PasswordSeal.seal(raw("host_public"), password, raw("aad"))
        val second = PasswordSeal.seal(raw("host_public"), password, raw("aad"))
        assertEquals(32 + 12 + password.size + 16, first.size)
        assertNotEquals(Canonical.b64url(first), Canonical.b64url(second))
    }
}
