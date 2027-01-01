# Edit this configuration file to define what should be installed on
# your system. Help is available in the configuration.nix(5) man page, on
# https://search.nixos.org/options and in the NixOS manual (`nixos-help`).

{ config, pkgs, lib, inputs, ... }:
let
  kittyActivationKwin = pkgs.kdePackages.kwin.overrideAttrs (old: {
    patches = (old.patches or []) ++ [ ./patches/kwin-kitty-activation.patch ];
  });

  # Settings-profile ladder for Zoom; see zoom-guard.nix.
  zoomGuard = import ./zoom-guard.nix { inherit pkgs; };
  # `zoom-unhide`: re-maps a meeting window Zoom unmapped and lost; see the
  # script header.
  zoomUnhide = pkgs.writeShellApplication {
    name = "zoom-unhide";
    runtimeInputs = [ pkgs.xdotool pkgs.xorg.xwininfo pkgs.xorg.xprop pkgs.procps pkgs.gnugrep
                      pkgs.gawk pkgs.coreutils pkgs.qt6.qttools ];
    text = builtins.readFile ./zoom-guard/zoom-unhide.sh;
  };
  # UUIDs keep CUDA assignments stable when its performance ordering or
  # nvidia-smi's PCI ordering changes. The modified 2080 Ti is for models.
  desktopGpuUuid = "GPU-b4e0b439-9095-b6cd-3c07-3db8fbc05acd";
  modelGpuUuid = "GPU-a1c3881b-3372-4320-5cf3-ea672f86e2d0";
  mlGpu = pkgs.writeShellApplication {
    name = "ml-gpu";
    text = ''
      if [ "$#" -eq 0 ]; then
        echo "Usage: ml-gpu COMMAND [ARGUMENTS...]" >&2
        echo "Run a CUDA model workload on the 22 GiB RTX 2080 Ti." >&2
        exit 64
      fi
      export CUDA_VISIBLE_DEVICES=${modelGpuUuid}
      exec "$@"
    '';
  };

  # KWIN_DRM_DEVICES needs a stable, colon-free path to the desktop GPU's DRM
  # nodes, and which node that is does not stay put: pulling the RTX 2080 Ti
  # renumbered the PCIe root ports and moved the RTX 3060 from 0000:06:00.0
  # to 0000:07:00.0, so a udev SYMLINK rule pinned to the old slot created
  # nothing and kwin_wayland died with
  #
  #   kwin_core: Failed to open drm node /dev/dri/desktop-gpu-render:
  #   No such file or directory
  #
  # leaving the machine without a desktop. A SYMLINK rule cannot see the GPU
  # UUID, so it can only be pinned by slot (breaks on renumbering) or by
  # model (breaks on a card swap). This asks nvidia-smi instead, and the
  # UUID it matches on is the same desktopGpuUuid CUDA_VISIBLE_DEVICES uses,
  # so there is one answer to "which GPU is the desktop GPU" rather than two
  # that can disagree.
  #
  # What it does for the layouts this machine actually sees:
  #   3060 alone            -> UUID matches, alias the 3060 wherever it sits
  #   3060 + 2080 Ti        -> UUID picks the 3060, not the ML card
  #   2080 Ti alone         -> no UUID match, but it is the only NVIDIA GPU,
  #                            so alias it rather than leave no desktop
  #   two cards, no match   -> guess, and log the guess loudly: a card with
  #                            a monitor attached that is not the ML GPU
  #                            first, then any non-ML card. Refusing here
  #                            left the machine with no login screen at all
  #                            (2026-12-13: the 3060 moved to bus 4e and an
  #                            upper/lower-case slot mismatch hid it).
  #   no NVIDIA at all      -> exactly one DRM card is aliased as-is, with
  #                            the bound driver logged, so a nouveau fallback
  #                            is visible in the journal rather than silent
  desktopGpuAlias = pkgs.writeShellApplication {
    name = "desktop-gpu-alias";
    runtimeInputs = [ pkgs.coreutils pkgs.gnugrep pkgs.gawk ];
    text = ''
      want='${desktopGpuUuid}'
      dri=/dev/dri
      smi='${lib.getBin config.hardware.nvidia.package}/bin/nvidia-smi'

      # nvidia-smi is the one place the UUID and the PCI slot meet. It is
      # unusable when the proprietary module did not load at all, which is
      # itself worth seeing in the journal.
      gpus=""
      if [ -x "$smi" ]; then
        raw="$("$smi" --query-gpu=uuid,pci.bus_id --format=csv,noheader 2>/dev/null || true)"
        # When the driver is not loaded nvidia-smi writes its complaint to
        # stdout, not stderr ("NVIDIA-SMI has failed because it couldn't
        # communicate with the NVIDIA driver"), so keep only rows that are
        # actually a UUID and a PCI bus id. Normalised to "UUID BUSID".
        gpus="$(printf '%s\n' "$raw" | awk -F', *' '$1 ~ /^GPU-/ && $2 ~ /^[0-9a-fA-F]+:[0-9a-fA-F]+:[0-9a-fA-F]+\.[0-7]$/ { print $1, $2 }')"
      fi

      slot=""
      if [ -n "$gpus" ]; then
        slot="$(printf '%s\n' "$gpus" | awk -v want="$want" '$1 == want { print $2; exit }')"
        if [ -z "$slot" ] && [ "$(printf '%s\n' "$gpus" | grep -c .)" -eq 1 ]; then
          slot="$(printf '%s\n' "$gpus" | awk 'NF { print $2; exit }')"
          echo "desktop-gpu-alias: $want is not installed; aliasing the only NVIDIA GPU ($slot)"
        fi
      fi

      # sysfs class node ($1 = card|renderD) on PCI function $2.
      node_for() {
        local b
        for n in /sys/class/drm/"$1"[0-9]*; do
          # Connectors are card0-DP-1 etc.; only the whole-node name counts.
          b="$(basename "$n")"
          case "$b" in *-*) continue ;; esac
          [ -e "$n/device" ] || continue
          case "$(readlink -f "$n/device")" in
            *":$2") echo "$n"; return 0 ;;
          esac
        done
        return 1
      }

      card=""
      render=""
      if [ -n "$slot" ]; then
        # nvidia-smi pads the PCI domain (00000000:07:00.0); sysfs does not.
        # nvidia-smi also prints hex in upper case (4E:00.0) while sysfs
        # uses lower case (4e:00.0); without folding, any bus number with a
        # hex letter never matches and the two-GPU layout gets no desktop.
        pci="''${slot#*:}"
        pci="''${pci,,}"
        card="$(node_for card "$pci" || true)"
        render="$(node_for renderD "$pci" || true)"
      fi

      cards=""
      for n in /sys/class/drm/card[0-9]*; do
        b="$(basename "$n")"
        case "$b" in *-*) continue ;; esac
        # if/then rather than `test && assign`: a false test as the last
        # command of the loop body would trip errexit.
        if [ -e "$n/device" ]; then
          cards="$cards$n"$'\n'
        fi
      done
      count="$(printf '%s' "$cards" | grep -c . || true)"

      # Render node sharing a PCI function with card $1.
      render_for() {
        local n
        for n in /sys/class/drm/renderD[0-9]*; do
          [ -e "$n/device" ] || continue
          if [ "$(readlink -f "$n/device")" = "$(readlink -f "$1/device")" ]; then
            echo "$n"; return 0
          fi
        done
        return 1
      }

      # True when card $1 has a monitor plugged into any of its outputs.
      has_monitor() {
        local c
        for c in "$1"-*/status; do
          [ -r "$c" ] || continue
          if [ "$(cat "$c")" = connected ]; then return 0; fi
        done
        return 1
      }

      if [ -z "$card" ] || [ -z "$render" ]; then
        echo "desktop-gpu-alias: no DRM node matched $want (slot: ''${slot:-unknown}); $count DRM card(s) present; guessing" >&2
        [ "$count" -gt 0 ] || { echo "desktop-gpu-alias: no DRM cards at all; nothing to alias" >&2; exit 1; }

        # A wrong guess still gives a desktop; no alias gives none. So
        # always pick something, and say in the journal what was picked:
        #   1. a card with a monitor attached that is not the ML GPU
        #   2. any card that is not the ML GPU
        #   3. a card with a monitor attached (even the ML GPU)
        #   4. the first card
        ml=""
        mlslot="$(printf '%s\n' "$gpus" | awk -v m='${modelGpuUuid}' '$1 == m { print $2; exit }')"
        if [ -n "$mlslot" ]; then
          mlpci="''${mlslot#*:}"
          ml="$(node_for card "''${mlpci,,}" || true)"
        fi

        card=""
        reason=""
        while IFS= read -r c; do
          [ -n "$c" ] || continue
          if [ "$c" != "$ml" ] && has_monitor "$c"; then card="$c"; reason="monitor attached, not the ML GPU"; break; fi
        done <<< "$cards"
        if [ -z "$card" ]; then
          while IFS= read -r c; do
            [ -n "$c" ] || continue
            if [ "$c" != "$ml" ]; then card="$c"; reason="not the ML GPU"; break; fi
          done <<< "$cards"
        fi
        if [ -z "$card" ]; then
          while IFS= read -r c; do
            [ -n "$c" ] || continue
            if has_monitor "$c"; then card="$c"; reason="monitor attached"; break; fi
          done <<< "$cards"
        fi
        if [ -z "$card" ]; then
          card="$(printf '%s' "$cards" | awk 'NF { print; exit }')"
          reason="first DRM card"
        fi

        render="$(render_for "$card" || true)"
        [ -n "$render" ] || { echo "desktop-gpu-alias: $card has no render node" >&2; exit 1; }
        echo "desktop-gpu-alias: GUESSED $(basename "$card") at $(basename "$(readlink -f "$card/device")") ($reason; driver: $(basename "$(readlink -f "$card/device/driver")")). Update desktopGpuUuid if this is a new card." >&2
      fi

      ln -sfn "$(basename "$card")" "$dri/desktop-gpu"
      ln -sfn "$(basename "$render")" "$dri/desktop-gpu-render"
      echo "desktop-gpu-alias: desktop-gpu -> $(basename "$card"), desktop-gpu-render -> $(basename "$render")"
    '';
  };

  # KWin knows a new window's PID but not which terminal created that process.
  # Keep ancestry lookup outside the compositor; the tiny script only applies
  # an unambiguous result. Read-only kitty metadata handles its shared PID.
  launchOriginPython = pkgs.python3.withPackages (p: [ p.dbus-python p.pygobject3 ]);
  launchOrigin = pkgs.runCommand "launch-origin" { } ''
    mkdir -p $out/share/launch-origin
    cp ${./launch-origin}/*.py ${./launch-origin}/*.js $out/share/launch-origin/
  '';
  # kitty's OS windows come back after a crash on the screen and desktop they
  # were on; system/kitty-resurrect/service.py explains the three parts.
  # Same python as launch-origin: both are dbus + GLib services.
  # The safeguards' tests (docs/kitty-resurrect-safeguards.md) run here, so a
  # failing one fails the rebuild instead of reaching KWin.
  kittyResurrect = pkgs.runCommand "kitty-resurrect" {
    nativeBuildInputs = [ pkgs.nodejs launchOriginPython ];
  } ''
    src=${./kitty-resurrect}
    node --test $src/main.test.mjs
    HOME=$TMPDIR python3 -B -m unittest discover -s $src -p 'test_*.py' -v
    mkdir -p $out/share/kitty-resurrect
    cp $src/service.py $src/safeguards.py $src/watchdog.py $src/placement.py $src/kitty_snapshot.py $src/main.js \
      $out/share/kitty-resurrect/
  '';
  kittyResurrectCli = pkgs.writeShellApplication {
    name = "kitty-resurrect";
    runtimeInputs = [ pkgs.qt6.qttools ];
    text = ''
      # kitty-resurrect            restore the newest session that died
      # kitty-resurrect FILE       restore a saved one, e.g. from retired/
      # kitty-resurrect disable    kill switch: stop all resurrect behaviour
      # kitty-resurrect enable     remove the kill switch
      # kitty-resurrect reset      close the circuit breaker, clear attempts
      # kitty-resurrect status     safeguard state as JSON
      kill="''${XDG_CONFIG_HOME:-$HOME/.config}/kitty-resurrect/disabled"
      call() {
        qdbus org.nixos.KittyResurrect /org/nixos/KittyResurrect \
          "org.nixos.KittyResurrect.$1" "''${@:2}"
      }
      case "''${1:-}" in
        disable) mkdir -p "$(dirname "$kill")"; touch "$kill"
                 echo "kitty-resurrect disabled (takes effect within 10 s): $kill" ;;
        enable)  rm -f "$kill"; echo "kitty-resurrect kill switch removed" ;;
        reset)   call Reset ;;
        status)  call Status ;;
        *)       call Restore "''${1:+$(realpath -e "$1")}" ;;
      esac
    '';
  };
  # TMOG (https://tmog.org) is a third-party Qt 6 task manager shipped only as an
  # unsigned AppImage, so there is no nixpkgs attribute for it. wrapType2 runs it
  # in an FHS sandbox where its bundled Qt libs resolve. The .deb upstream also
  # offers is unusable here (no dpkg) and the .tar.gz ships no Qt of its own.
  # Pinned by hash: bump url and hash together when the beta updates.
  tmogVersion = "1.1.1";

  tmogSrc = pkgs.fetchurl {
    url = "https://tmog.org/downloads/TaskManagerOG-${tmogVersion}-x86_64.AppImage";
    hash = "sha256-EqHy7WDCiwdJoT7q7EaW8kGkJftnFdnndHgHzmLTsTk=";
  };

  # Same AppImage, unpacked, so the Plasma launcher can reuse the upstream
  # desktop entry and icon rather than us hand-writing them.
  tmogExtracted = pkgs.appimageTools.extract {
    pname = "tmog-task-manager";
    version = tmogVersion;
    src = tmogSrc;
  };

  tmog = pkgs.appimageTools.wrapType2 {
    pname = "tmog-task-manager";
    version = tmogVersion;
    src = tmogSrc;
    extraInstallCommands = ''
      install -Dm444 ${tmogExtracted}/com.tmog.taskmanager.desktop \
        $out/share/applications/com.tmog.taskmanager.desktop
      install -Dm444 ${tmogExtracted}/usr/share/icons/hicolor/512x512/apps/tmog-task-manager.png \
        $out/share/icons/hicolor/512x512/apps/tmog-task-manager.png
    '';
  };

  # Upstream ships an AppImage; the FHS wrapper supplies Linux runtime paths.
  # Keep the versioned URL and hash together so restores never fetch "latest".
  photonVersion = "0.1.35";
  photonSrc = pkgs.fetchurl {
    url = "https://downloads.tenzen.studio/photon/stable/linux/${photonVersion}/Photon-Studio-${photonVersion}-linux-x64.AppImage";
    hash = "sha256-kKhkrAn8JDlX1wFCJSOMlloHY/jlkSzgWAuBemXuQPU=";
  };
  photonExtracted = pkgs.appimageTools.extract {
    pname = "photon-studio";
    version = photonVersion;
    src = photonSrc;
  };
  photon = pkgs.appimageTools.wrapType2 {
    pname = "photon-studio";
    version = photonVersion;
    src = photonSrc;
    extraInstallCommands = ''
      install -Dm444 ${photonExtracted}/photon-studio.desktop \
        $out/share/applications/photon-studio.desktop
      substituteInPlace $out/share/applications/photon-studio.desktop \
        --replace-fail 'Exec=AppRun' 'Exec=photon-studio'
      install -Dm444 ${photonExtracted}/usr/share/icons/hicolor/512x512/apps/photon-studio.png \
        $out/share/icons/hicolor/512x512/apps/photon-studio.png
    '';
  };

  # OBS-Studio-Rust, the obs-rust port, from its pinned release AppImage.
  # Upstream ships its own desktop ID (io.github.obs_rust.OBSStudioRust); it is
  # renamed here to the obs-studio-rust names the dock pins. Stock OBS stays
  # installed alongside it.
  obsRustVersion = "1.0.1";
  obsRustSrc = pkgs.fetchurl {
    url = "https://github.com/obs-rust/obs-studio/releases/download/obs-studio-rust-v${obsRustVersion}/OBS-Studio-Rust-${obsRustVersion}-linux-x86_64.AppImage";
    hash = "sha256-xpMgMXy33wKmfzeZwX2SS4YzQx/e/oFvhx/ff1dr6aA=";
  };
  obsRustExtracted = pkgs.appimageTools.extract {
    pname = "obs-studio-rust";
    version = obsRustVersion;
    src = obsRustSrc;
  };
  obsRust = pkgs.appimageTools.wrapType2 {
    pname = "obs-studio-rust";
    version = obsRustVersion;
    src = obsRustSrc;
    # NixOS keeps NVIDIA's EGL Wayland platform configs under /run/opengl-driver,
    # not /usr/share/egl. Without this, libEGL_nvidia can't claim the Wayland
    # display and OBS silently renders on Mesa llvmpipe (CPU, ~10 fps).
    # Upstream AppRun does this itself since obs-rust/obs-studio#722; drop
    # this once obsRustVersion includes it.
    profile = ''
      if [ -z "''${__EGL_EXTERNAL_PLATFORM_CONFIG_DIRS:-}" ] && [ -d /run/opengl-driver/share/egl/egl_external_platform.d ]; then
        export __EGL_EXTERNAL_PLATFORM_CONFIG_DIRS=/run/opengl-driver/share/egl/egl_external_platform.d
        # Same gap for OpenCL: the sandbox has no /etc/OpenCL/vendors, so
        # Zoom's bundled loader found no platform and its clDNN effects
        # (blur, backgrounds, denoise) ran on the CPU. This finds the RTX.
        export OCL_ICD_VENDORS=/run/opengl-driver/etc/OpenCL/vendors
        # Settings Zoom rewrites on exit, so they are set before every start.
        # xwayland=true: native Wayland draws through NVIDIA's GLES path,
        # where the camera self-view rendered black (2026-11-03); XWayland
        # uses desktop GL via GLX, still on the GPU, and the camera works.
        # enablegpucomputeutilization lets those effects use the GPU.
        conf="\''${XDG_CONFIG_HOME:-\$HOME/.config}/zoomus.conf"
        if [ -f "\$conf" ]; then
          ${pkgs.crudini}/bin/crudini --set "\$conf" General xwayland true
          ${pkgs.crudini}/bin/crudini --set "\$conf" General enablegpucomputeutilization true
          # Hardware video encode/decode keys from the Win/Mac client. The
          # Linux build links no NVENC/NVDEC/VA-API backend, so these are
          # expected to do nothing; set on the off chance a later build
          # wires one up. Check: the zoom process maps no libnvidia-encode.
          ${pkgs.crudini}/bin/crudini --set "\$conf" General enablehardwareaccforvideosend true
          ${pkgs.crudini}/bin/crudini --set "\$conf" General enablehardwareaccforvideoreceive true
        fi
      fi
    '';
    extraInstallCommands = ''
      install -Dm444 ${obsRustExtracted}/io.github.obs_rust.OBSStudioRust.desktop \
        $out/share/applications/obs-studio-rust.desktop
      substituteInPlace $out/share/applications/obs-studio-rust.desktop \
        --replace-fail 'Exec=obs-studio-rust-gui' 'Exec=obs-studio-rust' \
        --replace-fail 'Icon=io.github.obs_rust.OBSStudioRust' 'Icon=obs-studio-rust' \
        --replace-fail 'Name=OBS-Studio-Rust' 'Name=OBS Studio (Rust)'
      install -Dm444 ${obsRustExtracted}/usr/share/icons/hicolor/512x512/apps/io.github.obs_rust.OBSStudioRust.png \
        $out/share/icons/hicolor/512x512/apps/obs-studio-rust.png
      install -Dm444 ${obsRustExtracted}/usr/share/icons/hicolor/scalable/apps/io.github.obs_rust.OBSStudioRust.svg \
        $out/share/icons/hicolor/scalable/apps/obs-studio-rust.svg
    '';
  };

  # ghd (https://github.com/forge-ci/ghd) is the gh backend the fbuild repo
  # selects with `gh.backend = "ghd"` in its own gh config; without the binary
  # every `gh run watch`-style call in that repo fails asking for it. Upstream
  # publishes no nixpkgs attribute and no release binary, only PyPI wheels, and
  # the shipped abi3 wheel is a real build: `_native.abi3.so` and the bundled
  # `bin/ghd` are glibc-linked ELFs carrying maturin's `/work/package/lib`
  # RPATH, so autoPatchelfHook is required or the console script dies looking
  # for libgcc_s at a path that never existed. wheel tag cp310-abi3 loads on
  # this python3 (3.13). Pinned by hash: bump url and hash together.
  ghdVersion = "0.3.2";
  ghdSrc = pkgs.fetchurl {
    url = "https://github.com/forge-ci/ghd/releases/download/v${ghdVersion}/ghd-${ghdVersion}-cp310-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl";
    hash = "sha256-ayN6x1EpdSIMgcqGaT1s6cwDFUAmHCd8dKOR1izRmR8=";
  };
  ghd = pkgs.python3.pkgs.buildPythonPackage {
    pname = "ghd";
    version = ghdVersion;
    format = "wheel";
    src = ghdSrc;
    nativeBuildInputs = [ pkgs.autoPatchelfHook ];
    buildInputs = [ pkgs.stdenv.cc.cc.lib ];
    # Both ELFs really do import and run; this catches a wheel whose abi3 tag
    # stops matching the python3 we build against.
    pythonImportsCheck = [ "ghd" ];
    meta.mainProgram = "ghd";
  };

  # Hermes Agent, from the flake input pinned in flake.nix. `bin/hermes` is a
  # wrapper that carries its own sealed uv2nix venv and runtime tools (node,
  # git, ripgrep, ffmpeg) on PATH, so the units below do not need VIRTUAL_ENV
  # or the hand-built PATH the `hermes gateway install` units carried.
  # Local build workers (notably fbuild-daemon) need a 16 GiB budget.
  # Upstream caps them at 4 GiB even when the environment requests more.
  hermesSource = pkgs.applyPatches {
    name = "hermes-source-worker-memory";
    src = inputs.hermes-agent;
    postPatch = ''
      substituteInPlace tools/process_registry.py \
        --replace-fail '_WORKER_MEMORY_MAX_CAP_BYTES = 4 * 1024 * 1024 * 1024' \
                       '_WORKER_MEMORY_MAX_CAP_BYTES = 16 * 1024 * 1024 * 1024' \
        --replace-fail 'capped at 4 GiB' 'capped at 16 GiB'
    '';
  };
  hermesBuildPkgs = inputs.hermes-agent.inputs.nixpkgs.legacyPackages.${pkgs.stdenv.hostPlatform.system};
  hermesPkg = hermesBuildPkgs.callPackage "${hermesSource}/nix/hermes-agent.nix" {
    inherit (inputs.hermes-agent.inputs) uv2nix pyproject-nix pyproject-build-systems;
    npm-lockfile-fix = inputs.hermes-agent.inputs.npm-lockfile-fix.packages.${pkgs.stdenv.hostPlatform.system}.default;
    # Since 0.22 the runtime tools come from pm/lock.json, translated by
    # upstream's nix/pm-packages.nix; nix/packages.nix filters it the same way.
    pmPackages = hermesBuildPkgs.lib.filterAttrs (_: hermesBuildPkgs.lib.isDerivation)
      (hermesBuildPkgs.callPackage "${hermesSource}/nix/pm-packages.nix" { });
    # Upstream moved versioning into git tags and hardcodes `version = "0.0.0"`
    # in pyproject.toml, so the derivation falls back to 0.0.0 unless told
    # otherwise. That is not cosmetic: `hermes --version` gates plugin and
    # feature availability on it, and everything needing >= 0.21.5 (the
    # Home Assistant plugin) refuses to load against a 0.0.0 build. Keep this
    # in step with the pinned rev in flake.nix -- flake.nix currently pins
    # 4ea8d23 (tag v0.22.5+canary.20261025T065651Z, upstream main on
    # 2026-10-25), so bump both together.
    version = "0.22.5";
    rev = inputs.hermes-agent.rev;
    extraDependencyGroups = [
      "anthropic" "azure-identity" "bedrock" "daytona" "dingtalk"
      "edge-tts" "exa" "fal" "feishu" "firecrawl"
      "messaging" "modal" "parallel-web" "tts-premium" "vercel" "voice" "matrix"
    ];
  };

  # Kept in `let` only for its 1024x1024 PNG icon (used by `hermesLauncher`
  # and `hermesIcon`). Deliberately NOT in `environment.systemPackages` so
  # its stale Nix `bin/hermes-desktop` binary and competing
  # `com.nousresearch.hermes.desktop` entry never appear alongside the live
  # hermes-slim `hermes-launcher.desktop` (zackees/nixos#84).
  hermesDesktop = hermesPkg.passthru.hermesDesktop.override {
    extraEnv.HERMES_HOME = "/home/niteris/dev/hermes";
  };

  # Icon-only package exposing `/run/current-system/sw/share/icons/hicolor/1024x1024/apps/hermes.png`
  # for `system/dev-launcher/contents/ui/main.qml` without installing
  # `hermesDesktop`'s binary or `.desktop` file (zackees/nixos#84).
  hermesIcon = pkgs.runCommand "hermes-icon" { } ''
    install -Dm644 "${hermesDesktop}/share/icons/hicolor/1024x1024/apps/hermes.png" \
      "$out/share/icons/hicolor/1024x1024/apps/hermes.png"
  '';

  # The desktop icon's entry: a click opens the native app, and right-click
  # offers the web view (pyweb-view of go/hermes), so either is one gesture
  # away with no dialog in front of the common case.
  hermesLauncher = pkgs.makeDesktopItem {
    name = "hermes-launcher";
    desktopName = "Hermes";
    comment = "Click: desktop app. Right-click: web app.";
    # --ozone-platform=wayland up front: without it the app re-executes
    # itself to add the flag (wslg-launch.ts), leaving a second full Electron
    # (main, GPU, zygotes, ~500 MB) idling as the parent and doubling startup.
    # systemd-run gives it its own scope at CPUWeight 1000, ten times a kitty
    # build scope, so it stays usable under load. Not a negative nice: that
    # is what froze the desktop when Chromium had it (see DefaultLimitNICE).
    # --no-sandbox on the command line, not left to the app: its "sticky
    # sandbox fallback" only appends the switch at runtime, which reaches the
    # GPU process but not the renderer zygote, already forked sandboxed. Every
    # sandboxed renderer then died at startup (SIGILL, "FATAL ... incorrect
    # permissions on /dev/shm") about once a second, the window stayed blank,
    # and because the GPU process never died the CPU fallback never fired.
    # Launch the live hermes-slim source checkout via linux-source-launch.mjs --
    # the same checkout hermes-gateway.service runs -- so Desktop and Gateway
    # always share one commit SHA, and KWin summons existing windows to the
    # current virtual desktop. Use hermesBuildPkgs.electron to match the ABI of
    # apps/desktop/build/native-deps. (zackees/nixos#66)
    exec = "systemd-run --user --scope --quiet -p CPUWeight=1000 --setenv=HERMES_HOME=/home/niteris/dev/hermes --setenv=HERMES_DESKTOP_PYTHON=/home/niteris/dev/talos-hq/hermes-slim/.venv-desktop/bin/python ${pkgs.nodejs}/bin/node /home/niteris/dev/talos-hq/hermes-slim/apps/desktop/scripts/linux-source-launch.mjs ${hermesBuildPkgs.electron}/bin/electron --ozone-platform=wayland --no-sandbox";
    icon = "${hermesIcon}/share/icons/hicolor/1024x1024/apps/hermes.png";
    categories = [ "Network" ];
    startupWMClass = "com.nousresearch.hermes";
    actions.web = {
      name = "Open Hermes Web";
      exec = "systemd-run --user --scope --quiet -p CPUWeight=1000 /home/niteris/.local/bin/pyweb-view go/hermes";
      icon = "pyweb-view.hermes";
    };
  };

  # ── A "Docker" launcher for the dock ──
  # Docker ships no GUI of its own -- the engine is a daemon, and the window
  # people call "Docker" is Docker Desktop, which does not exist here. So the
  # dock icon has to be built. It fronts lazydocker, a TUI covering the same
  # ground Desktop's dashboard does: containers, images, volumes, logs, stats.
  #
  # podman-desktop is still installed and is the richer GUI, but it is filed
  # under a name that gives no hint it drives Docker, which is exactly the
  # confusion this entry exists to fix.
  dockerIcon = pkgs.writeTextFile {
    name = "docker-tui-icon";
    destination = "/share/icons/hicolor/scalable/apps/docker-tui.svg";
    # Drawn here rather than pulled from a theme: no icon set on this machine
    # carries a docker or even a generic container glyph (checked breeze,
    # breeze-dark and hicolor), and utilities-terminal would defeat the whole
    # point of making it recognisable at a glance. Deliberately chunky --
    # it renders at 22px in the panel, where thin detail turns to mud.
    text = ''
      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48">
        <g fill="#2496ed">
          <rect x="14" y="19" width="6" height="6" rx="1"/>
          <rect x="21" y="19" width="6" height="6" rx="1"/>
          <rect x="28" y="19" width="6" height="6" rx="1"/>
          <rect x="14" y="12" width="6" height="6" rx="1"/>
          <rect x="21" y="12" width="6" height="6" rx="1"/>
          <rect x="21" y="5" width="6" height="6" rx="1"/>
          <path d="M3 27h37c0 7-5 12-13 12H15C8 39 3 34 3 28z"/>
          <path d="M40 22c2-2 5-2 6 1-1 3-4 4-6 2z"/>
        </g>
      </svg>
    '';
  };

  dockerTui = pkgs.makeDesktopItem {
    name = "docker-tui";
    desktopName = "Docker";
    genericName = "Container manager";
    comment = "Containers, images, volumes and logs";
    # --class is what makes the running window group under this launcher
    # instead of appearing as a second, unrelated kitty task.
    exec = "kitty --class docker-tui -e lazydocker";
    icon = "docker-tui";
    categories = [ "Development" "System" ];
    terminal = false;
    startupWMClass = "docker-tui";
  };

  # The "monitor" button on the top panel: one click opens KWin's Overview,
  # the current desktop's windows with a bar of every desktop across the
  # top. It fires the same global shortcut KWin already owns, through
  # kglobalaccel's D-Bus, so there is no second code path to drift from the
  # keybinding. The comment is the widget's hover tooltip and is there on
  # purpose: the button exists as much to teach Super+W as to be clicked.
  #
  # Overview, not Grid View, on purpose: KWin's Grid View draws the desktops
  # with no labels at all, and the desktop names -- and the double-click
  # inline editor for them -- exist only in Overview's DesktopBar
  # (kwin src/plugins/overview/qml/DesktopBar.qml; Main.qml has no name
  # label in the grid state). Wanting to *see and rename* desktops from the
  # button is what moved it; Super+G followed for the same reason.
  gridView = pkgs.makeDesktopItem {
    name = "grid-view";
    desktopName = "Desktops";
    comment = "Show your desktops, named; double-click a name to rename (Super+G)";
    exec = "qdbus org.kde.kglobalaccel /component/kwin org.kde.kglobalaccel.Component.invokeShortcut \"Overview\"";
    icon = "virtual-desktops";
    categories = [ "System" ];
    terminal = false;
    noDisplay = true;
  };

  # kitty, but every window in ONE process.
  #
  # A pane can only be dragged between OS windows of the SAME kitty process.
  # The drag payload's mime type is
  # application/net.kovidgoyal.kitty-window-<pid> and the receiving side looks
  # up a key built from its OWN pid, so across processes the type simply never
  # matches and the drop falls through to kitty's generic handler -- it lands
  # as a text/file drop into the terminal, which looks exactly like the drop
  # being ignored. Six dock-launched kitties were six sealed universes; this
  # makes every launch join the running one instead. It is not only about
  # dragging: `detach_window ask` builds its list from all_tabs, also
  # process-scoped, so nothing at all could move a pane between them.
  #
  # The tradeoff was taken deliberately: one process now holds every terminal,
  # so a kitty crash takes all of them rather than one window.
  #
  # Derived from the packaged entry with sed rather than written out fresh, so
  # it keeps whatever kitty's own file says -- the icon, and the X-TerminalArg*
  # keys KDE reads to launch things in a terminal -- instead of freezing a copy
  # that silently goes stale at the next kitty bump. The grep is the guard that
  # makes that safe: if upstream ever stops spelling it `Exec=kitty` the sed
  # would quietly do nothing and this build fails instead.
  #
  # This deliberately collides with pkgs.kitty's own kitty.desktop; lib.hiPrio
  # where it is installed is what settles that. It has to win, because
  # dockLaunchers below pins the absolute path in the system profile.
  # ── Mouse back/forward on the desktop walk desktop history (#61) ──
  # Two containment-action plugins of our own; see pkgs/step-desktop for
  # why nothing stock will do. Bound to BackButton/ForwardButton in the
  # desktopScript below, and RollOverDesktops=false in kwinrc is what makes
  # them stop at the ends instead of wrapping.
  stepDesktop = pkgs.callPackage ./pkgs/step-desktop { };
  # docker-vm builds through `soldr cargo`. Build it with the soldr release
  # pinned in ../soldr.json, which scripts/apply.sh refreshes to soldr's
  # newest GitHub release before every build (0.9.15 SIGTERMed rustc under
  # load, soldr#2781).
  dockerVm = inputs.docker-vm.packages.${pkgs.stdenv.hostPlatform.system}.docker-vm.override {
    soldr = inputs.docker-vm.lib.mkSoldr (builtins.fromJSON (builtins.readFile ../soldr.json));
  };

  # ── Reorder virtual desktops live ──
  # KWin's D-Bus API can create, remove and rename desktops but not move
  # them; the scripting API's workspace.moveDesktop(desktop, position) can
  # (verified on 6.7.4). Positions are 1-based. KDE saves the order; keep
  # kwin.virtualDesktops unset so activation preserves live edits.
  # Dragging works too, but only in Grid View: Main.qml's per-desktop
  # DragHandler is `enabled: gridVal !== 0`, and it drops through
  # Workspace.moveDesktop. Overview's DesktopBar has no drag-reorder in
  # 6.7.4 (upstream MR 9832 adds it). `desktop-move left|right` is the
  # keyboard route: it shifts the desktop showing on the focused screen,
  # bound to Meta+Ctrl+Alt+Left/Right via hotkeys.commands.
  desktopMove = pkgs.writeShellApplication {
    name = "desktop-move";
    runtimeInputs = [ pkgs.qt6.qttools pkgs.coreutils ];
    text = ''
      usage="usage: desktop-move left|right | FROM TO (1-based positions)"
      case "''${1:?$usage}" in
        left|right)
          dir=-1; [ "$1" = right ] && dir=1
          code="var d = workspace.desktops;
                var cur = workspace.currentDesktopForScreen(workspace.activeScreen);
                var i = d.indexOf(cur), j = i + ($dir);
                if (i >= 0 && j >= 0 && j < d.length) workspace.moveDesktop(cur, j);"
          ;;
        *)
          from="$1"; to="''${2:?$usage}"
          code="workspace.moveDesktop(workspace.desktops[$((from - 1))], $((to - 1)));"
          ;;
      esac
      js="$(mktemp --suffix=.js)"
      trap 'rm -f "$js"' EXIT
      echo "$code" > "$js"
      id="$(qdbus org.kde.KWin /Scripting org.kde.kwin.Scripting.loadScript "$js" desktop-move)"
      qdbus org.kde.KWin "/Scripting/Script$id" org.kde.kwin.Script.run > /dev/null
      sleep 0.5
      qdbus org.kde.KWin /Scripting org.kde.kwin.Scripting.unloadScript desktop-move > /dev/null
    '';
  };

  # ── External links open in a fresh Chromium window ──
  kittyOpenUrl = pkgs.writeShellApplication {
    name = "kitty-open-url";
    runtimeInputs = [ pkgs.coreutils pkgs.util-linux ];
    text = ''
      url="$1"
      # A mouse-aware pane can open a clicked link through xdg-open while
      # kitty opens the same hyperlink through open_url_with. Both reach
      # this wrapper. Serialize the check so concurrent requests agree.
      if [ -n "''${XDG_RUNTIME_DIR:-}" ]; then
        recent_link="$XDG_RUNTIME_DIR/kitty-open-url.recent"
        if (
          flock 9 || exit 1
          read -r uptime _ < /proc/uptime || exit 1
          now=$((10#''${uptime/./}))
          read -r digest _ < <(printf '%s' "$url" | sha256sum) || exit 1
          if read -r previous_time previous_digest <&9 &&
             [ "$digest" = "$previous_digest" ] &&
             [ "$((now - previous_time))" -lt 75 ]; then
            exit 0
          fi
          printf '%s %s\n' "$now" "$digest" > "$recent_link"
          exit 1
        ) 9<>"$recent_link"; then
          exit 0
        fi
      fi

      # Started by the user manager, not as our child: a link opened by an
      # agent (nice 19, inside a weight-10 kitty build scope) would otherwise
      # put the whole browser there, and Zoom after it when a meeting link is
      # clicked -- see the zoom wrapper. A running Chromium just takes the
      # URL and the unit exits at once.
      exec systemd-run --user --quiet --collect --unit="app-chromium-cdp@$$.service" \
        /run/current-system/sw/bin/chromium-cdp --new-window -- "$url" >/dev/null 2>&1
    '';
  };
  # Route xdg-open through the same launcher so terminal apps and kitty
  # agree on opening a new window and share duplicate detection (#41).
  browserHere = pkgs.makeDesktopItem {
    name = "browser-here";
    desktopName = "Chromium (new window)";
    exec = "${kittyOpenUrl}/bin/kitty-open-url %u";
    icon = "${pkgs.chromium}/share/icons/hicolor/256x256/apps/chromium.png";
    noDisplay = true;
    mimeTypes = [ "x-scheme-handler/http" "x-scheme-handler/https" "text/html" "application/xhtml+xml" ];
  };

  # ── Run a locally built Tauri / WebKitGTK app ──
  # A Rust binary built here (extension2's `soldr cargo build -p tw-orange`)
  # finds GTK and WebKitGTK through pkg-config at link time, but gets the Nix
  # store glibc loader as its interpreter and an empty RUNPATH. It therefore
  # never goes through nix-ld, and dies at start with `libgdk-3.so.0: cannot
  # open shared object file` although every library it names is installed.
  # Adding them to the nix-ld list below does not help that binary -- only a
  # /lib64 loader consults nix-ld -- so this does at run time what
  # wrapGAppsHook would have done at build time: the library path, GIO's TLS
  # module (WebKit fetches https through glib-networking, and without it every
  # remote page fails), and the GSettings schemas GTK aborts without the first
  # time a file dialog opens.
  #
  # One wrapper covers X11 and Wayland alike: GTK picks its backend when the
  # app starts, from WAYLAND_DISPLAY / DISPLAY, not when it is compiled.
  #
  #   tauri-run target/debug/tw-orange --test
  tauriRun = pkgs.writeShellApplication {
    name = "tauri-run";
    text = ''
      if [ "$#" -eq 0 ]; then
        echo "usage: tauri-run <binary> [args...]" >&2
        exit 2
      fi
      export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath (with pkgs; [
        webkitgtk_4_1 gtk3 libsoup_3 glib cairo gdk-pixbuf pango harfbuzz
        at-spi2-core dbus openssl
      ])}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
      export GIO_EXTRA_MODULES="${pkgs.glib-networking}/lib/gio/modules''${GIO_EXTRA_MODULES:+:$GIO_EXTRA_MODULES}"
      export XDG_DATA_DIRS="${pkgs.gtk3}/share/gsettings-schemas/${pkgs.gtk3.name}:${pkgs.gsettings-desktop-schemas}/share/gsettings-schemas/${pkgs.gsettings-desktop-schemas.name}''${XDG_DATA_DIRS:+:$XDG_DATA_DIRS}"
      exec "$@"
    '';
  };

  # ── The sudo password dialog ──
  # Password plus One Time / 15 Min / 4 Hours / All Day. ksshaskpass could not do
  # this: its "remember" checkbox only appears for ssh and git prompts it
  # recognises, and `[sudo] password for niteris:` is not one of them.
  sudoAskpass = pkgs.callPackage ./pkgs/sudo-askpass { };

  kittySingleInstance = pkgs.runCommand "kitty-single-instance-desktop" { } ''
    mkdir -p $out/share/applications
    sed 's/^Exec=kitty$/Exec=kitty --single-instance/' \
      ${pkgs.kitty}/share/applications/kitty.desktop \
      > $out/share/applications/kitty.desktop
    grep -q -- '--single-instance' $out/share/applications/kitty.desktop
  '';

  # ── The dock's launcher strip ──
  # quicklaunch takes fully-qualified file:// URLs, NOT the `applications:`
  # form the task manager accepts, and NOT preferred:// either. Given an
  # `applications:` URL it still creates the entries -- it just cannot resolve
  # any of them, so you get the right number of blank placeholder icons.
  # Verified both ways against a live widget before this was written.
  #
  # That is also why preferred://filemanager had to be a file manager by
  # name: there is no scheme here that expands to a default application.
  # Nautilus, not Dolphin, since it became every app's Save dialog too
  # (system/nautilus.nix explains why).
  # Both go through plasmoid.nix, which fails the build on QML that would
  # not load, rather than leaving it to fail when the widget is opened.
  devLauncherApplet = import ./plasmoid.nix { inherit pkgs; } {
    name = "dev-launcher";
    src = ./dev-launcher;
  };
  dockLaunchers = map (d: "file:///run/current-system/sw/share/applications/${d}") [
    "systemsettings.desktop"
    "org.gnome.Nautilus.desktop"
    "chromium-cdp.desktop"
    "org.kde.korganizer.desktop"
    "kitty.desktop"
    # Remote support: taking over someone else's machine (system/rustdesk.nix).
    "rustdesk.desktop"
  ];
  # Dock folders (#39): the rest of what was one long strip, grouped so the
  # dock reads as a handful of targets. Same hover-open shape as Media and
  # Dev, from one widget source (system/launcher-group); each group is its
  # own plugin id, since plasmashell keys an applet's code by id.
  mkLauncherGroup = { id, name, icon, apps }:
    let
      app = a: {
        inherit (a) name icon;
        desktop = "/run/current-system/sw/share/applications/${a.desktop}";
      };
      src = pkgs.runCommand "launcher-group-${id}-src" { } ''
        cp -r ${./launcher-group} $out
        chmod -R u+w $out
        cat > $out/metadata.json <<'JSON'
        ${builtins.toJSON {
          KPackageStructure = "Plasma/Applet";
          KPlugin = {
            Id = "org.niteris.${id}"; Name = name; Icon = icon;
            Description = "${name} launcher that opens on hover";
            Category = "Utilities"; Version = "1.0";
          };
        }}
        JSON
      '';
    in import ./plasmoid.nix { inherit pkgs; } {
      name = id;
      inherit src;
      substitutions = {
        "@NAME@" = name;
        "@APPS@" = builtins.toJSON (map app apps);
      };
    };
  launcherGroups = {
    media-launcher = mkLauncherGroup {
      id = "media-launcher"; name = "Media Apps"; icon = "folder-videos";
      apps = [
        { name = "Photon Studio"; icon = "photon-studio"; desktop = "photon-studio.desktop"; }
        { name = "Kdenlive"; icon = "org.kde.kdenlive"; desktop = "org.kde.kdenlive.desktop"; }
        { name = "HandBrake"; icon = "fr.handbrake.ghb"; desktop = "fr.handbrake.ghb.desktop"; }
        { name = "OBS Studio (Rust)"; icon = "obs-studio-rust"; desktop = "obs-studio-rust.desktop"; }
        { name = "LosslessCut"; icon = "losslesscut"; desktop = "losslesscut.desktop"; }
        { name = "Glaxnimate"; icon = "org.kde.glaxnimate"; desktop = "org.kde.glaxnimate.desktop"; }
        { name = "VLC"; icon = "vlc"; desktop = "vlc.desktop"; }
      ];
    };
    chat-launcher = mkLauncherGroup {
      id = "chat-launcher"; name = "Chat"; icon = "org.telegram.desktop";
      apps = [
        { name = "Telegram"; icon = "org.telegram.desktop"; desktop = "org.telegram.desktop.desktop"; }
        { name = "Signal"; icon = "signal-desktop"; desktop = "signal.desktop"; }
        { name = "Discord"; icon = "Dorion"; desktop = "Dorion.desktop"; }
        { name = "Slack"; icon = "slack"; desktop = "slack.desktop"; }
        { name = "Zoom"; icon = "Zoom"; desktop = "Zoom.desktop"; }
      ];
    };
    tools-launcher = mkLauncherGroup {
      id = "tools-launcher"; name = "Tools"; icon = "applications-utilities";
      apps = [
        { name = "Sublime Text"; icon = "sublime-text"; desktop = "sublime_text.desktop"; }
        { name = "DBeaver"; icon = "dbeaver"; desktop = "dbeaver.desktop"; }
        { name = "Docker TUI"; icon = "docker-tui"; desktop = "docker-tui.desktop"; }
        { name = "Podman Desktop"; icon = "podman-desktop"; desktop = "podman-desktop.desktop"; }
        { name = "Docker VM"; icon = "docker-vm"; desktop = "docker-vm.desktop"; }
        { name = "LibreOffice"; icon = "libreoffice-startcenter"; desktop = "startcenter.desktop"; }
        { name = "Boatswain"; icon = "com.feaneron.Boatswain"; desktop = "com.feaneron.Boatswain.desktop"; }
      ];
    };
  };
  # Hermes moved from this strip into the Dev group (system/dev-launcher).

  # ── The user's writable Python ──
  # Pinned here because this version number has to appear in three places
  # that must never drift apart: the uv download, the venv built from it,
  # and pipx's default interpreter. See the sessionVariables and the
  # user-python-venv unit further down for what it is all for.
  userPythonVersion = "3.13";
  userPythonHome =
    "$HOME/.local/share/uv/python/cpython-${userPythonVersion}-linux-x86_64-gnu";
  # boatswain has no NixOS module, so the autostart item that
  # programs.streamdeck-ui would have provided has to be made by hand.
  # Without it the deck stays dark until someone launches the app.
  # A desktop entry for ChatGPT, so the Stream Deck has an application to
  # launch rather than a URL to shell out to. Boatswain's action for this is
  # "launch application", which takes a .desktop entry -- giving it one keeps
  # the button's target declared here instead of typed into the GUI.
  #
  # Brave by name rather than xdg-open: the dock already pins Brave outright
  # for the same reason, that preferred:// and mimetype defaults resolve
  # unpredictably with two browsers installed.
  # Drawn here for the same reason dockerIcon is: no icon theme on this
  # machine carries anything for ChatGPT, and the alternatives are worse. A
  # generic globe says nothing on a 32-key deck where every key is a glyph,
  # and fetchurl'ing the real mark would put a remote asset and a hash in the
  # build for a decoration. This is an approximation, not the official logo --
  # the hexagonal lattice and the brand green, which is what actually has to
  # be recognisable at 96px on a key and 22px in the dock.
  chatgptIcon = pkgs.writeTextFile {
    name = "chatgpt-web-icon";
    destination = "/share/icons/hicolor/scalable/apps/chatgpt-web.svg";
    text = ''
      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48">
        <g fill="none" stroke="#10a37f" stroke-width="3.6"
           stroke-linecap="round" stroke-linejoin="round">
          <path d="M24 6 L37.9 14 L37.9 30 L24 38 L10.1 30 L10.1 14 Z"/>
          <path d="M24 6 L24 22 L37.9 30"/>
          <path d="M10.1 14 L24 22 L24 38"/>
        </g>
      </svg>
    '';
  };

  chatgptLauncher = pkgs.makeDesktopItem {
    name = "chatgpt-web";
    desktopName = "ChatGPT";
    comment = "chat.openai.com";
    exec = "brave https://chat.openai.com";
    icon = "chatgpt-web";
    categories = [ "Network" ];
    terminal = false;
  };

  boatswainAutostart = pkgs.makeAutostartItem {
    name = "com.feaneron.Boatswain";
    package = pkgs.boatswain;
  };

  # ── Shared libraries for foreign (non-Nix) binaries ──
  #
  # NixOS has no /usr/lib, so a prebuilt ELF that was linked on Ubuntu finds
  # none of its DT_NEEDED libraries. `programs.nix-ld` below answers that: it
  # installs a shim at the FHS loader path every such binary names in its
  # PT_INTERP, and that shim searches this list. Anything NOT in this list is
  # invisible to every downloaded toolchain, pip wheel, npm postinstall,
  # AppImage and vendor SDK on the machine.
  #
  # The nix-ld module ships a default list, but assigning `libraries` REPLACES
  # it rather than extending it, so the module's own entries are restated here
  # (first group) instead of being silently dropped. The rest is the set a
  # "normal" distro would have had installed anyway, grouped by what tends to
  # need it. Adding to this list costs closure size and nothing else -- it
  # puts libraries on a search path, it does not put them on PATH or make them
  # available to the compiler at build time.
  #
  # A missing entry does not look like a missing library. It surfaces as
  # `error while loading shared libraries` from a program that worked
  # yesterday on another machine, or -- worse, for Python -- as a wheel that
  # installs perfectly and only fails at `import`.
  #
  # DO NOT DIAGNOSE THIS WITH `ldd`. It reports every soname on this list as
  # "not found" for a foreign binary that in fact runs perfectly, because ldd
  # invokes the loader directly and so never goes through the PT_INTERP shim
  # that does the resolving. An audit built on ldd output will report a
  # working toolchain as broken -- ~/.clang-tool-chain's ld.lld reads as
  # missing both libxml2.so.2 and libz.so.1 and still links. Run the binary
  # and read its exit status, or use `patchelf --print-needed` to see what it
  # wants and check those names against the shim directory:
  #
  #   ls /run/current-system/sw/share/nix-ld/lib
  #
  # The one real artefact of the libxml2 shim below is a warning, not a
  # failure: "no version information available", printed twice per ld.lld
  # invocation because the aliased 2.15 library carries different symbol
  # version tags than a real 2.9. It is noise in a build log and nothing
  # more; the link succeeds.
  legacySonameShims = pkgs.runCommand "legacy-soname-shims" { } ''
    mkdir -p $out/lib
    # libxml2 bumped its soname from .so.2 to .so.16 in 2.15, and nixpkgs is
    # past that bump. Prebuilt LLVM binaries are still linked against .so.2 --
    # the clang-tool-chain ld.lld that FastLED builds with refuses to start
    # without it. lld calls into libxml2 only to merge Windows COFF manifests
    # and never touches it on an ELF link, so aliasing the current library
    # under the old name is safe for that use. If something ever needs the
    # real 2.9-era ABI, pin an older libxml2 rather than widening this shim.
    ln -s ${pkgs.libxml2.out}/lib/libxml2.so $out/lib/libxml2.so.2
  '';

  foreignBinaryLibraries = with pkgs; [
    # The nix-ld module's own defaults, restated (see above).
    zlib zstd stdenv.cc.cc curl openssl attr libssh bzip2 libxml2 acl
    libsodium util-linux xz systemd

    # C/C++ runtime and the bits a compiler-adjacent tool links against.
    stdenv.cc.cc.lib libffi libxcrypt elfutils libunwind

    # libxcrypt-legacy as WELL as libxcrypt, because they ship different
    # sonames rather than different versions of one: current libxcrypt is
    # libcrypt.so.2, and everything built against glibc's old crypt still
    # asks for libcrypt.so.1. uv's prebuilt CPython 3.10 and 3.11 do, so
    # `import crypt` on those interpreters died with "libcrypt.so.1: cannot
    # open shared object file" -- the exact install-fine/import-fails shape
    # described above, and invisible until something reaches for it.
    # Harmless on 3.13, which dropped the crypt module entirely.
    libxcrypt-legacy

    # Console and scripting libraries. Prebuilt Python/Node builds and any
    # vendored interpreter want these.
    ncurses readline sqlite expat pcre2 icu

    # Compression beyond the defaults; used by toolchains that bundle their
    # own archivers.
    lz4 brotli snappy

    # Graphics/desktop. Electron apps, Playwright/Puppeteer browsers and
    # anything Qt- or GTK-based shipped as a tarball need the whole cluster,
    # and each missing one fails the same opaque way.
    glib gtk3 cairo pango atk gdk-pixbuf at-spi2-atk at-spi2-core
    nss nspr dbus fontconfig freetype
    libGL libdrm libxkbcommon mesa vulkan-loader wayland
    # libgbm.so.1 lives in its own package now; `mesa` only brings the
    # gbm/dri_gbm.so backend. Without it every Playwright Chromium (and
    # headless shell) dies at start with "libgbm.so.1: cannot open shared
    # object file".
    libgbm
    libx11 libxcomposite libxdamage libxext
    libxfixes libxrandr libxrender libxi libxtst
    libxscrnsaver libxcb libxcursor libxshmfence

    # WebKitGTK 4.1 and its HTTP stack: what a prebuilt Tauri app (an
    # AppImage payload, an Ubuntu-built release binary) asks for beyond GTK.
    # This only reaches binaries whose loader is the /lib64 shim; a Tauri app
    # built on THIS machine has a Nix-store loader and needs `tauri-run`
    # (let block above) instead.
    webkitgtk_4_1 libsoup_3

    # Audio and printing, for the same class of bundled desktop app.
    alsa-lib libpulseaudio cups

    # Sonames nixpkgs no longer ships under the name foreign binaries ask for.
    legacySonameShims
  ];

  # ── A standard set of development libraries ──
  #
  # The NixOS answer to what `apt install libssl-dev` and friends give Ubuntu
  # in /usr/include and /usr/lib. The list is not a guess: it is what the
  # Cargo.lock files under ~/dev actually link (openssl-sys, libz-sys,
  # libgit2-sys, libssh2-sys, zstd-sys, lzma-sys, libsqlite3-sys, bzip2-sys,
  # the webkit2gtk-sys stack for Tauri, clang-sys, libdbus-sys, alsa-sys and
  # the appindicator pair), plus the usual C set a Python or autotools build
  # reaches for.
  #
  # It reaches a build by two routes, and both are needed:
  #
  #  - PKG_CONFIG_PATH (sessionVariables, further down), which is how every
  #    -sys crate and most C build systems find a library at all.
  #  - The system gcc and clang wrappers (`withDevLibraries` below), for
  #    headers, -L, and -- the part that matters -- an rpath.
  #
  # The rpath is the non-obvious half. A binary linked here gets the store
  # glibc as its loader, so nix-ld never sees it, and it finds libraries only
  # through its RUNPATH. Nix's ld wrapper normally writes that for each -L in
  # the store, which is why `cc foo.c $(pkg-config --libs openssl)` has always
  # worked. But rustc (1.95 here) links with its bundled rust-lld, which never
  # goes through the ld wrapper -- `readelf -p .comment` on the output reads
  # "Linker: LLD 22.1.2". So cargo found openssl, linked it, and produced a
  # binary with no RUNPATH that dies on "libssl.so.3: cannot open shared
  # object file", with ldd agreeing. bosn's wheel backend runs ldd to bundle
  # OpenSSL and failed on exactly that. cc-ldflags reach whatever linker the
  # cc wrapper hands off to, rust-lld included. Verified: an openssl-sys +
  # libz-sys + libsqlite3-sys test crate runs with this and exits 127 without.
  #
  # Only the system compilers carry it. A `nix develop` / direnv shell puts
  # its own cc wrapper first on PATH and is untouched. Headers go in with
  # -idirafter, after glibc's and after any -I or -isystem a build passes, so
  # this set fills a gap and never shadows a project's own copy (checked: no
  # header here shares a path with glibc's or gcc's include-fixed).
  #
  # A binary built this way holds a RUNPATH into this environment's store path,
  # so once the list changes and the old generation is garbage-collected it
  # loses its libraries like any Nix-built binary would. Rebuild it.
  #
  # Deliberately NOT done: a global LD_LIBRARY_PATH. It outranks every Nix
  # program's own RUNPATH, so it would feed these exact library versions to
  # apps built from other nixpkgs revisions -- the hermes flake input, the user
  # nix profile -- and GTK is on this list. gcc_multi is not wrapped either;
  # these are 64-bit libraries with no business in a -m32 link.
  devLibraries = with pkgs; [
    # Crypto, compression and the network stack.
    openssl zlib zstd xz bzip2 lz4 brotli libssh2 curl
    # Version control, databases, parsers.
    libgit2 sqlite libpq libxml2 libxslt libyaml expat pcre2 icu
    # What Python, Ruby and autotools builds want from the C side.
    libffi readline ncurses gmp libuv libevent libunwind elfutils
    # Linux system interfaces.
    util-linux systemdLibs dbus libseccomp libcap alsa-lib libusb1 hidapi
    # Graphics and the Tauri / WebKitGTK stack. The appindicator pair is two
    # entries because ayatana-appindicator3's .pc requires ayatana-indicator3,
    # and pkg-config fails the whole query when a Requires is missing.
    fontconfig freetype harfbuzz libGL libdrm libxkbcommon wayland
    glib gtk3 cairo pango atk gdk-pixbuf webkitgtk_4_1 libsoup_3
    libayatana-appindicator libayatana-indicator
    # libclang for clang-sys / bindgen; LIBCLANG_PATH points into this.
    libclang
  ];

  devLibraryEnv = pkgs.buildEnv {
    name = "dev-libraries";
    # Headers and .pc files live in `dev`, the shared objects in `lib` or
    # `out` depending on the package; get* picks whichever exists. Listing
    # the packages bare would miss both -- openssl's default install outputs
    # are `bin` and `man`.
    paths = map lib.getDev devLibraries ++ map lib.getLib devLibraries;
    pathsToLink = [ "/include" "/lib" "/share/pkgconfig" ];
  };

  withDevLibraries = cc: cc.override (old: {
    extraBuildCommands = (old.extraBuildCommands or "") + ''
      echo "-idirafter ${devLibraryEnv}/include" >> $out/nix-support/cc-cflags
      echo "-L${devLibraryEnv}/lib -rpath ${devLibraryEnv}/lib" >> $out/nix-support/cc-ldflags
    '';
  });

  # Voxtype's playback-ducking helper, launched through uv instead of the
  # immutable store python3. `uv run --script` resolves its own uv-managed
  # CPython -- never pkgs.python3, which is PEP 668-managed and pinned to a
  # /nix/store path -- which is the same rule the user venv and
  # PIPX_DEFAULT_PYTHON below exist for. --no-project keeps it out of any
  # pyproject.toml that happens to sit in the caller's cwd. Costs ~30 ms warm,
  # against the ~200 ms of the bare-python path this replaces.
  voxtypeDucking = pkgs.writeShellScriptBin "voxtype-ducking" ''
    # Isolate UV_CACHE_DIR so this always-on daemon never pins ~/.cache/uv/.lock (#77).
    export UV_CACHE_DIR="''${UV_CACHE_DIR:-''${XDG_CACHE_HOME:-$HOME/.cache}/voxtype-ducking/uv-cache}"
    exec ${pkgs.uv}/bin/uv run --no-project --quiet \
      --python-preference only-managed --script ${./voxtype-ducking.py} "$@"
  '';

in
{
  # home-manager's NixOS module is added by flake.nix, alongside this file.
  imports =
    [ # Include the results of the hardware scan.
      ./hardware-configuration.nix
      ./calendar.nix
      ./tasks.nix
      ./cpu-heatmap.nix
      ./disk-bars.nix
      ./aux-screens-sticky.nix
      ./desktop-history.nix
      ./zoom-screen.nix
      ./ptrace.nix
      ./wave3-heal.nix
      ./kitty-worker.nix
      ./go-runner.nix
      ./shader-wallpaper.nix
      ./voxtype-popups.nix
      ./voxtype-fast.nix
      ./chromium-cdp.nix
      ./rustdesk.nix
      ./priority-guard.nix
      # Agent temp files on the spare NVMe, off the disk the terminals use.
      ./scratch.nix
      ./build-storage-gc.nix
      ./nautilus.nix
      ./lastpass.nix
      ./dorion.nix
      ./power-cap.nix
    ];

  # Use the systemd-boot EFI boot loader.
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = true;

  # Try a new generation once; if it cannot boot, fall back to the last entry
  # that DID boot -- automatically. Every generation built 2026-10-30..11-15
  # shared an initrd that could not mount / , and picking an older entry in
  # the menu did not help, because the newest few dozen were all the same
  # broken initrd and the last good one was far down the list. What was
  # missing is a record of which entry last reached multi-user.
  #
  # systemd-boot keeps three choices, highest first: LoaderEntryOneShot (used
  # once, deleted by the loader as it reads it), LoaderEntryDefault (an EFI
  # variable that overrides loader.conf), then loader.conf's `default`, which
  # NixOS points at the newest generation. So:
  #   - the boot-known-good service below sets LoaderEntryDefault to this
  #     boot's entry once it reaches multi-user -- but only when that entry
  #     is the newest (loader.conf's default), so booting an old generation
  #     by hand does not quietly pin the machine to it;
  #   - every bootloader install (switch / boot) arms LoaderEntryOneShot with
  #     the new newest entry, so the next boot -- planned or a power cut --
  #     tries it exactly once, and the boot after that is the known-good one;
  #   - a stage-1 emergency (root is locked in the initrd, so that shell is
  #     useless anyway) reboots after 30 s when the entry that failed is not
  #     already the known-good one. No loop: a failing known-good entry has
  #     nothing to fall back to and stays in emergency mode.
  # After a fallback the newest generation is NOT retried until the next
  # nixos-rebuild switch/boot (or `bootctl set-oneshot <entry>`): retrying
  # it from the fallback boot would be a reboot loop.
  #
  # Why not boot counting (`foo+3.conf` + systemd-bless-boot): this nixpkgs'
  # systemd-boot builder has no option for it, and renaming its entries
  # from extraInstallCommands breaks its own cleanup (the `+N` suffix makes
  # its generation regex miss, so entries leak and get duplicated). It would
  # also only have stepped down one generation per three failed boots
  # through two weeks of identical broken initrds. configurationLimit stays
  # unset (keep every generation in the menu): with a limit, enough broken
  # switches would push the known-good entry off the ESP, and
  # LoaderEntryDefault would then name an entry that no longer exists --
  # systemd-boot just ignores it, which is stock behaviour, but no fallback.
  #
  # scripts/verify-boot.sh is the other half: it boots a build in a VM
  # before the machine has to, so this should rarely fire.
  boot.loader.systemd-boot.extraInstallCommands =
    let esp = config.boot.loader.efi.efiSysMountPoint; in ''
      bootctl=${config.systemd.package}/bin/bootctl
      efivar() {
        local f=/sys/firmware/efi/efivars/$1-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f
        [ -r "$f" ] && ${pkgs.coreutils}/bin/tail -c +5 "$f" | ${pkgs.coreutils}/bin/tr -d '\000'
      }
      arm_boot_fallback() {
        newest=$(${pkgs.gnused}/bin/sed -n 's/^default //p' ${esp}/loader/loader.conf)
        saved=$(efivar LoaderEntryDefault || true)
        booted=$(efivar LoaderEntrySelected || true)
        # No usable fallback yet (first install, or its entry was garbage
        # collected): the entry this running system booted from has proven
        # itself by getting this far.
        if { [ -z "$saved" ] || [ ! -e "${esp}/loader/entries/$saved" ]; } \
           && [ -n "$booted" ] && [ -e "${esp}/loader/entries/$booted" ]; then
          $bootctl set-default "$booted" && saved=$booted
        fi
        if [ -n "$saved" ] && [ -n "$newest" ] && [ "$newest" != "$saved" ]; then
          echo "boot fallback: next boot tries $newest once, then $saved"
          $bootctl set-oneshot "$newest" || true
        elif [ -n "$(efivar LoaderEntryOneShot || true)" ]; then
          # e.g. after `switch --rollback`: do not leave a one-shot pointing at
          # the generation just rolled back from.
          $bootctl set-oneshot "" || true
        fi
      }
      # The install runs under `set -e`; called from `||`, the function runs
      # without it, so a failing EFI write never fails the install.
      arm_boot_fallback || echo "boot fallback: not armed" >&2
    '';

  systemd.services.boot-known-good = {
    description = "Make this boot's entry the systemd-boot fallback";
    wantedBy = [ "multi-user.target" ];
    after = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/sys/firmware/efi/efivars";
    serviceConfig.Type = "oneshot";
    path = [ config.systemd.package pkgs.coreutils pkgs.gnused ];
    script = ''
      efivar() {
        local f=/sys/firmware/efi/efivars/$1-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f
        [ -r "$f" ] && tail -c +5 "$f" | tr -d '\000'
      }
      booted=$(efivar LoaderEntrySelected || true)
      saved=$(efivar LoaderEntryDefault || true)
      newest=$(sed -n 's/^default //p' ${config.boot.loader.efi.efiSysMountPoint}/loader/loader.conf)
      [ -n "$booted" ] || exit 0
      if [ "$booted" = "$newest" ]; then
        [ "$saved" = "$booted" ] || bootctl set-default "$booted"
      else
        echo "<4>booted $booted, not the newest entry $newest: a fallback after" \
          "a failed boot, or picked by hand. $newest is retried only after the" \
          "next nixos-rebuild switch/boot or bootctl set-oneshot $newest."
      fi
    '';
  };

  boot.initrd.systemd.services.fallback-reboot =
    lib.mkIf (config.boot.initrd.systemd.emergencyAccess == false) {
      description = "Reboot into the last systemd-boot entry that booted";
      wantedBy = [ "emergency.target" ];
      unitConfig.DefaultDependencies = false;
      serviceConfig.StandardOutput = "journal+console";
      script = ''
        efivar() {
          f=/sys/firmware/efi/efivars/$1-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f
          [ -r "$f" ] && tail -c +5 "$f" | tr -d '\000'
        }
        sel=$(efivar LoaderEntrySelected || true)
        def=$(efivar LoaderEntryDefault || true)
        if [ -z "$sel" ] || [ -z "$def" ] || [ "$sel" = "$def" ]; then
          echo "fallback-reboot: no other known-good entry; staying in emergency mode"
          exit 0
        fi
        echo "fallback-reboot: $sel failed in stage 1; rebooting into $def in 30 s"
        sleep 30
        systemctl --no-block reboot
      '';
    };

  networking.hostName = "nixos"; # Define your hostname.
  # networking.wireless.enable = true;  # Enables wireless support via wpa_supplicant.

  # Configure network proxy if necessary
  # networking.proxy.default = "http://user:password@proxy:port/";
  # networking.proxy.noProxy = "127.0.0.1,localhost,internal.domain";

  # Enable networking
  networking.networkmanager.enable = true;

  # go/ links, Google-style: `go/hermes` in a browser's address bar shows the
  # hermes kanban board and the bar STAYS at go/hermes. The hostname `go`
  # resolves to loopback via /etc/hosts (browsers treat a bare word with a
  # slash after it as a URL, not a search, so no scheme is needed), and nginx
  # answers for that name on loopback only, so nothing on the LAN can see it
  # and the firewall needs no hole.
  #
  # Keeping the name took three attempts, and the shape below is the one
  # that works:
  #  - a redirect swaps the bar to 127.0.0.1:9119/kanban, which defeats the
  #    short name;
  #  - a plain proxy of /hermes -> /kanban serves the right HTML, but hermes
  #    is a single-page app whose router owns the pathname: it sees /hermes,
  #    knows no such route, and rewrites the bar to go/sessions itself.
  #    Verified with a screenshot, not guessed;
  #  - so /hermes is a tiny page of this host's own that frames /kanban
  #    full-window. The router runs inside the frame, the bar never moves.
  # The frame is same-origin because the catch-all `/` proxies to the hermes
  # origin -- which is needed anyway, since the app's assets and API paths
  # are root-absolute. That means one hostname carries one proxied app; a
  # second app would need its own name (`<name>.go`) rather than a second
  # entry here. hermes also rejects any Host header but its own, and that
  # header has to be set in each location because proxyWebsockets emits
  # location-level proxy_set_header lines and nginx then drops every
  # inherited one.
  #
  # HTTPS is a self-signed certificate for `go`, generated once at
  # activation into /var/lib/go-links by the oneshot below -- never in the
  # store and never in this repo (a private key is a credential). Trust in
  # Brave is per-user NSS state, which scripts/03-apply-home.sh imports and
  # which the cert step here cannot reach. http://go/... 301s to https, so
  # the Stream Deck's http URL keeps working.
  networking.extraHosts = "127.0.0.1 go";
  systemd.services.go-links-cert = {
    description = "self-signed TLS certificate for the go/ links host";
    wantedBy = [ "nginx.service" ];
    before = [ "nginx.service" ];
    path = [ pkgs.openssl ];
    serviceConfig = {
      Type = "oneshot";
      StateDirectory = "go-links";
      StateDirectoryMode = "0755";  # cert.pem is public; the key stays 640 root:nginx
      Group = "nginx";
    };
    # Idempotent on purpose: regenerating on every boot would invalidate the
    # browser trust that 03-apply-home.sh set up. Delete the directory to
    # rotate.
    script = ''
      d=/var/lib/go-links
      [ -s $d/key.pem ] && [ -s $d/cert.pem ] && exit 0
      openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
        -nodes -days 3650 -subj /CN=go -addext subjectAltName=DNS:go \
        -keyout $d/key.pem -out $d/cert.pem
      chgrp nginx $d/key.pem $d/cert.pem
      chmod 640 $d/key.pem; chmod 644 $d/cert.pem
    '';
  };
  services.nginx = {
    enable = true;
    # The system nixpkgs pin carries 1.30.4. Keep the stable security release
    # without moving unrelated system packages; remove once the pin catches up.
    # https://nginx.org/en/security_advisories.html
    package = pkgs.nginx.overrideAttrs (_: {
      version = "1.30.6";
      nginxVersion = "1.30.6";
      src = pkgs.fetchurl {
        url = "https://nginx.org/download/nginx-1.30.6.tar.gz";
        hash = "sha256-PPRvXtdQTUYBJYZre+qZ+zV/MdiH4uY7NVAzEOm4tsg=";
      };
    });
    recommendedProxySettings = true;
    recommendedTlsSettings = true;
    virtualHosts."go" = {
      listen = [
        { addr = "127.0.0.1"; port = 80; }
        { addr = "127.0.0.1"; port = 443; ssl = true; }
      ];
      forceSSL = true;
      sslCertificate = "/var/lib/go-links/cert.pem";
      sslCertificateKey = "/var/lib/go-links/key.pem";
      locations =
        let
          hermes = path: {
            proxyPass = "http://127.0.0.1:9119${path}";
            proxyWebsockets = true;
            extraConfig = "proxy_set_header Host 127.0.0.1:9119;";
          };
          frame = pkgs.writeTextDir "hermes" ''
            <!doctype html><title>go/hermes</title>
            <style>html,body,iframe{margin:0;height:100%;width:100%;border:0;background:#0f1a17}</style>
            <iframe src="/kanban"></iframe>
          '';
          calRedirect = {
            return = "302 https://calendar.google.com/calendar/u/0/r";
          };
          mailRedirect = {
            return = "302 https://mail.proton.me/u/2/inbox";
          };
        in {
          "= /hermes" = {
            root = frame;
            extraConfig = "default_type text/html;";
          };
          "= /cal" = calRedirect;
          "= /calendar" = calRedirect;
          "= /mail" = mailRedirect;
          "= /email" = mailRedirect;
          # go/<repo>[/path] -> GitHub. forge-ci's live (unarchived) repos as of
          # 2026-10-24; fbuild lives under FastLED. Subpaths carry over, so
          # go/soldr/pulls works.
          "= /forge-ci".return = "302 https://github.com/forge-ci";
          "~ ^/(ghd|ci\\.yml|setup-soldr|soldr|zccache|bosn|reld|act2|kernal-api)(/[^\\s]*)?$".return =
            "302 https://github.com/forge-ci/$1$2";
          "~ ^/(fbuild)(/[^\\s]*)?$".return = "302 https://github.com/FastLED/$1$2";
          "/" = hermes "";
        };
    };
  };

  # Set your time zone.
  time.timeZone = "America/Los_Angeles";

  # Select internationalisation properties.
  i18n.defaultLocale = "en_US.UTF-8";

  i18n.extraLocaleSettings = {
    LC_ADDRESS = "en_US.UTF-8";
    LC_IDENTIFICATION = "en_US.UTF-8";
    LC_MEASUREMENT = "en_US.UTF-8";
    LC_MONETARY = "en_US.UTF-8";
    LC_NAME = "en_US.UTF-8";
    LC_NUMERIC = "en_US.UTF-8";
    LC_PAPER = "en_US.UTF-8";
    LC_TELEPHONE = "en_US.UTF-8";
    LC_TIME = "en_US.UTF-8";
  };

  # Enable the X11 windowing system.
  # You can disable this if you're only using the Wayland session.
  services.xserver.enable = true;

  # Enable the KDE Plasma Desktop Environment.
  services.displayManager.sddm.enable = true;
  services.desktopManager.plasma6.enable = true;
  # Plasma's Wayland session starts kwin_wayland through this wrapper. Patch
  # the compositor here so its activation policy stays local to the session.
  security.wrappers.kwin_wayland.source = lib.mkForce "${lib.getBin kittyActivationKwin}/bin/kwin_wayland"; # mkforce-ok: use the patched compositor through the existing security wrapper

  # ── Default web browser ──
  # Chromium with its CDP port (system/chromium-cdp.nix), so an agent can
  # attach to the logged-in session. Brave stays installed, no longer default.
  # With several browsers installed, nothing used to claim the web
  # mimetypes, so the "default" browser was whatever desktop-file cache order
  # served that day and flipped between rebuilds (the same instability the
  # dock and Stream Deck comments note where they invoke Brave by name).
  # This is the distro-level default; ~/.config/mimeapps.list (captured in
  # home/kde/) carries the same entries at the user level.
  xdg.mime.defaultApplications = {
    "text/html" = "browser-here.desktop";
    "application/xhtml+xml" = "browser-here.desktop";
    "x-scheme-handler/http" = "browser-here.desktop";
    "x-scheme-handler/https" = "browser-here.desktop";
    "x-scheme-handler/about" = "chromium-cdp.desktop";
    "x-scheme-handler/unknown" = "chromium-cdp.desktop";

    # ── Default video player: VLC ──
    "video/mp4" = "vlc.desktop";
    "video/x-matroska" = "vlc.desktop";
    "video/webm" = "vlc.desktop";
    "video/quicktime" = "vlc.desktop";
    "video/x-msvideo" = "vlc.desktop";
    "video/mpeg" = "vlc.desktop";
    "video/x-ms-wmv" = "vlc.desktop";
    "video/x-ms-asf" = "vlc.desktop";
    "video/3gpp" = "vlc.desktop";
    "video/ogg" = "vlc.desktop";
    "video/mp2t" = "vlc.desktop";
  };

  # Configure keymap in X11
  services.xserver.xkb = {
    layout = "us";
    variant = "";
  };

  # ── Printing ──
  # Brother HL-L2395DW, mono laser, on the wired LAN. No Brother driver is
  # installed and none is wanted: the printer advertises image/urf and
  # image/pwg-raster, so CUPS drives it through IPP Everywhere and builds the
  # PPD itself from the device's own capabilities. That is strictly better
  # than brlaser or Brother's proprietary blob here -- it is what the printer
  # tells CUPS it can do, including the duplexer, and there is nothing to
  # break when nixpkgs moves.
  services.printing.enable = true;

  # The queue is addressed by mDNS name, not by 192.168.1.23. The name is
  # derived from the MAC (BRN + 3C2AF4D11C9A) and so never changes, whereas
  # the DHCP lease can -- and a queue pointing at a stale IP fails as "the
  # printer is broken", a long way from its actual cause.
  #
  # ensure-printers is its own oneshot unit rather than part of the activation
  # script, which was supposed to mean a printer that is switched off fails only
  # that unit. It does not: switch-to-configuration starts the unit and
  # propagates lpadmin's exit 1 as exit 4 from `nixos-rebuild switch`, so every
  # rebuild with the printer off reported failure and any real fault hid behind
  # it. The override after the list makes that exit code non-fatal and warns
  # instead. `systemctl start ensure-printers` once the printer is back.
  hardware.printers.ensureDefaultPrinter = "Brother_HL-L2395DW";
  hardware.printers.ensurePrinters = [
    {
      name = "Brother_HL-L2395DW";
      description = "Brother HL-L2395DW series";
      deviceUri = "ipp://BRN3C2AF4D11C9A.local/ipp/print";
      model = "everywhere";
      # Deliberately no ppdOptions. A cupsPrintQuality default was tried here
      # and removed: a driverless queue carries two parallel namespaces for
      # the same knob -- the PPD's cupsPrintQuality and the IPP
      # print-quality-default -- and setting the PPD one leaves `lpoptions`
      # and real jobs still reporting Normal, because clients read the IPP
      # attribute the device advertises. Setting both is possible but its
      # effect on output could not be confirmed, so the queue is left exactly
      # as `everywhere` and the printer negotiate it.
    }
  ];

  # lpadmin exits 1 when the device cannot be reached -- printer switched off,
  # or a network that does not route .local. Treat exactly that code as
  # success, because a printer being off must not fail a system rebuild, and
  # say so out loud instead. The warning comes from a real query: the script
  # asks CUPS whether each declared queue exists, so it fires on a missing
  # printer rather than on a guess about the exit code.
  systemd.services.ensure-printers.serviceConfig = {
    SuccessExitStatus = [ 1 ];
    ExecStartPost = "-${pkgs.bash}/bin/bash ${./ensure-printers-warn.sh} ${lib.escapeShellArgs (map (p: p.name) config.hardware.printers.ensurePrinters)}";
  };

  # cups-browsed auto-creates a queue for every printer it discovers over
  # DNS-SD. Switching avahi on therefore produced a second, implicitclass://
  # queue for this same printer, so both showed up in every print dialog with
  # nothing to tell them apart. The declared queue above is the one that
  # should exist; browsed has nothing left to contribute on a network with a
  # single, explicitly configured printer.
  services.printing.browsed.enable = false;

  # Avahi is what makes that .local name resolve, and separately what lets
  # CUPS find network printers at all -- without it `lpinfo -v` lists backend
  # schemes and no devices, which reads as "no printer on the network".
  # nssmdns4 wires .local into NSS so every program resolves it, not just
  # CUPS. openFirewall opens UDP 5353; mDNS is link-local by design and does
  # not cross the router.
  services.avahi = {
    enable = true;
    nssmdns4 = true;
    openFirewall = true;
  };

  # Enable sound with pipewire.
  services.pulseaudio.enable = false;
  security.rtkit.enable = true;
  # No canary. rtkit's watchdog decides the box is starving when its own
  # canary thread misses a tick, and then strips real-time priority from
  # EVERY thread it ever granted it to -- PipeWire's included -- and nothing
  # ever asks for it back. On 2026-10-09 18:00 a saturated build tripped it
  # ("The canary thread is apparently starving. Taking action. ... Demoted 10
  # threads", among them pipewire 2286), and PipeWire then ran as an ordinary
  # SCHED_OTHER process for fifteen days: audio dropped out whenever builds or
  # Hermes's CPU whisper runs filled the cores. That watchdog guards against a
  # runaway RT thread locking a machine; here it only ever fired on ordinary
  # load. Check with `ps -L -o cls,rtprio,comm -p $(pgrep -x pipewire)` --
  # its data-loop thread should say FF, not TS.
  security.rtkit.args = [ "--no-canary" ];

  # ...and PipeWire has to ASK rtkit, not the portal. module-rt prefers
  # xdg-desktop-portal's Realtime interface whenever the portal is on the
  # session bus, and this portal fails every non-sandboxed caller ("Could not
  # get pidns for pid N: Could not fstatat ns/pid: Not a directory"). The
  # request is fire-and-forget (module-rt.c: dbus_connection_send, no reply
  # read), so PipeWire logs "acquired realtime priority 20 ... using RTKit"
  # either way and its data-loop thread silently stays SCHED_OTHER. At boot
  # PipeWire usually wins the race against the portal and falls back to
  # rtkit, so this only bites on a restart -- which is exactly when it is
  # least expected. Verify with `ps -L -o cls,rtprio,comm -p $(pgrep -x
  # pipewire)`: data-loop.0 must say RR or FF, whatever the log claims.
  services.pipewire.extraConfig.pipewire."10-rt-no-portal" = {
    # A top-level section, NOT inside context.properties: there it is
    # accepted silently and ignored (module-rt.c "Config override").
    "module.rt.args"."rtportal.enabled" = false;
  };
  services.pipewire.extraConfig.pipewire-pulse."10-rt-no-portal" = {
    # A top-level section, NOT inside context.properties: there it is
    # accepted silently and ignored (module-rt.c "Config override").
    "module.rt.args"."rtportal.enabled" = false;
  };
  # Cover PipeWire clients too (ALSA libasound_module_pcm_pipewire, voxtype via
  # cpal, pw-record, browsers, etc.; #91). Without this, every client open/close
  # spawns module-rt and blocks snd_pcm_close() on 3x 25s synchronous D-Bus
  # property calls to org.freedesktop.portal.Realtime (up to 75s when the portal
  # is busy/wedged), and the portal rejects non-sandboxed callers anyway.
  services.pipewire.extraConfig.client."10-rt-no-portal" = {
    "module.rt.args"."rtportal.enabled" = false;
  };
  services.pipewire.extraConfig.jack."10-rt-no-portal" = {
    "module.rt.args"."rtportal.enabled" = false;
  };
  services.pipewire = {
    enable = true;
    alsa.enable = true;
    alsa.support32Bit = true;
    pulse.enable = true;
    # If you want to use JACK applications, uncomment this
    #jack.enable = true;

    # Use the WirePlumber session manager
    #wireplumber.enable = true;
  };

  environment.systemPackages = with pkgs; [
    mlGpu
    hermesPkg           # `hermes` CLI from talos-hq/hermes-slim (replaces the old nix profile entry)
    hermesIcon          # Hermes PNG icon only; `hermesDesktop` intentionally omitted (#84)
    hermesLauncher      # desktop icon's desktop/web entry; see let-block
    dockerVm
    openssl             # `openssl` CLI (bin output); the libraries are in devLibraries.
    unrar               # Extract RAR archives from the command line.
    photon              # pinned Photon Studio AppImage; see let-block above
    obsRust             # pinned OBS-Studio-Rust AppImage; see let-block above
    tmog                # tmog.org AppImage; see let-block above
    ghd                 # cached/batched gh backend for `gh.backend = "ghd"`; see let-block above
    python3
    # Newest Node the pinned nixpkgs carries (26.x), npm included. Global
    # installs go to ~/.npm-global via NPM_CONFIG_PREFIX below, because npm's
    # default prefix is this package's read-only /nix/store path.
    nodejs_latest
    # NOT python3Packages.pip: it is a separate derivation from python3, so
    # `python3 -m pip` reports "No module named pip" while the `pip` binary it
    # does install can only ever fail PEP 668. Real pip lives in ~/.venv.
    #
    # NOT uv either, however tempting. scripts/03-apply-home.sh installs it
    # into the user's nix profile on purpose, because the system channel's uv
    # lags and clud/soldr track PyPI. An entry here would put uv on PATH,
    # satisfy that script's guard, skip the profile install, and leave a
    # restored machine on the older channel uv -- which is precisely what the
    # guard exists to prevent. The venv unit below does not need it here
    # either: its `path = [ pkgs.uv ]` pulls the derivation in by store path,
    # which is also what lets the venv provision at the very first login,
    # before 03-apply-home.sh has ever run.

    # pipx 1.8.0's own test suite fails against packaging >= 24, which
    # normalises the requirement spelling `black@ url` to `black @ url` while
    # tests/test_package_specifier.py still asserts the old form. Seven
    # cosmetic assertions then fail the build, and because pipx is in
    # systemPackages that failure takes system-path -- and so the entire
    # rebuild -- down with it. Nothing about installing or running apps is
    # affected, so the file is skipped rather than the package dropped.
    # Remove this override once nixpkgs ships pipx >= 1.9.
    (pipx.overridePythonAttrs (old: {
      disabledTestPaths = (old.disabledTestPaths or [ ]) ++ [
        "tests/test_package_specifier.py"
      ];
    }))
    brave
    # Native Wayland became sluggish in this dual-NVIDIA session despite
    # rendering on the RTX 3060. Relaunching with xcb fixed scrolling and
    # typing. Wrap Telegram alone; this also covers its D-Bus launcher.
    # https://github.com/telegramdesktop/tdesktop/issues/28670
    (pkgs.symlinkJoin {
      name = "telegram-desktop-xwayland";
      paths = [ telegram-desktop ];
      nativeBuildInputs = [ pkgs.makeWrapper ];
      postBuild = ''
        wrapProgram "$out/bin/Telegram" --set QT_QPA_PLATFORM xcb
        # D-Bus activation uses an absolute path, bypassing PATH lookup.
        service="$out/share/dbus-1/services/org.telegram.desktop.service"
        substitute "$service" "$service.tmp" \
          --replace-fail "${telegram-desktop}/bin/Telegram" "$out/bin/Telegram"
        mv "$service.tmp" "$service"
      '';
    })
    signal-desktop
    # Discord via Dorion (Tauri/Rust + CEF) is declared in system/dorion.nix.
    slack               # unfree; allowUnfree below covers it
    # Zoom meetings; unfree. Screen share and camera go through PipeWire and
    # xdg-desktop-portal-kde, as OBS's do.
    #
    # Zoom is prioritised however it starts. The dock launches it as
    # app-Zoom@<id>.service, which the drop-in further down covers. A
    # zoommtg:// link clicked in a browser does not: Zoom ran inside
    # xdg-desktop-portal.service at default weight, and at NICE 19 -- the
    # browser that opened the link had been started by an agent, agents run
    # at 19, and every child inherits it. DefaultLimitNICE=0 means nothing in
    # the session can lower it again, so the call's render and video-decode
    # threads lost to every build (2026-11-02). A `--scope` keeps the
    # caller's nice and cgroup and so fixed neither; this asks the user
    # manager to start Zoom as a fresh app-Zoom@<pid>.service, which the
    # drop-in gives Nice -10 and CPUWeight 10000 whatever launched it.
    # desktop-priority-guard (system/priority-guard.nix) catches anything
    # that slips past.
    # Check: `cat /proc/$(pgrep -o -f /opt/zoom/zoom)/cgroup` names
    # app-Zoom@*.service, and `ps -o ni= -p <that pid>` says -10.
    (pkgs.symlinkJoin {
      name = "zoom-us-prioritised";
      paths = [ zoom-us ];
      nativeBuildInputs = [ pkgs.makeWrapper ];
      # The launcher script itself, with its rationale, is
      # zoom-guard/zoom-launch.sh; zoom-guard picks its settings profile.
      postBuild = ''
        rm "$out/bin/zoom"
        install -m755 ${pkgs.replaceVars ./zoom-guard/zoom-launch.sh {
          bash = "${pkgs.bash}/bin/bash";
          zoom = "${zoom-us}/bin/zoom";
          guard = "${zoomGuard}/bin/zoom-guard";
          crudini = "${pkgs.crudini}/bin/crudini";
          grep = "${pkgs.gnugrep}/bin/grep";
          pgrep = "${pkgs.procps}/bin/pgrep";
          timeout = "${pkgs.coreutils}/bin/timeout";
          systemd_run = "${pkgs.systemd}/bin/systemd-run";
          zenity = "${pkgs.zenity}/bin/zenity";
        }} "$out/bin/zoom"
      '';
    })
    zoomGuard           # `zoom-guard status | step-down | reset`
    zoomUnhide          # meeting window vanished but the call is still on
    dbeaver-bin         # SQL client; binary release, unfree
    vscode.fhs          # `code`; the FHS variant so extensions that ship
                        # their own binaries (language servers, debuggers) run
    # FHS sandbox for prebuilt binaries that outgrow nix-ld. Playwright's
    # downloaded Chromium runs through nix-ld directly (foreignBinaryLibraries
    # carries libgbm for it); this stays as the fallback for anything that
    # hard-codes /usr/lib paths.
    steam-run
    # Runs a locally built Tauri/WebKitGTK binary on X11 or Wayland; see the
    # let block above for why nix-ld cannot do this for such a binary.
    tauriRun
    gh
    glab                # GitLab CLI, the counterpart to gh
    kitty
    # Must outrank kitty's own kitty.desktop -- see the let block above.
    (lib.hiPrio kittySingleInstance)
    stepDesktop
    kittyOpenUrl
    browserHere
    kdotool             # KWin window queries from desktop scripts
    # GTK dialogs for scripts that must ask the user something -- above all
    # a secret -- on the desktop instead of through a terminal or an agent's
    # chat. `zenity --password` hands the value straight to the caller's
    # stdout, so it never lands in a transcript or shell history. No
    # launcher, so nothing to pin.
    zenity
    launchOrigin        # read-only kitty bridge; user service below owns placement
    kittyResurrect      # kitty_snapshot.py, loaded by home/kitty/tab_bar.py
    kittyResurrectCli
    imagemagick

    # Sublime Text. Needs the permittedInsecurePackages entry further down --
    # see the note there before removing either half.
    sublime4

    # ── CLI toolkit (modelled on Omarchy's base package set) ──
    ripgrep             # rg: fast recursive search
    gnugrep             # grep/egrep/fgrep; was only present transitively
    fd                  # find replacement; also fzf's file source
    bat                 # cat with syntax highlighting + line numbers
    eza                 # ls replacement, icons + git status
    jq                  # JSON on the command line
    wl-clipboard        # wl-copy / wl-paste, required on Wayland
    lazygit             # TUI git
    btop                # resource monitor
    dua                 # interactive disk usage explorer
    tealdeer            # tldr: practical examples instead of man pages
    gum                 # shell-script UI widgets
    neovim              # installed, but nano stays $EDITOR (see below)

    # ── Archives ──
    #
    # tar, gzip, bzip2 and xz are already on PATH today, but only transitively
    # (they ride in as inputs of something else), so `tar -xzf` / `-xjf` /
    # `-xJf` and `unzstd` would break the day a rebuild drops whatever pulled
    # them in. Declared here for the same reason gnugrep is above. unrar is
    # already declared at the top of this list.
    gnutar              # tar: untar, and .tar.gz / .tar.bz2 / .tar.xz
    gzip                # gunzip, zcat
    bzip2               # bunzip2, bzcat
    xz                  # unxz, xzcat
    zstd                # zstd / unzstd / zstdmt
    zip                 # create .zip archives
    unzip               # extract .zip archives
    p7zip               # 7z / 7za / 7zr: one extractor for 7z, zip, rar, tar...
    unar                # unar / lsar: The Unarchiver, incl. RAR5 & multi-part

    # ── Native toolchains ──
    #
    # Both compilers, on purpose: gcc is what a Linux build system assumes,
    # clang is what several projects here are actually built with (the FastLED
    # note by the nix-ld list above is one).
    #
    # gcc wins `cc`, `c++` and `cpp`. The two wrappers both ship those names,
    # and `system-path` is built with ignoreCollisions, so a collision is NOT
    # an error -- it silently keeps whichever package came first in this list,
    # which would make the identity of `cc` an accident of line order. The
    # lowPrio makes gcc the deterministic winner; `clang` and `clang++` are
    # unique names and are unaffected.
    #
    # Both carry the development library set (`devLibraryEnv` in the let
    # block): its headers, its libraries and an rpath to them, so openssl,
    # zlib, sqlite and the rest compile, link and RUN without a dev shell, and
    # pkg-config finds them through the PKG_CONFIG_PATH set further down. A
    # `shell.nix` / `nix develop` (direnv is enabled below) still wins inside
    # a project, with its own compiler and its own versions. The nix-ld list
    # above is a different thing: it serves prebuilt foreign binaries at run
    # time and never reaches the compiler.
    (withDevLibraries gcc)
    (lib.lowPrio (withDevLibraries clang))
    clang-tools         # clangd, clang-format, clang-tidy; not in `clang`
    binutils            # ld, as, ar, nm, objdump, readelf, strings
    gnumake
    cmake
    ninja
    pkg-config
    # protoc. prost-build -- in 57 Cargo.lock entries under ~/dev -- shells
    # out to it from its build script and fails the build without it.
    protobuf
    autoconf
    automake
    libtool
    gdb
    lldb

    # Profiling and the LLVM binutils. These were all "in the store but not
    # on PATH" -- present as build inputs of something else, so a `nix
    # why-depends` finds them and `command -v` does not, which is a
    # confusing pair of answers to get about the same tool.
    #
    # valgrind carries callgrind_annotate, cg_annotate and ms_print with it;
    # they are the readers for what valgrind's tools emit and are useless
    # separately, so the one entry covers all four names.
    valgrind

    # gcc_multi carries the 32-bit runtime and headers alongside the 64-bit
    # ones, which plain gcc on this channel does not: without it `-m32` fails at
    # link with "incompatible with elf64-x86-64" because there is no i686 glibc
    # or crt in the store at all.
    #
    # Wanted for profiling FastLED's fixed-point MP3 decoder. That decoder ships
    # to 32-bit targets, and x86-64 has been an actively misleading proxy for
    # them -- a change that cut the ESP32-C6 by 9.7% measured as a 3.2%
    # *regression* on the 64-bit host, because its whole benefit was avoiding
    # register spills that x86-64 has the registers to avoid anyway. A 32-bit
    # host build should reproduce that pressure and make the cheap, deterministic
    # host profile predictive again.
    gcc_multi
    # llvm-nm, llvm-size, llvm-objdump, llvm-symbolizer, llvm-profdata,
    # llvm-cov and the rest. Not redundant with binutils above: these read
    # LLVM bitcode and LLVM's own profile format, which GNU nm and size
    # cannot. Pinned to llvmPackages rather than a bare `llvm` so the version
    # tracks the clang above -- both are 21.1.8 today, and a profdata format
    # mismatch between clang and llvm-profdata is a silent wrong answer
    # rather than an error.
    llvmPackages.llvm
    # ld.lld, the LLVM linker, which was missing outright. Companion to mold
    # below rather than a replacement: mold is faster, lld is what a project
    # that hard-codes -fuse-ld=lld expects to find.
    lld
    # patchelf reads and rewrites DT_NEEDED and RPATH. On a machine where
    # foreign binaries find their libraries through nix-ld, it is the tool
    # that answers "what does this actually want?", and its absence sends
    # you to `ldd`, which lies here -- see the nix-ld note above.
    patchelf

    # mold, the fast linker. Nothing links with it until something asks:
    # `-fuse-ld=mold` on either compiler. Verified -- the resulting binary's
    # .comment section reads "mold 2.41.0 (compatible with GNU ld)" rather
    # than GNU ld's. gcc and clang find `ld.mold` on PATH, which is why this
    # entry is enough and no -B flag is needed; run either compiler with a
    # PATH that lacks /run/current-system/sw/bin and the flag fails with
    # "cannot find 'ld'" (gcc) or "invalid linker name" (clang), neither of
    # which reads like a PATH problem.
    #
    # `mold --run <build command>`, the other documented way in, does NOT work
    # here. pkgs.mold is a bintools *wrapper*, and the wrapper parses argv as
    # linker flags, so it rejects --run as an unknown option -- even though
    # the mold it wraps supports it and lists it in --help. (It is `--run` in
    # mold 2.x; the single-dash `-run` in older docs is gone.) Use
    # -fuse-ld=mold, or reach for the unwrapped binary knowing it bypasses the
    # wrapper's store-path handling.
    #
    # Deliberately NOT wired in as the system default linker. That would mean
    # overriding the cc-wrapper for the whole system, changing how every
    # derivation links and buying nothing -- nixpkgs builds arrive from the
    # binary cache already linked. The win is on code built by hand, which is
    # exactly where passing a flag is easy.
    mold

    # ── System administration ──
    inxi                # one-shot hardware/system report
    # BPF skeletons enable perf record --off-cpu.
    (perf.overrideAttrs (old: {
      nativeBuildInputs = old.nativeBuildInputs ++ [ llvmPackages.clang-unwrapped ];
      makeFlags = old.makeFlags ++ [
        "BUILD_BPF_SKEL=1"
        "CLANG=${llvmPackages.clang-unwrapped}/bin/clang"
        "EXTRA_BPF_FLAGS=-isystem${linuxHeaders}/include"
      ];
      postInstall = old.postInstall + ''
        "$out/bin/perf" version --build-options | grep -E "bpf_skeletons:.*\[ on  \]"
      '';
    }))
    socat               # socket plumbing
    whois
    inetutils           # telnet, ftp, hostname, ping variants
    kdePackages.ksshaskpass  # ssh-add passphrase prompt; sudo uses sudoAskpass
    kdePackages.kdeplasma-addons  # supplies the quicklaunch panel widget
    libreoffice         # open and edit ODT and other office documents
    voxtype             # push-to-talk voice-to-text (Meta+H)
    pciutils            # lspci; voxtype's GPU probe needs it to name the card

    # ── Stream Deck ──
    # An Elgato Stream Deck XL, 0fd9:006c, 32 keys.
    #
    # boatswain rather than streamdeck-ui, on three counts. It drives OBS
    # natively over obs-websocket, where streamdeck-ui has no OBS action at
    # all and would need a Command button shelling out to obs-cmd. It is
    # GTK4, so it is a native Wayland client and sidesteps the fractional
    # scaling that made the Qt app unusable on the previous Hyprland install
    # -- this machine runs 1.5x, 1.75x and 1x across three outputs, which is
    # exactly the case that breaks Qt. And the one advantage streamdeck-ui
    # had, a NixOS module that wires up udev, is worth nothing here.
    #
    # Nothing sets up device access, deliberately: systemd already does.
    # 70-av-production.hwdb maps usb:v0FD9p006C* to
    # ID_AV_PRODUCTION_CONTROLLER=1, and 70-uaccess.rules tags that property
    # on both the usb and hidraw subsystems, so the ACLs exist with no rule
    # of ours. Verified with getfacl on /dev/bus/usb/001/009 and
    # /dev/hidraw7: both already carried user:niteris:rw-. boatswain shipping
    # no udev rules of its own is therefore a non-issue rather than the cost
    # it first looked like. Upstream says the same from the other side --
    # Stream Decks work "starting from udev v250"; this is systemd 260.
    #
    # No uinput access either, and that is a choice. Key emulation would need
    # this user in the `uinput` group -- currently empty, and voxtype only
    # reaches uinput through ydotoold's socket -- which would let every
    # process this user runs inject keystrokes into any window. Launching
    # applications and driving OBS need none of it.
    boatswain
    boatswainAutostart
    nssTools            # certutil: trust the go/ links cert in Brave's NSS db
    chatgptLauncher     # "ChatGPT" entry for the Stream Deck to launch
    chatgptIcon         # its glyph; no icon theme ships one

    # ── Containers ──
    podman-desktop      # GUI for the Docker engine; see virtualisation.docker
    lazydocker          # TUI dashboard; what the "Docker" dock icon launches
    dockerIcon          # the whale glyph, no icon theme ships one
    dockerTui           # the "Docker" desktop entry itself
    desktopMove         # desktop-move left|right|FROM TO: reorder desktops live
    gridView            # top-panel "Desktops" button (Super+G reminder)
    pam_u2f             # pamu2fcfg, to register the YubiKey for sudo
    docker-compose      # the standalone name; `docker compose` needs nothing

    alsa-utils          # amixer/aplay/arecord
    alsa-scarlett-gui   # 48V, gain, air, pad, direct monitor for the 2i2

    # ── Video editing ──
    # kdenlive rather than DaVinci Resolve: the free Linux Resolve ships no
    # H.264/AAC/H.265 at all -- Blackmagic will not pay the patent licence for
    # a build it gives away -- so it only ingests and emits DNxHR/ProRes and
    # every ordinary mp4 needs transcoding on the way in AND out. kdenlive
    # renders through MLT, which calls ffmpeg, so mp4 is just another format.
    #
    # Most of what people install alongside it is already inside the nixpkgs
    # derivation: frei0r (wrapped as FREI0R_PATH), glaxnimate, OpenTimelineIO
    # and ffmpeg-full are build inputs, and the app is patched to call this
    # exact melt and glaxnimate rather than searching $PATH. The entries below
    # are the parts that genuinely are NOT covered by that.
    kdePackages.kdenlive
    glaxnimate           # kdenlive embeds it, but this is the standalone app
    ffmpeg-full          # ffmpeg/ffprobe on the CLI; nvenc/nvdec are built in
    mediainfo            # says what is actually in a file when a clip misbehaves
    v4l-utils            # v4l2-ctl: webcam formats/resolutions and controls
    ladspaPlugins        # swh-plugins; see LADSPA_PATH below
    handbrake            # batch transcoder; `ghb` is the GUI, HandBrakeCLI the
                         # binary the package calls its mainProgram
    # quick MP4 trims; smart cut can re-encode around exact cuts. The
    # desktop entry's bare `Exec=losslesscut` resolved to zcmds' shim in
    # ~/.venv/bin, which is earlier on PATH and only raises "not implemented
    # for linux" -- so clicking it did nothing. Pin Exec to the store binary.
    (losslesscut.overrideAttrs (old: {
      postFixup = (old.postFixup or "") + ''
        substituteInPlace $out/share/applications/losslesscut.desktop \
          --replace-fail "Exec=losslesscut" "Exec=$out/bin/losslesscut"
      '';
    }))
    vlc                  # general playback; ffmpeg-backed, plays almost anything
  ];

  # nano is already installed and enabled by default on NixOS; make it the
  # editor every tool reaches for. neovim is available as `nvim` when wanted.
  environment.variables = {
    EDITOR = "nano";
    VISUAL = "nano";

    # Python's ssl module compiles in an OpenSSL default cert path that does not
    # exist on NixOS, so a venv interpreter has an empty verify path and every
    # HTTPS fetch fails with CERTIFICATE_VERIFY_FAILED. NixOS exports
    # NIX_SSL_CERT_FILE, which nixpkgs' own wrappers read; a plain venv python
    # does not know that name. SSL_CERT_FILE is the one OpenSSL itself honours,
    # and REQUESTS_CA_BUNDLE covers requests/urllib3, which ignore both.
    #
    # Without these, FastLED's clang-tool-chain cannot fetch its manifest and
    # re-downloads the whole toolchain on every clean build. This was the last
    # thing keeping a hand-rolled compatibility shim on PATH.
    SSL_CERT_FILE = "/etc/ssl/certs/ca-certificates.crt";
    REQUESTS_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt";

    # MLT finds its LADSPA audio filters (pitch, reverb, declip, gate, the
    # rest of swh-plugins) through this. The nixpkgs mlt sets it, but only on
    # the `melt` wrapper -- so without this the effects appear when kdenlive
    # renders and are missing from its effect list while you edit. Setting it
    # here fixes the asymmetry, and hands the same plugins to any other LADSPA
    # host on the machine.
    LADSPA_PATH = "${pkgs.ladspaPlugins}/lib/ladspa";
  };

  # The global half of the development library set; `devLibraryEnv` in the let
  # block says why it exists and what else it takes. sessionVariables rather
  # than environment.variables so an editor started from Plasma -- where
  # rust-analyzer runs build scripts -- gets them too, not only a shell.
  environment.sessionVariables = {
    # Small CUDA jobs use the desktop GPU. Model launchers override this
    # before initializing CUDA; allocation size cannot select a GPU later.
    CUDA_VISIBLE_DEVICES = desktopGpuUuid;
    # Only the RTX 3060 belongs to the desktop. KWin otherwise opens both
    # GPUs, including the 22 GiB RTX 2080 Ti reserved for ML. The udev alias
    # below survives card-number changes and has no ':' path separators.
    # KWin reads this at startup; switching does not change a live session.
    KWIN_DRM_DEVICES = "/dev/dri/desktop-gpu";
    # Plasma 6.7 enumerates render nodes independently of display devices.
    # Restrict both lists or it still initializes the ML GPU's EGL context.
    KWIN_RENDER_NODES = "/dev/dri/desktop-gpu-render";
    # A dev shell's own pkg-config still wins over this: nixpkgs' pkg-config
    # wrapper puts the shell's paths first. Verified with openssl_3 in a
    # nix-shell reporting 3.0.21 while this pointed at 3.6.3.
    PKG_CONFIG_PATH = "${devLibraryEnv}/lib/pkgconfig:${devLibraryEnv}/share/pkgconfig";
    # clang-sys (bindgen's libclang loader) looks here first, then falls back
    # to `llvm-config`, which is not on PATH -- it lives in llvm's dev output.
    # Without this its build script fails before compiling anything; verified
    # with clang-sys 1.9.1.
    LIBCLANG_PATH = "${devLibraryEnv}/lib";
    # Keep interactive shells, editors, and GUI tools pointed at the canonical
    # Hermes state directory instead of falling back to ~/.hermes (#84).
    HERMES_HOME = "/home/niteris/dev/hermes";
    # Default concurrent clud instance cap across login/interactive shells,
    # editors, and GUI sessions.
    CLUD_MAX_INSTANCES = "128";
  };

  # Cover services too: PAM/login shell variables alone do not reach every
  # systemd service. A model service can override this with Environment=.
  systemd.settings.Manager.DefaultEnvironment = [ "CUDA_VISIBLE_DEVICES=${desktopGpuUuid}" ];
  environment.etc."environment.d/60-gpu-default.conf".text = ''
    CUDA_VISIBLE_DEVICES=${desktopGpuUuid}
  '';

  # fzf: the module installs pkgs.fzf and sources the bash integration,
  # giving ctrl+r fuzzy history, ctrl+t file picker and alt+c directory jump.
  programs.fzf = {
    keybindings = true;
    fuzzyCompletion = true;
  };

  # zoxide replaces cd with a frecency-ranked version; plain `cd <realdir>`
  # still behaves normally, `cd <fragment>` jumps to a known directory.
  programs.zoxide = {
    enable = true;
    enableBashIntegration = false;  # done below, ordering matters
    flags = [ "--cmd cd" ];
  };

  # zoxide tracks directories via PROMPT_COMMAND, and starship's init
  # replaces PROMPT_COMMAND wholesale. The module's own integration runs
  # before starship, so its hook gets clobbered and the database never
  # learns. promptPluginInit renders after promptInit, so init it here.
  programs.bash.promptPluginInit = lib.mkAfter ''
    eval "$(${config.programs.zoxide.package}/bin/zoxide init bash --cmd cd)"
  '';

  programs.starship.enable = true;   # prompt: git state, exit codes, versions

  # Starship's stock `directory` shows the path relative to the enclosing git
  # repo, truncated to three components -- so `~/dev/nixos/system` renders as
  # `nixos/system` and `~/src/nixos/system` renders identically. The prompt is
  # the one place the working directory is always on screen, so spell it out
  # in full, `~`-relative, and let it be the thing you can trust.
  programs.starship.settings.directory = {
    truncate_to_repo = false;
    truncation_length = 0;   # 0 = do not truncate
  };
  programs.direnv.enable = true;     # per-project envs via .envrc / shell.nix
  programs.tmux.enable = true;       # session persistence across SSH drops
  programs.bash.completion.enable = true;
  services.locate.enable = true;     # plocate by default; nightly db update

  # Shorthands, adapted from Omarchy's default/bash/aliases.
  environment.shellAliases = {
    # These select the server's GPU when launched from an interactive shell.
    # For scripts, GUI launchers or other runtimes, use ml-gpu explicitly.
    "llama-server" = "ml-gpu llama-server";
    "llama-cli" = "ml-gpu llama-cli";
    "llama-bench" = "ml-gpu llama-bench";
    "llama-perplexity" = "ml-gpu llama-perplexity";
    ollama = "ml-gpu ollama";
    vllm = "ml-gpu vllm";
    ".." = "cd ..";
    "..." = "cd ../..";
    "...." = "cd ../../..";

    ls = "eza -lh --group-directories-first --icons=auto";
    lsa = "eza -lah --group-directories-first --icons=auto";
    lt = "eza --tree --level=2 --long --icons --git";
    lta = "eza --tree --level=2 --long --icons --git -a";

    g = "git";
    gst = "git status";
    gcm = "git commit -m";
    gcam = "git commit -a -m";
    gcad = "git commit -a --amend";
    lg = "lazygit";

    t = "tmux attach || tmux new -s Work";

    # fuzzy file picker with previews; images render inline via kitty icat
    ff = "fzf --preview 'case $(file --mime-type -b {}) in image/*) kitty icat --clear --transfer-mode=memory --stdin=no --place=\${FZF_PREVIEW_COLUMNS}x\${FZF_PREVIEW_LINES}@0x0 {} ;; *) bat --style=numbers --color=always {} ;; esac'";
    eff = "$EDITOR \"$(ff)\"";
  };

  # Stock nixpkgs voxtype omits the OSD, and any GPU backend with it.
  # voxtype's Cargo.toml declares `default = []` and the nixpkgs package
  # passes no features at all, so the stock build has neither an OSD
  # frontend for voxtype-osd to launch nor a Whisper GPU backend -- every
  # feature this machine wants has to be named here.
  #
  # NOTE: buildRustPackage converts `buildFeatures` into `cargoBuildFeatures`
  # when the function is applied, so overrideAttrs must set the latter.
  # Setting buildFeatures here is silently ignored and yields an identical
  # binary.
  nixpkgs.overlays = [
    # The whole KDE/Qt package set from nixpkgs-unstable, for Plasma 6.7's
    # per-screen virtual desktops (the PerOutputVirtualDesktops setting
    # below); 26.05 ships 6.6.6 and never will have it. Only kdePackages
    # moves -- the kernel, NVIDIA driver, CUDA and voxtype stay on the pin.
    # Both channels are on Qt 6.11, which is what makes swapping the scope
    # wholesale reasonable; check that still holds before bumping either
    # input. Issue #10 has the alternatives (KWin scripts that emulate this
    # by shuffling windows between desktops) and why they were passed over.
    #
    # Qt itself has to move with it. kdePackages carries its own qtbase, but
    # sddm and friends are built against pkgs.qt6, and the first build with
    # only kdePackages overlaid died in sddm-wrapped with "detected
    # mismatched Qt dependencies: qtbase-6.11.1 / qtbase-6.11.2". So the
    # qt6 scopes come from the same revision, and everything Qt-based here
    # agrees on one qtbase.
    (final: prev:
      let
        unstable = inputs.nixpkgs-unstable.legacyPackages.${prev.stdenv.hostPlatform.system};
      in {
        inherit (unstable) qt6 qt6Packages;
        # See the nixpkgs-kitty input in flake.nix.
        kitty = inputs.nixpkgs-kitty.legacyPackages.${prev.stdenv.hostPlatform.system}.kitty;
        # See the nixpkgs-signal input in flake.nix.
        signal-desktop = inputs.nixpkgs-signal.legacyPackages.${prev.stdenv.hostPlatform.system}.signal-desktop;
        kdePackages = unstable.kdePackages.overrideScope (_kfinal: kprev: {
          # Mixed fractional DPR previews resample even single-screen regions.
          # Keep the captured native pixels for plain region crops (KDE #490353).
          spectacle = kprev.spectacle.overrideAttrs (old: {
            patches = (old.patches or []) ++ [ ./patches/spectacle-native-region.patch ];
          });
        });
      })
    (final: prev: {
      # onnxSupport brings the Parakeet engine alongside Whisper in the one
      # binary, so the engine is a config.toml choice and switching back is
      # one line, not a rebuild. Its onnxruntime must be the CUDA build or
      # Parakeet silently runs on the CPU -- exactly where it starves under
      # a compile. That build is ~600 MB from cache.nixos-cuda.org (see
      # nix.settings); without the substituter it compiles for an hour.
      voxtype = (prev.voxtype.override {
        onnxSupport = true;
        onnxruntime = prev.onnxruntime.override { cudaSupport = true; };
      }).overrideAttrs (old: {
        # ModelManager.evict_idle_models() exempts the primary model from
        # cold_model_timeout_secs -- upstream's use case is freeing a
        # secondary model reached via a hotkey modifier, and the primary is
        # always kept. This machine has no secondary model, so with
        # on_demand_loading = false the primary would otherwise sit resident
        # in VRAM for the daemon's entire life with no way to age it out.
        # One-line patch: drop the is_primary exemption in that one filter.
        # talos-vox (our fork) in place of the nixpkgs release: it adds what
        # the search popup's dictation drives (`record start --no-osd`,
        # `record stop --wait --json`) and carries the start-cue and 500 ms
        # minimum-recording fixes that were host patches here.
        version = "1.1.1-talos";
        src = inputs.talos-vox;
        cargoDeps = prev.rustPlatform.importCargoLock {
          lockFile = "${inputs.talos-vox}/Cargo.lock";
          # Fixed hashes fetch just these commits; allowBuiltinFetchGit made
          # the root-run switch clone kernal-api's whole history per crate.
          outputHashes = {
            "kernal-api-0.1.36" = "sha256-zRHChFHGb+9jsF379KPxVADL/WL2h/aUUal8+IPnrcU=";
            "openvino-finder-0.11.0" = "sha256-nQWeHNdLlRk+owh3B6VpArAG2dr66HeBI2RHfDhyvvU=";
            "openvino-genai-0.11.0" = "sha256-nQWeHNdLlRk+owh3B6VpArAG2dr66HeBI2RHfDhyvvU=";
            "openvino-genai-sys-0.11.0" = "sha256-nQWeHNdLlRk+owh3B6VpArAG2dr66HeBI2RHfDhyvvU=";
            "openvino-sys-0.11.0" = "sha256-nQWeHNdLlRk+owh3B6VpArAG2dr66HeBI2RHfDhyvvU=";
            "whisper-rs-sys-0.15.0" = "sha256-FcP+w96LjR5ESUbxRq2+aclgpbsuIYHMGXpOyYNEJi8=";
          };
        };
        patches = [ ./patches/voxtype-primary-idle-evict.patch ];

        # gpu-cuda maps to whisper-rs/cuda, which builds ggml's CUDA backend.
        # Viable only since the card moved to the proprietary driver: nouveau
        # exposes no CUDA at all.
        cargoBuildFeatures =
          (old.cargoBuildFeatures or [ ]) ++ [ "osd-gtk4" "gpu-cuda" "parakeet-cuda" ];
        # Checks stay off the GPU feature: cargo test would need a working
        # CUDA device inside the build sandbox, which it does not have.
        cargoCheckFeatures = (old.cargoCheckFeatures or [ ]) ++ [ "osd-gtk4" ];

        # nvcc is a NATIVE input - it runs on the builder - and CUDA_PATH is
        # what lets whisper.cpp's cmake find_package(CUDAToolkit) succeed,
        # since whisper-rs drives cmake from its own build.rs and never sees
        # this derivation's cmakeFlags.
        nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [
          prev.cudaPackages.cuda_nvcc
          prev.addDriverRunpath
        ];
        CUDA_PATH = "${prev.cudaPackages.cudatoolkit}";

        # The version-check hook runs `voxtype --version` in the sandbox,
        # where there is no NVIDIA driver and so no real libcuda.so.1 -- the
        # binary cannot even start. Nothing is wrong with it; a CUDA build is
        # simply not runnable where no GPU driver exists, so the check has to
        # go rather than be satisfied.
        doInstallCheck = false;

        # -lcuda is the DRIVER library, and it is deliberately not in the
        # toolkit: it ships with the installed driver and must match it. The
        # toolkit provides a stub to link against, so point the linker at
        # that. postFixup below is the other half -- without it the stub
        # would also be the thing loaded at runtime, and every CUDA call
        # would fail against a library that implements nothing.
        NIX_LDFLAGS = "-L${prev.cudaPackages.cuda_cudart}/lib/stubs";
        # sm_75 is the 2080 Ti (TU102), which runs dictation; sm_86 the 3060
        # (GA106), kept so either card works. Naming them avoids compiling
        # the fat binary for every architecture ggml supports, which
        # dominates the build. An sm_86-only build aborted on the 2080 Ti
        # with "no kernel image is available" (a9b8b2f). onnxruntime, which
        # runs Parakeet, takes nixpkgs' default CUDA capabilities, which
        # already include 7.5.
        CMAKE_CUDA_ARCHITECTURES = "75;86";

        buildInputs = (old.buildInputs or [ ]) ++ (with prev; [
          gtk4
          gtk4-layer-shell
          cairo
          glib
          cudaPackages.cuda_cudart
          cudaPackages.libcublas
        ]);

        # Strip the stub directory back out of RPATH and add the driver's
        # own path instead. cc-wrapper turns every store -L into an RPATH
        # entry, so without this the stub libcuda.so.1 sits ahead of the
        # real one at /run/opengl-driver/lib and wins the lookup.
        postFixup = (old.postFixup or "") + ''
          for f in "$out"/bin/.voxtype-wrapped "$out"/bin/voxtype-osd \
                   "$out"/bin/voxtype-osd-gtk4; do
            [ -e "$f" ] || continue
            rp=$(patchelf --print-rpath "$f" \
                   | tr ':' '\n' | grep -v '/lib/stubs$' | paste -sd:)
            patchelf --set-rpath "$rp" "$f"
            addDriverRunpath "$f"
          done
        '';
      });
    })
  ];

  # ── Graphics ────────────────────────────────────────────────
  # The card is a GA106 (RTX 3060) and was running on nouveau, which is why
  # the desktop felt sluggish: nouveau has no reclocking for Ampere, so the
  # GPU sits at its lowest power state no matter the load. The proprietary
  # driver fixes that, and is also the only way to get CUDA for whisper.
  services.xserver.videoDrivers = [ "nvidia" ];
  hardware.graphics.enable = true;

  hardware.nvidia = {
    # Required for Wayland. KWin will not start on NVIDIA without KMS, and
    # this is also what lets the driver hand off the console at boot.
    modesetting.enable = true;

    # open = true is not optional here. NVIDIA dropped the closed kernel
    # module for Turing and newer, and 595 ships only the open one for this
    # card; the "open" in the name is the KERNEL MODULE, not the userspace
    # driver, which stays proprietary either way.
    open = true;

    nvidiaSettings = true;
    # 595.99.02, the current production driver on nixpkgs-unstable, built
    # against the pinned kernel. The pin's 595.71.05 stalled the desktop
    # for ~40 s at unlock on 2026-09-11 after two days locked: 145
    # "NVRM: ... Out of memory [NV_ERR_NO_MEMORY] ... poolAllocate" asserts
    # in one second as three DPMS-off monitors came back and every client
    # remapped its buffers at once, kwin_wayland logging "The main thread
    # was hanging temporarily!" throughout. The 595.71 open module has a
    # cluster of such allocation-burst defects on Wayland (NVIDIA
    # open-gpu-kernel-modules #1132, #1134, #1165). This is the same branch
    # with fixes, so CUDA userspace (voxtype) stays compatible; 610.x was
    # passed over because of its own suspend regressions (#1309). Hashes
    # copied from nixpkgs-unstable's nvidia-x11/default.nix `production`.
    package = config.boot.kernelPackages.nvidiaPackages.mkDriver {
      version = "595.99.02";
      sha256_64bit = "sha256-6HR3lYv3YwcFSTJL1a1slI66btIQ5EAFs+/4SUD24ew=";
      sha256_aarch64 = "sha256-CCqHZTN2KNOZ4yZp2rDcuRJp9pHfRw47k4m4dWnS/2w=";
      openSha256 = "sha256-T36x/jx8yQ8l3LFp1rZIrTfcSwbGy8YSAvXOUSptpb4=";
      settingsSha256 = "sha256-GYCcnxfKPrTCrsmd25sMyzfC5cqJQJx0c31haooyTYM=";
      persistencedSha256 = "sha256-VyKtF/HdHPQrHHK6opSO69M72LmnGZtauuchj9uuje8=";
    };

    # Desktop, not a laptop: no hybrid graphics to suspend, and the runtime
    # power management is a known source of wake-up hangs on desktops.
    powerManagement.enable = false;

    # Grow BAR1 past its 256 MiB default. BAR1 is the aperture through which
    # the CPU reaches VRAM; every Wayland surface needing a CPU-visible
    # mapping consumes VA space in it. At 256 MiB a burst -- Chromium
    # spawning a renderer asks for ~25 mappings at once -- fragments the
    # free list and the allocator fails *with 200 MiB nominally free*:
    #
    #   NVRM: dmaAllocMapping_GM107: can't alloc VA space for mapping.
    #   NVRM: NV_ERR_NO_MEMORY ... reusemappingdbMap(&pBar1VaInfo->reuseDb, ...)
    #   [drm:__nv_drm_gem_nvkms_map] *ERROR* Failed to map NvKmsKapiMemory
    #
    # nvidia-drm then returns -ENOMEM, Chromium's media code CHECKs, and the
    # CHECK compiles to ud2 -- which is why a Brave tab dies with SIGILL and
    # not a segfault. NVIDIA has reproduced this (bug 5762513); it is
    # Wayland-only and unfixed across 580 through 610, so there is no driver
    # version to upgrade to. See issue #1.
    #
    # This param makes the driver call pci_resize_resource() itself, so it
    # does NOT need Re-Size BAR support in firmware -- only somewhere to put
    # a bigger window. That is why it was pointless until Above 4G Decoding
    # was enabled in BIOS: every BAR sat below 4 GiB in a 288 MiB hole with
    # zero slack. With Above 4G on, the GPU's BARs moved to 0x7fe0000000 and
    # there is room to grow.
    #
    # Bonus: the fragmentation is self-inflicted at exactly 256 MiB.
    # kern_bus.c:505 only relaxes 64 KB mapping granularity when
    # `bar1SizeMB > 256`, and 256 is not > 256 -- so every tiny cursor and UI
    # surface burns a full 64 KB slot. Any size above 256 MiB clears that too.
    moduleParams.nvidia.NVreg_EnableResizableBar = 1;
  };

  # Hand read access to keyd's virtual keyboard alone, in place of
  # membership of the `input` group -- which grants every process the user
  # runs read access to every /dev/input/event*, the real keyboard
  # included.
  #
  # This is the whole reason the hotkey lives on a device keyd owns: keyd
  # grabs only the Compx mouse, so the sole events on this node are the two
  # mouse buttons it re-emits. Reading it reveals no typing whatsoever.
  #
  # A dedicated group rather than TAG+="uaccess". uaccess works through
  # logind, which only puts ACLs on devices attached to a seat, and keyd's
  # node is virtual (/devices/virtual/input/...) with no seat -- the tag
  # applies and no ACL ever appears. Verified: TAGS did contain uaccess
  # while getfacl showed nothing.
  users.groups.voxtype-input = { };
  # Creates /dev/dri/desktop-gpu and -render, which KWIN_DRM_DEVICES points
  # at; see desktopGpuAlias for why this is a resolver rather than a udev
  # SYMLINK rule. Ordered before the display manager, and also pulled in by
  # the udev rule below when a DRM card appears (a driver that binds late).
  systemd.services.desktop-gpu-alias = {
    description = "Alias the desktop GPU's DRM nodes for KWIN_DRM_DEVICES";
    wantedBy = [ "multi-user.target" ];
    before = [ "display-manager.service" ];
    after = [ "systemd-modules-load.service" ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${desktopGpuAlias}/bin/desktop-gpu-alias";
    };
  };
  services.udev.extraRules = ''
    # Stable, colon-free path for KWIN_DRM_DEVICES. The service does the
    # resolution; this only makes sure it runs again if a card appears after
    # boot. No KERNELS== pin and no SYMLINK here: the 3060 moved from
    # 0000:06:00.0 to 0000:07:00.0 when the 2080 Ti was pulled, and a slot
    # pin is what left the desktop with no GPU nodes at all.
    SUBSYSTEM=="drm", ACTION=="add", KERNEL=="card[0-9]*", TAG+="systemd", ENV{SYSTEMD_WANTS}+="desktop-gpu-alias.service"

    SUBSYSTEM=="input", KERNEL=="event*", ATTRS{name}=="keyd virtual keyboard", GROUP="voxtype-input", MODE="0640"

    # udisks2's own rules (80-udisks2.rules) already exclude ram* and zram*
    # from Solid's view, but not loop*. Dev tooling that losetup+mkfs+mount
    # a scratch loop device directly -- zccache's daemon test suite does
    # this every run, briefly formatting /dev/loop0 as ext4 then vfat under
    # ~/.clud/tmp/zccache-loop-*/mount -- still fires udisks2's normal
    # device-added/filesystem-mounted signals, since those come from
    # udev/the kernel regardless of which tool did the mounting. Plasma's
    # "Disks and Devices" system tray applet (org.kde.plasma.devicenotifier)
    # auto-pops its popup on that signal, and because the loop device is
    # gone again within about a second, the popup shows nothing by the time
    # it renders -- the "keeps popping up but showing nothing" symptom.
    # UDISKS_IGNORE keeps every loop device out of Solid's view entirely, the
    # same mechanism udisks2's own rules use for ram/zram above.
    SUBSYSTEM=="block", KERNEL=="loop*", ENV{UDISKS_IGNORE}="1"
  '';

  # ── Key remapping ───────────────────────────────────────────
  # Push-to-talk is a spare mouse button. Its firmware emits KEY_LEFTSHIFT
  # (code 42) on the mouse's keyboard interface, which is unusable as a
  # hotkey directly -- shift is a modifier needed for ordinary typing. keyd
  # rewrites it to F14, but ONLY on the Compx mouse, which shows up under
  # two ids: 25a7:fa0a on its USB cable and 25a7:fa09, the 2.4G receiver,
  # when wireless. Matching only fa0a broke push-to-talk the moment the
  # cable came out (2026-10-10). Nothing types capitals through either, and
  # the real keyboard, the SONiX (0c45:8008), never sees this mapping.
  #
  # keyd rather than binding code 42 in voxtype directly, because voxtype's
  # listener only READS keys and never consumes them. Left as shift, every
  # dictation would also send shift to the focused window; as F14 it sends
  # something no application acts on. The same reasoning retired the
  # earlier Super+H mapping -- holding a letter key leaked ~200 h's into
  # whatever had focus.
  #
  # Deliberately NOT matching "*": a wildcard would also grab ydotoold's
  # virtual device, which is what voxtype types transcriptions through, so
  # keyd would be remapping voxtype's own output.
  #
  # And never the mouse's POINTER nodes. A bare vendor:product id matches
  # them, and keyd then grabs them and re-emits every click through "keyd
  # virtual pointer" -- a remapper with nothing to remap in the path of every
  # button, and the cause of middle-click paste dying (zackees/nixos#87).
  # `k:` alone does NOT keep them out, though it reads as if it would: in
  # keyd 2.6 it means ID_KEYBOARD|ID_KEY, and a node with any button at all
  # (BTN_LEFT..BTN_EXTRA) has CAP_KEY. The first fix relied on it and keyd
  # went on grabbing both pointers. So they are excluded by their full id,
  # listed FIRST because keyd takes the first id that prefix-matches. The
  # third field is keyd's hash of key count, abs/rel masks and device name --
  # not the USB port -- so it survives replugging; read it from the
  # `DEVICE: match` lines in `journalctl -u keyd`, and check the grab with
  # `evtest /dev/input/eventN` ("grabbed by another process"). The pointer
  # nodes have no KEY_LEFTSHIFT, so the push-to-talk remap loses nothing.
  # (Asserted with the stage-1 assertions further down.)
  services.keyd = {
    enable = true;
    keyboards.compx-mouse = {
      ids = [
        "-25a7:fa0a:361e417d" # "Compx 2.4G Dual Mode Mouse" pointer
        "-25a7:fa09:161a6f2c" # "Compx 2.4G Wireless Receiver" pointer
        "k:25a7:fa0a"
        "k:25a7:fa09"
      ];
      settings.main = {
        # Spare button by the thumb; firmware sends KEY_LEFTSHIFT.
        leftshift = "f14";
      };
    };
  };

  # ── Dictation ────────────────────────────────────────────────
  # voxtype transcribes speech and types it at the cursor. It defaults to
  # wtype, which needs the zwp_virtual_keyboard_manager_v1 Wayland protocol
  # that KWin does not implement (verified: wtype exits with "Compositor
  # does not support the virtual keyboard protocol"). ydotool goes through
  # /dev/uinput instead, so it is compositor-independent and works on KDE.
  programs.ydotool.enable = true;
  # Keep Shift+Insert keystroke injection ahead of saturated builds in
  # system.slice (nix-daemon, Docker) and user.slice.
  systemd.services.ydotoold.serviceConfig = {
    Nice = -10;
    CPUWeight = 10000;
  };

  # Run the voxtype daemon for the graphical session; Meta+H (a KDE global
  # shortcut) calls `voxtype record toggle`, which signals this daemon.
  systemd.user.services.voxtype = {
    description = "voxtype dictation daemon";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" "ydotoold.service" ];

    # environment.variables only reaches login shells, not systemd user
    # services, so the daemon needs ydotool on PATH and the socket path
    # given explicitly - otherwise typing silently degrades to clipboard.
    # voxtype itself must be on PATH too: the daemon launches the on-screen
    # display by spawning bare `voxtype-osd`, so a PATH without its own
    # package yields "Failed to spawn `voxtype-osd`: No such file or
    # directory" and dictation runs blind.
    # Voxtype runs the synchronous pre-capture hook through bare `sh`.
    path = [ pkgs.voxtype pkgs.ydotool pkgs.wl-clipboard pkgs.bash ];
    environment.YDOTOOL_SOCKET = config.environment.variables.YDOTOOL_SOCKET;
    # On the 2080 Ti, not the 3060: the 3060 drives every display, and the
    # model voxtype keeps resident (3.3 GB) left it 84% full on 2026-11-21,
    # enough to make KWin and kitty stutter. The 22 GiB card has the room.
    # The build includes sm_75 for this (CMAKE_CUDA_ARCHITECTURES above).
    # A UUID, not an index: CUDA's ordering differs from nvidia-smi's, and
    # the UUID survives enumeration changes.
    environment.CUDA_VISIBLE_DEVICES = modelGpuUuid;

    # voxtype refuses to start when another instance holds the lock in
    # /run/user/1000/voxtype, and exits 1 every time. Without a start limit
    # that is an unbounded 2-second respawn loop rather than a visible
    # failure - it ran to 64 restarts before anyone noticed. These are
    # [Unit] keys, not [Service] ones, so they cannot go in serviceConfig.
    startLimitIntervalSec = 60;
    startLimitBurst = 5;
    # Once restarts are exhausted: heal a wedged CUDA, or say why not.
    onFailure = [ "voxtype-heal.service" ];

    serviceConfig = {
      ExecStart = "${pkgs.voxtype}/bin/voxtype daemon";
      Restart = "on-failure";
      RestartSec = 2;

      # A 10s dictation latency was traced to CPU starvation, not the GPU:
      # load average hit 33-41 on this 16-thread box from concurrent
      # cargo/rustc builds (soldr, zccache), and voxtype's model load + VAD
      # are CPU-bound work that has to wait its turn like anything else.
      # `Nice` can't fix this -- `systemctl --user show -p LimitNICE` reads
      # 0, so this session has no permission to raise scheduling priority --
      # but cgroup CPUWeight needs no such privilege and applies directly:
      # `cat /proc/<pid>/cgroup` on a live rustc process showed it running
      # as a sibling kitty-*.scope under the same
      # user@1000.service/app.slice parent as this unit, so weighted
      # fair-share between siblings is exactly what's contended. 10000 is
      # the systemd max (default is 100); voxtype's CPU use is brief and
      # bursty, so this does not meaningfully starve the build in return.
      CPUWeight = 10000;

      # CPUWeight only arbitrates between cgroup siblings, and inside the
      # cgroup the daemon's threads still queue behind every runnable task
      # on a saturated core. That is what loses a button release: the evdev
      # reader thread doesn't get scheduled before the kernel's per-client
      # buffer overflows (SYN_DROPPED), and the key-up is simply gone. A
      # negative nice gets the thread onto a CPU ahead of the build. It
      # needs LimitNICE raised on user@.service (below), and only takes
      # effect after the user manager restarts, i.e. at next login.
      Nice = -10;
      # Opt back in: the user manager defaults its children to 0 (below).
      LimitNICE = "-10";
      # Belt and braces: `Nice=` has been found not applied (every thread at
      # 0 with the unit saying -10), and nothing reports it. Renice every
      # thread after start, under the unit's own LimitNICE, and fail the
      # start if it does not take -- a visible failure beats a silent
      # dictation daemon that loses key-ups under load.
      ExecStartPost = "${pkgs.bash}/bin/bash -c 'for t in /proc/$MAINPID/task/*; do ${pkgs.util-linux}/bin/renice -n -10 -p \"$${t##*/}\" >/dev/null || exit 1; done'";
      IOSchedulingClass = "best-effort";
      IOSchedulingPriority = 0;
    };
  };

  # Playback ducking during dictation, declared here instead of being installed
  # into ~/.config/systemd/user by scripts/03-apply-home.sh. Two reasons: a unit
  # hand-written there shadows this one silently (same trap as the hermes
  # units, see AGENTS.md), and its interpreter was
  # /run/current-system/sw/bin/python3 -- the immutable store python. Both this
  # service and voxtype's pre_recording_command now go through `uv run`.
  systemd.user.services.voxtype-ducking = {
    description = "System-wide playback ducking during Voxtype dictation";
    wantedBy = [ "voxtype.service" ];
    bindsTo = [ "voxtype.service" ];
    partOf = [ "voxtype.service" "graphical-session.target" ];
    after = [ "voxtype.service" "pipewire.service" "wireplumber.service" ];
    serviceConfig = {
      Type = "simple";
      # uv resolves its own CPython, so this unit needs no python on PATH; the
      # script calls pw-dump/pw-cli/systemctl by absolute path itself.
      ExecStart = "${voxtypeDucking}/bin/voxtype-ducking";
      ExecStopPost = "${voxtypeDucking}/bin/voxtype-ducking --restore";
      Restart = "on-failure";
      RestartSec = 1;
      RuntimeDirectory = "voxtype-ducking";
      RuntimeDirectoryMode = "0700";
      RuntimeDirectoryPreserve = "yes";
      TimeoutStopSec = 15;
      # Keep the resident ducking watcher responsive under build load so
      # voxtype-duck-wait.sh hits the ~5 ms fast path instead of timing out
      # to the uv fallback.
      CPUWeight = 10000;
      Nice = -10;
      LimitNICE = "-10";
    };
  };

  # Lets this user's services ask for nice values down to -10. The user
  # manager inherits RLIMIT_NICE from this unit, and the default of 0 is
  # why `Nice` in a user unit used to be silently ineffective.
  systemd.services."user@".serviceConfig.LimitNICE = "-11";
  # Only explicitly opted-in services may use it. Every other user unit -- and so the whole
  # graphical session -- is held back at 0. Without this, Chromium sees the
  # raised RLIMIT_NICE and renices itself to -8 (Brave, and Hermes's headless
  # Playwright browsers alike); those bursts of 100-400% CPU then pre-empted
  # plasmashell and every app at nice 0, and the desktop froze for a moment
  # every few seconds (2026-10-25, the first boot after LimitNICE landed).
  # Check: `ps -eo ni,comm | awk '$1<0'` should list no browser.
  systemd.user.extraConfig = "DefaultLimitNICE=0";

  # ── Terminals stay responsive under load ──
  # kitty is ONE process for every terminal window, launched by the dock (and
  # by kitty-resurrect) as a transient app-kitty@<id>.service; this drop-in
  # on the template reaches those transient units too. Nice -5 puts its
  # render and input threads ahead of builds and Hermes's batch work, the
  # same opt-in as voxtype above.
  #
  # The catch is inheritance: every shell is kitty's child, and at -5 so is
  # every build started in it, which would bring the lag straight back.
  # home/bash/bashrc renices each kitty shell to 0 on startup (lowering
  # priority needs no privilege), so only kitty itself keeps the boost.
  # Check: `ps -L -o ni,comm -p $(pgrep -o -x .kitty-wrapped)` says -5, and
  # `ps -o ni= -p $$` in a new kitty shell says 0.
  systemd.user.services."app-kitty@" = {
    overrideStrategy = "asDropin";
    # NixOS gives every unit a minimal PATH (coreutils, systemd), LOCALE_ARCHIVE
    # and TZDIR. In a drop-in those would REPLACE what the dock passes kitty,
    # leaving every terminal without the user's PATH.
    environment = lib.mkForce { }; # mkforce-ok: a drop-in must not set PATH/LOCALE_ARCHIVE/TZDIR; it would replace the env the dock gives kitty
    serviceConfig = {
      Nice = -5;
      LimitNICE = "-5";
    };
  };

  # The weight has to be on the SLICE, not only on the service. systemd puts
  # every app-Zoom@<id>.service instance in its own app-app\x2dZoom.slice,
  # and weight only ranks siblings: the service's 10000 competed with
  # nothing, while the slice sat at the default 100 beside ~25 agent
  # kitty-*.scope's at 100 each. That is how Zoom, nice -10 and "weight
  # 10000", spent more time waiting for a CPU than running (2026-11-19:
  # render thread 37% run / 40% wait). Check with
  #   cat '/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/app-app\x2dZoom.slice/cpu.weight'
  # (expect 10000) and `cpu.pressure` beside it.
  systemd.user.slices."app-app\\x2dZoom" = {
    description = "Zoom (ahead of builds and agents)";
    sliceConfig = {
      CPUWeight = 10000;
      IOWeight = 10000;
    };
  };

  # Zoom audio/video takes priority over terminals and background builds.
  # Match KDE's transient app-Zoom@<id>.service without restarting meetings.
  systemd.user.services."app-Zoom@" = {
    overrideStrategy = "asDropin";
    environment = lib.mkForce { }; # mkforce-ok: drop-in; NixOS's default PATH would replace the env KDE launches Zoom with
    serviceConfig = {
      Nice = -10;
      LimitNICE = "-10";
      # Nice only ranks threads inside one cgroup; builds run in sibling
      # cgroups, where CPUWeight is what decides. 10000 is the systemd max.
      CPUWeight = 10000;
      IOWeight = 10000;
      # Enable GPU rendering for Zoom’s embedded Chromium UI.
      # Set only this preference before launch; keep account data out of Nix.
      # This accelerates the web UI, not meeting video encoding/decoding.
      ExecStartPre = pkgs.writeShellScript "zoom-enable-cef-gpu" ''
        config_dir="''${XDG_CONFIG_HOME:-$HOME/.config}"
        ${pkgs.coreutils}/bin/mkdir -p "$config_dir"
        ${pkgs.crudini}/bin/crudini --set "$config_dir/zoomus.conf" General enableCefGpu true
      '';
    };
  };

  # ── voxtype heals a wedged CUDA, and says so when it cannot ──
  # A KWin GPU fault (Xid 13 -> 31, "uvm encountered global fatal error")
  # leaves every new CUDA context failing with `CUDA failure 999: unknown
  # error`. voxtype then dies at model load, burns its five restarts in ten
  # seconds and sits in start-limit-hit -- with nothing on screen, so
  # dictation just quietly stops working (2026-10-24). The cure is the
  # nvidia_uvm reload described in CLAUDE.md; this does it automatically.
  #
  # Root-only half: reload the module, but only when nothing holds it.
  # The refcount check makes it safe to start at any time -- it can never
  # yank the module out from under a live CUDA process.
  systemd.services.nvidia-uvm-reload = {
    description = "Reload nvidia_uvm to clear a wedged CUDA state";
    path = [ pkgs.kmod pkgs.gawk ];
    serviceConfig.Type = "oneshot";
    script = ''
      refs="$(lsmod | awk '$1 == "nvidia_uvm" { print $3 }')"
      if [ -n "$refs" ] && [ "$refs" != 0 ]; then
        echo "nvidia_uvm is in use ($refs); not reloading" >&2
        exit 1
      fi
      modprobe -r nvidia_uvm || true
      modprobe nvidia_uvm
    '';
  };
  # ...which this user may start without a password dialog, and only it.
  security.polkit.extraConfig = ''
    polkit.addRule(function (action, subject) {
      if (action.id == "org.freedesktop.systemd1.manage-units" &&
          action.lookup("unit") == "nvidia-uvm-reload.service" &&
          action.lookup("verb") == "start" && subject.user == "niteris")
        return polkit.Result.YES;
    });
  '';

  # User half: runs when voxtype ends up failed. A CUDA wedge gets the
  # reload and one fresh start; anything else -- or a heal that did not
  # take -- becomes a notification carrying voxtype's own last error line.
  # The stamp keeps it to one heal per 10 minutes so a fault the reload
  # cannot clear produces a message, not a loop.
  systemd.user.services.voxtype-heal = {
    description = "Recover or report a failed voxtype";
    path = [ pkgs.systemd pkgs.libnotify pkgs.gnugrep pkgs.coreutils pkgs.findutils ];
    serviceConfig.Type = "oneshot";
    script = ''
      # Started by hand, or racing a restart that already worked: nothing to do.
      systemctl --user is-active --quiet voxtype.service && exit 0
      # Only the run that just failed -- an older run's CUDA error would
      # otherwise trigger a heal for a failure that is not this one.
      run="$(systemctl --user show -p InvocationID --value voxtype.service)"
      log="$(journalctl --user -u voxtype _SYSTEMD_INVOCATION_ID="$run" --no-pager -o cat)"
      err="$(printf '%s\n' "$log" | grep -m1 -E '^Error:' | cut -c1-300)"
      stamp="$XDG_RUNTIME_DIR/voxtype-heal.stamp"
      if printf '%s' "$log" | grep -q 'CUDA failure 999' &&
         ! find "$stamp" -mmin -10 2>/dev/null | grep -q .; then
        touch "$stamp"
        if systemctl start nvidia-uvm-reload.service; then
          systemctl --user reset-failed voxtype.service
          systemctl --user start voxtype.service
          notify-send -a voxtype -i audio-input-microphone \
            "voxtype recovered" "CUDA was wedged by a GPU fault; nvidia_uvm reloaded and dictation restarted."
          exit 0
        fi
        err="CUDA is wedged and nvidia_uvm could not be reloaded (something holds it). $err"
      fi
      notify-send -a voxtype -u critical -i dialog-error \
        "voxtype failed — dictation is off" \
        "''${err:-see journalctl --user -u voxtype}"
    '';
  };

  # ── Auxiliary USB disks must not take the machine down ───────
  # A dying ADATA HD710 PRO (2026-10-28/30) answered every SCSI command with
  # "Hardware Error ASC=0x44" or not at all, at 180 s per timeout. Plugged in
  # at power-on, its sd probe ran inside the initrd, and every init_module
  # waits for all pending async probes (async_synchronize_full), so PID 1
  # sat in D state for nine minutes until the drive was pulled. Root is on
  # NVMe; nothing in stage 1 needs USB storage, so keep it out of the
  # initrd. The probe then happens in stage 2 under udevd, where it can
  # only stall that one device, not boot. hardware-configuration.nix is
  # generated, hence the override here instead of an edit there.
  #
  # So veto exactly usb_storage and uas, and nothing else. In the pinned
  # nixpkgs (nixos/modules/system/boot/kernel.nix) this option is an
  # attrset of bools that also accepts a list: each list entry becomes
  # `name = true`, all definitions merge per name, and the module list is
  # the names left true. `mkForce false` therefore outranks the generated
  # `usb_storage = true` (and any other module's) for that one name only,
  # and every other contribution -- hardware-configuration.nix, NixOS's
  # default drivers, ext.nix's "ext4" for the root filesystem, systemd
  # initrd's "autofs" -- still merges in untouched. This is the form
  # kernel.nix's own documentation recommends for dropping a module. uas
  # is vetoed too because it depends on usb-storage, so anything that added
  # it would drag usb-storage.ko back in through the dependency closure.
  #
  # The earlier version (5397ce8) did this with `lib.mkForce [ ... ]` on the
  # whole list. That does not remove one entry, it discards every other
  # definition, so NixOS's automatic "ext4" went with it: the initrd found
  # the NVMe disk, fsck passed, and /sysroot failed to mount with no
  # journal written. Naming ext4 by hand fixed that once, but any driver a
  # future NixOS adds here would have vanished the same silent way. Do not
  # go back to forcing the list.
  #
  # Not chosen: editing hardware-configuration.nix (02-install.sh
  # --regen-hardware rewrites it, losing the edit with no warning), and
  # boot.blacklistedKernelModules (it reaches stage 2 as well and would
  # disable USB disks entirely; and a modprobe blacklist leaves the .ko in
  # the initrd, where an explicit modprobe still loads it).
  boot.initrd.availableKernelModules = {
    usb_storage = lib.mkForce false;
    uas = lib.mkForce false;
  };
  # The veto removes the names; this makes initrd-guard fail the build if
  # either .ko still lands in the initrd, e.g. pulled back in through
  # modules.dep by some other module that depends on usb-storage.
  local.initrdGuard.forbiddenModules = [ "usb_storage" "uas" ];

  # Dropping ext4 cost days (2026-10-30 to 11-16): the build and `switch`
  # both succeed, because the running kernel already has ext4 loaded, and
  # only the NEXT boot fails -- with no journal, since the journal lives on
  # the disk that will not mount. Rolling back did not help either, because
  # every generation built in those two weeks shared the broken initrd. So
  # keep the omission a build error even now that the list is no longer
  # forced: every filesystem stage 1 mounts must have its driver in the
  # initrd's module list (or be built into the kernel).
  assertions =
    let
      initrdMods = config.boot.initrd.availableKernelModules
        ++ config.boot.initrd.kernelModules;
      stage1Paths = [ "/" "/nix" "/nix/store" "/var" "/var/log" "/var/lib" "/etc" "/usr" ];
      stage1Fs = lib.filter
        (fs: fs.neededForBoot || lib.elem fs.mountPoint stage1Paths)
        (lib.attrValues config.fileSystems);
      builtin = t: lib.elem t [ "tmpfs" "ramfs" "proc" "sysfs" "devtmpfs" "none" "auto" ];
    in
    map (fs: {
      assertion = builtin fs.fsType || lib.elem fs.fsType initrdMods;
      message = ''
        ${fs.mountPoint} is ${fs.fsType}, which stage 1 has to mount, but
        "${fs.fsType}" is not in boot.initrd.availableKernelModules. NixOS
        normally adds it itself, so look for something that overrides the
        whole list (a `lib.mkForce [ ... ]`, which discards every other
        definition) or vetoes this name with `mkForce false`. Without it the
        machine drops to an emergency shell at the next boot and writes no
        journal.
      '';
    }) stage1Fs
    # The keyd match above (zackees/nixos#87).
    ++ [{
      assertion = let ids = config.services.keyd.keyboards.compx-mouse.ids; in
        lib.take 2 ids == [ "-25a7:fa0a:361e417d" "-25a7:fa09:161a6f2c" ]
        && builtins.all (id: lib.hasPrefix "k:" id || lib.hasPrefix "-" id) ids;
      message = "keyd compx-mouse ids must start by excluding the mouse's two pointer nodes, then match only k: ids, so keyd never grabs a pointer (zackees/nixos#87)";
    }];

  # Failing loudly instead: a user service that reads this boot's kernel
  # log from the start (so a drive that broke before login is reported at
  # login) and then follows it, posting one critical notification per disk
  # per 10 minutes. Matches by kernel name, since a dead disk may already
  # be gone from /sys by the time we look up its model.
  systemd.user.services.disk-error-notify = {
    description = "Notify about failing disks from the kernel log";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    path = [ pkgs.systemd pkgs.libnotify pkgs.gnugrep pkgs.coreutils ];
    serviceConfig.Restart = "on-failure";
    script = ''
      declare -A last
      journalctl -k -b -f -o cat --no-pager |
        grep --line-buffered -E '\[sd[a-z]+\] .*(Hardware Error|timing out command|Medium Error|Read Capacity.*failed)|I/O error, dev sd[a-z]+' |
        while IFS= read -r line; do
          disk="$(printf '%s' "$line" | grep -oE 'sd[a-z]+' | head -1)"
          now="$(date +%s)"
          (( now - ''${last[$disk]:-0} < 600 )) && continue
          last[$disk]=$now
          model="$(cat /sys/block/"$disk"/device/model 2>/dev/null | tr -s ' ')"
          notify-send -a "Disk health" -u critical -i drive-harddisk \
            "Disk $disk ''${model:+($model) }is failing" \
            "$(printf '%s' "$line" | cut -c1-200)
      Unplug it if it is an external drive; see journalctl -k -b."
        done
    '';
  };

  # ── Screen capture and streaming ─────────────────────────────
  # OBS. Screen capture on this machine goes through xdg-desktop-portal-kde
  # (already present with Plasma), not X11 capture, so the "Screen Capture
  # (PipeWire)" source is the one that works on Wayland -- the older
  # "Screen Capture (XSHM)" source sees nothing.
  programs.obs-studio.enable = true;
  # OBS probes NVENC in the separate obs-nvenc-test executable. The main
  # process finds the driver through its RUNPATH, but the probe does not.
  programs.obs-studio.package = pkgs.symlinkJoin {
    name = "obs-studio-with-nvenc-probe";
    paths = [ pkgs.obs-studio ];
    nativeBuildInputs = [ pkgs.makeWrapper ];
    postBuild = ''
      wrapProgram $out/bin/obs --prefix LD_LIBRARY_PATH : /run/opengl-driver/lib
    '';
  };

  # Per-application audio capture. Without it OBS can only take a whole
  # PipeWire device, so a stream picks up every notification and browser tab
  # along with the Wave:3 and the Scarlett. This adds "Application Audio
  # Capture (PipeWire)" sources that bind to one program at a time.
  programs.obs-studio.plugins = [ pkgs.obs-studio-plugins.obs-pipewire-audio-capture ];

  # The virtual camera carries video and nothing else. v4l2loopback has no
  # audio side at all, and OBS's virtual camera on Windows and macOS has none
  # either -- it is a video device by definition, which is why mixing audio
  # into it could not be made to work there. What does work is a virtual
  # *microphone* standing next to the virtual camera: the far end picks
  # "OBS Cam" for video and "OBS Mic" for audio, and gets the full OBS mix.
  #
  # One loopback module builds both halves. Its capture side is a sink,
  # "OBS Mix", which is what OBS is pointed at as its monitoring device; its
  # playback side is a source, "OBS Mic", which every application sees as an
  # ordinary microphone. Whatever OBS monitors comes out of it.
  #
  # Keys are quoted because PipeWire wants literal dotted names: written bare,
  # Nix would read `node.name` as nesting and emit {"node":{"name":...}},
  # which the config parser does not understand.
  # ── Zoom never inherits a mute from the last meeting ──
  # WirePlumber remembers each application's volume and mute and re-applies
  # them the next time that application opens a stream. For Zoom that turned
  # one stray click into a standing fault: `Output/Audio:application.name:
  # ZOOM\sVoiceEngine` sat in ~/.local/state/wireplumber/stream-properties
  # with `"mute":true`, so every meeting played the other participants into a
  # muted stream. Zoom's own controls showed full volume (`speaker_volume=255`
  # in zoomus.conf) because the mute lives below Zoom, in PipeWire, and only
  # the OUTPUT was muted -- the microphone entry was not, so the far end heard
  # us while we heard nothing. It cost a hosted meeting on 2026-09-15.
  #
  # The click is easy to make and invisible afterwards: Plasma draws a speaker
  # badge on any task that is playing audio (`indicateAudioStreams`, on by
  # default and not overridden here), and clicking it mutes that application.
  #
  # `stream.rules` is the section `scripts/node/state-stream.lua` reads
  # (`Conf.get_section_as_json ("stream.rules")`), and `state.restore-props`
  # is the per-stream opt-out it honours -- the same property WirePlumber's
  # own alsa.lua sets on split device nodes. Deliberately narrow: only the
  # props (volume/mute) are dropped, NOT `state.restore-target`, so Zoom still
  # remembers which speaker to use. Muting Zoom during a call keeps working;
  # it just cannot survive into the next meeting.
  services.pipewire.wireplumber.extraConfig."51-zoom-no-restore-props" = {
    "stream.rules" = [{
      matches = [{ "application.name" = "ZOOM VoiceEngine"; }];
      actions.update-props."state.restore-props" = false;
    }];
  };

  # Audio applications must not change shared device levels. WebRTC's Linux
  # automatic gain control writes the microphone source volume directly, and
  # other clients can write sink volume too. This covers PulseAudio apps,
  # including Zoom, Brave, Slack and Signal. Plasma's volume UI and
  # explicit command-line mixers stay able to make manual changes. In-app
  # stream volume and mute remain separate from these device-level controls.
  services.pipewire.extraConfig.pipewire-pulse."51-user-owned-device-volumes" = {
    "pulse.rules" = [{
      matches = [
        { "application.process.binary" = "!~^([.]kded6-wrapped|[.]plasmashell-wrapped|pactl|pamixer|pulsemixer|pavucontrol|pavucontrol-qt)$"; }
        { "application.process.binary" = null; }
      ];
      actions.quirks = [ "block-source-volume" "block-sink-volume" ];
    }];
  };

  services.pipewire.extraConfig.pipewire."99-obs-virtual-mic" = {
    "context.modules" = [{
      name = "libpipewire-module-loopback";
      args = {
        "node.description" = "OBS Mic";
        "capture.props" = {
          "node.name" = "obs_mix";
          "node.description" = "OBS Mix";
          "media.class" = "Audio/Sink";
          "audio.position" = [ "FL" "FR" ];
        };
        "playback.props" = {
          "node.name" = "obs_mic";
          "node.description" = "OBS Mic";
          "media.class" = "Audio/Source";
          "audio.position" = [ "FL" "FR" ];
          # Never let this outrank a real microphone as the default input.
          # voxtype records from whatever the default source is, so a virtual
          # mic winning that election would have dictation transcribing OBS's
          # own output instead of the Wave:3.
          "priority.session" = 100;
        };
      };
    }];
  };

  # The virtual camera, wired up by hand rather than with
  # programs.obs-studio.enableVirtualCamera. That option hard-codes
  # `video_nr=1` into boot.extraModprobeConfig, and the Cam Link 4K already
  # owns /dev/video0 and /dev/video1 -- so v4l2loopback would be fighting it
  # for a device number, with the winner decided by whether the module loads
  # before USB enumeration finishes. Changing just that number would take
  # mkForce on boot.extraModprobeConfig, which is a shared `lines` option
  # that also carries the nvidia lines, NVreg_EnableResizableBar among them.
  #
  # So: the same three settings the option would have made, with video_nr=9,
  # clear of anything a capture device will claim.
  #
  # A new out-of-tree module does not load on the switch that adds it:
  # modprobe resolves against /run/booted-system, which is still the old
  # closure, so systemd-modules-load logs "Failed to find module
  # 'v4l2loopback'" and carries on. A reboot fixes it; without one,
  #   sudo modprobe -d /run/current-system/kernel-modules v4l2loopback
  # loads it out of the new closure. That was done here, so /dev/video9
  # exists now and will come back on its own at every boot.
  boot.extraModulePackages = [ config.boot.kernelPackages.v4l2loopback ];
  boot.kernelModules = [ "v4l2loopback" ];
  boot.extraModprobeConfig = ''
    options v4l2loopback devices=1 video_nr=9 card_label="OBS Cam" exclusive_caps=1
  '';

  # ── Containers ─────────────────────────────────────────────
  # Docker Desktop itself cannot be installed here, and this is the stand-in.
  # Desktop ships only as a .deb/.rpm that unpacks into /opt with its own
  # systemd user units and runs the engine inside a QEMU VM -- none of which
  # survives a NixOS closure, and there is no `docker-desktop` attribute in
  # nixpkgs to fall back on. On Linux that VM is pure overhead anyway: the
  # kernel already has the cgroups and namespaces containers are made of, so
  # the native engine is both the only option and the faster one.
  #
  # What Desktop bundles is the daemon, the CLI, compose, buildx and a
  # dashboard. The first four are this single option: nixpkgs bakes the
  # compose and buildx cli-plugin store paths into the `docker` binary itself,
  # so `docker compose` and `docker buildx` work with nothing else declared
  # (both paths are greppable inside pkgs.docker's bin/docker). The dashboard
  # is podman-desktop, in systemPackages above -- despite the name it drives a
  # plain Docker socket, so it is the containers/images/volumes UI without the
  # VM.
  # Low-priority home for every container (zackees/bosn#645). Bosn joins it
  # with --cgroup-parent=bosn.slice when this weight is below the default
  # 100; at CPUWeight 10 its builds sit beside user.slice and yield to the
  # desktop under contention, yet still use idle CPUs fully. Containers
  # started any other way used to land in system.slice at weight 100,
  # competing with the whole desktop as an equal (two of them during the
  # 2026-11-02 Zoom stutter), so the daemon now defaults to it as well.
  systemd.slices.bosn = {
    description = "Containers (low priority)";
    sliceConfig = {
      # idle, not merely low: cgroup cpu.idle makes the whole slice
      # SCHED_IDLE against its siblings, so a container build yields to a
      # click at once instead of after its slice on every CPU.
      CPUWeight = "idle";
      IOWeight = 10;
    };
  };

  virtualisation.docker = {
    enable = true;

    # Off at boot, up on first use. Socket activation is now unconditional in
    # the NixOS module (the old virtualisation.docker.socketActivation option
    # was removed for that reason), so /var/run/docker.sock exists from boot
    # and any `docker` command starts dockerd transparently. That matches how
    # Desktop behaves and keeps an idle daemon off a workstation that can go
    # days without touching a container.
    #
    # The one thing it gives up: a container created with `--restart=always`
    # does not come back after a reboot until something pokes the socket. Set
    # this to true if a long-lived container -- a local registry, a database
    # -- ever needs to survive on its own.
    enableOnBoot = false;
    daemon.settings.cgroup-parent = "bosn.slice";
  };
  # dockerd and containerd themselves ran at ~250% CPU at nice 0 while
  # streaming build output; they serve batch work, so they rank as it.
  systemd.services.docker.serviceConfig.CPUWeight = 20;

  # GPU passthrough for containers, via CDI rather than the old runtime shim.
  # This generates a Container Device Interface spec describing the 3060 and
  # every driver library a container needs, drops it in /var/run/cdi, and
  # flips `features.cdi` on in the daemon (automatic for docker >= 25; we are
  # on 29). A udev rule regenerates the spec whenever the nvidia device
  # changes, so a driver upgrade does not leave a stale one behind.
  #
  # NOT `virtualisation.docker.enableNvidia`. That option is deprecated, and
  # what it actually does is register a wrapper runtime so `--runtime=nvidia`
  # works -- the pre-CDI mechanism. CDI is the replacement and needs no
  # runtime wrapper at all.
  #
  # The invocation this gives you, and the ONLY one that works here:
  #
  #   docker run --rm --device=nvidia.com/gpu=all <image> nvidia-smi
  #
  # and in compose, a plain `devices:` entry -- NOT a deploy.resources block:
  #
  #   services:
  #     train:
  #       devices: [ "nvidia.com/gpu=all" ]
  #
  # `--gpus all` does NOT work, and cannot be made to. Moby 29 dropped the
  # legacy nvidia device-driver shim outright -- the string
  # "nvidia-container-runtime-hook" does not appear anywhere in its dockerd
  # binary -- so there is nothing left for `--gpus` to dispatch nvidia to. It
  # now resolves purely through CDI, and on this machine it fails with the
  # thoroughly unhelpful `Error response from daemon: AMD CDI spec not found`,
  # which is about the last vendor it tried and nothing to do with the actual
  # problem. Compose's older
  # `deploy.resources.reservations.devices[].driver = "nvidia"` form goes
  # through the same removed path and fails with `could not select device
  # driver "nvidia" with capabilities: [[gpu]]`. Both are worth recognising,
  # because every tutorial online still uses them.
  #
  # `docker info` is the way to confirm the wiring: it lists the discovered
  # devices as `cdi: nvidia.com/gpu=0` and `cdi: nvidia.com/gpu=all`.
  #
  # One caveat inherent to the approach: the host's driver libraries are
  # bind-mounted into the container from their store paths, so the CUDA
  # userspace in an image has to be compatible with THIS host's driver
  # version. It is the host driver that matters, never the image's.
  hardware.nvidia-container-toolkit.enable = true;

  programs.git = {
    enable = true;
    # Installs git-lfs and writes the filter.lfs.* config into /etc/gitconfig,
    # so no per-user `git lfs install` is needed.
    lfs.enable = true;
    config = {
      user.name = "Zach Vorhies";
      user.email = "zachvorhies@protonmail.com";
    };
  };

  # ── Privilege escalation ─────────────────────────────────────
  # One successful authentication unlocks sudo for every session, including
  # ones with no controlling TTY. How long is chosen in the dialog:
  # One Time / 15 Min / 4 Hours / All Day (24 hours). sudo cannot take that
  # answer, so sudoers grants the 24-hour ceiling and sudo-askpass
  # (pkgs/sudo-askpass) schedules `sudo -k` on a transient user timer --
  # even for All Day, so repeated commands cannot slide its expiry forward.
  # One Time uses a five-second grace period, not a strict command count.
  # `systemctl --user list-timers sudo-ticket-expire` shows it pending.
  # A sudo that never goes through the dialog (ssh, a bare console) gets
  # the ceiling.
  # Drop it early at any time with `sudo -k`. timestamp_timeout is in
  # minutes; remove timestamp_type=global to scope the ticket per-terminal
  # instead of machine-wide.
  #
  security.sudo.extraConfig = ''
    Defaults timestamp_type=global
    Defaults timestamp_timeout=1440
  '';

  # A touch on the YubiKey stands in for the password, for sudo only. The
  # module is enabled per service rather than with security.pam.u2f.enable,
  # because the global switch turns it on for every PAM service (login,
  # sddm, kscreenlocker, ...) and only sudo was asked for. `sufficient`
  # means the password still works with the key unplugged. pam_u2f reads
  # the registered key from ~/.config/Yubico/u2f_keys, which is written
  # once by hand -- `pamu2fcfg` needs a touch -- and lives outside this
  # repo on purpose: it is a per-machine credential handle, not config.
  # With no such file the module just fails through to the password.
  security.pam.services.sudo.u2f = {
    enable = true;
    control = "sufficient";
  };
  security.pam.u2f.settings.cue = true; # print "Please touch the device" so a silent wait is not mistaken for a hang

  # Graphical password dialog (our own; see sudoAskpass in the let block).
  # ksshaskpass stays installed for ssh-add. askpass is a sudo.conf setting, NOT a
  # sudoers Defaults entry - putting it in sudoers fails `visudo -c` with
  # "unknown defaults entry". sudo uses it automatically when there is no
  # terminal to prompt in, and on demand with `sudo -A`. NixOS does not
  # manage /etc/sudo.conf, and unset values keep their built-in defaults.
  # For GUI apps, polkit's pkexec already pops a dialog via the
  # polkit-kde-authentication-agent that Plasma runs.
  # Keep the exported path stable across rebuilds: long-lived GUI processes
  # retain their environment and otherwise keep invoking an old store binary.
  environment.etc."sudo-askpass".source = "${sudoAskpass}/bin/sudo-askpass";
  environment.etc."sudo.conf".text = "Path askpass /etc/sudo-askpass\n";

  environment.variables.SUDO_ASKPASS = "/etc/sudo-askpass";

  # Route interactive sudo through the graphical prompt too. Guarded on a
  # graphical session being present: on a bare console or over SSH there is
  # nowhere to draw a dialog, so sudo must fall back to prompting inline.
  # Aliases apply to interactive shells only, so scripts are unaffected.
  programs.bash.interactiveShellInit = ''
    # Also cover new shells in a terminal opened before the switch. Preserve
    # an explicit assignment inherited from ml-gpu or a caller's override.
    export CUDA_VISIBLE_DEVICES="''${CUDA_VISIBLE_DEVICES:-${desktopGpuUuid}}"
    if [ -n "''${WAYLAND_DISPLAY:-}''${DISPLAY:-}" ]; then
      # Refresh inherited pre-migration ksshaskpass settings even when the
      # parent desktop/terminal was started before the system switch.
      export SUDO_ASKPASS=/etc/sudo-askpass
      alias sudo='sudo -A'
    fi
  '';

  # nix-ld provides /lib64/ld-linux-x86-64.so.2 so non-Nix ELF binaries
  # (e.g. the `clud` entrypoint installed by uv) can find their loader.
  programs.nix-ld.enable = true;

  # The same problem one level up: a script or test fixture that hard-codes
  # `/bin/true`, `/bin/sleep`, `/bin/echo` or `#!/usr/bin/python3` fails on
  # stock NixOS, where /bin holds only `sh` and /usr/bin only `env`. envfs
  # mounts a FUSE filesystem over both directories that resolves any name
  # present on PATH, so those paths work without a hand-maintained list of
  # symlinks that goes stale.
  #
  # Found via soldr's test suite, where four tests fail on this machine and
  # nowhere else: two spawn `/bin/true`, one spawns `/bin/echo`, and a cargo-doc
  # fixture needs `/bin/sleep`, `dirname` and `mkdir` from a stripped PATH.
  # They pass on every CI runner, so the failures read as real defects until
  # someone notices the host is the variable.
  #
  # Only names that exist on PATH resolve; envfs invents nothing. It replaces
  # NixOS's own /bin/sh and /usr/bin/env with its own equivalents, which is why
  # this is one switch rather than an `environment.etc` pile.
  services.envfs.enable = true;

  # Proton Mail Bridge: exposes the Proton account as local IMAP/SMTP so an
  # IMAP client (himalaya) can reach it without the web UI. The module runs the
  # bridge headless (`--noninteractive`) as a user systemd service AND adds the
  # package to systemPackages. The account itself is logged in ONCE by hand via
  # `protonmail-bridge --cli`, which stores the session in the user's own
  # config (never this repo). Defaults: IMAP on 127.0.0.1:1143, SMTP on
  # 127.0.0.1:1025. The bridge-generated IMAP password is a credential and
  # lives in the bridge's own store plus ~/.config/himalaya, never here.
  services.protonmail-bridge.enable = true;

  # Start Bridge at LOGIN, not at boot. Its vault key lives in KWallet, which
  # only exists once someone signs in: on 2026-10-30 the unit started at boot
  # (pulled up by protonmail-render-tunnel's Wants=), logged `could not create
  # keychain: no keychain`, wrote an UNENCRYPTED insecure/vault.enc, and never
  # retried after KWallet appeared -- Bridge was unusable for eight hours until
  # a manual restart. Requisite makes the boot-time start fail harmlessly,
  # wantedBy makes the login-time start happen. Residual limit: with nobody
  # logged in there is no Bridge, which is the price of keeping the vault key
  # in KWallet rather than in an unprotected key store.
  #
  # Below normal priority: Bridge answers every IMAP SEARCH by decrypting the
  # matching mail on this machine's CPU. The production site's mail sync (via
  # protonmail-render-tunnel) held it at 3-4 cores for ~3 minutes of every
  # sync on 2026-11-21 -- 3.6 CPU-hours in 2.75 h since login -- competing
  # with the desktop as an equal. Mail can wait a few seconds; a click cannot.
  systemd.user.services.protonmail-bridge = {
    wantedBy = [ "graphical-session.target" ];
    unitConfig.Requisite = [ "graphical-session.target" ];
    serviceConfig = {
      Nice = 10;
      CPUWeight = 20;
    };
  };

  # Production (www.zachvorhies.com on Render) reads the mailbox through this
  # Bridge over a reverse SSH tunnel. It forwards a Unix SOCKET on the
  # instance, not a TCP port: Render port-scans a fresh deploy for 15 minutes
  # and sent an HTTP request into the Bridge's IMAP port every second of it
  # (5,800 parse errors on 2026-11-21), and a socket is invisible to a port
  # scan. The app (zachvorhies_com inbound.TUNNEL_SOCKET) uses the socket
  # whenever it exists. Render's sshd will not replace a socket file left by a
  # dropped session -- the bind fails and ExitOnForwardFailure would loop
  # forever -- so each start deletes it first. The SMTP forward is gone: the
  # app sends through smtp.protonmail.ch and never used it.
  # Was a hand-made ~/.config/systemd/user unit until 2026-11-21; that copy
  # is renamed .disabled, as it would shadow this one.
  systemd.user.services.protonmail-render-tunnel =
    let
      host = "srv-dasprqgjo6nc73csete0@ssh.oregon.render.com";
      socket = "/tmp/proton-bridge-imap.sock";
      ssh = lib.concatStringsSep " " [
        "${pkgs.openssh}/bin/ssh -T -i %h/.ssh/id_rsa"
        "-o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes"
        "-o UserKnownHostsFile=%h/.ssh/render_known_hosts"
      ];
    in
    {
      description = "Proton Mail Bridge tunnel to Render";
      after = [ "network-online.target" "protonmail-bridge.service" ];
      wants = [ "network-online.target" "protonmail-bridge.service" ];
      wantedBy = [ "default.target" ];
      serviceConfig = {
        ExecStartPre = "-${ssh} ${host} rm -f ${socket}";
        ExecStart = "${ssh} -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -R ${socket}:127.0.0.1:1143 ${host}";
        Restart = "always";
        RestartSec = 10;
      };
    };

  # Newsletter retention: drop approved Epoch Times mail once it is seven days
  # old, so the mailbox never fills Proton's quota and nobody sweeps by hand.
  # The script belongs to the website repo
  # (scripts/mail-filters/epoch_retention.py), is standard-library only, and
  # runs through uv -- it used to be invoked as ~/.local/bin/python3.13, a
  # uv-managed CPython path standing in for exactly this.
  #
  # This pair was hand-written in ~/.config/systemd/user, so declaring it here
  # only takes effect once those files are gone: a user unit shadows the NixOS
  # one silently (the trap in AGENTS.md "Hermes Agent").
  systemd.user.services.protonmail-epoch-retention = {
    description = "Keep seven days of approved Epoch Times newsletters";
    after = [ "protonmail-bridge.service" ];
    requires = [ "protonmail-bridge.service" ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.uv}/bin/uv run --no-project --quiet --python-preference only-managed --script /home/niteris/dev/zachvorhies_com/scripts/mail-filters/epoch_retention.py --apply";
      TimeoutStartSec = "45min";
      UMask = "0077";
    };
  };
  systemd.user.timers.protonmail-epoch-retention = {
    description = "Hourly Epoch Times newsletter retention";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* *:30:00";
      Persistent = true;
    };
  };

  # This is a development workstation where profiling ordinary processes is
  # expected. -1 removes perf_event's access restrictions, so unprivileged
  # local processes may use CPU counters rather than needing CAP_PERFMON.
  # It also permits kernel, raw, and system-wide events: those can expose
  # system-wide activity, so keep this setting specific to this trusted box.
  boot.kernel.sysctl."kernel.perf_event_paranoid" = -1;

  # ── Write-back in steady trickles, not seconds-long floods ──
  # The default dirty_ratio of 20% is ~25 GB on this 128 GB box. Builds
  # wrote ~1.5 TB in 16 h, letting 5-6 GB pile up and then flushing it in
  # bursts that held ext4's journal: everything that saved a file -- a
  # shell, an editor, an agent's transcript -- queued behind it
  # (rq_qos_wait, do_get_write_access, jbd2_journal_commit_transaction),
  # io PSI full 20-39% sustained, and terminals froze for seconds while
  # their foreground program waited (measured 2026-10-25). Absolute byte
  # limits keep at most ~1 GB unwritten, starting write-back at 256 MB.
  boot.kernel.sysctl."vm.dirty_bytes" = 1073741824;
  boot.kernel.sysctl."vm.dirty_background_bytes" = 268435456;

  # Age out /tmp after three days instead of ten.
  #
  # systemd ships `q /tmp 1777 root root 10d` in its own tmpfiles.d/tmp.conf.
  # Ten days is a sane default for a machine that fills its disk in months.
  # This one fills it in days: four days after the filesystem was created it
  # held 1.07 TiB, of which 291 GB was /tmp -- 241 GB of that a single
  # project's `reld-*` benchmark output, 219 directories, none older than
  # three days. systemd-tmpfiles-clean.timer was armed and healthy the whole
  # time and correctly deleted nothing, because nothing was ten days old yet.
  # A retention window longer than the time it takes to exhaust the disk is
  # not a policy, it is an off switch.
  #
  # 72h and not 24h, because the number is the weekend rather than a round
  # figure: someone who stops Friday evening and returns Monday morning has
  # been away about 63 hours, and at 24h everything they left in /tmp is gone
  # before they sit back down. Three days clears that with margin. The same
  # value is now the floor for every temp sweep clud runs (zackees/clud#1149),
  # so a file does not survive one reclaimer only to be caught by the next.
  #
  # `q` matches upstream's line type so this is a drop-in replacement rather
  # than a second rule for the same path. The override works on filename
  # order: tmpfiles applies the entry from the lexicographically first config
  # when two name the same path, and NixOS writes `systemd.tmpfiles.rules`
  # into 00-nixos.conf, which sorts ahead of tmp.conf.
  #
  # The cost, stated plainly: a file in /tmp untouched for 72h is deleted even
  # if a live process still holds it open -- an open fd is invisible to the
  # aging algorithm. A process that needs to keep a /tmp subtree can take a
  # BSD lock on it (`flock(2)`, shared or exclusive) and tmpfiles will skip
  # that directory and everything below it until the process exits; that is
  # the documented exclusion API, and issue #9 has the details. /var/tmp keeps
  # systemd's 30d, which is what it exists for and is 1.2 GB here.
  #
  # `bcmBM:` -- reads do not count. By default tmpfiles also keeps an entry
  # whose ACCESS time is recent, and `relatime` still bumps atime once a day
  # on a read. Once a day is enough to defeat a three-day window forever: on
  # 2026-09-14 /tmp was 189 GB after a reboot, and sampled entries more than a
  # week old had newest mtimes 10-14 days back and ctimes 7-10 days back, but
  # atimes only 13-18 hours old -- something reading through /tmp daily kept
  # every one of them. `bcmBM` is the default age-by (`abcmABM`) minus both
  # access letters: created, changed or modified within 72h keeps an entry,
  # being read does not. Verified with `systemd-tmpfiles --clean --dry-run`
  # on a file with an old mtime and a fresh atime: the default kept it, the
  # access-free age-by listed it for removal. Directory ctime stays out, as
  # tmpfiles.d(5) advises -- deleting a file changes its directory's ctime,
  # so counting it would let each sweep postpone the next.
  systemd.tmpfiles.rules = [ "q /tmp 1777 root root bcmBM:3d" ];

  # ...and this is what that loader is allowed to find. Declared in the
  # let-block above, where the reasoning and the per-group notes live.
  programs.nix-ld.libraries = foreignBinaryLibraries;

  # Put uv tool shims (~/.local/bin) and the user venv (~/.venv/bin) on PATH
  # for every session, not just interactive bash via ~/.bashrc. NixOS puts
  # these ahead of the default entries, which is the point: ~/.venv/bin has to
  # beat /run/current-system/sw/bin so that `python3`, `python` and `pip` all
  # mean the writable venv rather than the immutable store interpreter.
  #
  # Shadowing the system python is safe here specifically because every Nix
  # application has an absolute /nix/store shebang and never consults PATH.
  # The blast radius is interactive shells and scripts run by hand -- which is
  # exactly the set of things that were previously forced through `uv`.
  environment.sessionVariables.PATH = [ "$HOME/.venv/bin" "$HOME/.local/bin" "$HOME/.npm-global/bin" ];
  environment.sessionVariables.NPM_CONFIG_PREFIX = "$HOME/.npm-global";

  # pipx builds each app its own venv, and needs a base interpreter to build
  # them from. Point it at the same uv-managed CPython the user venv uses, not
  # at pkgs.python3: an app venv on the store python names a /nix/store path
  # in its shebang, and dies at the next nix-collect-garbage.
  environment.sessionVariables.PIPX_DEFAULT_PYTHON = "${userPythonHome}/bin/python3";

  # Build ~/.venv on first login, and rebuild it if it is ever deleted.
  #
  # Why a venv at all: nixpkgs' python3 ships PEP 668's EXTERNALLY-MANAGED, so
  # `pip install` refuses rather than trying to write to the immutable
  # /nix/store. That refusal is correct and must not be papered over with
  # --break-system-packages, which would scatter packages into
  # ~/.local/lib/pythonX.Y/site-packages -- a directory that is on sys.path
  # for EVERY interpreter on the box, so one bad wheel breaks unrelated tools,
  # and which is silently orphaned the day nixpkgs moves 3.13 to 3.14.
  #
  # Why a uv-managed CPython rather than pkgs.python3: a venv records its
  # interpreter's absolute path in pyvenv.cfg. Built on the store python, that
  # path is a /nix/store entry which the next `nix-collect-garbage` removes,
  # and the venv dies with "no such file or directory" for an interpreter that
  # worked yesterday. The uv interpreter lives under ~/.local/share and is
  # invisible to the garbage collector.
  #
  # Binary wheels (numpy, pillow, torch) then work because programs.nix-ld
  # above supplies libstdc++ and friends. Without nix-ld the pip install still
  # SUCCEEDS and only the later import fails, which is a confusing way to find
  # out -- so the two settings belong together.
  # Boatswain is autostarted by systemd's XDG autostart generator, which
  # gives the unit no restart policy. When KWin crashed on 2026-09-03 every
  # Wayland client died with it, and the Stream Deck then sat dead for 15
  # hours because nothing brought Boatswain back. A drop-in keeps the
  # generated ExecStart and adds the one thing it lacks.
  systemd.user.services."app-com.feaneron.Boatswain@autostart" = {
    overrideStrategy = "asDropin";
    # NixOS would otherwise add Environment=PATH=<coreutils...> to the
    # drop-in, replacing the session PATH the generated unit inherits, and
    # the Hermes key's desktop entry finds pyweb-view on that PATH.
    path = lib.mkForce [ ]; # mkforce-ok: drop-in; the default coreutils PATH would hide the session PATH pyweb-view is found on
    environment.PATH = lib.mkForce null;
    serviceConfig = {
      Restart = "on-failure";
      RestartSec = 3;
    };
  };

  systemd.user.services.user-python-venv = {
    description = "Provision the user's writable Python venv at ~/.venv";
    wantedBy = [ "default.target" ];
    path = [ pkgs.uv ];
    environment.SSL_CERT_FILE = "/etc/ssl/certs/ca-bundle.crt";
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    # Both steps are idempotent, so every login after the first costs a stat.
    # There is no network-online.target for user units; if the first login
    # races the network this fails and the next login provisions it.
    script = ''
      set -eu
      uv python install ${userPythonVersion}
      if [ ! -x "$HOME/.venv/bin/pip" ]; then
        uv venv --seed --python ${userPythonVersion} "$HOME/.venv"
      fi
    '';
  };

  # A rustup nightly toolchain's bundled libLLVM.so.* is prebuilt on Ubuntu
  # and links against libz.so.1, which NixOS has no /usr/lib to hold. That
  # normally goes through nix-ld (`foreignBinaryLibraries` above already
  # lists zlib), but nix-ld only intercepts binaries whose ELF interpreter is
  # its own /lib64 shim. rustup's dylint-driver and librustc_driver.so are
  # linked with a real Nix-store glibc as their loader -- `readelf -p
  # .interp` shows it -- so nix-ld never sees the lookup; it resolves via
  # each object's own DT_RUNPATH instead, and that chain bottoms out at
  # libLLVM.so's RUNPATH of `$ORIGIN/../lib`, i.e. its own toolchain
  # directory, which rustup never populates with zlib. `cargo-dylint`'s UI
  # test suite failed on exactly this: `libz.so.1: cannot open shared object
  # file`.
  #
  # The fix is a plain symlink dropped in that same directory, since that is
  # what $ORIGIN/../lib actually resolves to. rustup keeps adding toolchains
  # (both here and under ~/.soldr/rustup, soldr's own rustup home), so this
  # re-walks every toolchain at each login rather than fixing one snapshot;
  # idempotent, so a login that finds nothing to do costs a handful of stats.
  systemd.user.services.rustup-toolchain-libz = {
    description = "Symlink libz.so.1 into every rustup toolchain's lib dir";
    wantedBy = [ "default.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      set -eu
      for root in "$HOME/.rustup/toolchains" "$HOME/.soldr/rustup/toolchains"; do
        [ -d "$root" ] || continue
        for lib in "$root"/*/lib; do
          [ -d "$lib" ] || continue
          [ -e "$lib/libz.so.1" ] || ln -s ${pkgs.zlib}/lib/libz.so.1 "$lib/libz.so.1"
        done
      done
    '';
  };

  # Retired (#91): soldr-shim-libs.{service,path} previously symlinked
  # site-packages/soldr.libs into ~/.soldr*/v*/ for soldr 0.9.23's vendored
  # liblzma. Current soldr (>= 0.9.65) links only glibc/libgcc with no
  # soldr.libs dir, while PathChanged=%h/.soldr + startLimitIntervalSec=0 fired
  # on every SQLite WAL/marker write (213k+ runs in 4 days), flooding the user
  # session D-Bus with ~100 systemd signals/sec and wedging xdg-desktop-portal.

  systemd.user.services.kitty-resurrect = {
    description = "Save kitty's windows and restore them after a crash";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    # imagemagick + spectacle: the watchdog's opt-in luminance signal.
    path = [ pkgs.systemd pkgs.bash pkgs.libnotify pkgs.imagemagick pkgs.kdePackages.spectacle ];
    serviceConfig = {
      ExecStart = "${launchOriginPython}/bin/python ${kittyResurrect}/share/kitty-resurrect/service.py ${kittyResurrect}/share/kitty-resurrect/main.js";
      Restart = "on-failure";
      RestartSec = 5;
    };
    # A crashing service stops after three tries instead of respawning forever.
    unitConfig = {
      StartLimitIntervalSec = 300;
      StartLimitBurst = 3;
    };
  };

  systemd.user.services.launch-origin = {
    description = "Keep new application windows on their source desktop";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    serviceConfig = {
      ExecStart = "${launchOriginPython}/bin/python ${launchOrigin}/share/launch-origin/service.py ${launchOrigin}/share/launch-origin/main.js";
      Restart = "on-failure";
      RestartSec = 2;
    };
  };

  # ── The /tmp sweep runs hourly; the Trash empties itself after a day ──
  # The /tmp retention itself (72h, and why reads no longer count) is the
  # `systemd.tmpfiles.rules` entry further up. This only makes the sweep
  # prompt: daily, an entry could outlive its 72h by up to another day, and
  # on a disk that filled 291 GB of /tmp in four days that day matters.
  #
  # The previous form of this override was the bug that killed the sweep
  # entirely (found 2026-10-26, disk at 95%). It was:
  #
  #   timerConfig.OnUnitActiveSec = [ "" "1h" ];
  #
  # with the empty entry meant to clear upstream's OnUnitActiveSec=1d first.
  # An empty value in a drop-in resets the WHOLE [Timer] monotonic trigger
  # set, so upstream's OnBootSec=15min was wiped out too. What remained was
  # one anchorless OnUnitActiveSec=1h; with the service never having run,
  # there is no last-activation time to anchor it to, and systemd schedules
  # nothing: TimersMonotonic showed only { OnUnitActiveUSec=1h;
  # next_elapse=0 }, NextElapseUSecMonotonic=infinity, LastTriggerUSec=0,
  # SubState=elapsed — and systemd-tmpfiles-clean.service never ran once in
  # any retained journal, across multiple boots, while /tmp accumulated
  # 15.9 GB of >72h entries. Verified by A/B in user systemd: same base
  # unit + this drop-in loses OnBootSec; drop-in removed, both triggers
  # return.
  #
  # OnCalendar lives in the calendar-trigger list, a separate setting the
  # monotonic reset cannot touch, so the sweep no longer depends on that
  # pitfall at all; upstream's own OnBootSec/OnUnitActiveSec stay armed
  # untouched (an extra pass at boot+15min and daily is free — tmpfiles
  # --clean is idempotent). Persistent=true runs a catch-up pass after
  # downtime so hours missed while the box was off are not simply lost.
  systemd.timers.systemd-tmpfiles-clean.timerConfig = {
    OnCalendar = "hourly";
    Persistent = true;
  };

  # The Trash: anything deleted more than a day ago is purged, hourly.
  # trash-empty goes by the DeletionDate each .trashinfo records, so it is
  # the time something was trashed that counts, not the file's own
  # timestamps. It also removes orphans that have no .trashinfo at all, which
  # Dolphin cannot show and so never empties -- a --dry-run listed one, 22G.
  systemd.user.services.trash-autoclean = {
    description = "Purge Trash items deleted more than a day ago";
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.trash-cli}/bin/trash-empty -f 1";
      Nice = 19;
      IOSchedulingClass = "idle";
    };
  };
  systemd.user.timers.trash-autoclean = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "hourly";
      Persistent = true;
    };
  };

  # ── Hermes Agent ──
  # Declared here so the package is a NixOS-managed dependency (flake input in
  # flake.nix) and the units survive nix-collect-garbage. This replaces the
  # hand-written units `hermes gateway install` left in ~/.config/systemd/user,
  # which hardcoded store paths GC could delete.
  #
  # HERMES_HOME is deliberately unchanged: config.yaml, .env, sessions,
  # memories, skills and both profiles all stay in /home/niteris/dev/hermes,
  # still owned by niteris. Only the service definitions move into Nix.
  #
  # NOTE: user units under ~/.config/systemd/user shadow the ones NixOS writes
  # to /etc/systemd/user, so the old files must be deleted for these to take
  # effect. See AGENTS.md "Hermes Agent" for the one-time migration.
  systemd.user.services.hermes-gateway = {
    description = "Hermes Agent Gateway - Messaging Platform Integration";
    wantedBy = [ "default.target" ];
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    # Never auto-restart on unrelated nixos-rebuild switches (zackees/nixos#81):
    # `path` bakes /nix/store hashes for coreutils/systemd/glibc/tzdata into the
    # unit, so leaving restartIfChanged = true kicks the live gateway mid-turn /
    # mid-cron whenever nixpkgs shifts. Restart explicitly when updating Hermes.
    restartIfChanged = false;
    # Retry forever rather than hitting systemd's default start limit when a
    # bad config or a network outage makes the gateway exit immediately.
    startLimitIntervalSec = 0;
    # The `path` option appends /bin (and /sbin) to every entry, so these are
    # given as the PARENT directories -- ~/.local/bin and ~/.cargo/bin are what
    # actually lands on PATH. That is where gh, uv and clud live, which the
    # agent shells out to; bin/hermes appends its own tools (node, git,
    # ripgrep, ffmpeg) on top.
    #
    # This list is the whole PATH: a unit that sets PATH does not inherit
    # environment.sessionVariables, so anything the agent has in an interactive
    # shell but is missing here reads as "command not found" in agent sessions.
    # `~/.venv` is the one that bit: pip lives there (user-python-venv builds
    # it) and nowhere else, so agent sessions had python3 but no pip.
    # `/run/current-system/sw` is the systemPackages dir the agent drives --
    # spectacle, magick, qdbus, nixos-rebuild -- and /usr/bin is that same dir
    # on NixOS, so it also stands in for the FHS defaults.
    path = [
      "/home/niteris/.venv" # pip, python3 -> the writable venv (see sessionVariables.PATH)
      "/home/niteris/.local"
      "/home/niteris/.cargo"
      "/home/niteris/.npm-global"
      "/run/wrappers" # setuid sudo; the sw/bin symlink is inert
      "/run/current-system/sw"
      "/home/niteris/.nix-profile"
    ];
    environment = {
      HERMES_HOME = "/home/niteris/dev/hermes";
      HERMES_SUPERVISED_CHILD = "1";
      # Drive the everyday signed-in Chromium (system/chromium-cdp.nix).
      # config.yaml's use_real_profile instead copies ~/.config/chromium,
      # which is empty here, into a fresh browser that is signed out (#63).
      BROWSER_CDP_URL = "http://127.0.0.1:9222";
      # Run the live hermes-slim source checkout -- the same code the Desktop
      # app runs -- so Desktop never sees a code_sha mismatch and never
      # "restarts the stale owner" by spawning a second, unsupervised gateway.
      PYTHONPATH = "/home/niteris/dev/talos-hq/hermes-slim";
    };
    serviceConfig = {
      Type = "simple";
      ExecStart = "/home/niteris/dev/talos-hq/hermes-slim/.venv-desktop/bin/python -m hermes_cli.main gateway run";
      WorkingDirectory = "/home/niteris/dev/talos-hq/hermes-slim";
      EnvironmentFile = "/home/niteris/dev/hermes/.openrouter.env";
      Restart = "always";
      RestartSec = 5;
      # Upstream talos-hq/hermes-slim contract (hermes_cli/gateway.py,
      # zackees/nixos#81):
      #   75 (EX_TEMPFAIL) = supervised restart request (/restart, SIGUSR1
      #      reload, Desktop stale-owner restart, transient lock retry).
      #      NEVER put 75 in RestartPreventExitStatus — that parks the unit
      #      dead in `failed` state until manual intervention.
      #   78 (EX_CONFIG)   = permanent config error; stop restarting.
      RestartForceExitStatus = 75;
      SuccessExitStatus = 75;
      RestartPreventExitStatus = 78;
      KillMode = "mixed";
      KillSignal = "SIGTERM";
      ExecReload = "/bin/kill -USR1 $MAINPID";
      # Stamp the planned-stop marker before SIGTERM lands so systemctl stop /
      # restart exits cleanly (0) instead of status=1/FAILURE (#81).
      ExecStop = "-/home/niteris/dev/talos-hq/hermes-slim/.venv-desktop/bin/python -m gateway.systemd_stop_mark";
      # Bare interpreter, not bin/hermes: this runs after the unit stops and
      # must not inherit the wrapper's environment.
      ExecStopPost = "-/home/niteris/dev/talos-hq/hermes-slim/.venv-desktop/bin/python -m gateway.cgroup_cleanup";
      TimeoutStopSec = 70;
      StandardOutput = "journal";
      StandardError = "journal";

      # Batch work yields to the desktop. The gateway's jobs run as its own
      # children -- whisper-cli at -t 8 on CPU transcribing clips, ffmpeg,
      # builds -- and at the default weight they compete on equal terms
      # with KWin, plasmashell and the terminals, which is UI lag on a
      # 16-thread box. Weight 20 (default 100) only bites under contention:
      # idle, the agent still gets every core.
      CPUWeight = 20;
      IOWeight = 20;
      Nice = 10;
    };
  };

  # The `assistant` profile -- the second Telegram bot -- deliberately has NO
  # unit of its own. Upstream moved to a multiplexed gateway model: exactly one
  # gateway process per host is the inbound poller for every profile, and
  # `hermes --profile assistant gateway run` now exits 78 with
  # "Profile 'assistant' does not get a gateway of its own". The host gateway
  # (hermes-gateway, HERMES_HOME=/home/niteris/dev/hermes) already serves both
  # profiles; its journal shows it running `hermes -p assistant ...` on a
  # 30s rescan. Do not re-add a per-profile unit here.

  # Consent-gated root for the agents (talos-hq/client-skills). The sudoers
  # rule this declares names exactly ONE command -- the helper -- and that
  # helper will not exec anything until an approval exists that it can bind to
  # the exact argv: right Telegram account, unexpired, single use. So a wedged
  # desktop (a dead GPU driver, a stuck unit) is fixable from the chat without
  # handing the agent blanket root, and every attempt -- allowed or refused --
  # lands in /var/log/hermes-consent.log.
  #
  # This sits BESIDE the sudo-askpass setup above, it does not replace it: the
  # maintainer's own sudo still prompts (dialog + YubiKey), and only the helper
  # path is NOPASSWD.
  services.hermesConsent = {
    enable = true;
    agentUser = "niteris";
    telegramUserId = 887113368; # the only account allowed to approve
    ttlMinutes = 10;
  };

  # The local dashboard on 127.0.0.1:9119, which the host nginx proxies at
  # https://164.92.65.2/ and the `go/hermes` link frames.
  systemd.user.services.hermes-dashboard = {
    description = "Hermes Agent Local Dashboard";
    wantedBy = [ "default.target" ];
    after = [ "network-online.target" "hermes-gateway.service" ];
    wants = [ "network-online.target" ];
    # Match hermes-gateway.service (#81): never kick the dashboard on unrelated
    # nixos-rebuild switches.
    restartIfChanged = false;
    # Same PATH reasoning as hermes-gateway above: pip needs ~/.venv/bin, and
    # the dashboard's embedded session shells need the systemPackages dir.
    path = [
      "/home/niteris/.venv"
      "/home/niteris/.local"
      "/home/niteris/.cargo"
      "/home/niteris/.npm-global"
      "/run/wrappers"
      "/run/current-system/sw"
      "/home/niteris/.nix-profile"
    ];
    environment = {
      HERMES_HOME = "/home/niteris/dev/hermes";
      # Run the live hermes-slim checkout alongside hermes-gateway and
      # hermesLauncher so the dashboard never drifts to the older Nix store
      # hermesPkg (#81).
      PYTHONPATH = "/home/niteris/dev/talos-hq/hermes-slim";
    };
    serviceConfig = {
      Type = "simple";
      ExecStart = "/home/niteris/dev/talos-hq/hermes-slim/.venv-desktop/bin/python -m hermes_cli.main dashboard --host 127.0.0.1 --port 9119 --no-open --skip-build";
      WorkingDirectory = "/home/niteris/dev/talos-hq/hermes-slim";
      EnvironmentFile = "/home/niteris/dev/hermes/.openrouter.env";
      Restart = "always";
      RestartSec = 5;
      # 78 (EX_CONFIG): port retired/owned by the gateway webapp; do not spin.
      RestartPreventExitStatus = 78;
      KillMode = "mixed";
      KillSignal = "SIGTERM";
      TimeoutStopSec = 30;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };

  fonts = {
    packages = with pkgs; [
      inter
      jetbrains-mono
      nerd-fonts.jetbrains-mono # Omarchy's default: JetBrainsMono Nerd Font
      noto-fonts
      noto-fonts-cjk-sans
      noto-fonts-color-emoji
      liberation_ttf
    ];

    fontconfig = {
      defaultFonts = {
        sansSerif = [ "Inter" "Noto Sans" ];
        serif = [ "Noto Serif" ];
        monospace = [ "JetBrainsMono Nerd Font" "Noto Sans Mono" ];
        emoji = [ "Noto Color Emoji" ];
      };
      # NixOS ships subpixel rendering off (10-sub-pixel-none.conf). Turning it
      # on plus slight hinting is the single biggest win for text crispness on
      # a normal LCD panel.
      hinting.style = "slight";
      subpixel.rgba = "rgb";

      # jetbrains-mono ships .otf, .ttf and .woff2, and fontconfig otherwise
      # resolves `monospace` to the web-only .woff2. Reject that directory so
      # the real outline files win.
      localConf = ''
        <?xml version="1.0"?>
        <!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
        <fontconfig>
          <selectfont><rejectfont><glob>*/WOFF2/*</glob></rejectfont></selectfont>
        </fontconfig>
      '';
    };
  };

  # Enable touchpad support (enabled default in most desktopManager).
  # services.libinput.enable = true;

  # Define a user account. Don't forget to set a password with ‘passwd’.
  users.users."niteris" = {
    isNormalUser = true;
    description = "ZachVorhies";
    # Deliberately NOT in "input". That group grants read access to every
    # /dev/input/event* (they are root:input 0660), which means every
    # process running as this user could read every keystroke on the real
    # keyboard - a keylogger surface covering passwords and everything
    # else. voxtype needed it only to see its hotkey.
    #
    # The udev rule below replaces it with access to exactly one device:
    # keyd's virtual keyboard. keyd grabs only the Compx mouse, so that
    # device carries the mouse buttons and nothing else - the SONiX never
    # passes through it. voxtype gets the key it needs and no typing at all.
    #
    # "docker" is knowingly root-equivalent, and is the exception to the
    # paragraph above: the daemon runs as root and will bind-mount any path
    # into a container, so anyone who can reach its socket can read and write
    # the whole filesystem as root without ever going through sudo. There is
    # no narrower group -- membership *is* the API -- and rootless docker
    # trades it for a userspace network stack and no GPU passthrough, which
    # this machine's CUDA work wants. Accepted for a single-user workstation
    # where that user is already in "wheel".
    # "kvm" grants preloop's local CI sidecar access to /dev/kvm. kvm-amd is
    # loaded by hardware-configuration.nix, but device access is group-gated.
    # "dialout" owns the USB CDC/UART character devices that MCU boards enumerate
    # as -- /dev/ttyACM* for the ESP32-C6's built-in USB JTAG/serial, /dev/ttyUSB*
    # for CP210x and FTDI bridges. They are crw-rw---- root:dialout, so without
    # this every flash and every serial-monitor attach fails with EACCES, which
    # esptool reports as "the port is busy or doesn't exist" -- a message that
    # sends you looking for a stuck process rather than at group membership.
    # FastLED's `bash autoresearch <board>` needs it to deploy to hardware.
    extraGroups = [ "networkmanager" "wheel" "ydotool" "voxtype-input" "docker" "kvm" "dialout" ];
    packages = with pkgs; [
      kdePackages.kate
    #  thunderbird
    ];
  };

  # Install firefox.
  programs.firefox.enable = true;

  # ── 1Password ──
  # Desktop app + CLI (`op`) for the password/credential store. Two modules,
  # one decision: the GUI is what signs in and drives the browser extension,
  # the CLI is what automation (agent workflows, `op run`, `op item get`)
  # reads and writes through. Both are unfree binaries and ride the
  # `allowUnfree` below.
  #
  # Each module installs a setgid wrapper (NOT setuid) so the app's helper
  # runs under a dedicated group rather than root:
  #   - programs._1password-gui -> /run/wrappers/bin/1Password-BrowserSupport
  #     (the native-messaging host the browser extension talks to)
  #   - programs._1password     -> /run/wrappers/bin/op
  # The wrappers only exist after `nixos-rebuild switch`; a build alone drops
  # the package in the store without putting `op` on PATH, which reads like a
  # failed install when it is only an unactivated one.
  #
  # polkitPolicyOwners lets the app + `op` unlock through the system
  # authentication stack (lock-screen password, fingerprint) rather than only
  # the 1Password master password. The name must match users.users."niteris"
  # above -- a mismatch yields no polkit file at all, and the biometric/unlock
  # option silently never appears.
  programs._1password.enable = true;
  programs._1password-gui.enable = true;
  programs._1password-gui.polkitPolicyOwners = [ "niteris" ];

  # Allow unfree packages
  nixpkgs.config.allowUnfree = true;

  # Sublime Text is a vendored binary that nixpkgs patchelfs, and its rpath
  # names openssl_1_1 unconditionally (pkgs/applications/editors/sublime/4,
  # `neededLibraries`) -- the dev build 4205 included, so there is no newer
  # Sublime to move to. 1.1.1 went EOL in September 2023, so nixpkgs marks it
  # insecure and refuses to evaluate the package at all without this list.
  # Without it the failure names openssl, not sublime, which reads like an
  # unrelated dependency problem.
  #
  # Read this as a global permit, not a per-package one: it unblocks
  # openssl-1.1.1w for ANYTHING in this configuration that asks for it, which
  # is why it is worth re-checking rather than leaving forever. Today the only
  # taker is Sublime, and only for TLS it does on its own behalf -- license
  # checks and Package Control. Nothing on this machine routes traffic through
  # it. `nix why-depends` against a future system generation is how to confirm
  # that is still true:
  #
  #   nix why-depends /run/current-system \
  #     $(nix eval --raw .#nixosConfigurations.nixos.pkgs.openssl_1_1)
  nixpkgs.config.permittedInsecurePackages = [ "openssl-1.1.1w" ];
  nix.settings.experimental-features = [ "nix-command" "flakes" ];
  # Without these the store only ever grew: 318 GB across 353 system
  # generations before they were added (zackees/nixos#65). Same settings as
  # hosts/dell-fsx3mn2. Generations newer than 14 days, and the booted and
  # current ones, are kept, so a rollback target always survives.
  nix.settings.auto-optimise-store = true;
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 14d";
  };
  # nix-daemon builds run in system.slice, out of reach of every user-side
  # weight, and used to compete with the desktop as an equal. SCHED_IDLE
  # plus a low weight keeps a rebuild from stuttering a call; on an idle
  # machine it still gets every core.
  nix.daemonCPUSchedPolicy = "idle";
  systemd.services.nix-daemon.serviceConfig.CPUWeight = 20;

  # The NixOS CUDA team's cache. CUDA is unfree, so cache.nixos.org never
  # carries it, and anything built with cudaSupport otherwise compiles
  # locally -- onnxruntime alone is about an hour. Key checked against a
  # live narinfo signature before adding it.
  nix.settings.substituters = [ "https://cache.nixos-cuda.org" ];
  nix.settings.trusted-public-keys = [
    "cache.nixos-cuda.org:74DUi4Ye579gUqzH4ziL9IyiJBlDpMRn9MBN8oNan9M="
  ];

  # List packages installed in system profile.
  # You can use https://search.nixos.org/ to find more packages (and options).
  # environment.systemPackages = with pkgs; [
  #   vim # Do not forget to add an editor to edit configuration.nix! The Nano editor is also installed by default.
  #   wget
  # ];

  # Some programs need SUID wrappers, can be configured further or are
  # started in user sessions.
  # programs.mtr.enable = true;
  # programs.gnupg.agent = {
  #   enable = true;
  #   enableSSHSupport = true;
  # };

  # List services that you want to enable:

  # Enable the OpenSSH daemon.
  # services.openssh.enable = true;

  # Open ports in the firewall.
  # networking.firewall.allowedTCPPorts = [ ... ];
  # networking.firewall.allowedUDPPorts = [ ... ];
  # Allow local LAN devices (ESP32 FastLED Link OTA) to fetch firmware directly
  # from fbuild-daemon's ephemeral HTTP server on TCP 8131 instead of timing out
  # and falling back to the cloud relay.
  networking.firewall.extraCommands = ''
    iptables -A nixos-fw -p tcp -s 192.168.0.0/16 --dport 8131 -j nixos-fw-accept
    iptables -A nixos-fw -p tcp -s 10.0.0.0/8 --dport 8131 -j nixos-fw-accept
    iptables -A nixos-fw -p tcp -s 172.16.0.0/12 --dport 8131 -j nixos-fw-accept
  '';
  networking.firewall.extraStopCommands = ''
    iptables -D nixos-fw -p tcp -s 192.168.0.0/16 --dport 8131 -j nixos-fw-accept 2>/dev/null || true
    iptables -D nixos-fw -p tcp -s 10.0.0.0/8 --dport 8131 -j nixos-fw-accept 2>/dev/null || true
    iptables -D nixos-fw -p tcp -s 172.16.0.0/12 --dport 8131 -j nixos-fw-accept 2>/dev/null || true
  '';
  # Or disable the firewall altogether.
  # networking.firewall.enable = false;

  # Copy the NixOS configuration file and link it from the resulting system
  # (/run/current-system/configuration.nix). This is useful in case you
  # accidentally delete configuration.nix.
  # system.copySystemConfiguration = true;

  # ── Declarative Plasma panel ──
  # plasma-manager REPLACES panels wholesale rather than merging, so this list
  # IS the panel: anything omitted here disappears at next login. Order matches
  # the old imperative AppletOrder 5;6;7;8;28;29;30;31;27;9;22;23.
  home-manager.useGlobalPkgs = true;
  home-manager.useUserPackages = true;
  home-manager.backupFileExtension = "hm-bak";
  # ── Declarative Plasma (home-manager + plasma-manager) ──
  # NixOS manages SYSTEM state, but Plasma panels are USER state, which plain
  # configuration.nix cannot reach. home-manager supplies that layer and
  # plasma-manager declares the panel on top of it. Both are flake inputs now,
  # locked in flake.lock; `nix flake update` is what moves them.
  home-manager.users.niteris =
    { config, ... }:
    {
      imports = [ inputs.plasma-manager.homeModules.plasma-manager ];
      home.stateVersion = "26.05";
      home.file.".local/share/plasma/plasmoids/org.niteris.media-launcher".source =
        launcherGroups.media-launcher;
      home.file.".local/share/plasma/plasmoids/org.niteris.dev-launcher".source =
        devLauncherApplet;
      home.file.".local/share/plasma/plasmoids/org.niteris.chat-launcher".source =
        launcherGroups.chat-launcher;
      home.file.".local/share/plasma/plasmoids/org.niteris.tools-launcher".source =
        launcherGroups.tools-launcher;

      # Mirror the default into ~/.config/environment.d (sourced by ~/.profile,
      # ~/.bash_profile, ~/.bashrc, and systemd-environment-d-generator) so
      # shells started inside an already-running Plasma session pick it up
      # immediately while preserving any explicit caller override.
      xdg.configFile."environment.d/60-clud-default.conf".text = ''
        CLUD_MAX_INSTANCES=''${CLUD_MAX_INSTANCES:-128}
      '';

      programs.plasma = {
        enable = true;

        # ── Key repeat ──
        # KWin's own defaults are 600ms then 25 repeats a second, slow enough
        # that holding an arrow key across a line of code is barely quicker
        # than tapping it. 250ms/50Hz halves the wait and doubles the rate.
        # plasma-manager caps repeatRate at 100.0 and repeatDelay at 5000, so
        # there is headroom if 50 still feels slow.
        #
        # What was actually asked for was an ACCELERATING repeat -- gentle at
        # first, very fast past ~3 seconds -- and that is worth recording as
        # unavailable rather than as untried. Nothing in this stack ramps:
        # KDE Wayland has exactly one delay and one rate (these two keys),
        # and keyd only repeats `macro()` bindings, at its own fixed
        # macro_repeat_timeout -- for an ordinary key it just forwards the
        # hold and KWin generates every repeat. A ramp therefore needs a
        # daemon that EVIOCGRABs the real keyboards and re-emits its own tap
        # pairs through uinput, putting custom code in the path of the only
        # keyboard on a machine with no staging. That was offered and turned
        # down in favour of the flat rate; it remains the only way to get a
        # ramp if the flat rate disappoints.
        #
        # KeyRepeat is pinned even though "repeat" is already KWin's default,
        # because it is the one key in this group that can turn repeat off
        # outright ("nothing"), and kcminputrc is now written wholesale from
        # here -- so the mode is worth stating rather than inheriting.
        #
        # DO NOT VERIFY THIS WITH `wl_keyboard.repeat_info`. That is the
        # obvious check and it reads as a failure when the change worked:
        #
        #   WAYLAND_DEBUG=1 timeout 8 kwrite /tmp/x 2>&1 | grep -m1 repeat_info
        #
        # reports rate 0 both before and after (only the delay moves, 600 ->
        # 250). The zero is deliberate and permanent: KWin 6.6 repeats keys
        # SERVER-side for any client new enough to bind wl_keyboard with
        # `key_state_repeated`, and zeroes the advertised rate so the client
        # does not also repeat on its own. Its own timer still runs at the
        # rate below -- the number is simply not visible in that event.
        #
        # XWayland binds an older wl_keyboard and so still receives the real
        # rate, which makes the X server the honest read-out:
        #
        #   xset q | grep -A1 "auto repeat delay"   -> delay 250, rate 50
        #
        # Applying without a re-login takes a trick. plasma-manager writes
        # this ini in python rather than through `kwriteconfig6 --notify`, so
        # no KConfig change signal is emitted, KWin's KConfigWatcher never
        # fires, and nixos-rebuild switch leaves the running session on the
        # old values. `kwriteconfig6 --notify` does fire it -- but only when
        # it actually CHANGES a value, and by then the file already holds
        # what you want, so re-writing the same number is a silent no-op.
        # Nudge through a different value and back:
        #
        #   kwriteconfig6 --notify --file kcminputrc \
        #       --group Keyboard --key RepeatDelay 251     # then again with 250
        #
        # One such change re-runs KWin's whole reconfigure(), which re-reads
        # all three keys, so nudging any one of them is enough.
        input.keyboard = {
          repeatDelay = 250;   # ms before the first repeat
          repeatRate = 50.0;   # repeats per second thereafter
        };
        configFile.kcminputrc.Keyboard.KeyRepeat = "repeat";

        # ── Virtual desktops, per screen ──
        # Each monitor switches on its own: a desktop shortcut or a pager
        # click changes the desktop of the screen that has focus and leaves
        # the other two where they are. That is Plasma 6.7's
        # "Switch desktop independently for each screen" (Window Management
        # -> Virtual Desktops), and it is the reason kdePackages comes from
        # nixpkgs-unstable in the overlay above. The dock's pager (see the
        # top desktop panel) is told to show only its own screen, so it reads
        # and drives the primary's desktop rather than a global one.
        # KDE owns desktop names, count, order and rows. Declaring
        # kwin.virtualDesktops here overwrites edits made in Overview or
        # System Settings at activation; the reset appears at next login.
        # Leave those options unset so KWin persists the user's layout.
        configFile.kwinrc.Windows.PerOutputVirtualDesktops = true;
        # Activating an off-desktop window adds it to the current desktop
        # on its own monitor, so the monitor does not switch desktops.
        configFile.kwinrc.Windows.ActivationDesktopPolicy = "BringToCurrentDesktop";
        # No wrap-around when stepping desktops: the mouse back/forward
        # buttons on the desktop (below) stop at the first and last one.
        # Global by nature -- the keyboard "Switch One Desktop" shortcuts
        # and the pager wheel stop there too.
        configFile.kwinrc.Windows.RollOverDesktops = false;

        # kitty-resurrect owns Kitty window restoration onto each terminal's
        # own virtual desktop once KDE is ready (#105). Without this, Plasma's
        # fallback session restore spawns a competing bare `kitty --single-instance`
        # ~10 s earlier on the login desktop.
        configFile.ksmserverrc.General.excludeApps = "kitty,kitty.desktop";

        # Mouse back = previously shown desktop, forward = redo or next (#61),
        # when clicked on the desktop background. Plasma keys desktop mouse actions by the
        # Qt::MouseButton enum name, so BackButton/ForwardButton are valid
        # triggers even though the System Settings page only offers
        # left/middle/right/wheel. Same shape as plasma-manager's own
        # desktop.mouseActions script, which cannot express these buttons.
        # Writes the config file directly, hence the plasmashell restart.
        startup.desktopScript."desktop_step_buttons" = {
          text = ''
            let configFile = ConfigFile('plasma-org.kde.plasma.desktop-appletsrc');
            configFile.group = 'ActionPlugins';
            // [ActionPlugins][0] is the desktop containment type; 1 is panels.
            let actionPluginSubSection = ConfigFile(configFile, 0);
            actionPluginSubSection.writeEntry("BackButton;NoModifier", "local.stepdesktop.previous");
            actionPluginSubSection.writeEntry("ForwardButton;NoModifier", "local.stepdesktop.next");
          '';
          priority = 3;
          # The panel script (priority 2) deletes appletsrc outright, taking
          # these entries with it, and this script is hash-gated so it would
          # not re-run for a panel-only change. Pinning Slack was enough to
          # lose the bindings. runAlways re-applies them on every run, and
          # a hand-run panel apply must be followed by this script too --
          # see the panel notes in AGENTS.md.
          runAlways = true;
          restartServices = [ "plasma-plasmashell" ];
        };

        # ── No file indexing ──
        # Baloo content-indexes everything under $HOME with no exclude list,
        # and this is a build box: on 2026-09-03 a session restart set it
        # loose on ~10k Rust .rlib/.rmeta files in ~/bench-artifacts. It
        # wrote 95 GB into its index in 17 minutes and the mmap'd-index
        # writeback tripped a kernel livelock (inode_switch_wbs vs
        # cleanup_offline_cgwb) that pegged two more cores for minutes after
        # baloo itself was stopped. Nothing here needs Dolphin/KRunner
        # content search badly enough for that. This is what
        # `balooctl6 disable` writes.
        configFile.baloofilerc."Basic Settings"."Indexing-Enabled" = false;

        # ── Snappy panel tooltips ──
        # The pager's hover popup (desktop name plus the windows on it) took
        # 700 ms to appear, which is too slow to glance across three
        # desktops. That number is libplasma's ToolTipArea default
        # (`cfg.readEntry("Delay", 700)` in tooltiparea.cpp) and every
        # panel tooltip shares it. A KConfigWatcher picks up the change
        # live, so no plasmashell restart is needed. 0 disables tooltips.
        configFile.plasmarc.PlasmaToolTips.Delay = 200;

        # Notification popups stay for 18 s instead of Plasma's 6. kitty's
        # "needs your input" notice is the one that kept vanishing before it
        # was read; the setting is global to every app's popups. Live-watched
        # by the notification server, no restart needed.
        configFile.plasmanotifyrc.Notifications.PopupTimeout = 18000;

        # ── Global shortcuts ──
        # Meta+W, Meta+G and Meta+Tab all open Overview. Grid View, which
        # used to own Meta+G, is unbound: it shows every desktop with no
        # names, and once the names were visible in Overview that is the
        # view that was wanted from every route (see gridView in the let
        # block). Meta+Tab used to be a second key for "Walk Through
        # Windows", which keeps Alt+Tab. Written to kglobalshortcutsrc, so
        # the captured home/kde copy follows this after the next capture.
        #
        # Grid View keeps a key of its own (Meta+Shift+G) because it is the
        # only place desktops can be DRAGGED into a new order; having no
        # binding at all made that impossible to reach.
        shortcuts.kwin = {
          "Overview" = [ "Meta+W" "Meta+G" "Meta+Tab" ];
          "Grid View" = "Meta+Shift+G";
          "Walk Through Windows" = "Alt+Tab";
        };
        # Reorder desktops: move the current one a place left or right.
        hotkeys.commands.desktop-move-left = {
          name = "Move desktop left";
          key = "Meta+Ctrl+Alt+Left";
          command = "desktop-move left";
        };
        hotkeys.commands.desktop-move-right = {
          name = "Move desktop right";
          key = "Meta+Ctrl+Alt+Right";
          command = "desktop-move right";
        };

        # ── Idle behaviour ──
        # The screen stays on for 2 idle hours, then locks and powers off
        # together, and coming back after that needs the password -- the
        # same "password after 2 hours idle" rule as before, when it locked
        # at 15 minutes and a 105-minute grace period covered the rest.
        # (That grace was beyond System Settings' 5-minute cap, which lives
        # only in its QML; ksldapp.cpp honours any LockGrace.) Fewer monitor
        # sleeps also means fewer chances for Talos Bar to lose its output.
        kscreenlocker = {
          autoLock = true;
          timeout = 120;  # minutes
          passwordRequired = true;
          passwordRequiredDelay = 0;  # seconds
        };

        powerdevil.AC = {
          # PowerDevil uses seconds; kscreenlocker above uses minutes.
          turnOffDisplay.idleTimeout = 120 * 60;

          # Dimming is off rather than merely postponed. Left enabled it
          # keeps its own 5-minute default and the screen still fades on you
          # at 5 minutes, which is the behaviour being complained about --
          # moving only the blank timeout would look like the change had not
          # worked.
          dimDisplay.enable = false;

          # No idle suspend, ever. PowerDevil's default AC action is to sleep,
          # and on 2026-09-01 it fired while the machine sat unattended:
          # powerdevil's wakeupsourcehelper started, logind announced "The
          # system will suspend now!", the box entered S3 -- and woke again
          # inside the same second. (Wake source undetermined; the "root hub
          # lost power or was reset" lines are logged on every resume and
          # prove nothing.) That round trip resets the GPU, and every OpenGL
          # client loses its context and its VRAM at once:
          #
          #   kwin_wayland: A graphics reset attributable to the current GL
          #                 context occurred.
          #   plasmashell:  KCrash ... handleContextCreationFailure
          #
          # Chromium apps notice GL_GUILTY_CONTEXT_RESET and restart their GPU
          # process; plasmashell crashes and respawns. kitty does neither -- it
          # keeps drawing against the dead context, so frames and backgrounds
          # still paint while the glyph atlas comes back empty. The symptom is
          # terminals full of nothing, which reads as "kitty broke" when the
          # shells underneath are untouched. Recover them without closing them
          # by reloading kitty's config, which rebuilds the atlas in place:
          #
          #   pkill -USR1 -x .kitty-wrapped
          #
          # That name is not a typo and `pkill -x kitty` matches NOTHING --
          # same wrapper trap as boatswain above; kitty's comm is
          # `.kitty-wrapped`.
          #
          # logind is not a second trigger: its IdleAction is `ignore`
          # (busctl get-property org.freedesktop.login1 /org/freedesktop/login1
          # org.freedesktop.login1.Manager IdleAction), so PowerDevil was the
          # only thing that could have started this, and this one setting is
          # the whole fix. A desktop with no battery gains nothing from
          # suspending anyway; explicit sleep from the menu still works, only
          # the idle trigger goes away.
          #
          # Two gotchas when changing this. plasma-manager asserts idleTimeout
          # must stay unset for action "nothing", so do not add one. And its
          # powerdevil module registers no restartServices, so a switch writes
          # ~/.config/powerdevilrc and leaves the running daemon on the old
          # value until next login -- kick it by hand:
          #
          #   qdbus org.kde.Solid.PowerManagement \
          #     /org/kde/Solid/PowerManagement refreshStatus
          autoSuspend.action = "nothing";
        };

        panels = [
          # ── Which monitor the panels live on ──
          # `screen = 0` is load-bearing. Leaving it unset
          # does NOT mean "the primary screen", which is what the comment
          # here used to claim: plasma-manager then emits no lastScreen at
          # all and the panels land wherever plasmashell felt like putting
          # them. On the run that added Sublime to the dock, both panels
          # jumped from the primary 4K to DP-1, the small top-left monitor,
          # having sat on the right one for months -- nothing about screens
          # had changed, only the launcher list. So an unset screen is not a
          # stable default, it is an unspecified one, and every panel rebuild
          # re-rolls it.
          #
          # The index is Plasma's own screen numbering, not the connector
          # name, and 0 is the primary. Read the mapping back with:
          #
          #   qdbus org.kde.plasmashell /PlasmaShell \
          #     org.kde.PlasmaShell.evaluateScript '
          #       for (var i = 0; i < screenCount; i++) {
          #         var g = screenGeometry(i);
          #         print(i + ": " + g.x + "," + g.y);
          #       }
          #       var p = panels();
          #       for (var j = 0; j < p.length; j++) print(j + " -> " + p[j].screen);'
          #
          # Today 0 is HDMI-A-1 at 2560,443. Rearranging the monitors in
          # System Settings can renumber that, and plasma-manager accepts
          # only integers here, so there is no connector name to pin instead.
          #
          # Setting screen at all also makes plasma-manager add
          # plasma-plasmashell to its own restartServices, which is the same
          # restart the icon-cache trap below needs anyway.

          # Talos is centered at the top. Keep KWin's per-screen desktop
          # controls in the middle of the left half until Talos implements
          # them: to its right they overlapped once its clock grew wider.
          {
            location = "top";
            screen = 0;
            alignment = "left";
            # Primary output is 2560 logical pixels wide. The centered Talos
            # strip starts near 1070; end this one well short of that.
            # Plasma ignores offset in fit mode, so keep this strip custom.
            offset = 340;
            minLength = 600;
            maxLength = 600;
            lengthMode = "custom";
            height = 36;
            hiding = "windowsgobelow";
            widgets = [
              {
                name = "org.kde.plasma.pager";
                config.General = {
                  showOnlyCurrentScreen = true;
                  displayedText = 1;
                };
              }
            ];
          }
          {
            location = "bottom";
            screen = 0;
            widgets = [
              "org.kde.plasma.kickoff"
              # Launchers, and only launchers. An Icons-only Task Manager
              # merges a running window INTO the launcher that started it --
              # that is the whole point of the icons-only design -- so a
              # minimized window has no entry of its own and appears to
              # vanish back into its own launcher icon. Splitting the two
              # jobs across two widgets is the only way to tell them apart.
              # quicklaunch never shows windows at all.
              {
                name = "org.kde.plasma.quicklaunch";
                config.General.launcherUrls = lib.concatStringsSep "," dockLaunchers;
              }
              "org.niteris.media-launcher"
              # VS Code and Hermes, one hover-open group like Media Apps.
              "org.niteris.dev-launcher"
              "org.niteris.chat-launcher"
              "org.niteris.tools-launcher"

              # An expanding spacer either side is what centres the window
              # list. fill = false below is the other half: a task manager
              # left to fill would eat the whole gap and sit hard against the
              # launchers, which is where it was before. Sized to its content
              # and floated between two spacers, it lands mid-panel instead.
              {
                panelSpacer = {
                  expanding = true;
                };
              }

              # Overview sits at the left end of the central app group;
              # individual desktop buttons remain in the top strip.
              {
                name = "org.kde.plasma.icon";
                config.General.url =
                  "file:///run/current-system/sw/share/applications/grid-view.desktop";
              }

              # Windows, and only windows: `launchers = [ ]` is load-bearing,
              # not a placeholder. This is where a minimized window goes --
              # mid-panel, distinct from the launcher it came from.
              #
              # To make this show ONLY minimized windows rather than every
              # window, add: behavior.showTasks.onlyMinimized = true;
              #
              # Clicking a grouped task (every kitty window is ONE task, since
              # kitty runs single-instance) defaults to "cycle through them",
              # which is useless once there are more than two. Open the
              # tooltip instead: Windows-10 style, every window as a live
              # thumbnail, click the one you want. Hovering already does
              # this after a delay; clicking just skips the wait.
              {
                iconTasks = {
                  # Not hand-written: this is whatever the user has pinned by
                  # right-click, captured from appletsrc into that file by
                  # scripts/capture.sh. Declaring it here is what lets a pin
                  # survive the panel rebuild, which deletes appletsrc. The
                  # file is tracked, so a new pin needs `git add` -- flakes
                  # cannot see an untracked change to it.
                  launchers = lib.filter (l: l != "")
                    (lib.splitString "\n" (builtins.readFile ../home/kde/dock-pins.txt));
                  appearance.fill = false;
                  appearance.showTooltips = true;
                  appearance.highlightWindows = true;
                  behavior.grouping.clickAction = "showTooltips";
                };
              }

              {
                panelSpacer = {
                  expanding = true;
                };
              }

              # One asynchronous image for all physical cores, rendered out of process.
              "org.niteris.cpu-heatmap"
              "org.kde.plasma.systemmonitor.memory"
              # Orange: the main disk. Blue: every mounted disk combined, with the count.
              "org.niteris.disk-bars"

              # Click-through to TMOG for the deep dive.
              {
                name = "org.kde.plasma.icon";
                config.General.url =
                  "file:///run/current-system/sw/share/applications/com.tmog.taskmanager.desktop";
              }
              {
                name = "org.kde.plasma.icon";
                config.General.url =
                  "file:///run/current-system/sw/share/applications/kcm_kscreen.desktop";
              }

              "org.kde.plasma.systemtray"
              "org.kde.plasma.digitalclock"
              "org.kde.plasma.showdesktop"
            ];
          }
        ];

        # ── Desktop icons ──
        # The hermes launcher on the desktop, restored declaratively after the
        # panel work above destroyed it. That is not a guess about how it went
        # missing: plasma-manager's panel script starts by deleting
        # `plasma-org.kde.plasma.desktop-appletsrc` outright (upstream does it
        # to stop the file growing without bound), and that file holds the
        # DESKTOP containments as well as the panels. So every panel rebuild
        # silently takes any hand-placed desktop widget with it, and there is
        # no backup -- the icon has to be declared here to survive the next
        # one. Anything else placed on the desktop by hand will go the same
        # way, and this list is wholesale like `panels` is: what is here is
        # what the desktop gets.
        #
        # The .desktop file is hermesLauncher (see let-block): click opens the
        # native app, right-click offers the web view.
        desktop.widgets = [
          {
            name = "org.kde.plasma.icon";
            screen = 0;
            # Top-RIGHT, not top-left. The desktop is a Folder View of
            # ~/Desktop, and it lays files out from the top-left corner: the
            # first file lands in exactly the slot this icon used to take at
            # 30,30, and the icon draws on top of it. That read as "~/Desktop
            # does not show on the desktop" (2026-09-14) -- running-tasks.txt
            # was there, peeking out from under Hermes. Logical pixels on
            # screen 0, which is 2560 wide: 2560 - 140 - 30.
            position = {
              horizontal = 2390;
              vertical = 30;
            };
            size = {
              width = 140;
              height = 140;
            };
            config.General.url =
              "file:///run/current-system/sw/share/applications/hermes-launcher.desktop";
          }
        ];


      };
    };

  # This option defines the first version of NixOS you have installed on this particular machine,
  # and is used to maintain compatibility with application data (e.g. databases) created on older NixOS versions.
  #
  # Most users should NEVER change this value after the initial install, for any reason,
  # even if you've upgraded your system to a new NixOS release.
  #
  # This value does NOT affect the Nixpkgs version your packages and OS are pulled from,
  # so changing it will NOT upgrade your system - see https://nixos.org/manual/nixos/stable/#sec-upgrading for how
  # to actually do that.
  #
  # This value being lower than the current NixOS release does NOT mean your system is
  # out of date, out of support, or vulnerable.
  #
  # Do NOT change this value unless you have manually inspected all the changes it would make to your configuration,
  # and migrated your data accordingly.
  #
  # For more information, see `man configuration.nix` or https://nixos.org/manual/nixos/stable/options#opt-system.stateVersion .
  system.stateVersion = "26.05"; # Did you read the comment?
}
