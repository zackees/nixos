#!/bin/sh
# Select and recall the hovered Kitty split pane for Talos Vox without
# starting Python/uv or running a second KWin script.
set -eu

[ "${VOXTYPE_TARGET_CLASS:-}" = "kitty" ] || exit 0
pid="${VOXTYPE_TARGET_PID:-}"
case "$pid" in
  ''|*[!0-9]*) exit 0 ;;
esac

kitten_bin="${VOXTYPE_KITTEN_BIN:-/run/current-system/sw/bin/kitten}"
select_py="${VOXTYPE_SELECT_PANE_PY:-/home/niteris/.local/libexec/voxtype-focus/select_pane.py}"

case "${1:-}" in
  capture)
    exec "$kitten_bin" @ --to "unix:@kitty-$pid" \
      kitten "$select_py" \
      "${VOXTYPE_TARGET_REL_X:-0.5}" \
      "${VOXTYPE_TARGET_REL_Y:-0.5}" \
      "${VOXTYPE_TARGET_TITLE:-}"
    ;;
  recall)
    sub="${VOXTYPE_SUBTARGET:-}"
    case "$sub" in
      ''|*[!0-9]*) exit 0 ;;
    esac
    exec "$kitten_bin" @ --to "unix:@kitty-$pid" \
      kitten "$select_py" \
      recall \
      "$sub" \
      "${VOXTYPE_TARGET_TITLE:-}"
    ;;
  *)
    exit 2
    ;;
esac
