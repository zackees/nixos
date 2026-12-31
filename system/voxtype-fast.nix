# Keep Talos Vox (voxtype) responsive under heavy CPU/IO build load:
#
# 1. Pre-loaded native PipeWire ducking daemon (`voxtype-duckd`) + <1 ms C
#    client (`voxtype-duck-ctl`), eliminating per-press `pw-dump` (which timed
#    out at 3 s and crashed under load), 3x `pw-cli`, 60x `/bin/sleep` forks,
#    and the cold `uv` + Python fallback (up to 6.07 s before mic open).
# 2. Direct-socket C Kitty focus helper (`voxtype-kitty-pane`), replacing `sh`
#    + the 20 MB Go `kitten` binary (86-264 ms) with a 1-8 ms UNIX socket frame.
# 3. End-to-end cgroup v2 CPUWeight, Nice, and hierarchical MemoryMin/MemoryLow
#    isolation across `session.slice` (PipeWire, WirePlumber, D-Bus, KWin) and
#    `app.slice` (`voxtype`, `voxtype-ducking`, `voxtype-popup`) so mic open,
#    KWin focus capture/recall, and page-resident libraries never starve behind
#    builds or page-fault back from NVMe (voxtype had 7,653 major faults).
{ pkgs, ... }:
let
  voxtypeDuckingNative = pkgs.stdenv.mkDerivation {
    pname = "voxtype-ducking-native";
    version = "1.0.0";
    dontUnpack = true;
    nativeBuildInputs = [ pkgs.pkg-config ];
    buildInputs = [ pkgs.pipewire ];
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror \
        ${./voxtype-ducking/voxtype_duckd.c} \
        $(pkg-config --cflags --libs libpipewire-0.3) -lm \
        -o voxtype-duckd
      $CC -O2 -Wall -Wextra -Werror \
        ${./voxtype-ducking/voxtype_duck_ctl.c} \
        -o voxtype-duck-ctl
    '';
    doCheck = true;
    checkInputs = [ pkgs.python3 ];
    checkPhase = ''
      python3 - <<'PY'
      import os, socket, subprocess, threading

      # 1. Stopped daemon (ECONNREFUSED) -> --prepare exits 0 immediately.
      env = dict(os.environ, VOXTYPE_DUCK_SOCK=f"voxtype-duck-absent-{os.getpid()}")
      r = subprocess.run(["./voxtype-duck-ctl", "--prepare"], env=env)
      assert r.returncode == 0, r.returncode

      # 2. Live socket -> --prepare sends 'P' and waits for '1'; --status prints reply.
      sname = f"voxtype-duck-ut-{os.getpid()}"
      srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
      srv.bind("\0" + sname)
      srv.listen(4)
      seen = []
      def serve():
          for _ in range(2):
              c, _ = srv.accept()
              cmd = c.recv(1)
              seen.append(cmd)
              if cmd == b"P":
                  c.sendall(b"1")
              elif cmd == b"S":
                  c.sendall(b"connected=1 ducked=1 sinks=3 ready=3\n")
              c.close()
      th = threading.Thread(target=serve)
      th.start()
      env = dict(os.environ, VOXTYPE_DUCK_SOCK=sname)
      r1 = subprocess.run(["./voxtype-duck-ctl", "--prepare"], env=env)
      r2 = subprocess.run(["./voxtype-duck-ctl", "--status"], env=env, capture_output=True, text=True)
      th.join()
      srv.close()
      assert r1.returncode == 0
      assert r2.returncode == 0 and "sinks=3 ready=3" in r2.stdout, r2.stdout
      assert seen == [b"P", b"S"], seen
      print("voxtype-duck-ctl tests passed")
      PY
    '';
    installPhase = ''
      install -Dm755 voxtype-duckd $out/bin/voxtype-duckd
      install -Dm755 voxtype-duck-ctl $out/bin/voxtype-duck-ctl
    '';
  };

  voxtypeKittyPane = pkgs.stdenv.mkDerivation {
    pname = "voxtype-kitty-pane";
    version = "1.0.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror \
        ${./voxtype-focus/voxtype_kitty_pane.c} \
        -o voxtype-kitty-pane
    '';
    doCheck = true;
    checkInputs = [ pkgs.python3 ];
    checkPhase = ''
      python3 - <<'PY'
      import json, os, socket, subprocess, threading

      # 1. Non-kitty target is a 0-exit noop.
      r = subprocess.run(
          ["./voxtype-kitty-pane", "capture"],
          env=dict(os.environ, VOXTYPE_TARGET_CLASS="firefox", VOXTYPE_TARGET_PID="1234"),
          capture_output=True, text=True,
      )
      assert r.returncode == 0 and r.stdout == ""

      # 2. Mock Kitty abstract socket for capture + recall (ok and failure).
      sname = f"kitty-ut-{os.getpid()}"
      srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
      srv.bind("\0" + sname)
      srv.listen(4)
      frames = []
      def serve():
          replies = [
              b'\x1bP@kitty-cmd{"ok": true, "data": "42"}\x1b\\',
              b'\x1bP@kitty-cmd{"ok": true}\x1b\\',
              b'\x1bP@kitty-cmd{"ok": false, "error": "no matching window"}\x1b\\',
          ]
          for rep in replies:
              c, _ = srv.accept()
              buf = b""
              while not buf.endswith(b"\x1b\\"):
                  chunk = c.recv(4096)
                  if not chunk:
                      break
                  buf += chunk
              frames.append(json.loads(buf[len(b"\x1bP@kitty-cmd"):-2].decode()))
              c.sendall(rep)
              c.close()
      th = threading.Thread(target=serve)
      th.start()
      base_env = dict(
          os.environ,
          VOXTYPE_TARGET_CLASS="kitty",
          VOXTYPE_TARGET_PID="5599",
          VOXTYPE_KITTY_SOCK="@" + sname,
          VOXTYPE_SELECT_PANE_PY="/test/select_pane.py",
      )
      rc1 = subprocess.run(
          ["./voxtype-kitty-pane", "capture"],
          env={**base_env, "VOXTYPE_TARGET_REL_X": "0.25", "VOXTYPE_TARGET_REL_Y": "0.75", "VOXTYPE_TARGET_TITLE": 'dev: "nixos"'},
          capture_output=True, text=True,
      )
      rc2 = subprocess.run(
          ["./voxtype-kitty-pane", "recall"],
          env={**base_env, "VOXTYPE_SUBTARGET": "42"},
          capture_output=True, text=True,
      )
      rc3 = subprocess.run(
          ["./voxtype-kitty-pane", "recall"],
          env={**base_env, "VOXTYPE_SUBTARGET": "999"},
          capture_output=True, text=True,
      )
      th.join()
      srv.close()
      assert rc1.returncode == 0 and rc1.stdout.strip() == "42", (rc1.returncode, rc1.stdout)
      assert rc2.returncode == 0
      assert rc3.returncode == 1
      assert frames[0]["cmd"] == "kitten"
      assert frames[0]["payload"]["args"] == ["0.25", "0.75", 'dev: "nixos"']
      assert frames[1]["cmd"] == "focus-window" and frames[1]["payload"]["match"] == "id:42"
      print("voxtype-kitty-pane tests passed")
      PY
    '';
    installPhase = ''
      install -Dm755 voxtype-kitty-pane $out/bin/voxtype-kitty-pane
    '';
  };

  voxtypePrewarm = pkgs.writeShellScript "voxtype-prewarm" ''
    for bin in \
      ${voxtypeDuckingNative}/bin/voxtype-duck-ctl \
      ${voxtypeKittyPane}/bin/voxtype-kitty-pane \
      ${pkgs.wl-clipboard}/bin/wl-copy \
      ${pkgs.ydotool}/bin/ydotool; do
      [ -r "$bin" ] && ${pkgs.coreutils}/bin/cat "$bin" > /dev/null 2>&1 || true
    done
  '';

  # Drop-in config for upstream session-plane services so PipeWire,
  # WirePlumber, D-Bus, and KWin never starve behind app.slice builds when
  # voxtype opens the microphone or captures/recalls focus.
  sessionPriorityCfg = memMin: memLow: {
    CPUWeight = 10000;
    IOWeight = 10000;
    Nice = -10;
    LimitNICE = "-11";
    MemoryMin = memMin;
    MemoryLow = memLow;
  };

  kwinPriorityDropin = pkgs.writeTextDir
    "lib/systemd/user/plasma-kwin_wayland.service.d/90-voxtype-priority.conf" ''
      [Service]
      CPUWeight=10000
      IOWeight=10000
      Nice=-10
      LimitNICE=-11
      MemoryMin=512M
      MemoryLow=768M
    '';

  # Keep xdg-desktop-portal responsive under load and recycle cleanly if a
  # multi-day GLib GSource leak ever recurs (#91: previously grew to 80.7 GiB
  # peak / 34.5 GiB RSS and stalled session D-Bus portal callers for 25-75 s).
  xdgPortalHygieneDropin = pkgs.writeTextDir
    "lib/systemd/user/xdg-desktop-portal.service.d/90-hygiene.conf" ''
      [Service]
      CPUWeight=10000
      MemoryHigh=512M
      MemoryMax=1G
      Restart=on-failure
      RestartSec=1
    '';
in
{
  environment.systemPackages = [
    voxtypeDuckingNative
    voxtypeKittyPane
  ];
  systemd.packages = [
    kwinPriorityDropin
    xdgPortalHygieneDropin
  ];

  # Hierarchical cgroup v2 memory.min / memory.low protection (on this 251 GiB
  # host, protecting ~4 GiB keeps the entire dictation + audio + compositor
  # working set resident across heavy Docker/Nix/build disk IO). In cgroup v2,
  # a child's memory.min is clamped to its ancestors, so user.slice -> user@ ->
  # {session,app}.slice must carry the budget too.
  systemd.slices."user".sliceConfig = {
    CPUWeight = 10000;
    MemoryMin = "4G";
    MemoryLow = "6G";
  };
  systemd.slices."user-1000".sliceConfig = {
    CPUWeight = 10000;
    MemoryMin = "4G";
    MemoryLow = "6G";
  };
  systemd.services."user@".serviceConfig = {
    MemoryMin = "4G";
    MemoryLow = "6G";
  };
  systemd.user.slices.session.sliceConfig = {
    CPUWeight = 10000;
    IOWeight = 10000;
    MemoryMin = "1536M";
    MemoryLow = "2G";
  };
  systemd.user.slices.app.sliceConfig = {
    MemoryMin = "2G";
    MemoryLow = "3G";
  };

  # Keep keyd and ydotoold pinned in RAM and ahead of builds.
  systemd.services.keyd.serviceConfig = {
    CPUWeight = 10000;
    MemoryMin = "16M";
  };
  systemd.services.ydotoold.serviceConfig = {
    MemoryMin = "16M";
  };

  # Pin voxtype + its OSD child in RAM (eliminating the 7,653 major page faults
  # seen under load) and pre-warm the tiny hot-path helper binaries at start.
  systemd.user.services.voxtype.serviceConfig = {
    ExecStartPre = "${voxtypePrewarm}";
    IOWeight = 10000;
    MemoryMin = "1536M";
    MemoryLow = "2G";
  };

  # Swap voxtype-ducking.service's watcher to the pre-loaded native libpipewire
  # daemon (`voxtype-duckd`); keep the Python ExecStopPost --restore fallback.
  systemd.user.services.voxtype-ducking.serviceConfig = {
    # mkforce-ok: replaces the Python/pw-dump watcher in configuration.nix with the pre-loaded native libpipewire daemon
    ExecStart = pkgs.lib.mkForce "${voxtypeDuckingNative}/bin/voxtype-duckd";
    IOWeight = 10000;
    MemoryMin = "32M";
    MemoryLow = "64M";
  };

  # Session-plane services (PipeWire, WirePlumber, D-Bus) already have NixOS
  # drop-ins in /etc/systemd/user/*.service.d; merging serviceConfig here adds
  # priority + MemoryMin cleanly without touching upstream Environment=.
  #
  # Never restart PipeWire/WirePlumber mid-session on nixos-rebuild switch:
  # every drop-in embeds /nix/store PATH hashes, so any unrelated update would
  # otherwise close live sockets under Zoom (triggering Zoom's unrecoverable
  # rec_webrtc <-> Qt main-thread PulseAudio deadlock), OBS, KWin, Plasma, and
  # Voxtype, and hit the PipeWire-restart RTKit/portal bug in AGENTS.md.
  # Restart them explicitly outside meetings when upgrading PipeWire.
  systemd.user.services.pipewire = {
    restartIfChanged = false;
    serviceConfig = sessionPriorityCfg "64M" "128M";
  };
  systemd.user.services.pipewire-pulse = {
    restartIfChanged = false;
    serviceConfig = sessionPriorityCfg "64M" "128M";
  };
  systemd.user.services.wireplumber = {
    restartIfChanged = false;
    serviceConfig = sessionPriorityCfg "64M" "128M";
  };
  systemd.user.services.dbus-broker.serviceConfig = sessionPriorityCfg "64M" "128M";
}
