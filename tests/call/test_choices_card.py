"""The chat's question card for Claude's multiple-choice questions: what question_of sends the phone, and the
picks /chat/answer passes on (choices.answer_choices)."""

import importlib.util
import unittest
from unittest import mock

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)
from voice.desktop import Tab
from voice.state import Speaker

try:
    from aiohttp import web
    from aiohttp.test_utils import AioHTTPTestCase
except ImportError:  # the call's own packages are in the project's venv: run the suite with its python
    raise unittest.SkipTest("aiohttp missing: run with ~/.local/share/henchline/venv/bin/python3")

spec = importlib.util.spec_from_file_location("call_server_choices", sandbox.REPO / "call/server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

COLOR = {"question": "Pick a color", "header": "Color", "multiSelect": False,
         "options": [{"label": "Red", "description": ""}, {"label": "Green", "description": ""}]}
RECORD = {"status": "waiting", "waitingFor": "input needed", "statusUpdatedAt": 9, "sessionId": "abc"}


class TheCard(unittest.TestCase):
    def card(self, tab, questions):
        speaker = Speaker("claude-q", "claude", "x", tab)
        with mock.patch.object(server.routing, "claude_pid", return_value=4242), \
                mock.patch("voice.resume.claude_session", return_value=RECORD), \
                mock.patch.object(server.choices, "claude_choices", return_value=questions):
            return server.question_of(speaker)

    def test_choices_with_the_question_they_answer(self):
        self.assertEqual(self.card(Tab("tmux", "%1"), [COLOR]),
                         {"kind": "choices", "questions": [COLOR], "asked": 9, "enter": False})
        self.assertTrue(self.card(Tab("cursor-term", "1/1"), [COLOR])["enter"])  # its limits shown on the card

    def test_another_dialog_is_for_the_laptop(self):
        self.assertEqual(self.card(Tab("tmux", "%1"), []), {"kind": "dialog", "what": ""})


PERMISSION = {"status": "waiting", "waitingFor": "permission prompt", "statusUpdatedAt": 7, "sessionId": "abc"}
# The calls behind the real screens in tests/fixtures/screens (Claude Code 2.1.345, a 120x50 tmux pane)
MKDIR = {"type": "tool_use", "id": "a", "name": "Bash",
         "input": {"command": "mkdir -p out && cd out\nprintf 'hello\\nworld\\n' > greeting.txt\nls -la",
                   "description": "Make the out folder and a file in it"}}
HELLO = {"type": "tool_use", "id": "d", "name": "Write",  # logged while it waits (an Edit isn't: 2.1.345)
         "input": {"file_path": "/tmp/hl-screens/cardproof/hello.txt", "content": "hello\nworld\n"}}
COUNT = {"type": "tool_use", "id": "e", "name": "Bash", "input": {"command": "wc -l notes.txt"}}
READ = {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "/home/u/notes.md"}}
SCREENS = sandbox.REPO / "tests/fixtures/screens"
BASH_SCREEN = (SCREENS / "claude-2.1.345-permission-bash-lines.txt").read_text()
EDIT_SCREEN = (SCREENS / "claude-2.1.345-permission-long-edit.txt").read_text()  # its prompt fills the pane
WRITE_SCREEN = (SCREENS / "claude-2.1.345-permission-write-below-bash.txt").read_text()  # COUNT ran above it
SHORT_SCREEN = (SCREENS / "claude-2.1.345-permission-bash-short.txt").read_text()  # one line: no │ mark
FETCH_SCREEN = (SCREENS / "claude-2.1.345-permission-webfetch-helper.txt").read_text()  # "from the web-fetch agent"


class PermissionCard(unittest.TestCase):
    def card(self, calls, tab=Tab("tmux", "%1"), screen=BASH_SCREEN, hooked=None):
        speaker = Speaker("claude-q", "claude", "x", tab)
        with mock.patch.object(server.routing, "claude_pid", return_value=4242), \
                mock.patch("voice.resume.claude_session", return_value=PERMISSION), \
                mock.patch("voice.resume.claude_waiting", return_value="permission prompt"), \
                mock.patch.object(server.pickup, "claude_hooked_call", return_value=hooked) as hook, \
                mock.patch.object(server.pickup, "claude_waiting_calls", return_value=calls) as read, \
                mock.patch.object(server.tmux, "out", return_value=screen) as shown:
            card = server.question_of(speaker)
        hook.assert_called_once_with("abc", 7)  # the session, and since when its prompt is up
        if card.get("from") == "hook":
            read.assert_not_called()
        elif card.get("from") == "log":
            read.assert_called_once_with("abc")
        if tab.owner == "tmux" and card["kind"] == "permission":  # never a card its screen wasn't read for
            shown.assert_called_once_with("capture-pane", "-p", "-t", "%1")
        return card

    def test_the_whole_command_and_what_the_agent_said_it_does(self):
        self.assertEqual(self.card([MKDIR]), {"kind": "permission", "tool": "Bash",
                                              "what": MKDIR["input"]["command"],
                                              "said": "Make the out folder and a file in it", "from": "log", "asked": 7,
                                              "enter": False})

    def test_a_file_by_its_name_on_the_screen(self):
        self.assertEqual(self.card([HELLO, MKDIR], screen=WRITE_SCREEN),
                         {"kind": "permission", "tool": "Write",
                          "what": "/tmp/hl-screens/cardproof/hello.txt: new file, 2 lines",
                          "said": "", "from": "log", "asked": 7, "enter": False})

    def test_more_than_the_card_shows_is_for_the_laptop(self):
        long = dict(MKDIR, input={"command": "mkdir -p out && cd out " + "x" * server.pickup.ASKED_MOST})
        self.assertEqual(self.card([long]), {"kind": "dialog", "what": ""})

    def test_no_waiting_call_is_for_the_laptop(self):
        self.assertEqual(self.card([]), {"kind": "dialog", "what": ""})

    def test_another_call_on_the_screen_is_for_the_laptop(self):
        # Two run at once: the log's oldest isn't the one Claude asks about (the Edit on screen, which 2.1.345
        # doesn't log until it is answered)
        self.assertEqual(self.card([MKDIR], screen=EDIT_SCREEN), {"kind": "dialog", "what": ""})
        self.assertEqual(self.card([MKDIR], screen=""), {"kind": "dialog", "what": ""})  # nothing read

    def test_a_command_above_the_prompt_is_not_the_one_asked(self):
        # Shown earlier in the chat (a call already run), with the Write's prompt up below the rule
        self.assertIn("Bash(wc -l notes.txt)", WRITE_SCREEN)
        self.assertEqual(self.card([COUNT], screen=WRITE_SCREEN), {"kind": "dialog", "what": ""})

    def test_a_helpers_call_is_for_the_laptop(self):
        # A helper's own calls aren't in the chat's log: its parent's Agent call is all it shows
        helper = {"type": "tool_use", "id": "h", "name": "Agent", "input": {"prompt": "x", "description": "Look"}}
        self.assertEqual(self.card([helper]), {"kind": "dialog", "what": ""})
        self.assertEqual(self.card([dict(helper, name="Task")], tab=Tab("cursor-term", "1/1")),
                         {"kind": "dialog", "what": ""})

    def test_the_hooks_call_first(self):
        # Claude's log doesn't hold it yet (a session's first call, 2.1.345): the hook's does, exactly
        hooked = {"name": "Bash", "input": {"command": "mkdir -p d1", "description": "Make d1"},
                  "agent_id": "", "agent_type": ""}
        self.assertEqual(self.card([], screen=SHORT_SCREEN, hooked=hooked),
                         {"kind": "permission", "tool": "Bash", "what": "mkdir -p d1", "said": "Make d1",
                          "from": "hook", "asked": 7, "enter": False})

    def test_a_helpers_fetch_from_its_hook(self):
        # The parent's log shows only its Agent call; the hook has the helper's own, and the screen its host
        fetch = {"name": "WebFetch", "input": {"url": "https://example.com", "prompt": "title?"},
                 "agent_id": "ace568f8280afc3ef", "agent_type": "web-fetch"}
        agent = {"type": "tool_use", "id": "g", "name": "Agent", "input": {"prompt": "fetch it"}}
        self.assertEqual(self.card([agent], screen=FETCH_SCREEN, hooked=fetch),
                         {"kind": "permission", "tool": "WebFetch", "what": "https://example.com", "said": "",
                          "from": "hook", "helper": "web-fetch", "asked": 7, "enter": False})
        self.assertEqual(self.card([agent], screen=FETCH_SCREEN), {"kind": "dialog", "what": ""})  # no hook: no card
        unnamed = dict(fetch, agent_type="")
        self.assertEqual(self.card([agent], screen=FETCH_SCREEN, hooked=unnamed)["helper"], "")  # its type unknown

    def test_a_hooked_call_the_screen_doesnt_show_is_for_the_laptop(self):
        hooked = {"name": "Bash", "input": {"command": "rm -rf build"}, "agent_id": "", "agent_type": ""}
        self.assertEqual(self.card([MKDIR], screen=SHORT_SCREEN, hooked=hooked), {"kind": "dialog", "what": ""})

    def test_a_hooked_call_with_nothing_on_screen_to_check_is_left_to_the_log(self):
        tool = {"name": "mcp__db__query", "input": {"sql": "select 1"}, "agent_id": "", "agent_type": ""}
        self.assertEqual(self.card([MKDIR], hooked=tool)["from"], "log")

    def test_a_screen_not_read_here_takes_only_a_lone_call(self):
        cursor = Tab("cursor-term", "1/1")
        self.assertEqual(self.card([MKDIR], tab=cursor)["kind"], "permission")
        self.assertEqual(self.card([MKDIR, READ], tab=cursor), {"kind": "dialog", "what": ""})


class TextedWhileAway(unittest.IsolatedAsyncioTestCase):
    async def run_looks(self, away, asked):
        """The loop's looks, one per entry of asked (the question up then); the texts it sent."""
        target = Speaker("claude-q", "claude", "x", Tab("tmux", "%1"), at=server.time.time())
        cards = iter([{"kind": "choices", "questions": [COLOR, COLOR], "asked": a} for a in asked])
        looks = iter(range(len(asked) - 1))

        async def slept(_seconds):
            if next(looks, None) is None:
                raise server.asyncio.CancelledError

        with mock.patch.object(server, "AWAY", mock.Mock(exists=mock.Mock(return_value=away))), \
                mock.patch.object(server, "recent_speakers", return_value=[target]), \
                mock.patch.object(server, "question_of", side_effect=lambda s: next(cards)), \
                mock.patch.object(server.asyncio, "sleep", side_effect=slept), \
                mock.patch.object(server.subprocess, "run") as run:
            with self.assertRaises(server.asyncio.CancelledError):
                await server._text_choices_away(None)
        return [call.args[0][-1] for call in run.call_args_list]

    async def test_once_per_question_that_comes_up_while_away(self):
        self.assertEqual(await self.run_looks(True, [9, 10, 10]),  # 9 was up when Away was set
                         ["Claude asks: Pick a color (and 1 more). Its chat has the choices."])

    async def test_nothing_while_here(self):
        self.assertEqual(await self.run_looks(False, [9, 10]), [])


class TheRoute(AioHTTPTestCase):
    async def get_application(self):
        app = web.Application()
        app.router.add_post("/chat/answer", server.chat_answer)
        return app

    async def post(self, body, why=""):
        target = Speaker("claude-q", "claude", "x", Tab("tmux", "%1"))
        with mock.patch.object(server, "trusted"), \
                mock.patch.object(server, "recent_speakers", return_value=[target]), \
                mock.patch.object(server.choices, "answer_choices", return_value=why) as choices, \
                mock.patch.object(server.choices, "answer_question", return_value=why) as question:
            answer = await self.client.post("/chat/answer", json={"session": "claude-q", "asked": 9, **body})
            return answer.status, await answer.json(), choices, question

    async def test_picks_go_to_answer_choices(self):
        status, body, choices, question = await self.post({"picks": [[2], ["teal"]]})
        self.assertEqual((status, body), (200, {"ok": True}))
        choices.assert_called_once_with(mock.ANY, [[2], ["teal"]], 9)
        question.assert_not_called()

    async def test_yes_and_no_as_before(self):
        status, body, choices, question = await self.post({"answer": "yes"})
        self.assertEqual(status, 200)
        question.assert_called_once_with(mock.ANY, True, 9)
        choices.assert_not_called()

    async def test_why_not_comes_back(self):
        status, body, _, _ = await self.post({"picks": [[2]]}, why="Claude asks something else now")
        self.assertEqual((status, body), (409, {"note": "Claude asks something else now"}))


if __name__ == "__main__":
    unittest.main()
