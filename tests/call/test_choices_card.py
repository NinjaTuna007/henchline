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
PUSH = {"type": "tool_use", "id": "a", "name": "Bash",
        "input": {"command": "git push --force origin main\nrm -rf build", "description": "Push  it"}}
READ = {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "/home/u/notes.md"}}
SCREEN = """ Bash command

   git push --force origin
   main
   rm -rf build
   Push it

 Do you want to proceed?
 > 1. Yes
"""


class PermissionCard(unittest.TestCase):
    def card(self, calls, tab=Tab("tmux", "%1"), screen=SCREEN):
        speaker = Speaker("claude-q", "claude", "x", tab)
        with mock.patch.object(server.routing, "claude_pid", return_value=4242), \
                mock.patch("voice.resume.claude_session", return_value=PERMISSION), \
                mock.patch("voice.resume.claude_waiting", return_value="permission prompt"), \
                mock.patch.object(server.pickup, "_waiting_calls", return_value=calls) as read, \
                mock.patch.object(server.tmux, "out", return_value=screen) as shown:
            card = server.question_of(speaker)
        read.assert_called_once_with("abc")
        if tab.owner == "tmux" and card["kind"] == "permission":  # never a card its screen wasn't read for
            shown.assert_called_once_with("capture-pane", "-p", "-t", "%1")
        return card

    def test_the_whole_command_and_what_the_agent_said_it_does(self):
        self.assertEqual(self.card([PUSH]), {"kind": "permission",
                                             "what": "Bash: git push --force origin main\nrm -rf build",
                                             "said": "Push it", "asked": 7, "enter": False})

    def test_a_file_by_its_name_on_the_screen(self):
        edit = {"type": "tool_use", "id": "c", "name": "Edit",
                "input": {"file_path": "/srv/app/routing.py", "old_string": "a", "new_string": "b\nc"}}
        self.assertEqual(self.card([edit, PUSH], screen=" Edit file\n  routing.py\n Do you want to make this edit?"),
                         {"kind": "permission", "what": "Edit /srv/app/routing.py: 1 lines -> 2 lines", "said": "",
                          "asked": 7, "enter": False})

    def test_more_than_the_card_shows_is_for_the_laptop(self):
        long = dict(PUSH, input={"command": "echo " + "x" * server.pickup.ASKED_MOST})
        self.assertEqual(self.card([long], screen="echo" + "x" * 50), {"kind": "dialog", "what": ""})

    def test_no_waiting_call_is_for_the_laptop(self):
        self.assertEqual(self.card([]), {"kind": "dialog", "what": ""})

    def test_another_call_on_the_screen_is_for_the_laptop(self):
        # Two run at once: the log's oldest isn't the one Claude asks about
        self.assertEqual(self.card([PUSH, READ], screen=" Read file\n  notes.md\n Do you want to proceed?"),
                         {"kind": "dialog", "what": ""})
        self.assertEqual(self.card([PUSH], screen=""), {"kind": "dialog", "what": ""})  # nothing read

    def test_a_screen_not_read_here_takes_only_a_lone_call(self):
        cursor = Tab("cursor-term", "1/1")
        self.assertEqual(self.card([PUSH], tab=cursor)["kind"], "permission")
        self.assertEqual(self.card([PUSH, READ], tab=cursor), {"kind": "dialog", "what": ""})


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
