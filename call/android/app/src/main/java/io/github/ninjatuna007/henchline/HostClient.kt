package io.github.ninjatuna007.henchline

import okhttp3.ConnectionPool
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.security.SecureRandom
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.UUID
import java.util.concurrent.TimeUnit
import javax.net.ssl.HostnameVerifier
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLSocketFactory
import javax.net.ssl.X509TrustManager

/** The phone's clock is too far from the computer's for a signed request (the host allows 120 s either way). */
class ClockSkew(val seconds: Long, label: String) : Exception(
    "This phone's clock is ${kotlin.math.abs(seconds)} s ${if (seconds > 0) "behind" else "ahead of"} $label's. " +
        "Turn on automatic date and time in the phone's settings (and check the computer's clock).")

/** A control for something the computer doesn't offer: disabled, never tried. */
class CapabilityMissing(val capability: String, label: String) : Exception("$label doesn't offer $capability.")

/** The computer answered with a description it didn't sign with its pinned key, an older one, or another host's. */
class DescriptorRefused(why: String) : Exception(why)

/** tlsKeySha256: the key of the certificate that answered, said only for a TlsPin.Unchecked fetch (null otherwise). */
data class HttpAnswer(val code: Int, val body: String, val tlsKeySha256: String? = null) {
    fun json(): JSONObject = try { JSONObject(body) } catch (e: Exception) { JSONObject() }
    val errorCode: String get() = json().optJSONObject("error")?.optString("code") ?: ""
}

/** Which certificate one request may be answered with, beyond the paired computers' pins (PinnedTrust.paired). */
sealed interface TlsPin {
    /** Nothing more: a certificate the phone's authorities vouch for, or a paired computer's pinned key. */
    object Paired : TlsPin

    /** Also exactly this key: a computer being paired, whose description named it, before it is kept. */
    data class Key(val sha256: String) : TlsPin

    /** Any certificate, to fetch a computer's description and nothing else: the answer says which key gave it
     *  (HttpAnswer.tlsKeySha256), and the description must then name that key to count for anything. */
    object Unchecked : TlsPin
}

/** How requests leave the phone; tests stand in a fake host. */
fun interface Http {
    /** pin: which certificate may answer. A stand-in that does no TLS of its own has none to check. */
    fun send(method: String, url: HttpUrl, body: ByteArray?, headers: Map<String, String>, pin: TlsPin): HttpAnswer

    /** To a paired computer, or one an authority vouches for. */
    fun send(method: String, url: HttpUrl, body: ByteArray?, headers: Map<String, String>): HttpAnswer =
        send(method, url, body, headers, TlsPin.Paired)
}

/** HTTPS to a computer, and no redirects: a signed request goes exactly where it was signed for, or nowhere. */
object OkHttpTransport : Http {
    private val client = computerClient {
        followRedirects(false).followSslRedirects(false).connectTimeout(10, TimeUnit.SECONDS).readTimeout(30, TimeUnit.SECONDS)
    }

    /** Takes any certificate and notes the one presented: for one TlsPin.Unchecked fetch. (OkHttp's own record of
     *  the handshake drops a certificate it can't trace to an authority.) */
    private class Anyone : X509TrustManager {
        @Volatile var presented: X509Certificate? = null
        override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) { presented = chain.firstOrNull() }
        override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) =
            throw CertificateException("no client certificates")
        override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
    }

    /** One request under a certificate rule of its own: on a connection nothing else will use, closed once `ask` is
     *  done with it, answered or not. (A pool that keeps no idle connection would not do: over HTTP/2, OkHttp 4.12
     *  closes its socket as the body's last byte is read, before the end of the stream is seen, and the last read
     *  fails.) */
    private fun <T> once(factory: SSLSocketFactory, trust: X509TrustManager, names: HostnameVerifier, ask: (OkHttpClient) -> T): T {
        val oneOff = client.newBuilder().sslSocketFactory(factory, trust).hostnameVerifier(names)
            .connectionPool(ConnectionPool(1, 1, TimeUnit.SECONDS)).build()
        try { return ask(oneOff) } finally { oneOff.connectionPool.evictAll() }
    }

    override fun send(method: String, url: HttpUrl, body: ByteArray?, headers: Map<String, String>, pin: TlsPin): HttpAnswer {
        require(url.isHttps) { "a computer is only reached over https" }
        val request = Request.Builder().url(url).apply {
            headers.forEach { (k, v) -> header(k, v) }
            val payload = body?.toRequestBody("application/json".toMediaType())
            method(method, payload ?: if (method == "POST" || method == "PUT") ByteArray(0).toRequestBody() else null)
        }.build()
        fun answer(through: OkHttpClient, presented: () -> X509Certificate? = { null }): HttpAnswer =
            through.newCall(request).execute().use { HttpAnswer(it.code, it.body?.string() ?: "", presented()?.let(::tlsKeySha256)) }
        return when (pin) {
            TlsPin.Paired -> answer(client)
            is TlsPin.Key -> {
                val here = tlsAuthority(url.host, url.port)
                val trust = PinnedTrust({ authority -> if (authority == here) setOf(pin.sha256) else emptySet() })
                once(trust.socketFactory, trust.trustManager, trust.hostnameVerifier) { answer(it) }
            }
            TlsPin.Unchecked -> {
                // Nothing of the phone's goes to whoever answers: a plain fetch
                require(method == "GET" && body == null && headers.isEmpty()) { "only a description is fetched unchecked" }
                val anyone = Anyone()
                val factory = SSLContext.getInstance("TLS").apply { init(null, arrayOf(anyone), null) }.socketFactory
                once(factory, anyone, { _, _ -> true }) { answer(it) { anyone.presented } }
            }
        }
    }
}

/** The headers that sign one request to a paired computer, as it checks them on /api/v1 and (when it offers
 *  legacy_routes) on its own routes. url: exactly as it will be sent (its encoded path and query are signed).
 *  bodySha256: hex digest of the exact bytes sent. */
fun signedHeaders(host: Host, key: RequestKey, method: String, url: HttpUrl, bodySha256: String,
                  requestId: String = UUID.randomUUID().toString(),
                  timestamp: Long = System.currentTimeMillis() / 1000): Map<String, String> {
    val nonce = Canonical.b64url(ByteArray(16).also { SecureRandom().nextBytes(it) })
    val message = Canonical.requestBytes("1.0", host.hostId, "https", host.tlsAuthority, method,
        url.encodedPath, url.encodedQuery ?: "", ByteArray(0), host.deviceId, timestamp, nonce, requestId, bodySha256)
    return mapOf(
        "X-Henchline-Api-Version" to "1.0", "X-Henchline-Host" to host.hostId,
        "X-Henchline-Device" to host.deviceId, "X-Henchline-Timestamp" to timestamp.toString(),
        "X-Henchline-Nonce" to nonce, "X-Henchline-Request-Id" to requestId,
        "X-Henchline-Signature" to Canonical.b64url(key.sign(message)))
}

/** Signed requests to one paired computer (the host's v1 API). Multi-host only: Android 13+. */
@androidx.annotation.RequiresApi(MultiHost.MIN_SDK)
class HostClient(
    private val host: Host,
    private val key: RequestKey,
    private val http: Http = OkHttpTransport,
    private val clock: () -> Long = { System.currentTimeMillis() / 1000 },
) {
    /** segments: the path below the host's base URL, one element per segment, not yet encoded. What is signed is
     *  what OkHttp will send: the built URL's encodedPath and encodedQuery. */
    fun call(method: String, segments: List<String>, query: List<Pair<String, String>> = emptyList(),
             body: ByteArray? = null, requestId: String = UUID.randomUUID().toString()): HttpAnswer {
        val url = host.baseUrl.toHttpUrl().newBuilder().apply {
            segments.forEach { addPathSegment(it) }
            query.forEach { (k, v) -> addQueryParameter(k, v) }
        }.build()
        val timestamp = clock()
        val headers = signedHeaders(host, key, method, url, Canonical.sha256Hex(body ?: ByteArray(0)), requestId, timestamp)
        val answer = http.send(method, url, body, headers)
        val error = answer.json().optJSONObject("error")
        if (answer.code == 401 && error?.optString("code") == "timestamp_out_of_window" && error.has("server_time")) {
            throw ClockSkew(error.getLong("server_time") - timestamp, host.label)
        }
        val named = answer.json().optString("host_id", "")
        if (answer.code in 200..299 && named.isNotEmpty() && named != host.hostId) {
            throw java.io.IOException("the computer answered as another host")  // never trusted, never shown
        }
        return answer
    }

    /** What the last verified descriptor offers. Unknown names are off: a capability is never inferred. */
    fun offers(capability: String): Boolean =
        try { JSONObject(host.descriptor).optJSONObject("capabilities")?.optBoolean(capability, false) ?: false } catch (e: Exception) { false }

    /** Before a control acts: CapabilityMissing when the computer doesn't offer it. */
    fun require(capability: String) {
        if (!offers(capability)) throw CapabilityMissing(capability, host.label)
    }

    /** The computer's current signed descriptor (GET /api/v1/capabilities): signed by the pinned key, for this host,
     *  and never an older sequence. A new address in it is accepted (it is signed by the pinned key). Returns the
     *  host to save. */
    fun refresh(): Host {
        val answer = try { call("GET", listOf("api", "v1", "capabilities")) } catch (e: javax.net.ssl.SSLException) {
            return refreshOverNewCertificate() ?: throw e
        }
        if (answer.code != 200) throw java.io.IOException("${host.label} answered ${answer.code} ${answer.errorCode}")
        return accepted(answer.json().optJSONObject("descriptor") ?: throw DescriptorRefused("No description in the answer."))
    }

    /** The computer now answers with a certificate this phone doesn't take (a new self-signed one: the one kept is
     *  pinned by its key). Its description is then fetched from whoever answers, with nothing of the phone's sent,
     *  and counts exactly when it passes the usual checks (signed by the pinned host key, this host, no older) and
     *  names the very key that answered: the computer's own word for its new certificate. null when it doesn't
     *  name it; DescriptorRefused when it isn't the computer's. */
    private fun refreshOverNewCertificate(): Host? {
        val url = host.baseUrl.toHttpUrl().newBuilder().addPathSegments(".well-known/henchline/v1/host").build()
        val answer = http.send("GET", url, null, emptyMap(), TlsPin.Unchecked)
        val descriptor = answer.json().optJSONObject("descriptor") ?: return null
        val named = descriptor.optString("tls_key_sha256")
        if (answer.code != 200 || named.isEmpty() || named != answer.tlsKeySha256) return null
        return accepted(descriptor)
    }

    /** A description the computer sent, checked: the host to save. */
    private fun accepted(descriptor: JSONObject): Host {
        if (!HostDescriptor.verify(descriptor, host.hostKey)) throw DescriptorRefused("${host.label}'s description isn't signed by its pinned key.")
        if (descriptor.optString("host_id") != host.hostId) throw DescriptorRefused("Another computer's description came back.")
        val stored = try { JSONObject(host.descriptor) } catch (e: Exception) { JSONObject() }
        val before = stored.optLong("descriptor_seq", 0)
        val seq = descriptor.optLong("descriptor_seq", 0)
        if (seq < before) throw DescriptorRefused("${host.label} sent an older description ($seq < $before): ignored.")
        if (seq == before && stored.has("signature") && !Canonical.jcs(descriptor).contentEquals(Canonical.jcs(stored))) {
            throw DescriptorRefused("${host.label} sent a different description under the same number ($seq): ignored.")
        }
        val (baseUrl, authority) = origin(descriptor.optString("base_url"), descriptor.optString("tls_authority"))
        return host.copy(label = descriptor.optString("label", host.label), baseUrl = baseUrl, tlsAuthority = authority,
            descriptor = descriptor.toString(), tlsKeySha256 = descriptor.optString("tls_key_sha256"))
    }

    /** A signed address is still checked as pairing checks a typed one: a bare https origin whose authority is
     *  exactly the tls_authority beside it. */
    private fun origin(baseUrl: String, tlsAuthority: String): Pair<String, String> {
        val url = baseUrl.toHttpUrlOrNull() ?: throw DescriptorRefused("${host.label} sent an unreadable address.")
        if (!url.isHttps || url.toString() != baseUrl || url.encodedPath != "/" || url.query != null ||
            url.username.isNotEmpty() || url.password.isNotEmpty() || tlsAuthority != tlsAuthority(url.host, url.port)) {
            throw DescriptorRefused("${host.label} sent an address that isn't a bare https origin matching its authority.")
        }
        return baseUrl to tlsAuthority
    }

    /** Before this phone forgets the host: the host stops trusting this phone's key. True when it has (or already
     *  had); false when it couldn't be asked (offline), so the removal stays pending. */
    fun revokeSelf(): Boolean = try {
        val answer = call("DELETE", listOf("api", "v1", "devices", host.deviceId))
        // device_revoked: already revoked there. Unknown device: the host has no such device any more (removed by
        // its owner, or its database replaced): nothing there trusts this key either.
        answer.code == 200 || answer.errorCode == "device_revoked" ||
            (answer.code == 401 && answer.json().optJSONObject("error")?.optString("reason") == "unknown_device")
    } catch (e: java.io.IOException) {
        false
    }
}
