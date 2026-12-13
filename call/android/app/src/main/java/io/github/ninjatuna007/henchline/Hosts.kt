package io.github.ninjatuna007.henchline

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/** One computer this phone is paired with. Its signing key is pinned from the pairing (and the fingerprint the
 *  user compared); the descriptor is the last one it signed. revocationPending: the user removed it while it
 *  was unreachable, so this phone is still authorized there and keeps its key until the host acknowledges.
 *  tlsKeySha256: the key of the certificate it serves itself, as its description names it (tls_key_sha256), ""
 *  when it names none (behind Tailscale or a proxy): connections to it take that key too (PinnedTrust), beside any
 *  certificate an authority on the phone vouches for under its name, which a pin doesn't shut out. */
data class Host(
    val hostId: String,
    val label: String,
    val baseUrl: String,
    val tlsAuthority: String,
    val hostKey: String,
    val deviceId: String,
    val descriptor: String,
    val pairedAt: Long,
    val revocationPending: Boolean = false,
    val tlsKeySha256: String = "",
) {
    val fingerprint: String get() = Canonical.fingerprint(Canonical.unb64url(hostKey))

    fun toJson(): JSONObject = JSONObject().put("host_id", hostId).put("label", label).put("base_url", baseUrl)
        .put("tls_authority", tlsAuthority).put("host_key", hostKey).put("device_id", deviceId)
        .put("descriptor", descriptor).put("paired_at", pairedAt).put("revocation_pending", revocationPending)
        .put("tls_key_sha256", tlsKeySha256)

    companion object {
        fun fromJson(o: JSONObject) = Host(o.getString("host_id"), o.getString("label"), o.getString("base_url"),
            o.getString("tls_authority"), o.getString("host_key"), o.getString("device_id"), o.getString("descriptor"),
            o.getLong("paired_at"), o.optBoolean("revocation_pending"), o.optString("tls_key_sha256"))
    }
}

/** The paired computers, in one small file written whole (temp file, then rename). Order: as paired. Every read
 *  and write holds one lock for the whole process (instances are made per use), so no write is lost to another. */
class HostRegistry(private val file: File) {
    fun all(): List<Host> = synchronized(LOCK) {
        try {
            val array = JSONArray(file.readText())
            (0 until array.length()).map { Host.fromJson(array.getJSONObject(it)) }
        } catch (e: java.io.FileNotFoundException) {
            emptyList()
        }
    }

    fun get(hostId: String): Host? = all().firstOrNull { it.hostId == hostId }

    fun put(host: Host) = synchronized(LOCK) { write(all().filter { it.hostId != host.hostId } + host) }

    /** A background look's result, kept only if it still applies: the same pairing (key, device, when paired: not
     *  removed and paired again meanwhile), not being removed, and no older a description than the one kept (Check
     *  now may have saved a newer one meanwhile). True when kept; otherwise nothing is written. */
    fun replace(host: Host): Boolean = synchronized(LOCK) {
        val now = all()
        val kept = now.firstOrNull { it.hostId == host.hostId } ?: return false
        if (kept.revocationPending || kept.hostKey != host.hostKey || kept.deviceId != host.deviceId ||
            kept.pairedAt != host.pairedAt || seq(host) < seq(kept)) return false
        // The same number with other content is not a newer description (the client refuses one too)
        if (seq(host) == seq(kept) && !sameDescription(host, kept)) return false
        write(now.map { if (it.hostId == host.hostId) host else it })
        true
    }

    /** A change to a computer as it is stored now (not to a copy read earlier): the result, or null when it isn't
     *  paired (nothing written). */
    fun update(hostId: String, change: (Host) -> Host): Host? = synchronized(LOCK) {
        val now = all()
        val kept = now.firstOrNull { it.hostId == hostId } ?: return null
        val changed = change(kept)
        write(now.map { if (it.hostId == hostId) changed else it })
        changed
    }

    fun remove(hostId: String) = synchronized(LOCK) { write(all().filter { it.hostId != hostId }) }

    private fun sameDescription(a: Host, b: Host): Boolean = try {
        Canonical.jcs(org.json.JSONObject(a.descriptor)).contentEquals(Canonical.jcs(org.json.JSONObject(b.descriptor)))
    } catch (e: Exception) { a.descriptor == b.descriptor }

    private fun seq(host: Host): Long = try { org.json.JSONObject(host.descriptor).optLong("descriptor_seq", 0) } catch (e: Exception) { 0 }

    private fun write(hosts: List<Host>) {
        val temp = File(file.parentFile, "${file.name}.tmp")
        temp.writeText(JSONArray().apply { hosts.forEach { put(it.toJson()) } }.toString())
        if (!temp.renameTo(file)) throw java.io.IOException("could not save $file")
    }

    companion object {
        private val LOCK = Any()

        fun of(context: Context) = HostRegistry(File(context.filesDir, "hosts.json"))
    }
}
