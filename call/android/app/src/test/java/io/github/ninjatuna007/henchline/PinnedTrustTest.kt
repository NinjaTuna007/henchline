package io.github.ninjatuna007.henchline

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.ByteArrayInputStream
import java.security.KeyPairGenerator
import java.security.Signature
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate
import java.security.spec.ECGenParameterSpec
import javax.net.ssl.SSLException

/** Pairing with a computer that serves its own certificate, and following it to a new one: over real TLS, with a
 *  description signed by its key. (The certificate rule itself: PinnedTrustRuleTest.) */
@Suppress("NewApi")
class PinnedTrustTest {
    private val computer = MockWebServer()
    private val hostId = "00000000-0000-4000-8000-000000000001"
    private val deviceId = "11111111-1111-4111-8111-111111111111"
    private val hostPair = KeyPairGenerator.getInstance("Ed25519").generateKeyPair()
    private val hostKey = Canonical.b64url(hostPair.public.encoded.takeLast(32).toByteArray())

    /** Its own certificate: signed by nobody, and named for another machine than the address it is reached at. */
    private val selfSigned = HeldCertificate.Builder().commonName("computer.lan").addSubjectAlternativeName("computer.lan").build()

    @After fun stop() { computer.shutdown() }

    private fun serve(certificate: HeldCertificate, vararg chain: X509Certificate) {
        computer.useHttps(HandshakeCertificates.Builder().heldCertificate(certificate, *chain).build().sslSocketFactory(), false)
        computer.start()
    }

    private val authority get() = tlsAuthority(computer.hostName, computer.port)

    private fun get(client: OkHttpClient): Int =
        client.newCall(Request.Builder().url(computer.url("/")).build()).execute().use { it.code }

    @Test fun theKeyHashIsTheOneTheComputerNames() {
        // The shared vector: the computer side (tests/call/test_pairing.py) computes the same from the same certificate
        val vector = JSONObject(javaClass.classLoader!!.getResource("tls-key-pin.json")!!.readText())
        val certificate = CertificateFactory.getInstance("X.509")
            .generateCertificate(ByteArrayInputStream(vector.getString("certificate_pem").toByteArray())) as X509Certificate
        assertEquals(vector.getString("tls_key_sha256"), tlsKeySha256(certificate))
    }

    @Test fun theAddressIsWrittenAsTheDescriptionWritesIt() {
        assertEquals("computer.example", tlsAuthority("Computer.Example", 443))
        assertEquals("computer.example:8790", tlsAuthority("computer.example", 8790))
        assertEquals("::1:8790", tlsAuthority("::1", 8790))  // as the computer writes it: no brackets
    }

    @Test fun thePinsOfAnAddressAreThoseOfEveryPairedComputerThere() {
        fun at(authority: String, pin: String, id: String, leaving: Boolean = false) =
            Host(id, "Host", "https://$authority/", authority, hostKey, deviceId, "{}", 1L, leaving, pin)
        val hosts = listOf(at("a.example:8790", "aa", "1"), at("b.example", "bb", "2"), at("c.example", "", "3"),
            at("a.example:8790", "a2", "4", leaving = true))
        assertEquals(setOf("aa", "a2"), PinnedTrust.pinsOf(hosts, "a.example:8790"))  // one being removed is still reached
        assertEquals(setOf("bb"), PinnedTrust.pinsOf(hosts, "b.example"))
        assertEquals(emptySet<String>(), PinnedTrust.pinsOf(hosts, "c.example"))  // paired, serving no certificate of its own
        assertEquals(emptySet<String>(), PinnedTrust.pinsOf(hosts, "a.example"))  // another port is another address
        assertEquals(emptySet<String>(), PinnedTrust.pinsOf(emptyList(), "a.example:8790"))
    }

    // Pairing and the description, with a computer whose description is signed by its key

    private fun descriptor(tlsKey: String?, seq: Long = 3): JSONObject {
        val base = computer.url("/").toString()
        val unsigned = JSONObject().put("schema", "henchline.host/v1").put("host_id", hostId).put("label", "Host A")
            .put("base_url", base).put("tls_authority", authority).put("api_version", "1.0").put("descriptor_seq", seq)
            .put("updated_at", "2026-12-13T12:00:00Z").put("host_signing_key", hostKey).put("host_key_algorithm", "ed25519")
            .put("min_app_version", 1).put("capabilities", JSONObject().put("chat", true))
        if (tlsKey != null) unsigned.put("tls_key_sha256", tlsKey)
        val signature = Signature.getInstance("Ed25519").run { initSign(hostPair.private); update(Canonical.jcs(unsigned)); sign() }
        return JSONObject(unsigned.toString()).put("signature", Canonical.b64url(signature))
    }

    /** The computer's routes a pairing touches: its description, the claim, and its capabilities for a refresh. */
    private fun answering(served: JSONObject) {
        computer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.requestUrl!!.encodedPath) {
                "/.well-known/henchline/v1/host" -> MockResponse().setBody(JSONObject().put("descriptor", served).toString())
                "/api/v1/pairing/claim" -> MockResponse().setResponseCode(201)
                    .setBody(JSONObject().put("host_id", hostId).put("device_id", deviceId).put("descriptor", served).toString())
                "/api/v1/capabilities" -> MockResponse().setBody(JSONObject().put("host_id", hostId).put("descriptor", served).toString())
                else -> MockResponse().setResponseCode(404)
            }
        }
    }

    private fun phoneKey(): P256Key {
        val pair = KeyPairGenerator.getInstance("EC").apply { initialize(ECGenParameterSpec("secp256r1")) }.generateKeyPair()
        return P256Key(pair.private, pair.public.encoded)
    }

    @Test fun aComputerWithItsOwnCertificateIsPairedWhenItsDescriptionNamesIt() {
        serve(selfSigned)
        val pin = tlsKeySha256(selfSigned.certificate)
        answering(descriptor(pin))
        val pairing = Pairing()  // the real transport: the test's certificates mean nothing to this machine's authorities
        val candidate = pairing.lookUp(computer.url("/"))
        assertFalse(candidate.certificateVouched)  // the dialog then says the fingerprint is all there is
        assertEquals(pin, candidate.tlsKeySha256)
        assertEquals(Canonical.fingerprint(Canonical.unb64url(hostKey)), candidate.fingerprint)  // what the user compares
        val host = pairing.claim(candidate, "ABCDE-FGHJK", { phoneKey() }, "Test phone")
        assertEquals(pin, host.tlsKeySha256)
        assertEquals(pin, Host.fromJson(host.toJson()).tlsKeySha256)  // kept with the paired computer
        computer.dispatcher = object : Dispatcher() { override fun dispatch(request: RecordedRequest) = MockResponse() }
        assertEquals(200, get(computerClient(PinnedTrust({ a -> PinnedTrust.pinsOf(listOf(host), a) }))))
    }

    @Test fun anUnvouchedCertificateItsDescriptionDoesntNameIsNotPaired() {
        serve(selfSigned)
        val other = HeldCertificate.Builder().build()
        for (named in listOf(null, tlsKeySha256(other.certificate))) {
            answering(descriptor(named))
            try {
                Pairing().lookUp(computer.url("/"))
                fail("looked up with tls_key_sha256 = $named")
            } catch (e: PairingError) {
                assertTrue(e.message, e.message!!.contains("doesn't name it"))
            }
        }
    }

    @Test fun theCodeGoesOnlyToTheKeyTheDescriptionNamed() {
        // Looked up while one certificate answered; by the time the code is typed another one does
        val named = tlsKeySha256(HeldCertificate.Builder().build().certificate)
        serve(selfSigned)
        answering(descriptor(named))
        val candidate = Candidate(computer.url("/"), descriptor(named), certificateVouched = false)
        try {
            Pairing().claim(candidate, "ABCDE-FGHJK", { phoneKey() }, "Test phone")
            fail("claimed over another certificate")
        } catch (e: PairingError) {
            assertFalse("the code may have left the phone", e.sent)
        }
        assertEquals(0, computer.requestCount)
    }

    @Test fun aClaimAnsweredWithAnotherCertificateNamedIsNotKept() {
        serve(selfSigned)
        val pin = tlsKeySha256(selfSigned.certificate)
        val candidate = Candidate(computer.url("/"), descriptor(pin), certificateVouched = false)
        answering(descriptor(tlsKeySha256(HeldCertificate.Builder().build().certificate), seq = 4))
        try {
            Pairing().claim(candidate, "ABCDE-FGHJK", { phoneKey() }, "Test phone")
            fail("kept a computer whose answer names another certificate")
        } catch (e: PairingError) {
            assertTrue(e.message, e.message!!.contains("another certificate"))
        }
    }

    @Test fun aPairedComputerSavedBeforePinsReadsAsUnpinned() {
        val old = Host(hostId, "Host A", "https://a.example/", "a.example", hostKey, deviceId, "{}", 1L).toJson()
        old.remove("tls_key_sha256")
        assertEquals("", Host.fromJson(old).tlsKeySha256)
    }

    private fun paired(pin: String, stored: JSONObject) = Host(hostId, "Host A", computer.url("/").toString(), authority,
        hostKey, deviceId, stored.toString(), 1L, tlsKeySha256 = pin)

    @Test fun aNewCertificateIsTakenOnTheComputersOwnSignedWord() {
        // Paired while it served another certificate; it now serves this one and says so in a newer description
        val before = tlsKeySha256(HeldCertificate.Builder().build().certificate)
        serve(selfSigned)
        val now = tlsKeySha256(selfSigned.certificate)
        assertNotEquals(before, now)
        answering(descriptor(now, seq = 4))
        val host = HostClient(paired(before, descriptor(before)), phoneKey()).refresh()
        assertEquals(now, host.tlsKeySha256)
    }

    @Test fun aCertificateTheComputersDescriptionDoesntNameStaysRefused() {
        val before = tlsKeySha256(HeldCertificate.Builder().build().certificate)
        serve(selfSigned)  // whoever answers here presents a key the computer's signed description doesn't name
        answering(descriptor(before, seq = 4))
        try {
            HostClient(paired(before, descriptor(before)), phoneKey()).refresh()
            fail("refreshed over a certificate nobody vouches for")
        } catch (e: SSLException) { /* as it must be */ }
    }

    @Test fun anOlderDescriptionNamingTheKeyThatAnswersIsNotTaken() {
        // A certificate the computer once served and retired: its old signed description still names it
        val current = tlsKeySha256(HeldCertificate.Builder().build().certificate)
        serve(selfSigned)
        answering(descriptor(tlsKeySha256(selfSigned.certificate), seq = 2))
        try {
            HostClient(paired(current, descriptor(current, seq = 3)), phoneKey()).refresh()
            fail("went back to a retired certificate")
        } catch (e: DescriptorRefused) {
            assertTrue(e.message, e.message!!.contains("older"))
        }
    }

    @Test fun aDifferentDescriptionUnderTheSameNumberIsNotTaken() {
        val current = tlsKeySha256(HeldCertificate.Builder().build().certificate)
        serve(selfSigned)
        answering(descriptor(tlsKeySha256(selfSigned.certificate), seq = 3))
        try {
            HostClient(paired(current, descriptor(current, seq = 3)), phoneKey()).refresh()
            fail("took another description under the number it holds")
        } catch (e: DescriptorRefused) {
            assertTrue(e.message, e.message!!.contains("same number"))
        }
    }

    @Test fun aDescriptionNotSignedByTheComputersKeyNamesNothing() {
        val before = tlsKeySha256(HeldCertificate.Builder().build().certificate)
        serve(selfSigned)
        val forged = descriptor(tlsKeySha256(selfSigned.certificate), seq = 9).put("label", "Somebody else")  // breaks its signature
        answering(forged)
        try {
            HostClient(paired(before, descriptor(before)), phoneKey()).refresh()
            fail("took a certificate on an unsigned word")
        } catch (e: DescriptorRefused) { /* as it must be */ }
    }
}
