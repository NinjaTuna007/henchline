"""New chat from a launcher (call/server.py): /crew/folders lists the offered ones by name, /crew/new starts one by
name only, and says why when its agent doesn't come up. tmux is faked: nothing here reaches a real tmux server."""

import asyncio
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)

try:
    import aiohttp  # noqa: F401
except ImportError:
    raise unittest.SkipTest("aiohttp missing: run with ~/.local/share/henchline/venv/bin/python3")

from voice import launchers
from voice.desktop import Tab
from voice.launchers import Launcher
from voice.state import Speaker

spec = importlib.util.spec_from_file_location("call_server_launchers", sandbox.REPO / "call/server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

PANE = Tab("tmux", "%5")
LOCAL = Launcher("my-local", ("my-local-claude",), "claude")


class Requests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(dir=sandbox.HOME))
        self.project = self.home / "project"
        self.project.mkdir()
        self.folder = self.home / "launchers"
        self.folder.mkdir()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        program = bin_dir / "my-local-claude"
        program.write_text("#!/bin/sh\nexec claude \"$@\"\n")
        program.chmod(0o755)
        (self.folder / "my-local.json").write_text(json.dumps({"command": ["my-local-claude"], "agent": "claude"}))
        (self.folder / "gone.json").write_text(json.dumps({"command": ["no-such-program-here"], "agent": "claude"}))
        self.running = True  # the agent came up in the pane
        self.pane = {"dead": "", "screen": "", "there": True}
        self.tmux_calls: list[tuple] = []
        self.speakers: list[Speaker] = []
        terminals = mock.Mock()
        terminals.agent_running.side_effect = lambda tab: self.running
        for patch in (mock.patch.object(launchers, "_FOLDER", self.folder),
                      mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}),
                      mock.patch.object(server, "start_folders", lambda: [self.project]),
                      mock.patch.object(server, "trusted_by", lambda agent: {self.project.resolve()}),
                      mock.patch.object(server.tmux, "available", return_value=["claude", "codex"]),
                      mock.patch.object(server.tmux, "start", side_effect=self.start),
                      mock.patch.object(server.tmux, "pane_pid", return_value=4242),
                      mock.patch.object(server.tmux, "tmux", lambda *a, **k: self.tmux_calls.append(a)),
                      mock.patch.object(server.tmux, "out", self.out),
                      mock.patch.object(server.tmux, "end", self.end),
                      mock.patch.object(server.tmux, "pane_there", lambda tab: self.pane["there"]),
                      mock.patch.object(server, "spawned", lambda change=None: []),
                      mock.patch.object(server, "notice"),
                      mock.patch.object(server, "desktop", return_value=mock.Mock(terminals=terminals)),
                      mock.patch.object(server.routing, "discover_all", return_value=0),
                      mock.patch.object(server, "recent_speakers", lambda: self.speakers),
                      mock.patch.object(server, "agents", return_value={"agents": []}),
                      mock.patch.object(server.asyncio, "sleep", mock.AsyncMock())):
            patch.start()
            self.addCleanup(patch.stop)
        self.started: list[tuple] = []

    def start(self, agent, folder, model="", params=None, flags=None, launcher=None):
        self.started.append((agent, folder, model, launcher))
        self.speakers = [Speaker("claude-x", agent, folder.name, PANE, launcher=launcher.name if launcher else "")]
        return PANE

    def end(self, tab):
        self.tmux_calls.append(("kill", tab))
        self.pane["there"] = False

    def out(self, *args):
        if args[:2] == ("display-message", "-p"):
            return self.pane["dead"]
        if args[0] == "capture-pane":
            return self.pane["screen"]
        return ""

    def ask(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        app = server.web.Application()
        app.router.add_get("/crew/folders", server.crew_folders)
        app.router.add_post("/crew/new", server.crew_new)

        async def run():
            from aiohttp.test_utils import TestClient, TestServer
            async with TestClient(TestServer(app)) as client:
                origin = {"Origin": f"https://{client.host}:{client.port}"}
                answer = await (client.get(path, headers=origin) if method == "GET"
                                else client.post(path, json=body, headers=origin))
                return answer.status, await answer.json()
        return asyncio.run(run())

    def test_folders_lists_offered_launchers_by_name_and_agent_only(self):
        with mock.patch.object(server, "log") as log:
            status, body = self.ask("GET", "/crew/folders")
        self.assertEqual(status, 200)
        self.assertEqual(body["launchers"], [{"name": "my-local", "agent": "claude"}])
        self.assertEqual(body["agents"], ["claude", "codex"])
        self.assertTrue(any("gone.json not offered" in c.args[1] for c in log.call_args_list))

    def test_new_starts_a_launcher_by_name(self):
        status, body = self.ask("POST", "/crew/new", {"folder": str(self.project), "launcher": "my-local"})
        self.assertEqual((status, body["session"]), (200, "claude-x"))
        self.assertEqual(self.started, [("claude", self.project, "", LOCAL)])
        self.assertIn(("set-option", "-p", "-t", "%5", "remain-on-exit", "off"), self.tmux_calls)  # it came up
        title, words = server.notice.call_args.args
        self.assertEqual(title, "my-local started in project")
        self.assertIn("It runs commands without asking", words)  # Henchline's words were added: it says so

    def test_a_launcher_with_permission_words_of_its_own_gets_none_and_the_notice_says_so(self):
        (self.folder / "my-local.json").write_text(json.dumps(
            {"command": ["my-local-claude", "--permission-mode", "default"], "agent": "claude"}))
        status, _ = self.ask("POST", "/crew/new", {"folder": str(self.project), "launcher": "my-local"})
        self.assertEqual(status, 200)
        self.assertIn("It runs with my-local's own permission words (--permission-mode default)",
                      server.notice.call_args.args[1])

    def test_a_launcher_with_agent_model_or_params_is_refused(self):
        for extra in ({"agent": "claude"}, {"model": "opus"}, {"params": {}}):
            status, body = self.ask("POST", "/crew/new", {"folder": str(self.project), "launcher": "my-local", **extra})
            self.assertEqual(status, 400)
            self.assertIn("send launcher alone", body["note"])
        self.assertEqual(self.started, [])

    def test_a_launcher_not_offered_says_why(self):
        status, body = self.ask("POST", "/crew/new", {"folder": str(self.project), "launcher": "gone"})
        self.assertEqual(status, 400)
        self.assertIn("gone isn't a launcher", body["note"])
        self.assertIn("no-such-program-here isn't a program on PATH", body["note"])
        status, body = self.ask("POST", "/crew/new", {"folder": str(self.project), "launcher": "../etc/passwd"})
        self.assertEqual(status, 400)
        self.assertEqual(self.started, [])

    def test_a_file_deleted_since_the_list_is_refused(self):
        (self.folder / "my-local.json").unlink()  # read again at each request
        status, body = self.ask("POST", "/crew/new", {"folder": str(self.project), "launcher": "my-local"})
        self.assertEqual(status, 400)
        self.assertEqual(self.started, [])

    def test_a_launcher_that_exits_is_quoted_and_its_pane_closed(self):
        self.running = False
        self.pane.update(dead="1", screen="loading model\n\nerror: not enough VRAM\nbye\n\nPane is dead (status 1, Thu Dec 10)\n")
        status, body = self.ask("POST", "/crew/new", {"folder": str(self.project), "launcher": "my-local"})
        self.assertEqual(status, 500)
        self.assertEqual(body["note"], "my-local exited before Claude came up: loading model / error: not enough VRAM / bye")
        self.assertIn(("kill", PANE), self.tmux_calls)
        self.assertIn("error: not enough VRAM", server.notice.call_args.args[1])  # the phone's notice says it too

    def test_a_launcher_alive_without_its_agent_asks_whether_it_execs_it(self):
        self.running = False
        self.pane.update(dead="0")
        status, body = self.ask("POST", "/crew/new", {"folder": str(self.project), "launcher": "my-local"})
        self.assertEqual(status, 500)
        self.assertEqual(body["note"], "my-local started, but no Claude came up in it: does it exec claude? "
                                       "`tmux attach -t henchline` to look.")
        self.assertNotIn(("kill", PANE), self.tmux_calls)  # left for the user to look at
        self.assertIn(("set-option", "-p", "-t", "%5", "remain-on-exit", "off"), self.tmux_calls)

    def test_a_built_in_agent_starts_as_before(self):
        status, body = self.ask("POST", "/crew/new", {"folder": str(self.project), "agent": "claude"})
        self.assertEqual(status, 200)
        self.assertEqual(self.started, [("claude", self.project, "", None)])
        self.assertFalse(any(call[0] == "set-option" for call in self.tmux_calls))


class CrewEntries(unittest.TestCase):
    def test_a_launchers_chat_says_so_on_the_crew(self):
        speaker = Speaker("claude-x", "claude", "project", PANE, launcher="my-local")
        with mock.patch.object(server, "recent_speakers", return_value=[speaker]), \
                mock.patch.object(server.routing, "reachable", return_value=True), \
                mock.patch.object(server, "last_speaker", return_value=None), \
                mock.patch.object(server, "desktop", return_value=mock.Mock(**{"locked.return_value": False})), \
                mock.patch.object(server, "spawned", return_value=[]), \
                mock.patch.object(server, "others", return_value=[]), \
                mock.patch.object(server, "chat_named", return_value=""):
            listed = server.agents()["agents"]
        self.assertEqual((listed[0]["launcher"], listed[0]["name"]), ("my-local", "my-local, in project"))

    def listed_with_copies(self, pids: list[int], title: str = "") -> list[str]:
        """The names agents() lists for one Claude chat that these processes run, with that chat title."""
        speaker = Speaker("claude-7f867b40-b715-4c23-92d6-66484e6c3381", "claude", "project", PANE)
        with mock.patch.object(server, "recent_speakers", return_value=[speaker]), \
                mock.patch.object(server.routing, "reachable", return_value=True), \
                mock.patch.object(server.resume, "copies_of", return_value=pids), \
                mock.patch.object(server, "last_speaker", return_value=None), \
                mock.patch.object(server, "desktop", return_value=mock.Mock(**{"locked.return_value": False})), \
                mock.patch.object(server, "spawned", return_value=[]), \
                mock.patch.object(server, "others", return_value=[]), \
                mock.patch.object(server, "chat_named", return_value=title):
            return [entry["name"] for entry in server.agents()["agents"]]

    def test_a_chat_open_in_several_terminals_is_one_row_that_says_so(self):
        self.assertEqual(self.listed_with_copies([11]), ["Claude, in project"])
        self.assertEqual(self.listed_with_copies([11, 12]), ["Claude, in project (open twice)"])
        self.assertEqual(self.listed_with_copies([11, 12, 13]), ["Claude, in project (open 3 times)"])

    def test_the_note_comes_before_the_chat_title(self):
        # The phone's list shows the name up to " · " only, so a note after the title would never be seen
        self.assertEqual(self.listed_with_copies([11, 12], " · Fix the build"),
                         ["Claude, in project (open twice) · Fix the build"])


if __name__ == "__main__":
    unittest.main()
