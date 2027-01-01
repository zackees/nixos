"""Durable placement fallback, CWD/repo virtual desktop routing, and clud hint sync.

Pure Python, no D-Bus, so every rule is unit-tested (test_placement.py) and
service.py delegates placement resolution here (#103, #104).
"""
import json
import os
import re
import shlex
import time
from pathlib import Path

UNSERIALIZE = "kitty-unserialize-data="
TOKEN_VAR_RE = re.compile(r"--var=clud_resurrect=([^\s'\"]+)")
# The restore tag, while it is still the title and after kitty released it.
TAG_VAR_RE = re.compile(r"--var=kitty_resurrect(?:ed)?=([^\s'\"]+)")
TOKEN_FLAG_RE = re.compile(r"--resurrect-token(?:=|\s+)([^\s'\"]+)")
HOME = os.path.expanduser("~")

# Longest-prefix rules for multi-word / aliased KDE virtual desktop names.
# Evaluated before automatic case-insensitive repo basename matching.
DEFAULT_CWD_DESKTOP_MAP = (
    ("/dev/forge-ci/soldr", "Soldr/Zccache"),
    ("/dev/forge-ci/zccache", "Soldr/Zccache"),
    ("/dev/forge-ci", "forge-ci"),
    ("/dev/talos-hq/hermes", "Hermes"),
    ("/dev/talos-hq/clud", "Clud"),
    ("/dev/talos-hq", "talos-hq"),
    ("/dev/hermes", "Hermes"),
    ("/dev/nixos", "NixOS & Hermes"),
    ("/dev/fastled", "FastLED"),
    ("/dev/twp", "TWP"),
    ("/dev/clud", "Clud"),
    ("/dev/obs-rust", "obs-rust"),
    ("/dev/zachvorhies_com", "zach vorhies"),
)

MAX_DURABLE_ENTRIES = 256


def _norm_path(path):
    if not path:
        return ""
    p = os.path.expanduser(str(path).strip())
    return os.path.normpath(p)


def _home_dir():
    return _norm_path(os.path.expanduser("~"))


def _rel_to_home(norm_path):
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


def _norm_key(name):
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _strip_trailing_digits(name):
    return re.sub(r"\d+$", "", name)


def extract_window_meta(window_entry):
    """Parse a serialized kitty-<pid>.json window entry for routing metadata."""
    session = str(window_entry.get("session") or "")
    title = str(window_entry.get("title") or "")
    tokens = []
    seen_tokens = set()
    cwds = []
    has_clud = False

    for line in session.splitlines():
        if line.startswith("cd "):
            wd = _norm_path(line[3:].strip())
            if wd and wd not in cwds:
                cwds.append(wd)
        if line.startswith("launch "):
            for tok in TOKEN_VAR_RE.findall(line):
                if tok and tok not in seen_tokens:
                    seen_tokens.add(tok)
                    tokens.append(tok)
                    has_clud = True
            for tok in TOKEN_FLAG_RE.findall(line):
                if tok and tok not in seen_tokens:
                    seen_tokens.add(tok)
                    tokens.append(tok)
                    has_clud = True
            if UNSERIALIZE in line:
                try:
                    for word in shlex.split(line):
                        if word.startswith(UNSERIALIZE):
                            data = json.loads(word[len(UNSERIALIZE):])
                            cmd = data.get("cmd_at_shell_startup")
                            if isinstance(cmd, list):
                                cmd_str = " ".join(str(w) for w in cmd)
                            else:
                                cmd_str = str(cmd or "")
                            if "clud" in cmd_str:
                                has_clud = True
                            for tok in TOKEN_FLAG_RE.findall(cmd_str):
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


def has_placement_target(place):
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

def _ident(screen):
    return tuple(str(screen.get(k) or "") for k in ("make", "model", "serial"))


def _near(a, b, keys):
    return all(a.get(k) is not None and b.get(k) is not None and abs(a[k] - b[k]) <= 2
               for k in keys)


def match_output(place, outputs):
    """The live output `place` belongs on, or None while it is not connected."""
    name = (place or {}).get("output")
    if not name:
        return None
    outputs = outputs or []
    named = next((o for o in outputs if o.get("name") == name), None)
    want = place.get("screen")
    if not isinstance(want, dict):
        return named   # saved before screens were recorded
    size, rect = ("width", "height"), ("x", "y", "width", "height")
    if not any(_ident(want)):
        return named or next((o for o in outputs if _near(o, want, rect)), None)
    twins = [o for o in outputs if _ident(o) == _ident(want)]
    for group in ([o for o in twins if _near(o, want, rect)],
                  [o for o in twins if o.get("name") == name],
                  [o for o in twins if _near(o, want, size)],
                  twins,
                  # Another monitor standing exactly where that one stood.
                  [o for o in outputs if _near(o, want, rect)]):
        if len(group) == 1:
            return group[0]
    # The port may now carry a different monitor: say "not here" rather than
    # guess, and the place is kept until the right one returns. Only a port
    # whose monitor reports no EDID gets the benefit of the doubt.
    return named if named and not any(_ident(named)) else None


def live_desktops(place, existing):
    """Ids of the desktops `place` names that exist, by id and then by name."""
    ids = {d["id"] for d in existing or []}
    found = [d for d in (place or {}).get("desktops") or [] if d in ids]
    if found:
        return found
    names = [str(n).strip().lower() for n in (place or {}).get("desktopNames") or [] if n]
    return [d["id"] for d in existing or [] if str(d.get("name") or "").strip().lower() in names]


def for_outputs(place, outputs):
    """`place` as KWin should apply it on today's monitors.

    With its monitor missing only the desktop is left: the right desktop on
    the wrong screen beats everything piled on the first one.
    """
    if not place:
        return place
    out = {k: v for k, v in place.items() if k != "screen"}
    if not place.get("output"):
        return out
    target = match_output(place, outputs)
    if target is None:
        for k in ("output", "x", "y", "width", "height", "tile"):
            out.pop(k, None)
        return out
    out["output"] = target["name"]
    screen = place.get("screen") or {}
    for k in ("x", "y"):
        if out.get(k) is not None and screen.get(k) is not None and target.get(k) is not None:
            out[k] += target[k] - screen[k]
    return out


def in_place(intent, observed, outputs, existing_desktops):
    """Is the window on the screen and desktop `intent` asks for, as far as
    both exist right now?"""
    target = match_output(intent, outputs)
    if target is not None and observed.get("output") != target["name"]:
        return False
    want = live_desktops(intent, existing_desktops)
    return not want or set(want) == set(observed.get("desktops") or [])


def reconcile(intent, observed, outputs, existing_desktops, moved, settled, held):
    """What to remember for a window: `(place, held)`.

    Where a window *is* only becomes where it *belongs* when the user moved it
    or when it already sat in its place. A failed restore, a missing monitor
    and KWin reshuffling windows during a hotplug all put windows somewhere
    nobody chose; recording that is how one bad boot (2026-12-31) turned into
    every later boot restoring all terminals onto one desktop. Such a window
    is `held`: its intent stands and the service keeps trying to honour it.
    """
    if moved or not has_placement_target(intent):
        return observed, False
    if not settled:
        return intent, True
    if intent.get("output") and match_output(intent, outputs) is None:
        return intent, True
    if in_place(intent, observed, outputs, existing_desktops):
        return observed, False
    return (intent, True) if held else (observed, False)


def _match_existing_desktop(name, existing_desktops):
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


def resolve_desktop_for_cwd(cwd, existing_desktops, explicit_map=DEFAULT_CWD_DESKTOP_MAP):
    """Map a working directory to an existing KDE desktop dict, or None."""
    norm = _norm_path(cwd)
    rel = _rel_to_home(norm)
    if not norm or rel in ("", "/"):
        return None

    # Longest explicit rule prefix match first.
    best_name = None
    best_len = -1
    for prefix, desktop_name in explicit_map:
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


class DurablePlacementIndex:
    """Cross-boot fallback placement index stored in last-known-placements.json."""

    def __init__(self, path):
        self.path = Path(path)
        self.by_token = {}
        self.by_cwd = {}
        self.by_title = {}
        self._dirty = False
        self._load()

    def _load(self):
        try:
            data = json.loads(self.path.read_text())
            if isinstance(data, dict):
                self.by_token = dict(data.get("by_token") or {})
                self.by_cwd = dict(data.get("by_cwd") or {})
                self.by_title = dict(data.get("by_title") or {})
        except (OSError, ValueError):
            pass

    def _compact(self, table):
        if len(table) <= MAX_DURABLE_ENTRIES:
            return table
        items = sorted(table.items(), key=lambda kv: kv[1].get("updated_at", 0))
        return dict(items[-MAX_DURABLE_ENTRIES:])

    def record(self, window_entry, place, now=None):
        if not has_placement_target(place):
            return
        meta = extract_window_meta(window_entry)
        entry = {
            k: place.get(k)
            for k in ("output", "screen", "desktops", "desktopNames", "x", "y", "width", "height", "minimized", "tile")
            if place.get(k) is not None
        }
        entry["updated_at"] = now if now is not None else time.time()

        def _put(table, key):
            if not key:
                return
            old = table.get(key)
            old_cmp = {k: v for k, v in (old or {}).items() if k != "updated_at"}
            new_cmp = {k: v for k, v in entry.items() if k != "updated_at"}
            if old_cmp != new_cmp:
                table[key] = entry
                self._dirty = True

        for tok in meta["tokens"]:
            _put(self.by_token, tok)
        if meta["primary_cwd"] and _rel_to_home(meta["primary_cwd"]) not in ("", "/"):
            _put(self.by_cwd, meta["primary_cwd"])
        title = meta["title"]
        if title and not title.startswith("kitty-resurrect:") and title != "~":
            _put(self.by_title, title)

    def lookup(self, window_entry):
        meta = extract_window_meta(window_entry)
        for tok in meta["tokens"]:
            if tok in self.by_token:
                return dict(self.by_token[tok])
        if meta["primary_cwd"] and meta["primary_cwd"] in self.by_cwd:
            return dict(self.by_cwd[meta["primary_cwd"]])
        if meta["title"] and meta["title"] in self.by_title:
            return dict(self.by_title[meta["title"]])
        return None

    def save(self):
        if not self._dirty:
            return
        self.by_token = self._compact(self.by_token)
        self.by_cwd = self._compact(self.by_cwd)
        self.by_title = self._compact(self.by_title)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(".tmp-" + self.path.name)
        tmp.write_text(json.dumps({
            "by_token": self.by_token,
            "by_cwd": self.by_cwd,
            "by_title": self.by_title,
        }))
        os.replace(tmp, self.path)
        self._dirty = False


def _place_from_clud_hint(hint):
    if not isinstance(hint, dict):
        return None
    out = {}
    if hint.get("output_name"):
        out["output"] = str(hint["output_name"])
    if hint.get("desktop_id"):
        out["desktops"] = [str(hint["desktop_id"])]
    if hint.get("desktop_name"):
        out["desktopNames"] = [str(hint["desktop_name"])]
    elif hint.get("workspace_group"):
        out["desktopNames"] = [str(hint["workspace_group"])]
    return out if has_placement_target(out) else None


def resolve_window_placement(
    window_entry,
    per_pid_places,
    durable_index,
    clud_hints,
    existing_desktops,
    explicit_map=DEFAULT_CWD_DESKTOP_MAP,
):
    """5-tier placement resolution for a restored Kitty OS window (#104).

    Returns `(placement_dict_or_None, source_label)`.
    """
    os_id = str(window_entry.get("id"))

    # Tier 1: exact per-PID placement-<pid>.json
    direct = (per_pid_places or {}).get(os_id)
    if has_placement_target(direct):
        return dict(direct), "per-pid"

    # Tier 2: durable cross-boot last-known-placements.json
    if durable_index is not None:
        cached = durable_index.lookup(window_entry)
        if has_placement_target(cached):
            return cached, "durable-index"

    meta = extract_window_meta(window_entry)

    # Tier 3: clud TerminalHint from ~/.clud/data.sqlite3
    if clud_hints:
        for tok in meta["tokens"]:
            p = _place_from_clud_hint(clud_hints.get(tok))
            if p is not None:
                return p, "clud-hint"

    # Tier 4: CWD / repo name matched against existing KDE virtual desktops
    if meta["primary_cwd"]:
        desk = resolve_desktop_for_cwd(meta["primary_cwd"], existing_desktops, explicit_map=explicit_map)
        if desk is not None:
            return {
                "desktops": [desk["id"]],
                "desktopNames": [desk.get("name") or ""],
            }, "cwd-map"

    # Tier 5: dedicated virtual desktop creation for unassigned clud workspaces
    if meta["has_clud"] and meta["repo_name"]:
        return {"createDesktopName": meta["repo_name"]}, "dedicated-desktop"

    return None, "unplaced"


def build_clud_hint_updates(windows_state, placements, desktop_id_to_name=None):
    """Build batch payload for `clud resurrect set-hint --batch-json -`."""
    id_to_name = desktop_id_to_name or {}
    updates = []
    seen = set()
    for win in windows_state or []:
        os_id = str(win.get("id"))
        place = (placements or {}).get(os_id)
        if not has_placement_target(place):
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
        output_name = str(place["output"]) if place.get("output") else None
        for tok in meta["tokens"]:
            if tok in seen:
                continue
            seen.add(tok)
            item = {"token": tok, "os_window_id": os_id}
            if desktop_id:
                item["desktop_id"] = desktop_id
            if desktop_name:
                item["desktop_name"] = desktop_name
            if output_name:
                item["output_name"] = output_name
            updates.append(item)
    return updates
