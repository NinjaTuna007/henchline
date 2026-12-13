package io.github.ninjatuna007.henchline

import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.fail
import org.junit.Test
import java.net.InetAddress
import java.security.cert.X509Certificate
import javax.net.ssl.SSLException

/** A computer's certificate is taken when the phone's authorities vouch for it under its name, or when its key is
 *  one pinned for that address: over real TLS, against a computer serving each kind. The same cases run on the
 *  laptop (testDebugUnitTest, the JVM's TLS) and on a phone (the androidTest set, Android's own TLS). */
class PinnedTrustRuleTest {
    private val computer = MockWebServer()

    /** Its own certificate: signed by nobody, and named for another machine than the address it is reached at. */
    private val selfSigned = HeldCertificate.Builder().commonName("computer.lan").addSubjectAlternativeName("computer.lan").build()
    private val pin = tlsKeySha256(selfSigned.certificate)

    @After fun stop() { computer.shutdown() }

    private fun serve(certificate: HeldCertificate, vararg chain: X509Certificate) {
        computer.useHttps(HandshakeCertificates.Builder().heldCertificate(certificate, *chain).build().sslSocketFactory(), false)
        computer.start()
    }

    private val authority get() = tlsAuthority(computer.hostName, computer.port)

    private fun only(authority: String, key: String) = PinnedTrust({ if (it == authority) setOf(key) else emptySet() })
    private val nothingPinned = PinnedTrust({ emptySet() })

    private fun get(client: OkHttpClient): Int =
        client.newCall(Request.Builder().url(computer.url("/")).build()).execute().use { it.code }

    private fun refused(client: OkHttpClient) {
        try { get(client); fail("the certificate was taken") } catch (e: SSLException) { /* as it must be */ }
        assertEquals("a request went to a computer whose certificate was refused", 0, computer.requestCount)
    }

    /** The phone's own check, standing on one authority of the test's. */
    private fun vouchedBy(root: HeldCertificate) = HandshakeCertificates.Builder().addTrustedCertificate(root.certificate).build().trustManager

    @Test fun aPinnedKeyIsTakenWithNoAuthorityAndWhateverNameItCarries() {
        serve(selfSigned)
        computer.enqueue(MockResponse().setBody("hello"))
        assertEquals(200, get(computerClient(only(authority, pin))))
    }

    @Test fun withoutAPinForThatAddressAnUnvouchedCertificateIsRefused() {
        serve(selfSigned)
        refused(computerClient(nothingPinned))
        refused(computerClient(only("another.computer:8790", pin)))
        refused(computerClient(only(tlsAuthority(computer.hostName, computer.port + 1), pin)))  // the same name, another port
    }

    @Test fun anotherKeyThanThePinnedOneIsRefused() {
        serve(selfSigned)
        refused(computerClient(only(authority, tlsKeySha256(HeldCertificate.Builder().commonName("computer.lan").build().certificate))))
    }

    @Test fun aCertificateAnAuthorityVouchesForNeedsNoPinButItsNameMustFit() {
        val root = HeldCertificate.Builder().certificateAuthority(0).build()
        val name = InetAddress.getByName("localhost").canonicalHostName  // where the test computer is reached, known before it starts
        serve(HeldCertificate.Builder().signedBy(root).addSubjectAlternativeName(name).build())
        computer.enqueue(MockResponse())
        assertEquals(200, get(computerClient(PinnedTrust({ emptySet() }, vouchedBy(root)))))
    }

    @Test fun aVouchedCertificateUnderAnotherNameIsRefusedUnlessItsKeyIsPinned() {
        val root = HeldCertificate.Builder().certificateAuthority(0).build()
        val elsewhere = HeldCertificate.Builder().signedBy(root).addSubjectAlternativeName("elsewhere.example").build()
        serve(elsewhere)
        refused(computerClient(PinnedTrust({ emptySet() }, vouchedBy(root))))
        computer.enqueue(MockResponse())
        assertEquals(200, get(computerClient(PinnedTrust({ setOf(tlsKeySha256(elsewhere.certificate)) }, vouchedBy(root)))))
    }

    @Test fun theCallSocketsClientChecksTheSameWay() {
        serve(selfSigned)
        refused(callSocketClient({ it.proceed(it.request()) }, nothingPinned))
        computer.enqueue(MockResponse())
        assertEquals(200, get(callSocketClient({ it.proceed(it.request()) }, only(authority, pin))))
    }

    // The transport's two rules of its own (the certificates here mean nothing to this machine's authorities)

    @Test fun anUncheckedFetchSaysWhichKeyAnswered() {
        serve(selfSigned)
        computer.enqueue(MockResponse().setBody("{}"))
        val answer = OkHttpTransport.send("GET", computer.url("/"), null, emptyMap(), TlsPin.Unchecked)
        assertEquals(200, answer.code)
        assertEquals(pin, answer.tlsKeySha256)
    }

    @Test fun aRequestForOneKeyReachesThatKeyOnly() {
        serve(selfSigned)
        val other = tlsKeySha256(HeldCertificate.Builder().build().certificate)
        try {
            OkHttpTransport.send("POST", computer.url("/"), "secret".toByteArray(), emptyMap(), TlsPin.Key(other))
            fail("sent to another key than the one named")
        } catch (e: SSLException) { /* as it must be */ }
        assertEquals(0, computer.requestCount)
        computer.enqueue(MockResponse())
        val answer = OkHttpTransport.send("POST", computer.url("/"), "secret".toByteArray(), emptyMap(), TlsPin.Key(pin))
        assertEquals(200, answer.code)
        assertEquals(null, answer.tlsKeySha256)  // only an unchecked fetch says the key
    }

    @Test fun onlyABareFetchGoesUnchecked() {
        val url = "https://computer.example/".toHttpUrl()  // refused before anything is sent: nothing answers there
        for (attempt in listOf<() -> HttpAnswer>(
            { OkHttpTransport.send("POST", url, null, emptyMap(), TlsPin.Unchecked) },
            { OkHttpTransport.send("GET", url, "x".toByteArray(), emptyMap(), TlsPin.Unchecked) },
            { OkHttpTransport.send("GET", url, null, mapOf("Authorization" to "x"), TlsPin.Unchecked) },
        )) {
            try { attempt(); fail("went unchecked") } catch (e: IllegalArgumentException) { /* as it must be */ }
        }
    }
}
