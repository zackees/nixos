# Decide which GPU is the desktop GPU and which one runs models, from what is
# installed right now. Nothing here names a card: a pinned UUID outlived the
# RTX 3060 it named, and the fallback then put the desktop on the RTX PRO 6000
# (2027-01-01).
#
#   desktop = the card that renders the desktop: one with a monitor
#             connected, and of those the least VRAM, then the firmware's
#             boot VGA card. Every other card is listed after it, so a
#             monitor on any card works, hotplug included
#   model   = the most VRAM among the other NVIDIA cards, or the desktop card
#             when it is the only one
#
# Outputs:
#   /dev/dri/desktop-gpu, desktop-gpu-2..4     for KWIN_DRM_DEVICES, in order
#   /dev/dri/desktop-gpu-render                the first one's render node
#   /run/desktop-gpu/env, /run/environment.d/  default CUDA_VISIBLE_DEVICES
#   /run/desktop-gpu/model-uuid                read by ml-gpu
#
# The DESKTOP_GPU_* variables exist for scripts/test-desktop-gpu-alias.sh.
smi="${DESKTOP_GPU_SMI:-nvidia-smi}"
drm="${DESKTOP_GPU_SYSFS:-/sys/class/drm}"
dri="${DESKTOP_GPU_DRI:-/dev/dri}"
run="${DESKTOP_GPU_RUN:-/run}"

# "UUID BUSID MIB" per NVIDIA GPU. When the driver is not loaded nvidia-smi
# prints its complaint on stdout, so keep only rows with the right shape.
gpus="$("$smi" --query-gpu=uuid,pci.bus_id,memory.total --format=csv,noheader,nounits 2>/dev/null \
  | awk -F', *' '$1 ~ /^GPU-/ && $2 ~ /^[0-9a-fA-F]+:[0-9a-fA-F]+:[0-9a-fA-F]+\.[0-7]$/ { print $1, $2, $3 + 0 }' || true)"

has_monitor() {
  local c
  for c in "$1"-*/status; do
    [ -r "$c" ] || continue
    if [ "$(cat "$c")" = connected ]; then return 0; fi
  done
  return 1
}

render_for() {
  local n
  for n in "$drm"/renderD[0-9]*; do
    [ -e "$n/device" ] || continue
    if [ "$(readlink -f "$n/device")" = "$(readlink -f "$1/device")" ]; then
      basename "$n"; return 0
    fi
  done
  return 1
}

# One row per usable card: NOMONITOR MIB NOTBOOT CARD RENDER PCI UUID, so a
# plain ascending sort puts the desktop card first.
rows=""
for n in "$drm"/card[0-9]*; do
  name="$(basename "$n")"
  # Connectors are card0-DP-1 etc.; only the whole-node name is a card.
  case "$name" in *-*) continue ;; esac
  [ -e "$n/device" ] || continue
  # No render node (simpledrm, a BMC's VGA) means KWin cannot use it.
  render="$(render_for "$n")" || continue
  dev="$(readlink -f "$n/device")"
  pci="$(basename "$dev")"
  # nvidia-smi pads the domain and prints upper-case hex (00000000:4E:00.0);
  # sysfs says 0000:4e:00.0. Compare bus:slot.fn, folded.
  match="$(printf '%s\n' "$gpus" | awk -v p="${pci#*:}" '{ b = tolower($2); sub(/^[^:]*:/, "", b) } b == p { print $1, $3; exit }')"
  uuid=-
  mib=999999999 # not seen by nvidia-smi: sorts after every known card
  if [ -n "$match" ]; then uuid="${match% *}"; mib="${match#* }"; fi
  nomon=1
  if has_monitor "$n"; then nomon=0; fi
  notboot=1
  if [ "$(cat "$dev/boot_vga" 2>/dev/null || true)" = 1 ]; then notboot=0; fi
  rows="$rows$nomon $mib $notboot $name $render $pci $uuid"$'\n'
done

if [ -z "$rows" ]; then
  echo "desktop-gpu-alias: no DRM card with a render node; nothing to alias" >&2
  exit 1
fi

rows="$(printf '%s' "$rows" | sort -k1,1n -k2,2n -k3,3n -k4,4)"
while read -r nomon mib notboot card render pci uuid; do
  echo "desktop-gpu-alias: candidate $card $pci $uuid ${mib}MiB monitor=$((1 - nomon)) boot_vga=$((1 - notboot))"
done <<< "$rows"

read -r _ _ _ card render pci uuid <<< "$rows"
ln -sfn "$render" "$dri/desktop-gpu-render"
# The first path is KWin's primary GPU. KWin skips a missing one with a
# warning, so fewer than four cards is fine; a stale link is not.
rm -f "$dri"/desktop-gpu-[2-4]
i=1
while read -r _ _ _ c _; do
  case "$i" in
    1) ln -sfn "$c" "$dri/desktop-gpu" ;;
    [2-4]) ln -sfn "$c" "$dri/desktop-gpu-$i" ;;
  esac
  i=$((i + 1))
done <<< "$rows"
echo "desktop-gpu-alias: desktop renders on $card, $render ($pci)"

mkdir -p "$run/desktop-gpu" "$run/environment.d"
env="$run/desktop-gpu/env"
envd="$run/environment.d/60-gpu-default.conf"
model="$(printf '%s\n' "$gpus" | awk -v d="$uuid" 'NF && $1 != d' | sort -k3,3nr | awk 'NR == 1 { print $1 }')"
if [ -z "$model" ] && [ "$uuid" != - ]; then model="$uuid"; fi

if [ "$uuid" = - ]; then
  rm -f "$env" "$envd"
else
  printf 'CUDA_VISIBLE_DEVICES=%s\n' "$uuid" > "$env"
  cp "$env" "$envd"
fi
if [ -n "$model" ]; then
  printf '%s\n' "$model" > "$run/desktop-gpu/model-uuid"
  echo "desktop-gpu-alias: models -> $model"
else
  rm -f "$run/desktop-gpu/model-uuid"
fi
