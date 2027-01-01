# Custom tab bar: stock powerline tabs, plus a permanent reminder on the
# right telling you where the cheat sheet and the command palette live.
import os
import runpy
from time import monotonic
from typing import Callable, ContextManager, Protocol, Sized, cast

from kitty.tab_bar import as_rgb, draw_tab_with_powerline
from kitty.window_title_bar import clear_caches as clear_pane_title_cache


class _WorkerClient(Protocol):
    # The kitty-worker client members this module uses (system/kitty-worker).
    procs: Sized

    def offline(self) -> ContextManager[None]: ...


# pyrighter: edge -- runpy returns each module's namespace untyped; this is
# where its 'install' hook is given the type the module defines for it.
def parse_install_hook(namespace: dict[str, object]) -> Callable[[], object]:
    return cast(Callable[[], object], namespace['install'])


# Kitty reloads this module on SIGUSR1 but does not invalidate the custom pane
# title module itself. Invalidate it here so both title renderers reload together.
clear_pane_title_cache()

# kitty-worker's client first: everything below asks it instead of touching
# /proc or the disk on kitty's main thread, which draws every terminal (see
# system/kitty-worker). Reloaded with this module on SIGUSR1.
_worker_client = '/run/current-system/sw/share/kitty-worker/kitty_async.py'
_worker: _WorkerClient | None = None
if os.path.isfile(_worker_client):  # io-ok: module load, not a timer or draw
    try:
        _worker = cast(_WorkerClient | None, parse_install_hook(runpy.run_path(_worker_client))())
    except Exception:
        _worker = None  # Without it labels go stale; terminals still draw.

# Reloading kitty re-imports this module even for already open windows. The
# helper publishes read-only pane identities for launch placement (issue #14).
_origin_bridge = '/run/current-system/sw/share/launch-origin/kitty_bridge.py'
if os.path.isfile(_origin_bridge):  # io-ok: module load
    try:
        parse_install_hook(runpy.run_path(_origin_bridge))()
    except Exception:
        pass  # An optional placement helper must not break the tab bar.

# Saves each OS window as a session so kitty-resurrect can bring them back
# after a crash, onto the screen and desktop they were on.
_resurrect = '/run/current-system/sw/share/kitty-resurrect/kitty_snapshot.py'
if os.path.isfile(_resurrect):  # io-ok: module load
    try:
        parse_install_hook(runpy.run_path(_resurrect))()
    except Exception:
        pass  # Crash recovery must not break the tab bar either.

KEY = 0xfdbc4b   # amber, matches color11
LBL = 0x7f8c8d   # Breeze inactive-tab grey

# (text, colour) segments, drawn right-aligned after the last tab
HINT = (
    ('  Super+/ ', KEY), ('keys', LBL),
    ('   Ctrl+Shift+M ', KEY), ('menu  ', LBL),
)
HINT_LEN = sum(len(t) for t, _ in HINT)


HOME = os.path.expanduser('~')
# Foreground processes that mean "sitting at a prompt", not "running something".
SHELLS = frozenset(('bash', 'zsh', 'fish', 'sh', 'dash', 'ksh'))
# Leading elision when the path is deeper than this many components.
WD_MAX_PARTS = 4

# The foreground program and fallback directory come from kitty-worker's last
# reply (offline() swaps kitty's /proc lookups for it), never from /proc on
# this thread. Cached per pane for 500 ms; OSC 7 directories stay immediate.
FOREGROUND_TTL = 0.5
_foreground_cache = {}


def _foreground_info(w):
    if w is None:
        return '', ''
    key = (w.id, w.child.pid)
    now = monotonic()
    cached = _foreground_cache.get(key)
    if cached is not None and now - cached[0] < FOREGROUND_TTL:
        return cached[1], cached[2]

    if _worker is None:
        return '', ''
    with _worker.offline():
        exe = os.path.basename(w.get_exe_of_child() or '')
        wd = w.get_cwd_of_child(oldest=True) or w.get_cwd_of_child() or ''
    if len(_foreground_cache) >= 256:
        _foreground_cache.clear()
    # Start the TTL after the lookup so even a slow scan cannot consume it.
    _foreground_cache[key] = (monotonic(), exe, wd)
    return exe, wd


def _pane_exe(w):
    return _foreground_info(w)[0]


def _short_wd(wd):
    """`/home/niteris/dev/nixos` -> `~/dev/nixos`, deep paths elided in front."""
    if wd == HOME:
        return '~'
    if wd.startswith(HOME + os.sep):
        wd = '~' + wd[len(HOME):]
    parts = wd.split(os.sep)
    if len(parts) > WD_MAX_PARTS:
        parts = ['\u2026'] + parts[-(WD_MAX_PARTS - 1):]
    return os.sep.join(parts) or os.sep


def _pane_wd(w):
    """The directory a pane should be labelled with, for kitty Window `w`.

    Not `get_cwd_of_child()`: that is the cwd of the *foreground* process, so
    while Claude Code shells out to `wl-copy` (spawned with cwd `/`) every
    label flipped to `/ · wl-copy`. Prefer, in order: the directory the shell
    last reported over OSC 7 (shell integration; stays put while children
    run), the cwd of the oldest child (the shell itself), and only then the
    foreground process.
    """
    if w is None:
        return ''
    try:
        from kitty.window import path_from_osc7_url
        reported = w.screen.last_reported_cwd
        if reported:
            wd = path_from_osc7_url(reported)
            if wd:
                return wd
    except Exception:
        pass
    return _foreground_info(w)[1]


def draw_title(data):
    """Tab label, reached from kitty.conf as `{custom}` in tab_title_template.

    kitty's own `{title}` is whatever the shell last set with OSC 2, which its
    shell integration flips between the cwd at the prompt and the *name of the
    running command* while one runs -- so the directory disappears exactly when
    a long build makes you want to know which tab it is in. Take the directory
    from kitty's own OSC 7 tracking instead, which is always current, and add
    the command beside it rather than in place of it.

    Falls back to `{title}` when kitty has no cwd for the window: ssh, a pager
    launched with `launch`, or any child that never reported one.
    """
    tab = data['tab']  # pyright: ignore[reportUntypedDictAccess]  # kitty's untyped eval-locals dict (load_custom_draw_title)
    # tab.active_wd is the foreground process's cwd (see _pane_wd); resolve
    # the active window and ask for the shell's directory instead.
    w = None
    wd = ''
    try:
        from kitty.boss import get_boss
        live_tab = get_boss().tab_for_id(tab.tab_id)
        w = live_tab.active_window if live_tab is not None else None
        wd = _pane_wd(w)
    except Exception:
        wd = ''
    if not wd:
        return data['title']  # pyright: ignore[reportUntypedDictAccess]  # kitty's untyped eval-locals dict (load_custom_draw_title)
    exe = _pane_exe(w)
    if exe and exe not in SHELLS:
        return '%s \u00b7 %s' % (_short_wd(wd), exe)
    return _short_wd(wd)


def draw_tab(draw_data, screen, tab, before, max_tab_length, index, is_last,
             extra_data):
    end = draw_tab_with_powerline(
        draw_data, screen, tab, before, max_tab_length, index, is_last,
        extra_data)
    # for_layout passes measure tab widths via cursor.x - never draw then.
    if is_last and not extra_data.for_layout:
        start = screen.columns - HINT_LEN
        if start > screen.cursor.x + 1:
            screen.cursor.x = start
            screen.cursor.bg = as_rgb(int(draw_data.default_bg))
            screen.cursor.bold = screen.cursor.italic = False
            for text, colour in HINT:
                screen.cursor.fg = as_rgb(colour)
                screen.draw(text)
    return end


# ── OS window title: folder, program and full path ──
# KWin's title bar and the task manager show the OS window's title, which
# kitty otherwise copies from the active pane's OSC 2: the bare command
# ("clud -c") while something runs, so a row of agent windows all read the
# same. Compose it here instead, most distinguishing part first, because a
# narrow title bar or a task-manager entry keeps only the start of it:
#   nixos · clud -c — ~/dev/nixos     (a program running)
#   nixos — ~/dev/nixos               (at the prompt)
# The full path goes last, where elision costs least. kitty-resurrect and
# launch-origin match KWin captions against get_os_window_title(), so a
# title that names the directory makes those matches less ambiguous too.
TITLE_INTERVAL = 1.0
TITLE_CMD_MAX = 48


def _os_title(wd, cmd):
    """Pure: compose an OS-window title from a directory and a pane title."""
    short = _short_wd(wd)
    name = '~' if wd == HOME else (os.path.basename(wd.rstrip(os.sep)) or os.sep)
    cmd = ' '.join((cmd or '').split())
    # At a prompt the shell's title is the directory itself; drop it.
    if cmd in (wd, short) or (cmd.startswith(('~', '/')) and ' ' not in cmd):
        cmd = ''
    if len(cmd) > TITLE_CMD_MAX:
        cmd = cmd[:TITLE_CMD_MAX - 1] + '…'
    head = '%s · %s' % (name, cmd) if cmd else name
    # `~` and `/` are already the whole path; do not repeat them.
    return head if name == short else '%s — %s' % (head, short)


def _install_os_titles():
    from kitty.boss import get_boss
    from kitty.fast_data_types import add_timer, remove_timer, set_os_window_title

    boss = get_boss()
    old = getattr(boss, 'os_title_timer', None)
    if old is not None:
        remove_timer(old)
    owned = getattr(boss, 'os_title_owned', None)
    if owned is None:
        owned = boss.os_title_owned = {}

    def tick(_timer_id):
        try:
            live = set(boss.os_window_map)
            for os_id in list(owned):
                if os_id not in live:
                    del owned[os_id]
            for os_id, manager in list(boss.os_window_map.items()):
                tab = manager.active_tab
                # kitty-resurrect pins a restore tag as the title until KWin
                # has placed the window; leave the title alone until then.
                if tab is None or any(w.user_vars.get('kitty_resurrect')  # pyright: ignore[reportUntypedDictAccess]  # kitty's untyped user_vars dict
                                      for t in manager.tabs for w in t.windows):
                    owned.pop(os_id, None)
                    continue
                w = tab.active_window
                wd = _pane_wd(w)
                if not wd:
                    # ssh or a child with no cwd: kitty's own title again.
                    if owned.pop(os_id, None) is not None:
                        set_os_window_title(os_id, '')
                    continue
                title = _os_title(wd, w.title if w is not None else '')
                if owned.get(os_id) != title:
                    owned[os_id] = title
                    set_os_window_title(os_id, title)
        except Exception:
            pass  # A title must never stop the terminal from drawing.

    boss.os_title_timer = add_timer(tick, TITLE_INTERVAL, True)
    tick(None)


try:
    _install_os_titles()
except Exception:
    pass


# ── Guard against runaway split/launch repeats ──
# Two kitty behaviours combine on Wayland to turn a single F5/F6 press into
# dozens of 1-line splits:
#   1. `launch --cwd=current` (and `new_*_with_cwd`) calls CwdRequest, which
#      runs up to three uncached full `/proc` scans on kitty's main thread
#      whenever the active pane is running a program (`at_prompt == False`).
#      With ~2400 processes that stalls the UI loop for ~300 ms — longer than
#      KDE's 250 ms Wayland key-repeat delay — so client-side repeat fires
#      before kitty drains the `wl_keyboard` release event.
#   2. `Mappings.dispatch_possible_special_key` fires `map` actions on both
#      `GLFW_PRESS` and `GLFW_REPEAT`, so every repeat spawns another split,
#      extending the stall in a self-sustaining loop.
# Fix both: keep CwdRequest on kitty-worker's cache, and consume `GLFW_REPEAT`
# for one-shot pane/tab/window lifecycle actions while leaving repeatable
# shortcuts (resize, scroll, font size, focus moves) untouched.
NO_REPEAT_ACTIONS = frozenset((
    'launch',
    'new_window', 'new_window_with_cwd',
    'new_os_window', 'new_os_window_with_cwd',
    'new_tab', 'new_tab_with_cwd',
    'close_window', 'close_window_with_confirmation',
    'close_other_windows_in_tab', 'close_tab', 'close_os_window',
    'detach_window', 'detach_tab',
    'toggle_layout', 'goto_layout',
))


def _action_names(definition):
    """Yield the kitty action verb(s) named by a keymap definition."""
    parts = (definition or '').split(None, 1)
    if not parts:
        return
    verb = parts[0]
    if verb == 'combine' and len(parts) > 1:
        rest = parts[1].split(None, 1)
        if len(rest) == 2:
            sep, body = rest
            for chunk in body.split(sep):
                yield from _action_names(chunk.strip())
        return
    yield verb


def _is_no_repeat_action(definition):
    return any(name in NO_REPEAT_ACTIONS for name in _action_names(definition))


def _install_no_repeat_shortcuts():
    from kitty.fast_data_types import GLFW_REPEAT
    from kitty.keys import Mappings, get_shortcut

    original = getattr(Mappings.dispatch_possible_special_key, '__wrapped__',
                       Mappings.dispatch_possible_special_key)

    def dispatch(self, ev):
        if ev.action == GLFW_REPEAT:
            try:
                is_root = not self.keyboard_mode_stack
                mode = self.keyboard_modes[''] if is_root else self.keyboard_mode_stack[-1]  # pyright: ignore[reportUntypedDictAccess]  # kitty's untyped keyboard_modes dict, root mode key
                key_action = get_shortcut(mode.keymap, ev)
                if key_action is None and self.global_shortcuts_map:
                    key_action = get_shortcut(self.global_shortcuts_map, ev)
                if key_action is not None:
                    final_actions = self.matching_key_actions(key_action)
                    if (final_actions and not final_actions[0].is_sequence
                            and _is_no_repeat_action(final_actions[0].definition)):
                        return True
            except Exception:
                pass
        return original(self, ev)

    dispatch.__wrapped__ = original  # pyright: ignore[reportFunctionMemberAccess]  # kitty's reload unwraps this via getattr; functions take no declared attribute
    Mappings.dispatch_possible_special_key = dispatch


def _install_offline_cwd():
    import kitty.boss as _boss_mod
    from kitty.window import CwdRequest

    getter = CwdRequest.cwd_of_child.fget
    if getter is None:
        raise RuntimeError('kitty CwdRequest.cwd_of_child has no getter')
    orig_fget: Callable[[CwdRequest], str] = getattr(getter, '__wrapped__', getter)

    def cwd_of_child(self):
        boss = _boss_mod.get_boss()
        worker: _WorkerClient | None = getattr(boss, 'kitty_worker', None) if boss is not None else None
        if worker is not None and worker.procs:
            with worker.offline():
                ans = orig_fget(self)
                if ans:
                    return ans
                w = self.window
                if w is not None:
                    return self.usable_reported_cwd(w) or getattr(w.child, 'cwd', '') or ''
                return ''
        return orig_fget(self)

    cwd_of_child.__wrapped__ = orig_fget  # pyright: ignore[reportFunctionMemberAccess]  # kitty's reload unwraps this via getattr; functions take no declared attribute
    CwdRequest.cwd_of_child = property(cwd_of_child)  # pyright: ignore[reportAttributeAccessIssue]  # deliberate replacement of kitty's read-only property with the offline-aware getter

    orig_modify = getattr(CwdRequest.modify_argv_for_launch_with_cwd, '__wrapped__',
                          CwdRequest.modify_argv_for_launch_with_cwd)

    def modify_argv_for_launch_with_cwd(self, argv, env=None, hold_after_ssh=False):
        boss = _boss_mod.get_boss()
        worker: _WorkerClient | None = getattr(boss, 'kitty_worker', None) if boss is not None else None
        if worker is not None and worker.procs:
            with worker.offline():
                return orig_modify(self, argv, env, hold_after_ssh)
        return orig_modify(self, argv, env, hold_after_ssh)

    modify_argv_for_launch_with_cwd.__wrapped__ = orig_modify  # pyright: ignore[reportFunctionMemberAccess]  # kitty's reload unwraps this via getattr; functions take no declared attribute
    CwdRequest.modify_argv_for_launch_with_cwd = modify_argv_for_launch_with_cwd


try:
    _install_no_repeat_shortcuts()
    _install_offline_cwd()
except Exception:
    pass
