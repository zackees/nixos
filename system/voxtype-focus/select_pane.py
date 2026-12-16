"""No-UI Kitty kitten for Talos Vox immediate split capture."""

from kittens.tui.handler import result_handler


def main(args):
    pass


def _resolve_manager(boss, os_id, title):
    manager = boss.os_window_map.get(os_id)
    if not title:
        return os_id, manager
    active = getattr(manager, "active_window", None) if manager is not None else None
    if manager is not None and manager.active_tab is not None and getattr(active, "title", "") == title:
        return os_id, manager
    matches = []
    for candidate_id, candidate in boss.os_window_map.items():
        if candidate.active_tab is None:
            continue
        cand_active = candidate.active_window
        if cand_active is not None and getattr(cand_active, "title", "") == title:
            matches.append((candidate_id, candidate))
    if len(matches) == 1:
        return matches[0]
    return os_id, manager


@result_handler(no_ui=True)
def handle_result(args, answer, target_window_id, boss):
    from kitty.fast_data_types import current_focused_os_window_id, viewport_for_window

    title = args[3] if len(args) > 3 else ""
    os_id, manager = _resolve_manager(boss, current_focused_os_window_id(), title)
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
