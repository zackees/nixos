"""The restore in progress, on disk, so a shutdown in the middle loses nothing.

A restore retires the dead session before it launches anything. Without this,
a machine that went down again during the next minute came back with whatever
few windows kitty had saved by then, and with the places they had at that
moment. The journal keeps, per restore tag, the place each window is meant to
have and -- until the window shows up in a kitty snapshot -- the window itself,
so the next restore can add the ones that never made it.

Pure Python, no D-Bus; tested in test_journal.py.
"""
import json
import os
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict, cast

from placement import KittyWindow, Place

MAX_TRIES = 3   # a window that kills kitty must not come back forever


class PendingEntry(TypedDict):
    """A window of an unfinished restore, until kitty's own snapshot shows it."""
    window: KittyWindow
    place: NotRequired[Place | None]
    tries: NotRequired[int]
    launched: NotRequired[bool]


class JournalFile(TypedDict, total=False):
    """journal.json: the session a restore belongs to, and the windows it owes."""
    session: str | None
    intents: dict[str, Place | None]   # tag -> place or None
    pending: dict[str, PendingEntry]   # tag -> the window that has not shown up yet


class WorkItem(NamedTuple):
    """A window that never appeared, as Journal.unfinished() and unopened() give it."""
    window: KittyWindow
    place: Place | None
    tries: int


class BeginEntry(NamedTuple):
    """One window a restore is about to open, as Journal.begin() takes it."""
    tag: str
    window: KittyWindow
    place: Place | None
    tries: int


def parse_journal(text: str) -> JournalFile:  # pyrighter: edge
    """Decode journal.json. A top level that is not an object is an error."""
    decoded: object = json.loads(text)
    if not isinstance(decoded, dict):
        raise ValueError
    # Our own writer's format. Every read goes through .get(), so a missing key
    # is handled where it is read, as it always was.
    return cast(JournalFile, cast(object, decoded))


class Journal:
    def __init__(self, path: Path | str) -> None:
        self.path: Path = Path(path)
        try:
            data = parse_journal(self.path.read_text())
        except (OSError, ValueError):
            data = JournalFile()
        self.session: str | None = data.get("session")
        self.intents: dict[str, Place | None] = dict(data.get("intents") or {})   # tag -> place or None
        self.pending: dict[str, PendingEntry] = dict(data.get("pending") or {})   # tag -> {window, place, tries}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(".tmp-" + self.path.name)
        # 0600 like kitty's own snapshot: sessions carry command lines.
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            record: JournalFile = {"session": self.session, "intents": self.intents,
                                   "pending": self.pending}
            json.dump(record, f)
        os.replace(tmp, self.path)

    def unfinished(self) -> list[WorkItem]:
        """[(window, place, tries)] of windows that never appeared."""
        return self._work(self.pending.values())

    def unopened(self) -> list[WorkItem]:
        """The same, but only windows nothing was started for. Safe to open
        while the kitty of that restore is still running: none can be a
        window that is merely late."""
        return self._work(e for e in self.pending.values() if not e.get("launched", True))

    @staticmethod
    def _work(entries: Iterable[PendingEntry]) -> list[WorkItem]:
        return [WorkItem(e["window"], e.get("place"), e.get("tries", 1))
                for e in entries if e.get("tries", 1) < MAX_TRIES]

    def opened_tags(self) -> list[str]:
        return [t for t, e in self.pending.items() if e.get("launched", True)]

    def launched(self, tag: str) -> None:
        """This window is being started now; only that costs it a try."""
        e = self.pending.get(tag)
        if e:
            e.update(launched=True, tries=e.get("tries", 0) + 1)
            self.save()

    def begin(self, session: str | None, entries: Sequence[BeginEntry], keep: Iterable[str] = ()) -> None:
        """`entries`: [(tag, window, place, tries so far)]. `keep`: tags of an
        earlier restore's missing windows to leave in, because this one does
        not bring them back."""
        kept = {t: self.pending[t] for t in keep if t in self.pending}
        self.session = session
        self.intents = {tag: place for tag, _w, place, _t in entries}
        self.intents.update({tag: e.get("place") for tag, e in kept.items()})
        self.pending = {tag: PendingEntry(window=window, place=place, tries=tries, launched=False)
                        for tag, window, place, tries in entries}
        self.pending.update(kept)
        self.save()

    def seen(self, tags: Iterable[str]) -> None:
        """kitty's own snapshot has these windows now; it takes over."""
        found = [t for t in tags if t in self.pending]
        for tag in found:
            del self.pending[tag]
        if found:
            self.save()
