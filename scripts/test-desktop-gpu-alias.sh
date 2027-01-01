#!/usr/bin/env bash
# Runs system/desktop-gpu/desktop-gpu-alias.sh against fake GPU layouts.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
fails=0
# t NAME WANT_CARD WANT_MODEL  card,render,pci,mib|-,monitor,boot ...
t() {
  local name="$1" wantc="$2" wantm="$3" d n=0 c r p m mon b; shift 3
  d="$(mktemp -d)"; mkdir -p "$d"/{drm,dri,run,pci}
  printf '#!/usr/bin/env bash\ncat "%s/smi.csv"\n' "$d" > "$d/smi"; chmod +x "$d/smi"
  : > "$d/smi.csv"
  for g in "$@"; do
    IFS=, read -r c r p m mon b <<< "$g"
    mkdir -p "$d/pci/0000:$p" "$d/drm/$c" "$d/drm/$c-DP-1"
    echo "$b" > "$d/pci/0000:$p/boot_vga"
    ln -s "$d/pci/0000:$p" "$d/drm/$c/device"
    if [ "$r" != - ]; then mkdir -p "$d/drm/$r"; ln -s "$d/pci/0000:$p" "$d/drm/$r/device"; fi
    if [ "$mon" = 1 ]; then echo connected; else echo disconnected; fi > "$d/drm/$c-DP-1/status"
    if [ "$m" != - ]; then echo "GPU-$m, 00000000:${p^^}, $m" >> "$d/smi.csv"; fi
  done
  [ -s "$d/smi.csv" ] || echo "NVIDIA-SMI has failed" > "$d/smi.csv"
  DESKTOP_GPU_SMI="$d/smi" DESKTOP_GPU_SYSFS="$d/drm" DESKTOP_GPU_DRI="$d/dri" DESKTOP_GPU_RUN="$d/run" \
    bash -euo pipefail "$here/system/desktop-gpu/desktop-gpu-alias.sh" > "$d/log" 2>&1 || true
  c="$(readlink "$d/dri/desktop-gpu" || echo none)"
  for g in 2 3 4; do if [ -L "$d/dri/desktop-gpu-$g" ]; then c="$c+$(readlink "$d/dri/desktop-gpu-$g")"; fi; done
  m="$(cat "$d/run/desktop-gpu/model-uuid" 2>/dev/null || echo none)"
  if [ "$c" = "$wantc" ] && [ "$m" = "$wantm" ]; then echo "ok   $name"
  else echo "FAIL $name: desktop=$c model=$m"; cat "$d/log"; fails=1; fi
}
t "2080 Ti + PRO 6000, monitors on both" card1+card0 GPU-97887 card1,renderD128,01:00.0,22528,1,1 card0,renderD129,4e:00.0,97887,1,0
t "same, no monitor detected"            card1+card0 GPU-97887 card1,renderD128,01:00.0,22528,0,1 card0,renderD129,4e:00.0,97887,0,0
t "monitor only on the PRO 6000"         card0+card1 GPU-22528 card1,renderD128,01:00.0,22528,0,1 card0,renderD129,4e:00.0,97887,1,0
t "3060 + 2080 Ti"                       card0+card1 GPU-22528 card0,renderD128,06:00.0,12288,1,1 card1,renderD129,07:00.0,22528,0,0
t "PRO 6000 alone"                       card0 GPU-97887 card0,renderD128,4e:00.0,97887,1,1
t "no nvidia-smi: boot VGA wins"         card1+card0 none      card0,renderD128,01:00.0,-,1,0 card1,renderD129,02:00.0,-,1,1
t "card without render node is skipped"  card1 GPU-22528 card0,-,03:00.0,-,1,1 card1,renderD128,01:00.0,22528,1,0
t "no usable card"                       none none       card0,-,03:00.0,-,1,1
exit "$fails"
