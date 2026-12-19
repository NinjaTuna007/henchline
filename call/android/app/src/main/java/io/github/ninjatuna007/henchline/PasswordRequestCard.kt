package io.github.ninjatuna007.henchline

import android.app.Activity
import android.app.AlertDialog
import android.content.res.ColorStateList
import android.graphics.drawable.GradientDrawable
import android.os.Handler
import android.os.Looper
import android.text.Editable
import android.text.InputType
import android.text.method.PasswordTransformationMethod
import android.text.TextWatcher
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.widget.Button
import android.widget.EditText
import android.widget.ImageButton
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.annotation.RequiresApi
import org.json.JSONArray
import org.json.JSONObject
import java.nio.CharBuffer
import java.util.concurrent.atomic.AtomicBoolean

/**
 * A paired computer's `handsfree password` request, answered on the phone: who asks and from which folder, what
 * for, and every command exactly as the computer will run it (untruncated monospace, scrolled sideways), with a red
 * "runs anything" line under a command that runs a shell or an interpreter. The user types the password and Sends
 * it, sealed to that computer (PasswordSeal), or Refuses. The window is FLAG_SECURE: no screenshot and no picture in
 * Recents while it is up.
 *
 * The request comes from GET /api/v1/password-requests on the computer, one of:
 *
 *     {"id": "3f…", "asker": "Claude, in henchline", "folder": "/home/…", "for": "install foo",
 *      "commands": [["/usr/bin/sudo", "-S", "-k", "./setup.sh"]], "writable": [["./setup.sh"]], "mode": "stdin",
 *      "prompt": "", "expires_at": "2026-12-19T12:05:00Z"}
 *
 * writable: per command, the files it names that the agent could change: each gets a red line too.
 *
 * and the answer goes to POST /api/v1/password-requests/{id}. MainActivity calls lookFor(activity) as it polls the
 * laptop's texts; a request is asked about once per app run unless the card was closed without an answer.
 */
@RequiresApi(MultiHost.MIN_SDK)
class PasswordRequestCard(
    private val activity: Activity,
    private val host: Host,
    private val key: RequestKey,
    private val hostKey: ByteArray,  // its descriptor's password_key (HostDescriptor.passwordKey)
    private val request: JSONObject,
) {
    private val id = request.optString("id")
    private val commands = request.optJSONArray("commands") ?: JSONArray()
    private val main = Handler(Looper.getMainLooper())
    private lateinit var dialog: AlertDialog
    private lateinit var field: EditText
    private lateinit var send: Button
    private lateinit var refuse: Button

    private fun dp(v: Int) = (v * activity.resources.displayMetrics.density).toInt()

    private fun line(words: String, colour: Int, size: Float = 14f, top: Int = 8) = TextView(activity).apply {
        text = words; textSize = size; setTextColor(activity.getColor(colour))
        layoutParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT).apply { topMargin = dp(top) }
    }

    fun show() {
        showing.set(true)
        val body = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL; setPadding(dp(20), dp(18), dp(20), dp(12))
        }
        val asker = request.optString("asker").ifEmpty { "An agent" }
        body.addView(line("$asker needs a password", R.color.text, 18f, 0))
        body.addView(line("For: ${request.optString("for")}", R.color.text, 15f))
        val folder = ShownCommand.visible(request.optString("folder"))
        val prompt = ShownCommand.visible(request.optString("prompt"))
        body.addView(line("On ${host.label}, in $folder", R.color.muted, 13f, 4))
        val askpass = (0 until commands.length()).map { request.optJSONArray("askpass")?.optBoolean(it) == true }
        val (header, under) = whereItGoes(request.optString("mode"), prompt, askpass)
        body.addView(line(header + if (commands.length() > 1) " The commands run in order and stop at the first " +
            "that fails." else "", R.color.muted, 13f, 4))
        for (i in 0 until commands.length()) {
            val words = commands.optJSONArray(i) ?: JSONArray()
            val argv = (0 until words.length()).map { words.optString(it) }
            body.addView(codeBlock(activity, ShownCommand.shown(argv)),
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT).apply { topMargin = dp(10) })
            under[i]?.let { body.addView(line(it, R.color.muted, 13f, 4)) }
            val changeable = request.optJSONArray("writable")?.optJSONArray(i) ?: JSONArray()
            for (j in 0 until changeable.length()) {
                val path = ShownCommand.shown(listOf(changeable.optString(j)))
                body.addView(line("Runs $path, which the agent can change.", R.color.hang, 13f, 4))
            }
            if (ShownCommand.runsAnything(argv)) body.addView(line("Runs anything: this command can run any program.",
                R.color.hang, 13f, 4))
        }
        body.addView(line("Answer by ${until()}. Each answer is used once.", R.color.muted, 13f, 10))
        field = EditText(activity).apply {
            // setSingleLine first: it sets its own transformation, which would replace the password dots
            setSingleLine()
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            transformationMethod = PasswordTransformationMethod.getInstance()
            hint = "Password"
            setTextColor(activity.getColor(R.color.text)); setHintTextColor(activity.getColor(R.color.muted))
        }
        // Hidden each time the card opens: it is answered away from the desk, where someone may see the screen.
        // The eye is for checking a long password before Send, since a wrong one can count toward a lockout.
        val show = ImageButton(activity).apply {
            setImageResource(R.drawable.ic_eye)
            imageTintList = ColorStateList.valueOf(activity.getColor(R.color.cyan))
            background = null
            contentDescription = "Show the password"
            setOnClickListener {
                val hidden = field.transformationMethod is PasswordTransformationMethod
                field.transformationMethod = if (hidden) null else PasswordTransformationMethod.getInstance()
                field.setSelection(field.text.length)
                setImageResource(if (hidden) R.drawable.ic_eye_off else R.drawable.ic_eye)
                contentDescription = if (hidden) "Hide the password" else "Show the password"
            }
        }
        body.addView(LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            addView(field, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
            addView(show, LinearLayout.LayoutParams(dp(48), dp(48)).apply { marginStart = dp(4) })
        }, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT).apply { topMargin = dp(8) })
        refuse = button("Refuse", solid = false) { answer(JSONObject().put("refused", true), "Refused") }
        send = button("Send", solid = true) { sendPassword() }.apply { isEnabled = false; alpha = 0.4f }
        body.addView(LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.END
            addView(refuse, LinearLayout.LayoutParams(dp(100), dp(44)))
            addView(send, LinearLayout.LayoutParams(dp(100), dp(44)).apply { marginStart = dp(8) })
        }, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT).apply { topMargin = dp(12) })
        // Send only with something typed: an empty try can lock an account (kinit's admin, for one)
        field.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
            override fun afterTextChanged(s: Editable?) {
                send.isEnabled = !s.isNullOrEmpty(); send.alpha = if (send.isEnabled) 1f else 0.4f
            }
        })
        dialog = AlertDialog.Builder(activity).setView(ScrollView(activity).apply { addView(body) })
            .setCancelable(false).create()
        // Out of screenshots, screen recordings and the Recents picture, on the card and the screen behind it
        dialog.window?.setFlags(WindowManager.LayoutParams.FLAG_SECURE, WindowManager.LayoutParams.FLAG_SECURE)
        activity.window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        dialog.window?.setBackgroundDrawable(GradientDrawable().apply {
            setColor(activity.getColor(R.color.surface)); cornerRadius = dp(20).toFloat()
        })
        dialog.setOnDismissListener {
            field.text.clear()
            main.removeCallbacksAndMessages(null)
            activity.window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
            showing.set(false)
        }
        dialog.show()
        expiresInMs()?.let { left ->
            main.postDelayed({ if (dialog.isShowing) close("Expired", answered = true) }, left)
        }
    }

    private fun button(words: String, solid: Boolean, act: () -> Unit) = Button(activity).apply {
        text = words; isAllCaps = false; textSize = 16f; stateListAnimator = null
        setTextColor(activity.getColor(if (solid) R.color.navy else R.color.cyan))
        background = GradientDrawable().apply {
            cornerRadius = dp(18).toFloat()
            if (solid) setColor(activity.getColor(R.color.cyan)) else setStroke(dp(1), activity.getColor(R.color.cyan))
        }
        contentDescription = "$words: the password request from ${host.label}"
        setOnClickListener { act() }
    }

    /** The typed password, UTF-8, out of the field (which is cleared) and sealed for this request; the copies this
     *  code holds are overwritten once the seal is made. */
    private fun sendPassword() {
        val typed = field.text
        if (typed.isEmpty()) return
        val chars = CharArray(typed.length).also { typed.getChars(0, typed.length, it, 0) }
        typed.clear()
        val encoded = Charsets.UTF_8.newEncoder().encode(CharBuffer.wrap(chars))
        chars.fill('\u0000')
        val password = ByteArray(encoded.remaining()).also { encoded.get(it) }
        encoded.array().fill(0)
        val sealed = try {
            PasswordSeal.seal(hostKey, password, PasswordSeal.aad(request))
        } catch (e: Exception) {
            null
        } finally {
            password.fill(0)
        }
        if (sealed == null) return close("Couldn't seal it on this phone", answered = false)
        answer(JSONObject().put("sealed", Canonical.b64url(sealed)), "Sent")
    }

    private fun answer(body: JSONObject, done: String) {
        refuse.isEnabled = false; send.isEnabled = false; field.isEnabled = false
        Thread {
            val got = try {
                HostClient(host, key).call("POST", listOf("api", "v1", "password-requests", id),
                    body = body.toString().toByteArray())
            } catch (e: Exception) {
                null
            }
            activity.runOnUiThread {
                when (got?.code) {
                    200 -> close(done, answered = true)
                    404 -> close("Already answered, or expired", answered = true)
                    // Not taken: the card stays, its field empty, to try again with a fresh seal
                    else -> {
                        refuse.isEnabled = true; field.isEnabled = true
                        val why = if (got == null) "Couldn't reach ${host.label}"
                            else "${host.label} answered ${got.code}: " +
                                (got.json().optJSONObject("error")?.optString("message") ?: got.errorCode)
                        Toast.makeText(activity, "$why. Try again.", Toast.LENGTH_LONG).show()
                    }
                }
            }
        }.start()
    }

    /** answered: this request is not shown again in this app run (it was answered, or can't be any more). */
    private fun close(words: String, answered: Boolean) {
        if (answered) settled.add("${host.hostId}/$id")
        Toast.makeText(activity, words, Toast.LENGTH_SHORT).show()
        if (dialog.isShowing) dialog.dismiss()
    }

    private fun expiresAt(): java.time.Instant? =
        try { java.time.Instant.parse(request.optString("expires_at")) } catch (e: Exception) { null }

    private fun expiresInMs(): Long? = expiresAt()?.let { maxOf(0L, it.toEpochMilli() - System.currentTimeMillis()) }

    private fun until(): String = expiresAt()?.let {
        java.time.format.DateTimeFormatter.ofPattern("HH:mm").withZone(java.time.ZoneId.systemDefault()).format(it)
    } ?: "soon"

    companion object {
        private val showing = AtomicBoolean()
        private val looking = AtomicBoolean()
        private val settled: MutableSet<String> = java.util.Collections.synchronizedSet(mutableSetOf())
        // Computers whose description was looked at again because the one kept names no password key: once each,
        // until a text asks for a password again
        private val refreshed: MutableSet<String> = java.util.Collections.synchronizedSet(mutableSetOf())

        /** How `handsfree password` starts its text to the phone (handsfree.py): such a text means a computer
         *  has a request now, so one whose kept description names no key is looked at again. */
        const val ASKING_TEXT = "Needs a password:"

        /** Where the password goes, said once in the header, and under each command when that differs between them:
         *  (header, per command line or null). askpass: per command, whether a sudo on the computer itself takes it
         *  through its askpass (sudo -A), as the computer says. */
        internal fun whereItGoes(mode: String, prompt: String, askpass: List<Boolean>): Pair<String, List<String?>> {
            val bySudo = "Here sudo takes the password when it asks (sudo -A)"
            return when {
                mode == "file" -> "The password is written to a private file, whose path replaces {password_file}." to
                    askpass.map { if (it) "$bySudo." else null }
                mode == "prompt" -> "The password is typed once the command shows “$prompt”." to
                    askpass.map { if (it) "$bySudo." else null }
                askpass.isNotEmpty() && askpass.all { it } ->
                    "The password goes to sudo when it asks (sudo -A), never to the command's input." to
                        askpass.map { null }
                askpass.none { it } -> "The password goes to the command's input." to askpass.map { null }
                else -> "Each command below says where the password goes." to
                    askpass.map { if (it) "$bySudo; this command's input gets nothing." else
                        "This command gets it on its input." }
            }
        }

        /** A text from a computer arrived: if it asks for a password, the next look may refresh descriptions. */
        fun textArrived(text: String) {
            if (text.startsWith(ASKING_TEXT)) refreshed.clear()
        }

        /** host's password key and the host as kept: when its kept description names none (saved before the
         *  computer had one), refresh it once (as Settings' Check now does) and use the new one. null when it
         *  still names none, or the refresh failed. */
        internal fun withKey(host: Host, refresh: (Host) -> Host?): Pair<Host, ByteArray>? {
            keyOf(host)?.let { return host to it }
            if (!refreshed.add(host.hostId)) return null
            val fresh = try { refresh(host) } catch (e: Exception) { null } ?: return null
            return keyOf(fresh)?.let { fresh to it }
        }

        private fun keyOf(host: Host): ByteArray? =
            try { HostDescriptor.passwordKey(JSONObject(host.descriptor)) } catch (e: Exception) { null }

        /** The same look HostRefresh makes (signed /api/v1/capabilities, kept only if it still applies): the host
         *  as kept now. */
        private fun lookAgain(host: Host, registry: HostRegistry): Host? {
            HostRefresh.look(host, registry, { HostKeys.load("host", it.hostId) }) { h, key ->
                HostClient(h, key).refresh()
            }
            return registry.get(host.hostId)
        }

        /** Ask each paired computer that names a password key for its waiting requests (off the main thread), and
         *  show the first one not yet answered here. Nothing while a card is up or a look is under way. */
        fun lookFor(activity: Activity) {
            if (!MultiHost.enabled(activity) || showing.get()) return
            if (!looking.compareAndSet(false, true)) return
            Thread {
                try {
                    val found = firstWaiting(HostRegistry.of(activity))
                    if (found != null) activity.runOnUiThread {
                        if (!activity.isFinishing && !activity.isDestroyed && !showing.get()) {
                            PasswordRequestCard(activity, found.host, found.key, found.hostKey, found.request).show()
                        }
                    }
                } finally {
                    looking.set(false)
                }
            }.start()
        }

        private class Waiting(val host: Host, val key: RequestKey, val hostKey: ByteArray, val request: JSONObject)

        private fun firstWaiting(registry: HostRegistry): Waiting? {
            for (kept in registry.all()) {
                if (kept.revocationPending) continue
                val (host, hostKey) = withKey(kept) { lookAgain(it, registry) } ?: continue
                val key = HostKeys.load("host", host.hostId) ?: continue
                val answer = try {
                    HostClient(host, key).call("GET", listOf("api", "v1", "password-requests"))
                } catch (e: Exception) {
                    continue  // offline, or its clock: the next look tries again
                }
                val requests = answer.json().optJSONArray("requests")
                if (answer.code != 200 || requests == null) continue
                for (i in 0 until requests.length()) {
                    val request = requests.optJSONObject(i) ?: continue
                    if ("${host.hostId}/${request.optString("id")}" in settled) continue
                    return Waiting(host, key, hostKey, request)
                }
            }
            return null
        }
    }
}
