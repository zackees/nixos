"""Open restored windows a few at a time instead of all at once.

Every window starts a login shell and usually an agent, so a restore of 19 was
19 of each in the same instant. At most WIDTH windows are on their way at any
moment, and starts are GAP seconds apart. A window that never shows up gives
its slot back after SLOT_TIMEOUT, so it delays the rest but cannot stop them.

Pure Python, no clock and no D-Bus; tested in test_pacing.py.
"""
WIDTH = 2
GAP = 1.0             # s between two starts
SLOT_TIMEOUT = 15.0   # s a window may hold its slot
CLAIM_TIMEOUT = 60.0  # s from its own start until a window counts as missing


def visible_first(tags, desktops_of, current):
    """Windows on a desktop that is showing first; otherwise order is kept."""
    return sorted(tags, key=lambda t: not set(desktops_of(t)) & set(current))


class Pacer:
    def __init__(self, tags, width=WIDTH, gap=GAP, slot_timeout=SLOT_TIMEOUT,
                 claim_timeout=CLAIM_TIMEOUT):
        self.waiting = list(tags)
        self.width, self.gap = width, gap
        self.slot_timeout, self.claim_timeout = slot_timeout, claim_timeout
        self.started = {}   # tag -> when, until placed
        self.last = None

    def ready(self, now):
        """May another window start now?"""
        busy = sum(now - t < self.slot_timeout for t in self.started.values())
        return bool(self.waiting) and busy < self.width and \
            (self.last is None or now - self.last >= self.gap)

    def hold(self, now, seconds):
        """Start nothing for a while: the desktop is not fit for it."""
        self.last = now + seconds - self.gap

    def next(self, now):
        """The tag to start now, or None. Call it from a timer."""
        if not self.ready(now):
            return None
        tag = self.waiting.pop(0)
        self.started[tag] = self.last = now
        return tag

    def placed(self, tag):
        self.started.pop(tag, None)

    def finished(self, now):
        """Nothing left to start, and every window is placed or overdue."""
        return not self.waiting and all(
            now - t >= self.claim_timeout for t in self.started.values())
