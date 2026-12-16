"""Unit tests for kitty_snapshot.continue_agent / continue_agents."""
import json
import shlex
import unittest

import kitty_snapshot as ks


class ContinueAgentTest(unittest.TestCase):
    def test_plain_clud_adds_continue_zero(self):
        self.assertEqual(ks.continue_agent("clud"), "clud -c 0")
        self.assertEqual(ks.continue_agent(["/home/u/.local/bin/clud"]),
                         ["/home/u/.local/bin/clud", "-c", "0"])

    def test_preserves_harness_flags(self):
        self.assertEqual(ks.continue_agent("clud --codex"), "clud --codex -c 0")
        self.assertEqual(ks.continue_agent("clud --antigravity -c 0"), "clud --antigravity -c 0")
        self.assertEqual(ks.continue_agent("clud --agy"), "clud --agy -c 0")
        self.assertEqual(ks.continue_agent("clud --harness agy"), "clud --harness agy -c 0")
        self.assertEqual(ks.continue_agent("clud --harness=claude"), "clud --harness=claude -c 0")

    def test_preserves_resurrect_token_without_c0(self):
        self.assertEqual(
            ks.continue_agent("clud --resurrect-token tok-123"),
            "clud --resurrect-token tok-123",
        )
        self.assertEqual(
            ks.continue_agent("clud --agy --resurrect-token=tok-456"),
            "clud --agy --resurrect-token=tok-456",
        )

    def test_injects_live_resurrect_token_for_pane(self):
        self.assertEqual(
            ks.continue_agent("clud -c 0", resurrect_token="tok-live-7"),
            "clud --resurrect-token tok-live-7",
        )
        payload = json.dumps({"id": 4, "cmd_at_shell_startup": ["/bin/clud", "--codex"]})
        line = "launch " + shlex.quote(ks.UNSERIALIZE + payload) + " --cwd=/tmp"
        out = ks.continue_agents([line], pane_tokens={4: "tok-pane-4"})
        self.assertEqual(len(out), 1)
        self.assertIn("--resurrect-token", out[0])
        self.assertIn("tok-pane-4", out[0])
        self.assertNotIn('"-c"', out[0])

    def test_preserves_leading_env_assignments_for_clud(self):
        self.assertEqual(
            ks.continue_agent("FOO=1 clud --antigravity"),
            "FOO=1 clud --antigravity -c 0",
        )
        self.assertEqual(
            ks.continue_agent("CLUD_FOO=bar clud", resurrect_token="tok-live-8"),
            "CLUD_FOO=bar clud --resurrect-token tok-live-8",
        )
        self.assertEqual(
            ks.continue_agent("CLUD_FOO=bar BAZ='a b' clud --resurrect-token tok-123"),
            "CLUD_FOO=bar 'BAZ=a b' clud --resurrect-token tok-123",
        )
        self.assertEqual(
            ks.continue_agent(["FOO=1", "/home/u/.local/bin/clud", "--codex"], resurrect_token="tok-7"),
            ["FOO=1", "/home/u/.local/bin/clud", "--codex", "--resurrect-token", "tok-7"],
        )

    def test_preserves_leading_env_assignments_for_claude_and_codex(self):
        self.assertEqual(ks.continue_agent("FOO=1 claude"), "FOO=1 claude --continue")
        self.assertEqual(ks.continue_agent("FOO=1 codex"), "FOO=1 codex resume --last")

    def test_leading_env_edge_cases_untouched(self):
        self.assertEqual(ks.continue_agent("FOO=1 BAR=2"), "FOO=1 BAR=2")
        self.assertEqual(ks.continue_agent("FOO=1 python app.py"), "FOO=1 python app.py")
        self.assertEqual(ks.continue_agent("1FOO=1 clud"), "1FOO=1 clud")
        self.assertEqual(ks.continue_agent("=1 clud"), "=1 clud")

    def test_continue_agents_with_leading_env_and_pane_token(self):
        payload = json.dumps({"id": 9, "cmd_at_shell_startup": "FOO=1 clud --antigravity"})
        line = "launch " + shlex.quote(ks.UNSERIALIZE + payload) + " --cwd=/tmp"
        out = ks.continue_agents([line], pane_tokens={9: "tok-pane-9"})
        self.assertEqual(len(out), 1)
        self.assertIn("FOO=1 clud --antigravity --resurrect-token tok-pane-9", out[0])


if __name__ == "__main__":
    unittest.main()
