"""Places survive bad boots: the 2026-12-31 incident, replayed.

That boot's KWin script never ran, so no restored window was placed; all 16
piled up on one desktop, the pile was recorded as their places, and every boot
after restored the pile. A `Machine` here goes through whole boots against the
real service with a fake KWin and kitty.
"""
import json
import unittest
from unittest import mock

import journal as jn
import pacing as pc
import placement as pl
import test_service as ts

MAIN = {"make": "Dell", "model": "U3223QE", "serial": "M1", "x": 1463, "y": 0, "width": 2560, "height": 1440}
# The two side monitors report identical EDIDs; scale makes their sizes differ.
LEFT = {"make": "LG", "model": "27UK", "serial": "0", "x": 0, "y": 0, "width": 1463, "height": 823}
LOW = {"make": "LG", "model": "27UK", "serial": "0", "x": 150, "y": 823, "width": 1313, "height": 738}


def screens(**ports):
    return [{"name": n.replace("_", "-"), **s} for n, s in ports.items()]


HOME = screens(HDMI_A_1=MAIN, DP_2=LOW, DP_3=LEFT)
DESKTOPS = [{"id": f"d{i}", "name": n} for i, n in enumerate(["Main", "FastLED", "Clud", "Tax"])]
WANTED = {"tok-a": ("HDMI-A-1", "d1"), "tok-b": ("DP-2", "d2"), "tok-c": ("DP-3", "d3")}


def window(os_id, token, tag=None):
    var = f" --var=kitty_resurrected={tag}" if tag else ""
    return {"id": os_id, "title": "~ · clud", "session":
            f"new_tab\ncd /home/niteris/dev/x\nlaunch --var=clud_resurrect={token}{var}\n"}


class MatchOutput(unittest.TestCase):
    def test_same_monitor_on_another_port(self):
        place = {"output": "HDMI-A-1", "screen": MAIN}
        self.assertEqual(pl.match_output(place, screens(DP_4=MAIN))["name"], "DP-4")

    def test_identical_twins_are_told_apart_by_position_not_port(self):
        swapped = screens(HDMI_A_1=MAIN, DP_2=LEFT, DP_3=LOW)
        self.assertEqual(pl.match_output({"output": "DP-2", "screen": LOW}, swapped)["name"], "DP-3")

    def test_twins_laid_out_in_a_row_are_told_apart_by_size(self):
        row = screens(HDMI_A_1=MAIN, DP_1={**LOW, "x": 4023, "y": 0}, DP_3={**LEFT, "x": 5336})
        self.assertEqual(pl.match_output({"output": "DP-2", "screen": LOW}, row)["name"], "DP-1")

    def test_a_different_monitor_on_the_port_is_not_a_match(self):
        self.assertIsNone(pl.match_output({"output": "DP-2", "screen": LOW}, screens(DP_2=MAIN)))

    def test_place_saved_before_screens_were_recorded_goes_by_name(self):
        self.assertEqual(pl.match_output({"output": "DP-2"}, HOME)["name"], "DP-2")

    def test_position_follows_the_monitor(self):
        place = {"output": "HDMI-A-1", "screen": MAIN, "x": 1563, "y": 50, "desktops": ["d1"]}
        out = pl.for_outputs(place, screens(DP_4={**MAIN, "x": 0}))
        self.assertEqual((out["output"], out["x"], out["y"]), ("DP-4", 100, 50))

    def test_missing_monitor_still_gives_the_desktop(self):
        place = {"output": "DP-2", "screen": LOW, "x": 1, "y": 1, "desktops": ["d2"]}
        self.assertEqual(pl.for_outputs(place, screens(DP_4=MAIN)), {"desktops": ["d2"]})


class Machine(ts.ServiceTests):
    """ServiceTests' stubs and temp dirs; its own tests are switched off."""

    def setUp(self):
        super().setUp()
        self.alive = set()
        self.clock = 1000.0
        self.login = 0
        self.launched = []
        patches = [
            mock.patch.object(self.svc_mod, "kitty_alive", side_effect=lambda pid: pid in self.alive),
            mock.patch.object(self.svc_mod, "session_env", return_value={}),
            mock.patch.object(self.svc_mod, "session_active", return_value=True),
            mock.patch.object(self.svc_mod, "session_token", side_effect=lambda: f"boot{self.login}:1"),
            mock.patch.object(self.svc_mod.subprocess, "Popen"),
            mock.patch.object(self.svc_mod.time, "monotonic", side_effect=lambda: self.clock),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def boot(self, outputs, pid):
        self.alive, self.pid, self.login = {pid}, pid, self.login + 1
        svc = self.svc_mod.Service(mock.MagicMock())
        svc.fetch_clud_hints = lambda: {}
        svc.kwin_virtual_desktops = lambda: DESKTOPS
        svc._queue_clud_hint_sync = lambda updates: None
        svc.Outputs(json.dumps(outputs))
        self.clock += 30
        self.svc, self.kwin = svc, {}
        return svc

    def snapshot(self, windows):
        (self.state / f"kitty-{self.pid}.json").write_text(
            json.dumps({"pid": self.pid, "time": self.clock, "windows": windows}))

    def show(self, wid, os_id, output, desktop, outputs=HOME, gestures=0, **kw):
        s = next(o for o in outputs if o["name"] == output)
        self.kwin[wid] = {"id": wid, "pid": self.pid, "caption": "~ · clud", "output": output,
                          "desktops": [desktop], "x": s["x"] + 10, "y": s["y"] + 10,
                          "width": 800, "height": 600, "gestures": gestures, **{"seq": os_id, **kw}}

    def update(self):
        self.svc.Update(json.dumps(list(self.kwin.values())))

    def places(self, pid=None):
        return json.loads((self.state / f"placement-{pid or self.pid}.json").read_text())

    def good_session(self):
        self.boot(HOME, 100)
        self.snapshot([window(i, t) for i, t in enumerate(WANTED, 1)])
        for i, (output, desktop) in enumerate(WANTED.values(), 1):
            self.show(f"w{i}", i, output, desktop)
        self.update()
        self.check_places()

    def restore(self, outputs, pid, claim, shown=None):
        """Boot and restore; the fake KWin claims and obeys, or does neither
        and leaves every window on the first desktop of the main screen."""
        svc = self.boot(outputs, pid)
        target = svc.newest_dead()
        svc.restore(target, retire_after=True)
        tags = list(svc.pending)
        self.open_windows(shown)
        main = outputs[0]["name"]
        opened = tags[:shown]
        toks = [pl.extract_window_meta(e["window"])["tokens"][0]
                for e in list(svc.journal.pending.values())][:shown]
        replies = [json.loads(svc.Claim(f"w{i}", t)) if claim else {} for i, t in enumerate(opened, 1)]
        self.snapshot([window(i, tok, tag) for i, (tok, tag) in enumerate(zip(toks, opened), 1)])
        for i, reply in enumerate(replies, 1):
            self.show(f"w{i}", i, main, "d0", outputs)
        self.update()
        for i, reply in enumerate(replies, 1):
            if reply:
                self.show(f"w{i}", i, reply.get("output", main), reply["desktops"][0], outputs)
        self.update()
        return svc

    def open_windows(self, count=None):
        """Let time pass until `count` windows (all by default) are started."""
        pacer, finish = self.svc.pacer, self.svc.finish_restore
        total = len(pacer.waiting) + len(pacer.started)
        while pacer.waiting and (count is None or total - len(pacer.waiting) < count):
            self.clock += pc.SLOT_TIMEOUT
            self.svc.pace(pacer, mock.MagicMock(), finish)

    def restart_service(self):
        """The service alone restarts: same login, same kitty, same windows."""
        login, kwin, alive = self.login, self.kwin, set(self.alive)
        self.login -= 1
        svc = self.boot(HOME, self.pid)
        self.assertEqual(self.login, login)
        self.kwin, self.alive = kwin, alive
        return svc

    def kitties_started(self):
        return sum("systemd-run" in c.args[0] for c in self.svc_mod.subprocess.Popen.call_args_list)

    def finish(self):
        self.svc.finish_restore()

    def check_places(self, ports=None):
        got = {}
        state = json.loads((self.state / f"kitty-{self.pid}.json").read_text())
        for k in state["windows"]:
            p = self.places()[str(k["id"])]
            got[pl.extract_window_meta(k)["tokens"][0]] = (p["output"], p["desktops"][0])
        want = {t: ((ports or {}).get(o, o), d) for t, (o, d) in WANTED.items()}
        self.assertEqual(got, want)

    def test_repeated_reboots_keep_every_window_in_place(self):
        self.good_session()
        for pid in range(200, 206):
            self.restore(HOME, pid, claim=True)
            self.check_places()

    def test_a_boot_where_nothing_was_placed_does_not_poison_the_next(self):
        self.good_session()
        self.restore(HOME, 200, claim=False)
        self.finish()
        for _ in range(5):
            self.svc.rematch()
        self.check_places()            # still where they belong, not the pile
        self.restore(HOME, 300, claim=True)
        self.check_places()
        # The cross-boot fallback index was not poisoned either.
        self.assertEqual(self.svc.durable.by_token["tok-b"]["output"], "DP-2")

    def test_unclaimed_windows_are_sent_home_in_the_same_session(self):
        self.good_session()
        svc = self.restore(HOME, 200, claim=False)
        self.finish()
        got = []
        svc.Orders(lambda payload: got.append(json.loads(payload)), None)
        svc.rematch()
        self.assertEqual({o["id"]: (o["place"]["output"], o["place"]["desktops"][0]) for o in got[0]},
                         {"w1": ("HDMI-A-1", "d1"), "w2": ("DP-2", "d2"), "w3": ("DP-3", "d3")})
        for o in got[0]:
            self.show(o["id"], int(o["id"][1]), o["place"]["output"], o["place"]["desktops"][0])
        self.update()
        self.assertEqual(svc.held, set())

    def test_a_minimized_window_goes_home_when_it_is_shown(self):
        self.good_session()
        svc = self.restore(HOME, 200, claim=False)
        self.finish()
        self.kwin["w2"]["minimized"] = True
        self.update()
        for _ in range(self.svc_mod.MAX_ORDERS + 2):
            svc.orders = []
            svc.plan_orders()
            self.assertNotIn("w2", [o["id"] for o in svc.orders])
        self.check_places()
        svc.orders = []
        self.kwin["w2"] = {**self.kwin["w2"], "minimized": False}
        self.update()
        self.assertEqual([(o["id"], o["place"]["output"]) for o in svc.orders], [("w2", "DP-2")])

    def test_orders_to_one_window_are_bounded(self):
        self.good_session()
        svc = self.restore(HOME, 200, claim=False)
        self.finish()
        sent = 0
        for _ in range(20):
            svc.orders = []
            svc.plan_orders()
            sent += bool(svc.orders)
        self.assertEqual(sent, self.svc_mod.MAX_ORDERS)

    def test_boots_with_one_monitor_on_a_renamed_port(self):
        """Dec 31 itself: only the main monitor lit, as DP-4."""
        self.good_session()
        alone = screens(DP_4={**MAIN, "x": 0})
        for pid in (200, 300):
            self.restore(alone, pid, claim=True)
            self.finish()
            self.svc.rematch()
        self.assertEqual(self.places()["1"]["output"], "DP-4")   # the same monitor
        self.assertEqual(self.kwin["w2"]["desktops"], ["d2"])    # right desktop meanwhile
        self.restore(HOME, 400, claim=True)
        self.check_places()

    def test_monitor_returning_brings_its_windows_back(self):
        self.good_session()
        gone = screens(HDMI_A_1=MAIN)
        self.svc.Outputs(json.dumps(gone))
        for wid, i in (("w2", 2), ("w3", 3)):
            self.show(wid, i, "HDMI-A-1", WANTED[f"tok-{'abc'[i - 1]}"][1])
        self.update()
        self.clock += 600
        self.svc.rematch()
        self.check_places()
        self.svc.Outputs(json.dumps(HOME))
        self.clock += 60
        self.svc.plan_orders()
        self.assertEqual({o["id"]: o["place"]["output"] for o in self.svc.orders},
                         {"w2": "DP-2", "w3": "DP-3"})

    def test_the_users_own_move_wins(self):
        self.good_session()
        self.restore(HOME, 200, claim=False)
        self.finish()
        self.show("w1", 1, "DP-3", "d2", gestures=1)
        self.update()
        self.assertEqual((self.places()["1"]["output"], self.places()["1"]["desktops"]), ("DP-3", ["d2"]))
        self.assertNotIn((200, 1), self.svc.held)

    def test_shutdown_during_a_restore_loses_no_window(self):
        self.good_session()
        self.restore(HOME, 200, claim=True, shown=1)      # down after one window
        self.assertEqual(len(self.svc.journal.pending), 2)
        self.restore(HOME, 300, claim=True)
        self.check_places()
        self.assertEqual(self.svc.journal.pending, {})

    def test_shutdown_before_kitty_saved_anything(self):
        self.good_session()
        svc = self.boot(HOME, 200)
        svc.restore(svc.newest_dead(), retire_after=True)  # down at once
        svc = self.boot(HOME, 300)
        self.assertIsNone(svc.newest_dead())
        self.assertTrue(svc.lost_restore())
        self.restore(HOME, 300, claim=True)
        self.check_places()

    def test_a_window_that_never_opens_is_given_up_on(self):
        self.good_session()
        for pid in range(200, 200 + jn.MAX_TRIES):
            svc = self.boot(HOME, pid)
            svc.restore(svc.newest_dead(), retire_after=True)
            self.open_windows()
        self.boot(HOME, 900)
        self.assertFalse(self.svc.lost_restore())

    def test_windows_open_one_after_another(self):
        self.good_session()
        svc = self.boot(HOME, 200)
        svc.restore(svc.newest_dead(), retire_after=True)
        pacer, finish = svc.pacer, svc.finish_restore
        self.assertEqual(self.kitties_started(), 1)
        svc.pace(pacer, {}, finish)                  # too soon
        self.assertEqual(self.kitties_started(), 1)
        for _ in range(5):                           # two on their way: full
            self.clock += pc.GAP
            svc.pace(pacer, mock.MagicMock(), finish)
        self.assertEqual(self.kitties_started(), pc.WIDTH)
        first = next(iter(pacer.started))
        svc.Claim("w1", first)
        svc.Placed(first)                            # one in place: the next
        svc.pace(pacer, mock.MagicMock(), finish)
        self.assertEqual(self.kitties_started(), 3)

    def test_waiting_for_a_turn_costs_no_try(self):
        self.good_session()
        for pid in range(200, 200 + 2 * jn.MAX_TRIES):
            svc = self.boot(HOME, pid)
            svc.restore(svc.newest_dead(), retire_after=True)   # one opens, then down
        self.assertEqual(sorted(e["tries"] for e in svc.journal.pending.values())[0], 0)

    def test_service_restart_opens_only_what_was_not_started(self):
        self.good_session()
        svc = self.boot(HOME, 200)
        svc.restore(svc.newest_dead(), retire_after=True)
        started = next(iter(svc.pacer.started))
        svc = self.restart_service()
        self.assertTrue(svc.lost_restore())
        svc.restore(None, retire_after=True, attempt=1)
        self.assertEqual(len(svc.pending), 2)
        self.assertIn(started, svc.journal.intents)  # the late one keeps its place
        self.open_windows()
        self.assertEqual(self.kitties_started(), 3)
        self.assertFalse(self.restart_service().lost_restore())

    def test_kill_switch_stops_the_queue_and_keeps_the_rest(self):
        self.good_session()
        svc = self.boot(HOME, 200)
        svc.restore(svc.newest_dead(), retire_after=True)
        pacer, finish = svc.pacer, svc.finish_restore
        with mock.patch.object(svc, "off", return_value=True):
            self.assertFalse(svc.pace(pacer, {}, finish))
        self.assertFalse(svc.restoring)
        self.assertEqual(svc.last_restore_stats["outcome"], "stopped")
        self.assertEqual(self.kitties_started(), 1)
        self.assertEqual(len(svc.journal.unopened()), 2)
        self.assertTrue(svc.lost_restore())

    def test_kwin_restart_stops_the_queue(self):
        self.good_session()
        svc = self.boot(HOME, 200)
        svc.restore(svc.newest_dead(), retire_after=True)
        svc.kwin_restarted()
        self.assertFalse(svc.restoring)
        self.assertEqual(len(svc.journal.unopened()), 2)

    def test_queue_waits_while_the_session_is_inactive(self):
        self.good_session()
        svc = self.boot(HOME, 200)
        svc.restore(svc.newest_dead(), retire_after=True)
        pacer, finish = svc.pacer, svc.finish_restore
        with mock.patch.object(self.svc_mod, "session_active", return_value=False):
            self.clock += pc.SLOT_TIMEOUT
            self.assertTrue(svc.pace(pacer, {}, finish))
        self.assertEqual(self.kitties_started(), 1)
        self.open_windows()
        self.assertEqual(self.kitties_started(), 3)

    def test_service_restart_keeps_the_pairing(self):
        self.good_session()
        before = dict(self.svc.mapping)
        self.assertEqual(len(before), 3)
        self.boot(HOME, 100)
        self.assertEqual(self.svc.mapping, before)
        self.show("w1", 1, "DP-3", "d2", gestures=1)
        self.update()
        self.assertEqual(self.places()["1"]["desktops"], ["d2"])

    def test_windows_with_one_title_are_paired_by_where_they_are(self):
        self.good_session()
        (self.runtime / "kitty-resurrect-pairs.json").unlink()
        self.boot(HOME, 100)
        for i, (output, desktop) in enumerate(WANTED.values(), 1):
            self.show(f"w{i}", i, output, desktop, seq=-1)
        self.update()
        self.assertEqual(self.svc.mapping, {"w1": (100, 1), "w2": (100, 2), "w3": (100, 3)})

    def test_a_script_that_never_called_in_is_not_loaded(self):
        svc = self.boot(HOME, 100)
        scripting = mock.MagicMock()
        scripting.return_value.isScriptLoaded.return_value = True   # as KWin claimed
        p = mock.patch.object(self.svc_mod.dbus, "Interface", scripting)
        p.start()
        self.addCleanup(p.stop)
        self.assertFalse(svc.kwin_script_loaded())
        svc.Orders(lambda _payload: None, None)
        self.assertTrue(svc.kwin_script_loaded())
        svc.script_loading()
        self.assertFalse(svc.kwin_script_loaded())

    def test_arrange_moves_open_windows_to_a_saved_session(self):
        self.good_session()
        self.restore(HOME, 200, claim=True)
        for i in (1, 2, 3):
            self.show(f"w{i}", i, "HDMI-A-1", "d0", gestures=1)
        self.update()
        self.assertIn("3 open", self.svc.Arrange(str(self.state / "retired/kitty-100.json")))
        self.check_places()


for _name in dir(ts.ServiceTests):
    if _name.startswith("test_"):
        setattr(Machine, _name, None)

if __name__ == "__main__":
    unittest.main()
