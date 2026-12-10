# Discord via Dorion -- a Tauri (Rust) shell around Discord's web client.
#
# Pinned to upstream's published .deb release rather than nixpkgs's 6.12.2:
#
# - 6.12.2 runs on WebKitGTK 4.1, which hit a Skia fatal error in
#   WebKitGTK 2.52.5 (`SkRuntimeEffectPriv.h:204: integer is too large: 255`)
#   and lacks working Linux voice/screenshare WebRTC.
# - 7.0.1 ("The Linux CEF Update") replaces WebKitGTK with a bundled CEF 146
#   runtime for full Linux voice and screenshare support. Our pinned nixpkgs
#   does not yet carry 7.0.1 (nixpkgs#579758 is still open and requires
#   Rust 1.96 + pnpm 12, and its cef-binary is 151 rather than 146).
# - The launcher wrapper works around Tauri's single-instance plugin on KDE
#   Wayland: when Dorion is already running (e.g. on another virtual desktop
#   or minimized), a second launch normally sends IPC and exits in ~1 s while
#   KWin ignores the unfocused window's `set_focus()` request, making the
#   dock launcher look completely dead. Activating the existing window with
#   `kdotool windowactivate` uses KWin's own activation path (which brings it
#   to the current virtual desktop under ActivationDesktopPolicy).
#
# Bump `version` and `hash` together when a newer Dorion release lands.
{ pkgs, lib, ... }:

let
  version = "7.0.1";

  src = pkgs.fetchurl {
    url = "https://github.com/SpikeHD/Dorion/releases/download/v${version}/Dorion_${version}_amd64.deb";
    hash = "sha256-BM1ulDOvqddXRBCtQWW6yoNFtdN6v3abHvOkOIK4CE0=";
  };

  # Libraries dlopen'd at runtime by Dorion (tray icon) and CEF (PipeWire audio
  # via libpulse, WebRTC PipeWire screen capture, Wayland/X11/GPU). Without
  # libpulseaudio, CEF falls back to raw ALSA and hides PipeWire nodes.
  runtimeLibs = with pkgs; [
    libayatana-appindicator
    libpulseaudio
    pipewire
    libdrm
    libgbm
    libGL
    mesa
    vulkan-loader
    wayland
    libxkbcommon
    libx11
    libxi
    libxshmfence
    udev
  ];

  dorion-unwrapped = pkgs.stdenv.mkDerivation {
    pname = "dorion-unwrapped";
    inherit version src;

    dontStrip = true;
    dontPatchELF = false;
    dontWrapGApps = true;

    nativeBuildInputs = with pkgs; [
      dpkg
      autoPatchelfHook
      addDriverRunpath
      wrapGAppsHook3
      makeWrapper
      desktop-file-utils
    ];

    buildInputs = with pkgs; [
      stdenv.cc.cc.lib
      openssl
      gtk3
      gdk-pixbuf
      glib
      glib-networking
      gsettings-desktop-schemas
      cairo
      pango
      atk
      at-spi2-atk
      at-spi2-core
      dbus
      cups
      nspr
      nss
      expat
      alsa-lib
      systemdLibs
      libgbm
      libxkbcommon
      libxcb
      libx11
      libxcomposite
      libxdamage
      libxext
      libxfixes
      libxrandr
    ] ++ runtimeLibs;

    unpackPhase = ''
      runHook preUnpack
      dpkg-deb -x "$src" .
      runHook postUnpack
    '';

    installPhase = ''
      runHook preInstall
      mkdir -p "$out/bin" "$out/libexec"
      # Keep the real ELF binary named `Dorion` (not `.Dorion-wrapped`) so its
      # GTK/X11 WM_CLASS stays `Dorion` for StartupWMClass dock grouping and
      # kdotool window matching. Relative paths (`$ORIGIN/../lib/dorion` and
      # `../lib/Dorion`) resolve identically from `$out/libexec/Dorion`.
      cp -a usr/bin/Dorion "$out/libexec/Dorion"
      cp -a usr/lib usr/share "$out/"

      # Dorion passes --no-sandbox on Linux; drop the non-SUID sandbox helper.
      rm -f "$out/lib/dorion/chrome-sandbox"

      desktop-file-edit \
        --set-comment "Tiny alternative Discord client" \
        --set-key="Exec" --set-value="Dorion %U" \
        --set-key="TryExec" --set-value="Dorion" \
        --set-key="StartupWMClass" --set-value="Dorion" \
        --set-key="StartupNotify" --set-value="true" \
        --set-key="Categories" --set-value="Network;InstantMessaging;Chat;" \
        --set-key="Keywords" --set-value="dorion;discord;vencord;chat;im;vc;ds;dc;dsc;tauri;" \
        --set-key="Terminal" --set-value="false" \
        --set-key="MimeType" --set-value="x-scheme-handler/discord" \
        "$out/share/applications/Dorion.desktop"
      runHook postInstall
    '';

    postFixup = ''
      makeWrapper "$out/libexec/Dorion" "$out/bin/Dorion" \
        "''${gappsWrapperArgs[@]}" \
        --prefix LD_LIBRARY_PATH : "${lib.makeLibraryPath runtimeLibs}"
      for bin in "$out/libexec/Dorion" "$out/lib/dorion"/*.so*; do
        [ -f "$bin" ] && addDriverRunpath "$bin"
      done
    '';

    meta = {
      description = "Tiny alternative Discord client (Tauri + CEF)";
      homepage = "https://spikehd.github.io/projects/dorion/";
      license = lib.licenses.gpl3Only;
      platforms = [ "x86_64-linux" ];
      mainProgram = "Dorion";
    };
  };

  dorionLauncher = pkgs.writeShellApplication {
    name = "Dorion";
    runtimeInputs = [
      pkgs.kdotool
      pkgs.procps
      pkgs.coreutils
    ];
    text = ''
      find_dorion_window() {
        kdotool search --class '^[Dd]orion$' 2>/dev/null | head -n 1 || true
      }

      # Respect invocations that ask for a separate profile, safemode, or CLI info.
      separate=0
      for arg in "$@"; do
        case "$arg" in
          --profile|--profile=*|--safemode|--help|-h|--version|-V)
            separate=1
            ;;
        esac
      done

      # Fast path: if Dorion already has a window open (possibly on another
      # virtual desktop or minimized), ask KWin to activate it directly rather
      # than spawning a second process that exits silently on Wayland.
      if [ "$separate" -eq 0 ] && [ "$#" -eq 0 ]; then
        win="$(find_dorion_window)"
        if [ -n "$win" ]; then
          exec kdotool windowactivate "$win"
        fi
      fi

      # If a Dorion process is running without a mapped window (e.g. hidden to
      # tray) or we are forwarding a discord:// deep link, let single-instance
      # wake/handle it and then ask KWin to bring the window to the front.
      if [ "$separate" -eq 0 ] && pgrep -u "$UID" -f '/libexec/Dorion([[:space:]]|$)' >/dev/null 2>&1; then
        "${dorion-unwrapped}/bin/Dorion" "$@" || true
        for _ in 1 2 3 4 5 6 7 8 9 10; do
          win="$(find_dorion_window)"
          if [ -n "$win" ]; then
            exec kdotool windowactivate "$win"
          fi
          sleep 0.2
        done
        exit 0
      fi

      exec "${dorion-unwrapped}/bin/Dorion" "$@"
    '';
  };

  dorion = pkgs.symlinkJoin {
    name = "dorion-${version}";
    paths = [ dorion-unwrapped ];
    postBuild = ''
      rm "$out/bin/Dorion"
      ln -s "${dorionLauncher}/bin/Dorion" "$out/bin/Dorion"
    '';
  };
in
{
  environment.systemPackages = [ dorion ];
}
