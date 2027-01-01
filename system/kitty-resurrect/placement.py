"""Durable placement fallback, CWD/repo virtual desktop routing, and clud hint sync.

Pure Python, no D-Bus, so every rule is unit-tested (test_placement.py) and
service.py delegates placement resolution here (#103, #104).
"""
import json
import os
import re
import shlex
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, NewType, NotRequired, TypedDict, cast

# ── records shared with service.py, main.js and clud's hint database ──
#
# Parsed JSON is typed here, at the edge functions below. A key a producer may
# leave out is NotRequired (or the whole record is total=False) and is read
# with .get(), so the type says what the code actually has to handle.


class KittyWindow(TypedDict):
    """A window in kitty-<pid>.json: kitty's own snapshot of one OS window."""
    id: int
    title: NotRequired[str]
    session: NotRequired[str]


class KWinWindow(TypedDict):
    """A kitty window as main.js reports it in Update: where KWin has it now."""
    id: str                 # KWin internalId
    pid: int
    caption: str
    output: str             # "" when the window is on no screen
    desktops: list[str]
    desktopNames: list[str]
    x: int
    y: int
    width: int
    height: int
    minimized: bool
    active: bool
    seq: int
    tile: list[int] | None  # KWin tile path from the desktop root, None for a quick tile
    gestures: int


class Screen(TypedDict, total=False):
    """A monitor's identity and rectangle, as a saved place records the one it was on."""
    make: str
    model: str
    serial: str
    x: int
    y: int
    width: int
    height: int


class Output(Screen):
    """A monitor as KWin reports it in screensNow(): its connector name and rectangle."""
    name: str


class Desktop(TypedDict):
    """A KDE virtual desktop, as KWin's VirtualDesktopManager lists it."""
    id: str
    name: str
    position: NotRequired[int]


class Place(TypedDict, total=False):
    """Where a window belongs: a monitor, a rectangle, virtual desktops, a tile.

    Every key is optional. A place that names no monitor and no desktop is not
    a place at all (has_placement_target).
    """
    output: str
    screen: Screen
    desktops: list[str]
    desktopNames: list[str]
    desktopName: str
    createDesktopName: str
    x: int
    y: int
    width: int
    height: int
    minimized: bool
    tile: list[int] | None


class DurableEntry(Place, total=False):
    """A Place as last-known-placements.json keeps it, with the time it was written."""
    updated_at: float


class DurableFile(TypedDict, total=False):
    """last-known-placements.json: one table per way of finding a window again."""
    by_token: dict[str, DurableEntry]
    by_cwd: dict[str, DurableEntry]
    by_title: dict[str, DurableEntry]


class CludHint(TypedDict, total=False):
    """A TerminalHint row from clud's ~/.clud/data.sqlite3, looked up by token."""
    desktop_id: str
    desktop_name: str
    output_name: str
    workspace_group: str


class CludHintUpdate(TypedDict):
    """One item of the batch that `clud resurrect set-hint --batch-json -` reads."""
    token: str
    os_window_id: str
    desktop_id: NotRequired[str]
    desktop_name: NotRequired[str]
    output_name: NotRequired[str]


class WindowMeta(TypedDict):
    """What extract_window_meta finds in one kitty window."""
    tokens: list[str]
    cwds: list[str]
    primary_cwd: str
    repo_name: str
    has_clud: bool
    title: str


class UnserializeData(TypedDict, total=False):
    """The JSON after kitty-unserialize-data= in a kitty session's launch line."""
    id: int
    cmd_at_shell_startup: str | list[str] | None


# Which tier found a placement: "per-pid", "durable-index", "clud-hint",
# "cwd-map", "dedicated-desktop" or "unplaced". Logged and counted, never matched
# on, so it stays a free label rather than an enum.
PlacementSource = NewType("PlacementSource", str)


class PlacementResolution(NamedTuple):
    """resolve_window_placement's result: the place, and the tier that found it."""
    place: Place | None
    source: PlacementSource


class Reconciled(NamedTuple):
    """reconcile's result: what to remember for a window, and whether it is held."""
    place: Place | None
    held: bool


@dataclass(frozen=True)
class CwdRule:
    """One DEFAULT_CWD_DESKTOP_MAP row: a path prefix under $HOME and its desktop name."""
    prefix: str
    desktop: str


UNSERIALIZE = "kitty-unserialize-data="
TOKEN_VAR_RE = re.compile(r"--var=clud_resurrect=([^\s'\"]+)")
# The restore tag, while it is still the title and after kitty released it.
TAG_VAR_RE = re.compile(r"--var=kitty_resurrect(?:ed)?=([^\s'\"]+)")
TOKEN_FLAG_RE = re.compile(r"--resurrect-token(?:=|\s+)([^\s'\"]+)")
HOME = os.path.expanduser("~")

# Longest-prefix rules for multi-word / aliased KDE virtual desktop names.
# Evaluated before automatic case-insensitive repo basename matching.
DEFAULT_CWD_DESKTOP_MAP = (
    CwdRule("/dev/forge-ci/soldr", "Soldr/Zccache"),
    CwdRule("/dev/forge-ci/zccache", "Soldr/Zccache"),
    CwdRule("/dev/forge-ci", "forge-ci"),
    CwdRule("/dev/talos-hq/hermes", "Hermes"),
    CwdRule("/dev/talos-hq/clud", "Clud"),
    CwdRule("/dev/talos-hq", "talos-hq"),
    CwdRule("/dev/hermes", "Hermes"),
    CwdRule("/dev/nixos", "NixOS & Hermes"),
    CwdRule("/dev/fastled", "FastLED"),
    CwdRule("/dev/twp", "TWP"),
    CwdRule("/dev/clud", "Clud"),
    CwdRule("/dev/obs-rust", "obs-rust"),
    CwdRule("/dev/zachvorhies_com", "zach vorhies"),
)

MAX_DURABLE_ENTRIES = 256


def parse_unserialize_data(text: str) -> UnserializeData:  # pyrighter: edge
    """Decode the JSON after kitty-unserialize-data=.

    kitty writes this payload and its keys are optional. Anything but an object
    is a ValueError, which the caller skips like any other malformed payload.
    """
    decoded: object = json.loads(text)
    if not isinstance(decoded, dict):
        raise ValueError
    return cast(UnserializeData, cast(object, decoded))


def parse_durable_index(text: str) -> DurableFile:  # pyrighter: edge
    """Decode last-known-placements.json. A top level that is not an object is empty."""
    decoded: object = json.loads(text)
    if not isinstance(decoded, dict):
        return DurableFile()
    # Our own writer's format. The tables are trusted; every read of them
    # goes through .get() with a default, so a missing one is empty.
    return cast(DurableFile, cast(object, decoded))


def _norm_path(path: str | None) -> str:
    if not path:
        return ""
    p = os.path.expanduser(str(path).strip())
    return os.path.normpath(p)


def _home_dir() -> str:
    return _norm_path(os.path.expanduser("~"))


def _rel_to_home(norm_path: str) -> str:
    """Strip current $HOME or `/home/<user>` prefix for repo-path matching."""
    home_norm = _home_dir()
    if norm_path == home_norm:
        return ""
    if norm_path.startswith(home_norm + os.sep):
        return norm_path[len(home_norm):]
    m = re.match(r"^/home/[^/]+(/.*)?$", norm_path)
    if m:
        return m.group(1) or ""
    return norm_path


def _norm_key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _strip_trailing_digits(name: str) -> str:
    return re.sub(r"\d+$", "", name)


def _find_tokens(pattern: re.Pattern[str], text: str) -> list[str]:
    """Every match of `pattern` in `text`. Each pattern has one group, so findall yields strings."""
    tokens: list[str] = []
    for match in pattern.finditer(text):
        tok = match.group(1)
        if isinstance(tok, str):
            tokens.append(tok)
    return tokens


def extract_window_meta(window_entry: KittyWindow) -> WindowMeta:
    """Parse a serialized kitty-<pid>.json window entry for routing metadata."""
    session = str(window_entry.get("session") or "")
    title = str(window_entry.get("title") or "")
    tokens: list[str] = []
    seen_tokens: set[str] = set()
    cwds: list[str] = []
    has_clud = False

    for line in session.splitlines():
        if line.startswith("cd "):
            wd = _norm_path(line[3:].strip())
            if wd and wd not in cwds:
                cwds.append(wd)
        if line.startswith("launch "):
            for tok in _find_tokens(TOKEN_VAR_RE, line):
                if tok and tok not in seen_tokens:
                    seen_tokens.add(tok)
                    tokens.append(tok)
                    has_clud = True
            for tok in _find_tokens(TOKEN_FLAG_RE, line):
                if tok and tok not in seen_tokens:
                    seen_tokens.add(tok)
                    tokens.append(tok)
                    has_clud = True
            if UNSERIALIZE in line:
                try:
                    for word in shlex.split(line):
                        if word.startswith(UNSERIALIZE):
                            data = parse_unserialize_data(word[len(UNSERIALIZE):])
                            cmd = data.get("cmd_at_shell_startup")
                            if isinstance(cmd, list):
                                cmd_str = " ".join(str(w) for w in cmd)
                            else:
                                cmd_str = str(cmd or "")
                            if "clud" in cmd_str:
                                has_clud = True
                            for tok in _find_tokens(TOKEN_FLAG_RE, cmd_str):
                                if tok and tok not in seen_tokens:
                                    seen_tokens.add(tok)
                                    tokens.append(tok)
                                    has_clud = True
                except (ValueError, TypeError):
                    pass

    if "· clud" in title or " clud " in title:
        has_clud = True

    home_norm = _home_dir()
    primary_cwd = next((d for d in cwds if _rel_to_home(d) not in ("", "/")), cwds[0] if cwds else "")
    repo_name = ""
    if primary_cwd and _rel_to_home(primary_cwd) not in ("", "/"):
        base = os.path.basename(primary_cwd.rstrip(os.sep))
        if base and base != "dev":
            repo_name = base

    return {
        "tokens": tokens,
        "cwds": cwds,
        "primary_cwd": primary_cwd,
        "repo_name": repo_name,
        "has_clud": has_clud,
        "title": title,
    }


def has_placement_target(place: Place | None) -> bool:
    if not isinstance(place, dict):
        return False
    return bool(
        place.get("output")
        or place.get("desktops")
        or place.get("desktopNames")
        or place.get("desktopName")
        or place.get("createDesktopName")
    )


# ── which monitor a saved place means now ──
#
# A connector name is not a monitor: moving the card or the cable turns
# HDMI-A-1 into DP-4, and the two side monitors here have identical EDIDs, so
# the EDID alone is not one either. A place therefore carries the screen it was
# recorded on (EDID identity and rectangle) and is matched on all of it.

class _Identity(NamedTuple):
    """A monitor's EDID identity: make, model and serial."""
    make: str
    model: str
    serial: str

    def known(self) -> bool:
        return bool(self.make or self.model or self.serial)


def _ident(screen: Screen) -> _Identity:
    return _Identity(str(screen.get("make") or ""), str(screen.get("model") or ""),
                     str(screen.get("serial") or ""))


def _close(a: int | None, b: int | None) -> bool:
    return a is not None and b is not None and abs(a - b) <= 2


def _near_size(a: Screen, b: Screen) -> bool:
    return _close(a.get("width"), b.get("width")) and _close(a.get("height"), b.get("height"))


def _near_rect(a: Screen, b: Screen) -> bool:
    return _close(a.get("x"), b.get("x")) and _close(a.get("y"), b.get("y")) and _near_size(a, b)


def match_output(place: Place | None, outputs: Sequence[Output] | None) -> Output | None:
    """The live output `place` belongs on, or None while it is not connected."""
    if not place:
        return None
    name = place.get("output")
    if not name:
        return None
    outputs = outputs or []
    named = next((o for o in outputs if o.get("name") == name), None)
    want = place.get("screen")
    if not isinstance(want, dict):
        return named   # saved before screens were recorded
    if not _ident(want).known():
        return named or next((o for o in outputs if _near_rect(o, want)), None)
    twins = [o for o in outputs if _ident(o) == _ident(want)]
    for group in ([o for o in twins if _near_rect(o, want)],
                  [o for o in twins if o.get("name") == name],
                  [o for o in twins if _near_size(o, want)],
                  twins,
                  # Another monitor standing exactly where that one stood.
                  [o for o in outputs if _near_rect(o, want)]):
        if len(group) == 1:
            return group[0]
    # The port may now carry a different monitor: say "not here" rather than
    # guess, and the place is kept until the right one returns. Only a port
    # whose monitor reports no EDID gets the benefit of the doubt.
    return named if named and not _ident(named).known() else None


def live_desktops(place: Place | None, existing: Sequence[Desktop] | None) -> list[str]:
    """Ids of the desktops `place` names that exist, by id and then by name."""
    ids = {d["id"] for d in existing or []}
    wanted = place.get("desktops") if place else None
    found = [d for d in wanted or [] if d in ids]
    if found:
        return found
    wanted_names = place.get("desktopNames") if place else None
    names = [str(n).strip().lower() for n in wanted_names or [] if n]
    return [d["id"] for d in existing or [] if str(d.get("name") or "").strip().lower() in names]


def _shift(value: int | None, saved: int | None, now: int | None) -> int | None:
    """`value` moved by how far its monitor moved; unchanged when any of the three is unknown."""
    if value is None or saved is None or now is None:
        return value
    return value + (now - saved)


def for_outputs(place: Place | None, outputs: Sequence[Output] | None) -> Place | None:
    """`place` as KWin should apply it on today's monitors.

    With its monitor missing only the desktop is left: the right desktop on
    the wrong screen beats everything piled on the first one.
    """
    if not place:
        return place
    out = place.copy()
    out.pop("screen", None)
    if not place.get("output"):
        return out
    target = match_output(place, outputs)
    if target is None:
        out.pop("output", None)
        out.pop("x", None)
        out.pop("y", None)
        out.pop("width", None)
        out.pop("height", None)
        out.pop("tile", None)
        return out
    out["output"] = target["name"]
    screen: Screen = place.get("screen") or {}
    moved_x = _shift(out.get("x"), screen.get("x"), target.get("x"))
    if moved_x is not None:
        out["x"] = moved_x
    moved_y = _shift(out.get("y"), screen.get("y"), target.get("y"))
    if moved_y is not None:
        out["y"] = moved_y
    return out


def in_place(intent: Place | None, observed: Place, outputs: Sequence[Output] | None,
             existing_desktops: Sequence[Desktop] | None) -> bool:
    """Is the window on the screen and desktop `intent` asks for, as far as
    both exist right now?"""
    target = match_output(intent, outputs)
    if target is not None and observed.get("output") != target["name"]:
        return False
    want = live_desktops(intent, existing_desktops)
    return not want or set(want) == set(observed.get("desktops") or [])


def reconcile(intent: Place | None, observed: Place, outputs: Sequence[Output] | None,
              existing_desktops: Sequence[Desktop] | None, moved: bool, settled: bool,
              held: bool) -> Reconciled:
    """What to remember for a window: `(place, held)`.

    Where a window *is* only becomes where it *belongs* when the user moved it
    or when it already sat in its place. A failed restore, a missing monitor
    and KWin reshuffling windows during a hotplug all put windows somewhere
    nobody chose; recording that is how one bad boot (2026-12-31) turned into
    every later boot restoring all terminals onto one desktop. Such a window
    is `held`: its intent stands and the service keeps trying to honour it.
    """
    if moved or intent is None or not has_placement_target(intent):
        return Reconciled(observed, False)
    if not settled:
        return Reconciled(intent, True)
    if intent.get("output") and match_output(intent, outputs) is None:
        return Reconciled(intent, True)
    if in_place(intent, observed, outputs, existing_desktops):
        return Reconciled(observed, False)
    return Reconciled(intent, True) if held else Reconciled(observed, False)


def _match_existing_desktop(name: str | None, existing_desktops: Sequence[Desktop] | None) -> Desktop | None:
    if not name or not existing_desktops:
        return None
    target_lower = name.strip().lower()
    for d in existing_desktops:
        if str(d.get("name") or "").strip().lower() == target_lower:
            return d
    target_norm = _norm_key(name)
    if not target_norm:
        return None
    for d in existing_desktops:
        dn = _norm_key(d.get("name"))
        if dn == target_norm:
            return d
    stripped = _strip_trailing_digits(target_norm)
    if stripped and len(stripped) >= 3:
        for d in existing_desktops:
            dn = _norm_key(d.get("name"))
            if dn == stripped:
                return d
    return None


def resolve_desktop_for_cwd(cwd: str, existing_desktops: Sequence[Desktop] | None,
                            explicit_map: Sequence[CwdRule] = DEFAULT_CWD_DESKTOP_MAP) -> Desktop | None:
    """Map a working directory to an existing KDE desktop dict, or None."""
    norm = _norm_path(cwd)
    rel = _rel_to_home(norm)
    if not norm or rel in ("", "/"):
        return None

    # Longest explicit rule prefix match first.
    best_name: str | None = None
    best_len = -1
    for rule in explicit_map:
        prefix, desktop_name = rule.prefix, rule.desktop
        if rel == prefix or (
            rel.startswith(prefix)
            and len(rel) > len(prefix)
            and (rel[len(prefix)] in ("/", "-", "_") or rel[len(prefix)].isdigit())
        ):
            if len(prefix) > best_len:
                best_len = len(prefix)
                best_name = desktop_name
    if best_name:
        found = _match_existing_desktop(best_name, existing_desktops)
        if found is not None:
            return found

    base = os.path.basename(norm.rstrip(os.sep))
    if base and base != "dev":
        return _match_existing_desktop(base, existing_desktops)
    return None


def _without_stamp(entry: DurableEntry | None) -> DurableEntry:
    """An entry's content, without the time it was written."""
    content: DurableEntry = {} if entry is None else entry.copy()
    content.pop("updated_at", None)
    return content


class DurablePlacementIndex:
    """Cross-boot fallback placement index stored in last-known-placements.json."""

    def __init__(self, path: Path | str) -> None:
        self.path: Path = Path(path)
        self.by_token: dict[str, DurableEntry] = {}
        self.by_cwd: dict[str, DurableEntry] = {}
        self.by_title: dict[str, DurableEntry] = {}
        self._dirty: bool = False
        self._load()

    def _load(self) -> None:
        try:
            data = parse_durable_index(self.path.read_text())
            self.by_token = dict(data.get("by_token") or {})
            self.by_cwd = dict(data.get("by_cwd") or {})
            self.by_title = dict(data.get("by_title") or {})
        except (OSError, ValueError):
            pass

    def _compact(self, table: dict[str, DurableEntry]) -> dict[str, DurableEntry]:
        if len(table) <= MAX_DURABLE_ENTRIES:
            return table
        items = sorted(table.items(), key=lambda kv: kv[1].get("updated_at", 0))
        return dict(items[-MAX_DURABLE_ENTRIES:])

    def record(self, window_entry: KittyWindow, place: Place | None, now: float | None = None) -> None:
        if place is None or not has_placement_target(place):
            return
        meta = extract_window_meta(window_entry)
        entry: DurableEntry = {}
        value = place.get("output")
        if value is not None:
            entry["output"] = value
        screen = place.get("screen")
        if screen is not None:
            entry["screen"] = screen
        desktops = place.get("desktops")
        if desktops is not None:
            entry["desktops"] = desktops
        desktop_names = place.get("desktopNames")
        if desktop_names is not None:
            entry["desktopNames"] = desktop_names
        x = place.get("x")
        if x is not None:
            entry["x"] = x
        y = place.get("y")
        if y is not None:
            entry["y"] = y
        width = place.get("width")
        if width is not None:
            entry["width"] = width
        height = place.get("height")
        if height is not None:
            entry["height"] = height
        minimized = place.get("minimized")
        if minimized is not None:
            entry["minimized"] = minimized
        tile = place.get("tile")
        if tile is not None:
            entry["tile"] = tile
        entry["updated_at"] = now if now is not None else time.time()

        def _put(table: dict[str, DurableEntry], key: str | None) -> None:
            if not key:
                return
            old = table.get(key)
            if _without_stamp(old) != _without_stamp(entry):
                table[key] = entry
                self._dirty = True

        for tok in meta["tokens"]:
            _put(self.by_token, tok)
        if meta["primary_cwd"] and _rel_to_home(meta["primary_cwd"]) not in ("", "/"):
            _put(self.by_cwd, meta["primary_cwd"])
        title = meta["title"]
        if title and not title.startswith("kitty-resurrect:") and title != "~":
            _put(self.by_title, title)

    def lookup(self, window_entry: KittyWindow) -> DurableEntry | None:
        meta = extract_window_meta(window_entry)
        for tok in meta["tokens"]:
            if tok in self.by_token:
                return self.by_token[tok].copy()
        if meta["primary_cwd"] and meta["primary_cwd"] in self.by_cwd:
            return self.by_cwd[meta["primary_cwd"]].copy()
        if meta["title"] and meta["title"] in self.by_title:
            return self.by_title[meta["title"]].copy()
        return None

    def save(self) -> None:
        if not self._dirty:
            return
        self.by_token = self._compact(self.by_token)
        self.by_cwd = self._compact(self.by_cwd)
        self.by_title = self._compact(self.by_title)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(".tmp-" + self.path.name)
        payload: DurableFile = {
            "by_token": self.by_token,
            "by_cwd": self.by_cwd,
            "by_title": self.by_title,
        }
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, self.path)
        self._dirty = False


def _place_from_clud_hint(hint: CludHint | None) -> Place | None:
    if not isinstance(hint, dict):
        return None
    out: Place = {}
    output_name = hint.get("output_name")
    if output_name:
        out["output"] = str(output_name)
    desktop_id = hint.get("desktop_id")
    if desktop_id:
        out["desktops"] = [str(desktop_id)]
    desktop_name = hint.get("desktop_name")
    workspace_group = hint.get("workspace_group")
    if desktop_name:
        out["desktopNames"] = [str(desktop_name)]
    elif workspace_group:
        out["desktopNames"] = [str(workspace_group)]
    return out if has_placement_target(out) else None


def resolve_window_placement(
    window_entry: KittyWindow,
    per_pid_places: dict[str, Place] | None,
    durable_index: DurablePlacementIndex | None,
    clud_hints: dict[str, CludHint] | None,
    existing_desktops: Sequence[Desktop] | None,
    explicit_map: Sequence[CwdRule] = DEFAULT_CWD_DESKTOP_MAP,
) -> PlacementResolution:
    """5-tier placement resolution for a restored Kitty OS window (#104).

    Returns `(placement_dict_or_None, source_label)`.
    """
    os_id = str(window_entry.get("id"))

    # Tier 1: exact per-PID placement-<pid>.json
    direct = per_pid_places.get(os_id) if per_pid_places else None
    if direct is not None and has_placement_target(direct):
        return PlacementResolution(direct.copy(), PlacementSource("per-pid"))

    # Tier 2: durable cross-boot last-known-placements.json
    if durable_index is not None:
        cached = durable_index.lookup(window_entry)
        if cached is not None and has_placement_target(cached):
            return PlacementResolution(cached, PlacementSource("durable-index"))

    meta = extract_window_meta(window_entry)

    # Tier 3: clud TerminalHint from ~/.clud/data.sqlite3
    if clud_hints:
        for tok in meta["tokens"]:
            p = _place_from_clud_hint(clud_hints.get(tok))
            if p is not None:
                return PlacementResolution(p, PlacementSource("clud-hint"))

    # Tier 4: CWD / repo name matched against existing KDE virtual desktops
    if meta["primary_cwd"]:
        desk = resolve_desktop_for_cwd(meta["primary_cwd"], existing_desktops, explicit_map=explicit_map)
        if desk is not None:
            return PlacementResolution({
                "desktops": [desk["id"]],
                "desktopNames": [desk.get("name") or ""],
            }, PlacementSource("cwd-map"))

    # Tier 5: dedicated virtual desktop creation for unassigned clud workspaces
    if meta["has_clud"] and meta["repo_name"]:
        return PlacementResolution({"createDesktopName": meta["repo_name"]},
                                   PlacementSource("dedicated-desktop"))

    return PlacementResolution(None, PlacementSource("unplaced"))


def build_clud_hint_updates(windows_state: Sequence[KittyWindow] | None,
                            placements: dict[str, Place] | None,
                            desktop_id_to_name: dict[str, str] | None = None) -> list[CludHintUpdate]:
    """Build batch payload for `clud resurrect set-hint --batch-json -`."""
    id_to_name = desktop_id_to_name or {}
    updates: list[CludHintUpdate] = []
    seen: set[str] = set()
    for win in windows_state or []:
        os_id = str(win.get("id"))
        place = placements.get(os_id) if placements else None
        if place is None or not has_placement_target(place):
            continue
        meta = extract_window_meta(win)
        if not meta["tokens"]:
            continue
        desktops = place.get("desktops") or []
        desktop_names = place.get("desktopNames") or []
        desktop_id = str(desktops[0]) if desktops else None
        desktop_name = (
            str(desktop_names[0])
            if desktop_names and desktop_names[0]
            else (id_to_name.get(desktop_id) if desktop_id else None)
        )
        output = place.get("output")
        output_name = str(output) if output else None
        for tok in meta["tokens"]:
            if tok in seen:
                continue
            seen.add(tok)
            item: CludHintUpdate = {"token": tok, "os_window_id": os_id}
            if desktop_id:
                item["desktop_id"] = desktop_id
            if desktop_name:
                item["desktop_name"] = desktop_name
            if output_name:
                item["output_name"] = output_name
            updates.append(item)
    return updates
