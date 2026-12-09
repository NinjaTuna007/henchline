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
