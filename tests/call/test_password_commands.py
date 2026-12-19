"""call/password_commands.py: which commands are run, and running them with the
password while keeping it out of their output."""

import io
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox

from call import password_commands as pc
from call.password_commands import NotAsked, Scrubber
from call.password_requests import Mode


PYTHON = str(Path(sys.executable).resolve())


class Preparing(unittest.TestCase):
    def test_the_program_is_named_by_its_full_path_as_found(self):
        # Not its link's target: a multi-call binary (busybox, rust coreutils) picks its job by the name it runs as
        self.assertEqual(pc.resolve_commands([["env", "true"]], Mode.STDIN, "/usr/bin:/bin"),
                         [["/usr/bin/env", "true"]])

    def test_a_program_this_user_could_change_is_refused(self):
        folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        program = folder / "sudo"
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        with self.assertRaisesRegex(NotAsked, "you can change"):
            pc.resolve_commands([["sudo", "-S", "true"]], Mode.STDIN, str(folder))
        with self.assertRaisesRegex(NotAsked, "you can change"):
            pc.resolve_commands([[str(program)]], Mode.STDIN, None)
        link = folder / "linked"
        link.symlink_to("/usr/bin/env")  # a link the user could point elsewhere, even to a root-owned program
        with self.assertRaisesRegex(NotAsked, "you can change"):
            pc.resolve_commands([[str(link)]], Mode.STDIN, None)
        deep = folder / "a/b"
        deep.mkdir(parents=True)
        (deep / "c").symlink_to(program)
        with self.assertRaisesRegex(NotAsked, "you can change"):  # a folder several levels up is the user's
            pc.resolve_commands([[str(deep / "c")]], Mode.STDIN, None)

    def test_a_root_owned_link_to_a_program_the_user_could_change_is_refused(self):
        program = Path(tempfile.mkdtemp(dir=sandbox.HOME)) / "tool"
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        root_link = Path("/usr/bin/env")  # stands in for a root-owned link: only its target is the user's
        with mock.patch.object(Path, "is_symlink", lambda self: self == root_link), \
                mock.patch.object(Path, "readlink", lambda self: program):
            with self.assertRaisesRegex(NotAsked, str(program.parent)):
                pc.resolve_commands([["/usr/bin/env"]], Mode.STDIN, None)

    def test_sudo_reading_stdin_needs_k_wherever_it_is(self):
        sudo = shutil.which("sudo")
        if sudo is None:
            self.skipTest("no sudo here")
        search = os.path.dirname(sudo)
        for argv in (["sudo", "-S", "true"], ["sudo", "-u", "kite", "-S", "true"], ["sudo", "--stdin", "id"],
                     ["sudo", "--user", "root", "-S", "id"], ["sudo", "-nS", "id"],
                     ["env", "LANG=C", "sudo", "-S", "id"], ["ssh", "kite", "sudo", "-S", "id"],
                     ["sudo", "-S", "sort", "-k2", "f"], ["ssh", "-k", "kite", "sudo", "-S", "id"],
                     ["sudo", "-u", "-k", "-S", "id"], ["sudo", "-S", "--user", "-k", "id"]):
            if argv[0] != "sudo" and not shutil.which(argv[0]):
                continue
            with self.assertRaisesRegex(NotAsked, "add -k", msg=argv):
                pc.resolve_commands([argv], Mode.STDIN, search + ":/usr/bin:/bin")
        for argv in (["sudo", "-S", "-k", "true"], ["sudo", "-kS", "true"], ["sudo", "-Sk", "-u", "kite", "true"],
                     ["sudo", "-S", "--reset-timestamp", "true"], ["sudo", "-u", "kite", "true"],
                     ["env", "sudo", "-S", "-k", "id"], ["ssh", "kite", "sudo", "-Sk", "id"], ["env", "-S", "id"],
                     ["sudo", "-u", "root", "-S", "-k", "id"], ["sudo", "--user=root", "-Sk", "id"],
                     ["sudo", "-uroot", "-k", "-S", "id"]):
            if argv[0] != "sudo" and not shutil.which(argv[0]):
                continue
            self.assertEqual(len(pc.resolve_commands([argv], Mode.STDIN, search + ":/usr/bin:/bin")), 1, argv)

    def test_arguments_the_agent_could_change_are_named_per_command(self):
        folder = tempfile.mkdtemp(dir=sandbox.HOME)
        Path(folder, "site.yml").write_text("")
        Path(folder, "install.sh").write_text("")
        commands = [["/usr/bin/env", "-S", "./install.sh", "missing.txt", "/usr/bin/id"],
                    ["/usr/bin/env", "site.yml", f"--inventory={folder}/site.yml", "{password_file}"],
                    ["/usr/bin/env", "-c", "print(1)"],
                    ["/usr/bin/env", "./setup.sh", "later/run.sh", "/usr/bin/not-there-yet"]]
        self.assertEqual(pc.writable_paths(commands, folder),
                         [["./install.sh"], ["site.yml", f"{folder}/site.yml"], [], ["./setup.sh", "later/run.sh"]])

    def test_a_program_behind_a_link_to_a_folder_the_user_could_change_is_refused(self):
        mine = Path(tempfile.mkdtemp(dir=sandbox.HOME))  # the user's: its program could be swapped
        (mine / "bin").mkdir()
        (mine / "bin/tool").write_text("#!/bin/sh\n")
        (mine / "bin/tool").chmod(0o755)
        links = Path(tempfile.mkdtemp(dir=sandbox.HOME))  # stands in for root's folder holding a link to it
        (links / "bin").symlink_to(mine / "bin", target_is_directory=True)
        real = pc._writable_place
        with mock.patch.object(pc, "_writable_place",
                               lambda path: real(path) if str(path).startswith(str(mine)) else None):
            with self.assertRaisesRegex(NotAsked, "you can change"):
                pc.resolve_commands([[str(links / "bin/tool")]], Mode.STDIN, None)

    def test_a_missing_program_or_empty_command_is_refused(self):
        with self.assertRaisesRegex(NotAsked, "no such program"):
            pc.resolve_commands([["no-such-program-here"]], Mode.STDIN, "/usr/bin")
        with self.assertRaises(NotAsked):
            pc.resolve_commands([["/usr/bin/env"], []], Mode.STDIN, None)

    def test_file_mode_needs_the_placeholder_in_every_command(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": tempfile.mkdtemp(dir=sandbox.HOME)}):
            with self.assertRaisesRegex(NotAsked, "password_file"):
                pc.resolve_commands([["/usr/bin/env", "{password_file}"], ["/usr/bin/env"]], Mode.FILE, None)
            self.assertEqual(len(pc.resolve_commands([["/usr/bin/env", "--x={password_file}"]], Mode.FILE, None)), 1)
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/no/such/folder"}), self.assertRaises(NotAsked):
            pc.resolve_commands([["/usr/bin/env", "{password_file}"]], Mode.FILE, None)


class Scrubbing(unittest.TestCase):
    def scrubbed(self, chunks: list[bytes], password: bytes = b"hunter2") -> bytes:
        out = io.BytesIO()
        scrubber = Scrubber(bytearray(password), out)
        for chunk in chunks:
            scrubber.feed(chunk)
        scrubber.flush()
        return out.getvalue()

    def test_the_password_is_removed_wherever_the_chunks_split_it(self):
        text = b"say hunter2, and hunter2 again: hunter"
        for one in range(len(text) + 1):
            for two in range(one, len(text) + 1):
                got = self.scrubbed([text[:one], text[one:two], text[two:]])
                self.assertEqual(got, b"say [password removed], and [password removed] again: hunter", (one, two))

    def test_one_byte_at_a_time_and_overlapping_starts(self):
        text = b"huhunter2hunter2h"
        self.assertEqual(self.scrubbed([text[i:i + 1] for i in range(len(text))]),
                         b"hu[password removed][password removed]h")
        self.assertEqual(self.scrubbed([b"aaab"], b"aab"), b"a[password removed]")

    def test_output_without_the_password_passes_unchanged(self):
        self.assertEqual(self.scrubbed([b"hunt", b"er", b"3\n"]), b"hunter3\n")


def python(code: str) -> list[str]:
    return [PYTHON, "-c", code]


class Running(unittest.TestCase):
    def run_all(self, commands, mode=Mode.STDIN, prompt="", password=b"hunter2", wait_s=pc.PROMPT_WAIT_S):
        out, err = io.BytesIO(), io.BytesIO()
        code = pc.run_commands(commands, bytearray(password), mode, prompt, out, err, prompt_wait_s=wait_s)
        return code, out.getvalue(), err.getvalue()

    def test_stdin_gets_the_password_and_its_output_never_shows_it(self):
        code, out, err = self.run_all([python(
            "import sys; p = sys.stdin.readline(); print(len(p), repr(p)); print('err', p, file=sys.stderr)")])
        self.assertEqual(code, 0)
        self.assertEqual(out, b"8 '[password removed]\\n'\n")
        self.assertEqual(err, b"err [password removed]\n\n")

    def test_commands_stop_at_the_first_that_fails_with_its_code(self):
        code, out, _ = self.run_all([python("print('one')"), python("print('two'); raise SystemExit(3)"),
                                     python("print('three')")])
        self.assertEqual((code, out), (3, b"one\ntwo\n"))

    def test_a_command_that_never_reads_its_input_still_runs(self):
        self.assertEqual(self.run_all([python("print('quiet')")])[:2], (0, b"quiet\n"))

    def test_file_mode_puts_the_path_in_and_deletes_the_file_after(self):
        runtime = tempfile.mkdtemp(dir=sandbox.HOME)
        reads = ("import os, sys, stat; p = sys.argv[1].split('=', 1)[1]; "
                 "print(oct(stat.S_IMODE(os.stat(p).st_mode)), open(p).read() == 'hunter2', p.startswith(sys.argv[2]))")
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
            code, out, _ = self.run_all([python(reads) + ["--file={password_file}", runtime],
                                         python("raise SystemExit(5)") + ["{password_file}"]], Mode.FILE)
        self.assertEqual((code, out), (5, b"0o600 True True\n"))
        self.assertEqual(os.listdir(runtime), [])

    def test_file_mode_without_a_runtime_folder_is_refused_before_anyone_is_asked(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), self.assertRaisesRegex(NotAsked, "XDG_RUNTIME_DIR"):
            pc.resolve_commands([["/usr/bin/env", "{password_file}"]], Mode.FILE, None)

    def test_file_mode_keeps_the_exit_code_when_the_command_deleted_the_file(self):
        runtime = tempfile.mkdtemp(dir=sandbox.HOME)
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
            code, _, _ = self.run_all([python("import os, sys; os.unlink(sys.argv[1]); raise SystemExit(4)")
                                       + ["{password_file}"]], Mode.FILE)
        self.assertEqual(code, 4)

    def test_prompt_mode_types_it_at_the_terminal_once_the_prompt_shows(self):
        code, out, _ = self.run_all([python(
            "import getpass, os, sys; print('tty', os.isatty(0)); p = getpass.getpass('Code for kite: '); "
            "print('got', len(p)); print('echo', p)")], Mode.PROMPT, "Code for kite:")
        self.assertEqual(code, 0)
        text = out.decode()
        self.assertIn("tty True", text)
        self.assertIn("got 7", text)
        self.assertIn("echo [password removed]", text)
        self.assertNotIn("hunter2", text)

    def test_prompt_mode_kills_a_command_that_never_asks_and_types_nothing(self):
        started = time.monotonic()
        code, out, err = self.run_all([python("import sys, time; print('busy'); sys.stdout.flush(); "
                                              "time.sleep(30); print(sys.stdin.readline())")],
                                      Mode.PROMPT, "Password:", wait_s=1)
        self.assertEqual(code, 1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn(b"busy", out)
        self.assertIn(b"nothing was typed", err)

    def test_prompt_mode_stops_a_command_that_asks_again_and_types_once(self):
        started = time.monotonic()
        code, out, err = self.run_all([python(
            "import getpass; getpass.getpass('Password: '); print('wrong'); getpass.getpass('Password: ')")],
            Mode.PROMPT, "Password:")
        self.assertEqual(code, 1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn(b"wrong", out)
        self.assertIn(b"asked again", err)

    def test_prompt_mode_says_so_when_the_command_ends_without_asking(self):
        code, out, err = self.run_all([python("print('done')")], Mode.PROMPT, "Password:")
        self.assertEqual(code, 0)
        self.assertIn(b"ended without asking", err)


if __name__ == "__main__":
    unittest.main()
