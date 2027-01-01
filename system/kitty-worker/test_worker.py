"""Unit tests for kitty-worker process-group member & resurrect token discovery."""
import os
import sys
import types
import unittest
from unittest import mock

_rps = types.ModuleType("running_process_service")
_rps.ServiceSpec = lambda **kw: kw  # pyright: ignore[reportAttributeAccessIssue]  # test stand-in for the native wheel
_rps.serve = lambda *a, **kw: None  # pyright: ignore[reportAttributeAccessIssue]  # test stand-in for the native wheel
sys.modules.setdefault("running_process_service", _rps)

os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")

import worker  # noqa: E402


class GroupMembersTest(unittest.TestCase):
    def test_finds_same_pgrp_child_and_stops_at_new_session_child(self):
        # bash (100, pgrp=100) -> clud (200, pgrp=100) -> agy (300, pgrp=300)
        children = {100: [200], 200: [300], 300: []}
        pgrps = {100: 100, 200: 100, 300: 300}
        with mock.patch.object(worker, "direct_children", side_effect=lambda p: children.get(p, [])), \
             mock.patch.object(worker, "pgrp_of", side_effect=lambda p: pgrps.get(p)):
            self.assertEqual(worker.group_members(100), [100, 200])

    def test_resurrect_token_falls_back_to_direct_child_environ(self):
        envs = {
            200: "",
            300: "tok-child-uuid",
        }
        with mock.patch.object(worker, "env_var_of", side_effect=lambda p, _k: envs.get(p, "")), \
             mock.patch.object(worker, "direct_children", side_effect=lambda p: [300] if p == 200 else []):
            self.assertEqual(worker.resurrect_token_of(200), "tok-child-uuid")

    def test_panes_returns_groups_and_clud_resurrect_token(self):
        procs = {
            100: {"cmdline": ["/bin/bash", "--posix"], "cwd": "/tmp", "exe": "/bin/bash"},
            200: {"cmdline": ["clud", "-c", "0"], "cwd": "/tmp", "exe": "/bin/clud"},
        }
        with mock.patch.object(worker, "group_members", return_value=[100, 200]), \
             mock.patch.object(worker, "proc", side_effect=lambda p: dict(procs[p])), \
             mock.patch.object(worker, "resurrect_token_of", return_value="tok-pane-1"), \
             mock.patch.object(worker, "branch", return_value=""), \
             mock.patch.object(worker, "remote", return_value=""):
            reply = worker.panes({"panes": [{"pid": 100, "pgid": 100, "osc7": "/tmp"}]})
        self.assertEqual(reply["groups"], {"100": [100, 200]})
        self.assertEqual(reply["procs"]["200"].get("resurrect_token"), "tok-pane-1")


if __name__ == "__main__":
    unittest.main()
