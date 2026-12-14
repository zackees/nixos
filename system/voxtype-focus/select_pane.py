"""No-UI Kitty kitten for the Vox pre-output hook."""

from kittens.tui.handler import result_handler


def main(args):
    pass


@result_handler(no_ui=True)
def handle_result(args, answer, target_window_id, boss):
    from kitty.fast_data_types import current_focused_os_window_id, viewport_for_window

    os_id = current_focused_os_window_id()
    manager = boss.os_window_map.get(os_id)
    if manager is None or manager.active_tab is None:
        return
    x, y = map(float, args[1:])
    width, height = viewport_for_window(os_id)[2:4]
    pane = manager._find_window_at(x * width, y * height)
    if pane is not None and pane is not manager.active_window:
        manager.active_tab.set_active_window(pane)
