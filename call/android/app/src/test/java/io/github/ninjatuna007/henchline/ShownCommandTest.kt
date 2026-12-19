package io.github.ninjatuna007.henchline

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** The password card's "runs anything" warning, and each command shown as the words it is. */
class ShownCommandTest {
    private fun anything(vararg argv: String) = ShownCommand.runsAnything(argv.toList())

    @Test fun shellsAndInterpretersRunAnything() {
        assertTrue(anything("/usr/bin/bash", "-c", "true"))
        assertTrue(anything("/usr/bin/python3.12", "-c", "print(1)"))
        assertTrue(anything("/usr/bin/env", "python3", "-c", "import sys"))
        assertTrue(anything("/usr/bin/sudo", "-S", "bash", "-c", "id"))
        assertTrue(anything("/usr/bin/sudo", "-S", "-u", "root", "VAR=1", "/bin/sh"))
        assertTrue(anything("/usr/bin/sudo", "-Su", "root", "perl"))
        assertTrue(anything("/usr/bin/sudo", "--user=root", "--", "node"))
        assertTrue(anything("/usr/bin/sudo", "env", "-i", "PATH=/bin", "nice", "-n", "5", "timeout", "5", "zsh"))
        assertTrue(anything("/usr/bin/sudo", "-S", "-s"))  // sudo's own shell
        assertTrue(anything("/usr/bin/sudo", "-iS"))
        assertTrue(anything("/usr/bin/env", "-S", "ls -l"))
        assertTrue(anything("/usr/bin/sudo", "-S", "xargs", "rm"))
    }

    @Test fun sshWithARemoteCommandRunsAnything() {
        assertTrue(anything("/usr/bin/ssh", "kite", "sudo -S -k id"))
        assertTrue(anything("/usr/bin/ssh", "-A", "-p", "2222", "-o", "BatchMode=yes", "kite", "id"))
        assertTrue(anything("/usr/bin/env", "ssh", "-p2222", "kite", "uptime"))
        assertFalse(anything("/usr/bin/ssh", "-p", "2222", "kite"))  // a login: no command named
        assertFalse(anything("/usr/bin/ssh", "-A", "kite"))
    }

    @Test fun aNamedProgramDoesNot() {
        assertFalse(anything("/usr/bin/sudo", "-S", "apt", "install", "foo"))
        assertFalse(anything("/usr/bin/sudo", "-S", "-u", "bash", "apt"))  // bash is -u's value: the user
        assertFalse(anything("/usr/bin/sudo", "-ubash", "apt"))
        assertFalse(anything("/usr/bin/kinit", "admin"))
        assertFalse(anything("/usr/bin/ansible-playbook", "--become-password-file={password_file}", "site.yml"))
        assertFalse(anything("/usr/bin/sudo", "-S", "true"))
    }

    @Test fun wordsAreShownSoTheirBoundariesShow() {
        assertEquals("/usr/bin/sudo -S apt install foo",
            ShownCommand.shown(listOf("/usr/bin/sudo", "-S", "apt", "install", "foo")))
        assertEquals("/usr/bin/env 'two words' '' 'it'\\''s' --file={password_file}",
            ShownCommand.shown(listOf("/usr/bin/env", "two words", "", "it's", "--file={password_file}")))
    }

    @Test fun invisibleCharactersAreWrittenOut() {
        // A right-to-left override, a zero-width space, a tab, a line separator and a tag character (outside the BMP)
        assertEquals("/usr/bin/rm '\\u{202E}fdp.exe' 'a\\u{200B}b' 'x\\u{0009}y' 'p\\u{2028}q' 'z\\u{E0041}'",
            ShownCommand.shown(listOf("/usr/bin/rm", "\u202Efdp.exe", "a\u200Bb", "x\ty", "p\u2028q",
                "z" + String(Character.toChars(0xE0041)))))
        assertEquals("caf\u00e9", ShownCommand.shown(listOf("caf\u00e9")).removeSurrounding("'"))
        assertEquals("/home/kite/\\u{202E}gpj.sh", ShownCommand.visible("/home/kite/\u202Egpj.sh"))  // a folder
    }
}
