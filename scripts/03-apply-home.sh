#!/usr/bin/env bash
# ── Restores per-user state that NixOS does not manage ──
#
# Run as niteris, not root, on a machine whose system config is already
# active: from 02-install.sh during a restore, where this is step 5 of
# RESTORE.md, or already running, in which case nothing needed applying.
# Idempotent: safe to re-run.
#
# What NixOS/home-manager already own, and this script therefore skips:
#   - every package, font, alias and environment variable  (configuration.nix)
#   - the Plasma panel                                     (plasma-manager)
# Everything below is state those two cannot reach.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP="$HOME/.config-backup-$(date +%Y%m%d-%H%M%S)"

say() { printf '\n== %s\n' "$1"; }

# Move an existing real file out of the way before we replace it, so a
# re-run on a live machine never silently destroys newer local changes.
keep() {
  local dest="$1"
  if [ -e "$dest" ] && [ ! -L "$dest" ]; then
    mkdir -p "$BACKUP/$(dirname "${dest#"$HOME"/}")"
    cp -a "$dest" "$BACKUP/${dest#"$HOME"/}"
  fi
}

say "shell"
for f in bashrc bash_profile; do
  keep "$HOME/.$f"; cp "$REPO/home/bash/$f" "$HOME/.$f"
done

say "dotfiles checkout + kitty symlinks"
# kitty.conf points at absolute paths under ~/dotfiles, so the files live
# there and ~/.config/kitty holds symlinks -- matching the original setup.
mkdir -p "$HOME/dotfiles/kitty" "$HOME/.config/kitty"
cp -r "$REPO"/home/kitty/* "$HOME/dotfiles/kitty/"
for f in kitty.conf tab_bar.py window_title_bar.py keys.py paste.py menu.py \
         gpu_effects.py shaders; do
  ln -sfn "$HOME/dotfiles/kitty/$f" "$HOME/.config/kitty/$f"
done

say "voxtype dictation"
mkdir -p "$HOME/.config/voxtype" "$HOME/.local/share/applications"
keep "$HOME/.config/voxtype/config.toml"
cp "$REPO/home/voxtype/config.toml" "$HOME/.config/voxtype/config.toml"
# User-session audio policy needs no privileged audio restart. voxtype-ducking
# is a systemd.user.services entry in system/configuration.nix now (it launches
# the script through `uv run`, not the store python3), so do NOT install a unit
# here: a hand-written one in ~/.config/systemd/user shadows the NixOS unit
# silently. Only the two scripts land in the home dir -- the wait script is
# voxtype's pre_recording_command and must keep a stable path, which a
# /nix/store path is not.
install -Dm644 "$REPO/system/voxtype-ducking.py" "$HOME/.local/libexec/voxtype-ducking.py"
install -Dm644 "$REPO/system/voxtype-focus/select_pane.py" "$HOME/.local/libexec/voxtype-focus/select_pane.py"
install -Dm755 "$REPO/system/voxtype-focus/kitty_pane.sh" "$HOME/.local/libexec/voxtype-focus/kitty_pane.sh"
rm -f "$HOME/.local/libexec/voxtype-focus/focus_pane.py"
# The wait logic lives in that script now (--prepare --wait), so there is no
# second file and no bash in the pre-capture path.
rm -f "$HOME/.local/libexec/voxtype-duck-wait.sh"
rm -f "$HOME/.config/systemd/user/voxtype-ducking.service"
systemctl --user daemon-reload
# Meta+H is NOT bound to this entry any more -- push-to-talk needs a key
# release event, which KGlobalAccel does not have, so the hotkey moved into
# voxtype's own evdev reader (see [hotkey] in config.toml). The entry stays
# only as a menu/KRunner way to toggle dictation without the hotkey.
cp "$REPO/home/applications/voxtype-toggle.desktop" "$HOME/.local/share/applications/"

# Models are not in the repo: ggml-large-v3-turbo.bin is 1.6 GB and the VAD
# model comes from HuggingFace. Without them voxtype starts fine and then
# fails at the first transcription, which is a confusing way to find out.
# Both commands are no-ops once the file is on disk.
if command -v voxtype >/dev/null 2>&1; then
  voxtype setup --download --model large-v3-turbo --no-post-install
  voxtype setup vad
fi

say "KDE / Plasma user state"
# KDE rewrites these files at runtime, so they are captured rather than
# generated. Restore them with Plasma STOPPED (a TTY, or before first login);
# a running plasmashell holds its own copy in memory and will overwrite them
# on exit.
if pgrep -x plasmashell >/dev/null 2>&1; then
  cat <<'WARN'

  plasmashell is running. KDE will overwrite these files when it exits, so
  the restore would not stick. Either:
    - log out, switch to a TTY (ctrl+alt+F3), and re-run this script, or
    - re-run with KDE_FORCE=1 and log out immediately afterwards.

WARN
  [ "${KDE_FORCE:-0}" = 1 ] || { echo "skipping KDE state"; SKIP_KDE=1; }
fi

if [ "${SKIP_KDE:-0}" != 1 ]; then
  mkdir -p "$HOME/.config/gtk-3.0" "$HOME/.config/gtk-4.0"
  for f in "$REPO"/home/kde/*; do
    [ -f "$f" ] || continue
    n="$(basename "$f")"
    [ "$n" = dot-gtkrc-2.0 ] && continue
    keep "$HOME/.config/$n"; cp "$f" "$HOME/.config/$n"
  done
  cp "$REPO"/home/kde/gtk-3.0/* "$HOME/.config/gtk-3.0/"
  cp "$REPO"/home/kde/gtk-4.0/* "$HOME/.config/gtk-4.0/"
  keep "$HOME/.gtkrc-2.0"; cp "$REPO/home/kde/dot-gtkrc-2.0" "$HOME/.gtkrc-2.0"
fi

say "Stream Deck buttons"
# Boatswain rewrites this file whole on save and on quit, so it has to be
# stopped first -- exactly the plasmashell problem above. On this machine the
# autostarted GApplication is managed by this user service; process-name
# matching is unreliable across Nix wrapper revisions.
#
# The filename is the device serial. On a different deck this copies a profile
# the hardware will never load; harmless, but it explains why nothing appears.
if systemctl --user is-active --quiet app-com.feaneron.Boatswain@autostart.service; then
  echo "  boatswain is running and would overwrite this on exit; skipping."
  echo "  quit it and re-run, or copy home/streamdeck/*.json by hand."
else
  mkdir -p "$HOME/.local/share/streamdeck-icons"
  for f in "$REPO"/home/streamdeck/*.json; do
    [ -f "$f" ] || continue
    keep "$HOME/.local/share/$(basename "$f")"
    cp "$f" "$HOME/.local/share/$(basename "$f")"
  done
  for f in "$REPO"/home/streamdeck/icons/*; do
    [ -f "$f" ] || continue
    cp "$f" "$HOME/.local/share/streamdeck-icons/$(basename "$f")"
  done
fi

say "OBS recording path"
# basic.ini is rewritten by OBS itself (settings dialog, and on exit), same
# problem as plasmashell/appletsrc and Boatswain's JSON above -- it must be
# stopped first or this gets silently reverted.
if pgrep -x obs >/dev/null 2>&1; then
  echo "  obs is running and would overwrite this on exit; skipping."
  echo "  quit it and re-run, or copy home/obs/basic.ini by hand."
else
  mkdir -p "$HOME/Videos/obs"
  keep "$HOME/.config/obs-studio/basic/profiles/Untitled/basic.ini"
  cp "$REPO/home/obs/basic.ini" "$HOME/.config/obs-studio/basic/profiles/Untitled/basic.ini"
fi

say "kdenlive project profiles"
# Custom project profiles (e.g. a square 1080x1080 preset) are plain MLT
# profile files kdenlive reads from this directory; captured/restored like
# home/kde/ and home/obs/ rather than declared, since they only exist once
# created through kdenlive's own "Manage Project Profiles" dialog. Guarded
# the same way as the OBS/Boatswain sections above -- a running kdenlive
# would overwrite a restored file if the profile list changes before exit.
if pgrep -x kdenlive >/dev/null 2>&1; then
  echo "  kdenlive is running and could overwrite these on exit; skipping."
  echo "  quit it and re-run, or copy home/kdenlive/* by hand."
else
  mkdir -p "$HOME/.local/share/kdenlive/profiles"
  for f in "$REPO"/home/kdenlive/*; do
    [ -f "$f" ] || continue
    keep "$HOME/.local/share/kdenlive/profiles/$(basename "$f")"
    cp "$f" "$HOME/.local/share/kdenlive/profiles/$(basename "$f")"
  done
fi

say "go/ links certificate trust"
# nginx serves https://go/ with a self-signed cert that system activation
# generates into /var/lib/go-links (see go-links-cert in configuration.nix).
# Brave trusts certificates from the per-user NSS database, not from the
# system store, so the import is user-level state and lives here. Safe to
# re-run: an existing nickname is replaced.
if [ -r /var/lib/go-links/cert.pem ] && command -v certutil >/dev/null; then
  # certutil -N does not create the directory, and fails with "bad database"
  # rather than saying so.
  mkdir -p "$HOME/.pki/nssdb"
  [ -f "$HOME/.pki/nssdb/cert9.db" ] || certutil -d "sql:$HOME/.pki/nssdb" -N --empty-password
  certutil -d "sql:$HOME/.pki/nssdb" -D -n go-links 2>/dev/null || true
  certutil -d "sql:$HOME/.pki/nssdb" -A -t "C,," -n go-links -i /var/lib/go-links/cert.pem
else
  echo "  /var/lib/go-links/cert.pem not readable yet; rebuild first, then re-run."
fi

say "user-level CLI tools"
# Keep the npm CLI in the writable user prefix already included on PATH.
# Pin the installed release so a restore gets the same local preview tool.
npm install --global --prefix "$HOME/.npm-global" live-server@1.2.2

# uv itself comes from the nix profile, not configuration.nix, because the
# pinned nixpkgs lags behind and these tools track PyPI.
#
# nixpkgs-unstable is named in full rather than written `nixpkgs#uv`. Since
# the flake migration the system registry maps the bare `nixpkgs` id to THIS
# repo's locked nixpkgs, so `nixpkgs#uv` would quietly install the pinned
# 26.05 uv -- the exact outcome this profile install exists to avoid. Naming
# the URL depends on no registry at all.
#
# Test for the profile copy specifically rather than `command -v uv`: anything
# that puts uv on PATH -- a systemPackages entry added in good faith, a stray
# shim -- satisfies a PATH test, skips this install, and silently leaves the
# machine on whatever older uv it found. That has happened once already.
#
# An existing copy is refreshed by remove + add, never `nix profile upgrade
# uv`: upgrade re-resolves through the same registry and lands on the pinned
# uv, which once downgraded 0.12.5 to 0.11.21.
if [ -x "$HOME/.nix-profile/bin/uv" ]; then
  nix profile remove uv
fi
nix profile add "https://channels.nixos.org/nixpkgs-unstable/nixexprs.tar.xz#uv"
export PATH="$HOME/.local/bin:$PATH"
# clud is pip-managed in ~/.venv (the declared user venv); the uv-tool install
# was removed because it shadowed pip's binary with a stale pinned version.
"$HOME/.venv/bin/pip" install -U clud

say "claude + clud settings"
mkdir -p "$HOME/.claude" "$HOME/.clud" "$HOME/.config/gh"
keep "$HOME/.claude/settings.json"
cp "$REPO/home/tools/claude-settings.json" "$HOME/.claude/settings.json"
keep "$HOME/.clud/settings.json"
cp "$REPO/home/tools/clud-settings.json" "$HOME/.clud/settings.json"
keep "$HOME/.config/gh/config.yml"
cp "$REPO/home/tools/gh-config.yml" "$HOME/.config/gh/config.yml"

say "sublime text"
# mkdir -p because on a freshly restored machine Sublime has never run, and
# it is Sublime that creates Packages/User at first launch. Seeding the file
# before that first launch is the whole point -- it is what stops the window
# coming up with a light menu bar once.
mkdir -p "$HOME/.config/sublime-text/Packages/User"
keep "$HOME/.config/sublime-text/Packages/User/Preferences.sublime-settings"
cp "$REPO/home/sublime/Preferences.sublime-settings" \
   "$HOME/.config/sublime-text/Packages/User/Preferences.sublime-settings"

[ -d "$BACKUP" ] && echo && echo "replaced files backed up under $BACKUP"

cat <<'DONE'

== remaining, and interactive by nature -- see docs/manual-state.md
  gh auth login                 GitHub token (kwallet-backed; not in this repo)
  claude                        prompts for Anthropic sign-in on first run
  log out and back in           picks up the ydotool group and Meta+H

DONE
