package io.github.ninjatuna007.henchline

/**
 * A command as the password card shows it (PasswordRequestCard): its words, and whether it can run anything.
 *
 *     ShownCommand.shown(listOf("/usr/bin/sudo", "-S", "-k", "two words"))  // /usr/bin/sudo -S -k 'two words'
 *     ShownCommand.runsAnything(listOf("/usr/bin/sudo", "-S", "-k", "bash", "-c", "id"))  // true
 */
object ShownCommand {
    private val SHELLS = setOf("sh", "bash", "dash", "zsh", "ksh", "mksh", "fish", "csh", "tcsh", "busybox", "su",
        "script", "expect", "xargs", "find", "sg", "watch", "parallel")
    private val INTERPRETER = Regex("(python|pypy|perl|ruby|node|nodejs|deno|bun|php|lua|luajit|tclsh|wish|" +
        "awk|gawk|mawk|nawk|julia|Rscript|pwsh|guile|racket|ghci|irb|jshell|osascript)[0-9.]*")
    // Programs that run another program named after their own options: the card looks past them
    private val WRAPPERS = setOf("sudo", "doas", "env", "nice", "nohup", "setsid", "stdbuf", "timeout", "ionice",
        "time", "pkexec", "unbuffer")
    // Their options that take the next word as their value
    private val VALUED = mapOf(
        "sudo" to setOf("-u", "-g", "-C", "-D", "-h", "-p", "-R", "-T", "-U", "-r", "-t", "--user", "--group",
            "--close-from", "--chdir", "--host", "--prompt", "--chroot", "--command-timeout", "--other-user",
            "--role", "--type"),
        "doas" to setOf("-u", "-C"), "env" to setOf("-u", "-C", "--unset", "--chdir"),
        "nice" to setOf("-n", "--adjustment"), "ionice" to setOf("-c", "-n", "-p", "--class", "--classdata"),
        "stdbuf" to setOf("-i", "-o", "-e"), "timeout" to setOf("-s", "-k", "--signal", "--kill-after"),
        "pkexec" to setOf("--user"))
    // Their options that run a shell themselves (sudo -s, env -S "...")
    private val SHELL_OPTIONS = mapOf("sudo" to setOf("-s", "-i", "-e", "--shell", "--login", "--edit"),
        "doas" to setOf("-s"), "env" to setOf("-S", "--split-string"))

    /** Whether this command can run anything at all: a shell or an interpreter, itself or behind sudo, env and
     *  the like. A warning on the card; the command shown in full is what the user checks. */
    fun runsAnything(argv: List<String>): Boolean {
        var at = 0
        while (at < argv.size) {
            val name = argv[at].substringAfterLast('/')
            if (name in SHELLS || INTERPRETER.matches(name)) return true
            if (name == "ssh") return sshRunsACommand(argv.drop(at + 1))
            if (name !in WRAPPERS) return false
            at++
            // Past the wrapper's options (and env's or sudo's NAME=VALUE, timeout's duration) to what it runs
            var positional = if (name == "timeout") 1 else 0
            while (at < argv.size) {
                val word = argv[at]
                if (word == "--") { at++; break }
                val assignment = (name == "env" || name == "sudo") && '=' in word && !word.startsWith("=") &&
                    !word.startsWith("-")
                if (word.startsWith("-") && word.length > 1) {
                    val shell = SHELL_OPTIONS[name].orEmpty()
                    val valued = VALUED[name].orEmpty()
                    var takesNext = false
                    if (word.startsWith("--")) {
                        val option = word.substringBefore('=')
                        if (option in shell) return true
                        takesNext = option in valued && '=' !in word
                    } else {
                        // A cluster as getopt reads it: "-Su root" is -S, then -u with the next word; in
                        // "-uroot" the rest of the word is -u's value
                        for (j in 1 until word.length) {
                            val flag = "-${word[j]}"
                            if (flag in shell) return true
                            if (flag in valued) { takesNext = j == word.length - 1; break }
                        }
                    }
                    at += if (takesNext) 2 else 1
                } else if (assignment) {
                    at++
                } else if (positional > 0) {
                    positional--; at++
                } else break
            }
        }
        return false
    }

    private val SSH_VALUED = "BbcDEeFIiJLlmOoPpQRSWw".toSet()  // ssh's short options that take a value

    /** Whether ssh's words (after "ssh") name a remote command: a shell on the other end runs it, so it runs
     *  anything. Past ssh's options and their values, the first word is the host; any word after it is the command. */
    private fun sshRunsACommand(words: List<String>): Boolean {
        var at = 0
        while (at < words.size && words[at].startsWith("-") && words[at] != "--") {
            val word = words[at]
            val valued = word.drop(1).indexOfFirst { it in SSH_VALUED }
            at += if (valued >= 0 && valued == word.length - 2) 2 else 1  // "-p22" carries its value
        }
        if (at < words.size && words[at] == "--") at++
        return words.size > at + 1
    }

    private val PLAIN = Regex("[A-Za-z0-9_@%+=:,./{}-]+")
    private val INVISIBLE = setOf(Character.CONTROL, Character.FORMAT, Character.LINE_SEPARATOR,
        Character.PARAGRAPH_SEPARATOR).map { it.toInt() }.toSet()

    /** word with every control, format (bidi, zero-width) or line-separating character written as \u{XXXX}, so
     *  none can reorder, hide or break what the card shows: "a\u200Bb" becomes a\u{200B}b. */
    fun visible(word: String): String = buildString {
        word.codePoints().forEach { c ->
            if (Character.getType(c) in INVISIBLE) append("\\u{%04X}".format(c)) else appendCodePoint(c)
        }
    }

    /** argv as one line a person reads as the words it is: each word visible(), plain ones bare, anything else in
     *  single quotes. */
    fun shown(argv: List<String>): String = argv.joinToString(" ") { word ->
        val seen = visible(word)
        if (PLAIN.matches(seen)) seen else "'" + seen.replace("'", "'\\''") + "'"
    }
}
