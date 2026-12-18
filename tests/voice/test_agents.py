"""Which process is an agent, and so whose folder names the speaker."""

import os
import unittest
from unittest import mock

from tests import sandbox  # noqa: F401  (first: a throwaway HOME)
from voice import agents


class ClaudeInTheBackground(unittest.TestCase):
    """Claude Code 2.1.345 runs a conversation moved to the background as "claude bg-spare" in the conversation's
    folder, under "claude bg-pty-host" and a "claude daemon" sitting in the folder it was started from."""

    def test_the_conversation_is_claude_and_its_host_is_not(self):
        self.assertEqual(agents.Process(1, ["claude bg-spare", "--bg-spare"]).agent, "claude")
        self.assertEqual(agents.Process(2, ["claude bg-pty-host", "--bg-pty-host"]).agent, "")

    def test_its_folder_is_the_conversations_not_the_daemons(self):
        chain = [agents.Process(9, ["bash"]),
                 agents.Process(8, ["claude bg-spare", "--bg-spare"]),
                 agents.Process(7, ["claude bg-pty-host", "--bg-pty-host"]),
                 agents.Process(6, ["/home/u/.local/bin/claude", "daemon"])]
        folders = {8: "/home/u/kite", 6: "/home/u"}
        with mock.patch.dict(os.environ), \
                mock.patch.object(agents, "in_cursor_sandbox", return_value=False), \
                mock.patch.object(agents, "ancestors", return_value=chain), \
                mock.patch("os.readlink", side_effect=lambda path: folders[int(path.split("/")[2])]):
            os.environ.pop("CURSOR_WORKSPACE_LABEL", None)
            self.assertEqual(agents.agent_where(), "kite")


if __name__ == "__main__":
    unittest.main()
