"""Words into a Cursor chat through the bridge's paste and the accessibility bus, on a page built here: the box
is the one holding focus after the bridge focused the chat, nothing is sent unless it reads back the words, and a
refused message is taken out of the box again."""

import threading
import unittest
from unittest import mock

from tests import sandbox  # noqa: F401
from voice.delivery import Delivery
from voice.desktop import cursor_a11y, cursor_bridge, cursor_titled, cursor_workspace

CHAT = "12345678-1234-1234-1234-123456789abc"
CURSOR = 4242  # the process the bus knows Cursor by
FOCUSED = "focused"


class Node:
    """One thing on the accessibility bus, as far as cursor_a11y asks."""

    def __init__(self, role: str, name: str = "", children=(), css: str = "", text: str | None = None) -> None:
        self.role, self.name, self.css, self.text = role, name, css, text
        self.children, self.parent, self.focused, self.pressed = list(children), None, False, 0
        self.caret, self.selected, self.on_press = None, False, lambda: None
        self.attributes: dict[str, str] = {}
        self.actions = True  # False: this node can't be pressed
        self.answers_queries = False  # True: this page answers a query for its nodes in one call
        self.pid = CURSOR  # (of an application) the process it is
        self.caret_moves = True  # False: the caret stays where the user left it
        self.action_names = ["activate"] if role == "entry" else ["click"]
        for child in self.children:
            child.parent = self

    def get_role_name(self): return self.role
    def get_name(self): return self.name
    def get_child_count(self): return len(self.children)
    def get_child_at_index(self, i): return self.children[i]
    def get_parent(self): return self.parent
    def get_attributes(self): return {"class": self.css, **self.attributes}
    def get_text_iface(self): return self if self.text is not None else None
    def get_collection_iface(self): return self if self.answers_queries else None
    def get_action_iface(self): return self if self.actions else None
    def get_state_set(self): return self
    def contains(self, state): return state == FOCUSED and self.focused
    def clear_cache(self): pass
    def get_process_id(self): return self.pid
    def get_n_actions(self): return len(self.action_names)
    def get_action_name(self, i): return self.action_names[i]

    def do_action(self, _):
        self.pressed += 1
        self.on_press()
        return True


class Text:
    """Atspi.Text's functions over a Node."""

    @staticmethod
    def get_text(node, _start, _end): return node.text
    @staticmethod
    def get_character_count(node): return len(node.text)
    @staticmethod
    def get_caret_offset(node): return -1 if node.caret is None else node.caret

    @staticmethod
    def set_caret_offset(node, at):
        if node.caret_moves:
            node.caret = at
        return True

    @staticmethod
    def add_selection(node, _start, _end):
        node.selected = True
        return True


class Query:
    """Atspi's one-call query, answered by the page itself: here a rule is (focused, roles)."""

    asked = 0

    class StateSet:
        @staticmethod
        def new(states): return bool(states)

    class MatchRule:
        @staticmethod
        def new(states, _all, _attributes, _any, roles, *_rest): return states, roles

    @classmethod
    def get_matches(cls, page, rule, *_rest):
        cls.asked += 1
        focused, roles = rule

        def below(node):
            mine = [node] if (not roles or node.role in roles) and (not focused or node.focused) else []
            return mine + [found for child in node.children for found in below(child)]
        return below(page)


class Bus:
    Text = Text
    StateSet, MatchRule, Collection = Query.StateSet, Query.MatchRule, Query
    CollectionMatchType = mock.Mock()
    CollectionSortOrder = mock.Mock()

    class Role:
        ENTRY = "entry"

    class StateType:
        FOCUSED = FOCUSED

    def __init__(self, *frames: Node) -> None:
        self.desktop = Node("desktop frame", children=[Node("application", "cursor", frames)])

    def get_desktop(self, _): return self.desktop


def line(words: str) -> Node:
    return Node("paragraph", text=words)


class Chat:
    """A chat's part of the page: its box (one paragraph per line) and the buttons beside it."""

    def __init__(self, draft: str = "", working: bool = False) -> None:
        self.box = Node("entry", "Prompt", css="aislash-editor-input", text="")
        self.say(draft)
        self.buttons = Node("section", children=[Node("push button", "Add files")])
        self.part = Node("section", css="ai-input-full-input-box full-input-box",
                         children=[Node("section", children=[self.box]), self.buttons])
        self.show("Stop" if working else "Send")

    def say(self, words: str) -> None:
        self.box.children = [line(part) for part in words.split("\n")] if words else [line("\n")]
        for child in self.box.children:
            child.parent = self.box
        self.box.text = cursor_a11y.EMBEDDED * len(self.box.children)

    def words(self) -> str:
        return "\n".join(c.text for c in self.box.children).strip()

    def show(self, name: str) -> Node:
        button = Node("push button", name)
        button.parent = self.buttons
        self.buttons.children = [self.buttons.children[0], button]
        return button


def window(title: str, *chats: Chat) -> Node:
    panes = Node("section", children=[c.part for c in chats])
    return Node("frame", title, [Node("panel", children=[Node("document web", title, [panes])])])


class Bridge:
    """Henchline's bridge in the window, for one chat: {"focus"} focuses its box, {"paste"} writes at its caret (or
    over a selection). `pastes`: whether a paste arrives."""

    def __init__(self, chat: Chat, pastes: int = 99, suggests: str = "", others: tuple[Chat, ...] = (),
                 late: float = 0.0) -> None:
        self.chat, self.pastes, self.suggests, self.asked = chat, pastes, suggests, []
        self.others, self.late = others, late  # the window's other chats; seconds focus takes to show on the bus
        self.elsewhere: list[Node] = []  # what else in the window may hold focus (an editor, a list)
        self.interrupting = False  # Cursor's Send stops a working turn, for the moment of a "send now"
        self.on_paste = lambda: None

    def focus(self) -> None:
        for box in (*(other.box for other in self.others), *self.elsewhere):
            box.focused = False
        self.chat.box.focused = True

    def __call__(self, _chat: str, request: dict) -> Delivery:
        self.asked.append(request)
        box = self.chat.box
        if "interrupting" in request:
            self.interrupting = request["interrupting"]
        elif "focus" in request:
            threading.Timer(self.late, self.focus).start() if self.late else self.focus()
        elif "paste" in request and self.pastes > 0:
            self.pastes -= 1
            words = request["text"] if box.selected else self.chat.words() + request["text"]
            self.chat.say(words + self.suggests)  # a suggestion of Cursor's shows behind the caret
            box.children[-1].caret = len(box.children[-1].text) - len(self.suggests)
            box.selected = False
            self.on_paste()
        return Delivery.done()


def quicken(test: unittest.TestCase) -> None:
    """Every wait short, and the bridge in the window new enough."""
    waits = {name: 0.2 for name in ("FOCUS_WAIT", "PASTE_WAIT", "SUBMIT_WAIT", "NAME_WAIT")}
    for patch in (*(mock.patch.object(cursor_a11y, name, wait) for name, wait in waits.items()),
                  mock.patch.object(cursor_a11y, "FOCUS_SETTLE", 0.15),
                  mock.patch.object(cursor_a11y, "log"),
                  mock.patch.object(cursor_a11y, "_cursors", return_value={CURSOR}),
                  mock.patch.object(cursor_bridge, "window_runs", return_value=True)):
        patch.start()
        test.addCleanup(patch.stop)


class Sending(unittest.TestCase):
    def setUp(self) -> None:
        quicken(self)

    def send(self, chat: Chat, bridge: Bridge, words: str = "hello there", urgent: bool = False,
             others: tuple[Chat, ...] = ()) -> str:
        bus = Bus(window("main.py - ws - Grok Build", chat, *others), window("other - Cursor"))
        with mock.patch.object(cursor_a11y, "_atspi", return_value=bus), \
                mock.patch.object(cursor_bridge, "ask_window", bridge):
            return cursor_a11y.send("ws", CHAT, words, urgent)

    def test_the_words_are_pasted_read_back_and_sent(self):
        chat = Chat()
        send = chat.buttons.children[1]
        send.on_press = lambda: chat.say("")
        self.assertEqual(self.send(chat, Bridge(chat)), "")
        self.assertEqual(send.pressed, 1)

    def test_a_draft_stays_in_front_a_space_apart(self):
        chat = Chat("my draft")
        sent = []
        chat.buttons.children[1].on_press = lambda: (sent.append(chat.words()), chat.say(""))
        self.assertEqual(self.send(chat, Bridge(chat)), "")
        self.assertEqual(sent, ["my draft hello there"])

    def test_a_suggestion_cursor_shows_behind_the_caret_is_not_the_words(self):
        chat = Chat("my draft")
        chat.buttons.children[1].on_press = lambda: chat.say("")
        self.assertEqual(self.send(chat, Bridge(chat, suggests="-goal")), "")

    def test_the_caret_goes_behind_the_draft_before_the_paste(self):
        chat = Chat("line one\nline two")
        last = chat.box.children[-1]
        self.send(chat, Bridge(chat, pastes=0))
        self.assertEqual(last.caret, len("line two"))

    def test_words_that_dont_land_are_not_sent(self):
        chat = Chat("my draft")
        bridge = Bridge(chat, pastes=0)
        self.assertIn("didn't land", self.send(chat, bridge))
        self.assertEqual(chat.buttons.children[1].pressed, 0)

    def test_a_send_cursor_ignores_puts_the_draft_back(self):
        chat = Chat("my draft")
        self.assertIn("didn't take the Send", self.send(chat, Bridge(chat)))
        self.assertEqual(chat.words(), "my draft")

    def test_an_empty_box_is_left_with_a_lone_space(self):
        chat = Chat()
        self.assertIn("didn't take the Send", self.send(chat, Bridge(chat)))
        self.assertEqual([c.text for c in chat.box.children], [" "])  # an empty paste would do nothing

    def test_no_send_button_nothing_sent(self):
        chat = Chat()
        chat.buttons.children[1].name = "Voice Input"
        self.assertIn("no Send button", self.send(chat, Bridge(chat)))
        self.assertEqual(chat.words(), "")

    def test_two_boxes_holding_focus_is_nobodys(self):
        chat, other = Chat(), Chat()
        other.box.focused = True
        bridge = Bridge(chat)
        self.assertIn("didn't take focus", self.send(chat, bridge, others=(other,)))
        self.assertEqual([list(r) for r in bridge.asked], [["focus"]])  # nothing pasted anywhere

    def working_chat(self) -> tuple[Chat, Bridge, list[str]]:
        """A chat in the middle of a turn, whose Send (there once words are in its box) does what Cursor is set
        to: with the bridge's "interrupting" on it stops the turn and sends, else the words wait behind it."""
        chat = Chat("", working=True)
        bridge = Bridge(chat)
        done: list[str] = []

        def typed() -> None:
            send = Node("push button", "Send")
            send.parent, chat.buttons.children = chat.buttons, [*chat.buttons.children, send]
            send.on_press = lambda: (done.append("interrupted" if bridge.interrupting else "queued"), chat.say(""))
        bridge.on_paste = typed
        return chat, bridge, done

    def test_send_now_has_the_send_itself_stop_a_working_chat(self):
        chat, bridge, done = self.working_chat()
        self.assertEqual(self.send(chat, bridge, urgent=True), "")
        self.assertEqual(done, ["interrupted"])
        self.assertEqual(chat.buttons.children[1].pressed, 0)  # its Stop button is not what stops it
        self.assertEqual([r["interrupting"] for r in bridge.asked if "interrupting" in r], [True, False])
        self.assertFalse(bridge.interrupting)

    def test_a_plain_send_to_a_working_chat_waits_its_turn(self):
        chat, bridge, done = self.working_chat()
        self.assertEqual(self.send(chat, bridge), "")
        self.assertEqual(done, ["queued"])
        self.assertFalse(any("interrupting" in r for r in bridge.asked))

    def test_send_now_to_an_idle_chat_is_a_plain_send(self):
        chat = Chat()
        chat.buttons.children[1].on_press = lambda: chat.say("")
        bridge = Bridge(chat)
        self.assertEqual(self.send(chat, bridge, urgent=True), "")
        self.assertFalse(any("interrupting" in r for r in bridge.asked))

    def test_cursor_is_never_left_interrupting(self):
        chat, bridge, done = self.working_chat()
        with mock.patch.object(cursor_a11y, "_press", side_effect=RuntimeError("gone")):
            self.send(chat, bridge, urgent=True)
        self.assertFalse(bridge.interrupting)
        chat, bridge, done = self.working_chat()
        with mock.patch.object(cursor_a11y, "_press", return_value=False):
            self.assertIn("no Send button", self.send(chat, bridge, urgent=True))
        self.assertFalse(bridge.interrupting)

    def test_a_bridge_that_cant_interrupt_gets_nothing_sent(self):
        from voice.delivery import Refusal
        chat, bridge, done = self.working_chat()

        def ask(_chat: str, request: dict) -> Delivery:
            if request.get("interrupting"):
                return Delivery.refused(Refusal.BRIDGE_SAID, "settings can't be written")
            return bridge(_chat, request)
        got = self.send(chat, ask, urgent=True)
        self.assertIn("settings can't be written", got)
        self.assertEqual((done, chat.words()), ([], ""))  # not queued instead, and taken out of the box again

    def test_the_box_that_read_back_is_the_one_sent_even_if_focus_moves(self):
        chat, other = Chat(), Chat("another chat's draft")
        chat.buttons.children[1].on_press = lambda: chat.say("")
        find = cursor_a11y._button

        def moved(box, name):  # the user clicks into the other chat between the read-back and the press
            other.box.focused, chat.box.focused = True, False
            return find(box, name)
        with mock.patch.object(cursor_a11y, "_button", moved):
            self.assertEqual(self.send(chat, Bridge(chat, others=(other,)), others=(other,)), "")
        self.assertEqual((chat.buttons.children[1].pressed, other.buttons.children[1].pressed), (1, 0))
        self.assertEqual(other.words(), "another chat's draft")

    def test_another_chat_still_reading_focused_is_not_taken_for_this_one(self):
        # The user is in chat B, which works; the bridge focuses chat A, and the bus hears of it a moment later
        chat, other = Chat(), Chat("B's draft", working=True)
        other.box.focused = True
        sent = []
        chat.buttons.children[1].on_press = lambda: (sent.append(chat.words()), chat.say(""))
        bridge = Bridge(chat, others=(other,), late=0.01)
        self.assertEqual(self.send(chat, bridge, urgent=True, others=(other,)), "")
        self.assertEqual(sent, ["hello there"])  # not behind B's draft
        self.assertEqual(other.buttons.children[1].pressed, 0)  # B's Stop
        self.assertEqual(other.words(), "B's draft")

    def test_the_user_typing_right_after_the_send_is_not_a_refusal(self):
        chat = Chat("my draft")
        chat.buttons.children[1].on_press = lambda: chat.say("n")  # Cursor took it; the user's next letter
        self.assertEqual(self.send(chat, Bridge(chat)), "")
        self.assertEqual(chat.words(), "n")

    def test_an_empty_box_has_its_caret_at_its_start(self):
        chat = Chat()
        line = chat.box.children[-1]
        self.assertEqual(line.text, "\n")  # as the bus reads an empty line
        chat.buttons.children[1].on_press = lambda: chat.say("")
        self.send(chat, Bridge(chat, pastes=0))
        self.assertEqual(line.caret, 0)  # not asked to go behind the line break, where it can't

    def test_a_caret_that_stays_inside_the_draft_gets_nothing_pasted(self):
        chat = Chat("ab cd")
        chat.box.children[-1].caret, chat.box.children[-1].caret_moves = 2, False
        bridge = Bridge(chat)
        self.assertIn("caret", self.send(chat, bridge))
        self.assertEqual([list(r)[0] for r in bridge.asked], ["focus"])
        self.assertEqual(chat.words(), "ab cd")

    def test_a_box_that_cant_be_seen_after_the_press_is_neither_sent_nor_put_back(self):
        chat = Chat("my draft")
        bridge = Bridge(chat)

        def gone() -> None:  # Cursor took the words, and its window shows no chat box from then on
            chat.say("")
            chat.box.css = ""
        chat.buttons.children[1].on_press = gone
        got = self.send(chat, bridge)
        self.assertIn("couldn't see whether Cursor took the words", got)
        self.assertEqual([list(r)[0] for r in bridge.asked].count("paste"), 1)  # no put-back: the draft isn't resent
        self.assertEqual(chat.words(), "")

    def test_the_bridge_refusing_after_the_press_is_not_a_put_back(self):
        from voice.delivery import Refusal
        chat = Chat("my draft")
        bridge = Bridge(chat)
        pressed = []

        def took() -> None:
            pressed.append(True)
            chat.say("")
            chat.box.focused = False  # so the chat is focused again through the bridge, which now refuses

        def ask(_chat: str, request: dict) -> Delivery:
            return Delivery.refused(Refusal.NO_ANSWER) if pressed else bridge(_chat, request)
        chat.buttons.children[1].on_press = took
        got = self.send(chat, ask)
        self.assertIn("couldn't see whether Cursor took the words", got)
        self.assertEqual(chat.words(), "")  # the draft was sent with the words: not pasted in again

    def test_another_chats_box_is_no_proof_the_words_were_taken(self):
        chat, other = Chat("my draft"), Chat("B's draft")

        def clicked_away() -> None:  # the press does nothing, and the user clicks into chat B
            chat.box.focused, other.box.focused = False, True
        chat.buttons.children[1].on_press = clicked_away
        got = self.send(chat, Bridge(chat, others=(other,)), others=(other,))
        self.assertIn("didn't take the Send", got)
        self.assertEqual((chat.words(), other.words()), ("my draft", "B's draft"))

    def test_a_paste_whose_answer_was_lost_is_taken_out_again(self):
        from voice.delivery import Refusal
        chat = Chat("my draft")
        bridge = Bridge(chat)
        lost = []

        def ask(_chat: str, request: dict) -> Delivery:
            done = bridge(_chat, request)
            if "paste" in request and not lost:
                lost.append(True)
                return Delivery.refused(Refusal.NO_ANSWER)  # pasted, and the answer never came
            return done
        got = self.send(chat, ask)
        self.assertIn(Refusal.NO_ANSWER.value, got)
        self.assertNotIn("may still be", got)
        self.assertEqual(chat.words(), "my draft")

    def test_a_press_that_did_nothing_is_not_delivered_when_focus_leaves(self):
        chat = Chat("my draft")
        chat.buttons.children[1].on_press = lambda: setattr(chat.box, "focused", False)
        self.assertIn("didn't take the Send", self.send(chat, Bridge(chat)))
        self.assertEqual(chat.words(), "my draft")

    def test_a_control_that_cant_be_pressed_is_no_send_button(self):
        chat = Chat("my draft")
        chat.buttons.children[1].actions = False
        self.assertIn("no Send button", self.send(chat, Bridge(chat)))
        self.assertEqual(chat.words(), "my draft")

    def test_a_fault_after_the_paste_still_takes_the_words_out(self):
        chat = Chat("my draft")
        with mock.patch.object(cursor_a11y, "_button", side_effect=RuntimeError("gone")):
            got = self.send(chat, Bridge(chat))
        self.assertIn("failed before the words were sent", got)
        self.assertNotIn("may still be", got)
        self.assertEqual(chat.words(), "my draft")

    def test_a_box_that_cant_be_put_back_is_said(self):
        chat = Chat("my draft")
        got = self.send(chat, Bridge(chat, pastes=1))  # Cursor ignores the Send, and the put-back's paste is lost
        self.assertIn("didn't take the Send", got)
        self.assertIn("may still be in that chat's box", got)

    def test_a_draft_line_holding_a_chip_reads_back_whole(self):
        chat = Chat()
        chip = Node("link", "docs", text="@docs")
        para = Node("paragraph", text=f"see {cursor_a11y.EMBEDDED} now", children=[chip])
        para.parent, chat.box.children = chat.box, [para]
        sent = []
        chat.buttons.children[1].on_press = lambda: (sent.append(para.text), setattr(para, "text", ""))

        def bridge(_chat: str, request: dict) -> Delivery:
            if "focus" in request:
                chat.box.focused = True
            if "paste" in request:
                para.text += request["text"]
                para.caret = len(para.text)  # as the bus counts: the chip is one character
            return Delivery.done()
        self.assertEqual(self.send(chat, bridge), "")
        self.assertEqual(sent, [f"see {cursor_a11y.EMBEDDED} now hello there"])

    def test_an_older_bridge_is_named_and_asked_nothing(self):
        chat = Chat()
        bridge = Bridge(chat)
        with mock.patch.object(cursor_bridge, "window_runs", return_value=False):
            self.assertIn("older Henchline bridge", self.send(chat, bridge))
        self.assertEqual(bridge.asked, [])

    def test_the_bridges_own_refusal_is_the_reason(self):
        from voice.delivery import Refusal
        chat = Chat()
        refuse = mock.Mock(return_value=Delivery.refused(Refusal.TWO_WINDOWS))
        self.assertEqual(self.send(chat, refuse), Refusal.TWO_WINDOWS.value)

    def user_in(self, place: Node, takes_focus: bool = True) -> tuple[Chat, Bridge]:
        """A chat whose Send works, in a window where the user's focus is in `place` (shown beside the chat)."""
        chat = Chat()
        chat.buttons.children[1].on_press = lambda: chat.say("")
        place.focused = True

        def back() -> None:
            chat.box.focused, place.focused = not takes_focus, takes_focus
        place.on_press = back
        place.parent, chat.part.children = chat.part, [*chat.part.children, place]
        bridge = Bridge(chat)
        bridge.elsewhere = [place]
        return chat, bridge

    def test_focus_goes_back_to_the_editor_the_user_was_in(self):
        editor = Node("entry", "main.py", css="inputarea")
        chat, bridge = self.user_in(editor)
        self.assertEqual(self.send(chat, bridge), "")
        self.assertEqual((editor.pressed, editor.focused, chat.box.focused), (1, True, False))

    def test_focus_goes_back_after_a_refusal_too(self):
        editor = Node("entry", "main.py", css="inputarea")
        chat, bridge = self.user_in(editor)
        bridge.pastes = 0
        self.assertIn("didn't land", self.send(chat, bridge))
        self.assertTrue(editor.focused)

    def test_a_place_that_could_only_be_clicked_is_not_clicked(self):
        files = Node("tree", "Files Explorer")
        chat, bridge = self.user_in(files)
        self.assertEqual(self.send(chat, bridge), "")
        self.assertEqual(files.pressed, 0)

    def test_focus_already_in_that_chats_box_is_left_there(self):
        chat = Chat()
        chat.box.focused = True
        chat.box.on_press = lambda: self.fail("the box needs no activating")
        chat.buttons.children[1].on_press = lambda: chat.say("")
        self.assertEqual(self.send(chat, Bridge(chat)), "")

    def test_a_user_who_went_elsewhere_during_the_send_is_left_there(self):
        editor, terminal = Node("entry", "main.py", css="inputarea"), Node("entry", "bash", css="xterm-helper-textarea")
        chat, bridge = self.user_in(editor)
        terminal.parent, chat.part.children = chat.part, [*chat.part.children, terminal]

        def took() -> None:  # Cursor takes the words, and the user clicks into the terminal
            chat.say("")
            chat.box.focused, terminal.focused = False, True
        chat.buttons.children[1].on_press = took
        find = cursor_a11y._focus

        def not_again(where: str, chat_id: str):  # (the send itself would focus the chat again to read its box)
            return chat.box if terminal.focused else find(where, chat_id)
        with mock.patch.object(cursor_a11y, "_focus", not_again):
            self.assertEqual(self.send(chat, bridge), "")
        self.assertEqual((editor.pressed, terminal.focused), (0, True))

    def test_where_focus_was_failing_to_read_doesnt_stop_the_send(self):
        chat = Chat()
        chat.buttons.children[1].on_press = lambda: chat.say("")
        walk = cursor_a11y._under
        calls = []

        def first_walk_fails(node, wanted, deepest, depth=0):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("a node went away mid-walk")
            return walk(node, wanted, deepest, depth)
        with mock.patch.object(cursor_a11y, "_under", first_walk_fails):
            self.assertEqual(self.send(chat, Bridge(chat)), "")

    def test_a_press_that_errors_is_judged_by_the_box(self):
        chat = Chat("my draft")
        send = chat.buttons.children[1]

        def took_then_failed(_index: int) -> bool:
            chat.say("")  # Cursor took the words, and the bus's answer to the press was an error
            raise RuntimeError("timeout")
        send.do_action = took_then_failed
        self.assertEqual(self.send(chat, Bridge(chat)), "")
        self.assertEqual(chat.words(), "")  # the draft isn't pasted back to be sent again

    def test_a_page_that_answers_queries_is_asked_instead_of_walked(self):
        chat, other = Chat("my draft"), Chat("B's draft")
        sent = []
        chat.buttons.children[1].on_press = lambda: (sent.append(chat.words()), chat.say(""))
        bus = Bus(window("ws - Grok Build", other, chat))
        page = bus.desktop.children[0].children[0].children[0].children[0]
        page.answers_queries = True
        Query.asked = 0
        find = cursor_a11y._under
        walked = []

        def walk(node, wanted, deepest, depth=0):
            walked.append(deepest) if depth == 0 else None
            return find(node, wanted, deepest, depth)
        with mock.patch.object(cursor_a11y, "_atspi", return_value=bus), \
                mock.patch.object(cursor_a11y, "_under", walk), \
                mock.patch.object(cursor_bridge, "ask_window", Bridge(chat, others=(other,))):
            self.assertEqual(cursor_a11y.send("ws", CHAT, "hello there"), "")
        self.assertEqual(sent, ["my draft hello there"])
        self.assertGreater(Query.asked, 0)
        self.assertNotIn(cursor_a11y.DEEPEST, walked)  # the whole page was never walked

    def test_a_page_whose_one_call_answer_fails_is_walked_instead(self):
        chat = Chat()
        chat.buttons.children[1].on_press = lambda: chat.say("")
        bus = Bus(window("ws - Grok Build", chat))
        bus.desktop.children[0].children[0].children[0].children[0].answers_queries = True
        with mock.patch.object(cursor_a11y, "_atspi", return_value=bus), \
                mock.patch.object(Query, "get_matches", side_effect=RuntimeError("not implemented")), \
                mock.patch.object(cursor_bridge, "ask_window", Bridge(chat)):
            self.assertEqual(cursor_a11y.send("ws", CHAT, "hello there"), "")

    def test_not_a_chat_id(self):
        self.assertEqual(cursor_a11y.send("ws", "x'] ; alert(1)", "hi"), "not a chat id")


class Seeing(unittest.TestCase):
    def setUp(self) -> None:
        quicken(self)

    def on(self, bus: Bus | None):
        return mock.patch.object(cursor_a11y, "_atspi", return_value=bus)

    def test_a_window_is_found_by_either_title_exactly_once(self):
        with self.on(Bus(window("a.py - ws - Cursor"), window("b.py - other - Grok Build"))):
            self.assertTrue(cursor_a11y.available("ws"))
            self.assertTrue(cursor_a11y.available("other"))
            self.assertFalse(cursor_a11y.available("nope"))
        with self.on(Bus(window("a - ws - Cursor"), window("b - ws - Cursor"))):
            self.assertFalse(cursor_a11y.available("ws"))

    def test_a_page_cursor_doesnt_show_is_not_available(self):
        with self.on(Bus(Node("frame", "ws - Cursor"))):  # started without force-renderer-accessibility
            self.assertFalse(cursor_a11y.available("ws"))
            self.assertIsNone(cursor_a11y.generating("ws"))
        with self.on(None):  # the bindings aren't installed
            self.assertFalse(cursor_a11y.available("ws"))

    def test_generating_is_a_stop_button_beside_any_box(self):
        with self.on(Bus(window("ws - Cursor", Chat(), Chat(working=True)))):
            self.assertIs(cursor_a11y.generating("ws"), True)
        with self.on(Bus(window("ws - Cursor", Chat(), Chat()))):
            self.assertIs(cursor_a11y.generating("ws"), False)
        with self.on(Bus(window("ws - Cursor"))):  # no chat on screen
            self.assertIs(cursor_a11y.generating("ws"), False)

    def test_the_chat_the_bridge_focused_alone_answers_for_a_stop(self):
        idle, busy = Chat(), Chat(working=True)
        idle.buttons.children[1].name = "Voice Input"  # an empty idle box shows neither Send nor Stop
        with self.on(Bus(window("ws - Cursor", idle, busy))):
            for chat, other, working in ((idle, busy, False), (busy, idle, True)):
                with mock.patch.object(cursor_bridge, "ask_window", Bridge(chat, others=(other,), late=0.01)):
                    self.assertIs(cursor_a11y.focused_generating("ws", CHAT), working)
            nobody = mock.Mock(return_value=Delivery.done())  # the bridge said yes, no box took focus
            idle.box.focused = busy.box.focused = False
            with mock.patch.object(cursor_bridge, "ask_window", nobody):
                self.assertIsNone(cursor_a11y.focused_generating("ws", CHAT))

    def test_a_chat_whose_part_of_the_page_changed_is_unknown_not_idle(self):
        changed = Chat()
        changed.part.css = "some-new-name"
        with self.on(Bus(window("ws - Cursor", changed))):
            self.assertIsNone(cursor_a11y.generating("ws"))
        with self.on(Bus(window("ws - Cursor", changed, Chat(working=True)))):
            self.assertIs(cursor_a11y.generating("ws"), True)

    def test_a_program_that_isnt_cursor_is_asked_nothing(self):
        bus = Bus(window("ws - Cursor", Chat()))
        slow = Node("application", "the desktop's shell", [Node("frame", "ws - Cursor")])
        slow.pid = 77
        slow.get_child_count = mock.Mock(side_effect=AssertionError("asked for its windows"))
        leaving = Node("application", "leaving")
        leaving.get_process_id = mock.Mock(side_effect=RuntimeError("gone from the bus"))
        bus.desktop.children[:0] = [slow, leaving]
        with self.on(bus):
            self.assertTrue(cursor_a11y.available("ws"))


class Cursors(unittest.TestCase):
    def test_the_cursors_are_the_processes_of_its_program_above_each_bridge(self):
        from pathlib import Path
        notes = [(Path("a"), {"pid": 300}), (Path("b"), {"pid": "x"}), (Path("c"), {"pid": 900})]
        above = {300: 200, 200: 100, 100: 50, 50: 1}  # extension host, Cursor, the terminal it was started from
        programs = {300: "/opt/cursor", 200: "/opt/cursor", 100: "/usr/bin/konsole", 50: "/usr/lib/systemd"}
        with mock.patch.object(cursor_bridge, "live_notes", return_value=notes), \
                mock.patch("voice.desktop.cursor_term.parent", lambda pid: above.get(pid, 0)), \
                mock.patch.object(cursor_a11y, "_program", lambda pid: programs.get(pid, "")):
            self.assertEqual(cursor_a11y._cursors(), {300, 200})  # 900 is gone: nothing of it


class Renaming(unittest.TestCase):
    """Cursor's "Chat name" box: seen to hold focus before the name is pasted, read back before it is accepted."""

    def setUp(self) -> None:
        quicken(self)
        self.box = Node("entry", "input", text="old name")
        self.box.attributes = {"placeholder": "Chat name"}
        self.page = Node("document web", children=[Node("section", children=[self.box])])
        self.asked: list[dict] = []
        self.opens, self.pastes = True, True

    def bridge(self, _chat: str, request: dict) -> Delivery:
        self.asked.append(request)
        if "rename" in request and self.opens:
            threading.Timer(0.05, setattr, [self.box, "focused", True]).start()
        if request.get("name_box") == "paste" and self.pastes:
            self.box.text = request["name"]
        if request.get("name_box") in ("accept", "close"):
            self.box.focused = False
        return Delivery.done()

    def rename(self) -> str:
        bus = Bus(Node("frame", "ws - Cursor", [self.page]))
        with mock.patch.object(cursor_a11y, "_atspi", return_value=bus), \
                mock.patch.object(cursor_bridge, "ask_window", self.bridge):
            return cursor_a11y.rename("ws", CHAT, "new name")

    def test_the_name_is_pasted_read_back_and_accepted(self):
        self.assertEqual(self.rename(), "")
        self.assertEqual([r.get("name_box", "rename") for r in self.asked], ["rename", "paste", "accept"])
        self.assertEqual(self.box.text, "new name")

    def test_nothing_is_pasted_while_the_name_box_isnt_seen(self):
        self.opens = False
        self.assertIn("didn't open", self.rename())
        self.assertEqual([r.get("name_box", "rename") for r in self.asked], ["rename"])

    def test_a_name_that_didnt_land_is_not_accepted_and_the_box_is_closed(self):
        self.pastes = False
        self.assertIn("didn't land", self.rename())
        self.assertEqual([r.get("name_box", "rename") for r in self.asked], ["rename", "paste", "close"])
        self.assertEqual(self.box.text, "old name")


class Titles(unittest.TestCase):
    def test_both_of_cursors_title_endings_name_the_workspace(self):
        self.assertEqual(cursor_workspace("main.tex - thesis (Workspace) - Cursor"), "thesis (Workspace)")
        self.assertEqual(cursor_workspace("ws - Grok Build"), "ws")
        self.assertEqual(cursor_workspace("Cursor Settings"), "")
        self.assertTrue(cursor_titled("a - b.py - ws - Grok Build", "ws"))
        self.assertTrue(cursor_titled("ws - Cursor", "ws"))
        self.assertFalse(cursor_titled("x - notws - Cursor", "ws"))
        self.assertFalse(cursor_titled("ws - Firefox", "ws"))


if __name__ == "__main__":
    unittest.main()
