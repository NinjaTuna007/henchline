package io.github.ninjatuna007.henchline

import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import org.json.JSONObject
import java.util.UUID

/** sent: the claim may have reached the computer (so a phone may be paired there even though this one isn't). */
class PairingError(message: String, val sent: Boolean = false) : Exception(message)

/** Failures where the request never left the phone, so the computer cannot have acted on it. */
fun neverSent(e: Throwable): Boolean =
    e is java.net.UnknownHostException || e is java.net.ConnectException || e is java.net.NoRouteToHostException ||
        e is javax.net.ssl.SSLHandshakeException

/** A computer found at an address, before pairing: what the user checks against that computer's screen.
 *  certificateVouched: an authority on the phone vouches for the certificate that answered there. When none does,
 *  the fingerprint alone says whose computer this is, and the user is told so. */
data class Candidate(val origin: HttpUrl, val descriptor: JSONObject, val certificateVouched: Boolean = true) {
    val hostId: String = descriptor.getString("host_id")
    val label: String = descriptor.getString("label")
    val hostKey: String = descriptor.getString("host_signing_key")
    val fingerprint: String = Canonical.fingerprint(Canonical.unb64url(hostKey))

    /** The key of the certificate it says it serves itself, "" when it names none. */
    val tlsKeySha256: String = descriptor.optString("tls_key_sha256")
}

/** Pairing with a computer by typing: its address, then (after comparing the fingerprint) the one-time code that
 *  `voice-call pair` shows there. Trust comes from that comparison: validated TLS alone pins nothing. A computer
 *  whose certificate no authority on the phone vouches for is paired the same way when its description, signed by
 *  the key being compared, names the key of the certificate that answered: that key is then pinned for it. */
@androidx.annotation.RequiresApi(MultiHost.MIN_SDK)
class Pairing(private val http: Http = OkHttpTransport) {
    /** "laptop.tailnet.ts.net" or a full https URL: the https origin, with a trailing slash. */
    fun origin(typed: String): HttpUrl {
        val text = typed.trim().let { if (it.contains("://")) it else "https://$it" }
        val url = text.toHttpUrlOrNull() ?: throw PairingError("That isn't an address.")
        if (!url.isHttps) throw PairingError("A computer is paired over https only.")
        return url.newBuilder().encodedPath("/").query(null).fragment(null).build()
    }

    fun lookUp(origin: HttpUrl): Candidate {
        val url = origin.newBuilder().addPathSegments(".well-known/henchline/v1/host").build()
        var vouched = true
        val answer = try {
            try { http.send("GET", url, null, emptyMap()) } catch (e: javax.net.ssl.SSLException) {
                // Its certificate isn't one the phone takes. The description is public: fetched from whoever
                // answers, and it counts below only if it names the key that answered
                vouched = false
                http.send("GET", url, null, emptyMap(), TlsPin.Unchecked)
            }
        } catch (e: Exception) {
            throw PairingError("Couldn't reach ${origin.host}: ${e.message ?: e.javaClass.simpleName}")
        }
        if (answer.code != 200) throw PairingError("${origin.host} answered ${answer.code}: is Henchline's host API on there?")
        val descriptor = answer.json().optJSONObject("descriptor") ?: throw PairingError("No Henchline host at ${origin.host}.")
        val candidate = try { Candidate(origin, descriptor, vouched) } catch (e: Exception) {
            throw PairingError("${origin.host} sent an unreadable description.")
        }
        check(descriptor, candidate.hostKey, origin, null)
        if (!vouched && (candidate.tlsKeySha256.isEmpty() || candidate.tlsKeySha256 != answer.tlsKeySha256)) {
            throw PairingError("No certificate authority on this phone vouches for ${origin.host}'s certificate, and " +
                "the computer's own description doesn't name it either.")
        }
        return candidate
    }

    /** The claim, and everything after, is answered by a certificate the phone takes or by the key named. */
    private fun pinOf(candidate: Candidate): TlsPin =
        if (candidate.tlsKeySha256.isEmpty()) TlsPin.Paired else TlsPin.Key(candidate.tlsKeySha256)

    /** Claim the code with this phone's key for that host (made by keyFor only once the code is well formed);
     *  returns the paired host to save. */
    fun claim(candidate: Candidate, typedCode: String, keyFor: () -> RequestKey, phoneLabel: String): Host {
        val code = try { Canonical.pairingCode(typedCode) } catch (e: IllegalArgumentException) {
            throw PairingError("The code is the letters and digits the computer shows.")
        }
        val key = keyFor()
        val proof = key.sign(Canonical.pairingBytes(candidate.hostId, code, key.algorithm, key.publicKey))
        val body = JSONObject().put("nonce", code).put("algorithm", key.algorithm).put("public_key", key.publicKey)
            .put("proof", Canonical.b64url(proof)).put("label", phoneLabel).toString().toByteArray()
        val url = candidate.origin.newBuilder().addPathSegments("api/v1/pairing/claim").build()
        val answer = try { http.send("POST", url, body, emptyMap(), pinOf(candidate)) } catch (e: Exception) {
            val sent = !neverSent(e)
            throw PairingError("Couldn't reach ${candidate.origin.host}: ${e.message ?: e.javaClass.simpleName}" +
                (if (sent) MAYBE_PAIRED else ""), sent)
        }
        when {
            answer.code == 201 -> {}
            answer.errorCode == "pairing_expired" -> throw PairingError("That code has expired or was used. Show a new one on the computer: voice-call pair")
            answer.errorCode == "rate_limited" -> throw PairingError("Too many tries just now. Wait a minute and try again.")
            answer.code in 400..499 -> throw PairingError("Not paired (${answer.code} ${answer.errorCode}).")
            else -> throw PairingError("Not paired (${answer.code} ${answer.errorCode})." + MAYBE_PAIRED, sent = true)
        }
        val reply = answer.json()
        val deviceId = reply.optString("device_id")
        val descriptor = reply.optJSONObject("descriptor") ?: throw PairingError("The computer sent no description." + MAYBE_PAIRED, true)
        if (reply.optString("host_id") != candidate.hostId || runCatching { UUID.fromString(deviceId) }.isFailure ||
            deviceId != deviceId.lowercase()) throw PairingError("The computer's answer doesn't match it." + MAYBE_PAIRED, true)
        try {
            check(descriptor, candidate.hostKey, candidate.origin, candidate.hostId)
            if (descriptor.optString("tls_key_sha256") != candidate.tlsKeySha256) {
                throw PairingError("The computer's answer names another certificate than its description did.")
            }
        } catch (e: PairingError) {
            throw PairingError((e.message ?: "") + MAYBE_PAIRED, true)
        }
        return Host(candidate.hostId, descriptor.getString("label"), descriptor.getString("base_url"),
            descriptor.getString("tls_authority"), candidate.hostKey, deviceId, descriptor.toString(),
            System.currentTimeMillis(), tlsKeySha256 = candidate.tlsKeySha256)
    }

    companion object {
        const val MAYBE_PAIRED = "\n\nIf that computer texted you that a phone was paired, revoke it there: " +
            "voice-call devices list, then voice-call devices revoke ID. (Trying again uses the same key.)"
    }

    /** Signed by the key, about the address it was fetched from, and (after pairing) the same host. */
    private fun check(descriptor: JSONObject, key: String, origin: HttpUrl, hostId: String?) {
        if (descriptor.optString("schema") != "henchline.host/v1") throw PairingError("Not a Henchline host description.")
        if (!HostDescriptor.verify(descriptor, key)) throw PairingError("The computer's description isn't signed by its key.")
        val authority = tlsAuthority(origin.host, origin.port)
        if (descriptor.optString("base_url") != origin.toString() || descriptor.optString("tls_authority") != authority) {
            throw PairingError("That computer says it lives at ${descriptor.optString("base_url")}, not ${origin}.")
        }
        if (hostId != null && descriptor.optString("host_id") != hostId) throw PairingError("Another computer answered.")
    }
}
