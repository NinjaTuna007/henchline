"""handsfree/core/choices.py and routing's voice path: Claude's multiple-choice questions (its AskUserQuestion
tool), answered from the phone's card and by voice with the keys a person would press (measured on 2.1.332)."""

import unittest
from unittest import mock

from tests import sandbox  # first: a throwaway HOME
import choices
import routing
from voice.desktop import Tab
from voice.state import CLAUDE_CHOICES, write_json

assert sandbox.HOME  # imported for its effect

TMUX, CURSOR, KONSOLE = Tab("tmux", "%1"), Tab("cursor-term", "1234/1"), Tab("org.kde.konsole-1", "/Sessions/1")


def question(header, labels, several=False):
    return {"question": f"Pick {header.lower()}", "header": header, "multiSelect": several,
            "options": [{"label": label, "description": f"Select {label}"} for label in labels]}


COLOR = question("Color", ["Red", "Green", "Blue"])
FRUIT = question("Fruit", ["Apple", "Pear", "Plum"], several=True)
SIZE = question("Size", ["Small", "Large"])


class Keys:
    """A terminal that keeps what it was asked to press."""

    def __init__(self, works=True):
        self.sent, self.works = [], works

    def press_keys(self, tab, keys):
        self.sent.append(("keys", keys))
        return self.works

    def type_line(self, tab, text, again=False, taken=None, enter=True):
        self.sent.append(("words", text, enter))
        return self.works

    def interrupt(self, tab):
        self.sent.append(("escape",))
        return self.works


def pressed(questions, picks, tab=TMUX):
    keys = Keys()
    for press in choices._press_choices(questions, picks, keys, tab):
        press()
    return keys.sent


class TheKeys(unittest.TestCase):
    def test_one_pick_one_question_is_its_digit_alone(self):
        self.assertEqual(pressed([COLOR], [[2]]), [("keys", "2")])  # the digit submits at once: no review

    def test_typed_words_open_its_box_first(self):
        self.assertEqual(pressed([COLOR], [["  teal,\nplease "]]), [("keys", "4"), ("words", "teal, please", True)])

    def test_several_picks_tick_then_tab_then_submit(self):
        self.assertEqual(pressed([FRUIT], [[1, 3]]), [("keys", "13"), ("keys", "\t"), ("keys", "1")])

    def test_words_for_several_picks_are_pasted_then_tab_and_enter(self):
        self.assertEqual(pressed([FRUIT], [[1, "kiwi"]]),
                         [("keys", "1"), ("words", "kiwi", False), ("keys", "\t\r"), ("keys", "1")])

    def test_several_questions_in_turn_then_the_review(self):
        self.assertEqual(pressed([COLOR, FRUIT, SIZE], [[2], [1, 3], ["medium, please"]]),
                         [("keys", "2"), ("keys", "13"), ("keys", "\t"), ("keys", "3"),
                          ("words", "medium, please", True), ("keys", "1")])

    def test_chat_about_this_ends_them_at_the_first(self):
        self.assertEqual(pressed([COLOR, SIZE], [[5]]), [("keys", "5")])
        self.assertEqual(pressed([COLOR, SIZE], [[5], []]), [("keys", "5")])
        self.assertEqual(pressed([COLOR], [[5]], tab=CURSOR), [("escape",)])  # no digit there
        self.assertEqual(pressed([FRUIT], [[5]]), [("keys", "5")])  # no tick there: Chat about this too

    def test_bad_picks_press_nothing(self):
        for picks in ([[2]], [[2], [1], []], [[4], [1], [1]], [[True], [1], [1]], [[1, 2], [1], [1]],
                      [[2], [], [1]], [[2], [1, 1], [1]], [[2], ["a", "b"], [1]], [[2], [1], [""]], "2", []):
            with self.subTest(picks=picks), self.assertRaises(ValueError):
                choices._press_choices([COLOR, FRUIT, SIZE], picks, Keys(), TMUX)


class InACursorTerminal(unittest.TestCase):
    """Its bridge sends Enter, Escape and pasted words only: a paste goes into the question's own box."""

    def test_a_first_choice_is_enter_another_its_label_typed(self):
        self.assertEqual(pressed([COLOR], [[1]], tab=CURSOR), [("keys", "1")])  # Enter there, on the highlight
        self.assertEqual(pressed([COLOR], [[3]], tab=CURSOR), [("words", "Blue", True)])
        self.assertEqual(pressed([COLOR], [["teal"]], tab=CURSOR), [("words", "teal", True)])
        self.assertEqual(pressed([COLOR, SIZE], [[2], [1]], tab=CURSOR),
                         [("words", "Green", True), ("keys", "1"), ("keys", "1")])

    def test_several_picks_are_for_the_laptop(self):
        with self.assertRaisesRegex(ValueError, "Answer it on the laptop"):
            choices._press_choices([COLOR, FRUIT], [[1], [1]], Keys(), CURSOR)

    def test_its_keys_are_enter_only(self):
        from voice.desktop import cursor_term
        with mock.patch.object(cursor_term, "front_of") as front:
            self.assertFalse(cursor_term.press_keys(CURSOR, "13"))
            self.assertFalse(cursor_term.press_keys(CURSOR, "\t"))
        front.assert_not_called()  # refused before the terminal is even looked at


class InAKonsoleTab(unittest.TestCase):
    def test_words_for_several_picks_are_pasted_as_in_tmux(self):
        self.assertEqual(pressed([FRUIT], [[2]], tab=KONSOLE), [("keys", "2"), ("keys", "\t"), ("keys", "1")])
        self.assertEqual(pressed([FRUIT], [[2, "kiwi"]], tab=KONSOLE),
                         [("keys", "2"), ("words", "kiwi", False), ("keys", "\t\r"), ("keys", "1")])


class TmuxKeys(unittest.TestCase):
    def test_tab_and_enter_by_name_digits_as_typed(self):
        from voice.desktop import tmux
        sent = []
        with mock.patch.object(tmux, "tmux", side_effect=lambda *a: sent.append(a) or mock.Mock(returncode=0)), \
                mock.patch.object(tmux.time, "sleep"):
            self.assertTrue(tmux.WithTmux(mock.Mock()).press_keys(TMUX, "13\t\r"))
        self.assertEqual(sent, [("send-keys", "-t", "%1", "-l", "1"), ("send-keys", "-t", "%1", "-l", "3"),
                                ("send-keys", "-t", "%1", "Tab"), ("send-keys", "-t", "%1", "Enter")])


class KeptByTheHook(unittest.TestCase):
    """call/hooks/choices.sh keeps the questions some 30 ms before Claude's record says "input needed"."""

    def choices(self, waiting="input needed", kept=None, at=9_000):
        speaker = routing.Speaker("claude-q", "claude", "henchline", TMUX, pid=4242, born=7)
        (CLAUDE_CHOICES / "abc.json").unlink(missing_ok=True)
        if kept is not None:
            write_json(CLAUDE_CHOICES / "abc.json", {"questions": kept, "at": at})
        with mock.patch.object(routing, "started", return_value=7), \
                mock.patch("voice.resume.claude_session", return_value={"status": "waiting", "waitingFor": waiting,
                                                                        "sessionId": "abc", "statusUpdatedAt": 9_030}):
            return choices.claude_choices(speaker, TMUX)

    def test_its_questions_as_the_card_shows_them(self):
        given = [{**COLOR, "options": [{"label": " Red ", "description": "warm", "preview": "x"}], "extra": 1}]
        self.assertEqual(self.choices(kept=given),
                         [{"question": "Pick color", "header": "Color", "multiSelect": False,
                           "options": [{"label": "Red", "description": "warm"}]}])

    def test_none_for_another_dialog_a_stale_file_or_shape(self):
        self.assertEqual(self.choices(waiting="permission prompt", kept=[COLOR]), [])
        self.assertEqual(self.choices(kept=None), [])
        self.assertEqual(self.choices(kept=[COLOR], at=9_030 - 10_001), [])  # an earlier question's
        self.assertEqual(self.choices(kept=[COLOR], at=9_031), [])  # written after this one came up
        self.assertEqual(self.choices(kept=[{"question": "q", "options": [{"label": ""}]}]), [])
        self.assertEqual(self.choices(kept=[question("Many", list("abcdefgh"))]), [])  # beyond one key


class Answering(unittest.TestCase):
    """Keys only for the question the phone showed, still up in Claude's own record; then it must leave it."""

    ASKING = {"status": "waiting", "waitingFor": "input needed", "statusUpdatedAt": 9, "sessionId": "abc"}

    def answer(self, record, picks, asked=9, works=True, after=({"status": "busy"},), now=9):
        speaker = routing.Speaker("claude-q", "claude", "henchline", TMUX, pid=4242, born=7)
        keys = Keys(works)
        keys.agent_pid = lambda tab: 4242
        records = iter([record, *after])
        with mock.patch.object(routing, "started", return_value=7), \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=keys)), \
                mock.patch.object(choices, "_choices_asked", return_value=(now, [COLOR, FRUIT])), \
                mock.patch("voice.resume.claude_session", side_effect=lambda pid: next(records, record)), \
                mock.patch.object(choices.time, "sleep"):
            return choices.answer_choices(speaker, picks, asked), keys.sent

    def test_pressed_in_order(self):
        why, sent = self.answer(self.ASKING, [[2], [1, 3]])
        self.assertEqual(why, "")
        self.assertEqual(sent, [("keys", "2"), ("keys", "13"), ("keys", "\t"), ("keys", "1")])

    def test_nothing_pressed_for_another_question_or_an_answered_one(self):
        for record, asked, words in ((self.ASKING, 8, "something else"),
                                     ({"status": "idle"}, 9, "isn't asking"),
                                     ({**self.ASKING, "waitingFor": "permission prompt"}, 9, "isn't asking")):
            why, sent = self.answer(record, [[2], [1]], asked=asked)
            self.assertIn(words, why)
            self.assertEqual(sent, [])

    def test_questions_changed_after_the_record_was_read_press_nothing(self):
        why, sent = self.answer(self.ASKING, [[2], [1]], now=10)
        self.assertIn("something else", why)
        self.assertEqual(sent, [])

    def test_bad_picks_say_why(self):
        why, sent = self.answer(self.ASKING, [[2]])
        self.assertIn("one pick list for each", why)
        self.assertEqual(sent, [])

    def test_a_failed_press_stops_there_and_says_so(self):
        why, sent = self.answer(self.ASKING, [[2], [1]], works=False)
        self.assertEqual(why, "I couldn't press the keys in that terminal.")
        self.assertEqual(sent, [("keys", "2")])

    def test_still_asking_afterwards_is_said(self):
        why, _ = self.answer(self.ASKING, [[2], [1]], after=())
        self.assertIn("still shows the question", why)


class SpokenPicks(unittest.TestCase):
    def test_clear_picks(self):
        for words, picks in (("Green", [[2]]), ("green, please.", [[2]]), ("the first one", [[1]]),
                             ("option 3", [[3]]), ("number two", [[2]]), ("the last one", [[3]]),
                             ("I'll take *blue* [tone: loud]", [[3]]), ("Okay, the second one please", [[2]])):
            with self.subTest(words=words):
                self.assertEqual(routing._spoken_picks(words, [COLOR]), picks)

    def test_several(self):
        self.assertEqual(routing._spoken_picks("apple and plum", [FRUIT]), [[1, 3]])
        self.assertEqual(routing._spoken_picks("one and three", [FRUIT]), [[1, 3]])

    def test_anything_else_is_for_claude(self):
        for words in ("not green", "green or blue", "what are you asking", "the second one is wrong", "option 4",
                      "", "yes"):
            with self.subTest(words=words):
                self.assertIsNone(routing._spoken_picks(words, [COLOR]))
        self.assertIsNone(routing._spoken_picks("green", [COLOR, SIZE]))  # several questions: the card


class ByVoice(unittest.TestCase):
    """deliver_words to a Claude showing its choices: a clear pick answers them, other words are never held."""

    def setUp(self):
        routing._read_out.clear()

    def deliver(self, words, heard=routing.Heard.WOKE, answered="", record_after=None):
        speaker = routing.Speaker("claude-q", "claude", "henchline", TMUX, pid=4242, born=7)
        terms = mock.Mock()
        terms.agent_running.return_value = True
        terms.agent_pid.return_value = 4242
        terms.type_line.return_value = True
        asking = {"status": "waiting", "waitingFor": "input needed", "statusUpdatedAt": 9, "sessionId": "abc"}
        records = iter([asking] * 2 + ([record_after] if record_after else []))
        with mock.patch.object(routing, "place", return_value=""), \
                mock.patch.object(routing, "in_call", return_value=False), \
                mock.patch.object(routing, "started", return_value=7), \
                mock.patch.object(routing, "say") as said, \
                mock.patch.object(routing, "held") as held, \
                mock.patch.object(routing, "desktop", return_value=mock.Mock(terminals=terms)), \
                mock.patch("voice.resume.claude_session", side_effect=lambda pid: next(records, {"status": "idle"})), \
                mock.patch.object(choices, "claude_choices", return_value=[COLOR]), \
                mock.patch.object(choices, "answer_choices", return_value=answered) as answer:
            got = routing.deliver_words(words, heard, to=speaker)
        held.assert_not_called()
        return got, answer, said, terms

    def test_a_clear_pick_answers_it(self):
        got, answer, said, terms = self.deliver("the second one")
        self.assertTrue(got)
        answer.assert_called_once_with(mock.ANY, [[2]], 9)
        self.assertEqual(got.why, "Answered Claude: Green.")
        said.assert_called_once_with("Answered Claude: Green.")
        terms.type_line.assert_not_called()

    def test_other_spoken_words_hear_the_question_first_then_go_in_as_a_chat(self):
        got, answer, said, terms = self.deliver("hang on what is this")
        self.assertIs(got.refusal, routing.Refusal.AGENT_ASKING)
        self.assertIn("Claude asks: Pick color. The choices are 1, Red; 2, Green; or 3, Blue. Say which", got.why)
        answer.assert_not_called()
        terms.type_line.assert_not_called()
        got, answer, said, terms = self.deliver("let's talk about it")  # the question now said: Chat about this
        self.assertTrue(got)
        answer.assert_called_once_with(mock.ANY, [[5]], 9)
        terms.type_line.assert_called_once()
        self.assertIn("let's talk about it", terms.type_line.call_args.args[1])

    def test_a_typed_text_goes_in_as_a_chat_at_once(self):
        got, answer, said, terms = self.deliver("let's talk about it", heard=routing.Heard.TEXTED)
        self.assertTrue(got)
        answer.assert_called_once_with(mock.ANY, [[5]], 9)
        terms.type_line.assert_called_once()

    def test_a_refused_answer_is_said(self):
        got, answer, said, terms = self.deliver("Green", answered="Claude asks something else now: look again.")
        self.assertIs(got.refusal, routing.Refusal.AGENT_ASKING)
        self.assertIn("something else", got.why)


if __name__ == "__main__":
    unittest.main()
