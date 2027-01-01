#!/usr/bin/env bash
# Type-check the kitty Python with pyrighter; exit 0 means no errors.
# Not part of the nix build: uvx needs the network. The library paths are
# store paths, so the config is generated per run instead of committed.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
kitty="$(dirname "$(dirname "$(readlink -f /run/current-system/sw/bin/kitty)")")/lib/kitty"
# dbus and gi, from the python the kitty-resurrect service runs on.
python="$(systemctl --user show -p ExecStart --value kitty-resurrect | grep -o '/nix/store/[^ ]*/bin/python[0-9.]*' | head -1)"
services="$("$python" -c 'import os, dbus; print(os.path.dirname(os.path.dirname(dbus.__file__)))')"
config="$(mktemp --suffix=.json)"
trap 'rm -f "$config"' EXIT
cat > "$config" <<JSON
{
  "include": ["$root/system/kitty-worker", "$root/system/kitty-resurrect", "$root/home/kitty",
              "$root/system/launch-origin/kitty_bridge.py", "$root/system/voxtype-focus/select_pane.py"],
  "extraPaths": ["$kitty", "/run/current-system/sw/share/kitty-worker/site", "$services",
                 "$root/system/kitty-worker", "$root/system/kitty-resurrect"],
  "pythonVersion": "3.14"
}
JSON
uvx pyrighter@0.8.1 --level error -p "$config"
