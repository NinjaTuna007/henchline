package io.github.ninjatuna007.henchline

import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** A computer whose kept description predates its password key is looked at again once, until a text asks. */
@Suppress("NewApi")  // the card is Android 13+ on a phone; this is plain logic on the JVM
class PasswordRequestCardTest {
    private val key = ByteArray(32) { it.toByte() }

    private fun host(id: String, withKey: Boolean): Host {
        val descriptor = JSONObject().put("host_id", id).put("descriptor_seq", if (withKey) 2 else 1)
        if (withKey) descriptor.put("password_key", Canonical.b64url(key))
        return Host(id, "kite", "https://kite.example/", "kite.example", "hostkey", "device", descriptor.toString(), 1L)
    }

    @Test fun aKeptKeyIsUsedWithoutLookingAgain() {
        var looks = 0
        val found = PasswordRequestCard.withKey(host("host-a", true)) { looks++; null }
        assertArrayEquals(key, found!!.second)
        assertEquals(0, looks)
    }

    @Test fun aMissingKeyIsLookedForOnceUntilATextAsks() {
        var looks = 0
        val old = host("host-b", false)
        val found = PasswordRequestCard.withKey(old) { looks++; host("host-b", true) }
        assertArrayEquals(key, found!!.second)
        assertEquals(2, JSONObject(found.first.descriptor).getInt("descriptor_seq"))  // the new description is used
        assertNull(PasswordRequestCard.withKey(old) { looks++; null })
        assertEquals(1, looks)
        PasswordRequestCard.textArrived("Your build is done")
        assertNull(PasswordRequestCard.withKey(old) { looks++; null })
        assertEquals(1, looks)
        PasswordRequestCard.textArrived(PasswordRequestCard.ASKING_TEXT + " install foo. Answer it in Henchline.")
        assertNull(PasswordRequestCard.withKey(old) { looks++; old })  // looked at again; still no key
        assertEquals(2, looks)
    }

    @Test fun aFailedLookIsNoKey() {
        assertNull(PasswordRequestCard.withKey(host("host-c", false)) { throw java.io.IOException("offline") })
    }

    @Test fun allAskpassSaysSoOnceInTheHeader() {
        val (header, under) = PasswordRequestCard.whereItGoes("stdin", "", listOf(true, true))
        assertEquals("The password goes to sudo when it asks (sudo -A), never to the command's input.", header)
        assertEquals(listOf(null, null), under)
    }

    @Test fun noAskpassKeepsTheInputHeader() {
        val (header, under) = PasswordRequestCard.whereItGoes("stdin", "", listOf(false))
        assertEquals("The password goes to the command's input.", header)
        assertEquals(listOf<String?>(null), under)
    }

    @Test fun mixedSaysItUnderEachCommand() {
        val (header, under) = PasswordRequestCard.whereItGoes("stdin", "", listOf(true, false))
        assertEquals("Each command below says where the password goes.", header)
        assertEquals(listOf("Here sudo takes the password when it asks (sudo -A); this command's input gets nothing.",
            "This command gets it on its input."), under)
    }
}
