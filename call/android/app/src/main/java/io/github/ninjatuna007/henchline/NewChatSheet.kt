package io.github.ninjatuna007.henchline

import android.app.Activity
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.text.Editable
import android.text.TextUtils
import android.text.TextWatcher
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.animation.OvershootInterpolator
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import org.json.JSONObject

/**
 * Bottom sheets in the share sheet's style (the user's wish, 2026-11-16: the plain dialogs looked "from 2008"):
 * a panel that slides up over the chat list, dimming it, closed by a tap outside it or Cancel.
 */
/** The keyboard put away, so a sheet or menu opening shows in full (it came up behind the keyboard, 2026-11-16). */
fun hideKeyboard(activity: Activity) {
    val focus = activity.currentFocus ?: return
    activity.getSystemService(android.view.inputmethod.InputMethodManager::class.java)
        ?.hideSoftInputFromWindow(focus.windowToken, 0)
    focus.clearFocus()
}

/**
 * A sheet that a downward drag pulls down, and let go past a quarter of its height (or flung down) closes: what its
 * grey handle promises (the user's catch, 2026-11-17: the handle did nothing); let go short of that, it springs back
 * from the speed it was let go at. A drag inside a list that can still scroll up scrolls the list instead; taps,
 * holds and sideways drags stay with what's in the sheet. Its [SheetFrame] moves it.
 */
class DragSheet(context: android.content.Context, private val onDismiss: () -> Unit) : LinearLayout(context) {
    private val slop = android.view.ViewConfiguration.get(context).scaledTouchSlop
    private val fling = SHEET_FLING_DP * context.resources.displayMetrics.density
    private var startX = 0f
    private var startY = 0f
    private var base = 0f  // where the sheet was when the drag took hold
    private var dragging = false
    private var velocity: android.view.VelocityTracker? = null
    private val frame get() = parent as? SheetFrame

    /** Whether something scrollable under that point could still scroll up: then the drag is the list's. */
    private fun listCanScrollUp(group: android.view.ViewGroup, x: Float, y: Float): Boolean {
        val hit = android.graphics.Rect()
        for (i in 0 until group.childCount) {
            val child = group.getChildAt(i)
            if (child.visibility != View.VISIBLE || !child.getGlobalVisibleRect(hit) || !hit.contains(x.toInt(), y.toInt())) continue
            if (child.canScrollVertically(-1)) return true
            if (child is android.view.ViewGroup && listCanScrollUp(child, x, y)) return true
        }
        return false
    }

    /** The drag takes hold here: from where the sheet is now (caught mid-move, it stays under the finger). */
    private fun takeHold(event: android.view.MotionEvent) {
        dragging = true
        base = frame?.grab() ?: translationY
        startY = event.rawY
        velocity?.recycle()
        velocity = android.view.VelocityTracker.obtain()
    }

    override fun onInterceptTouchEvent(event: android.view.MotionEvent): Boolean {
        when (event.actionMasked) {
            android.view.MotionEvent.ACTION_DOWN -> { startX = event.rawX; startY = event.rawY; dragging = false }
            android.view.MotionEvent.ACTION_MOVE -> {
                val dy = event.rawY - startY
                if (!dragging && dy > slop && dy > 2 * kotlin.math.abs(event.rawX - startX) &&
                    !listCanScrollUp(this, startX, startY)) takeHold(event)
            }
        }
        return dragging
    }

    @android.annotation.SuppressLint("ClickableViewAccessibility")
    override fun onTouchEvent(event: android.view.MotionEvent): Boolean {
        // A touch on the sheet itself (its handle, its title, between rows) comes here, not through the intercept
        when (event.actionMasked) {
            android.view.MotionEvent.ACTION_DOWN -> { startX = event.rawX; startY = event.rawY; dragging = false }
            android.view.MotionEvent.ACTION_MOVE -> if (!dragging) {
                val dy = event.rawY - startY
                if (dy > slop && dy > 2 * kotlin.math.abs(event.rawX - startX)) takeHold(event)
            }
        }
        if (!dragging) return super.onTouchEvent(event)
        // On the screen, not the sheet: the sheet follows the finger, so in its own place the finger hardly moves
        android.view.MotionEvent.obtain(event).also { it.setLocation(event.rawX, event.rawY); velocity?.addMovement(it); it.recycle() }
        val offset = (base + event.rawY - startY).coerceAtLeast(0f)
        when (event.actionMasked) {
            android.view.MotionEvent.ACTION_MOVE -> frame?.drag(offset) ?: run { translationY = offset }
            android.view.MotionEvent.ACTION_UP, android.view.MotionEvent.ACTION_CANCEL -> {
                velocity?.computeCurrentVelocity(1000)
                val speed = velocity?.yVelocity ?: 0f
                velocity?.recycle(); velocity = null
                dragging = false
                val f = frame
                if (event.actionMasked == android.view.MotionEvent.ACTION_CANCEL) f?.settle(offset) ?: run { translationY = 0f }
                else if (f?.release(offset, speed, fling) ?: sheetCloses(offset, height.toFloat(), speed, fling).also { if (!it) translationY = 0f }) onDismiss()
            }
        }
        return true
    }
}

open class BottomPanel(protected val activity: Activity) {
    companion object {
        private val shown = ArrayDeque<BottomPanel>()  // open sheets, the newest last: back closes that one

        /** The sheet on top, or null when none is open. */
        fun top(): BottomPanel? = shown.lastOrNull { it.isOpen }

        /** Each open sheet's scrim from where it is in the stack (see [stackDims]): live, so the top one darkens to
         *  full as the one under it closes. */
        private fun restack() {
            val open = shown.filter { it.isOpen }
            stackDims(open.size).forEachIndexed { i, d -> open[i].root?.dimTo(d) }
        }

        /** Every open sheet, the top one first: leaving a screen must not leave one drawn over the next. */
        fun closeAll() {
            while (shown.isNotEmpty()) shown.last().close(animate = false)
        }
    }

    protected val dp = activity.resources.displayMetrics.density
    protected fun px(v: Int) = (v * dp).toInt()
    protected fun colour(id: Int) = activity.getColor(id)
    protected fun rounded(fill: Int, radius: Float, stroke: Int = 0, strokeColour: Int = 0) = GradientDrawable().apply {
        setColor(fill); cornerRadius = radius * dp
        if (stroke > 0) setStroke(px(stroke), strokeColour)
    }

    private var root: SheetFrame? = null
    private var sheet: LinearLayout? = null
    protected var subtitleView: TextView? = null  // the line under the title, for sheets that update it
    val isOpen get() = root?.parent != null

    /** What moves it, while open: for a back swipe to follow ([SheetFrame.backPreview]). */
    val backFrame: SheetFrame? get() = root?.takeIf { isOpen }

    /** A fresh panel with its handle, title and a line under it; what goes in it is added to the returned layout.
     *  It springs up over a darkening scrim; drawn again while open (show() once more), it is just there. */
    protected fun open(title: String, subtitle: String): LinearLayout {
        val again = isOpen
        close(animate = false)
        hideKeyboard(activity)  // every sheet above it, not behind it (the model picker was, 2026-11-16)
        // Over another sheet: a lighter scrim, so the one below dims a little (and is whole again once this goes)
        val root = SheetFrame(activity, if (shown.any { it.isOpen }) STACKED_SCRIM else SCRIM)
        val sheet = DragSheet(activity) { close() }.apply {
            orientation = LinearLayout.VERTICAL
            background = GradientDrawable().apply {
                setColor(colour(R.color.surface))
                cornerRadii = floatArrayOf(28 * dp, 28 * dp, 28 * dp, 28 * dp, 0f, 0f, 0f, 0f)
            }
            setPadding(px(24), px(12), px(24), px(24))
            isClickable = true  // a tap on the sheet isn't a tap outside it
        }
        sheet.addView(View(activity).apply { background = rounded(colour(R.color.muted), 2f) },
            LinearLayout.LayoutParams(px(36), px(4)).apply { gravity = Gravity.CENTER_HORIZONTAL; bottomMargin = px(16) })
        sheet.addView(TextView(activity).apply {
            text = title; setTextColor(colour(R.color.text)); textSize = 22f
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        })
        subtitleView = if (subtitle.isNotEmpty()) TextView(activity).apply {
            text = subtitle; setTextColor(colour(R.color.muted)); textSize = 14f; setPadding(0, px(4), 0, 0)
        }.also { sheet.addView(it) } else null
        root.addView(sheet, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM))
        root.hold(sheet)
        root.setOnClickListener { close() }
        // Above the keyboard when one is up (the user's catch, 2026-11-17: typing a new name, the keyboard hid it):
        // the window's own insets are read on every layout, since the app's root view takes them for itself
        val decor = activity.window.decorView
        val lift = android.view.ViewTreeObserver.OnGlobalLayoutListener {
            val insets = decor.rootWindowInsets ?: return@OnGlobalLayoutListener
            val keyboard = if (android.os.Build.VERSION.SDK_INT >= 30)
                insets.getInsets(android.view.WindowInsets.Type.ime() or android.view.WindowInsets.Type.navigationBars()).bottom
                else @Suppress("DEPRECATION") insets.systemWindowInsetBottom
            // By how much the keyboard actually covers the panel: on Android 10-14 the window is already resized
            // above it (adjustResize), and only Android 15's drawing behind the bars leaves the panel under it
            val at = IntArray(2).also { root.getLocationInWindow(it) }
            // (the root's height already holds its padding: adding the padding again grew it on every layout,
            // and the sheet was squeezed away, 2026-11-17)
            val cover = maxOf(0, at[1] + root.height - (decor.height - keyboard))
            if (root.paddingBottom != cover) root.setPadding(0, 0, 0, cover)
        }
        decor.viewTreeObserver.addOnGlobalLayoutListener(lift)
        root.addOnAttachStateChangeListener(object : View.OnAttachStateChangeListener {
            override fun onViewAttachedToWindow(v: View) {}
            override fun onViewDetachedFromWindow(v: View) {
                decor.viewTreeObserver.removeOnGlobalLayoutListener(lift)
                // Taken off the screen while still this panel's (the activity gone): closed, so the list of open
                // sheets and what the panel listens to don't keep the activity
                if (this@BottomPanel.root === root) {
                    shown.remove(this@BottomPanel); restack()
                    this@BottomPanel.root = null; this@BottomPanel.sheet = null
                    try { onClosed() } catch (_: Throwable) {}
                }
            }
        })
        this.root = root
        this.sheet = sheet
        activity.addContentView(root, ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        shown.addLast(this)  // above any sheet already open: back closes this one first
        restack()
        // Once what the sheet holds is in (its show() goes on after this returns): what is tapped ripples
        sheet.post { Motion.rippleAll(sheet) }
        root.enter(instant = again)
        return sheet
    }

    /** Closed: at once no longer open (back goes to the sheet or screen under it), then down and away, then
     *  removed; touches are swallowed meanwhile, so nothing in it acts twice.
     *  Once only: again, while it goes, does nothing. */
    fun close(animate: Boolean = true) {
        if (shown.remove(this)) restack()
        val r = root ?: return
        root = null; sheet = null
        try { onClosed() } catch (_: Throwable) {}
        val done = { (r.parent as? ViewGroup)?.removeView(r); Unit }
        if (!animate) done() else r.leave(done)
    }

    /** The sheet was closed, however (Close, a drag, a tap outside, back): what it listened to is let go. */
    protected open fun onClosed() {}

    /** A row with an icon, a title and a line under it, as the chat's and a message's long-press sheets show. */
    protected fun actionRow(icon: String, title: String, detail: String, colourId: Int, then: () -> Unit) = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
        setPadding(px(14), px(14), px(14), px(14))
        background = rounded(colour(R.color.navy), 16f)
        addView(TextView(activity).apply { text = icon; textSize = 20f }, LinearLayout.LayoutParams(px(38), ViewGroup.LayoutParams.WRAP_CONTENT))
        addView(LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            addView(TextView(activity).apply { text = title; setTextColor(colour(colourId)); textSize = 16f; typeface = Typeface.DEFAULT_BOLD })
            if (detail.isNotEmpty()) addView(TextView(activity).apply { text = detail; setTextColor(colour(R.color.muted)); textSize = 12f })
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        setOnClickListener { then() }
        Motion.ripple(this)  // a row ripples; it doesn't scale
    }.also { it.layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { bottomMargin = px(8) } }

    /** Asked again in the same sheet, in red, before deleting: with the files saved from it (Downloads/Henchline)
     *  offered too, ticked, when there are some (the user's wish, 2026-11-16). */
    protected fun deleteConfirm(rows: LinearLayout, question: String, files: Int, button: String, then: (alsoFiles: Boolean) -> Unit) {
        rows.removeAllViews()
        rows.addView(TextView(activity).apply { text = question; setTextColor(colour(R.color.text)); textSize = 15f })
        val also = android.widget.CheckBox(activity).apply {
            text = if (files == 1) "Also delete its saved file from Downloads/Henchline"
                   else "Also delete its $files saved files from Downloads/Henchline"
            setTextColor(colour(R.color.text)); textSize = 14f; isChecked = true
            buttonTintList = android.content.res.ColorStateList.valueOf(colour(R.color.cyan))
        }
        if (files > 0) rows.addView(also, wide(12))
        val go = primary(button, colour(R.color.hang), Color.WHITE)
        go.setOnClickListener { close(); then(files > 0 && also.isChecked) }
        rows.addView(go, wide(16, px(52)))
        pop(go)
    }

    protected fun label(words: String) = TextView(activity).apply {
        text = words; setTextColor(colour(R.color.muted)); textSize = 12f; letterSpacing = 0.08f; typeface = Typeface.DEFAULT_BOLD
    }

    protected fun primary(words: String, fill: Int = colour(R.color.cyan), ink: Int = colour(R.color.navy)) = Button(activity).apply {
        text = words; isAllCaps = false; textSize = 16f; setTextColor(ink)
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        background = rounded(fill, 24f); stateListAnimator = null
        Motion.press(this)  // it gives a little when pressed, and springs back
    }

    /** The system's touch ripple, for rows and small buttons that act when tapped. */
    protected fun ripple(): android.graphics.drawable.Drawable? {
        val value = android.util.TypedValue()
        activity.theme.resolveAttribute(android.R.attr.selectableItemBackground, value, true)
        return activity.getDrawable(value.resourceId)
    }

    protected fun quiet(words: String, then: () -> Unit) = Button(activity).apply {
        text = words; isAllCaps = false; textSize = 16f; setTextColor(colour(R.color.cyan))
        background = rounded(Color.TRANSPARENT, 24f); stateListAnimator = null
        setOnClickListener { then() }
        Motion.ripple(this)
    }

    protected fun wide(topMargin: Int = 0, height: Int = ViewGroup.LayoutParams.WRAP_CONTENT) =
        LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, height).apply { this.topMargin = px(topMargin) }

    /** A sheet's list: its own height (or `height` at most), and the one part that gives way when the sheet holds more
     *  than the screen, so the buttons under it keep their size (the squashed Start button, 2026-11-21). A sheet is
     *  as tall as what it holds, so the weight only ever shrinks this view. One per sheet: two would share the
     *  shrinking and could squeeze a short one away. */
    protected fun flexible(topMargin: Int = 0, height: Int = ViewGroup.LayoutParams.WRAP_CONTENT) =
        wide(topMargin, height).apply { weight = 1f }

    /** A view popping in, a little springy: something is happening. */
    protected fun pop(view: View) {
        view.scaleX = 0.92f; view.scaleY = 0.92f
        view.animate().scaleX(1f).scaleY(1f).setDuration(220).setInterpolator(OvershootInterpolator()).start()
    }
}

/**
 * New chat (the user's wish, 2026-11-16): the agents as henchmen to tap, then the user's own launchers (a program of
 * theirs that runs one of those agents, named by its file), the folders the laptop offers as cards (newest first),
 * one box that both filters them and takes a typed path, and a button saying exactly what will start where.
 * start() does the asking; it calls back with null when the chat opened, or why not.
 */
class NewChatSheet(
    activity: Activity,
    private val folders: List<JSONObject>,  // {path, name}
    private val agents: List<String>,
    private val launchers: List<JSONObject>,  // {name, agent}: the computer's /crew/folders "launchers"
    private val loadModels: (agent: String, then: (JSONObject) -> Unit) -> Unit,  // {models} or {menu}
    private val cursorChats: (() -> Unit)? = null,  // a Cursor chat you already have, instead of a new agent
    // launcher: the launcher picked (its name), or null for the agent itself with that model
    private val start: (folder: String, agent: String, model: String, params: Map<String, String>, typed: Boolean,
                        trust: Boolean, launcher: String?, done: (String?) -> Unit) -> Unit,
    // Multi-host: which computer it starts on (key, name), the one picked, those that can't be reached, and a pick
    // of another (the sheet opens again with that computer's own folders and agents). One computer: no row.
    private val computers: List<Pair<String, String>> = emptyList(),
    private val computer: String = "",
    private val offline: Set<String> = emptySet(),
    private val pickComputer: ((key: String, reply: (String?) -> Unit) -> Unit)? = null,
) : BottomPanel(activity) {
    private var model = ""  // "" the agent's own default
    private var modelName = "Default"
    private val settings = mutableMapOf<String, String>()  // its effort, context… from the agent's menu
    // The chip picked: a launcher's name, or null for the agent's own. agent is the agent that ends up running
    private var launcher: String? = if (agents.isEmpty()) launchers.first().optString("name") else null
    private var agent = agents.firstOrNull() ?: launchers.first().optString("agent")
    private var folder: JSONObject? = folders.firstOrNull()
    private var typed = ""  // a path in the box, when it is one
    private var failure = ""  // why the last start didn't happen, shown until something else is picked
    private var modelRefresh: () -> Unit = {}
    private var refreshNow: () -> Unit = {}  // the sheet's own refresh, once it is built
    private var asking = false  // a computer picked and not answered yet: another tap waits for that answer

    /** A listed folder the picked agent doesn't trust yet (the computer says so: trusted {agent: false}; an older one
     *  says nothing): starting there gets the same confirm as a typed path, and the computer then answers the agent's
     *  trust question (trust: true). */
    private fun untrusted(): Boolean = typed.isEmpty() && agent in TrustRules.ASKING &&
        TrustRules.untrusted(folder?.optJSONObject("trusted"), agent)

    fun show() {
        val where = computers.firstOrNull { it.first == computer }?.second
        val sheet = open("New chat", if (where == null) "Starts an agent on ${HostPush.computerName(activity)}, in its own tmux window"
            else "Starts an agent on $where, in its own tmux window")
        if (computers.size > 1 && pickComputer != null) {
            sheet.addView(label("COMPUTER"), wide(16))
            val row = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
            for ((key, name) in computers) row.addView(TextView(activity).apply {
                text = name; textSize = 14f; gravity = Gravity.CENTER; maxLines = 1
                setTextColor(colour(if (key == computer) R.color.text else R.color.muted))
                setPadding(px(16), px(10), px(16), px(10))
                background = rounded(if (key == computer) colour(R.color.surface_high) else Color.TRANSPARENT, 20f,
                    if (key == computer) 2 else 1, if (key == computer) colour(R.color.cyan) else colour(R.color.surface_high))
                val reachable = key !in offline
                alpha = if (reachable) 1f else 0.45f
                // This sheet stays until that computer's own sheet is ready; if it can't be, it says why here
                if (reachable && key != computer) setOnClickListener {
                    if (asking) return@setOnClickListener  // one at a time: no second sheet stacked on the first
                    asking = true
                    pop(this)
                    failure = "Asking $name…"; refreshNow()
                    pickComputer.invoke(key) { why ->
                        asking = false
                        if (why == null) close() else { failure = why; refreshNow() }
                    }
                }
            }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginEnd = px(8) })
            sheet.addView(HorizontalScrollView(activity).apply { isHorizontalScrollBarEnabled = false; addView(row) }, wide(10))
        }
        cursorChats?.let { show -> sheet.addView(actionRow("💬", "Open a Cursor chat you already have",
            "Any chat in Cursor's list, quiet ones too", R.color.cyan) { close(); show() }, wide(12)) }
        val choices = agents.size + launchers.size
        if (choices > 1) sheet.addView(label("AGENT"), wide(20))  // one agent there: no choice to show
        val chips = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        val go = primary("")
        val warning = TextView(activity).apply {
            textSize = 12f; gravity = Gravity.CENTER; visibility = View.GONE
        }
        val cards = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        val box = EditText(activity)
        val home = folders.firstOrNull { it.optString("name") == "home" }?.optString("path")
            ?: folders.firstOrNull()?.optString("path")?.let { Regex("^(/home/[^/]+)").find(it)?.value }

        fun pretty(path: String) = if (home != null && path.startsWith(home)) "~" + path.removePrefix(home) else path
        fun refresh() {
            modelRefresh()
            for (i in 0 until chips.childCount) {
                val chip = chips.getChildAt(i)
                val on = chip.tag == (launcher ?: agent)  // a launcher's name is never an agent's (the computer refuses one)
                chip.background = rounded(if (on) colour(R.color.surface_high) else Color.TRANSPARENT, 20f, if (on) 2 else 1,
                    if (on) colour(R.color.cyan) else colour(R.color.surface_high))
                Motion.ripple(chip)
                chip.alpha = if (on) 1f else 0.7f
            }
            for (i in 0 until cards.childCount) {
                val card = cards.getChildAt(i)
                val on = typed.isEmpty() && card.tag == folder?.optString("path") || typed.isNotEmpty() && card.tag == "typed"
                card.background = rounded(colour(if (on) R.color.surface_high else R.color.navy), 16f, if (on) 2 else 0, colour(R.color.cyan))
                Motion.ripple(card)
            }
            val where = if (typed.isNotEmpty()) typed.trimEnd('/').substringAfterLast('/') else folder?.optString("name") ?: ""
            go.text = if (where.isEmpty()) "Pick a folder" else "Start ${who()} in ${where.replace("_", " ")}"
            if (where.isNotEmpty() && model.isNotEmpty()) go.text = "${go.text} · $modelName"
            go.isEnabled = where.isNotEmpty()
            go.alpha = if (go.isEnabled) 1f else 0.5f
            when {
                failure.isNotEmpty() -> { warning.text = failure; warning.setTextColor(colour(R.color.hang)); warning.visibility = View.VISIBLE }
                typed.isNotEmpty() || untrusted() -> {
                    warning.text = "A folder the agent hasn't worked in: starting there trusts it to read and change its files."
                    warning.setTextColor(colour(R.color.muted)); warning.visibility = View.VISIBLE
                }
                else -> warning.visibility = View.GONE
            }
        }
        refreshNow = { refresh() }
        fun listFolders(query: String) {
            cards.removeAllViews()
            failure = ""
            val q = query.trim()
            typed = if (q.startsWith("/") || q.startsWith("~")) q else ""
            if (typed.isNotEmpty()) cards.addView(card("typed", "✏️", "Use this path", typed) { refresh() })
            val shown = if (typed.isNotEmpty() || q.isEmpty()) folders
                else folders.filter { q.lowercase() in it.optString("name").lowercase() || q.lowercase() in it.optString("path").lowercase() }
            for (f in shown) cards.addView(card(f.optString("path"), "📁", f.optString("name").replace("_", " "),
                pretty(f.optString("path")).substringBeforeLast("/").ifEmpty { "/" }) {
                folder = f
                failure = ""
                if (typed.isNotEmpty()) box.setText("")  // a picked card wins over a half-typed path
                refresh()
            })
            if (shown.isEmpty() && typed.isEmpty()) cards.addView(TextView(activity).apply {
                text = "No folder matches. Type a path starting with ~ or /."
                setTextColor(colour(R.color.muted)); textSize = 13f; setPadding(px(4), px(12), px(4), px(12))
            })
            refresh()
        }

        for (kind in agents) {
            chips.addView(LinearLayout(activity).apply {
                tag = kind
                orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER_HORIZONTAL
                setPadding(px(12), px(10), px(12), px(8))
                addView(ImageView(activity).apply { setImageResource(MainActivity.avatarOf(kind)) }, LinearLayout.LayoutParams(px(52), px(52)))
                addView(TextView(activity).apply {
                    text = if (kind == "cursor") "Cursor CLI" else kind.replaceFirstChar { it.uppercase() }
                    setTextColor(colour(R.color.text)); textSize = 13f; gravity = Gravity.CENTER; setPadding(0, px(6), 0, 0)
                })
                setOnClickListener { agent = kind; launcher = null; failure = ""; model = ""; modelName = "Default"; settings.clear(); pop(this); refresh() }
            }, LinearLayout.LayoutParams(px(96), ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginEnd = px(10) })
        }
        for (entry in launchers) chips.addView(launcherChip(entry.optString("name"), entry.optString("agent")) { name, kind ->
            agent = kind; launcher = name; failure = ""; model = ""; modelName = "Default"; settings.clear(); refresh()
        }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginEnd = px(10) })
        // The row fades at an edge with more chips past it: launchers come after the agents, often off screen
        if (choices > 1) sheet.addView(HorizontalScrollView(activity).apply {
            isHorizontalScrollBarEnabled = false
            isHorizontalFadingEdgeEnabled = true; setFadingEdgeLength(px(32))
            addView(chips)
        }, wide(10))
        // The model: a pill saying which, a list to pick from (loaded for the agent picked)
        val modelPill = TextView(activity).apply {
            setTextColor(colour(R.color.cyan)); textSize = 14f
            background = rounded(colour(R.color.navy), 18f, 1, colour(R.color.surface_high))
            setPadding(px(16), px(10), px(16), px(10))
            setOnClickListener {
                text = "Loading models…"
                loadModels(agent) { answer ->
                    refresh()
                    val menu = answer.optJSONArray("menu")
                    if (menu != null && menu.length() > 0) {  // the same menu as a chat's: model, effort, context…
                        val entries = (0 until menu.length()).map { menu.getJSONObject(it) }
                        if (model.isEmpty()) {
                            model = entries[0].optString("id")
                        }
                        CursorModelMenu(activity, entries, model, settings, title = "${agent.replaceFirstChar { it.uppercase() }}'s model",
                            subtitle = "For the new chat") { picked, params, done ->
                            model = picked
                            settings.clear(); settings.putAll(params)
                            val name = entries.firstOrNull { it.optString("id") == picked }?.optString("name") ?: picked
                            val effort = params["effort"] ?: params["reasoning_effort"]
                            modelName = listOfNotNull(name, effort, params["context"]?.takeIf { it == "1m" }?.let { "1M" }).joinToString(" · ")
                            refresh(); done(null)
                        }.show()
                        return@loadModels
                    }
                    val list = answer.optJSONArray("models")?.let { a -> (0 until a.length()).map { a.getJSONObject(it) } } ?: emptyList()
                    ModelPicker(activity, "${agent.replaceFirstChar { it.uppercase() }}'s model", list, withDefault = true) { id, name ->
                        model = id; modelName = name; settings.clear(); refresh()
                    }.show()
                }
            }
        }
        sheet.addView(modelPill, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            .apply { topMargin = px(10) })
        // A launcher picks its own model: said in plain words where the pill was, with nothing to tap
        val modelNote = TextView(activity).apply {
            setTextColor(colour(R.color.muted)); textSize = 14f; maxLines = 1; ellipsize = TextUtils.TruncateAt.END
            setPadding(px(4), px(10), px(4), px(10))
        }
        sheet.addView(modelNote, wide(10))
        modelRefresh = {
            modelPill.text = "✦ Model: $modelName  ▾"
            modelNote.text = "Model: set by $launcher"
            modelPill.visibility = if (launcher == null) View.VISIBLE else View.GONE
            modelNote.visibility = if (launcher == null) View.GONE else View.VISIBLE
        }

        sheet.addView(label("FOLDER"), wide(18))
        box.apply {
            hint = "Search, or type a path (~/…)"
            setHintTextColor(colour(R.color.muted)); setTextColor(colour(R.color.text)); textSize = 15f; setSingleLine()
            background = rounded(colour(R.color.navy), 16f, 1, colour(R.color.surface_high))
            setPadding(px(16), px(12), px(16), px(12))
            inputType = android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_VARIATION_URI
            addTextChangedListener(object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
                override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
                override fun afterTextChanged(s: Editable?) = listFolders(s?.toString() ?: "")
            })
        }
        sheet.addView(box, wide(10))
        // The list scrolls inside the sheet, at most about a third of the screen, and gives way first when the sheet
        // holds more than the screen: the Start button kept being squashed to its text's height, Cancel gone (2026-11-21)
        sheet.addView(ScrollView(activity).apply { isVerticalScrollBarEnabled = false; addView(cards) },
            flexible(10, minOf(px(76) * maxOf(folders.size, 1), (activity.resources.displayMetrics.heightPixels * 0.38).toInt())))
        sheet.addView(warning, wide(12))
        val buttons = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL or Gravity.END }
        buttons.addView(quiet("Cancel") { close() })
        buttons.addView(go, LinearLayout.LayoutParams(0, px(52), 1f).apply { marginStart = px(8) })
        go.setOnClickListener {
            val path = if (typed.isNotEmpty()) (if (typed.startsWith("~") && home != null) home + typed.removePrefix("~") else typed)
                       else folder?.optString("path") ?: return@setOnClickListener
            go.isEnabled = false
            go.text = "Starting ${who()}…"
            go.animate().alpha(0.7f).setDuration(150).start()
            start(path, agent, model, settings.toMap(), typed.isNotEmpty(), untrusted(), launcher) { why ->
                if (why == null) close()  // this sheet's own close: never a newer sheet's
                else { failure = why; refresh() }
            }
        }
        sheet.addView(buttons, wide(16))
        listFolders("")
    }

    /** What Start names: the launcher picked, else the agent. */
    private fun who(): String = launcher ?: agent.replaceFirstChar { it.uppercase() }

    /** A launcher's chip, after the agents': its agent's henchman with a small rocket on it (so it isn't taken for
     *  the agent's own chip), and its name on one line, as wide as it needs from the agents' 96 dp. */
    private fun launcherChip(name: String, kind: String, picked: (name: String, agent: String) -> Unit) = LinearLayout(activity).apply {
        tag = name
        orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER_HORIZONTAL
        minimumWidth = px(96)
        setPadding(px(12), px(10), px(12), px(8))
        contentDescription = "$name, your launcher for ${kind.replaceFirstChar { it.uppercase() }}"
        addView(FrameLayout(activity).apply {
            addView(ImageView(activity).apply { setImageResource(MainActivity.avatarOf(kind)) },
                FrameLayout.LayoutParams(px(52), px(52)))
            addView(TextView(activity).apply {
                // in dp: the badge is a fixed 22 dp circle, so the largest system font must not clip it
                text = "🚀"; setTextSize(android.util.TypedValue.COMPLEX_UNIT_DIP, 10f); gravity = Gravity.CENTER
                background = rounded(colour(R.color.navy), 11f, 1, colour(R.color.cyan))
            }, FrameLayout.LayoutParams(px(22), px(22), Gravity.BOTTOM or Gravity.END))
        }, LinearLayout.LayoutParams(px(52), px(52)))
        addView(TextView(activity).apply {
            text = name; setTextColor(colour(R.color.text)); textSize = 13f; gravity = Gravity.CENTER; setPadding(0, px(6), 0, 0)
            maxLines = 1; ellipsize = TextUtils.TruncateAt.END; maxWidth = px(160)
        })
        setOnClickListener { pop(this); picked(name, kind) }
    }

    private fun card(tag: String, icon: String, title: String, detail: String, picked: () -> Unit) = LinearLayout(activity).apply {
        this.tag = tag
        orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
        setPadding(px(14), px(12), px(14), px(12))
        addView(TextView(activity).apply { text = icon; textSize = 22f }, LinearLayout.LayoutParams(px(36), ViewGroup.LayoutParams.WRAP_CONTENT))
        addView(LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            addView(TextView(activity).apply {
                text = title; setTextColor(colour(R.color.text)); textSize = 16f; typeface = Typeface.DEFAULT_BOLD
                maxLines = 1; ellipsize = TextUtils.TruncateAt.END
            })
            addView(TextView(activity).apply {
                text = detail; setTextColor(colour(R.color.muted)); textSize = 12f; maxLines = 1; ellipsize = TextUtils.TruncateAt.MIDDLE
            })
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        setOnClickListener { picked() }
        Motion.ripple(this)
    }.also { it.layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { bottomMargin = px(8) } }
}

/**
 * Long-press on a chat: what can be done with it, as rows with an icon; ending an agent asks again in the same
 * sheet, in red, before it happens.
 */
class ChatActionsSheet(
    activity: Activity,
    private val title: String,
    private val subtitle: String,
    private val canEnd: Boolean,
    private val gone: Boolean,  // its agent is no longer on the laptop's crew list
    private val savedFiles: Int,  // files saved from this chat that no other chat has
    private val onClear: (alsoFiles: Boolean) -> Unit,
    private val onRemove: () -> Unit,
    private val onEnd: (done: (String?) -> Unit) -> Unit,
    private val onRename: ((String) -> Unit)? = null,  // the agent's own /rename, with the name typed here
    private val pinned: Boolean = false,
    private val onPin: ((Boolean) -> Unit)? = null,
) : BottomPanel(activity) {
    fun show() {
        val sheet = open(title, subtitle)
        val rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        sheet.addView(rows, wide(16))
        onPin?.let { pin ->
            // Unpin has no pin: the same 📌 for both read as the same action (the design audit, 2026-11-21)
            rows.addView(row(if (pinned) "" else "📌", if (pinned) "Unpin chat" else "Pin chat",
                if (pinned) "It goes back with the others" else "Stays at the top of the list",
                R.color.text) { pin(!pinned); close() })
        }
        if (!gone) onRename?.let { rename -> rows.addView(row("✏️", "Rename chat", "As /rename does: the agent's own name for it",
                R.color.text) { askName(rows, rename) }) }
        if (!gone) rows.addView(row("🧹", "Clear chat", "On this phone only: the agent keeps its conversation", R.color.text) {
            deleteConfirm(rows, "Clear the chat with $title on this phone? The agent keeps its conversation.",
                savedFiles, "Clear chat", onClear)
        })
        // Always there: an agent ended on the laptop may still be on the phone's last list (2026-11-16)
        rows.addView(row("🗑", "Remove chat", "From this phone's list; it comes back only if the agent is still running", R.color.text) {
            onRemove(); close()
        })
        if (canEnd && !gone) rows.addView(row("⏹", "End agent", "Closes its tmux window on ${HostPush.computerName(activity)}", R.color.hang) { confirm(rows) })
        else if (!gone) rows.addView(TextView(activity).apply {
            text = "Started on ${HostPush.computerName(activity)}, so it can't be ended from here."
            setTextColor(colour(R.color.muted)); textSize = 12f; setPadding(px(4), px(8), px(4), 0)
        })
        sheet.addView(quiet("Cancel") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
    }

    /** Straight to clearing (the chat's /flush): the same question as from the menu. */
    fun showClear() {
        val sheet = open(title, subtitle)
        val rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        sheet.addView(rows, wide(16))
        deleteConfirm(rows, "Clear the chat with $title on this phone? The agent keeps its conversation.",
            savedFiles, "Clear chat", onClear)
    }

    /** The new name, typed in place of the rows (the keyboard comes up for it). */
    private fun askName(rows: LinearLayout, rename: (String) -> Unit) {
        rows.removeAllViews()
        val box = EditText(activity).apply {
            hint = "New name"; setSingleLine()
            setHintTextColor(colour(R.color.muted)); setTextColor(colour(R.color.text)); textSize = 16f
            background = rounded(colour(R.color.navy), 16f, 1, colour(R.color.surface_high))
            setPadding(px(16), px(12), px(16), px(12))
        }
        rows.addView(box, wide(4))
        val go = primary("Rename").apply {
            setOnClickListener {
                val name = box.text.toString().trim()
                if (name.isNotEmpty()) { hideKeyboard(activity); close(); rename(name) }
            }
        }
        rows.addView(go, wide(12, px(52)))
        box.requestFocus()
        box.postDelayed({ activity.getSystemService(android.view.inputmethod.InputMethodManager::class.java)
            ?.showSoftInput(box, 0) }, 200)
    }

    private fun confirm(rows: LinearLayout) {
        rows.removeAllViews()
        rows.addView(TextView(activity).apply {
            text = "End $title? Its tmux window closes and its chat leaves the list."
            setTextColor(colour(R.color.text)); textSize = 15f
        })
        val end = primary("End agent", colour(R.color.hang), Color.WHITE)
        val note = TextView(activity).apply { setTextColor(colour(R.color.hang)); textSize = 12f; visibility = View.GONE }
        end.setOnClickListener {
            end.isEnabled = false; end.text = "Ending…"
            onEnd { why -> if (why == null) close() else { note.text = why; note.visibility = View.VISIBLE; end.isEnabled = true; end.text = "End agent" } }
        }
        rows.addView(end, wide(16, px(52)))
        rows.addView(note, wide(8))
        pop(end)
    }

    private fun row(icon: String, title: String, detail: String, colourId: Int, then: () -> Unit) = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
        setPadding(px(14), px(14), px(14), px(14))
        background = rounded(colour(R.color.navy), 16f)
        addView(TextView(activity).apply { text = icon; textSize = 20f }, LinearLayout.LayoutParams(px(38), ViewGroup.LayoutParams.WRAP_CONTENT))
        addView(LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            addView(TextView(activity).apply { text = title; setTextColor(colour(colourId)); textSize = 16f; typeface = Typeface.DEFAULT_BOLD })
            addView(TextView(activity).apply { text = detail; setTextColor(colour(R.color.muted)); textSize = 12f })
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        setOnClickListener { then() }
        Motion.ripple(this)  // a row ripples; it doesn't scale
    }.also { it.layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { bottomMargin = px(8) } }
}

/**
 * A model to pick (the user's wish, 2026-11-16): the agent's models as rows, a box filtering them (the Cursor CLI
 * lists hundreds), and "Default" first when starting (the agent's own choice).
 */
class ModelPicker(
    activity: Activity,
    private val title: String,
    private val models: List<JSONObject>,  // {id, name}
    private val withDefault: Boolean,
    private val picked: (id: String, name: String) -> Unit,
) : BottomPanel(activity) {
    fun show() {
        val sheet = open(title, if (withDefault) "Default is the agent's own setting" else "Switches it now, mid-chat")
        val rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        val box = EditText(activity).apply {
            hint = "Filter models"
            setHintTextColor(colour(R.color.muted)); setTextColor(colour(R.color.text)); textSize = 15f; setSingleLine()
            background = rounded(colour(R.color.navy), 16f, 1, colour(R.color.surface_high))
            setPadding(px(16), px(12), px(16), px(12))
        }
        fun list(query: String) {
            rows.removeAllViews()
            val q = query.trim().lowercase()
            val shown = (if (withDefault) listOf(JSONObject().put("id", "").put("name", "Default")) else emptyList()) +
                models.filter { q.isEmpty() || q in it.optString("name").lowercase() || q in it.optString("id").lowercase() }
            for (m in shown.take(80)) rows.addView(TextView(activity).apply {
                text = m.optString("name")
                setTextColor(colour(R.color.text)); textSize = 16f
                setPadding(px(16), px(14), px(16), px(14))
                background = rounded(colour(R.color.navy), 14f)
                setOnClickListener { picked(m.optString("id"), m.optString("name")); close() }
                Motion.ripple(this)
            }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { bottomMargin = px(6) })
        }
        box.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun afterTextChanged(s: Editable?) = list(s?.toString() ?: "")
        })
        if (models.size > 8) sheet.addView(box, wide(14))
        sheet.addView(ScrollView(activity).apply { isVerticalScrollBarEnabled = false; addView(rows) },
            flexible(10, (activity.resources.displayMetrics.heightPixels * 0.5).toInt()))
        sheet.addView(quiet("Cancel") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
        list("")
    }
}

/** The + in the message box ("Add context"): Camera, Photos, Files, as tiles. */
class AddSheet(activity: Activity, private val picked: (String) -> Unit) : BottomPanel(activity) {
    fun show() {
        val sheet = open("Add", "For the agent whose chat this is")
        val tiles = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        for ((icon, name) in listOf("📷" to "Camera", "🖼" to "Photos", "📄" to "Files")) {
            tiles.addView(LinearLayout(activity).apply {
                orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER
                setPadding(px(8), px(18), px(8), px(18))
                background = rounded(colour(R.color.navy), 18f, 1, colour(R.color.surface_high))
                addView(TextView(activity).apply { text = icon; textSize = 26f; gravity = Gravity.CENTER })
                addView(TextView(activity).apply {
                    text = name; setTextColor(colour(R.color.text)); textSize = 15f; gravity = Gravity.CENTER
                    setPadding(0, px(6), 0, 0)
                })
                setOnClickListener { pop(this); close(); picked(name) }
            }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = if (name != "Files") px(10) else 0
            })
        }
        sheet.addView(tiles, wide(18))
        sheet.addView(quiet("Cancel") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
    }
}

/**
 * A Cursor IDE chat's model, as Cursor's own menu has it (the user's wish, 2026-11-16, shown from his screen): rows
 * for Model, Effort, Context and a Fast switch, each choice from Cursor's catalog for that model. Each change is
 * sent at once, the whole setting, and the rows follow what the chat is then on.
 */
class CursorModelMenu(
    activity: Activity,
    private val menu: List<JSONObject>,  // {id, name, params: [{id, name, kind, values: [{value, name}]}]}
    private var model: String,
    private val settings: MutableMap<String, String>,
    private val title: String = "Model",
    private val subtitle: String = "As in Cursor: the chat switches as you pick",
    private val apply: (model: String, params: Map<String, String>, done: (String?) -> Unit) -> Unit,
) : BottomPanel(activity) {
    private lateinit var rows: LinearLayout
    private lateinit var note: TextView

    fun show() {
        val sheet = open(title, subtitle)
        rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        sheet.addView(rows, wide(14))
        note = TextView(activity).apply { setTextColor(colour(R.color.muted)); textSize = 13f; gravity = Gravity.CENTER }
        sheet.addView(note, wide(10))
        sheet.addView(quiet("Done") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(4) })
        draw()
    }

    private fun entry() = menu.firstOrNull { it.optString("id") == model }

    private fun params(): List<JSONObject> =
        entry()?.optJSONArray("params")?.let { a -> (0 until a.length()).map { a.getJSONObject(it) } } ?: emptyList()

    private fun values(param: JSONObject): List<JSONObject> =
        param.optJSONArray("values")?.let { a -> (0 until a.length()).map { a.getJSONObject(it) } } ?: emptyList()

    private fun draw() {
        rows.removeAllViews()
        rows.addView(row("Model", entry()?.optString("name") ?: model) {
            ModelPicker(activity, "Model", menu.map { JSONObject().put("id", it.optString("id")).put("name", it.optString("name")) },
                withDefault = false) { id, _ ->
                model = id
                // Its own settings: kept where the new model has the same choice, else its first
                val kept = mutableMapOf<String, String>()
                for (p in params()) {
                    val options = values(p).map { it.optString("value") }
                    kept[p.optString("id")] = settings[p.optString("id")]?.takeIf { it in options } ?: options.firstOrNull() ?: ""
                }
                settings.clear(); settings.putAll(kept)
                send()
            }.show()
        })
        // Fast last, as in Cursor
        for (p in params().sortedBy { it.optString("kind") == "bool" }) {
            val id = p.optString("id")
            val options = values(p)
            if (p.optString("kind") == "bool") {
                val on = settings[id] == "true"
                rows.addView(row(p.optString("name"), if (on) "On" else "Off") {
                    settings[id] = if (on) "false" else "true"; send()
                })
            } else {
                val shown = options.firstOrNull { it.optString("value") == settings[id] }?.optString("name") ?: settings[id] ?: ""
                rows.addView(row(p.optString("name"), shown) {
                    ModelPicker(activity, p.optString("name"), options.map { JSONObject().put("id", it.optString("value")).put("name", it.optString("name")) },
                        withDefault = false) { value, _ -> settings[id] = value; send() }.show()
                })
            }
        }
    }

    private fun send() {
        draw()
        note.text = "Switching…"
        apply(model, settings.toMap()) { why ->
            note.text = why ?: "Done."
            note.setTextColor(colour(if (why == null || why.startsWith("Switched")) R.color.muted else R.color.hang))
        }
    }

    private fun row(name: String, value: String, then: () -> Unit) = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
        setPadding(px(16), px(14), px(16), px(14))
        background = rounded(colour(R.color.navy), 14f)
        addView(TextView(activity).apply { text = name; setTextColor(colour(R.color.text)); textSize = 16f },
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        addView(TextView(activity).apply { text = "$value  ›"; setTextColor(colour(R.color.cyan)); textSize = 15f })
        setOnClickListener { then() }
        Motion.ripple(this)  // a row ripples; it doesn't scale
    }.also { it.layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { bottomMargin = px(6) } }
}

/**
 * Long-press on a message (the user's wish, 2026-11-16): copy its words, open its file in another app, or delete it
 * from this phone, with the file it saved. There is no deleting for everyone: words typed into an agent are in its
 * own conversation at once, and the sheet says so.
 */
class MessageSheet(
    activity: Activity,
    private val title: String,
    private val subtitle: String,
    private val words: String?,  // something to copy
    private val onOpen: (() -> Unit)?,  // a file: saved, and opened in another app
    private val mine: Boolean,
    private val savedFiles: Int,  // its saved copies that no other message has
    private val onSelect: (() -> Unit)? = null,  // pick more messages, to delete or copy them together
    private val onDelete: (alsoFiles: Boolean) -> Unit,
) : BottomPanel(activity) {
    fun show() {
        val sheet = open(title, subtitle)
        val rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        sheet.addView(rows, wide(16))
        onSelect?.let { select -> rows.addView(actionRow("☑", "Select", "Pick more messages, then delete or copy them together",
            R.color.text) { close(); select() }) }
        if (!words.isNullOrEmpty()) rows.addView(actionRow("📋", "Copy", "", R.color.text) {
            val clip = activity.getSystemService(android.content.ClipboardManager::class.java)
            clip.setPrimaryClip(android.content.ClipData.newPlainText("Henchline", words))
            close()
        })
        onOpen?.let { open -> rows.addView(actionRow("📂", "Open in another app", "Saved to Downloads/Henchline first", R.color.text) {
            close(); open()
        }) }
        rows.addView(actionRow("🗑", "Delete for me", if (mine) "From this phone: the agent already has your words"
                else "From this phone only", R.color.hang) {
            deleteConfirm(rows, "Delete this from the chat on this phone?", savedFiles, "Delete", onDelete)
        })
        sheet.addView(quiet("Cancel") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
    }
}

/**
 * /later (the user's idea, 2026-11-17): when the words should reach the agent. A few quick choices, or a time
 * picked; for a wake-up, the laptop can be kept from sleeping until then. Below, this chat's scheduled messages, each
 * with Cancel.
 */
class LaterSheet(
    activity: Activity,
    private val words: String,
    private val pending: List<org.json.JSONObject>,
    private val onPick: (at: Long, keepAwake: Boolean) -> Unit,
    private val onCancel: (id: String) -> Unit,
) : BottomPanel(activity) {
    fun show() {
        val sheet = open(if (words.isEmpty()) "Scheduled messages" else "Send later",
            if (words.isEmpty()) "Type /later and your words to schedule one" else "\u201c${words.take(80)}\u201d")
        val rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        sheet.addView(rows, wide(16))
        if (words.isNotEmpty()) {
            val awake = android.widget.CheckBox(activity).apply {
                text = "Keep ${HostPush.computerName(activity)} awake until then (a wake-up)"
                setTextColor(colour(R.color.text)); textSize = 14f
                buttonTintList = android.content.res.ColorStateList.valueOf(colour(R.color.cyan))
            }
            val now = java.util.Calendar.getInstance()
            fun at(hour: Int, minute: Int, tomorrow: Boolean): Long = (now.clone() as java.util.Calendar).apply {
                set(java.util.Calendar.HOUR_OF_DAY, hour); set(java.util.Calendar.MINUTE, minute); set(java.util.Calendar.SECOND, 0)
                set(java.util.Calendar.MILLISECOND, 0)
                if (tomorrow || timeInMillis <= System.currentTimeMillis()) add(java.util.Calendar.DAY_OF_MONTH, 1)
            }.timeInMillis
            val choices = listOf(
                "In 15 minutes" to { System.currentTimeMillis() + 15 * 60_000L },
                "In 1 hour" to { System.currentTimeMillis() + 60 * 60_000L },
                "Tomorrow 08:30" to { at(8, 30, true) },
            )
            for ((label, time) in choices) rows.addView(actionRow("⏰", label, "", R.color.text) {
                close(); onPick(time(), awake.isChecked)
            })
            rows.addView(actionRow("🕘", "Pick a time…", "Today, or tomorrow if it has passed", R.color.text) {
                android.app.TimePickerDialog(activity, R.style.Clock, { _, hour, minute ->
                    close(); onPick(at(hour, minute, false), awake.isChecked)
                }, now.get(java.util.Calendar.HOUR_OF_DAY), now.get(java.util.Calendar.MINUTE),
                    android.text.format.DateFormat.is24HourFormat(activity)).show()
            })
            rows.addView(awake, wide(4))
        }
        if (pending.isNotEmpty()) {
            rows.addView(label("SCHEDULED IN THIS CHAT"), wide(16))
            for (item in pending) {
                val time = android.text.format.DateFormat.getTimeFormat(activity).format(java.util.Date((item.optDouble("at") * 1000).toLong()))
                val day = if (android.text.format.DateUtils.isToday((item.optDouble("at") * 1000).toLong())) "" else "tomorrow or later · "
                val row = actionRow("⏰", "$day$time", item.optString("words").take(60) + "  · tap to cancel", R.color.text) {
                    onCancel(item.optString("id")); close()
                }
                rows.addView(row)
            }
        } else if (words.isEmpty()) {
            rows.addView(TextView(activity).apply {
                text = "Nothing scheduled in this chat."; setTextColor(colour(R.color.muted)); textSize = 14f
            })
        }
        sheet.addView(quiet("Close") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
    }
}

/**
 * Every Cursor chat the laptop has (the user's wish, 2026-11-17: a quiet chat in Cursor's list, "Lolo-tuper action
 * update", couldn't be reached from the phone), newest first, with a search: picking one opens it in Cursor (its
 * window too, when it's closed) and puts it on the crew.
 */
class CursorChatsSheet(
    activity: Activity,
    private val chats: List<JSONObject>,  // {session, name, where, updated, status, open}
    private val pick: (session: String, done: (String?) -> Unit) -> Unit,
) : BottomPanel(activity) {
    fun show() {
        val sheet = open("Cursor chats", "Opens it in Cursor on ${HostPush.computerName(activity)}, then you can talk to it here")
        val rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        val status = TextView(activity).apply { textSize = 13f; setTextColor(colour(R.color.muted)); visibility = View.GONE }
        fun ago(ms: Long): String {
            val minutes = (System.currentTimeMillis() - ms) / 60_000
            return when {
                ms <= 0 -> ""
                minutes < 60 -> "${minutes.coerceAtLeast(1)} min ago"
                minutes < 48 * 60 -> "${minutes / 60} h ago"
                else -> "${minutes / (24 * 60)} days ago"
            }
        }
        fun list(query: String) {
            rows.removeAllViews()
            val q = query.trim().lowercase()
            val shown = chats.filter { q.isEmpty() || q in it.optString("name").lowercase() || q in it.optString("where").lowercase() }
            for (chat in shown.take(80)) {
                val busy = chat.optString("status") == "generating"
                val detail = listOf(chat.optString("where").replace("_", " "), ago(chat.optLong("updated")),
                    if (busy) "working" else if (chat.optBoolean("open")) "window open" else "").filter { it.isNotEmpty() }.joinToString(" · ")
                rows.addView(actionRow(if (busy) "⚡" else "💬", chat.optString("name"), detail, R.color.text) {
                    status.text = "Opening “${chat.optString("name")}” in Cursor…"
                    status.setTextColor(colour(R.color.muted)); status.visibility = View.VISIBLE
                    pick(chat.optString("session")) { why ->
                        if (why == null) close()
                        else { status.text = why; status.setTextColor(colour(R.color.hang)) }
                    }
                })
            }
            if (shown.isEmpty()) rows.addView(TextView(activity).apply {
                text = if (chats.isEmpty()) "No Cursor chats found on ${HostPush.computerName(activity)}." else "No chat matches."
                setTextColor(colour(R.color.muted)); textSize = 13f; setPadding(px(4), px(12), px(4), px(12))
            })
        }
        val box = EditText(activity).apply {
            hint = "Search by name or project"
            setHintTextColor(colour(R.color.muted)); setTextColor(colour(R.color.text)); textSize = 15f; setSingleLine()
            background = rounded(colour(R.color.navy), 16f, 1, colour(R.color.surface_high))
            setPadding(px(16), px(12), px(16), px(12))
            addTextChangedListener(object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
                override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
                override fun afterTextChanged(s: Editable?) = list(s?.toString() ?: "")
            })
        }
        sheet.addView(box, wide(14))
        sheet.addView(ScrollView(activity).apply { isVerticalScrollBarEnabled = false; addView(rows) },
            flexible(10, (activity.resources.displayMetrics.heightPixels * 0.5).toInt()))
        sheet.addView(status, wide(8))
        sheet.addView(quiet("Close") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
        list("")
    }
}

/**
 * Usage drawn as bars (the user's wish, 2026-11-17: not a text dump), for the /usage sheet and the Usage tab: each
 * plan limit with when it resets, the context with what fills it. Green while there's room, amber past 70 %, red past
 * 90 %. fills: the bars fill from empty as they are shown (the first time their numbers are: a redraw just shows).
 */
class UsageDraw(private val activity: Activity, private val fills: Boolean = false) {
    private val dp = activity.resources.displayMetrics.density
    private fun px(v: Int) = (v * dp).toInt()
    private fun colour(id: Int) = activity.getColor(id)
    private fun rounded(fill: Int, radius: Float) = GradientDrawable().apply { setColor(fill); cornerRadius = radius * dp }
    private fun wide(top: Int = 0, height: Int = ViewGroup.LayoutParams.WRAP_CONTENT) =
        LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, height).apply { topMargin = px(top) }
    private val palette = listOf(0xFF2BC4D9.toInt(), 0xFF8E7CFF.toInt(), 0xFFF5A623.toInt(), 0xFF3DBE6B.toInt(),
        0xFFE5484D.toInt(), 0xFF5B9BFF.toInt(), 0xFFD77BD0.toInt(), 0xFF9AA3B0.toInt())

    fun level(percent: Double) = when {
        percent >= 90 -> colour(R.color.hang)
        percent >= 70 -> 0xFFF5A623.toInt()
        else -> 0xFF3DBE6B.toInt()
    }

    fun tokens(n: Long) = when {
        n >= 1_000_000 -> String.format(java.util.Locale.US, "%.1fM", n / 1e6).replace(".0M", "M")
        n >= 1_000 -> "${n / 1000}K"
        else -> "$n"
    }

    fun resets(at: Long): String {
        if (at <= 0) return ""
        val minutes = (at * 1000 - System.currentTimeMillis()) / 60_000
        return when {
            minutes <= 0 -> "Resets now"
            minutes < 60 -> "Resets in $minutes min"
            minutes < 24 * 60 -> "Resets in ${minutes / 60} h ${minutes % 60} min"
            minutes < 7 * 24 * 60 -> "Resets " + android.text.format.DateFormat.format("EEE HH:mm", at * 1000) +
                " · in ${minutes / (24 * 60)} d ${minutes % (24 * 60) / 60} h"
            else -> "Resets " + android.text.format.DateFormat.format("d MMM", at * 1000) + " · in ${minutes / (24 * 60)} days"
        }
    }

    /** A rounded track, filled to the share given, in segments when there are several (filling once: [fills]). */
    fun bar(segments: List<Pair<Double, Int>>) = android.widget.FrameLayout(activity).apply {
        background = rounded(colour(R.color.surface_high), 6f)
        clipToOutline = true
        outlineProvider = android.view.ViewOutlineProvider.BACKGROUND
        val fill = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        var used = 0.0
        for ((share, tint) in segments) {
            val part = share.coerceIn(0.0, 100.0 - used)
            if (part <= 0) continue
            used += part
            fill.addView(View(activity).apply { setBackgroundColor(tint) },
                LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, part.toFloat()))
        }
        if (used < 100) fill.addView(View(activity), LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, (100 - used).toFloat()))
        addView(fill, android.widget.FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        if (fills && used > 0) Motion.fill(fill)
    }

    fun heading(title: String, right: String, rightColour: Int) = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL; gravity = Gravity.BOTTOM
        addView(TextView(activity).apply { text = title; setTextColor(colour(R.color.text)); textSize = 15f },
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        addView(TextView(activity).apply { text = right; setTextColor(rightColour); textSize = 15f; typeface = Typeface.DEFAULT_BOLD })
    }

    fun small(words: String) = TextView(activity).apply {
        text = words; setTextColor(colour(R.color.muted)); textSize = 12f; setPadding(0, px(4), 0, 0)
    }

    fun label(words: String) = TextView(activity).apply {
        text = words; setTextColor(colour(R.color.muted)); textSize = 12f; letterSpacing = 0.08f; typeface = Typeface.DEFAULT_BOLD
    }

    /** Each limit: its name and how much is used, the bar, when it resets. */
    fun limits(into: LinearLayout, limits: org.json.JSONArray?) {
        for (i in 0 until (limits?.length() ?: 0)) {
            val limit = limits!!.getJSONObject(i)
            val percent = limit.optDouble("percent")
            into.addView(heading(limit.optString("label"), "${percent.toInt()}% used", level(percent)), wide(12))
            into.addView(bar(listOf(percent to level(percent))), wide(6, px(12)))
            resets(limit.optLong("resets")).takeIf { it.isNotEmpty() }?.let { into.addView(small(it)) }
        }
    }

    /** How full the context is; with what fills it, when that's known. */
    fun context(into: LinearLayout, context: JSONObject) {
        val percent = context.optDouble("percent")
        val size = context.optLong("size")
        val used = context.optLong("used")
        into.addView(heading(if (size > 0) "${tokens(used)} of ${tokens(size)} tokens" else "Context",
            "${percent.toInt()}%", level(percent)), wide(12))
        val parts = context.optJSONArray("parts")
        if (parts != null && parts.length() > 0 && size > 0) {
            val list = (0 until parts.length()).map { parts.getJSONObject(it) }
            into.addView(bar(list.mapIndexed { i, p -> 100.0 * p.optLong("tokens") / size to palette[i % palette.size] }), wide(6, px(14)))
            for ((i, part) in list.withIndex()) into.addView(LinearLayout(activity).apply {
                orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
                addView(View(activity).apply { background = rounded(palette[i % palette.size], 3f) }, LinearLayout.LayoutParams(px(10), px(10)))
                addView(TextView(activity).apply {
                    text = part.optString("label"); setTextColor(colour(R.color.text)); textSize = 13f; setPadding(px(8), 0, 0, 0)
                }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
                addView(TextView(activity).apply { text = tokens(part.optLong("tokens")); setTextColor(colour(R.color.muted)); textSize = 13f })
            }, wide(6))
        } else into.addView(bar(listOf(percent to level(percent))), wide(6, px(12)))
        if (size > 0) into.addView(small("Free: ${tokens((size - used).coerceAtLeast(0))}"))
    }

    fun notes(into: LinearLayout, notes: org.json.JSONArray?) {
        for (i in 0 until (notes?.length() ?: 0)) into.addView(small(notes!!.getString(i)))
    }
}

/** /usage and /context in a chat: that agent's plan limits and its context, as bars. */
class UsageSheet(activity: Activity, private val usage: JSONObject) : BottomPanel(activity) {
    fun show() {
        val draw = UsageDraw(activity, fills = true)  // the sheet is new: its bars fill as it opens
        val agent = usage.optString("agent").replaceFirstChar { it.uppercase() }
        val sheet = open("$agent usage", usage.optString("model"))
        val body = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        val limits = usage.optJSONArray("limits")
        if (limits != null && limits.length() > 0) {
            body.addView(label("PLAN LIMITS"), wide(16))
            draw.limits(body, limits)
        }
        usage.optJSONObject("context")?.let { context ->
            body.addView(label("CONTEXT"), wide(20))
            draw.context(body, context)
        }
        body.addView(View(activity), wide(10, px(1)))
        draw.notes(body, usage.optJSONArray("notes"))
        sheet.addView(ScrollView(activity).apply { isVerticalScrollBarEnabled = false; addView(body) }, flexible())
        sheet.addView(quiet("Close") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
    }
}

/**
 * Helpers (the design review, 2026-11-21): opened from the chat's avatar at any time. The chats this one started
 * (open, End or Keep in place, a real "Starting" state), Claude's own subagents and workflow runs (running, then
 * earlier today; status only), then every hand-off in order. Kept up to date while open, sized to what it holds.
 */
class MinionSheet(
    activity: Activity,
    private var chain: JSONObject,
    private var helpers: org.json.JSONArray,
    private val claudeChat: Boolean,
    private val session: String,  // the chat it was opened from: a delegated one is asked End or Keep here too
    private val bossName: String,
    private val onOpen: (String) -> Unit,
    private val onDecide: (String, String) -> Unit,
    private val onSeen: (Long) -> Unit = {},  // the newest helper line shown (the laptop's time, ms): "seen" up to there
) : BottomPanel(activity) {
    private lateinit var rows: LinearLayout
    private var drawn = ""  // what the rows were drawn from: redrawn only when it changes (keeps a selection)
    private val expanded = mutableSetOf<String>()  // starting rows and hand-off texts opened by a tap
    private var showEnded = false
    private val timers = mutableListOf<() -> Unit>()  // elapsed times, ticked every second
    private val handler = android.os.Handler(android.os.Looper.getMainLooper())
    private val tick = object : Runnable {
        override fun run() {
            if (!isOpen) return
            timers.forEach { it() }
            handler.postDelayed(this, 1000)
        }
    }

    private fun minions() = chain.takeIf { it.optBoolean("is_boss") }?.optJSONArray("minions") ?: org.json.JSONArray()

    /** This chat itself, when it was delegated and its boss asked to end it: the user is usually here then (the
     *  laptop waits while the child is the chat on the phone). */
    private fun ownPending(): JSONObject? = if (chain.optBoolean("is_boss")) null else
        chain.optJSONArray("minions")?.let { list -> (0 until list.length()).map { list.getJSONObject(it) } }
            ?.firstOrNull { it.optString("session") == session && it.has("end_waiting") }

    private fun newest(): Long = (0 until helpers.length()).maxOfOrNull { (helpers.getJSONObject(it).optDouble("last", 0.0) * 1000).toLong() } ?: 0L

    private fun items(array: org.json.JSONArray) = (0 until array.length()).map { array.getJSONObject(it) }

    private fun subtitle(): String {
        val minions = items(minions())
        val live = minions.count { it.optString("state") != "ended" }
        val running = items(helpers).count { it.optString("state") == "running" }
        val earlier = helpers.length() - running
        return listOfNotNull(
            if (live > 0) "$live ${if (live == 1) "chat" else "chats"} · ${chain.optInt("used")} of ${chain.optInt("slots")} slots" else null,
            if (running > 0) "$running running" else null,
            if (earlier > 0) "$earlier earlier today" else null,
        ).joinToString(" · ")
    }

    fun show() {
        val sheet = open("Helpers", subtitle())
        if (subtitleView == null) {  // made empty: kept as a line for update() to fill
            subtitleView = TextView(activity).apply { setTextColor(colour(R.color.muted)); textSize = 14f; setPadding(0, px(4), 0, 0) }
            sheet.addView(subtitleView)
        }
        rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        // As tall as what it holds, and never pushing Close off the screen
        sheet.addView(ScrollView(activity).apply { isVerticalScrollBarEnabled = false; addView(rows) }, flexible(4))
        sheet.addView(quiet("Close") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
        redraw(force = true)
        handler.postDelayed(tick, 1000)
    }

    /** The laptop's newer answer, while the sheet is open: the rows again, without closing it. */
    fun update(chain: JSONObject, helpers: org.json.JSONArray) {
        this.chain = chain
        this.helpers = helpers
        if (isOpen) redraw()
    }

    private fun redraw(force: Boolean = false) {
        val now = "${chain}|${helpers}|$showEnded|${expanded.sorted()}"
        subtitleView?.text = subtitle()
        subtitleView?.visibility = if (subtitle().isEmpty()) View.GONE else View.VISIBLE
        if (!force && now == drawn) return
        drawn = now
        onSeen(newest())
        rows.removeAllViews()
        timers.clear()
        val minions = items(minions())
        val own = ownPending()
        if (own != null) addOwnPending(own)
        if (minions.isEmpty() && helpers.length() == 0) {
            if (own != null) return
            rows.addView(TextView(activity).apply {
                text = if (claudeChat) "Subagents and workflows Claude starts show here." else "Agents this chat starts show here."
                setTextColor(colour(R.color.muted)); textSize = 14f
            }, wide(16))
            return
        }
        var top = if (own != null) 20 else 12
        if (minions.isNotEmpty()) {
            rows.addView(label("DELEGATED CHATS"), wide(top)); top = 20
            val (ended, live) = minions.partition { it.optString("state") == "ended" }
            live.forEach { addChild(it) }
            if (ended.isNotEmpty()) {
                if (showEnded) ended.forEach { addChild(it) }
                rows.addView(quiet(if (showEnded) "Hide ended" else "Show ${ended.size} ended") {
                    showEnded = !showEnded; redraw()
                }.apply { gravity = Gravity.START or Gravity.CENTER_VERTICAL; minHeight = px(48) }, wide(2))
            }
        }
        val all = items(helpers)
        val (running, earlier) = all.partition { it.optString("state") == "running" }
        if (running.isNotEmpty()) {
            rows.addView(label("RUNNING"), wide(top)); top = 20
            running.forEach { addHelper(it) }
        }
        if (earlier.isNotEmpty()) {
            rows.addView(label("EARLIER"), wide(top)); top = 20
            earlier.forEach { addHelper(it) }
        }
        if (all.isNotEmpty()) rows.addView(TextView(activity).apply {
            text = "Status only: these run inside the chat and can't be opened."
            setTextColor(colour(R.color.muted)); textSize = 12f; setPadding(px(4), px(4), px(4), 0)
        }, wide(2))
        val handoffs = if (minions.isNotEmpty()) chain.optJSONArray("handoffs") else null
        if (handoffs != null && handoffs.length() > 0) {
            rows.addView(label("HAND-OFFS"), wide(top))
            for (i in 0 until handoffs.length()) addHandoff(handoffs.getJSONObject(i), "h$i", if (i == 0) 8 else 16)
        }
    }

    private fun took(seconds: Double): String = when {
        seconds < 60 -> "${seconds.toInt()} s"
        seconds < 3600 -> "${(seconds / 60).toInt()} min"
        else -> "${(seconds / 3600).toInt()} h ${((seconds % 3600) / 60).toInt()} min"
    }

    private fun nowSeconds() = System.currentTimeMillis() / 1000.0

    private fun dot(colourId: Int) = View(activity).apply { background = rounded(colour(colourId), 5f) }

    /** One chat this one started: its state as a dot (a spinner while it starts), what it is, and what to do. */
    private fun addChild(item: JSONObject) {
        val session = item.optString("session")
        val title = listOf(item.optString("agent").replaceFirstChar { it.uppercase() },
            item.optString("where").replace("_", " ")).filter { it.isNotEmpty() }.joinToString(" · ")
        val ask = item.optJSONArray("handoffs")?.let { list ->
            (0 until list.length()).map { list.getJSONObject(it) }.firstOrNull { it.optString("kind") == "ask" }
        }
        val ended = item.optString("state") == "ended"
        val waiting = item.has("end_waiting") && session.isNotEmpty()
        val starting = session.isEmpty() && !ended
        val key = "start:${ask?.optDouble("at") ?: 0.0}:$title"
        val card = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            background = rounded(colour(R.color.navy), 16f)
            setPadding(px(14), px(12), px(14), px(12))
        }
        val line = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL; minimumHeight = px(32)
        }
        if (starting) line.addView(android.widget.ProgressBar(activity).apply {
            isIndeterminate = true
            indeterminateTintList = android.content.res.ColorStateList.valueOf(colour(R.color.muted))
        }, LinearLayout.LayoutParams(px(16), px(16)).apply { marginEnd = px(14) })
        else line.addView(dot(when {
            waiting -> R.color.wait; ended -> R.color.muted; else -> R.color.cyan
        }), LinearLayout.LayoutParams(px(10), px(10)).apply { marginStart = px(3); marginEnd = px(17) })
        val detail = TextView(activity).apply { setTextColor(colour(R.color.muted)); textSize = 12f }
        line.addView(LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            addView(TextView(activity).apply {
                text = title; setTextColor(colour(R.color.text)); textSize = 16f; typeface = Typeface.DEFAULT_BOLD
                maxLines = 1; ellipsize = android.text.TextUtils.TruncateAt.END
            })
            addView(detail)
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        if (session.isNotEmpty()) line.addView(TextView(activity).apply {
            text = "›"; setTextColor(colour(R.color.muted)); textSize = 20f; setPadding(px(8), 0, 0, 0)
        })
        card.addView(line)
        when {
            starting -> {
                val since = ask?.optDouble("at", 0.0) ?: 0.0
                val refresh = {
                    val seconds = if (since > 0) (nowSeconds() - since).coerceAtLeast(0.0) else 0.0
                    if (since > 0 && seconds >= 90) {
                        detail.text = "Still starting · ${HostPush.computerName(activity)} hasn't seen its chat yet"
                        detail.setTextColor(colour(R.color.hang))
                    } else {
                        detail.text = if (since > 0) "Starting · ${took(seconds)}" else "Starting"
                        detail.setTextColor(colour(R.color.muted))
                    }
                }
                refresh(); timers.add(refresh)
                if (ask != null && key in expanded) card.addView(handoffText(ask.optString("text"), full = true), wide(10))
                card.setOnClickListener { if (key in expanded) expanded.remove(key) else expanded.add(key); redraw() }
                card.contentDescription = "$title. Starting. Tap to read what it was asked"
            }
            waiting -> {
                detail.text = "Finished · End or Keep"
                val choices = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.END }
                choices.addView(quiet("Keep") { onDecide(session, "keep") }.apply { minHeight = px(48); minWidth = px(88) })
                choices.addView(Button(activity).apply {
                    text = "End"; isAllCaps = false; textSize = 16f; setTextColor(colour(R.color.hang))
                    typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL); stateListAnimator = null
                    background = rounded(Color.TRANSPARENT, 18f, 1, colour(R.color.hang))
                    setOnClickListener { MinionEndSheet(activity, item) { onDecide(session, "end") }.show() }
                }, LinearLayout.LayoutParams(px(96), px(48)).apply { marginStart = px(8) })
                card.addView(choices, wide(8))
                card.setOnClickListener { close(); onOpen(session) }
                card.contentDescription = "$title. Finished: End or Keep. Tap to open its chat"
            }
            ended -> {
                detail.text = "Ended"
                if (session.isNotEmpty()) card.setOnClickListener { close(); onOpen(session) }
                card.contentDescription = "$title. Ended"
            }
            else -> {
                detail.text = "Working"
                card.setOnClickListener { close(); onOpen(session) }
                card.contentDescription = "$title. Working. Tap to open its chat"
            }
        }
        rows.addView(card, wide(8))
    }

    /** In a delegated chat: its boss asked to end it. Keep, or End through the same question. */
    private fun addOwnPending(item: JSONObject) {
        val card = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            background = rounded(colour(R.color.navy), 16f)
            setPadding(px(14), px(12), px(14), px(12))
            contentDescription = "End requested by $bossName: End or Keep this chat"
        }
        card.addView(LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL; minimumHeight = px(32)
            addView(dot(R.color.wait), LinearLayout.LayoutParams(px(10), px(10)).apply { marginStart = px(3); marginEnd = px(17) })
            addView(LinearLayout(activity).apply {
                orientation = LinearLayout.VERTICAL
                addView(TextView(activity).apply {
                    text = "End requested by $bossName"; setTextColor(colour(R.color.text)); textSize = 16f
                    typeface = Typeface.DEFAULT_BOLD
                })
                addView(TextView(activity).apply {
                    text = "This chat's work is done. Keep it open, or end it"; setTextColor(colour(R.color.muted)); textSize = 12f
                })
            }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        })
        val choices = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.END }
        choices.addView(quiet("Keep") { onDecide(session, "keep") }.apply { minHeight = px(48); minWidth = px(88) })
        choices.addView(Button(activity).apply {
            text = "End"; isAllCaps = false; textSize = 16f; setTextColor(colour(R.color.hang))
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL); stateListAnimator = null
            background = rounded(Color.TRANSPARENT, 18f, 1, colour(R.color.hang))
            setOnClickListener { MinionEndSheet(activity, item) { onDecide(session, "end") }.show() }
        }, LinearLayout.LayoutParams(px(96), px(48)).apply { marginStart = px(8) })
        card.addView(choices, wide(8))
        rows.addView(card, wide(12))
    }

    /** One of Claude's own helpers: not tappable. */
    private fun addHelper(item: JSONObject) {
        val state = item.optString("state")
        val kind = if (item.optString("kind") == "workflow") "workflow" else "subagent"
        val progress = item.optString("progress").takeIf { it.isNotEmpty() }?.let { " · $it agents" }.orEmpty()
        val started = item.optDouble("started", nowSeconds())
        val detail = TextView(activity).apply { setTextColor(colour(R.color.muted)); textSize = 12f }
        val refresh = {
            val seconds = ((if (state == "running") nowSeconds() else item.optDouble("last", nowSeconds())) - started).coerceAtLeast(0.0)
            detail.text = when (state) {
                "running" -> "$kind · running ${took(seconds)}$progress"
                "done" -> "$kind · done after ${took(seconds)}$progress"
                "failed" -> "$kind · failed after ${took(seconds)}"
                else -> "$kind · stopped"
            }
        }
        refresh()
        if (state == "running") timers.add(refresh)
        rows.addView(LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            minimumHeight = px(48); setPadding(px(4), px(6), px(4), px(6))
            importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_YES
            contentDescription = "${item.optString("description")}. ${detail.text}. Status only"
            addView(dot(when (state) {
                "running" -> R.color.cyan; "done" -> R.color.call_live; "failed" -> R.color.hang; else -> R.color.muted
            }), LinearLayout.LayoutParams(px(10), px(10)).apply { marginEnd = px(14) })
            addView(LinearLayout(activity).apply {
                orientation = LinearLayout.VERTICAL
                addView(TextView(activity).apply {
                    text = item.optString("description"); setTextColor(colour(R.color.text)); textSize = 14f
                    maxLines = 2; ellipsize = android.text.TextUtils.TruncateAt.END
                })
                addView(detail)
            }, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        }, wide(2))
    }

    /** One hand-off: its kind as a label, who in a quieter line beside it, and the words (four lines; a tap opens them). */
    private fun addHandoff(handoff: JSONObject, key: String, topMargin: Int) {
        val kind = when (handoff.optString("kind")) { "ask" -> "ASK"; "report" -> "REPORT"; else -> "YOUR CORRECTION" }
        val who = listOf(handoff.optString("agent").replaceFirstChar { it.uppercase() },
            handoff.optString("where").replace("_", " ")).filter { it.isNotEmpty() }.joinToString(" · ")
        rows.addView(LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            addView(label(kind))
            if (who.isNotEmpty()) addView(TextView(activity).apply {
                text = who; setTextColor(colour(R.color.muted)); textSize = 12f; setPadding(px(8), 0, 0, 0)
                maxLines = 1; ellipsize = android.text.TextUtils.TruncateAt.END
            })
        }, wide(topMargin))
        val open = key in expanded
        rows.addView(handoffText(handoff.optString("text"), full = open).apply {
            setOnClickListener { if (key in expanded) expanded.remove(key) else expanded.add(key); redraw() }
        }, wide(4))
    }

    private fun handoffText(words: String, full: Boolean) = TextView(activity).apply {
        text = words; setTextColor(colour(R.color.text)); textSize = 14f
        setPadding(px(12), px(8), px(12), px(10))
        background = rounded(colour(R.color.navy), 14f)
        if (!full) { maxLines = 4; ellipsize = android.text.TextUtils.TruncateAt.END }
    }
}

/** Asked before a delegated chat's terminal is closed (from its End button in Helpers, never on its own). */
class MinionEndSheet(activity: Activity, private val item: JSONObject, private val end: () -> Unit) : BottomPanel(activity) {
    fun show() {
        val who = listOf(item.optString("agent").replaceFirstChar { it.uppercase() },
            item.optString("where").replace("_", " ")).filter { it.isNotEmpty() }.joinToString(" · ")
        val sheet = open("Close $who?", "")
        sheet.addView(TextView(activity).apply {
            text = "Its terminal closes. Anything you typed there that it hasn't passed on goes to the boss first."
            setTextColor(colour(R.color.text)); textSize = 15f; setPadding(0, px(14), 0, px(12))
        })
        val choices = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.END }
        choices.addView(quiet("Keep open") { close() })
        choices.addView(primary("Close", colour(R.color.hang), Color.WHITE).apply {
            setOnClickListener { close(); end() }
        }, LinearLayout.LayoutParams(px(120), px(52)).apply { marginStart = px(8) })
        sheet.addView(choices, wide(8))
    }
}

/**
 * A workflow's phases and agents (the design review's pick, 2026-11-17): each phase with a bar of its agents (done
 * green, failed red, running cyan) and a row per agent; a tap shows what the agent found, and "Ask Claude about
 * this" starts a message about it. Kept up to date every 2 s while open and running.
 */
class WorkflowSheet(
    activity: Activity,
    private var run: JSONObject,
    private val refresh: (then: (JSONObject) -> Unit) -> Unit,
    private val askClaude: (String) -> Unit,
) : BottomPanel(activity) {
    private val draw = UsageDraw(activity)
    private lateinit var rows: LinearLayout
    private var showing: JSONObject? = null  // the agent opened, or null for the phases
    private val handler = android.os.Handler(android.os.Looper.getMainLooper())
    private val poll = object : Runnable {
        override fun run() {
            if (!isOpen) return
            refresh { fresh -> if (isOpen && fresh.optString("id") == run.optString("id")) { run = fresh; redraw() } }
            if (run.optString("state") == "running") handler.postDelayed(this, 2000)
        }
    }

    private fun stateText() = when (run.optString("state")) {
        "running" -> "Running · ${run.optInt("done")}/${run.optInt("total")} agents done"
        "failed" -> "Failed · ${run.optInt("done")}/${run.optInt("total")} agents done"
        "stopped" -> "Stopped · ${run.optInt("done")}/${run.optInt("total")} agents done"
        else -> "Finished · ${run.optInt("total")} agents"
    }

    fun show() {
        val sheet = open("⚙ " + run.optString("name"), stateText())
        rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        // As tall as what it holds (a fixed 520 dp left a large empty sheet), and never pushing Close off
        sheet.addView(ScrollView(activity).apply { isVerticalScrollBarEnabled = false; addView(rows) }, flexible())
        sheet.addView(quiet("Close") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
        redraw()
        if (run.optString("state") == "running") handler.postDelayed(poll, 2000)
    }

    private fun glyph(status: String) = when (status) {
        "done", "empty" -> "✓"; "failed" -> "✗"; "running" -> "●"; else -> "○"
    }

    private fun redraw() {
        subtitleView?.text = stateText()
        rows.removeAllViews()
        showing?.let { agent -> return detail(agent) }
        val phases = run.optJSONArray("phases") ?: return
        for (i in 0 until phases.length()) {
            val phase = phases.getJSONObject(i)
            val agents = phase.optJSONArray("agents")?.let { a -> (0 until a.length()).map { a.getJSONObject(it) } } ?: emptyList()
            val done = agents.count { it.optString("status") in setOf("done", "empty") }
            val failed = agents.count { it.optString("status") == "failed" }
            val running = agents.count { it.optString("status") == "running" }
            rows.addView(draw.heading("${i + 1}  ${phase.optString("title")}", "$done/${agents.size}",
                if (failed > 0) colour(R.color.hang) else colour(R.color.muted)), wide(if (i == 0) 12 else 18))
            if (agents.isNotEmpty()) {
                val each = 100.0 / agents.size
                rows.addView(draw.bar(listOf(done * each to 0xFF3DBE6B.toInt(), failed * each to colour(R.color.hang),
                    running * each to 0xFF2BC4D9.toInt())), wide(6, px(8)))
            }
            // Failed ones first: what needs looking at
            for (agent in agents.sortedBy { if (it.optString("status") == "failed") 0 else 1 }) {
                val result = agent.optString("result").lineSequence().firstOrNull { it.isNotBlank() }?.take(70) ?: ""
                rows.addView(actionRow(glyph(agent.optString("status")), agent.optString("label"),
                    result.ifEmpty { if (agent.optString("status") == "running") "working…" else agent.optString("status") },
                    if (agent.optString("status") == "failed") R.color.hang else R.color.text) {
                    showing = agent; redraw()
                })
            }
        }
        val logs = run.optJSONArray("logs")
        if (logs != null && logs.length() > 0) {
            rows.addView(label("LOG"), wide(16))
            for (i in 0 until logs.length()) rows.addView(draw.small(logs.getString(i).take(200)))
        }
    }

    /** One agent: what it found, in full, to read and copy; ask Claude about it; back to the phases. */
    private fun detail(agent: JSONObject) {
        rows.addView(draw.heading("${glyph(agent.optString("status"))}  ${agent.optString("label")}",
            agent.optString("phase"), colour(R.color.muted)), wide(8))
        rows.addView(TextView(activity).apply {
            text = agent.optString("result").ifEmpty { if (agent.optString("status") == "running") "Still working." else "No result." }
            setTextColor(colour(R.color.text)); textSize = 14f; setTextIsSelectable(true); setPadding(0, px(10), 0, px(6))
        })
        rows.addView(actionRow("💬", "Ask Claude about this", "Starts a message about this agent", R.color.cyan) {
            close(); askClaude("About the workflow's agent \u201c${agent.optString("label")}\u201d (${agent.optString("phase")}): ")
        }, wide(8))
        rows.addView(quiet("‹ Back") { showing = null; redraw() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT))
    }
}

/** Holding your avatar (the design review, 2026-11-17): you, Available or Away, and the way into Settings. */
class YouSheet(
    activity: Activity,
    private val name: String,
    private val away: Boolean,
    private val onAway: (Boolean) -> Unit,
    private val onSettings: () -> Unit,
) : BottomPanel(activity) {
    fun show() {
        val sheet = open(name, if (away) "Away: agents text you, ${HostPush.computerName(activity)} isn't listening" else "Available")
        val track = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            background = rounded(colour(R.color.surface), 20f); setPadding(px(3), px(3), px(3), px(3))
        }
        for ((label, on) in listOf("Available" to false, "Away" to true)) track.addView(TextView(activity).apply {
            text = label; gravity = Gravity.CENTER; textSize = 14f
            setTextColor(colour(if (on == away) R.color.text else R.color.muted))
            if (on == away) background = rounded(colour(R.color.surface_high), 17f)
            setOnClickListener { close(); onAway(on) }
        }, LinearLayout.LayoutParams(0, px(38), 1f))
        sheet.addView(track, wide(16))
        sheet.addView(actionRow("⚙", "Settings", "Calls, chats, ${HostPush.computerName(activity)}", R.color.text) { close(); onSettings() }, wide(14))
        sheet.addView(quiet("Close") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
    }
}

/** How the agents sound (the user's wish, 2026-11-17): where the voices come from (the laptop's, or Jenny made on
 *  this phone), and on the laptop each its own, one voice, or a surprise that stays. */
class VoicesSheet(
    activity: Activity,
    private var setup: JSONObject,
    private val save: (JSONObject, (JSONObject) -> Unit) -> Unit,
    private val preview: (String) -> Unit,
    private val changed: () -> Unit = {},  // Settings' "Agents' voices" value says what the sheet now stands at
) : VoicePanel(activity) {
    private val agents = listOf("claude" to "Claude", "cursor" to "Cursor", "codex" to "Codex", "grok" to "Grok")
    private var body: LinearLayout? = null
    private var offerDownload = false  // Phone tapped before Jenny is here: her download card shows
    private var previewing = false  // Jenny's preview is loading or playing: its ▶ is cyan
    private val onVoice: () -> Unit = {
        activity.runOnUiThread { body?.let { if (isOpen) draw(it) } }
    }
    private var earsBar: DownloadBar? = null  // the speech model's progress, moved without a redraw
    private var earsDrawnRunning = false
    private val onEars: () -> Unit = {
        activity.runOnUiThread {
            if (!isOpen) return@runOnUiThread
            val bar = earsBar?.takeIf { it.isAttachedToWindow && earsDrawnRunning }
            val job = PhoneAsr.download
            val running = job.job != null
            val phase = barPhase(job.phase, running, job.bytes)
            when {
                bar != null && running && phase != null -> bar.show(phase, job.bytes, job.size)
                bar != null && !running && PhoneAsr.ready(activity) -> bar.finish { if (isOpen) body?.let { draw(it) } }
                else -> body?.let { draw(it) }
            }
        }
    }

    fun show() {
        val sheet = open("Voices", "How the agents sound")
        val body = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        this.body = body
        CallService.Bus.voiceListener = onVoice
        followDownload { draw(body) }
        PhoneAsr.download.listen(onEars)
        draw(body)
        sheet.addView(ScrollView(activity).apply { isVerticalScrollBarEnabled = false; addView(body) }, flexible(8))
        sheet.addView(quiet("Close") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
    }

    override fun onClosed() {
        super.onClosed()
        PhoneAsr.download.forget(onEars)
        if (CallService.Bus.voiceListener === onVoice) CallService.Bus.voiceListener = null
    }

    /** "LISTENING ON THE PHONE": who hears the user on a call (PhoneEar), and the speech model it needs: its size,
     *  Download (Cancel while it runs; on mobile data the user is asked first, with the size), or Delete. */
    private fun drawEars(body: LinearLayout) {
        val ready = PhoneAsr.ready(activity)
        val chosen = PhoneEar.mode(activity)
        val shown = PhoneEar.effective(chosen, ready)
        body.addView(label("LISTENING ON THE PHONE"), wide(24))
        val track = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            background = rounded(colour(R.color.navy), 20f); setPadding(px(3), px(3), px(3), px(3))
        }
        for (mode in PhoneEar.Mode.entries) {
            val on = mode == shown
            track.addView(TextView(activity).apply {
                text = mode.label; gravity = Gravity.CENTER; textSize = 12.5f
                setTextColor(colour(if (on) R.color.text else R.color.muted))
                if (on) {
                    background = rounded(colour(R.color.surface_high), 17f)
                    typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                }
                if (mode == PhoneEar.Mode.PHONE && !ready) contentDescription = "Always phone (download the speech model first)"
                setOnClickListener {
                    if (mode == PhoneEar.Mode.PHONE && !ready) {  // not before the model is here: its download, asked first
                        if (PhoneAsr.download.job == null) confirmEars(body)
                        return@setOnClickListener
                    }
                    if (mode == chosen) return@setOnClickListener
                    performHapticFeedback(android.view.HapticFeedbackConstants.CONFIRM)
                    PhoneEar.setMode(activity, mode)
                    draw(body)
                }
            }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, 1f))
        }
        body.addView(track, wide(4, px(40)))
        body.addView(TextView(activity).apply {
            text = PhoneEar.line(chosen, ready); textSize = 13f; setTextColor(colour(R.color.muted))
        }, wide(8))
        val running = PhoneAsr.download.job != null
        val justStopped = earsDrawnRunning && !running
        earsDrawnRunning = running
        val ears = PhoneAsr.download
        val phase = if (ready) null else barPhase(ears.phase, running, ears.bytes)
        val grow = earsBar == null  // the sheet's first bar grows in; one redrawn (it paused, say) stays where it was
        earsBar = phase?.let { DownloadBar(activity).apply { show(it, ears.bytes, ears.size, grow, justPaused = justStopped) } }
        earsBar?.let { body.addView(it, wide(14)) }
        if (!running && phase == null) body.addView(TextView(activity).apply {  // the bar says it while there is one
            textSize = 14f; setTextColor(colour(R.color.text))
            text = if (ready) "${PhoneAsr.NAME} · ready · ${PhoneAsr.sizeOnPhone(activity) / 1_000_000} MB on this phone"
                else PhoneAsr.download.note ?: "${PhoneAsr.NAME} · about ${PhoneAsr.ABOUT_MB} MB, from ${HostPush.computerName(activity)} (Wi-Fi)"
        }, wide(10))
        if (running) body.addView(quiet("Cancel") { PhoneAsr.download.cancel() },
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                gravity = Gravity.END; topMargin = px(6) })
        else if (!ready) body.addView(primary("Download the speech model").apply {
            setOnClickListener { startEars(body, mobileOk = false) }
        }, wide(8, px(52)))
        else body.addView(quiet("Delete it from this phone") {
            if (PhoneEar.mode(activity) == PhoneEar.Mode.PHONE) PhoneEar.setMode(activity, PhoneEar.Mode.AUTOMATIC)
            Thread {
                val all = PhoneAsr.delete(activity)
                activity.runOnUiThread {
                    if (!all) android.widget.Toast.makeText(activity, "Kept part of it: a file couldn't go back to the " +
                        "speech bench's folder.", android.widget.Toast.LENGTH_LONG).show()
                    if (isOpen) draw(body)
                }
            }.start()
        }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
            gravity = Gravity.START; topMargin = px(4) })
    }

    /** The speech model's download. Off Wi-Fi without mobileOk it stops before taking or fetching anything and the
     *  user is asked, with the size still to come (files already on the phone don't count); "Download anyway"
     *  starts it again with mobileOk. thenPhone: once it's whole, the setting becomes Always phone. */
    private fun startEars(body: LinearLayout, mobileOk: Boolean, thenPhone: Boolean = false) {
        PhoneAsr.download.start(activity, PhoneAsr.spec(activity), mobileOk, askMobile = { bytes ->
            activity.runOnUiThread {
                if (!isOpen || activity.isFinishing) return@runOnUiThread
                android.app.AlertDialog.Builder(activity)
                    .setTitle("Use mobile data?")
                    .setMessage("The speech model is ${ModelDownload.mb(bytes)} MB. You're not on Wi-Fi: download it " +
                        "over mobile data, or wait for Wi-Fi.")
                    .setPositiveButton("Download anyway") { _, _ -> startEars(body, mobileOk = true, thenPhone) }
                    .setNegativeButton("Wait for Wi-Fi", null)
                    .show()
            }
        }) { if (thenPhone) PhoneEar.setMode(activity, PhoneEar.Mode.PHONE) }
    }

    /** "Always phone" before the model is here: one question, with the size (and mobile data, when off Wi-Fi). */
    private fun confirmEars(body: LinearLayout) {
        val metered = !PhoneVoice.unmetered(activity)
        android.app.AlertDialog.Builder(activity)
            .setTitle("Download the speech model?")
            .setMessage("Always phone needs it: up to ${PhoneAsr.ABOUT_MB} MB from ${HostPush.computerName(activity)} (less if part of it is " +
                "already on this phone)." + if (metered) " You're not on Wi-Fi: it would use mobile data." else "")
            .setPositiveButton("Download") { _, _ -> startEars(body, mobileOk = metered, thenPhone = true) }  // consent only when the dialog said mobile data
            .setNegativeButton("Not now", null)
            .show()
    }

    private var picking: String? = null  // the agent whose voice list is open
    private var playing: String? = null  // the voice being previewed, cyan for a few seconds

    /** "COMES FROM": Laptop | Phone, built as the mode track; the line under it says what the choice means now. */
    private fun drawSource(body: LinearLayout): VoiceSource.State {
        val service = CallService.Bus.service
        val ready = PhoneVoice.ready(activity)
        val state = VoiceSource.state(PhoneVoice.enabled(activity), ready, service != null, service?.otherHost == true,
            service?.voiceFellBehind == true, service?.voicePreparing == true)
        if (ready || !state.phoneUsable) offerDownload = false
        body.addView(label("COMES FROM"))
        val track = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            background = rounded(colour(R.color.navy), 20f); setPadding(px(3), px(3), px(3), px(3))
        }
        for ((phone, words) in listOf(false to (HostPush.laptopLabel(activity) ?: "Computer"), true to "Phone")) {
            val on = phone == state.phone
            track.addView(TextView(activity).apply {
                text = words; gravity = Gravity.CENTER; textSize = 13f
                setTextColor(colour(if (on) R.color.text else R.color.muted))
                if (on) {
                    background = rounded(colour(R.color.surface_high), 17f)
                    typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                }
                if (state.fixed) isEnabled = false  // another computer's call: the phone's voice, not to be changed now
                else if (phone && !state.phoneUsable) { isEnabled = false; contentDescription = "Phone (not on this call)" }
                else setOnClickListener { pick(body, phone, state, ready, this) }
            }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, 1f))
        }
        body.addView(track, wide(4, px(40)))
        body.addView(TextView(activity).apply {
            text = state.line; textSize = 13f
            setTextColor(colour(if (state.waiting) R.color.wait else R.color.muted))
        }, wide(8))
        if (offerDownload || (JennyDownload.job != null && !ready)) body.addView(downloadCard(thenUse = true), wide(12))
        return state
    }

    /** A tap on Laptop or Phone: the thumb moves at once (with the Away switch's confirming buzz), and a call that's
     *  up changes voice from its next clip. Phone before Jenny is here offers her download instead. */
    private fun pick(body: LinearLayout, phone: Boolean, state: VoiceSource.State, ready: Boolean, tapped: android.view.View) {
        if (phone && !ready) { offerDownload = true; draw(body); return }
        if (phone == state.phone && !(phone && state.waiting)) return  // already there (Phone again retries a fallback)
        tapped.performHapticFeedback(android.view.HapticFeedbackConstants.CONFIRM)
        offerDownload = false
        val service = CallService.Bus.service
        if (service != null && !service.otherHost) service.useVoice(phone) else PhoneVoice.setEnabled(activity, phone)
        draw(body)
    }

    /** Phone chosen: Jenny's one row (with a preview made on this phone), in place of the laptop's voices. */
    private fun drawJenny(body: LinearLayout) {
        body.addView(LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            minimumHeight = px(64)
            addView(TextView(activity).apply {
                text = "J"; gravity = Gravity.CENTER; textSize = 17f; setTextColor(colour(R.color.text))
                typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(colour(R.color.surface_high)) }
            }, LinearLayout.LayoutParams(px(40), px(40)))
            addView(LinearLayout(activity).apply {
                orientation = LinearLayout.VERTICAL
                addView(TextView(activity).apply { text = "Jenny"; setTextColor(colour(R.color.text)); textSize = 15f })
                addView(TextView(activity).apply { text = "British English · every agent"; setTextColor(colour(R.color.muted)); textSize = 13f })
            }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply { marginStart = px(12) })
            addView(TextView(activity).apply {
                text = "▶"; textSize = 18f; gravity = Gravity.CENTER
                setTextColor(colour(if (previewing) R.color.cyan else R.color.text))
                background = ripple(); contentDescription = "Play Jenny's voice"
                setOnClickListener {
                    if (previewing) return@setOnClickListener
                    previewing = true; draw(body)
                    previewJenny { _ ->
                        // about the line's length after it starts playing
                        body.postDelayed({ previewing = false; if (isOpen) draw(body) }, 3000)
                    }
                }
            }, LinearLayout.LayoutParams(px(48), px(48)))
        }, wide(16))
        body.addView(TextView(activity).apply {
            text = "${HostPush.capitalName(activity)}'s voices are kept for when you switch back."
            textSize = 12f; setTextColor(colour(R.color.muted))
        }, wide(4))
        body.addView(quiet("Manage download") { PhoneVoiceSheet(activity) { activity.runOnUiThread { if (isOpen) draw(body) } }.show() },
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                gravity = Gravity.START; topMargin = px(4) })
    }

    private fun draw(body: LinearLayout) {
        body.removeAllViews()
        val mode = setup.optString("mode", "own")
        PhoneVoice.setLaptopMode(activity, mode)
        changed()
        if (drawSource(body).phone) { drawJenny(body); drawEars(body); return }
        // On the sheet's surface the track needs the darker navy to show (the Chat|Plan switch sits on navy)
        val track = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            background = rounded(colour(R.color.navy), 20f); setPadding(px(3), px(3), px(3), px(3))
        }
        for ((id, label) in listOf("own" to "Each its own", "one" to "One voice", "surprise" to "Surprise me")) {
            track.addView(TextView(activity).apply {
                text = label; gravity = Gravity.CENTER; textSize = 12.5f
                setTextColor(colour(if (id == mode) R.color.text else R.color.muted))
                if (id == mode) background = rounded(colour(R.color.surface_high), 17f)
                setOnClickListener {
                    val change = JSONObject().put("mode", id)
                    if (id == "surprise") change.put("again", true)
                    picking = null
                    save(change) { setup = it; draw(body) }
                }
            }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, 1f))
        }
        body.addView(track, wide(16, px(40)))
        body.addView(TextView(activity).apply {
            text = when (mode) {
                "one" -> "One voice for every agent: tap an agent to pick it"
                "surprise" -> "Surprise me: tap it again for new voices"
                else -> "Each agent sounds different: tap one to pick its voice"
            }
            textSize = 13f; setTextColor(colour(R.color.muted))
        }, wide(8))
        val showing = setup.optJSONObject("showing")
        val choices = setup.optJSONArray("choices")
        val canPick = mode != "surprise" && choices != null && choices.length() > 0
        for ((id, name) in agents) {
            val voice = showing?.optJSONObject(id)
            val voiceId = voice?.optString("id").orEmpty()
            val voiceName = voice?.optString("name").orEmpty().ifEmpty { voiceId }
            val open = canPick && picking == id
            body.addView(LinearLayout(activity).apply {
                orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
                minimumHeight = px(64)
                if (canPick) {
                    background = ripple()
                    setOnClickListener { picking = if (open) null else id; draw(body) }
                }
                addView(ImageView(activity).apply { setImageResource(MainActivity.avatarOf(id)) },
                    LinearLayout.LayoutParams(px(40), px(40)))
                addView(LinearLayout(activity).apply {
                    orientation = LinearLayout.VERTICAL
                    addView(TextView(activity).apply { text = name; setTextColor(colour(R.color.text)); textSize = 15f })
                    addView(TextView(activity).apply { text = voiceName; setTextColor(colour(R.color.muted)); textSize = 13f })
                }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply { marginStart = px(12) })
                if (canPick) addView(TextView(activity).apply {
                    text = if (open) "⌄" else "›"; textSize = 18f; setTextColor(colour(R.color.muted))
                    gravity = Gravity.CENTER
                }, LinearLayout.LayoutParams(px(24), px(48)))
                addView(TextView(activity).apply {
                    text = "▶"; textSize = 18f; gravity = Gravity.CENTER
                    setTextColor(colour(if (voiceId.isNotEmpty() && voiceId == playing) R.color.cyan else R.color.text))
                    background = ripple(); contentDescription = "Play $name's voice"
                    setOnClickListener { if (voiceId.isNotEmpty()) play(body, voiceId) }
                }, LinearLayout.LayoutParams(px(48), px(48)))
            })
            if (open) addVoiceList(body, choices!!, voiceId, mode, id)
        }
        drawEars(body)
    }

    /** The voices to choose from, as in the model picker: one row each, the chosen one marked. */
    private fun addVoiceList(body: LinearLayout, choices: org.json.JSONArray, current: String, mode: String, agent: String) {
        val list = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            background = rounded(colour(R.color.navy), 18f); setPadding(px(4), px(4), px(4), px(4))
        }
        for (i in 0 until choices.length()) {
            val choice = choices.optJSONObject(i) ?: continue
            val vid = choice.optString("id")
            if (vid.isEmpty()) continue
            val chosen = vid == current
            list.addView(LinearLayout(activity).apply {
                orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
                minimumHeight = px(48); setPadding(px(12), 0, px(4), 0); background = ripple()
                addView(TextView(activity).apply {
                    text = choice.optString("name").ifEmpty { vid }; textSize = 14f
                    setTextColor(colour(if (chosen) R.color.text else R.color.muted))
                    if (chosen) typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
                if (chosen) addView(TextView(activity).apply { text = "✓"; textSize = 15f; setTextColor(colour(R.color.text)) },
                    LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
                        .apply { marginEnd = px(8) })
                addView(TextView(activity).apply {
                    text = "▶"; textSize = 15f; gravity = Gravity.CENTER; background = ripple()
                    setTextColor(colour(if (vid == playing) R.color.cyan else R.color.muted))
                    contentDescription = "Play ${choice.optString("name").ifEmpty { vid }}"
                    setOnClickListener { play(body, vid) }
                }, LinearLayout.LayoutParams(px(48), px(48)))
                setOnClickListener {
                    if (chosen) { picking = null; draw(body); return@setOnClickListener }
                    val change = JSONObject().put("mode", mode).put("voice", vid)
                    if (mode == "own") change.put("agent", agent)
                    picking = null
                    save(change) { setup = it; draw(body) }
                }
            })
        }
        body.addView(list, wide(2))
    }

    /** A preview: its ▶ turns cyan while it plays (about the length of a sample line). */
    private fun play(body: LinearLayout, voice: String) {
        preview(voice)
        playing = voice; draw(body)
        body.postDelayed({ if (playing == voice) { playing = null; if (isOpen) draw(body) } }, 4000)
    }

    private fun nextVoice(choices: org.json.JSONArray, current: String): String {
        val ids = (0 until choices.length()).map { choices.getJSONObject(it).optString("id") }.filter { it.isNotEmpty() }
        if (ids.isEmpty()) return current
        val at = ids.indexOf(current)
        return ids[(at + 1) % ids.size]
    }
}

/** /show: this terminal, the whole screen, or one window. A window is grabbed by its id, so a locked screen still shows it. */
class ShowSheet(
    activity: Activity,
    private val windows: List<JSONObject>,
    private val onPick: (String, String) -> Unit,
) : BottomPanel(activity) {
    fun show() {
        val sheet = open("Show", "A picture into this chat")
        val rows = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        rows.addView(actionRow("▭", "This terminal", "Drawn from the terminal, locked or not", R.color.cyan) {
            close(); onPick("pane", "")
        })
        rows.addView(actionRow("▣", "The screen", "The whole screen. Locked, this is the lock screen", R.color.text) {
            close(); onPick("screen", "")
        }, wide(8))
        if (windows.isEmpty()) rows.addView(TextView(activity).apply {
            text = "No other windows."; textSize = 13f; setTextColor(colour(R.color.muted))
        }, wide(12))
        else {
            rows.addView(label("WINDOWS"), wide(16))
            for (window in windows) rows.addView(actionRow("▢", window.optString("app").ifEmpty { "Window" },
                window.optString("title").ifEmpty { window.optString("id") }, R.color.text) {
                close(); onPick("window", window.optString("id"))
            })
        }
        sheet.addView(ScrollView(activity).apply { isVerticalScrollBarEnabled = false; addView(rows) }, flexible(8))
        sheet.addView(quiet("Close") { close() }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END; topMargin = px(8) })
    }
}

/** Which folder a new chat's agent doesn't trust yet, from the computer's folder list: pure, for the JVM tests. */
object TrustRules {
    /** The agents whose trust question the computer answers once the user said yes (call/server.py ASKS_TRUST). */
    val ASKING = setOf("claude", "codex", "grok")

    /** Untrusted only when the computer says so for that agent: an older computer sends no map (and asks nothing). */
    fun untrusted(trusted: JSONObject?, agent: String): Boolean = trusted != null && trusted.has(agent) && !trusted.optBoolean(agent)
}
