# Declarative workstation build-storage garbage collection (#78).
#
# Replaces the unmanaged ~/.local/libexec/build-storage-gc script and
# ~/.config/systemd/user/build-storage-gc.{service,timer} files.
# Note: remove any leftover hand-written ~/.config/systemd/user/build-storage-gc.*
# files on switch so they do not shadow /etc/systemd/user/build-storage-gc.*.
{ pkgs, ... }:
let
  tested = pkgs.runCommand "build-storage-gc-tests" { } ''
    cp ${./build-storage-gc/gc_runner.py} gc_runner.py
    cp ${./build-storage-gc/test_gc.py} test_gc.py
    ${pkgs.python3}/bin/python3 test_gc.py > $out
  '';
  gcScript = pkgs.runCommand "build-storage-gc-script" { } ''
    # tests: ${tested}
    install -Dm755 ${./build-storage-gc/gc_runner.py} $out/share/build-storage-gc/gc_runner.py
  '';
  # Isolated UV_CACHE_DIR so build-storage-gc never pins ~/.cache/uv/.lock
  # while attempting `uv cache prune` (#77, #78).
  gcBin = pkgs.writeShellScriptBin "build-storage-gc" ''
    export PATH="$HOME/.local/bin:$HOME/.venv/bin:$HOME/.cargo/bin:/run/wrappers/bin:/run/current-system/sw/bin:$PATH"
    export UV_CACHE_DIR="''${UV_CACHE_DIR:-''${XDG_CACHE_HOME:-$HOME/.cache}/build-storage-gc/uv-cache}"
    exec ${pkgs.uv}/bin/uv run --no-project --quiet \
      --python-preference only-managed --script ${gcScript}/share/build-storage-gc/gc_runner.py "$@"
  '';
in
{
  environment.systemPackages = [ gcBin ];

  systemd.user.services.build-storage-gc = {
    description = "Collect stale build storage (clud, soldr, bosn, docker, uv, pressure scratch)";
    path = [ pkgs.uv pkgs.docker pkgs.coreutils ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${gcBin}/bin/build-storage-gc";
      WorkingDirectory = "%h";
      CacheDirectory = "build-storage-gc";
      TimeoutStartSec = "45min";
      Nice = 19;
      IOSchedulingClass = "idle";
    };
  };

  systemd.user.timers.build-storage-gc = {
    description = "Run workstation build storage garbage collection hourly";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "hourly";
      Persistent = true;
      RandomizedDelaySec = "5min";
      Unit = "build-storage-gc.service";
    };
  };
}
