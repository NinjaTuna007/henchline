package io.github.ninjatuna007.henchline

import android.app.Activity
import android.graphics.drawable.GradientDrawable
import android.view.Gravity
import android.view.View
import android.view.inputmethod.EditorInfo
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import org.json.JSONArray

/**
 * The chat question card's form for Claude's multiple-choice questions (its AskUserQuestion tool), as the laptop's
 * question_of sends them: per question its header, the question, its choices (radio buttons, or ticks for several
 * picks) with their descriptions, and a "Type something" box; then Submit. In a Cursor terminal, whose bridge sends
 * only Enter and typed words, a question with several picks says to answer it on the laptop, and there is no
 * Submit.
 *
 *     val form = ChoicesCard(activity) { picks -> post /chat/answer {"session", "picks": picks, "asked"} }
 *     card.addView(form.view)
 *     form.show(asking.getJSONArray("questions"), inCursorTerminal = asking.optBoolean("enter"))
 *
 * submit gets one array per question of its picks: choice numbers from 1, and the typed words if any, e.g.
 * [[2], [1, 3, "kiwi"], ["medium, please"]]. It is called only once every question has a pick.
 */
class ChoicesCard(private val activity: Activity, private val submit: (JSONArray) -> Unit) {
    val view = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL; visibility = View.GONE }
    private val picks = mutableListOf<() -> JSONArray?>()  // per question: its picks, null while it has none

    private fun dp(value: Int) = (value * activity.resources.displayMetrics.density).toInt()

    /** The form for these questions, in place of any earlier one (whose picks go with it). */
    fun show(questions: JSONArray, inCursorTerminal: Boolean) {
        view.removeAllViews(); picks.clear()
        val wide = { top: Int -> LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT).apply { topMargin = dp(top) } }
        var laptopOnly = false
        for (q in 0 until questions.length()) {
            val question = questions.getJSONObject(q)
            val several = question.optBoolean("multiSelect")
            view.addView(TextView(activity).apply {
                text = question.optString("header").uppercase(); textSize = 12f; letterSpacing = 0.08f
                setTextColor(activity.getColor(R.color.muted))
            }, wide(12))
            view.addView(TextView(activity).apply {
                text = question.optString("question"); textSize = 15f; setTextColor(activity.getColor(R.color.text))
            }, wide(2))
            if (several && inCursorTerminal) {
                laptopOnly = true
                view.addView(TextView(activity).apply {
                    text = "It takes several picks: answer this one on the laptop. A Cursor terminal only takes " +
                        "Enter and typed words from here."
                    textSize = 13f; setTextColor(activity.getColor(R.color.wait))
                }, wide(4))
                picks.add { null }
                continue
            }
            val options = question.optJSONArray("options") ?: JSONArray()
            val buttons = mutableListOf<android.widget.CompoundButton>()
            val holder: LinearLayout = if (several) LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
                else android.widget.RadioGroup(activity)
            for (o in 0 until options.length()) {
                val option = options.getJSONObject(o)
                val label = option.optString("label")
                val about = option.optString("description")
                val box = if (several) android.widget.CheckBox(activity) else android.widget.RadioButton(activity)
                val button = box.apply {
                    id = View.generateViewId()
                    text = if (about.isEmpty()) label else android.text.SpannableString("$label\n$about").apply {
                        val start = label.length + 1
                        val muted = activity.getColor(R.color.muted)
                        setSpan(android.text.style.ForegroundColorSpan(muted), start, length, 0)
                        setSpan(android.text.style.RelativeSizeSpan(0.85f), start, length, 0)
                    }
                    textSize = 15f; setTextColor(activity.getColor(R.color.text))
                    buttonTintList = android.content.res.ColorStateList.valueOf(activity.getColor(R.color.cyan))
                    contentDescription = "$label: ${if (several) "tick" else "pick"} it for " +
                        question.optString("header")
                }
                buttons.add(button)
                holder.addView(button, wide(2))
            }
            view.addView(holder, wide(4))
            val typed = EditText(activity).apply {
                hint = "Type something"; textSize = 15f; setTextColor(activity.getColor(R.color.text))
                setHintTextColor(activity.getColor(R.color.muted))
                inputType = EditorInfo.TYPE_CLASS_TEXT or EditorInfo.TYPE_TEXT_FLAG_CAP_SENTENCES
                contentDescription = "Your own answer for ${question.optString("header")}"
            }
            view.addView(typed, wide(2))
            if (!several) {  // one answer: a pick clears the box, words in the box clear the pick
                buttons.forEach { b -> b.setOnCheckedChangeListener { _, on -> if (on) typed.setText("") } }
                typed.addTextChangedListener(object : android.text.TextWatcher {
                    override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
                    override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
                    override fun afterTextChanged(s: android.text.Editable?) {
                        if (!s.isNullOrBlank()) (holder as android.widget.RadioGroup).clearCheck()
                    }
                })
            }
            picks.add {
                val chosen = JSONArray()
                buttons.forEachIndexed { i, b -> if (b.isChecked) chosen.put(i + 1) }
                typed.text.toString().trim().takeIf { it.isNotEmpty() }?.let { chosen.put(it) }
                if (chosen.length() == 0) null else chosen
            }
        }
        if (laptopOnly) return  // no Submit that could never be pressed: the note above says where to answer
        view.addView(android.widget.Button(activity).apply {
            text = "Submit"; isAllCaps = false; textSize = 16f; stateListAnimator = null
            setTextColor(activity.getColor(R.color.navy))
            background = GradientDrawable().apply {
                cornerRadius = dp(18).toFloat(); setColor(activity.getColor(R.color.cyan))
            }
            contentDescription = "Submit your answers to Claude"
            setOnClickListener { submitIfAnswered() }
        }, LinearLayout.LayoutParams(dp(120), dp(44)).apply { topMargin = dp(12); gravity = Gravity.END })
    }

    private fun submitIfAnswered() {
        val each = picks.map { it() }
        if (each.any { it == null }) {
            Toast.makeText(activity, "Answer every question first.", Toast.LENGTH_LONG).show()
            return
        }
        submit(JSONArray(each))
    }
}
