"""No-UI Kitty kitten for Talos Vox immediate split capture & same-OS-window recall."""

from kittens.tui.handler import result_handler


def main(args):
    pass


def _resolve_manager(boss, os_id, title, get_os_window_title):
    """Resolve the target OS window manager for `title` (KWin's w.caption).

    Matches Kitty's OS window title (get_os_window_title) first, falling back to
    the active pane title only for OS windows whose OS title is empty. Fails
    closed (returns (None, None)) whenever a non-empty target title is unmatched
    or ambiguous, rather than guessing current_focused_os_window_id().
    """
    if not title:
        return os_id, boss.os_window_map.get(os_id)

    matches = []
    for candidate_id, candidate in boss.os_window_map.items():
        if candidate.active_tab is None:
            continue
        os_title = get_os_window_title(candidate_id) or ""
        if os_title:
            effective = os_title
        else:
            cand_active = candidate.active_window
            effective = getattr(cand_active, "title", "") if cand_active is not None else ""
        if effective == title:
            matches.append((candidate_id, candidate))

    if len(matches) == 1:
        return matches[0]
    return None, None


def _recall_pane(manager, pane_id):
    """Select `pane_id` inside `manager` only; never switch OS windows."""
    for tab in manager.tabs:
        for pane in tab.windows:
            if pane.id == pane_id:
                if tab is not manager.active_tab:
                    manager.set_active_tab(tab)
                if pane is not getattr(tab, "active_window", None):
                    tab.set_active_window(pane)
                return ""
    return ""


@result_handler(no_ui=True)
def handle_result(args, answer, target_window_id, boss):
    from kitty.fast_data_types import (
        current_focused_os_window_id,
        get_os_window_title,
        viewport_for_window,
    )

    if len(args) > 1 and args[1] == "recall":
        if len(args) < 3:
            return ""
        try:
            pane_id = int(args[2])
        except ValueError:
            return ""
        title = args[3] if len(args) > 3 else ""
        _os_id, manager = _resolve_manager(
            boss, current_focused_os_window_id(), title, get_os_window_title
        )
        if manager is None:
            return ""
        return _recall_pane(manager, pane_id)

    title = args[3] if len(args) > 3 else ""
    os_id, manager = _resolve_manager(
        boss, current_focused_os_window_id(), title, get_os_window_title
    )
    if manager is None or manager.active_tab is None:
        return ""
    x, y = map(float, args[1:3])
    width, height = viewport_for_window(os_id)[2:4]
    pane = manager._find_window_at(x * width, y * height)
    if pane is None:
        pane = manager.active_window
    if pane is None:
        return ""
    if pane is not manager.active_window:
        manager.active_tab.set_active_window(pane)
    if len(manager.tabs) == 1 and len(manager.active_tab.windows) == 1:
        return ""
    return str(pane.id)
