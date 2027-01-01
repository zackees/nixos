"""The decisions that keep kitty-resurrect from ever degrading the desktop.

Pure Python, no D-Bus, so every rule is unit-tested (test_safeguards.py) and
service.py only asks. See docs/kitty-resurrect-safeguards.md for why each
exists; in short:
  disabled()          kill switch, checked before any work
  Ledger.gate()       attempt cap + backoff + circuit breaker, persisted
  outputs_unhealthy() never act while the session/outputs are degraded
  summary()           one greppable line per decision
"""
import enum
import json
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NotRequired, ReadOnly, TypedDict, cast

MAX_ATTEMPTS = 3        # automatic attempts per login session
BASE_DELAY = 5          # s; attempt n waits BASE_DELAY * 2**(n-1)
MAX_DELAY = 300
WINDOW = 600            # s; BREAKER_FAILURES failures inside it open the breaker
BREAKER_FAILURES = 3
STABLE_FOR = 10         # s the output set must be unchanged before a restore
READINESS_POLL_INTERVAL = 3   # s between KDE startup readiness polls (#105)
READINESS_DEADLINE = 90       # s max wait for KDE/Plasma before normal skip (#105)

KILL_ENV = "KITTY_RESURRECT_DISABLE"

TRANSIENT_READINESS_REASONS = frozenset((
    "no-output-report",
    "outputs-settling",
    "kwin-script-unloaded",
    "no-virtual-desktops",
    "plasma-manager-running",
    "plasmashell-not-ready",
))


class Outcome(enum.Enum):
    """An attempt's outcome. The record keeps the word; code compares the member."""
    STARTED = "started"
    OK = "ok"
    FAILED = "failed"
    SKIPPED = "skipped"


# pyrighter: edge (the outcome word is stored in guard.json and read by service.py)
def parse_outcome(word: str | None) -> Outcome | None:
    """The member for a recorded outcome word, or None for any other value."""
    for outcome in Outcome:
        if outcome.value == word:
            return outcome
    return None


class Attempt(TypedDict):
    """One entry of a ledger's attempts: start() writes t and outcome,
    finish() adds the reason and the time it ended."""
    t: float
    outcome: str
    reason: NotRequired[str]
    end: NotRequired[float]


class Breaker(TypedDict):
    """The breaker once open: when it opened and how many failures it counted."""
    since: float
    failures: int


class LedgerFile(TypedDict, total=False):
    """A ledger as saved to disk (guard.json, watchdog.json)."""
    session: str | None
    attempts: list[Attempt]
    breaker: Breaker | None


class Output(TypedDict, total=False):
    """One output in the KWin script's report; a missing size counts as 0."""
    name: ReadOnly[str]
    width: ReadOnly[int | float | None]
    height: ReadOnly[int | float | None]


def kill_file(env: Mapping[str, str] = os.environ):
    base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "kitty-resurrect" / "disabled"


def disabled(env: Mapping[str, str], path: Path):
    """A reason string while resurrect is switched off, else None."""
    if env.get(KILL_ENV, "") not in ("", "0"):
        return "kill-switch-env"
    if path.exists():
        return "kill-switch-file"
    return None


def backoff(n: int) -> int:
    return min(BASE_DELAY * (1 << max(n - 1, 0)), MAX_DELAY)


def summary(n, total, outcome, reason, next_delay):
    nxt = "none" if next_delay is None else f"{int(next_delay)}s"
    return f"kitty-resurrect: attempt {n}/{total} outcome={outcome} reason={reason} next={nxt}"


def outputs_unhealthy(outputs: Sequence[Output] | None, session_active: bool | None, changed: float,
                      now: float, stable_for: float = STABLE_FOR):
    """Why a restore must not run now, or None when it may.

    `outputs` is the KWin script's last report (None if it never reported),
    `session_active` logind's view (None if unknown), `changed` when the
    report last differed. An inactive session has no DRM master: that is the
    state the 2026-10-31 black screens were in.
    """
    if not session_active:
        return "session-inactive"
    if outputs is None:
        return "no-output-report"
    if not outputs:
        return "no-outputs"
    if any(int(o.get("width") or 0) <= 0 or int(o.get("height") or 0) <= 0 for o in outputs):
        return "output-degraded"
    if now - changed < stable_for:
        return "outputs-settling"
    return None


def kde_not_ready(
    kwin_desktops,
    script_loaded,
    plasmashell_ready,
    plasma_manager_running,
    outputs_reason,
):
    """Why KDE/Plasma/KWin is not yet ready for virtual-desktop restore (#105)."""
    if outputs_reason:
        return outputs_reason
    if not script_loaded:
        return "kwin-script-unloaded"
    if not kwin_desktops:
        return "no-virtual-desktops"
    if plasma_manager_running:
        return "plasma-manager-running"
    if not plasmashell_ready:
        return "plasmashell-not-ready"
    return None


def is_transient_readiness_reason(reason):
    """True for normal KDE login startup waits that must not burn attempt_cap."""
    return reason in TRANSIENT_READINESS_REASONS


class Decision:
    def __init__(self, allowed, reason, attempt, delay):
        self.allowed, self.reason, self.attempt, self.delay = allowed, reason, attempt, delay

    def __repr__(self):
        return f"Decision({self.allowed}, {self.reason!r}, {self.attempt}, {self.delay})"


def parse_ledger(path: Path) -> LedgerFile:
    """The ledger on disk. A missing, unreadable or non-object file is an empty one."""
    try:
        raw: object = json.loads(path.read_text())
        if not isinstance(raw, dict):
            raise ValueError
    except (OSError, ValueError):
        return {}
    # JSON object keys are always strings.
    data = cast(dict[str, object], raw)
    session = data.get("session")
    listed = data.get("attempts")
    attempts = [a for a in listed if isinstance(a, dict)] if isinstance(listed, list) else []
    # _check_breaker writes the dict; any other truthy value still opens the breaker, as before.
    breaker = cast(Breaker | None, data.get("breaker") or None)
    return LedgerFile(session=session if isinstance(session, str) else None,
                      attempts=cast(list[Attempt], attempts), breaker=breaker)


class Ledger:
    """Attempts and breaker state for one login session, kept on disk so a
    crashing service cannot reset its own limits by restarting."""

    def __init__(self, path: str | os.PathLike[str], log: Callable[[str], object] = print):
        self.path = Path(path)
        self.log = log
        data = parse_ledger(self.path)
        self.session = data.get("session")
        self.attempts = data.get("attempts", [])
        self.breaker = data.get("breaker")
        # An attempt the previous service never finished died with it.
        for a in self.attempts:
            if parse_outcome(a.get("outcome")) is Outcome.STARTED:
                a["outcome"] = "failed"
                a["reason"] = "in-flight-at-exit"

    @property
    def breaker_open(self):
        return bool(self.breaker)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(".tmp-" + self.path.name)
        tmp.write_text(json.dumps(LedgerFile(session=self.session, attempts=self.attempts,
                                             breaker=self.breaker)))
        os.replace(tmp, self.path)

    def begin_session(self, session: str | None) -> None:
        """A new login is the explicit trigger that closes the breaker."""
        if session != self.session:
            self.session, self.attempts, self.breaker = session, [], None
            self.save()
        else:
            self._check_breaker()

    def reset(self) -> None:
        self.attempts, self.breaker = [], None
        self.save()
        self.log("kitty-resurrect: breaker reset by operator")

    def expire(self, now: float, window: float = WINDOW) -> None:
        """Forget attempts older than `window`, so separate incidents an hour
        apart are each recoverable; the breaker, once open, stays open."""
        keep = [a for a in self.attempts
                if parse_outcome(a.get("outcome")) is Outcome.STARTED
                or now - a.get("t", 0) <= window]
        if keep != self.attempts:
            self.attempts = keep
            self.save()

    def gate(self, now: float) -> Decision:
        self._check_breaker(now)
        n = len(self.attempts) + 1
        if self.breaker:
            return Decision(False, "breaker-open", n, None)
        if n > MAX_ATTEMPTS:
            return Decision(False, "attempt-cap", n, None)
        return Decision(True, "ok", n, backoff(n))

    def start(self, now: float) -> None:
        self.attempts.append(Attempt(t=now, outcome="started"))
        self.save()

    def finish(self, outcome: str, now: float, reason: str = "") -> None:
        if self.attempts and parse_outcome(self.attempts[-1].get("outcome")) is Outcome.STARTED:
            last = self.attempts[-1]
            last["outcome"], last["reason"], last["end"] = outcome, reason, now
        self._check_breaker(now)
        self.save()

    def _check_breaker(self, now: float | None = None) -> None:
        if self.breaker:
            return
        fails = [a["t"] for a in self.attempts if parse_outcome(a.get("outcome")) is Outcome.FAILED]
        if now is None:
            now = max([a.get("t", 0) for a in self.attempts], default=0)
        recent = [t for t in fails if now - t <= WINDOW]
        if len(recent) >= BREAKER_FAILURES:
            self.breaker = Breaker(since=now, failures=len(recent))
            self.save()
            self.log(f"kitty-resurrect: breaker open after {len(recent)} failed attempts "
                     f"in {WINDOW}s; staying down until next login or `kitty-resurrect reset`")
