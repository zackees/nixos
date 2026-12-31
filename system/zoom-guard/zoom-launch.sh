#!@bash@
# Zoom launcher: settings profile from zoom-guard, then Zoom as its own
# app-Zoom@ unit (see the comment on zoom-us-prioritised in
# configuration.nix), plus a watcher that records how the run ends.
#
# zoom-guard (system/zoom-guard/zoom_guard.py) picks the profile so a forced
# setting that breaks Zoom cannot wedge it in a crash -> relaunch loop. It
# fails open: if it errors or hangs, the GPU profile below is used, which is
# exactly what this launcher did before the guard existed.
#
# Rank-0 profile, kept in step with PROFILES[0] in zoom_guard.py:
#   EGL/OCL: Zoom's FHS sandbox mounts a tmpfs /etc with no /etc/egl or
#     /etc/OpenCL/vendors, so it fell back to llvmpipe and CPU effects
#     (2026-11-02); /run/opengl-driver is visible inside the sandbox.
#   xwayland: native Wayland drew the camera self-view black on NVIDIA's
#     GLES path (2026-11-03); XWayland uses desktop GL, still the GPU.
#   showSystemTitlebar: with CSD (false) under XWayland + KWin Wayland,
#     Zoom's QML DragHandler -> startSystemMove() loses ButtonRelease/EnterNotify
#     when the pointer drops outside the frameless bounds and leaves the window
#     stuck until maximize + unmaximize; native KWin titlebars bypass it (#88).
#   enablehardwareacc*: inert on Linux (no NVENC backend), set in case.
default='PROFILE gpu-xwayland 0
ENV __EGL_EXTERNAL_PLATFORM_CONFIG_DIRS /run/opengl-driver/share/egl/egl_external_platform.d
ENV OCL_ICD_VENDORS /run/opengl-driver/etc/OpenCL/vendors
CONF xwayland true
CONF showSystemTitlebar true
CONF enablegpucomputeutilization true
CONF enablehardwareaccforvideosend true
CONF enablehardwareaccforvideoreceive true'

# A Zoom already running takes the request itself (single instance), so
# the guard and zoomus.conf are left alone: Zoom rewrites that file on exit,
# and the guard must never disturb a live meeting. Only on explicit launch,
# run a <2 ms pure-bash fast-path: skip uv/zoom-guard completely unless Zoom's
# main thread is currently in SYS_futex (202) OR pipewire-pulse started
# strictly after Zoom. If that fast-path trips and read-only `check-live`
# confirms an idle (non-meeting) deadlock or PipeWire-orphaned state, ask the
# user via zenity (defaulting to Keep Running on cancel/timeout) before
# restarting. Never silently kills Zoom. The env and the unit are still
# applied.
# A running Zoom is often one that is exiting, and then this launch becomes
# the real instance; before 2026-11-16 that branch exec'd the bare binary, and
# a meeting link started Zoom inside xdg-desktop-portal.service with no
# EGL/OpenCL config at all. If the hand-off does happen, the unit simply exits
# with the forwarding process.
running=
zpid=$(@pgrep@ -o -u "$(id -u)" -x zoom 2>/dev/null) || zpid=
if [ -n "$zpid" ]; then
  suspect=
  if read -r sc _ < "/proc/$zpid/syscall" 2>/dev/null && [ "$sc" = "202" ]; then
    suspect=1
  elif pwpid=$(@pgrep@ -o -u "$(id -u)" -x pipewire-pulse 2>/dev/null) && [ -n "$pwpid" ]; then
    if read -r zstat < "/proc/$zpid/stat" 2>/dev/null && read -r pwstat < "/proc/$pwpid/stat" 2>/dev/null; then
      zrest="${zstat##*) }"
      pwrest="${pwstat##*) }"
      read -r _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ zstart _ <<<"$zrest"
      read -r _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ pwstart _ <<<"$pwrest"
      if [ -n "$zstart" ] && [ -n "$pwstart" ] && [ "$pwstart" -gt "$zstart" ] 2>/dev/null; then
        suspect=1
      fi
    fi
  fi
  if [ -n "$suspect" ]; then
    rc=0
    why=$(@timeout@ 12 @guard@ check-live "$zpid" 2>/dev/null) || rc=$?
    if [ "$rc" -eq 1 ]; then
      msg="Zoom appears frozen or disconnected from PipeWire ($why).\n\nRestart Zoom cleanly and continue this launch?"
      if @zenity@ --question --title="Zoom" --text="$msg" \
          --ok-label="Restart Zoom" --cancel-label="Keep Running" \
          --default-cancel --timeout=15 2>/dev/null; then
        @timeout@ 15 @guard@ recover "$zpid" "$why" >/dev/null 2>&1 || true
        zpid=
      fi
    fi
  fi
  if [ -n "$zpid" ]; then
    running=1
    profile=$default
  fi
fi
if [ -z "$running" ]; then
  profile=$(@timeout@ 10 @guard@ pre) || profile=
fi
case "$profile" in
  "PROFILE "*" "[0-9]*) ;;
  *) profile=$default ;;   # guard failed, or disabled
esac

conf="${XDG_CONFIG_HOME:-$HOME/.config}/zoomus.conf"
rank=0
envargs=()
while read -r kind key value; do
  case "$kind" in
    PROFILE) rank=$value ;;
    ENV) export "$key=$value"; envargs+=(-E "$key=$value") ;;
    CONF) [ -z "$running" ] && [ -f "$conf" ] && @crudini@ --set "$conf" General "$key" "$value" ;;
  esac
done <<<"$profile"

watch() {
  [ -n "$running" ] && return 0   # the live instance already has a watcher
  @systemd_run@ --user --quiet --collect --unit="zoom-guard-watch-$$" \
    @guard@ watch "$1" "$rank" || true
}

# Launched from the dock, KDE already made this an app-Zoom@ unit.
unit=$(@grep@ -o 'app-Zoom@[^/]*\.service' /proc/self/cgroup)
if [ -n "$unit" ]; then
  watch "$unit"
  exec @zoom@ "$@"
fi
watch "app-Zoom@$$.service"
exec @systemd_run@ --user --quiet --collect --unit="app-Zoom@$$.service" \
  "${envargs[@]}" @zoom@ "$@"
