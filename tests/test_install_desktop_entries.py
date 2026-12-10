"""install.sh agents takes the debugging port an older Henchline added out of Cursor's desktop entries (Cursor 3.33
and later refuse it and don't start), and has Cursor show its chats on the accessibility bus: one key in its argv.json
and one in its settings, each added once, marked, and never over a choice of the user's."""

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = (ROOT / "install.sh").read_text()
STEP = re.search(r"^import re, sys\nfrom pathlib import Path\napps, argv.*?(?=^PYEOF$)", INSTALL, re.S | re.M).group(0)
FLAG = "--remote-debugging-port=9333"
ARGV = ('// Arguments for the editor.\n{\n\t// "disable-hardware-acceleration": true,\n'
        '\t"enable-crash-reporter": true\n}\n')


def run(entries: dict[str, str], argv: str | None = ARGV, settings: str | None = None) -> tuple[dict[str, str], str]:
    """The step run on a folder of desktop entries, an argv.json and a settings.json (None: no such file): every file
    afterwards by name, and what the step said."""
    with tempfile.TemporaryDirectory() as folder:
        apps = Path(folder) / "applications"
        apps.mkdir()
        for name, text in entries.items():
            (apps / name).write_text(text)
        files = {"argv.json": argv, "settings.json": settings}
        for name, text in files.items():
            if text is not None:
                (Path(folder) / name).write_text(text)
        done = subprocess.run([sys.executable, "-c", STEP, str(apps), *(str(Path(folder) / n) for n in files)],
                              capture_output=True, text=True, check=True)
        return {f.name: f.read_text() for f in [*apps.iterdir(), *Path(folder).glob("*.json")]}, done.stdout


def entry(exec_line: str, name: str = "Cursor") -> str:
    return f"[Desktop Entry]\nName={name}\n{exec_line}\n"


class DesktopEntries(unittest.TestCase):
    def test_the_port_an_older_install_added_is_taken_out(self):
        out, said = run({"cursor.desktop": entry(f"Exec=/usr/share/cursor/cursor {FLAG} --classic %F")})
        self.assertIn("Exec=/usr/share/cursor/cursor --classic %F", out["cursor.desktop"])
        self.assertIn("cursor.desktop", said)

    def test_an_entry_without_it_is_left_alone(self):
        text = entry("Exec=/usr/share/cursor/cursor %F")
        out, said = run({"cursor.desktop": text})
        self.assertEqual(out["cursor.desktop"], text)
        self.assertNotIn("cursor.desktop", said)

    def test_other_apps_untouched(self):
        other = entry(f"Exec=/usr/bin/chromium {FLAG} %u", name="Chromium")
        self.assertEqual(run({"chromium.desktop": other})[0]["chromium.desktop"], other)


class AccessibilityKeys(unittest.TestCase):
    def test_both_keys_are_added_as_marked_lines(self):
        out, _ = run({}, settings='{\n    "window.zoomLevel": 1\n}\n')
        self.assertIn('\t"force-renderer-accessibility": true,  // Henchline\n', out["argv.json"])
        self.assertIn('"enable-crash-reporter": true', out["argv.json"])
        self.assertIn('\t"editor.accessibilitySupport": "off",  // Henchline\n', out["settings.json"])
        self.assertIn('"window.zoomLevel": 1', out["settings.json"])

    def test_missing_and_empty_files_get_the_key_alone(self):
        out, _ = run({}, argv=None, settings="{}\n")
        self.assertEqual(out["argv.json"], '{\n\t"force-renderer-accessibility": true  // Henchline\n}\n')
        self.assertEqual(out["settings.json"], '{\n\t"editor.accessibilitySupport": "off"  // Henchline\n}\n')

    def test_a_second_run_changes_nothing(self):
        first, _ = run({}, settings="{}\n")
        again, said = run({}, argv=first["argv.json"], settings=first["settings.json"])
        self.assertEqual(again, first)
        self.assertEqual(said, "")

    def test_the_users_own_choice_stands_and_is_said(self):
        mine = '{\n    "editor.accessibilitySupport": "on"\n}\n'
        out, said = run({}, settings=mine)
        self.assertEqual(out["settings.json"], mine)
        self.assertIn("left as it is", said)

    def test_a_commented_out_key_is_not_a_choice(self):
        out, _ = run({}, argv='{\n\t// "force-renderer-accessibility": false,\n\t"a": 1\n}\n')
        self.assertIn('\t"force-renderer-accessibility": true,  // Henchline\n', out["argv.json"])

    def test_an_object_holding_only_comments_gets_no_trailing_comma(self):
        out, _ = run({}, argv='{\n\t// "disable-hardware-acceleration": true\n\t/* nothing\n\tset */\n}\n')
        self.assertIn('\t"force-renderer-accessibility": true  // Henchline\n', out["argv.json"])

    def test_a_key_on_the_brace_line_or_behind_a_comma_is_the_users(self):
        for mine in ('{"editor.accessibilitySupport": "on"}\n',
                     '{ "a": 1, "editor.accessibilitySupport": "auto",\n}\n'):
            out, said = run({}, settings=mine)
            self.assertEqual(out["settings.json"], mine)
            self.assertIn("left as it is", said)

    def test_uninstalling_takes_out_exactly_the_marked_lines(self):
        added, _ = run({}, settings='{\n    "window.zoomLevel": 1\n}\n')
        with tempfile.TemporaryDirectory() as folder:
            for name in ("argv.json", "settings.json"):
                path = Path(folder) / name
                path.write_text(added[name])
                subprocess.run(["sed", "-i", UNMARK, str(path)], check=True)
            self.assertEqual((Path(folder) / "argv.json").read_text(), ARGV)
            self.assertEqual((Path(folder) / "settings.json").read_text(), '{\n    "window.zoomLevel": 1\n}\n')


# The sed expression remove_agents runs on both files
UNMARK = re.search(r"sed -i '(\\\|  // Henchline\$\|d)' \"\$added\"", INSTALL).group(1)


if __name__ == "__main__":
    unittest.main()
