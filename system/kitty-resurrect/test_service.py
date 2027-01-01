"""RED -> GREEN tests for system/kitty-resurrect/service.py (#103, #104, #105).

Runs against stubbed dbus / GLib modules so service logic is tested cleanly
inside the Nix build without a live D-Bus session or KWin instance.
"""
import importlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import cast
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)  # pyright: ignore[reportSysPathMutation]  # deliberate: service.py imports its siblings by bare name, as at runtime


def _json_object(text: str) -> dict[str, object]:
    """A JSON reply the test expects to be an object, as service.py's D-Bus methods return."""
    decoded = cast(object, json.loads(text))   # json.loads is Any; the shape is checked below
    assert isinstance(decoded, dict), decoded
    return cast(dict[str, object], decoded)


def _stub_attr(module: types.ModuleType, name: str, value: object) -> None:
    """Give a stub module one attribute. A ModuleType has no static slot for the
    names these stubs define, so they are attached by name."""
    setattr(module, name, value)


def _install_stubs():
    """Install minimal dbus + gi.repository stubs if not already present."""
    if "dbus" not in sys.modules:
        dbus_mod = types.ModuleType("dbus")
        dbus_service = types.ModuleType("dbus.service")
        dbus_mainloop = types.ModuleType("dbus.mainloop")
        dbus_glib = types.ModuleType("dbus.mainloop.glib")

        class DBusException(Exception):
            pass

        class BusName:
            def __init__(self, *a, **kw):
                pass

        class Object:
            def __init__(self, *a, **kw):
                pass

            def remove_from_connection(self):
                pass

        def method(*a, **kw):
            def dec(fn):
                return fn
            return dec

        _stub_attr(dbus_mod, "DBusException", DBusException)
        _stub_attr(dbus_mod, "SessionBus", mock.MagicMock)
        _stub_attr(dbus_mod, "Interface", mock.MagicMock)
        _stub_attr(dbus_mod, "service", dbus_service)
        _stub_attr(dbus_service, "BusName", BusName)
        _stub_attr(dbus_service, "Object", Object)
        _stub_attr(dbus_service, "method", method)
        _stub_attr(dbus_glib, "DBusGMainLoop", mock.MagicMock())

        sys.modules["dbus"] = dbus_mod
        sys.modules["dbus.service"] = dbus_service
        sys.modules["dbus.mainloop"] = dbus_mainloop
        sys.modules["dbus.mainloop.glib"] = dbus_glib

    if "gi" not in sys.modules:
        gi = types.ModuleType("gi")
        repo = types.ModuleType("gi.repository")

        class FakeGLib:
            PRIORITY_DEFAULT = 0

            @staticmethod
            def timeout_add_seconds(sec, fn, *args):
                return 1

            @staticmethod
            def timeout_add(ms, fn, *args):
                return 2

            @staticmethod
            def idle_add(fn, *args):
                return 3

            @staticmethod
            def source_remove(src_id):
                return True

        class FakeGLibUnix:
            @staticmethod
            def signal_add(*a, **kw):
                return 4

        _stub_attr(repo, "GLib", FakeGLib)
        _stub_attr(repo, "GLibUnix", FakeGLibUnix)
        _stub_attr(gi, "repository", repo)
        sys.modules["gi"] = gi
        sys.modules["gi.repository"] = repo


class ServiceTests(unittest.TestCase):
    def setUp(self):
        # setUp creates every attribute below before any test method runs.
        self.tmp = tempfile.TemporaryDirectory()  # pyright: ignore[reportUninitializedInstanceVariable]  # set in setUp, before each test
        self.root = Path(self.tmp.name)  # pyright: ignore[reportUninitializedInstanceVariable]  # set in setUp, before each test
        self.state = self.root / "state" / "kitty-resurrect"  # pyright: ignore[reportUninitializedInstanceVariable]  # set in setUp, before each test
        self.runtime = self.root / "runtime"  # pyright: ignore[reportUninitializedInstanceVariable]  # set in setUp, before each test
        self.state.mkdir(parents=True)
        self.runtime.mkdir(parents=True)
        os.environ["XDG_RUNTIME_DIR"] = str(self.runtime)
        os.environ["XDG_STATE_HOME"] = str(self.root / "state")
        _install_stubs()
        if "service" in sys.modules:
            del sys.modules["service"]
        import service as svc_mod
        self.svc_mod = svc_mod  # pyright: ignore[reportUninitializedInstanceVariable]  # each test swaps in a fresh service module after the stubs exist
        self.svc_mod.STATE = self.state
        self.svc_mod.RUNTIME = self.runtime
        self.svc_mod.GUARD = self.state / "guard.json"
        self.svc_mod.WATCHDOG = self.state / "watchdog.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _make_service(self):
        timers = []
        logs = []

        def fake_timeout_s(sec, fn, *args):
            tid = len(timers) + 1
            timers.append(("s", sec, fn, args))
            return tid

        def fake_timeout_ms(ms, fn, *args):
            tid = len(timers) + 1
            timers.append(("ms", ms, fn, args))
            return tid

        log_patch = mock.patch.object(self.svc_mod, "log",
                                      new=lambda *a: logs.append(" ".join(str(x) for x in a)))
        log_patch.start()
        self.addCleanup(log_patch.stop)
        with mock.patch.object(self.svc_mod.GLib, "timeout_add_seconds", side_effect=fake_timeout_s), \
             mock.patch.object(self.svc_mod.GLib, "timeout_add", side_effect=fake_timeout_ms), \
             mock.patch.object(self.svc_mod, "session_token", return_value="boot:1"):
            svc = self.svc_mod.Service(mock.MagicMock())
        svc.outputs = [{"name": "HDMI-A-1", "width": 2560, "height": 1440}]
        svc.outputs_changed = 0.0
        return svc, timers, logs

    def _write_dead_kitty(self, pid=999999, windows=None):
        if windows is None:
            unser = json.dumps({"id": 1, "cmd_at_shell_startup": "clud --antigravity --resurrect-token tok-1"})
            windows = [
                {
                    "id": 1,
                    "title": "fastled · clud — ~/dev/fastled",
                    "session": f"new_tab\ncd /home/niteris/dev/fastled\nlaunch 'kitty-unserialize-data={unser}' --var=clud_resurrect=tok-1\n",
                },
                {
                    "id": 2,
                    "title": "~",
                    "session": "new_tab\ncd /home/niteris\nlaunch 'kitty-unserialize-data={\"id\": 2}'\n",
                },
            ]
        path = self.state / f"kitty-{pid}.json"
        path.write_text(json.dumps({"pid": pid, "time": 1798478000.0, "windows": windows}))
        return path

    def test_rematch_self_heals_unloaded_kwin_script(self):
        svc, _timers, logs = self._make_service()
        reloaded = []
        svc.load_script = lambda: reloaded.append(True)
        svc.kwin_script_loaded = lambda: False
        with mock.patch.object(self.svc_mod, "session_active", return_value=True):
            svc.rematch()
        self.assertEqual(len(reloaded), 1, "must reload unloaded KWin script")
        self.assertTrue(any("unloaded" in m.lower() for m in logs), logs)

    def test_readiness_wait_does_not_burn_attempt_cap(self):
        svc, timers, logs = self._make_service()
        self._write_dead_kitty()
        svc.kwin_script_loaded = lambda: True
        svc.kwin_virtual_desktops = lambda: [{"id": "Desktop_1", "name": "Main"}]
        svc.plasmashell_ready = lambda: False
        svc.plasma_manager_running = lambda: True

        with mock.patch.object(self.svc_mod, "session_active", return_value=True), \
             mock.patch.object(self.svc_mod, "kitty_alive", return_value=False), \
             mock.patch.object(self.svc_mod.GLib, "timeout_add_seconds", side_effect=lambda s, f, *a: timers.append(("s", s, f, a)) or len(timers)):
            svc.attempt()
            svc.attempt()
            svc.attempt()
        self.assertEqual(len(svc.ledger.attempts), 0, "waiting for KDE readiness must not burn breaker attempts")
        self.assertTrue(any("plasma-manager-running" in m for m in logs), logs)

    def test_missing_placement_file_never_reports_ok_all_claimed_when_unplaced(self):
        svc, timers, logs = self._make_service()
        target = self._write_dead_kitty()
        svc.kwin_virtual_desktops = lambda: [{"id": "Desktop_5", "name": "FastLED"}]
        svc.fetch_clud_hints = lambda: {}
        finish_cbs = []

        def cap_ms(ms, fn, *a):
            finish_cbs.append(fn)
            return len(finish_cbs)

        with mock.patch.object(self.svc_mod, "kitty_alive", return_value=False), \
             mock.patch.object(self.svc_mod, "session_env", return_value={}), \
             mock.patch.object(self.svc_mod, "session_active", return_value=True), \
             mock.patch.object(self.svc_mod.subprocess, "Popen"), \
             mock.patch.object(self.svc_mod.GLib, "timeout_add", side_effect=cap_ms):
            svc.ledger.start(1000.0)
            svc.restore(target, retire_after=True, attempt=1)
            # Claim both windows (window 1 resolved via cwd-map to Desktop_5; window 2 '~' is unplaced)
            tags = list(svc.pending.keys())
            self.assertEqual(len(tags), 2)
            p0 = _json_object(svc.Claim("{w0}", tags[0]))
            p1 = _json_object(svc.Claim("{w1}", tags[1]))
            self.assertEqual(p0.get("desktops"), ["Desktop_5"])
            self.assertEqual(p1, {})
            assert svc.pacer is not None, "the restore opened a pacer"
            svc.pacer.waiting.clear()   # all opened
            assert svc.finish_restore is not None, "the restore registered its finisher"
            svc.finish_restore()

        last = svc.ledger.attempts[-1]
        reason = last.get("reason")
        assert reason is not None, "the finished attempt records its reason"
        self.assertNotEqual(reason, "all-claimed", "must not report plain all-claimed when windows went unplaced")
        self.assertIn("unplaced=1", reason)
        self.assertEqual(last["outcome"], "degraded")

    def test_finish_unpins_unclaimed_tags(self):
        svc, _timers, _logs = self._make_service()
        target = self._write_dead_kitty()
        svc.kwin_virtual_desktops = lambda: [{"id": "Desktop_5", "name": "FastLED"}]
        svc.fetch_clud_hints = lambda: {}
        finish_cbs = []

        with mock.patch.object(self.svc_mod, "kitty_alive", return_value=False), \
             mock.patch.object(self.svc_mod, "session_env", return_value={}), \
             mock.patch.object(self.svc_mod, "session_active", return_value=True), \
             mock.patch.object(self.svc_mod.subprocess, "Popen"), \
             mock.patch.object(self.svc_mod.GLib, "timeout_add", side_effect=lambda ms, fn, *a: finish_cbs.append(fn) or 1):
            svc.ledger.start(1000.0)
            svc.restore(target, retire_after=True, attempt=1)
            tags = list(svc.pending.keys())
            # Nobody claims them -> timeout fires
            assert svc.pacer is not None, "the restore opened a pacer"
            svc.pacer.waiting.clear()   # all opened
            assert svc.finish_restore is not None, "the restore registered its finisher"
            svc.finish_restore()

        unpin_text = (self.runtime / "kitty-resurrect-unpin").read_text()
        for t in tags:
            self.assertIn(t, unpin_text)

    def test_status_reports_script_liveness_and_placement_health(self):
        svc, _timers, _logs = self._make_service()
        svc.kwin_script_loaded = lambda: True
        svc.kwin_virtual_desktops = lambda: [{"id": "Desktop_1", "name": "Main"}]
        status = _json_object(svc.Status())
        self.assertIn("script_loaded", status)
        self.assertTrue(status["script_loaded"])
        self.assertIn("virtual_desktops", status)
        self.assertEqual(status["virtual_desktops"], 1)
        self.assertIn("mapped_windows", status)


if __name__ == "__main__":
    unittest.main()
