"""handsfree deploy --launcher NAME (voice/minions.py): a helper started through the user's own launcher, as that
launcher's agent, never with more than its boss. tmux and the call server are faked throughout."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)
from voice.desktop.tmux import InBox
from voice import chains, minions
from voice.desktop import Tab
from voice.launchers import Launcher
from voice.minions import deploy
from voice.permissions import launcher_level
from voice.state import Speaker

LOCAL = Launcher("my-local", ("my-local-claude",), "claude")


class Deploying(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        self.offered = [LOCAL]
        self.boss_level = 0
        terms = mock.Mock()
        terms.type_line.return_value = True
        self.server = mock.Mock()
        self.server.trusted_folders.return_value = [str(self.folder)]
        self.server.spawned.return_value = []
        self.boss = Speaker(f"boss-{id(self)}", "claude", "job", Tab("tmux", "%3"))
        self.start = mock.Mock(return_value=Tab("tmux", "%7"))
        self.failure = ""
        for patch in (mock.patch.object(minions, "read_launchers", lambda: (self.offered, {"gone.json": "no-such isn't a program on PATH"})),
                      mock.patch("voice.permissions.level", lambda *a: self.boss_level),
                      mock.patch("voice.desktop.tmux.start", self.start),
                      mock.patch("voice.desktop.tmux.launcher_failure", lambda tab, launcher, up: self.failure),
                      mock.patch("voice.desktop.tmux.composer_ready", return_value=True),
                      mock.patch("voice.desktop.tmux.press_enter_while_in_box", return_value=InBox.LEFT),
                      mock.patch("voice.desktop.tmux.pane_pid", return_value=42),
                      mock.patch("voice.desktop.tmux.pane_pids", return_value={}),
                      mock.patch("voice.desktop.tmux.end"),
                      mock.patch("voice.desktop.current", return_value=mock.Mock(terminals=terms)),
                      mock.patch.object(minions, "_server", return_value=self.server),
                      mock.patch.object(minions, "_trusted", lambda agent, server: [self.folder]),
                      mock.patch.object(minions, "_reports_reach", return_value=True),
                      mock.patch.object(minions, "_old_bridge", return_value=False),
                      mock.patch.object(minions, "_trust_question_up", return_value=False)):
            patch.start()
            self.addCleanup(patch.stop)

    def deploy(self, *words: str) -> int:
        return deploy([*words, "--folder", str(self.folder), "--ask", "look"], lambda: self.boss)

    def test_a_helper_starts_through_the_launcher_with_its_childs_flags(self):
        with mock.patch("builtins.print") as said:
            self.assertEqual(self.deploy("--launcher", "my-local", "--name", "local1"), 0)
        self.assertEqual(self.start.call_args.args, ("claude", self.folder))
        # the boss asks: so does the helper, through the launcher
        self.assertEqual(self.start.call_args.kwargs, {"flags": ["--permission-mode", "default"], "launcher": LOCAL})
        self.assertEqual(self.server.notice.call_args.args[0], f"my-local started in {self.folder.name}")
        self.assertIn("deployed claude through my-local", said.call_args.args[0])
        launch = chains.history(chains.chain_of(self.boss.session))[-1]
        self.assertEqual((launch["agent"], launch["pane"]), ("claude", "%7"))

    def test_agent_and_launcher_together_is_an_error(self):
        with mock.patch("builtins.print") as said:
            self.assertEqual(self.deploy("--agent", "claude", "--launcher", "my-local"), 1)
        self.assertIn("not both", said.call_args.args[0])
        self.start.assert_not_called()

    def test_a_launcher_not_offered_says_why(self):
        with mock.patch("builtins.print") as said:
            self.assertEqual(self.deploy("--launcher", "gone"), 1)
        self.assertIn("no-such isn't a program on PATH", said.call_args.args[0])
        self.start.assert_not_called()

    def test_a_launcher_whose_own_words_give_more_than_the_boss_is_refused(self):
        self.offered = [Launcher("my-local", ("my-local-claude", "--permission-mode", "bypassPermissions"), "claude")]
        self.boss_level = 2
        with mock.patch("builtins.print") as said:
            self.assertEqual(self.deploy("--launcher", "my-local"), 1)
        self.assertIn("--permission-mode bypassPermissions", said.call_args.args[0])
        self.start.assert_not_called()
        self.offered = [Launcher("my-local", ("my-local-claude", "--permission-mode=acceptEdits"), "claude")]
        with mock.patch("builtins.print"):
            self.assertEqual(self.deploy("--launcher", "my-local"), 0)  # less than the boss: fine
        self.assertIn("own permission words (--permission-mode acceptEdits), no more than its boss has",
                      self.server.notice.call_args.args[1])

    def test_a_codex_launcher_that_would_leave_henchlines_sandbox_is_refused(self):
        self.boss_level = 2  # a Claude boss in auto: a Codex helper of its own would get -s workspace-write
        for command in (("my-codex", "-a", "never", "-s", "danger-full-access"), ("my-codex", "-a", "on-request")):
            self.offered = [Launcher("my-codex", command, "codex")]
            with mock.patch("builtins.print") as said:
                self.assertEqual(self.deploy("--launcher", "my-codex"), 1)
            self.assertIn("would let a helper do more", said.call_args.args[0])
        self.start.assert_not_called()

    def test_a_grok_launcher_is_refused(self):
        self.offered = [Launcher("my-grok", ("my-grok",), "grok")]
        self.boss_level = 2
        with mock.patch("builtins.print") as said:
            self.assertEqual(self.deploy("--launcher", "my-grok"), 1)
        self.assertIn("can't start through a launcher", said.call_args.args[0])
        self.start.assert_not_called()

    def test_a_launcher_that_fails_is_said_and_closed(self):
        self.failure = "my-local exited before Claude came up: out of memory"
        with mock.patch("builtins.print") as said, mock.patch("voice.desktop.tmux.end") as end:
            self.assertEqual(self.deploy("--launcher", "my-local"), 1)
        self.assertEqual(said.call_args.args[0], "not started: my-local exited before Claude came up: out of memory")
        end.assert_called_once_with(Tab("tmux", "%7"))


class OwnWords(unittest.TestCase):
    def test_levels_of_a_launchers_own_words(self):
        self.assertEqual(launcher_level(LOCAL), (0, []))
        self.assertEqual(launcher_level(Launcher("a", ("w", "--permission-mode", "auto"), "claude")),
                         (2, ["--permission-mode auto"]))
        self.assertEqual(launcher_level(Launcher("a", ("w", "--permission-mode", "made-up"), "claude"))[0], 3)
        self.assertEqual(launcher_level(Launcher("a", ("w", "--dangerously-skip-permissions"), "claude"))[0], 3)
        self.assertEqual(launcher_level(Launcher("a", ("w", "--force"), "cursor"))[0], 2)
        self.assertEqual(launcher_level(Launcher("a", ("w", "-a", "untrusted"), "codex"))[0], 3)  # partial: config.toml
        self.assertEqual(launcher_level(Launcher("a", ("w", "-c", 'model="x"'), "codex")), (0, []))  # not permissions
        # Codex: all three of approval, sandbox and reviewer, or the rest would come from config.toml
        whole = ("w", "-a", "never", "-s", "workspace-write", "-c", 'approvals_reviewer="user"')
        self.assertEqual(launcher_level(Launcher("a", whole, "codex"))[0], 2)
        self.assertEqual(launcher_level(Launcher("a", ("w", "-a", "untrusted", "--sandbox=read-only", "--config",
                                                       "approvals_reviewer=user"), "codex"))[0], 0)
        self.assertEqual(launcher_level(Launcher("a", ("w", "-a", "never", "-s", "danger-full-access", "-c",
                                                       'approvals_reviewer="user"'), "codex"))[0], 3)
        self.assertEqual(launcher_level(Launcher("a", ("w", "-a", "never", "-s", "danger-full-access"), "codex"))[0], 3)
        self.assertEqual(launcher_level(Launcher("a", ("w", "-a", "on-request"), "codex"))[0], 3)  # reviewer, sandbox
        self.assertEqual(launcher_level(Launcher("a", ("w", "--full-auto"), "codex"))[0], 3)
        self.assertEqual(launcher_level(Launcher("a", ("w", "-c", 'approval_policy="never"'), "codex"))[0], 3)
        self.assertEqual(launcher_level(Launcher("a", ("w", "-a", "untrusted", "-s", "workspace-write", "-c",
                                                       'approvals_reviewer="auto_review"'), "codex"))[0], 3)


if __name__ == "__main__":
    unittest.main()
