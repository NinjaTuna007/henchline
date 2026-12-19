package io.github.ninjatuna007.henchline

import org.json.JSONObject
import java.security.KeyFactory
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.spec.PKCS8EncodedKeySpec
import java.security.spec.X509EncodedKeySpec
import javax.crypto.Cipher
import javax.crypto.KeyAgreement
import javax.crypto.Mac
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

/**
 * A password sealed to one computer's X25519 key (its descriptor's password_key), for one `handsfree password`
 * request: only the laptop process waiting for that request can open it, and only for the request id and the
 * commands the card showed. The same bytes as the laptop's call/password_requests.seal (tests/fixtures/
 * password-seal.json holds a vector both sides check):
 *
 *     sealed = eph_pub(32) || nonce(12) || AES-256-GCM(key, nonce, password, aad) with its 16-byte tag
 *     key    = HKDF-SHA256(X25519(eph, password_key), salt = eph_pub || password_key, info = "henchline password v1")
 *     aad    = request id (ASCII) || SHA-256(RFC 8785 JSON of {commands, folder, mode, prompt})
 *
 *     val aad = PasswordSeal.aad(request)  // the request as GET /api/v1/password-requests listed it
 *     val sealed = PasswordSeal.seal(hostKey, passwordBytes, aad)  // then POST {"sealed": b64url(sealed)}
 *
 * X25519 is the platform's XDH (Android 12+): it is only used for paired computers, which need Android 13.
 */
object PasswordSeal {
    private const val INFO = "henchline password v1"
    private const val KEY_BYTES = 32
    private const val NONCE_BYTES = 12
    // DER prefixes of an X25519 key's PKCS#8 and SubjectPublicKeyInfo forms (RFC 8410): the raw 32 bytes follow
    private val PRIVATE_PREFIX = byteArrayOf(0x30, 0x2e, 0x02, 0x01, 0x00, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x6e,
        0x04, 0x22, 0x04, 0x20)
    private val PUBLIC_PREFIX = byteArrayOf(0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x6e, 0x03, 0x21, 0x00)
    private val BASE_POINT = ByteArray(KEY_BYTES).also { it[0] = 9 }  // X25519's generator, u = 9

    /** The seal's associated data for a request as the computer listed it: its id, and everything its card shows
     *  about what runs (the commands, the folder, how the password is given), so a seal fits nothing else. */
    fun aad(request: JSONObject): ByteArray {
        val shown = JSONObject().put("commands", request.getJSONArray("commands"))
            .put("folder", request.getString("folder")).put("mode", request.getString("mode"))
            .put("prompt", request.getString("prompt"))
        return request.getString("id").toByteArray(Charsets.US_ASCII) +
            MessageDigest.getInstance("SHA-256").digest(Canonical.jcs(shown))
    }

    /** password sealed to hostKey (raw 32 bytes) for aad, with a fresh ephemeral key and nonce. */
    fun seal(hostKey: ByteArray, password: ByteArray, aad: ByteArray,
             random: SecureRandom = SecureRandom()): ByteArray {
        val ephemeral = ByteArray(KEY_BYTES).also { random.nextBytes(it) }
        try {
            return seal(hostKey, password, aad, ephemeral, ByteArray(NONCE_BYTES).also { random.nextBytes(it) })
        } finally {
            ephemeral.fill(0)
        }
    }

    /** The same with the ephemeral private key and nonce given: for the shared test vector. */
    internal fun seal(hostKey: ByteArray, password: ByteArray, aad: ByteArray, ephemeral: ByteArray,
                      nonce: ByteArray): ByteArray {
        require(hostKey.size == KEY_BYTES && ephemeral.size == KEY_BYTES && nonce.size == NONCE_BYTES)
        // The public half is X25519(ephemeral, 9): the platform makes no public key from a raw private one
        val ephemeralPublic = x25519(ephemeral, BASE_POINT)
        val shared = x25519(ephemeral, hostKey)
        val key = hkdf(shared, ephemeralPublic + hostKey)
        shared.fill(0)
        try {
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.ENCRYPT_MODE, SecretKeySpec(key, "AES"), GCMParameterSpec(128, nonce))
            cipher.updateAAD(aad)
            return ephemeralPublic + nonce + cipher.doFinal(password)
        } finally {
            key.fill(0)
        }
    }

    private fun x25519(privateRaw: ByteArray, publicRaw: ByteArray): ByteArray {
        val factory = KeyFactory.getInstance("XDH")
        val agreement = KeyAgreement.getInstance("XDH")
        agreement.init(factory.generatePrivate(PKCS8EncodedKeySpec(PRIVATE_PREFIX + privateRaw)))
        agreement.doPhase(factory.generatePublic(X509EncodedKeySpec(PUBLIC_PREFIX + publicRaw)), true)
        return agreement.generateSecret()
    }

    /** HKDF-SHA256 (RFC 5869) for one 32-byte key: extract with salt, then the first expand block. */
    private fun hkdf(secret: ByteArray, salt: ByteArray): ByteArray {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(salt, "HmacSHA256"))
        val pseudorandom = mac.doFinal(secret)
        mac.init(SecretKeySpec(pseudorandom, "HmacSHA256"))
        pseudorandom.fill(0)
        return mac.doFinal(INFO.toByteArray(Charsets.US_ASCII) + byteArrayOf(1))
    }
}
