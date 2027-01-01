"""Bring kitty's OS windows back after a crash, each on its own screen and desktop.

Three parts, because no one of them knows everything:
  kitty_snapshot.py  inside kitty: every OS window as a session (tabs, splits,
                     directories, what each shell runs) -> kitty-<pid>.json
  main.js            inside KWin: where each kitty window is (screen, desktop,
                     geometry), and placing the windows a restore creates
  this service       pairs the two up -> placement-<pid>.json, and restores

A kitty-<pid>.json whose process is gone is a session that died under the user
-- a KWin crash, a reboot -- and is restored once, the next time KWin starts
the script and KDE Plasma/KWin finishes settling (#105). Closing every window
deliberately is not: the service sees the kitty windows go away with KWin still
up and retires the state instead.

placement-<pid>.json is where each window *belongs*, not where it was last
seen: pl.reconcile() lets only the user's own moves, or a window already in its
place, change it. journal.json carries a restore across a shutdown that
interrupts it.
"""
import enum
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time
from typing import NamedTuple, TypedDict, cast

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
# gi's GObject namespaces are built at runtime and ship no stubs.
from gi.repository import GLib, GLibUnix  # pyright: ignore[reportAttributeAccessIssue]

import journal as jn
import pacing as pc
import placement as pl
import safeguards as sg
import watchdog as wd


NAME = "org.nixos.KittyResurrect"
PLUGIN = "nixos-kitty-resurrect"
STATE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "kitty-resurrect"
RUNTIME = Path(os.environ["XDG_RUNTIME_DIR"])
CLOSED_GRACE_MS = 30_000   # all windows gone this long with KWin alive = closed on purpose
PACE_TICK_MS = 250          # how often a restore looks whether to open the next window
PACE_HOLD = 5               # s between looks while the session or outputs are unfit
KEEP_RETIRED = 10
GUARD = STATE / "guard.json"   # attempts + breaker, see safeguards.py
WATCHDOG = STATE / "watchdog.json"   # the black-screen watchdog's own ledger
DURABLE_INDEX = "last-known-placements.json"
SCRIPT_GRACE = 10       # s a freshly loaded KWin script gets to report in
SCRIPT_SILENT = 60      # s without a poll after which it counts as not running
ORDERS_HOLD = 15        # s an Orders poll is held; under D-Bus's 25 s timeout
MAX_ORDERS = 5          # tries to put one window back before leaving it alone
CLUD_BIN = Path.home() / ".local/bin/clud"


def log(*args):
    print(*args, file=sys.stderr, flush=True)


class KittySnapshot(TypedDict, total=False):
    """kitty-<pid>.json as this service reads it: kitty's snapshot of its OS windows."""
    pid: int
    time: float
    windows: list[pl.KittyWindow]


class CludRow(TypedDict, total=False):
    """One row of `clud resurrect list --json`: a token and the TerminalHint it has."""
    token: str
    terminal_hint: pl.CludHint


class RestoreStats(TypedDict):
    """last_restore: how the most recent restore went, reported by Status()."""
    target: str
    placement_file_present: bool
    total: int
    claimed: int
    unclaimed: int
    unopened: int
    placed: int
    fallback: int
    unplaced: int
    sources: dict[str, int]
    outcome: str
    reason: str


class StatusReply(TypedDict):
    """Status(): what the kitty-resurrect CLI prints, as JSON."""
    disabled: str | None
    breaker: sg.Breaker | None
    attempts: list[sg.Attempt]
    max_attempts: int
    restoring: bool
    outputs: list[pl.Output] | None
    unhealthy: str | None
    script_loaded: bool
    virtual_desktops: int
    mapped_windows: int
    held_windows: int
    unfinished_restore: int
    kwin_windows: int
    last_update_age_s: float | None
    placement_file_present: bool
    last_restore: RestoreStats | None
    watchdog: wd.WatchdogStatus


class OsWindowKey(NamedTuple):
    """(kitty pid, kitty OS window id): where a KWin window's kitty window lives."""
    pid: int
    os_id: int


class KittyState(NamedTuple):
    """kitty_state(): one kitty's snapshot windows, by id, and by restore tag."""
    windows: list[pl.KittyWindow]
    by_id: dict[int, pl.KittyWindow]
    tags: dict[str, int]


class UnitState(enum.Enum):
    """`systemctl is-active` for the plasma-manager autostart unit; anything else is OTHER."""
    ACTIVATING = "activating"
    ACTIVE = "active"
    OTHER = "other"


def unit_state(word: str) -> UnitState:
    """Parse one `systemctl is-active` word. Unknown states are OTHER, not an error."""
    try:
        return UnitState(word)
    except ValueError:
        return UnitState.OTHER


class DeadSession(NamedTuple):
    """A kitty-<pid>.json whose kitty is gone: when it was written, and where."""
    time: float
    path: Path


class ReadinessReason(enum.Enum):
    """The KDE readiness reasons the attempt loop treats specially; any other reason is OTHER."""
    KWIN_SCRIPT_UNLOADED = "kwin-script-unloaded"
    OTHER = "other"


def readiness_reason(word: str) -> ReadinessReason:
    """Parse one sg.kde_not_ready() reason. Unknown reasons are OTHER, not an error."""
    try:
        return ReadinessReason(word)
    except ValueError:
        return ReadinessReason.OTHER


@dataclass
class PidPlacements:
    """One kitty's placement-<pid>.json as save_placements() read it, and the places it decided."""
    saved: dict[str, pl.Place]
    decided: dict[str, pl.Place | None] = field(default_factory=dict)


class FileStamp(NamedTuple):
    """A file's identity for caching: mtime in ns and size."""
    mtime_ns: int
    size: int


class CachedSnapshot(NamedTuple):
    """kitty_state()'s cache entry: the file's stamp when it was parsed, and the parse."""
    stamp: FileStamp
    state: KittyState


class HintSignature(NamedTuple):
    """What clud was last told about one token, so an unchanged hint is not sent again."""
    desktop_id: str | None
    desktop_name: str | None
    output_name: str | None
    os_window_id: str | None


class Order(TypedDict):
    """One window for main.js to move: its KWin internalId and the place it belongs."""
    id: str
    place: pl.Place | None


def parse_snapshot(text: str) -> KittySnapshot:  # pyrighter: edge
    """Decode kitty-<pid>.json. kitty_snapshot.py writes it; keys may be missing in a damaged file."""
    # Our own writer's format. Every read goes through .get() or is guarded.
    return cast(KittySnapshot, cast(object, json.loads(text)))


def read_snapshot(path: Path) -> KittySnapshot:
    try:
        return parse_snapshot(path.read_text())
    except (OSError, ValueError):
        return KittySnapshot()


def parse_places(text: str) -> dict[str, pl.Place]:  # pyrighter: edge
    """Decode placement-<pid>.json: os window id -> where that window belongs."""
    # Our own writer's format, written by set_intent() and save_placements().
    return cast(dict[str, pl.Place], cast(object, json.loads(text)))


def read_places(path: Path) -> dict[str, pl.Place]:
    try:
        return parse_places(path.read_text())
    except (OSError, ValueError):
        return {}


def parse_pairs(text: str) -> dict[str, list[int]]:  # pyrighter: edge
    """Decode kitty-resurrect-pairs.json: KWin internalId -> [kitty pid, os window id]."""
    # Our own writer's format, written by save_placements() and rematch().
    return cast(dict[str, list[int]], cast(object, json.loads(text)))


def read_pairs(path: Path) -> dict[str, list[int]]:
    try:
        return parse_pairs(path.read_text())
    except (OSError, ValueError):
        return {}


def parse_windows(payload: str) -> list[pl.KWinWindow] | None:  # pyrighter: edge
    """Decode main.js's Update payload. Anything but a JSON list is None."""
    try:
        value: object = json.loads(payload)
    except (TypeError, ValueError):
        return None
    # main.js builds each window record with every key KWinWindow lists.
    return cast(list[pl.KWinWindow], value) if isinstance(value, list) else None


def parse_outputs(payload: str) -> list[pl.Output] | None:  # pyrighter: edge
    """Decode main.js's Outputs payload. Anything but a JSON list is None."""
    try:
        value: object = json.loads(payload)
    except (TypeError, ValueError):
        return None
    # main.js's screensNow() builds every record; the list is its own output.
    return cast(list[pl.Output], value) if isinstance(value, list) else None


def parse_clud_rows(text: str) -> list[CludRow] | None:  # pyrighter: edge
    """Decode `clud resurrect list --json`. Anything but a JSON list is None."""
    value: object = json.loads(text)
    if not isinstance(value, list):
        return None
    # Another program's output: one odd row must not abort a restore.
    rows = cast(list[object], value)
    return [cast(CludRow, cast(object, row)) for row in rows if isinstance(row, dict)]


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".tmp-" + path.name)
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def kitty_alive(pid):
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip() in (".kitty-wrapped", "kitty")
    except OSError:
        return False


def session_env():
    """The graphical session's environment as it is now, not at service start.

    This unit can start before Plasma imports WAYLAND_DISPLAY into the user
    manager, and kitty keys its --single-instance socket on the display: a
    kitty started without it never finds the running one, cannot open a
    window of its own either, and the restore silently produces nothing.
    """
    env = dict(os.environ)
    try:
        out = subprocess.run(["systemctl", "--user", "show-environment"],
                             capture_output=True, text=True, encoding="utf-8", timeout=5).stdout
        for line in out.splitlines():
            if "=" in line:
                name, value = line.split("=", 1)
                env[name] = value
    except (OSError, subprocess.SubprocessError):
        pass
    return env


def loginctl(*args):
    try:
        return subprocess.run(["loginctl", *args], capture_output=True, text=True, encoding="utf-8",
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def graphical_session():
    return loginctl("show-user", str(os.getuid()), "-p", "Display", "--value")


def session_token():
    """Identifies one login: a new one closes the breaker and resets the cap."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        boot = ""
    return f"{boot}:{graphical_session()}"


def session_active():
    """logind's view of the graphical session; None when it cannot say.

    Inactive means a VT switch took DRM master away from KWin -- the state
    the 2026-10-31 black screens were in. Never restore into it.
    """
    sid = graphical_session()
    if not sid:
        return None
    return loginctl("show-session", sid, "-p", "Active", "--value") == "yes"


def watchdog_probe(since):
    """(session active, KWin journal text since `since`): signals 1 and 2."""
    since = since or time.time() - wd.INTERVAL
    try:
        journal = subprocess.run(
            ["journalctl", "--user", "-u", wd.KWIN_UNIT, "--since", f"@{int(since)}",
             "-o", "cat", "--no-pager", "-q"],
            capture_output=True, text=True, encoding="utf-8", timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        journal = ""
    return session_active(), journal


def _clud_executable():
    if CLUD_BIN.is_file() and os.access(CLUD_BIN, os.X_OK):
        return str(CLUD_BIN)
    return shutil.which("clud")


class Luma:
    """Signal 3, opt-in: lit fraction of a full capture, rate-limited.

    Pure-white gaps between monitors are blacked first; see
    scripts/kitty-resurrect-enable.sh for why a plain mean is useless."""
    def __init__(self):
        self.last = 0.0

    def __call__(self, now: float) -> float | None:
        if now - self.last < wd.LUMA_INTERVAL:
            return None
        self.last = now
        png = RUNTIME / "kitty-resurrect-luma.png"
        try:
            subprocess.run(["spectacle", "-f", "-b", "-n", "-o", str(png)],
                           capture_output=True, timeout=20, env=session_env())
            out = subprocess.run(["magick", str(png), "-fill", "black", "-opaque", "white",
                                  "-colorspace", "Gray", "-threshold", "10%",
                                  "-format", "%[fx:mean]", "info:"],
                                 capture_output=True, text=True, encoding="utf-8", timeout=20).stdout
            return float(out)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        finally:
            try:
                png.unlink()
            except OSError:
                pass


def retire(path):
    """Keep a few old states for a manual `kitty-resurrect restore FILE`."""
    retired = STATE / "retired"
    retired.mkdir(parents=True, exist_ok=True)
    pid = path.stem.split("-", 1)[1]
    for name in (f"kitty-{pid}.json", f"placement-{pid}.json"):
        if (STATE / name).exists():
            os.replace(STATE / name, retired / name)
    old = sorted(retired.glob("kitty-*.json"), key=lambda p: p.stat().st_mtime)
    for stale in old[:-KEEP_RETIRED]:
        for name in (stale.name, stale.name.replace("kitty-", "placement-", 1)):
            try:
                (retired / name).unlink()
            except OSError:
                pass


class Service(dbus.service.Object):
    def __init__(self, bus):
        self.bus = bus
        self.name = dbus.service.BusName(NAME, bus=bus, do_not_queue=True)
        super().__init__(self.name, "/org/nixos/KittyResurrect")
        self.windows: list[pl.KWinWindow] = []      # KWin's latest view of the kitty windows
        # KWin internalId -> (kitty pid, os window id). Kept in the runtime dir
        # so a service restart does not have to relearn it window by window;
        # until then a move the user makes would go unrecorded.
        self.pairs = RUNTIME / "kitty-resurrect-pairs.json"
        self.mapping: dict[str, OsWindowKey] = {
            k: OsWindowKey(v[0], v[1]) for k, v in read_pairs(self.pairs).items()
            if len(v) == 2 and kitty_alive(v[0])}
        self.saved_pairs = dict(self.mapping)
        self.pending: dict[str, pl.Place | None] = {}      # restore tag -> placement, until KWin claims it
        self.placed: set[str] = set()    # tags kitty may drop again
        self.claimed = 0
        self.restoring = False
        self.closed_timer: int | None = None
        # Safeguards (docs/kitty-resurrect-safeguards.md).
        self.outputs: list[pl.Output] | None = None    # KWin script's last output report
        self.outputs_changed = 0.0
        self.attempt_timer: int | None = None
        self.off_reason: str | None = None
        self.load_script: Callable[[], object] = lambda: None   # set by main()
        self.unload_script: Callable[[], object] = lambda: None   # set by main()
        self.last_update_time = 0.0
        self.last_restore_stats: RestoreStats | None = None
        self.readiness_since: float | None = None
        self.readiness_reason: str | None = None
        self.script_loaded_at: float | None = None   # when load_script last ran
        self.script_seen: float | None = None        # when the script last called in
        self.states: dict[int, CachedSnapshot] = {}       # kitty pid -> ((mtime, size), snapshot, by id, by tag)
        self.held: set[OsWindowKey] = set()      # (pid, os id) not where they belong (yet)
        self.gestures: dict[str, int] = {}     # KWin internalId -> user moves already accounted for
        self.tag_window: dict[str, str] = {}   # restore tag -> KWin internalId
        self.exact: set[str] = set()     # internalIds paired by tag; never re-guessed
        self.order_tries: dict[OsWindowKey, int] = {}  # (pid, os id) -> orders sent
        self.orders: list[Order] = []
        self.orders_reply: Callable[[str], object] | None = None
        self.orders_timer: int | None = None
        self.finish_restore: Callable[..., object] | None = None
        self.pacer: pc.Pacer | None = None      # opens a restore's windows a few at a time
        self.journal = jn.Journal(STATE / "journal.json")
        self.durable = pl.DurablePlacementIndex(STATE / DURABLE_INDEX)
        self.clud_synced_hints: dict[str, HintSignature] = {}   # token -> (desktop_id, desktop_name, output_name, os_window_id)
        self.clud_sync_pending: dict[str, pl.CludHintUpdate] = {}   # token -> hint dict waiting for debounced flush
        self.clud_sync_timer: int | None = None
        self.ledger = sg.Ledger(GUARD, log=log)
        self.ledger.begin_session(session_token())
        # Black-screen watchdog (docs/kitty-resurrect-watchdog.md).
        wd_ledger = sg.Ledger(WATCHDOG, log=log)
        wd_ledger.begin_session(session_token())
        self.watchdog = wd.Watchdog(
            wd_ledger, probe=watchdog_probe,
            actions={"activate": lambda: loginctl("activate", graphical_session()),
                     "reload-script": lambda: self.load_script()},
            disabled=lambda: self.disabled_reason(), log=log,
            dry_run=os.environ.get("KITTY_RESURRECT_WATCHDOG_DRY_RUN", "") not in ("", "0"),
            luma=Luma() if os.environ.get("KITTY_RESURRECT_LUMA", "") not in ("", "0") else None)
        GLib.timeout_add_seconds(wd.INTERVAL, self.watch)
        # kitty's file can trail a new window by one 5 s snapshot, so the
        # pairing that failed on KWin's update gets another go here. Also
        # self-heals if KWin silently unloaded our script (#103).
        GLib.timeout_add_seconds(10, self.rematch)

    def _write_unpin(self):
        unpin = RUNTIME / "kitty-resurrect-unpin"
        tmp = unpin.with_name("." + unpin.name)
        tmp.write_text("\n".join(sorted(self.placed)) + "\n")
        os.replace(tmp, unpin)

    # ── KWin / Plasma readiness & health probes (#103, #105) ──
    def kwin_script_loaded(self):
        """Loaded *and running*. KWin numbers scripts by how many there are, so
        after an unload a new one can share its D-Bus path with another; run()
        then reached that other script, and ours sat loaded but inert while
        isScriptLoaded said yes (2026-12-31: no restored window was placed)."""
        now = time.monotonic()
        if self.script_seen is None or now - self.script_seen > SCRIPT_SILENT:
            return False
        try:
            scripting = dbus.Interface(
                self.bus.get_object("org.kde.KWin", "/Scripting"),
                "org.kde.kwin.Scripting",
            )
            return bool(scripting.isScriptLoaded(PLUGIN))
        except Exception:
            return False

    def ensure_script(self):
        """Load the KWin script unless the last load still may come up."""
        now = time.monotonic()
        if self.script_loaded_at is None or now - self.script_loaded_at >= SCRIPT_GRACE:
            self.load_script()

    def script_loading(self):
        self.script_loaded_at = time.monotonic()
        self.script_seen = None
        self.gestures = {}   # the new script counts from zero

    def kwin_virtual_desktops(self) -> list[pl.Desktop]:
        try:
            props = dbus.Interface(
                self.bus.get_object("org.kde.KWin", "/VirtualDesktopManager"),
                "org.freedesktop.DBus.Properties",
            )
            raw = props.Get("org.kde.KWin.VirtualDesktopManager", "desktops")
            out: list[pl.Desktop] = []
            for item in raw:
                if len(item) >= 3:
                    out.append({"position": int(item[0]), "id": str(item[1]), "name": str(item[2])})
            return out
        except Exception:
            return []

    def current_desktops(self):
        """Ids of the desktop that is showing, [] when KWin cannot say."""
        try:
            props = dbus.Interface(
                self.bus.get_object("org.kde.KWin", "/VirtualDesktopManager"),
                "org.freedesktop.DBus.Properties",
            )
            return [str(props.Get("org.kde.KWin.VirtualDesktopManager", "current"))]
        except Exception:
            return []

    def plasmashell_ready(self):
        try:
            return bool(self.bus.name_has_owner("org.kde.plasmashell"))
        except Exception:
            return False

    def plasma_manager_running(self):
        try:
            res = subprocess.run(
                ["systemctl", "--user", "is-active", "app-plasma-manager-autostart@autostart.service"],
                capture_output=True, text=True, encoding="utf-8", timeout=3,
            )
            return unit_state(res.stdout.strip()) in (UnitState.ACTIVATING, UnitState.ACTIVE)
        except (OSError, subprocess.SubprocessError):
            return False

    def kde_readiness_reason(self):
        return sg.kde_not_ready(
            kwin_desktops=self.kwin_virtual_desktops(),
            script_loaded=self.kwin_script_loaded(),
            plasmashell_ready=self.plasmashell_ready(),
            plasma_manager_running=self.plasma_manager_running(),
            outputs_reason=self.unhealthy(),
        )

    def fetch_clud_hints(self) -> dict[str, pl.CludHint]:
        """Fetch token -> terminal_hint map from `clud resurrect list --json` (#104)."""
        exe = _clud_executable()
        if not exe:
            return {}
        try:
            res = subprocess.run(
                [exe, "resurrect", "list", "--json"],
                capture_output=True, text=True, encoding="utf-8", timeout=5,
            )
            if res.returncode != 0:
                return {}
            rows = parse_clud_rows(res.stdout) or []
            hints: dict[str, pl.CludHint] = {}
            for row in rows:
                tok = row.get("token")
                hint = row.get("terminal_hint")
                if tok and isinstance(hint, dict):
                    hints[str(tok)] = hint
            return hints
        except (OSError, subprocess.SubprocessError, ValueError):
            return {}

    def _queue_clud_hint_sync(self, updates: list[pl.CludHintUpdate]) -> None:
        changed = False
        for item in updates:
            tok = item.get("token")
            if not tok:
                continue
            sig = HintSignature(
                item.get("desktop_id"),
                item.get("desktop_name"),
                item.get("output_name"),
                item.get("os_window_id"),
            )
            if self.clud_synced_hints.get(tok) == sig:
                continue
            self.clud_sync_pending[tok] = item
            changed = True
        if changed and self.clud_sync_timer is None:
            self.clud_sync_timer = GLib.timeout_add_seconds(3, self._flush_clud_hints)

    def _flush_clud_hints(self) -> bool:
        self.clud_sync_timer = None
        if not self.clud_sync_pending:
            return False
        batch = list(self.clud_sync_pending.values())
        self.clud_sync_pending.clear()
        exe = _clud_executable()
        if not exe:
            return False
        try:
            res = subprocess.run(
                [exe, "resurrect", "set-hint", "--batch-json", "-"],
                input=json.dumps(batch),
                capture_output=True, text=True, encoding="utf-8", timeout=5,
            )
            if res.returncode == 0:
                for item in batch:
                    self.clud_synced_hints[item["token"]] = HintSignature(
                        item.get("desktop_id"),
                        item.get("desktop_name"),
                        item.get("output_name"),
                        item.get("os_window_id"),
                    )
        except (OSError, subprocess.SubprocessError):
            pass
        return False

    def off(self):
        """Kill switch, honored before any work. Logs and unloads once."""
        reason = sg.disabled(os.environ, sg.kill_file())
        if reason and not self.off_reason:
            log(f"kitty-resurrect: disabled ({reason}); KWin script unloaded, doing nothing")
            if self.attempt_timer is not None:
                GLib.source_remove(self.attempt_timer)
                self.attempt_timer = None
            self.unload_script()
        elif not reason and self.off_reason:
            log("kitty-resurrect: kill switch removed; loading the KWin script again")
            GLib.idle_add(self.load_script)
        self.off_reason = reason
        return reason is not None

    def disabled_reason(self) -> str | None:
        """off()'s reason, for the watchdog, which wants the text and not a bool."""
        self.off()
        return self.off_reason

    def watch(self):
        try:
            self.watchdog.tick(time.time())
        except Exception as error:  # noqa: BLE001 - the watchdog must never kill the service
            log(f"kitty-resurrect watchdog: tick error {error!r}")
        return True

    def rematch(self):
        if self.off():
            return True
        loading = self.script_loaded_at is not None and \
            time.monotonic() - self.script_loaded_at < SCRIPT_GRACE
        if not loading and session_active() and not self.kwin_script_loaded():
            log("kitty-resurrect: KWin script unloaded or not running; reloading")
            self.load_script()
        self.match_titles()
        self.save_placements()
        self.plan_orders()
        return True

    # ── KWin -> service ──
    @dbus.service.method(NAME, in_signature="s", out_signature="")
    def Update(self, payload):
        if self.off():
            return
        windows = parse_windows(payload)
        if windows is None:
            return
        self.last_update_time = time.monotonic()
        hidden = {w["id"] for w in self.windows if w.get("minimized")}
        self.windows = windows
        live = {w["id"] for w in windows}
        self.mapping = {k: v for k, v in self.mapping.items() if k in live}
        self.gestures = {k: v for k, v in self.gestures.items() if k in live}
        self.exact &= live
        for w in windows:
            if w.get("active"):
                # kitty publishes its focused OS window every 0.5 s.
                GLib.timeout_add(700, self.learn_focus, w["id"], w["pid"])
        self.match_titles()
        self.save_placements()
        if any(w["id"] in hidden and not w.get("minimized")
               and self.mapping.get(w["id"]) in self.held for w in windows):
            self.plan_orders()
        if windows:
            self.cancel_closed()
        elif self.closed_timer is None and not self.restoring:
            self.closed_timer = GLib.timeout_add(CLOSED_GRACE_MS, self.closed_on_purpose)

    @dbus.service.method(NAME, in_signature="ss", out_signature="s")
    def Claim(self, window_id, tag):
        """KWin saw a window titled with a restore tag; hand it its place.

        Keyed by the tag kitty_snapshot.py puts in the title, never by launch
        order: one slow or failed launch used to shift every later window
        into its neighbour's place.
        """
        if self.off() or tag not in self.pending:
            return ""
        placement = self.pending.pop(tag)
        self.claimed += 1
        self.tag_window[tag] = str(window_id)
        return json.dumps(pl.for_outputs(placement, self.outputs)) if placement else "{}"

    @dbus.service.method(NAME, in_signature="s", out_signature="")
    def Placed(self, tag):
        # kitty drops the tag and the title follows the shell again.
        self.placed.add(tag)
        self._write_unpin()
        if self.pacer:
            self.pacer.placed(tag)
        if self.restoring and not self.pending and self.finish_restore and \
                set(self.tag_window) <= self.placed:
            self.finish_restore()

    @dbus.service.method(NAME, in_signature="i", out_signature="",
                         async_callbacks=("reply", "error"))
    def Delay(self, ms, reply, error):
        GLib.timeout_add(max(0, min(int(ms), 10_000)), lambda: reply() and False)

    @dbus.service.method(NAME, in_signature="s", out_signature="")
    def Outputs(self, payload):
        outputs = parse_outputs(payload)
        if outputs is not None and outputs != self.outputs:
            self.outputs = outputs
            self.outputs_changed = time.monotonic()
            self.order_tries = {}   # a monitor came or went: worth trying again

    @dbus.service.method(NAME, in_signature="", out_signature="s",
                         async_callbacks=("reply", "error"))
    def Orders(self, reply, error):
        """The KWin script's standing question: any window to move?"""
        self.script_seen = time.monotonic()
        self.answer_orders([])   # a reloaded script's predecessor
        self.orders_reply = reply
        self.orders_timer = GLib.timeout_add_seconds(ORDERS_HOLD, self.orders_expired)
        self.flush_orders()

    def orders_expired(self):
        self.orders_timer = None
        self.answer_orders([])
        return False

    def answer_orders(self, orders: list[Order]) -> None:
        reply, self.orders_reply = self.orders_reply, None
        if self.orders_timer is not None:
            GLib.source_remove(self.orders_timer)
            self.orders_timer = None
        if reply is not None:
            reply(json.dumps(orders))

    def flush_orders(self):
        if self.orders and self.orders_reply is not None:
            orders, self.orders = self.orders, []
            self.answer_orders(orders)

    # ── kitty-resurrect CLI -> service ──
    @dbus.service.method(NAME, in_signature="s", out_signature="s")
    def Restore(self, path):
        # An explicit operator request skips the attempt cap and the breaker,
        # never the kill switch or the output check.
        if self.off():
            return f"disabled ({self.off_reason})"
        if self.restoring:
            return "a restore is already running"
        why = self.unhealthy()
        if why:
            return f"not now: {why}"
        if not self.kwin_script_loaded():
            self.ensure_script()
            return "not now: the KWin script is not running; loading it, try again in a few seconds"
        target = Path(path) if path else self.newest_dead()
        if not path and not target and self.journal.unfinished():
            self.restore(None, retire_after=True)
            return "restoring the windows an interrupted restore left out"
        if not target or not target.exists():
            return "nothing to restore"
        self.restore(target, retire_after=not path)
        return f"restoring {target}"

    @dbus.service.method(NAME, in_signature="s", out_signature="s")
    def Arrange(self, path):
        """Put windows that are already open where the saved session FILE had
        them, matched by clud resurrect token. Launches nothing."""
        if self.off():
            return f"disabled ({self.off_reason})"
        target = Path(path)
        places = self.saved_places(target)
        if not places:
            return f"no saved places next to {path}"
        wanted: dict[str, pl.Place] = {}
        for k in read_snapshot(target).get("windows", []):
            place = places.get(str(k["id"]))
            if place is not None and pl.has_placement_target(place):
                for tok in pl.extract_window_meta(k)["tokens"]:
                    wanted[tok] = place
        self.match_titles()
        count = 0
        for key in self.mapping.values():
            entry = self.kitty_state(key.pid).by_id.get(key.os_id)
            toks = pl.extract_window_meta(entry)["tokens"] if entry else []
            place = next((wanted[t] for t in toks if t in wanted), None)
            if place:
                self.set_intent(key, place)
                count += 1
        self.save_placements()
        self.plan_orders()
        return f"{count} open window(s) matched"

    @dbus.service.method(NAME, in_signature="", out_signature="s")
    def Reset(self):
        self.ledger.reset()
        self.watchdog.ledger.reset()
        return "breaker closed, attempts cleared"

    @dbus.service.method(NAME, in_signature="", out_signature="s")
    def Status(self):
        self.off()
        desktops = self.kwin_virtual_desktops()
        pids = sorted({w["pid"] for w in self.windows})
        placement_present = any((STATE / f"placement-{p}.json").exists() for p in pids) if pids else False
        age = round(time.monotonic() - self.last_update_time, 1) if self.last_update_time > 0 else None
        reply: StatusReply = {
            "disabled": self.off_reason,
            "breaker": self.ledger.breaker,
            "attempts": self.ledger.attempts,
            "max_attempts": sg.MAX_ATTEMPTS,
            "restoring": self.restoring,
            "outputs": self.outputs,
            "unhealthy": self.unhealthy(),
            "script_loaded": self.kwin_script_loaded(),
            "virtual_desktops": len(desktops),
            "mapped_windows": len(self.mapping),
            "held_windows": len(self.held),
            "unfinished_restore": len(self.journal.pending),
            "kwin_windows": len(self.windows),
            "last_update_age_s": age,
            "placement_file_present": placement_present,
            "last_restore": self.last_restore_stats,
            "watchdog": {
                "breaker": self.watchdog.ledger.breaker,
                "attempts": self.watchdog.ledger.attempts,
                "dry_run": self.watchdog.dry_run,
            },
        }
        return json.dumps(reply, indent=1)

    # ── pairing KWin windows with kitty OS windows ──
    def kitty_state(self, pid: int) -> KittyState:
        """(windows, by id, by restore tag) of a kitty's snapshot, reparsed
        only when the file changed: every KWin update asks."""
        path = STATE / f"kitty-{pid}.json"
        try:
            st = path.stat()
            stamp = FileStamp(st.st_mtime_ns, st.st_size)
        except OSError:
            return KittyState([], {}, {})
        cached = self.states.get(pid)
        if cached is None or cached.stamp != stamp:
            windows = read_snapshot(path).get("windows", [])
            tags: dict[str, int] = {}
            for k in windows:
                found: list[str] = pl.TAG_VAR_RE.findall(k.get("session") or "")
                for t in found:
                    tags[t] = k["id"]
            cached = CachedSnapshot(stamp, KittyState(windows, {k["id"]: k for k in windows}, tags))
            self.states[pid] = cached
        return cached.state

    def set_intent(self, key: OsWindowKey, place: pl.Place) -> None:
        path = STATE / f"placement-{key.pid}.json"
        write_json(path, {**read_places(path), str(key.os_id): place})
        self.held.add(key)
        self.order_tries.pop(key, None)

    def adopt_tags(self):
        """Tie restored windows to their places by tag, claimed or not.

        From the first snapshot that shows a restored window, its place is on
        disk under its new id, before anything can record where it landed.
        """
        if not self.journal.intents:
            return
        seen = []
        for pid in {w["pid"] for w in self.windows}:
            _windows, _by_id, tags = self.kitty_state(pid)
            if not tags:
                continue
            saved = read_places(STATE / f"placement-{pid}.json")
            for tag, os_id in tags.items():
                if tag not in self.journal.intents:
                    continue
                seen.append(tag)
                window_id = self.tag_window.get(tag)
                key = OsWindowKey(pid, os_id)
                if window_id and window_id not in self.exact and \
                        any(w["id"] == window_id for w in self.windows):
                    self.mapping = {k: v for k, v in self.mapping.items() if v != key}
                    self.mapping[window_id] = key
                    self.exact.add(window_id)
                place = self.journal.intents[tag]
                if place is not None and str(os_id) not in saved and pl.has_placement_target(place):
                    self.set_intent(key, place)
        self.journal.seen(seen)

    def learn_focus(self, window_id: str, pid: int) -> bool:
        active = next((w for w in self.windows if w.get("active")), None)
        if active and active["id"] == window_id and window_id not in self.exact:
            try:
                os_id = int((RUNTIME / f"kitty-resurrect-focus-{pid}").read_text())
            except (OSError, ValueError):
                return False
            key = OsWindowKey(pid, os_id)
            if any(self.mapping.get(k) == key for k in self.exact):
                return False   # kitty's focus file was a moment behind
            # One OS window belongs to one KWin window at a time.
            self.mapping = {k: v for k, v in self.mapping.items() if v != key}
            self.mapping[window_id] = key
            self.save_placements()
        return False

    def match_titles(self):
        """Fill gaps the focus pairing has not reached yet, where unambiguous."""
        self.adopt_tags()
        for pid in {w["pid"] for w in self.windows}:
            taken = {v[1] for v in self.mapping.values() if v[0] == pid}
            kitty = [k for k in self.kitty_state(pid)[0] if k["id"] not in taken]
            kwin = [w for w in self.windows if w["pid"] == pid and w["id"] not in self.mapping]
            if len(kitty) == len(kwin) and kwin:
                # Both sides are the same set of open windows. The ones KWin
                # numbered were created after the rest, so they are the
                # highest kitty ids, in the same order.
                kitty_ids = sorted(k["id"] for k in kitty)
                numbered = sorted((w for w in kwin if w.get("seq", -1) >= 0), key=lambda w: w["seq"])
                unnumbered = [w for w in kwin if w.get("seq", -1) < 0]
                for w, os_id in zip(numbered, kitty_ids[len(unnumbered):]):
                    self.mapping[w["id"]] = OsWindowKey(pid, os_id)
                if len(unnumbered) == 1:
                    self.mapping[unnumbered[0]["id"]] = OsWindowKey(pid, kitty_ids[0])
                kitty = [k for k in kitty if k["id"] in kitty_ids[:len(unnumbered)]]
                kwin = unnumbered
            for w in kwin:
                same = [k for k in kitty if k["title"] == w["caption"]]  # pyright: ignore[reportTypedDictNotRequiredAccess]  # kitty_snapshot always writes title; KittyWindow types it optional
                rivals = [o for o in kwin if o["caption"] == w["caption"]]
                if len(same) == 1 and len(rivals) == 1:
                    self.mapping[w["id"]] = OsWindowKey(pid, same[0]["id"])
            # Same title: the one that is exactly where its record says.
            taken = {v[1] for v in self.mapping.values() if v[0] == pid}
            kitty = [k for k in kitty if k["id"] not in taken]
            kwin = [w for w in kwin if w["id"] not in self.mapping]
            if not kitty or not kwin:
                continue
            saved = read_places(STATE / f"placement-{pid}.json")
            spot = lambda p: [p.get(k) for k in ("output", "desktops", "x", "y", "width", "height")]
            for w in kwin:
                here = [k for k in kitty if k["title"] == w["caption"]  # pyright: ignore[reportTypedDictNotRequiredAccess]  # kitty_snapshot always writes title; KittyWindow types it optional
                        and spot(saved.get(str(k["id"]), {})) == spot(w)]
                rivals = [o for o in kwin if o["caption"] == w["caption"] and spot(o) == spot(w)]
                if len(here) == 1 and len(rivals) == 1:
                    self.mapping[w["id"]] = OsWindowKey(pid, here[0]["id"])

    def settled(self):
        return self.outputs is not None and \
            time.monotonic() - self.outputs_changed >= sg.STABLE_FOR

    def observed(self, w: pl.KWinWindow, desktop_names: dict[str, str]) -> pl.Place:
        place: pl.Place = {
            "output": w.get("output"), "desktops": w.get("desktops"),
            "desktopNames": w.get("desktopNames"), "x": w.get("x"), "y": w.get("y"),
            "width": w.get("width"), "height": w.get("height"),
            "minimized": w.get("minimized"), "tile": w.get("tile"),
        }
        if not place.get("desktopNames") and place.get("desktops"):
            place["desktopNames"] = [desktop_names.get(d, "") for d in place["desktops"]]
        screen = next((o for o in self.outputs or [] if o.get("name") == w.get("output")), None)
        if screen:
            place["screen"] = screen_of(screen)
        return place

    def save_placements(self) -> None:
        if self.mapping != self.saved_pairs:
            write_json(self.pairs, self.mapping)
            self.saved_pairs = dict(self.mapping)
        desktops = self.kwin_virtual_desktops()
        desktop_names_map = {d["id"]: d.get("name", "") for d in desktops}
        settled = self.settled()
        files: dict[int, PidPlacements] = {}
        for w in self.windows:
            if w["id"] not in self.mapping:
                continue
            key = self.mapping[w["id"]]
            pid, os_id = key.pid, key.os_id
            if pid not in files:
                files[pid] = PidPlacements(read_places(STATE / f"placement-{pid}.json"))
            intent = files[pid].saved.get(str(os_id))
            if intent is None and os_id not in self.kitty_state(pid).by_id:
                # Not in a snapshot yet, so it may be a restored window whose
                # tag we have not seen: its first record must not be a guess.
                continue
            count = w.get("gestures", 0)
            moved = count > self.gestures.get(w["id"], 0)
            self.gestures[w["id"]] = count
            place, held = pl.reconcile(intent, self.observed(w, desktop_names_map), self.outputs,
                                       desktops, moved, settled, key in self.held)
            (self.held.add if held else self.held.discard)(key)
            if not held:
                self.order_tries.pop(key, None)
            files[pid].decided[str(os_id)] = place
        for pid, found in files.items():
            if not found.decided:
                continue
            old = found.saved
            merged = {**old, **found.decided}
            if merged != old:
                write_json(STATE / f"placement-{pid}.json", merged)
            wins, by_id, _tags = self.kitty_state(pid)
            for os_id_str, place in found.decided.items():
                if int(os_id_str) in by_id:
                    self.durable.record(by_id[int(os_id_str)], place)
            self.durable.save()
            # A None place is no place to build_clud_hint_updates, as a missing one.
            placed = {k: v for k, v in found.decided.items() if v is not None}
            updates = pl.build_clud_hint_updates(wins, placed, desktop_names_map)
            if updates:
                self._queue_clud_hint_sync(updates)

    def plan_orders(self):
        """Send held windows home, once the monitors have settled."""
        # A held window may not be paired yet; only a dead kitty ends the wait.
        live = {w["pid"] for w in self.windows}
        self.held = {k for k in self.held if k.pid in live}
        if not self.held or self.restoring or not self.settled():
            return
        desktops = self.kwin_virtual_desktops()
        desktop_names_map = {d["id"]: d.get("name", "") for d in desktops}
        orders: list[Order] = []
        for w in self.windows:
            key = self.mapping.get(w["id"])
            if key is None or key not in self.held:
                continue
            intent = read_places(STATE / f"placement-{key.pid}.json").get(str(key.os_id))
            if not intent or pl.in_place(intent, self.observed(w, desktop_names_map), self.outputs, desktops):
                continue
            # A move to a screen with another scale waits for the client to
            # draw, which a minimized kitty does not: five tries went into one
            # without effect (2027-01-01). Update() sends it once it is shown.
            if w.get("minimized"):
                continue
            tries = self.order_tries.get(key, 0)
            if tries >= MAX_ORDERS:
                continue
            self.order_tries[key] = tries + 1
            order: Order = {"id": w["id"], "place": pl.for_outputs(intent, self.outputs)}
            orders.append(order)
        if orders:
            log(f"kitty-resurrect: putting {len(orders)} window(s) back in place")
            self.orders = orders
            self.flush_orders()

    # ── deliberate close vs. crash ──
    def cancel_closed(self) -> None:
        if self.closed_timer is not None:
            GLib.source_remove(self.closed_timer)
            self.closed_timer = None

    def closed_on_purpose(self) -> bool:
        self.closed_timer = None
        if not self.windows:
            for state in STATE.glob("kitty-*.json"):
                pid = read_snapshot(state).get("pid")
                if pid and not kitty_alive(pid):
                    log(f"kitty {pid} closed with KWin running; not restoring it")
                    retire(state)
        return False

    # ── restore ──
    def newest_dead(self) -> Path | None:
        dead: list[DeadSession] = []
        for state in STATE.glob("kitty-*.json"):
            data = read_snapshot(state)
            pid = data.get("pid")
            if pid and not kitty_alive(pid) and data.get("windows"):
                dead.append(DeadSession(data.get("time", 0), state))
        dead.sort()
        # Only the newest is the session that was lost; older ones are history.
        for _, older in dead[:-1]:
            retire(older)
        return dead[-1].path if dead else None

    def saved_places(self, target: Path) -> dict[str, pl.Place]:
        """The placement file that belongs to a kitty-<pid>.json, next to it."""
        return read_places(target.with_name(target.name.replace("kitty-", "placement-", 1)))

    def lost_restore(self):
        """Is there an interrupted restore to take up again?

        After a new login, every window that never appeared. In the same one
        (this service restarted, the kill switch was lifted) only windows
        nothing was started for; the others may just be slow.
        """
        if self.journal.session != self.ledger.session:
            return bool(self.journal.unfinished())
        return bool(self.journal.unopened())

    # ── guarded automatic restore ──
    def unhealthy(self):
        return sg.outputs_unhealthy(self.outputs, session_active(),
                                    self.outputs_changed, time.monotonic())

    def check_restore(self):
        """KWin (re)started: schedule an attempt if a session died.

        Bounded by the ledger: a KWin crash loop calls this on every restart,
        and each call either waits out its backoff or is refused.
        """
        if self.off() or self.restoring or self.attempt_timer is not None:
            return False
        if not self.newest_dead() and not self.lost_restore():
            return False
        self.readiness_since = None
        self.readiness_reason = None
        self.schedule(note="dead-session")
        return False

    def schedule(self, note):
        d = self.ledger.gate(time.time())
        if not d.allowed:
            log(sg.summary(d.attempt, sg.MAX_ATTEMPTS, "refused", d.reason, None))
            return
        log(sg.summary(d.attempt, sg.MAX_ATTEMPTS, "scheduled", note, d.delay))
        self.attempt_timer = GLib.timeout_add_seconds(d.delay, self.attempt)

    def attempt(self):
        self.attempt_timer = None
        if self.off() or self.restoring:
            return False
        d = self.ledger.gate(time.time())
        if not d.allowed:
            log(sg.summary(d.attempt, sg.MAX_ATTEMPTS, "refused", d.reason, None))
            return False
        target = self.newest_dead()
        if not target and not self.lost_restore():
            return False

        # Wait until KDE Plasma, KWin virtual desktops, and our KWin script are
        # genuinely ready without burning breaker attempts (#105).
        why = self.kde_readiness_reason()
        if why:
            if readiness_reason(why) is ReadinessReason.KWIN_SCRIPT_UNLOADED and session_active():
                self.ensure_script()
            now_mono = time.monotonic()
            if self.readiness_since is None:
                self.readiness_since = now_mono
            waited = now_mono - self.readiness_since
            if sg.is_transient_readiness_reason(why) and waited < sg.READINESS_DEADLINE:
                if why != self.readiness_reason:
                    log(f"kitty-resurrect: waiting for KDE readiness ({why}); retrying in {sg.READINESS_POLL_INTERVAL}s")
                    self.readiness_reason = why
                self.attempt_timer = GLib.timeout_add_seconds(sg.READINESS_POLL_INTERVAL, self.attempt)
                return False
            self.ledger.start(time.time())
            self.ledger.finish("skipped", time.time(), why)
            nxt = self.ledger.gate(time.time())
            log(sg.summary(d.attempt, sg.MAX_ATTEMPTS, "skipped", why,
                           nxt.delay if nxt.allowed else None))
            if nxt.allowed:
                self.attempt_timer = GLib.timeout_add_seconds(nxt.delay, self.attempt)
            return False

        self.readiness_since = None
        self.readiness_reason = None
        self.ledger.start(time.time())
        log(sg.summary(d.attempt, sg.MAX_ATTEMPTS, "started",
                       target.name if target else "unfinished-restore", None))
        self.restore(target, retire_after=True, attempt=d.attempt)
        return False

    def kwin_restarted(self):
        """KWin went away mid-restore: that attempt failed (crash-loop signal)."""
        if self.restoring and self.ledger.attempts and \
                self.ledger.attempts[-1].get("outcome") == "started":
            self.ledger.finish("failed", time.time(), "kwin-restarted")
            log(sg.summary(len(self.ledger.attempts), sg.MAX_ATTEMPTS, "failed",
                           "kwin-restarted", None))
        # Stop opening windows; the next attempt takes up what is left.
        if self.restoring and self.finish_restore:
            self.finish_restore(aborted=True)

    def open_window(self, tag, path):
        """Start one restored window."""
        self.journal.launched(tag)
        # A unit of its own: the kitty this starts must not live in this
        # unit's cgroup, or restarting the service would kill every
        # terminal. Named app-kitty@ like the dock's, so the template
        # drop-in (terminal priority, system/configuration.nix) applies;
        # a --scope could not carry that. A login shell gives it the
        # PATH the dock's kitty gets.
        subprocess.Popen(
            ["systemd-run", "--user", "--quiet", "--slice=app.slice",
             f"--unit=app-kitty@resurrect-{time.time_ns()}", "--",
             "bash", "-lc", 'exec kitty --single-instance --session "$1"', "kitty", str(path)],
            env=session_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)

    def pace(self, pacer, paths, finish):
        """Timer: open the next window when it is time (pacing.py)."""
        if self.finish_restore is not finish:
            return False
        if self.off():
            finish(aborted=True)
            return False
        now = time.monotonic()
        if pacer.ready(now):
            why = self.unhealthy()
            if why:
                log(f"kitty-resurrect: {len(pacer.waiting)} window(s) wait: {why}")
                pacer.hold(now, PACE_HOLD)
            else:
                tag = pacer.next(now)
                self.open_window(tag, paths[tag])
        if pacer.finished(now):
            finish()
            return False
        return True

    def restore(self, target, retire_after, attempt=None):
        data = read_snapshot(target) if target else KittySnapshot()
        pid = data.get("pid")
        places = self.saved_places(target) if target else {}
        has_placement_file = bool(places)
        if pid and not has_placement_file:
            log(f"kitty-resurrect: warning: placement-{pid}.json missing; using fallback placement sources")

        existing_desktops = self.kwin_virtual_desktops()
        clud_hints = self.fetch_clud_hints()

        windows = sorted(data.get("windows", []), key=lambda k: k["id"])
        work: list[jn.WorkItem] = [jn.WorkItem(k, places.get(str(k["id"])), 0) for k in windows]
        keep = list(self.journal.pending)
        if retire_after:
            # Windows an interrupted restore never got to, with their places.
            # Ones it did start may still be on their way if that was this
            # same login and its kitty lives; an operator asking knows better.
            every = target is not None or attempt is None or \
                self.journal.session != self.ledger.session
            lost = self.journal.unfinished() if every else self.journal.unopened()
            keep = [] if every else self.journal.opened_tags()
            if lost:
                log(f"kitty-resurrect: adding {len(lost)} window(s) from an interrupted restore")
                work += lost
        if retire_after and target:
            retire(target)   # before launching: never restore the same state twice
        self.restoring = True
        self.pending, self.claimed = {}, 0
        self.tag_window = {}
        self.cancel_closed()
        sessions = STATE / "restoring"
        shutil.rmtree(sessions, ignore_errors=True)
        sessions.mkdir(parents=True)
        stamp = int(time.time())

        sources: dict[str, int] = {}
        placed_direct = 0
        placed_fallback = 0
        unplaced_count = 0

        entries: list[jn.BeginEntry] = []
        paths: dict[str, Path] = {}
        for index, (k, place, tries) in enumerate(work):
            tag = f"kitty-resurrect:{stamp}:{index}"
            # A window with no saved place is one with no per-pid entry at all.
            per_pid: dict[str, pl.Place] = {str(k["id"]): place} if place is not None else {}
            resolved, source = pl.resolve_window_placement(
                k, per_pid, self.durable, clud_hints, existing_desktops,
            )
            sources[source] = sources.get(source, 0) + 1
            if source == "per-pid":
                placed_direct += 1
            elif source == "unplaced":
                unplaced_count += 1
            else:
                placed_fallback += 1

            self.pending[tag] = resolved
            path = sessions / f"{index}.kitty-session"
            # kitty's own snapshot always writes the session of a window; KittyWindow types it optional.
            path.write_text(tag_session(k["session"], tag))  # pyright: ignore[reportTypedDictNotRequiredAccess]
            entries.append(jn.BeginEntry(tag, k, resolved, tries))
            paths[tag] = path
        # On disk before the first window opens: see journal.py.
        self.journal.begin(self.ledger.session, entries, keep=keep)
        log(f"kitty-resurrect: opening {len(work)} window(s), {pc.WIDTH} at a time, sources={json.dumps(sources, sort_keys=True)}")

        pacer = pc.Pacer(pc.visible_first(
            paths, lambda t: (self.pending[t] or {}).get("desktops") or [], self.current_desktops()))

        def finish(aborted=False):
            if self.finish_restore is not finish:
                return False   # already done, or a later restore took over
            self.finish_restore = self.pacer = None
            unopened = len(pacer.waiting)   # still in the journal
            for tag in pacer.waiting:
                self.pending.pop(tag, None)
            aborted = aborted or bool(unopened)
            unclaimed = len(self.pending)
            if unclaimed:
                log(f"{unclaimed} restored window(s) never claimed a place")
                # Release all remaining restore tags so no window stays stuck on
                # `kitty-resurrect:*` after timeout/failure (#99, #103).
                self.placed.update(self.pending.keys())
                self._write_unpin()

            if aborted:
                outcome = "stopped"
                reason = f"unopened={unopened},unclaimed={unclaimed}"
            elif unclaimed > 0:
                outcome = "failed"
                reason = f"unclaimed={unclaimed},unplaced={unplaced_count}" if unplaced_count else f"unclaimed={unclaimed}"
            elif unplaced_count > 0:
                outcome = "degraded"
                reason = f"unplaced={unplaced_count},placed={placed_direct},fallback={placed_fallback}"
            elif placed_fallback > 0:
                outcome = "ok"
                reason = f"all-claimed(placed={placed_direct},fallback={placed_fallback})"
            else:
                outcome = "ok"
                reason = "all-claimed"

            stats: RestoreStats = {
                "target": target.name if target else "unfinished-restore",
                "placement_file_present": has_placement_file,
                "total": len(work),
                "claimed": self.claimed,
                "unclaimed": unclaimed,
                "unopened": unopened,
                "placed": placed_direct,
                "fallback": placed_fallback,
                "unplaced": unplaced_count,
                "sources": sources,
                "outcome": outcome,
                "reason": reason,
            }
            self.last_restore_stats = stats

            if attempt is not None and self.ledger.attempts and \
                    self.ledger.attempts[-1].get("outcome") == "started":
                self.ledger.finish(outcome, time.time(), reason)
                log(sg.summary(attempt, sg.MAX_ATTEMPTS, outcome, reason, None))
            self.restoring = False
            self.pending.clear()
            if aborted:
                log(f"kitty-resurrect: restore stopped with {unopened} window(s) not opened yet")
                return False   # a window just started may still read its file
            shutil.rmtree(sessions, ignore_errors=True)
            detail = f"{len(work)} kitty window(s)"
            if placed_fallback or unplaced_count:
                detail += f" ({placed_direct} saved, {placed_fallback} fallback, {unplaced_count} unplaced)"
            subprocess.Popen(["notify-send", "-a", "kitty", "-i", "kitty",
                              "Terminals restored", detail])
            return False

        self.finish_restore = finish
        self.pacer = pacer
        if self.pace(pacer, paths, finish):
            GLib.timeout_add(PACE_TICK_MS, self.pace, pacer, paths, finish)


def screen_of(output: pl.Output) -> pl.Screen:
    """A monitor as a saved place records it: every field of the report but its connector name."""
    screen: pl.Screen = {}
    if "make" in output:
        screen["make"] = output["make"]
    if "model" in output:
        screen["model"] = output["model"]
    if "serial" in output:
        screen["serial"] = output["serial"]
    if "x" in output:
        screen["x"] = output["x"]
    if "y" in output:
        screen["y"] = output["y"]
    if "width" in output:
        screen["width"] = output["width"]
    if "height" in output:
        screen["height"] = output["height"]
    return screen


def tag_session(session, tag):
    """Mark the OS window's first pane so kitty titles the window with `tag`."""
    lines = session.splitlines()
    for i, line in enumerate(lines):
        if line == "launch" or line.startswith("launch "):
            # A tag left over from an earlier restore would shadow the new one.
            words = [w for w in shlex.split(line)[1:] if not w.startswith(("--var=kitty_resurrect=", "--var=kitty_resurrected="))]
            # kitty only recognises its unserialize data as the first argument.
            at = 1 if words and words[0].startswith("kitty-unserialize-data=") else 0
            words.insert(at, f"--var=kitty_resurrect={tag}")
            lines[i] = shlex.join(["launch"] + words)
            break
    return "\n".join(lines) + "\n"


def main():
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    service = Service(bus)
    loop = GLib.MainLoop()

    def scripting():
        return dbus.Interface(bus.get_object("org.kde.KWin", "/Scripting"),
                              "org.kde.kwin.Scripting")

    def unload():
        try:
            scripting().unloadScript(PLUGIN)
        except dbus.DBusException:
            pass

    def load():
        if service.off():
            return False
        try:
            scripting().unloadScript(PLUGIN)
            # Same two-argument overload trap as launch-origin's service.py.
            script_id = bus.call_blocking(
                "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting",
                "loadScript", "ss", (str(Path(sys.argv[1]).resolve()), PLUGIN))
            if script_id < 0:  # pyright: ignore[reportOperatorIssue]  # dbus is untyped; KWin's loadScript returns an int
                raise RuntimeError("KWin refused to load kitty-resurrect")
            # Not /Scripting/Script<id>.run(): the id is KWin's script *count*,
            # so after an unload that path can be another script. start() runs
            # whatever is loaded and not running yet.
            service.script_loading()
            bus.call_blocking("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting",
                              "start", "", ())
            log("kitty-resurrect KWin script loaded")
            # Give the rest of the session a moment to come up first; attempt()
            # then enforces the full KDE Plasma/KWin readiness barrier (#105).
            GLib.timeout_add_seconds(5, service.check_restore)
        except (dbus.DBusException, RuntimeError) as error:
            log(f"kitty-resurrect waiting for KWin: {error}")
        return False

    def owner_changed(name, old, new):
        if name == "org.kde.KWin" and new:
            service.kwin_restarted()
            GLib.idle_add(load)

    bus.add_signal_receiver(owner_changed, signal_name="NameOwnerChanged",
                            dbus_interface="org.freedesktop.DBus", arg0="org.kde.KWin")

    def stop():
        try:
            scripting().unloadScript(PLUGIN)
        except dbus.DBusException:
            pass
        loop.quit()
        return False

    service.load_script, service.unload_script = load, unload
    GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, stop)
    GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, stop)
    GLib.idle_add(load)
    loop.run()
    service.remove_from_connection()


if __name__ == "__main__":
    main()
