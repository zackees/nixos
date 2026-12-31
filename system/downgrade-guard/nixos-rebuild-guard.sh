#!/usr/bin/env bash
# Guard `nixos-rebuild` against activating a stale/non-canonical checkout of
# this workstation's NixOS flake (zackees/nixos#102).
#
# On 2026-12-27, `nixos-rebuild switch --flake /home/niteris/dev/zackees/nixos#nixos`
# silently downgraded the live workstation by 14 days, stopped Session 2,
# resurrected soldr-shim-libs.path, and stripped kitty-resurrect token capture.
# Wrapping `/run/current-system/sw/bin/nixos-rebuild` catches even ancient
# checkouts BEFORE their stale switch-to-configuration script can run.
set -euo pipefail

REAL_BIN="${NIXOS_GUARD_REAL_BIN:?NIXOS_GUARD_REAL_BIN must be set}"
META_FILE="${NIXOS_GUARD_META_FILE:-/etc/nixos-config-meta.json}"
CANONICAL_REPO="${NIXOS_GUARD_CANONICAL_REPO:-/home/niteris/dev/nixos}"
HOST_ATTR="${NIXOS_GUARD_HOST:-nixos}"
ALLOW_DOWNGRADE="${NIXOS_ALLOW_DOWNGRADE:-0}"
ALLOW_NON_CANONICAL="${NIXOS_ALLOW_NON_CANONICAL:-0}"

action=""
rollback=0
flake_ref=""

args=("$@")
i=0
while [ "$i" -lt "${#args[@]}" ]; do
  arg="${args[$i]}"
  case "$arg" in
    --rollback)
      rollback=1
      ;;
    --flake)
      if [ $((i + 1)) -lt "${#args[@]}" ]; then
        flake_ref="${args[$((i + 1))]}"
        i=$((i + 1))
      fi
      ;;
    --flake=*)
      flake_ref="${arg#--flake=}"
      ;;
    switch|boot|test|build|dry-build|dry-activate|build-vm|build-vm-with-bootloader|build-image|edit|repl|list-generations)
      if [ -z "$action" ]; then
        action="$arg"
      fi
      ;;
  esac
  i=$((i + 1))
done

# Emergency rollbacks are always permitted.
if [ "$rollback" -eq 1 ]; then
  exec "$REAL_BIN" "$@"
fi

# Only check local flake refs targeting this host.
if [ -n "$flake_ref" ]; then
  case "$flake_ref" in
    github:*|gitlab:*|sourcehut:*|git+*|https:*|http:*|flake:*)
      exec "$REAL_BIN" "$@"
      ;;
  esac

  raw_dir="${flake_ref%%#*}"
  if [[ "$flake_ref" == *"#"* ]]; then
    attr="${flake_ref#*#}"
  else
    attr=""
  fi
  raw_dir="${raw_dir#path:}"
  [ -n "$raw_dir" ] || raw_dir="."

  # Different machine target (e.g. .#dell-fsx3mn2): pass through untouched.
  if [ -n "$attr" ] && [ "$attr" != "$HOST_ATTR" ]; then
    exec "$REAL_BIN" "$@"
  fi

  resolved_dir="$(realpath -m "$raw_dir")"
  canonical_dir="$(realpath -m "$CANONICAL_REPO")"

  violations=()

  if [ "$resolved_dir" != "$canonical_dir" ] \
     && [ "$ALLOW_NON_CANONICAL" != "1" ] \
     && [ "$ALLOW_DOWNGRADE" != "1" ]; then
    violations+=("non-canonical checkout: $resolved_dir (canonical checkout is $canonical_dir)")
  fi

  if [ -r "$META_FILE" ] && [ "$ALLOW_DOWNGRADE" != "1" ]; then
    active_ts="$(jq -r '.lastModified // 0' "$META_FILE" 2>/dev/null || echo 0)"
    active_rev="$(jq -r '.rev // "unknown"' "$META_FILE" 2>/dev/null || echo unknown)"
    target_ts="$(git -C "$resolved_dir" -c safe.directory='*' log -1 --format=%ct HEAD 2>/dev/null || echo 0)"
    target_rev="$(git -C "$resolved_dir" -c safe.directory='*' rev-parse --short HEAD 2>/dev/null || echo unknown)"
    if [[ "$active_ts" =~ ^[0-9]+$ ]] && [[ "$target_ts" =~ ^[0-9]+$ ]] \
       && [ "$active_ts" -gt 0 ] && [ "$target_ts" -gt 0 ] \
       && [ "$target_ts" -lt "$active_ts" ]; then
      violations+=("stale downgrade: target commit $target_rev ($target_ts) is older than active system $active_rev ($active_ts)")
    fi
  fi

  if [ "${#violations[@]}" -gt 0 ]; then
    case "$action" in
      switch|boot|test)
        echo "nixos-rebuild-guard: REFUSING '$action' for flake '$flake_ref':" >&2
        for v in "${violations[@]}"; do
          echo "  - $v" >&2
        done
        echo "nixos-rebuild-guard: run from canonical checkout '$canonical_dir', or override intentionally with:" >&2
        echo "  sudo -A env NIXOS_ALLOW_DOWNGRADE=1 nixos-rebuild $*" >&2
        exit 1
        ;;
      *)
        echo "nixos-rebuild-guard: WARNING for '$action' on flake '$flake_ref':" >&2
        for v in "${violations[@]}"; do
          echo "  - $v" >&2
        done
        ;;
    esac
  fi
fi

exec "$REAL_BIN" "$@"
