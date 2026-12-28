# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Unit tests for Talos Vox Kitty split capture & recall hooks."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest

REPO = Path(__file__).resolve().parent.parent
SELECT_PANE = REPO / "system/voxtype-focus/select_pane.py"
KITTY_PANE_SH = REPO / "system/voxtype-focus/kitty_pane.sh"
KITTY_PANE_C = REPO / "system/voxtype-focus/voxtype_kitty_pane.c"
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

    @property
    def active_window(self):
        return self.active

    def set_active_window(self, pane):
        self.active = pane
        self.activated.append(pane.id)


class FakeManager:
    def __init__(self, active_pane, hit_pane, windows=None, extra_tabs=0, tabs=None):
        if tabs is not None:
            self.tabs = list(tabs)
            self.active_tab = self.tabs[0]
        else:
            if windows is None:
                windows = [active_pane] if hit_pane is active_pane else [active_pane, hit_pane]
            self.active_tab = FakeTab(active_pane, windows=windows)
            self.tabs = [self.active_tab] + [FakeTab(FakePane(900 + i)) for i in range(extra_tabs)]
        self._hit = hit_pane
        self.activated_tabs = []

    @property
    def active_window(self):
        return self.active_tab.active

    def set_active_tab(self, tab):
        self.active_tab = tab
        self.activated_tabs.append(tab)

    def _find_window_at(self, x, y):
        self.last_xy = (x, y)
        return self._hit


class FakeBoss:
    def __init__(self, os_window_map):
        self.os_window_map = os_window_map
        self.set_active_window_calls = []

    def set_active_window(self, *args, **kwargs):
        self.set_active_window_calls.append((args, kwargs))


class TestSelectPane(unittest.TestCase):
    def setUp(self):
        self.mod = load_select_pane()

    def _install_kitty_fast(self, focused_os_id, viewport, os_titles=None):
        kitty = types.ModuleType("kitty")
        fast = types.ModuleType("kitty.fast_data_types")
        titles = dict(os_titles or {})
        fast.current_focused_os_window_id = lambda: focused_os_id
        fast.viewport_for_window = lambda os_id: viewport
        fast.get_os_window_title = lambda os_id: titles.get(os_id, "")
        fast.focus_os_window = lambda *a, **kw: self.fail("must never call focus_os_window")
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

    def test_matches_tab_bar_formatted_os_window_title_over_stale_focus(self):
        # Issue #97: KWin caption comes from get_os_window_title() (formatted by
        # tab_bar.py), not active.title. Under Wayland lag, focused OS window is
        # still OS window 1 while target title names OS window 2.
        old_pane = FakePane(10, "bash")
        old_hit = FakePane(11, "bash2")
        target_active = FakePane(30, "clud -c")
        target_hit = FakePane(31, "tests")
        m_old = FakeManager(active_pane=old_pane, hit_pane=old_hit)
        m_target = FakeManager(active_pane=target_active, hit_pane=target_hit)
        self._install_kitty_fast(
            1,
            (0, 0, 1000, 1000),
            os_titles={
                1: "other · bash — ~/dev/other",
                2: "nixos · clud -c — ~/dev/nixos",
            },
        )
        out = self.mod.handle_result(
            ["select_pane.py", "0.2", "0.8", "nixos · clud -c — ~/dev/nixos"],
            None,
            None,
            FakeBoss({1: m_old, 2: m_target}),
        )
        self.assertEqual(out, "31")
        self.assertEqual(m_target.active_tab.activated, [31])
        self.assertEqual(m_old.active_tab.activated, [])

    def test_matches_stuck_kitty_resurrect_os_window_title(self):
        # Issue #97: OS windows with a kitty-resurrect:* OS title must still
        # match via get_os_window_title().
        m_old = FakeManager(active_pane=FakePane(10, "bash"), hit_pane=FakePane(11, "bash2"))
        m_target = FakeManager(active_pane=FakePane(30, "clud -c"), hit_pane=FakePane(31, "shell"))
        self._install_kitty_fast(
            1,
            (0, 0, 1000, 1000),
            os_titles={
                1: "other — ~/dev/other",
                2: "kitty-resurrect:1797821207:3",
            },
        )
        out = self.mod.handle_result(
            ["select_pane.py", "0.5", "0.5", "kitty-resurrect:1797821207:3"],
            None,
            None,
            FakeBoss({1: m_old, 2: m_target}),
        )
        self.assertEqual(out, "31")
        self.assertEqual(m_target.active_tab.activated, [31])
        self.assertEqual(m_old.active_tab.activated, [])

    def test_unmatched_title_fails_closed_without_mutating_focused_window(self):
        # Issue #97: never guess current_focused_os_window_id() when title was
        # explicitly supplied and matched no OS window.
        m_old = FakeManager(active_pane=FakePane(10, "bash"), hit_pane=FakePane(11, "split"))
        self._install_kitty_fast(1, (0, 0, 1000, 1000), os_titles={1: "other · bash — ~/dev/other"})
        out = self.mod.handle_result(
            ["select_pane.py", "0.75", "0.25", "nixos · clud -c — ~/dev/nixos"],
            None,
            None,
            FakeBoss({1: m_old}),
        )
        self.assertEqual(out, "")
        self.assertEqual(m_old.active_tab.activated, [])

    def test_ambiguous_os_window_title_fails_closed(self):
        # Issue #97: ambiguous title matches must fail closed rather than
        # mutating an arbitrary focused OS window.
        m1 = FakeManager(active_pane=FakePane(10, "bash"), hit_pane=FakePane(11, "split"))
        m2 = FakeManager(active_pane=FakePane(20, "bash"), hit_pane=FakePane(21, "split"))
        self._install_kitty_fast(
            1,
            (0, 0, 1000, 1000),
            os_titles={1: "nixos — ~/dev/nixos", 2: "nixos — ~/dev/nixos"},
        )
        out = self.mod.handle_result(
            ["select_pane.py", "0.5", "0.5", "nixos — ~/dev/nixos"],
            None,
            None,
            FakeBoss({1: m1, 2: m2}),
        )
        self.assertEqual(out, "")
        self.assertEqual(m1.active_tab.activated, [])
        self.assertEqual(m2.active_tab.activated, [])

    def test_cross_source_caption_collision_fails_closed(self):
        # Issue #97: if one window exposes caption via get_os_window_title and
        # another has empty OS title with matching active.title, both show the
        # same KWin caption and must be treated as ambiguous.
        m1 = FakeManager(active_pane=FakePane(10, "bash"), hit_pane=FakePane(11, "split"))
        m2 = FakeManager(active_pane=FakePane(20, "shared-caption"), hit_pane=FakePane(21, "split"))
        self._install_kitty_fast(
            1,
            (0, 0, 1000, 1000),
            os_titles={1: "shared-caption", 2: ""},
        )
        out = self.mod.handle_result(
            ["select_pane.py", "0.5", "0.5", "shared-caption"],
            None,
            None,
            FakeBoss({1: m1, 2: m2}),
        )
        self.assertEqual(out, "")
        self.assertEqual(m1.active_tab.activated, [])
        self.assertEqual(m2.active_tab.activated, [])

    def test_pane_title_fallback_only_applies_when_os_title_is_empty(self):
        # Issue #97: if get_os_window_title() is non-empty, active.title must
        # not match against VOXTYPE_TARGET_TITLE.
        m1 = FakeManager(active_pane=FakePane(10, "clud -c"), hit_pane=FakePane(11, "split"))
        self._install_kitty_fast(
            1,
            (0, 0, 1000, 1000),
            os_titles={1: "nixos · clud -c — ~/dev/nixos"},
        )
        out = self.mod.handle_result(
            ["select_pane.py", "0.5", "0.5", "clud -c"],
            None,
            None,
            FakeBoss({1: m1}),
        )
        self.assertEqual(out, "")
        self.assertEqual(m1.active_tab.activated, [])

    def test_recall_selects_pane_in_matching_os_window_without_os_switch(self):
        # Issue #97: same-OS-window recall activates tab/pane inside that OS
        # window without invoking focus_os_window or boss.set_active_window.
        p10 = FakePane(10, "other")
        p20 = FakePane(20, "tab1")
        p21 = FakePane(21, "tab2-left")
        p22 = FakePane(22, "tab2-right")
        tab1 = FakeTab(p20, windows=[p20])
        tab2 = FakeTab(p21, windows=[p21, p22])
        m1 = FakeManager(active_pane=p10, hit_pane=p10)
        m2 = FakeManager(active_pane=p20, hit_pane=p20, tabs=[tab1, tab2])
        boss = FakeBoss({1: m1, 2: m2})
        self._install_kitty_fast(
            1,
            (0, 0, 1000, 1000),
            os_titles={1: "other — ~/other", 2: "nixos · clud — ~/dev/nixos"},
        )
        out = self.mod.handle_result(
            ["select_pane.py", "recall", "22", "nixos · clud — ~/dev/nixos"],
            None,
            None,
            boss,
        )
        self.assertEqual(out, "")
        self.assertEqual(m2.activated_tabs, [tab2])
        self.assertEqual(tab2.activated, [22])
        self.assertEqual(m1.active_tab.activated, [])
        self.assertEqual(boss.set_active_window_calls, [])

    def test_recall_rejects_cross_os_window_pane_id(self):
        # Issue #97: recalling a pane belonging to another OS window must be a
        # clean no-op (never mutate the other OS window or switch OS windows).
        p10 = FakePane(10, "win1")
        p20 = FakePane(20, "win2-left")
        p21 = FakePane(21, "win2-right")
        m1 = FakeManager(active_pane=p10, hit_pane=p10)
        m2 = FakeManager(active_pane=p20, hit_pane=p21, windows=[p20, p21])
        boss = FakeBoss({1: m1, 2: m2})
        self._install_kitty_fast(
            1,
            (0, 0, 1000, 1000),
            os_titles={1: "win1 — ~/w1", 2: "win2 — ~/w2"},
        )
        # Explicit target title is win1, pane 21 belongs to win2 -> rejected.
        out1 = self.mod.handle_result(["select_pane.py", "recall", "21", "win1 — ~/w1"], None, None, boss)
        self.assertEqual(out1, "")
        self.assertEqual(m2.active_tab.activated, [])
        self.assertEqual(boss.set_active_window_calls, [])

        # Empty target title falls back to focused OS window 1, pane 21 belongs to win2 -> rejected.
        out2 = self.mod.handle_result(["select_pane.py", "recall", "21", ""], None, None, boss)
        self.assertEqual(out2, "")
        self.assertEqual(m2.active_tab.activated, [])
        self.assertEqual(boss.set_active_window_calls, [])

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

    def test_recall_invokes_select_pane_kitten_and_propagates_failure(self):
        # Issue #97: recall must go through select_pane.py (never focus-window,
        # which sets switch_os_window_if_needed=True inside Kitty).
        res, argv = self._run_sh(
            "recall",
            {
                "VOXTYPE_TARGET_CLASS": "kitty",
                "VOXTYPE_TARGET_PID": "5173",
                "VOXTYPE_SUBTARGET": "42",
                "VOXTYPE_TARGET_TITLE": "nixos · clud — ~/dev/nixos",
            },
            fake_rc=0,
            fake_stdout="",
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(
            argv,
            [
                "@",
                "--to",
                "unix:@kitty-5173",
                "kitten",
                str(SELECT_PANE),
                "recall",
                "42",
                "nixos · clud — ~/dev/nixos",
            ],
        )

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


class TestVoxtypeKittyPaneC(unittest.TestCase):
    def test_recall_uses_kitten_frame_not_focus_window(self):
        cc = shutil.which("cc") or shutil.which("gcc")
        if not cc:
            self.skipTest("no C compiler on PATH")
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "voxtype-kitty-pane"
            build = subprocess.run(
                [cc, "-O2", "-Wall", "-Wextra", "-Werror", str(KITTY_PANE_C), "-o", str(exe)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(build.returncode, 0, build.stderr)

            sname = f"kitty-vox-ut-{os.getpid()}"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind("\0" + sname)
            srv.listen(4)
            frames = []

            def serve():
                for _ in range(2):
                    conn, _ = srv.accept()
                    buf = b""
                    while not buf.endswith(b"\x1b\\"):
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    frames.append(json.loads(buf[len(b"\x1bP@kitty-cmd"):-2].decode()))
                    conn.sendall(b'\x1bP@kitty-cmd{"ok": true, "data": ""}\x1b\\')
                    conn.close()

            th = threading.Thread(target=serve)
            th.start()
            env = {
                **os.environ,
                "VOXTYPE_TARGET_CLASS": "kitty",
                "VOXTYPE_TARGET_PID": "5599",
                "VOXTYPE_KITTY_SOCK": "@" + sname,
                "VOXTYPE_SELECT_PANE_PY": str(SELECT_PANE),
                "VOXTYPE_SUBTARGET": "42",
                "VOXTYPE_TARGET_TITLE": "nixos · clud — ~/dev/nixos",
            }
            r1 = subprocess.run([str(exe), "recall"], env=env, capture_output=True, text=True)
            r2 = subprocess.run(
                [str(exe), "recall"],
                env={**env, "VOXTYPE_TARGET_TITLE": ""},
                capture_output=True,
                text=True,
            )
            th.join()
            srv.close()

            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(frames[0]["cmd"], "kitten")
            self.assertEqual(frames[0]["payload"]["kitten"], str(SELECT_PANE))
            self.assertEqual(frames[0]["payload"]["args"], ["recall", "42", "nixos · clud — ~/dev/nixos"])
            self.assertEqual(frames[1]["cmd"], "kitten")
            self.assertEqual(frames[1]["payload"]["args"], ["recall", "42", ""])


if __name__ == "__main__":
    unittest.main()
