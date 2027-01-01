import unittest

import pacing as pc


def run(pacer, takes, until=600.0, step=0.25):
    """Simulate; takes(tag) is how long a window needs, None = never shows."""
    now, starts, peak, due = 0.0, {}, 0, {}
    while now <= until:
        for tag in [t for t, at in due.items() if at <= now]:
            del due[tag]
            pacer.placed(tag)
        tag = pacer.next(now)
        if tag is not None:
            starts[tag] = now
            if takes(tag) is not None:
                due[tag] = now + takes(tag)
        peak = max(peak, len(due))
        if pacer.finished(now):
            return starts, peak, now
        now += step
    raise AssertionError("never finished")


class Pacing(unittest.TestCase):
    tags = [f"t{i}" for i in range(19)]

    def test_never_more_than_width_at_once_and_all_start(self):
        starts, peak, _ = run(pc.Pacer(self.tags), lambda t: 3.0)
        self.assertEqual(list(starts), self.tags)
        self.assertEqual(peak, pc.WIDTH)

    def test_starts_are_spaced_even_when_windows_are_instant(self):
        starts, _, end = run(pc.Pacer(self.tags), lambda t: 0.0)
        at = list(starts.values())
        self.assertTrue(all(b - a >= pc.GAP for a, b in zip(at, at[1:])))
        self.assertLess(end, 25)

    def test_stuck_windows_do_not_stop_the_rest(self):
        starts, _, _ = run(pc.Pacer(self.tags), lambda t: None if t in ("t0", "t1") else 1.0)
        self.assertEqual(len(starts), 19)
        self.assertLessEqual(starts["t2"], pc.SLOT_TIMEOUT + pc.GAP)

    def test_last_window_gets_its_full_claim_time(self):
        starts, _, end = run(pc.Pacer(self.tags), lambda t: None)
        self.assertGreaterEqual(end - starts["t18"], pc.CLAIM_TIMEOUT)

    def test_hold_delays_the_next_start(self):
        pacer = pc.Pacer(["a"])
        pacer.hold(10.0, 5.0)
        self.assertFalse(pacer.ready(14.9))
        self.assertEqual(pacer.next(15.0), "a")

    def test_nothing_to_restore_is_finished(self):
        self.assertTrue(pc.Pacer([]).finished(0.0))

    def test_visible_desktops_open_first(self):
        desks = {"a": ["d1"], "b": ["d2"], "c": [], "d": ["d2"]}
        self.assertEqual(pc.visible_first("abcd", desks.get, ["d2"]), ["b", "d", "a", "c"])


if __name__ == "__main__":
    unittest.main()
