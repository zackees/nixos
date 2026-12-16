#!/bin/sh
# Fast pre-recording wait for voxtype-ducking.service.
#
# voxtype publishes `preparing` before invoking pre_recording_command, so the
# resident voxtype-ducking watcher usually sets levels.ducked=1 within ~20 ms.
# Polling the 1-byte tmpfs flag in POSIX sh avoids paying ~110-330 ms of uv +
# Python startup on every push-to-talk press, falling back to `uv run ...
# voxtype-ducking.py --prepare` only if the watcher does not answer in time.
set -eu

SYSTEMCTL_BIN="${VOXTYPE_SYSTEMCTL_BIN:-/run/current-system/sw/bin/systemctl}"
UV_BIN="${VOXTYPE_UV_BIN:-/home/niteris/.nix-profile/bin/uv}"
DUCKING_SCRIPT="${VOXTYPE_DUCKING_SCRIPT:-/home/niteris/.local/libexec/voxtype-ducking.py}"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
FLAG="${VOXTYPE_DUCKED_FLAG:-$RUNTIME_DIR/voxtype-ducking/levels.ducked}"
POLL_INTERVAL="${VOXTYPE_DUCK_POLL_INTERVAL:-0.005}"
MAX_POLLS="${VOXTYPE_DUCK_MAX_POLLS:-60}"

# Preserve the user's explicit "stop ducking" override when the watcher is stopped.
if ! "$SYSTEMCTL_BIN" --user is-active --quiet voxtype-ducking.service; then
  exit 0
fi

i=0
while [ "$i" -lt "$MAX_POLLS" ]; do
  if [ -r "$FLAG" ]; then
    val=""
    # levels.ducked is written without a trailing newline, so `read` returns 1
    # on EOF even after populating $val.
    IFS= read -r val < "$FLAG" 2>/dev/null || true
    if [ "$val" = "1" ]; then
      exit 0
    fi
  fi
  sleep "$POLL_INTERVAL"
  i=$((i + 1))
done

# Watcher is active but did not answer within ~300 ms: fall back to synchronous ducking.
exec "$UV_BIN" run --no-project --quiet --python-preference only-managed \
  --script "$DUCKING_SCRIPT" --prepare
