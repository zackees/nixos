"""Unit tests for kitty-resurrect service unpinning on timeout/abort (zackees/nixos#99)."""
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock


def _import_service(runtime_dir: Path, state_dir: Path):
    # Stub dbus/gi only when running outside launchOriginPython.
    if "dbus" not in sys.modules:
        try:
            import dbus  # noqa: F401
        except ImportError:
            dbus_mod = types.ModuleType("dbus")
            dbus_service = types.ModuleType("dbus.service")

            class _Obj:
                def __init__(self, *a, **kw):
                    pass

            dbus_service.Object = _Obj
            dbus_service.BusName = lambda *a, **kw: None
            dbus_service.method = lambda *a, **kw: (lambda fn: fn)
            dbus_ml = types.ModuleType("dbus.mainloop")
            dbus_glib = types.ModuleType("dbus.mainloop.glib")
            dbus_glib.DBusGMainLoop = lambda *a, **kw: None
            dbus_mod.service = dbus_service
            sys.modules["dbus"] = dbus_mod
            sys.modules["dbus.service"] = dbus_service
            sys.modules["dbus.mainloop"] = dbus_ml
            sys.modules["dbus.mainloop.glib"] = dbus_glib

    if "gi.repository" not in sys.modules:
        try:
            from gi.repository import GLib  # noqa: F401
        except ImportError:
            gi = types.ModuleType("gi")
            repo = types.ModuleType("gi.repository")
            glib = types.SimpleNamespace(
                timeout_add=lambda ms, fn, *a: 1,
                timeout_add_seconds=lambda s, fn, *a: 1,
                idle_add=lambda fn, *a: 1,
                source_remove=lambda tid: True,
                PRIORITY_DEFAULT=0,
            )
            repo.GLib = glib
            repo.GLibUnix = types.SimpleNamespace(signal_add=lambda *a: 1)
            gi.repository = repo
            sys.modules["gi"] = gi
            sys.modules["gi.repository"] = repo

    old_runtime = os.environ.get("XDG_RUNTIME_DIR")
    old_state = os.environ.get("XDG_STATE_HOME")
    os.environ["XDG_RUNTIME_DIR"] = str(runtime_dir)
    os.environ["XDG_STATE_HOME"] = str(state_dir)
    try:
        if "service" in sys.modules:
            del sys.modules["service"]
        mod = importlib.import_module("service")
    finally:
        if old_runtime is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = old_runtime
        if old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = old_state
    return mod


class ServiceUnpinOnFinishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.runtime = self.root / "runtime"
        self.state = self.root / "state"
        self.runtime.mkdir()
        self.state.mkdir()
        self.mod = _import_service(self.runtime, self.state)
        self.mod.RUNTIME = self.runtime
        self.mod.STATE = self.state / "kitty-resurrect"
        self.mod.GUARD = self.mod.STATE / "guard.json"
        self.mod.WATCHDOG = self.mod.STATE / "watchdog.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _make_bare_service(self):
        svc = self.mod.Service.__new__(self.mod.Service)
        svc.windows = []
        svc.mapping = {}
        svc.pending = {}
        svc.in_flight = set()
        svc.placed = set()
        svc.claimed = 0
        svc.restoring = False
        svc.closed_timer = None
        svc.finish_timer = None
        svc.attempt_timer = None
        svc.off_reason = None
        svc.unload_script = lambda: None
        svc.load_script = lambda: None
        svc.ledger = self.mod.sg.Ledger(self.mod.GUARD, log=lambda *a: None)
        return svc

    def test_finish_writes_all_unclaimed_pending_tags_to_unpin_file(self):
        svc = self._make_bare_service()
        target = self.mod.STATE / "kitty-999.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({
            "pid": 999,
            "time": 1_800_000_000,
            "windows": [
                {"id": 1, "title": "w1", "session": "launch\n"},
                {"id": 2, "title": "w2", "session": "launch\n"},
            ],
        }))

        scheduled = []
        with (
            mock.patch.object(self.mod.subprocess, "Popen"),
            mock.patch.object(self.mod, "session_env", return_value={}),
            mock.patch.object(self.mod.GLib, "timeout_add", side_effect=lambda ms, fn, *a: scheduled.append(fn) or 1),
        ):
            svc.restore(target, retire_after=False, attempt=None)

        self.assertEqual(len(svc.pending), 2)
        expected_tags = set(svc.pending.keys())
        self.assertEqual(len(scheduled), 1)

        # Simulate CLAIM_TIMEOUT_MS firing with both tags still unclaimed.
        with mock.patch.object(self.mod.subprocess, "Popen"):
            scheduled[0]()

        self.assertFalse(svc.restoring)
        self.assertEqual(svc.pending, {})
        unpin_file = self.runtime / "kitty-resurrect-unpin"
        self.assertTrue(unpin_file.exists(), "finish() must write kitty-resurrect-unpin for unclaimed tags")
        written = set(unpin_file.read_text().split())
        self.assertTrue(expected_tags.issubset(written), (expected_tags, written))
        self.assertTrue(expected_tags.issubset(svc.placed))

    def test_off_unpins_pending_and_in_flight_tags_and_cancels_finish_timer(self):
        svc = self._make_bare_service()
        svc.restoring = True
        svc.finish_timer = 77
        svc.pending = {"kitty-resurrect:1800000000:0": {"output": "DP-1"}}
        svc.in_flight = {
            "kitty-resurrect:1800000000:0",
            "kitty-resurrect:1800000000:1",  # already claimed, Placed() not yet called
        }
        removed = []
        with (
            mock.patch.dict(os.environ, {"KITTY_RESURRECT_DISABLE": "1"}),
            mock.patch.object(self.mod.GLib, "source_remove", side_effect=lambda tid: removed.append(tid) or True),
        ):
            self.assertTrue(svc.off())

        self.assertFalse(svc.restoring)
        self.assertEqual(svc.pending, {})
        self.assertEqual(svc.in_flight, set())
        self.assertIsNone(svc.finish_timer)
        self.assertEqual(removed, [77])
        unpin_file = self.runtime / "kitty-resurrect-unpin"
        self.assertTrue(unpin_file.exists())
        written = set(unpin_file.read_text().split())
        self.assertIn("kitty-resurrect:1800000000:0", written)
        self.assertIn("kitty-resurrect:1800000000:1", written)

    def test_finish_unpins_claimed_but_unplaced_tag(self):
        svc = self._make_bare_service()
        target = self.mod.STATE / "kitty-998.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({
            "pid": 998,
            "time": 1_800_000_000,
            "windows": [{"id": 1, "title": "w1", "session": "launch\n"}],
        }))

        scheduled = []
        with (
            mock.patch.object(self.mod.subprocess, "Popen"),
            mock.patch.object(self.mod, "session_env", return_value={}),
            mock.patch.object(self.mod.GLib, "timeout_add", side_effect=lambda ms, fn, *a: scheduled.append(fn) or 9),
        ):
            svc.restore(target, retire_after=False, attempt=None)

        tag = next(iter(svc.pending))
        # Claim pops tag from self.pending, while KWin has not called Placed(tag) yet.
        self.assertEqual(svc.Claim("{w1}", tag), "{}")
        self.assertEqual(svc.pending, {})
        self.assertIn(tag, svc.in_flight)

        with mock.patch.object(self.mod.subprocess, "Popen"):
            scheduled[0]()

        self.assertEqual(svc.in_flight, set())
        self.assertIsNone(svc.finish_timer)
        unpin_file = self.runtime / "kitty-resurrect-unpin"
        self.assertTrue(unpin_file.exists())
        self.assertIn(tag, unpin_file.read_text().split())


if __name__ == "__main__":
    unittest.main()
