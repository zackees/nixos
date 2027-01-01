"""Save every kitty OS window as a session, so a crash does not lose them.

Loaded by tab_bar.py, including on SIGUSR1, so existing terminals participate.
Kitty's own serialize_state_as_session does the real work -- tabs, layouts,
split geometry, working directories -- one OS window at a time, so the
resurrect service can put each one back on its own screen and desktop.

The file lives in XDG_STATE_HOME, not the runtime dir: it has to survive a
reboot as well as a compositor crash.

All of this runs on kitty's main thread, which draws every terminal, so
nothing here touches /proc or the disk: kitty-worker (system/kitty-worker)
answers the process lookups and does every read and write.
"""
import enum
import json
import os
import re
from pathlib import Path
import shlex
import time
from typing import ContextManager, Protocol, TypedDict, cast

INTERVAL = 5.0
FOCUS_INTERVAL = 0.5
UNSERIALIZE = "kitty-unserialize-data="
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


class Agent(enum.Enum):
    """The commands whose panes are restored as the agent, not as a bare shell."""
    CLUD = "clud"
    CLAUDE = "claude"
    CODEX = "codex"


class UnserializeData(TypedDict, total=False):
    """The JSON kitty puts after kitty-unserialize-data= on a launch line."""
    id: int
    cmd_at_shell_startup: str | list[str] | None


class ProcInfo(TypedDict, total=False):
    """One process in kitty-worker's last reply; only the token is read here."""
    resurrect_token: str


class WindowRecord(TypedDict):
    """One OS window in the saved file."""
    id: int
    title: str
    session: str


class SnapshotFile(TypedDict):
    """The file the snapshot writes for this kitty process."""
    pid: int
    time: float
    windows: list[WindowRecord]


class LastWritten(TypedDict):
    """What the last snapshot and focus write were, to skip unchanged ones."""
    windows: list[WindowRecord] | None
    focus: int | None


class KittyWorker(Protocol):
    """The kitty-worker client methods and replies this module uses (kitty_async.Client)."""
    @property
    def groups(self) -> dict[int, list[int]]: ...
    @property
    def procs(self) -> dict[int, ProcInfo]: ...
    @property
    def files(self) -> dict[str, str | None]: ...
    def offline(self) -> ContextManager[None]: ...
    def read(self, path: str) -> None: ...
    def write(self, path: str | Path, text: str) -> None: ...


class KittyPane(Protocol):
    """The kitty window attribute the window metadata helpers use."""
    @property
    def user_vars(self) -> dict[str, str]: ...


def parse_agent(name: str) -> Agent | None:
    """The agent a command's basename names, or None for any other command."""
    for agent in Agent:
        if agent.value == name:
            return agent
    return None


def parse_unserialize(word: str) -> UnserializeData | None:
    """kitty's per-window JSON from one launch line; None when it is not an object."""
    raw: object = json.loads(word)
    if not isinstance(raw, dict):
        return None
    # A JSON object: string keys, and each value is read with .get() where it is used.
    return cast(UnserializeData, cast(object, raw))


def continue_agent(command, resurrect_token=None):
    """An agent re-run verbatim starts a fresh conversation; continue instead.

    kitty stores the command as a string when it came from shell integration
    and as an argv list otherwise; the answer keeps whichever form it got.
    """
    if isinstance(command, list):
        words = [str(w) for w in command]
    else:
        try:
            words = shlex.split(command)
        except ValueError:
            return command
    if not words:
        return command
    idx = 0
    while idx < len(words) and _ENV_ASSIGN.match(words[idx]):
        idx += 1
    if idx >= len(words):
        return command
    env_prefix = words[:idx]
    cmd_words = words[idx:]
    agent = parse_agent(os.path.basename(cmd_words[0]))
    if agent is Agent.CLUD:
        # Preserve an explicit --resurrect-token (talos-hq/clud#3286) or the
        # live CLUD_RESURRECT_TOKEN observed by kitty-worker so each pane
        # restores 1:1 to its DB-bound session instead of colliding on `-c 0`.
        token_flags = []
        harness = []
        i = 1
        while i < len(cmd_words):
            w = cmd_words[i]
            if w == "--resurrect-token" and i + 1 < len(cmd_words):
                token_flags = [w, cmd_words[i + 1]]
                i += 2
                continue
            if w.startswith("--resurrect-token="):
                token_flags = [w]
                i += 1
                continue
            if w in ("--codex", "--gemini", "--opencode", "--claude", "--antigravity", "--agy"):
                harness.append(w)
            elif w == "--harness" and i + 1 < len(cmd_words):
                harness.extend([w, cmd_words[i + 1]])
                i += 2
                continue
            elif w.startswith("--harness="):
                harness.append(w)
            i += 1
        if not token_flags and resurrect_token:
            token_flags = ["--resurrect-token", str(resurrect_token)]
        if token_flags:
            words = env_prefix + [cmd_words[0]] + harness + token_flags
        else:
            # `-c 0` picks the newest session in this directory straight away;
            # bare -c opens a picker, which a restore cannot answer. The harness
            # flag stays, so a codex/claude/agy pane continues the right harness.
            words = env_prefix + [cmd_words[0]] + harness + ["-c", "0"]
    elif agent is Agent.CLAUDE:
        words = env_prefix + [cmd_words[0], "--continue"]
    elif agent is Agent.CODEX:
        words = env_prefix + [cmd_words[0], "resume", "--last"]
    else:
        return command
    return words if isinstance(command, list) else shlex.join(words)


# One shell word, quoted or not; and the pieces inside one. Both are C regex
# scans, where shlex walks the line a character at a time in Python.
WORD = re.compile(r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^\s'"\\])+""")
PIECE = re.compile(r"""'([^']*)'|"((?:\\.|[^"\\])*)"|\\(.)|([^'"\\]+)""")


def unquote(word: str) -> str:
    return "".join(_unquote_piece(*m.groups("")) for m in PIECE.finditer(word))


def _unquote_piece(a: str, b: str, c: str, d: str) -> str:
    return a or (re.sub(r"\\(.)", r"\1", b) if b else c or d or "")


def continue_agents(lines: list[str], pane_tokens: dict[int | None, str] | None = None):
    # Only the unserialize word is touched. shlex.split over the whole line --
    # which carries kitty's per-pane JSON, ~20 KB -- cost 82 ms of kitty's
    # main thread per snapshot on an idle machine and 80-91 ms stalls every
    # 5 s (perf + py-spy, 2026-10-26).
    tokens = pane_tokens or {}
    out = []
    for line in lines:
        at = line.find(UNSERIALIZE) if line.startswith("launch ") else -1
        if at >= 0 and "cmd_at_shell_startup" in line:
            try:
                begin = line.rfind(" ", 0, at) + 1
                m = WORD.match(line, begin)
                if m is None:
                    raise ValueError("no shell word at the unserialize argument")
                word = unquote(m.group(0))
                data = parse_unserialize(word[len(UNSERIALIZE):])
                command = data.get("cmd_at_shell_startup") if data is not None else None
                if data is not None and command:
                    tok = tokens.get(data.get("id"))
                    data["cmd_at_shell_startup"] = continue_agent(
                        command, resurrect_token=tok
                    )
                    line = (line[:begin] + shlex.quote(UNSERIALIZE + json.dumps(data))
                            + line[m.end():])
            except Exception:
                pass  # An unrecognised line is saved as kitty wrote it.
        out.append(line)
    return out


# pyrighter: edge (kitty's user_vars is the untyped bag of window metadata)
def user_var(window: KittyPane, key: str) -> str | None:
    return window.user_vars.get(key)


# pyrighter: edge (kitty's user_vars is the untyped bag of window metadata)
def set_user_var(window: KittyPane, key: str, value: str) -> None:
    window.user_vars[key] = value


# pyrighter: edge (kitty's user_vars is the untyped bag of window metadata)
def del_user_var(window: KittyPane, key: str) -> None:
    del window.user_vars[key]


def pane_resurrect_token(window, worker: KittyWorker):
    """Live CLUD_RESURRECT_TOKEN for `window` from kitty-worker's cache, or None."""
    try:
        pgid = os.tcgetpgrp(window.child.child_fd)
    except (OSError, TypeError, AttributeError):
        pgid = -1
    if pgid > 0:
        pids = worker.groups.get(pgid) or [pgid]
        for pid in reversed(pids):
            info = worker.procs.get(pid)
            tok = info.get("resurrect_token") if info else None
            if tok:
                return tok
    return None


def install():
    from kitty.boss import get_boss
    from kitty.fast_data_types import (add_timer, current_focused_os_window_id,
                                       get_os_window_title, remove_timer,
                                       set_os_window_title)
    from kitty.session import parse_save_as_options_spec_args

    boss = get_boss()
    for name in ("resurrect_timer", "resurrect_focus_timer"):
        old = getattr(boss, name, None)
        if old is not None:
            remove_timer(old)

    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    pid = os.getpid()
    path = Path(base) / "kitty-resurrect" / f"kitty-{pid}.json"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    focus_path = Path(runtime) / f"kitty-resurrect-focus-{pid}" if runtime else None
    # With shell integration this records what each shell is running, so a
    # pane sitting in clud comes back in clud (see continue_agents).
    opts = parse_save_as_options_spec_args(["--use-foreground-process", "--save-only"])[0]
    last = LastWritten(windows=None, focus=None)

    def snapshot(_timer_id):
        try:
            windows: list[WindowRecord] = []
            worker: KittyWorker | None = getattr(boss, "kitty_worker", None)
            if worker is None:
                return
            # Collect per-pane CLUD_RESURRECT_TOKENs before serializing so kitty
            # also persists `--var=clud_resurrect=<tok>` in window metadata.
            pane_tokens: dict[int | None, str] = {}
            for _os_id, manager in list(boss.os_window_map.items()):
                for tab in manager.tabs:
                    for w in tab.windows:
                        tok = pane_resurrect_token(w, worker)
                        if tok:
                            set_user_var(w, "clud_resurrect", tok)
                            pane_tokens[w.id] = tok
                        else:
                            saved = user_var(w, "clud_resurrect")
                            if saved:
                                pane_tokens[w.id] = saved
            # Each pane's foreground process comes from kitty-worker's last
            # reply. Left to itself kitty scans all of /proc per pane -- ~1.3 s
            # of this thread per snapshot under a build (py-spy, 2026-10-25).
            with worker.offline():
                serialized = [(os_id, manager, manager.serialize_state_as_session(
                    str(path), None, opts, is_first=True))
                    for os_id, manager in list(boss.os_window_map.items())]
            for os_id, manager, lines in serialized:
                if not lines:
                    continue
                active = manager.active_window
                title = get_os_window_title(os_id) or (active.title if active else "")
                windows.append(WindowRecord(id=os_id, title=title,
                                            session="\n".join(continue_agents(lines, pane_tokens)) + "\n"))
            # An empty map is kitty shutting down, not the state to restore.
            if not windows or windows == last["windows"]:
                return
            last["windows"] = windows
            worker.write(path, json.dumps(SnapshotFile(pid=pid, time=time.time(), windows=windows)))
        except Exception:
            pass  # Saving state must never stop the terminal from drawing.

    def unpin():
        # A restore marks each OS window's first pane with a unique tag
        # (--var=kitty_resurrect=TAG). Shown as the OS window's title, it is
        # what lets KWin tell otherwise identical windows apart and give each
        # its own place. Once placed, the service lists the tag in the unpin
        # file and the title goes back to following the shell. Not a session
        # `os_window_title`: kitty pins that one for the window's lifetime.
        worker: KittyWorker | None = getattr(boss, "kitty_worker", None)
        if worker is None or not runtime:
            return
        unpin_path = str(Path(runtime) / "kitty-resurrect-unpin")
        worker.read(unpin_path)  # the answer is used on the next tick
        placed = set((worker.files.get(unpin_path) or "").split())
        try:
            for os_id, manager in list(boss.os_window_map.items()):
                for tab in manager.tabs:
                    for w in tab.windows:
                        tag = user_var(w, "kitty_resurrect")
                        if not tag:
                            continue
                        if tag in placed:
                            # Kept under another name: it ties this OS window
                            # to its saved place after the title lets go.
                            set_user_var(w, "kitty_resurrected", tag)
                            del_user_var(w, "kitty_resurrect")
                            set_os_window_title(os_id, "")
                        elif get_os_window_title(os_id) != tag:
                            set_os_window_title(os_id, tag)
        except Exception:
            pass

    def focus(_timer_id):
        # The service pairs this with KWin's active window to learn which
        # KWin window is which OS window; titles alone are ambiguous.
        unpin()
        try:
            focused = current_focused_os_window_id()
            if focus_path and focused > 0 and focused != last["focus"]:
                last["focus"] = focused
                worker: KittyWorker | None = getattr(boss, "kitty_worker", None)
                if worker is not None:
                    worker.write(focus_path, str(focused))
        except Exception:
            pass

    boss.resurrect_timer = add_timer(snapshot, INTERVAL, True)
    boss.resurrect_focus_timer = add_timer(focus, FOCUS_INTERVAL, True)
    snapshot(None)
