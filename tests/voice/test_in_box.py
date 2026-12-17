"""Words typed into an agent's pane must have left its prompt box: where they are is read from the pane's screen
(real screens of each agent, tests/fixtures/screens), and Enter is pressed again only while they are still there,
never into a question."""

import multiprocessing
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # noqa: F401 - first: a throwaway HOME
from voice.desktop import Tab
from voice.desktop import tmux
from voice.desktop.tmux import InBox

SCREENS = Path(__file__).resolve().parents[1] / "fixtures/screens"
NOTE = "[note] Reply with the single word ok."
PHONE = "[phone · text] Reply with the single word ok."
QUEUED = "[note] QUEUED: afterwards also say the word kiwi."
LINES = "[note] line one of a longer message\nline two\nline three\nline four\nline five\nline six\n"
PANE = Tab("tmux", "%7")
ENTER = ("send-keys", "-t", "%7", "Enter")


def screen(name: str) -> list[str]:
    return (SCREENS / f"{name}.txt").read_text().splitlines()


class ClaudePrompt(unittest.TestCase):
    def test_what_is_below_its_last_rule_on_real_screens(self):
        bash = tmux.claude_prompt(screen("claude-2.1.345-permission-bash-lines"))
        self.assertEqual(bash[0], " Bash command")
        self.assertIn(" │ mkdir -p out && cd out", bash)
        self.assertFalse(any("Run exactly" in line for line in bash))  # the user's prompt above: chat, not prompt
        write = tmux.claude_prompt(screen("claude-2.1.345-permission-write-below-bash"))
        self.assertEqual(write[:2], [" Create file", " hello.txt"])
        self.assertFalse(any("wc -l" in line for line in write))  # the command run before it

    def test_a_question_taller_than_the_pane_is_all_of_it(self):
        edit = screen("claude-2.1.345-permission-long-edit")
        self.assertEqual(tmux.claude_prompt(edit), edit)


class WhereTheWordsAre(unittest.TestCase):
    def test_each_agents_real_screens(self):
        cases = [
            # Claude
            ("claude-2.1.332-idle", NOTE, InBox.LEFT),  # its hint text ('Try "fix typecheck errors"') is not the words
            ("claude-2.1.332-words-in-box", PHONE, InBox.STILL_THERE),
            ("claude-2.1.332-words-in-box", NOTE, InBox.LEFT),  # other words there: a draft of the user's
            ("claude-2.1.332-pasted-text", LINES, InBox.STILL_THERE),  # folded: "[Pasted text #1 +6 lines]"
            ("claude-2.1.332-working", PHONE, InBox.LEFT),  # echoed in the transcript above, gone from the box
            ("claude-2.1.332-sent-idle", PHONE, InBox.LEFT),
            ("claude-2.1.332-permission-question", PHONE, InBox.QUESTION_UP),
            ("claude-2.1.332-permission-question-pasted-into", PHONE, InBox.QUESTION_UP),
            ("claude-2.1.332-trust", PHONE, InBox.QUESTION_UP),
            ("claude-2.1.345-permission-bash-lines", PHONE, InBox.QUESTION_UP),
            ("claude-2.1.345-permission-long-edit", PHONE, InBox.QUESTION_UP),  # its prompt fills the pane
            ("claude-2.1.345-permission-write-below-bash", PHONE, InBox.QUESTION_UP),
            ("claude-2.1.345-permission-bash-short", PHONE, InBox.QUESTION_UP),
            ("claude-2.1.345-permission-bash-wrapped", PHONE, InBox.QUESTION_UP),  # a long line wrapped at 120
            ("claude-2.1.345-permission-webfetch-helper", PHONE, InBox.QUESTION_UP),  # a helper's call
            ("claude-2.1.345-permission-bash-scrolled", PHONE, InBox.QUESTION_UP),  # "↑ 28 more lines"
            # Words sent while the agent works: each draws them queued outside its box, so they have left it
            ("claude-2.1.332-sent-while-working", QUEUED, InBox.LEFT),  # "Press up to edit queued messages"
            ("codex-0.144.6-sent-while-working", QUEUED, InBox.LEFT),  # "Messages to be submitted after next tool call"
            ("cursor-cli-2026.12.04-sent-while-working", QUEUED, InBox.LEFT),  # its "follow-ups" frame above
            ("grok-2.0.6-sent-while-working", QUEUED, InBox.LEFT),  # "Queued 1" above
            # The Cursor CLI
            ("cursor-cli-2026.12.04-idle", NOTE, InBox.LEFT),
            ("cursor-cli-2026.12.04-words-in-box", NOTE, InBox.STILL_THERE),
            ("cursor-cli-2026.12.04-pasted-lines", LINES, InBox.STILL_THERE),  # its first line scrolled out of the box
            ("cursor-cli-2026.12.04-working", NOTE, InBox.LEFT),  # "Add a follow-up"
            ("cursor-cli-2026.12.04-sent-idle", NOTE, InBox.LEFT),
            ("cursor-cli-2026.12.04-trust", NOTE, InBox.QUESTION_UP),  # framed like a box
            ("cursor-cli-2026.12.04-disarmed-slash-in-box", "/\u200bmodel is what I typed by mistake",
             InBox.STILL_THERE),  # the capture keeps the zero-width space
            # Codex, which draws no box
            ("codex-0.144.6-idle", NOTE, InBox.LEFT),
            ("codex-0.144.6-words-in-box", NOTE, InBox.STILL_THERE),
            ("codex-0.144.6-pasted-lines", LINES, InBox.STILL_THERE),
            ("codex-0.144.6-working-after-two-sends", NOTE, InBox.LEFT),
            ("codex-0.144.6-sent-idle-after-two-sends", NOTE, InBox.LEFT),
            ("codex-0.144.6-trust", NOTE, InBox.QUESTION_UP),
            # Grok Build
            ("grok-2.0.6-idle", NOTE, InBox.LEFT),
            ("grok-2.0.6-words-in-box", NOTE, InBox.STILL_THERE),
            ("grok-2.0.6-pasted-lines", LINES, InBox.STILL_THERE),  # folded: "[Pasted: 6 lines]"
            ("grok-2.0.6-working", LINES, InBox.LEFT),
            ("grok-2.0.6-sent-idle", LINES, InBox.LEFT),
            ("grok-2.0.6-trust", NOTE, InBox.QUESTION_UP),
        ]
        for name, words, where in cases:
            with self.subTest(screen=name, words=words[:20]):
                self.assertIs(tmux.words_in_box(screen(name), words), where)

    def test_every_captured_screen_is_in_the_table_above(self):
        table = [line for line in Path(__file__).read_text().splitlines() if line.strip().startswith('("')]
        named = {line.split('"')[1] for line in table}
        self.assertEqual({f.stem for f in SCREENS.glob("*.txt")} - named, set())

    def test_a_screen_that_is_no_agents_has_no_box(self):
        self.assertIs(tmux.words_in_box(["$ ls", "index.html", "$ "], NOTE), InBox.NO_BOX)
        self.assertIs(tmux.words_in_box([], NOTE), InBox.NO_BOX)

    def test_a_long_message_wrapped_in_the_box_is_still_there(self):
        rule = "─" * 40
        words = "[phone · text] please look at the failing test in the parser and tell me what it expects"
        wrapped = ["● earlier", rule, "❯ [phone · text] please look at the", "  failing test in the parser and tell",
                   "  me what it expects", rule, "  ⏵⏵ auto mode on"]
        self.assertIs(tmux.words_in_box(wrapped, words), InBox.STILL_THERE)

    def test_a_short_word_in_the_box_is_not_taken_for_part_of_the_message(self):
        rule = "─" * 40
        box = ["● earlier", rule, "❯ ok", rule, "  ⏵⏵ auto mode on"]
        self.assertIs(tmux.words_in_box(box, NOTE), InBox.LEFT)  # "ok" is in the message, and says nothing
        self.assertIs(tmux.words_in_box(box, "ok"), InBox.STILL_THERE)  # the whole message, though short

    def test_words_that_say_do_you_want_are_not_a_question(self):
        rule = "─" * 40
        ask = "[henchline · deploy] You were started by another agent.\n\nDo you want to check the logs? Report it."
        stuck = ["● earlier", rule, "❯ [henchline · deploy] You were started by another agent.", "",
                 "  Do you want to check the logs? Report it.", rule, "  ⏵⏵ auto mode on"]
        sent = ["❯ [henchline · deploy] You were started by another agent.",
                "  Do you want to check the logs? Report it.", "✻ Thinking…", rule, "❯ ", rule, "  ⏵⏵ auto mode on"]
        self.assertIs(tmux.words_in_box(stuck, ask), InBox.STILL_THERE)
        self.assertIs(tmux.words_in_box(sent, ask), InBox.LEFT)

    def test_a_box_far_from_the_bottom_is_not_the_box(self):
        rule = "─" * 40
        above = ["● earlier", rule, "❯ " + NOTE, rule, *["  a long answer"] * 8]
        self.assertIs(tmux.words_in_box(above, NOTE), InBox.NO_BOX)

    def test_codex_showing_no_question_is_not_asking(self):
        idle = screen("codex-0.144.6-sent-idle-after-two-sends")
        # Its own answer says "Do you want"
        answered = [line.replace("• ok", "• Done. Do you want me to add tests as well?") for line in idle]
        self.assertNotEqual(answered, idle)
        self.assertIs(tmux.words_in_box(answered, NOTE), InBox.LEFT)
        # The user's echoed message starts "1."
        echoed = [line.replace("  [note] Reply with the single word ok.", "› 1. first do this") for line in idle]
        self.assertNotEqual(echoed, idle)
        self.assertIs(tmux.words_in_box(echoed, NOTE), InBox.LEFT)
        # The words just typed say it, and sit in its prompt
        ours = "[phone · text] do you want the long or the short version?"
        typed = [line.replace("› " + NOTE, "› " + ours) for line in screen("codex-0.144.6-words-in-box")]
        self.assertIs(tmux.words_in_box(typed, ours), InBox.STILL_THERE)
        # Its real question is still one, also when the typed words quote its answer line: Enter there would
        # answer "yes, trust"
        self.assertIs(tmux.words_in_box(screen("codex-0.144.6-trust"), ours), InBox.QUESTION_UP)
        quoting = "[phone · text] when it asks, pick 1. Yes, continue and carry on"
        self.assertIs(tmux.words_in_box(screen("codex-0.144.6-trust"), quoting), InBox.QUESTION_UP)
        claude = "[phone · text] it will ask; choose 1. Yes there"
        self.assertIs(tmux.words_in_box(screen("claude-2.1.332-permission-question"), claude), InBox.QUESTION_UP)

    def test_question_words_in_the_typed_words_are_not_the_agents_question(self):
        for ours in ("[phone · text] run a quick safety check on the parser, please",
                     "[phone · text] 1. first fix the test 2. then tell me",
                     "[phone · text] Do you trust the contents of this directory? is what it asked me"):
            # (Claude draws a no-break space after its prompt mark)
            for name, mark in (("claude-2.1.332-words-in-box", "❯\u00a0"), ("grok-2.0.6-words-in-box", "❯ "),
                               ("cursor-cli-2026.12.04-words-in-box", "→ ")):
                held = PHONE if name.startswith("claude") else NOTE
                shown = [line.replace(mark + held, mark + ours) for line in screen(name)]
                with self.subTest(screen=name, words=ours[:30]):
                    self.assertNotEqual(shown, screen(name))
                    self.assertIs(tmux.words_in_box(shown, ours), InBox.STILL_THERE)

    def test_a_disarmed_slash_reads_the_same_with_or_without_its_zero_width_space(self):
        typed = "/\u200bmodel is what I typed by mistake"
        for shown_as in (typed, typed.replace("\u200b", "")):
            box = screen("cursor-cli-2026.12.04-words-in-box")
            shown = [line.replace("→ " + NOTE, "→ " + shown_as) for line in box]
            self.assertNotEqual(shown, box)
            self.assertIs(tmux.words_in_box(shown, typed), InBox.STILL_THERE)


class EnterAgain(unittest.TestCase):
    """A deploy's multi-line ask sat in Claude's prompt box unsent (2026-11-21): Enter is pressed until it leaves."""

    STUCK = screen("claude-2.1.332-words-in-box")
    GONE = screen("claude-2.1.332-working")
    ASKED = screen("claude-2.1.332-permission-question")

    def press(self, *screens: list[str], may_press=lambda: True, words: str = PHONE) -> tuple[InBox, list[tuple]]:
        """press_enter_while_in_box on a pane whose screen reads as each of `screens` in turn (the last one from
        then on): where the words ended up, and the keys sent. Only this thread's calls count: an earlier test's
        "steer" thread (tmux.steer_after) may still be pressing, and the patches reach it too."""
        here = threading.current_thread()
        shown = iter("\n".join(lines) for lines in screens)
        last = "\n".join(screens[-1])
        keys: list[tuple] = []

        def mine() -> bool:
            return threading.current_thread() is here
        with mock.patch.object(tmux, "out", side_effect=lambda *a: next(shown, last) if mine() else ""), \
                mock.patch.object(tmux, "tmux", side_effect=lambda *a: keys.append(a) if mine() else None), \
                mock.patch.object(tmux.time, "sleep"):
            return tmux.press_enter_while_in_box(PANE, words, may_press), keys

    def test_words_that_left_are_seen_at_the_first_look_and_nothing_is_pressed(self):
        self.assertEqual(self.press(self.GONE), (InBox.LEFT, []))

    def test_enter_is_not_pressed_before_the_box_had_a_second_to_take_the_first(self):
        self.assertEqual(self.press(self.STUCK, self.STUCK, self.GONE), (InBox.LEFT, []))

    def test_enter_is_pressed_again_while_the_words_are_still_in_the_box(self):
        where, keys = self.press(self.STUCK, self.STUCK, self.STUCK, self.STUCK, self.GONE)
        self.assertEqual((where, keys), (InBox.LEFT, [ENTER, ENTER]))

    def test_a_box_that_never_lets_go_is_said_after_three_presses(self):
        self.assertEqual(self.press(self.STUCK), (InBox.STILL_THERE, [ENTER] * 3))

    def test_a_question_that_came_up_gets_no_enter(self):
        where, keys = self.press(self.STUCK, self.STUCK, self.STUCK, self.ASKED)
        self.assertEqual((where, keys), (InBox.QUESTION_UP, [ENTER]))  # the one press was before it came up
        self.assertEqual(self.press(self.ASKED), (InBox.QUESTION_UP, []))

    def test_no_enter_when_the_agents_own_record_says_it_is_asking(self):
        # Said as a question, which is what the record knows: not as an Enter that wasn't taken
        self.assertEqual(self.press(self.STUCK, may_press=lambda: False), (InBox.QUESTION_UP, []))

    def test_words_an_agent_queued_behind_its_work_get_no_second_enter(self):
        # A second Enter there would cut in on the Cursor CLI and Grok Build, and "let it wait" would interrupt
        for name in ("claude-2.1.332", "codex-0.144.6", "cursor-cli-2026.12.04", "grok-2.0.6"):
            with self.subTest(agent=name):
                self.assertEqual(self.press(screen(f"{name}-sent-while-working"), words=QUEUED), (InBox.LEFT, []))

    def test_a_pane_with_no_box_is_neither_pressed_nor_called_sent(self):
        self.assertEqual(self.press(["$ "]), (InBox.NO_BOX, []))


def _hold(address: str, held, let_go) -> None:
    with tmux.locked_pane(address):
        held.set()
        let_go.wait(10)


class OneTypistPerPane(unittest.TestCase):
    def test_a_second_process_waits_for_the_first_to_see_its_words_out(self):
        held, let_go = multiprocessing.Event(), multiprocessing.Event()
        first = multiprocessing.Process(target=_hold, args=("%7", held, let_go))
        first.start()
        self.addCleanup(first.join, 10)
        self.addCleanup(let_go.set)
        self.assertTrue(held.wait(10))
        got: list[float] = []
        def wait_my_turn() -> None:
            with tmux.locked_pane("%7"):
                got.append(time.monotonic())
        second = threading.Thread(target=wait_my_turn)
        second.start()
        second.join(0.3)
        self.assertEqual(got, [])  # still waiting
        with tmux.locked_pane("%8"):  # another pane is nobody's business
            pass
        let_go.set()
        second.join(10)
        self.assertEqual(len(got), 1)


    def test_a_pane_that_stays_busy_is_said_not_waited_for_forever(self):
        held, let_go = multiprocessing.Event(), multiprocessing.Event()
        first = multiprocessing.Process(target=_hold, args=("%9", held, let_go))
        first.start()
        self.addCleanup(first.join, 10)
        self.addCleanup(let_go.set)
        self.assertTrue(held.wait(10))
        with mock.patch.object(tmux, "PANE_WAIT", 0.2), self.assertRaises(TimeoutError):
            with tmux.locked_pane("%9"):
                self.fail("two typists in one pane")


class CopyMode(unittest.TestCase):
    def test_a_pane_scrolled_back_is_brought_out_of_it_before_the_paste(self):
        ran: list[tuple] = []

        def run(*args, **_):
            ran.append(args)
            return mock.Mock(returncode=0, stdout="")
        with mock.patch.object(tmux, "out", side_effect=lambda *a: "1" if "#{pane_in_mode}" in a else ""), \
                mock.patch.object(tmux, "tmux", side_effect=run), mock.patch.object(tmux.time, "sleep"):
            self.assertTrue(tmux.WithTmux(mock.Mock()).type_line(PANE, "hello"))
        self.assertEqual(ran[0], ("send-keys", "-t", "%7", "-X", "cancel"))
        self.assertEqual([call[0] for call in ran[1:]], ["load-buffer", "paste-buffer", "send-keys"])


if __name__ == "__main__":
    unittest.main()
