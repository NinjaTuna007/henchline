package io.github.ninjatuna007.henchline

import android.content.Context
import android.os.Build
import okhttp3.OkHttpClient
import okhttp3.internal.tls.OkHostnameVerifier
import java.net.Socket
import java.security.KeyStore
import java.security.MessageDigest
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import javax.net.ssl.HostnameVerifier
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLEngine
import javax.net.ssl.SSLSession
import javax.net.ssl.SSLSocket
import javax.net.ssl.SSLSocketFactory
import javax.net.ssl.TrustManagerFactory
import javax.net.ssl.X509ExtendedTrustManager
import javax.net.ssl.X509TrustManager

/** Hex SHA-256 of a certificate's public key (its SubjectPublicKeyInfo): what a computer's description names as
 *  tls_key_sha256. A renewed certificate with the same key gives the same one. */
fun tlsKeySha256(certificate: X509Certificate): String =
    MessageDigest.getInstance("SHA-256").digest(certificate.publicKey.encoded).joinToString("") { "%02x".format(it) }

/** A computer's address as its description writes it (tls_authority): the name, and the port unless it is 443. */
fun tlsAuthority(host: String, port: Int): String = (if (port == 443) host else "$host:$port").lowercase()

/**
 * Which certificate a connection to a computer may be answered with: one the phone's authorities vouch for under
 * that name, as for any https, or exactly the key pinned for that address, with no authority behind it and
 * whatever name it carries.
 *
 * A pin comes from the computer's own description (tls_key_sha256), signed by the key whose fingerprint the user
 * compared at pairing. So a computer serving a self-signed certificate is reached without installing an authority
 * on the phone, and nobody else's self-signed certificate passes for it. A pin adds a way in and closes none.
 *
 * pinsFor: the pinned keys (hex) for an address, none when it has none. usual: the phone's own check (the
 * system's authorities and the user's, by the app's network security config).
 */
class PinnedTrust(private val pinsFor: (authority: String) -> Set<String>, private val usual: X509TrustManager = platformTrust()) {

    /** host null: the connection doesn't say which address was asked for, so no pin applies. */
    private fun pinned(host: String?, port: Int, leaf: X509Certificate?): Boolean =
        host != null && leaf != null && tlsKeySha256(leaf) in pinsFor(tlsAuthority(host, port))

    private fun pinned(session: SSLSession?, leaf: X509Certificate?): Boolean =
        session != null && pinned(session.peerHost, session.peerPort, leaf)

    val trustManager: X509ExtendedTrustManager = object : X509ExtendedTrustManager() {
        override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String, socket: Socket) {
            try {
                if (usual is X509ExtendedTrustManager) usual.checkServerTrusted(chain, authType, socket)
                else usual.checkServerTrusted(chain, authType)
            } catch (e: CertificateException) {
                if (!pinned((socket as? SSLSocket)?.handshakeSession, chain.firstOrNull())) throw e
            }
        }

        override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String, engine: SSLEngine) {
            try {
                if (usual is X509ExtendedTrustManager) usual.checkServerTrusted(chain, authType, engine)
                else usual.checkServerTrusted(chain, authType)
            } catch (e: CertificateException) {
                if (!pinned(engine.handshakeSession, chain.firstOrNull())) throw e
            }
        }

        /** With no connection to say which address is asked for, no pin can apply. */
        override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) = usual.checkServerTrusted(chain, authType)

        // A phone presents no certificate of its own: nothing here vouches for a client
        override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String, socket: Socket) = throw CertificateException("no client certificates")
        override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String, engine: SSLEngine) = throw CertificateException("no client certificates")
        override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) = throw CertificateException("no client certificates")
        override fun getAcceptedIssuers(): Array<X509Certificate> = usual.acceptedIssuers
    }

    val socketFactory: SSLSocketFactory = SSLContext.getInstance("TLS").apply { init(null, arrayOf(trustManager), null) }.socketFactory

    /** The name on the certificate, as for any https; a pinned key is that address's whatever name it carries. */
    val hostnameVerifier = HostnameVerifier { hostname: String, session: SSLSession ->
        OkHostnameVerifier.verify(hostname, session) ||
            pinned(hostname, session.peerPort, session.peerCertificates.firstOrNull() as? X509Certificate)
    }

    companion object {
        @Volatile private var context: Context? = null

        /** Once, as the app starts (HenchlineApp): where the paired computers are kept. */
        fun attach(context: Context) { this.context = context.applicationContext }

        /** For the computers this phone is paired with: each one's pinned key, by its address. Before the app has
         *  started, before Android 13 or with multi-host off, nothing is pinned. */
        val paired = PinnedTrust({ authority ->
            val ctx = context
            if (ctx == null || Build.VERSION.SDK_INT < MultiHost.MIN_SDK || !MultiHost.enabled(ctx)) emptySet()
            else pinsOf(HostRegistry.of(ctx).all(), authority)
        })

        /** The keys the paired computers at an address pin. One being removed still counts: the phone must reach
         *  it to tell it so. Two entries at one address (paired again while the old one waits to be removed) both
         *  count: either's key is that computer's own word. */
        fun pinsOf(hosts: List<Host>, authority: String): Set<String> =
            hosts.filter { it.tlsAuthority == authority && it.tlsKeySha256.isNotEmpty() }.map { it.tlsKeySha256 }.toSet()

        /** The phone's own certificate check. */
        fun platformTrust(): X509TrustManager =
            TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm()).apply { init(null as KeyStore?) }
                .trustManagers.filterIsInstance<X509TrustManager>().first()
    }
}

/** The one place a client that talks to a computer is built: its certificate is checked by `trust` (the paired
 *  computers' pins unless said otherwise), and `configure` adds that client's own timeouts and interceptors. */
fun computerClient(trust: PinnedTrust = PinnedTrust.paired, configure: OkHttpClient.Builder.() -> Unit = {}): OkHttpClient =
    OkHttpClient.Builder().sslSocketFactory(trust.socketFactory, trust.trustManager)
        .hostnameVerifier(trust.hostnameVerifier).apply(configure).build()
