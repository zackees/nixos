# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Unit tests for Talos Vox Kitty split capture & recall hooks."""

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest

REPO = Path(__file__).resolve().parent.parent
SELECT_PANE = REPO / "system/voxtype-focus/select_pane.py"
KITTY_PANE_SH = REPO / "system/voxtype-focus/kitty_pane.sh"
CHECK_KITTY_SIDE = REPO / "system/kitty-worker/check_kitty_side.py"


def load_select_pane():
    # Stub kitty/kittens modules so select_pane.py can be unit-tested offline.
    kittens = types.ModuleType("kittens")
    tui = types.ModuleType("kittens.tui")
    handler = types.ModuleType("kittens.tui.handler")
    handler.result_handler = lambda no_ui=True: (lambda fn: fn)
    sys.modules["kittens"] = kittens
    sys.modules["kittens.tui"] = tui
    sys.modules["kittens.tui.handler"] = handler

    spec = importlib.util.spec_from_file_location("select_pane", SELECT_PANE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakePane:
    def __init__(self, pid, title=""):
        self.id = pid
        self.title = title


class FakeTab:
    def __init__(self, active, windows=None):
        self.active = active
        self.windows = list(windows) if windows is not None else [active]
        self.activated = []

    def set_active_window(self, pane):
        self.active = pane
        self.activated.append(pane.id)


class FakeManager:
    def __init__(self, active_pane, hit_pane, windows=None, extra_tabs=0):
        if windows is None:
            windows = [active_pane] if hit_pane is active_pane else [active_pane, hit_pane]
        self.active_tab = FakeTab(active_pane, windows=windows)
        self.tabs = [self.active_tab] + [FakeTab(FakePane(900 + i)) for i in range(extra_tabs)]
        self._hit = hit_pane

    @property
    def active_window(self):
        return self.active_tab.active

    def _find_window_at(self, x, y):
        self.last_xy = (x, y)
        return self._hit


class FakeBoss:
    def __init__(self, os_window_map):
        self.os_window_map = os_window_map


class TestSelectPane(unittest.TestCase):
    def setUp(self):
        self.mod = load_select_pane()

    def _install_kitty_fast(self, focused_os_id, viewport):
        kitty = types.ModuleType("kitty")
        fast = types.ModuleType("kitty.fast_data_types")
        fast.current_focused_os_window_id = lambda: focused_os_id
        fast.viewport_for_window = lambda os_id: viewport
        sys.modules["kitty"] = kitty
        sys.modules["kitty.fast_data_types"] = fast

    def test_selects_hovered_pane_and_returns_id(self):
        p1, p2 = FakePane(11, "left"), FakePane(22, "right")
        mgr = FakeManager(active_pane=p1, hit_pane=p2)
        self._install_kitty_fast(1, (0, 0, 1000, 500))
        out = self.mod.handle_result(["select_pane.py", "0.75", "0.25", "left"], None, None, FakeBoss({1: mgr}))
        self.assertEqual(out, "22")
        self.assertEqual(mgr.active_tab.activated, [22])
        self.assertEqual(mgr.last_xy, (750.0, 125.0))

    def test_single_tab_single_pane_returns_empty_to_skip_recall(self):
        p1 = FakePane(11, "solo")
        mgr = FakeManager(active_pane=p1, hit_pane=p1)
        self._install_kitty_fast(1, (0, 0, 800, 600))
        out = self.mod.handle_result(["select_pane.py", "0.5", "0.5", "solo"], None, None, FakeBoss({1: mgr}))
        self.assertEqual(out, "")
        self.assertEqual(mgr.active_tab.activated, [])

    def test_returns_id_when_already_active_in_multi_pane_tab(self):
        p1, p2 = FakePane(11, "left"), FakePane(22, "right")
        mgr = FakeManager(active_pane=p1, hit_pane=p1, windows=[p1, p2])
        self._install_kitty_fast(1, (0, 0, 800, 600))
        out = self.mod.handle_result(["select_pane.py", "0.25", "0.5", "left"], None, None, FakeBoss({1: mgr}))
        self.assertEqual(out, "11")
        self.assertEqual(mgr.active_tab.activated, [])

    def test_returns_id_when_single_pane_in_multi_tab_window(self):
        p1 = FakePane(11, "tab1")
        mgr = FakeManager(active_pane=p1, hit_pane=p1, extra_tabs=1)
        self._install_kitty_fast(1, (0, 0, 800, 600))
        out = self.mod.handle_result(["select_pane.py", "0.5", "0.5", "tab1"], None, None, FakeBoss({1: mgr}))
        self.assertEqual(out, "11")
        self.assertEqual(mgr.active_tab.activated, [])

    def test_falls_back_to_unique_title_match_when_wayland_focus_lags(self):
        old_pane = FakePane(10, "old-win")
        target_active = FakePane(30, "dev: nixos")
        target_hit = FakePane(31, "other-split")
        m_old = FakeManager(active_pane=old_pane, hit_pane=old_pane)
        m_target = FakeManager(active_pane=target_active, hit_pane=target_hit)
        self._install_kitty_fast(1, (0, 0, 1000, 1000))
        out = self.mod.handle_result(
            ["select_pane.py", "0.2", "0.8", "dev: nixos"],
            None,
            None,
            FakeBoss({1: m_old, 2: m_target}),
        )
        self.assertEqual(out, "31")
        self.assertEqual(m_target.active_tab.activated, [31])
        self.assertEqual(m_old.active_tab.activated, [])

    def test_passes_kitty_main_thread_io_lint(self):
        res = subprocess.run(
            [sys.executable, str(CHECK_KITTY_SIDE), str(SELECT_PANE)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)


class TestKittyPaneSh(unittest.TestCase):
    def _run_sh(self, mode, extra_env, fake_rc=0, fake_stdout="42\n"):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "argv.txt"
            fake_kitten = Path(tmp) / "kitten"
            fake_kitten.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{log}'\nprintf '{fake_stdout}'\nexit {fake_rc}\n"
            )
            fake_kitten.chmod(0o755)
            env = {
                "PATH": os.environ["PATH"],
                "VOXTYPE_KITTEN_BIN": str(fake_kitten),
                "VOXTYPE_SELECT_PANE_PY": str(SELECT_PANE),
                **extra_env,
            }
            res = subprocess.run(
                [str(KITTY_PANE_SH), mode],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            argv = log.read_text().splitlines() if log.exists() else None
            return res, argv

    def test_non_kitty_is_noop(self):
        res, argv = self._run_sh("capture", {"VOXTYPE_TARGET_CLASS": "firefox", "VOXTYPE_TARGET_PID": "1234"})
        self.assertEqual(res.returncode, 0)
        self.assertIsNone(argv)

    def test_capture_forwards_pid_coords_and_title(self):
        res, argv = self._run_sh(
            "capture",
            {
                "VOXTYPE_TARGET_CLASS": "kitty",
                "VOXTYPE_TARGET_PID": "5173",
                "VOXTYPE_TARGET_REL_X": "0.25",
                "VOXTYPE_TARGET_REL_Y": "0.75",
                "VOXTYPE_TARGET_TITLE": "dev: nixos",
            },
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "42")
        self.assertEqual(
            argv,
            ["@", "--to", "unix:@kitty-5173", "kitten", str(SELECT_PANE), "0.25", "0.75", "dev: nixos"],
        )

    def test_recall_focuses_exact_pane_id_and_propagates_closed_pane_failure(self):
        res, argv = self._run_sh(
            "recall",
            {
                "VOXTYPE_TARGET_CLASS": "kitty",
                "VOXTYPE_TARGET_PID": "5173",
                "VOXTYPE_SUBTARGET": "42",
            },
            fake_rc=0,
            fake_stdout="",
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(argv, ["@", "--to", "unix:@kitty-5173", "focus-window", "--match", "id:42"])

        res_gone, _ = self._run_sh(
            "recall",
            {
                "VOXTYPE_TARGET_CLASS": "kitty",
                "VOXTYPE_TARGET_PID": "5173",
                "VOXTYPE_SUBTARGET": "999",
            },
            fake_rc=1,
            fake_stdout="",
        )
        self.assertEqual(res_gone.returncode, 1)


if __name__ == "__main__":
    unittest.main()
