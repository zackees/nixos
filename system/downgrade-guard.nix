# Guard `/run/current-system/sw/bin/nixos-rebuild` against activating stale or
# non-canonical checkouts of this workstation's flake (zackees/nixos#102).
#
# Wrapping `nixos-rebuild` (rather than relying solely on activationScripts)
# ensures even an ancient clone built before this guard existed is caught
# before its stale `switch-to-configuration` can tear down the session.
{ lib, pkgs, flakeMeta ? { lastModified = 0; rev = "unknown"; }, ... }:

let
  guardTest = pkgs.runCommand "nixos-rebuild-guard-test" {
    nativeBuildInputs = [ pkgs.python3 pkgs.bash pkgs.git pkgs.jq pkgs.coreutils ];
  } ''
    src=${./downgrade-guard}
    HOME=$TMPDIR python3 -B -m unittest discover -s "$src" -p 'test_*.py' -v
    touch "$out"
  '';

  guardedNixosRebuild = lib.hiPrio (pkgs.writeShellApplication {
    name = "nixos-rebuild";
    runtimeInputs = [ pkgs.bash pkgs.coreutils pkgs.git pkgs.jq ];
    text = ''
      # Reference build-time unit test derivation so any regression fails build.
      : "${guardTest}"
      export NIXOS_GUARD_REAL_BIN="${pkgs.nixos-rebuild-ng}/bin/nixos-rebuild"
      export NIXOS_GUARD_META_FILE="/etc/nixos-config-meta.json"
      export NIXOS_GUARD_CANONICAL_REPO="/home/niteris/dev/nixos"
      export NIXOS_GUARD_HOST="nixos"
      exec ${pkgs.bash}/bin/bash ${./downgrade-guard/nixos-rebuild-guard.sh} "$@"
    '';
  });
in
{
  environment.etc."nixos-config-meta.json".text = builtins.toJSON {
    lastModified = flakeMeta.lastModified or 0;
    rev = flakeMeta.rev or "unknown";
    canonicalRepo = "/home/niteris/dev/nixos";
    host = "nixos";
  };

  environment.systemPackages = [ guardedNixosRebuild ];
}
