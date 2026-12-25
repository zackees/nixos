{ pkgs, lib, ... }:
let
  python = pkgs.python3.withPackages (p: [ p.pygobject3 ]);
  popup = pkgs.stdenvNoCC.mkDerivation {
    name = "voxtype-popup";
    dontUnpack = true;
    nativeBuildInputs = [ pkgs.wrapGAppsHook4 pkgs.gobject-introspection ];
    buildInputs = [ pkgs.gtk4 pkgs.gtk4-layer-shell ];
    installPhase = ''
      mkdir -p $out/bin
      cp ${./voxtype-popup.py} $out/bin/voxtype-popup
      substituteInPlace $out/bin/voxtype-popup --replace-fail '#!/usr/bin/env python3' '#!${python}/bin/python3'
      chmod +x $out/bin/voxtype-popup
    '';
    preFixup = ''
      gappsWrapperArgs+=(--prefix LD_PRELOAD : ${pkgs.gtk4-layer-shell}/lib/libgtk4-layer-shell.so)
    '';
  };
  # Voxtype's existing binary wrapper prepends libnotify to PATH. Replace only
  # that direct reference, retaining its CUDA setup and avoiding a Rust rebuild.
  # replaceDirectDependencies requires the replacement to keep the same name.
  # Use a tiny libc-only C binary instead of cold-starting Python3 (which cost
  # 213-392 ms per notification under build load).
  notify = pkgs.stdenv.mkDerivation {
    name = pkgs.libnotify.name;
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror ${./voxtype-notify-send.c} -o notify-send
    '';
    doCheck = true;
    checkInputs = [ pkgs.python3 ];
    checkPhase = ''
      python3 - <<'PY'
      import json, os, socket, subprocess, threading
      sname = f"voxtype-popup-ut-{os.getpid()}"
      s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
      s.bind("\0" + sname)
      s.settimeout(2.0)
      got = []
      def rx():
          got.append(json.loads(s.recv(65536).decode()))
      th = threading.Thread(target=rx)
      th.start()
      r = subprocess.run(
          ["./notify-send", "-a", "Voxtype", "-u", "low", "-t", "4000", "-p", "Recording Stopped", 'Text "ok"\nline2'],
          env=dict(os.environ, VOXTYPE_POPUP_SOCK=sname),
          capture_output=True, text=True,
      )
      th.join()
      s.close()
      assert r.returncode == 0 and r.stdout.strip() == "1", (r.returncode, r.stdout)
      assert got == [{"title": "Recording Stopped", "body": 'Text "ok"\nline2', "timeout": 4000}], got
      print("voxtype notify-send test passed")
      PY
    '';
    installPhase = ''
      mkdir -p $out/bin
      for entry in ${pkgs.libnotify}/*; do
        [ "$(basename "$entry")" = bin ] || ln -s "$entry" $out/
      done
      install -Dm755 notify-send $out/bin/notify-send
    '';
  };
  voxtype = pkgs.replaceDirectDependencies {
    drv = pkgs.voxtype;
    replacements = [{ oldDependency = pkgs.libnotify; newDependency = notify; }];
  };
in {
  systemd.user.services.voxtype-popup = {
    description = "Voxtype notifications on the lower right of the main screen";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    serviceConfig = {
      ExecStart = "${popup}/bin/voxtype-popup";
      Restart = "on-failure";
      RestartSec = 2;
      Nice = -10;
      LimitNICE = "-10";
      CPUWeight = 10000;
      IOWeight = 10000;
      MemoryMin = "128M";
      MemoryLow = "192M";
    };
  };
  systemd.user.services.voxtype = {
    requires = [ "voxtype-popup.service" ];
    after = [ "voxtype-popup.service" ];
    # mkforce-ok: swaps in the notify-send-patched voxtype; keep the args in step with configuration.nix
    serviceConfig.ExecStart = lib.mkForce "${voxtype}/bin/voxtype daemon";
  };
}
