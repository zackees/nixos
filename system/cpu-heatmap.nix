{ pkgs, ... }:
let
  renderer = pkgs.writeShellApplication {
    name = "cpu-heatmap";
    runtimeInputs = [ pkgs.uv ];
    text = ''
      # Isolate UV_CACHE_DIR so this always-on daemon never pins ~/.cache/uv/.lock (#77).
      export UV_CACHE_DIR="''${UV_CACHE_DIR:-''${XDG_CACHE_HOME:-$HOME/.cache}/cpu-heatmap/uv-cache}"
      exec uv run --quiet --python-preference only-managed --script ${./cpu-heatmap/render.py} "$@"
    '';
  };
  applet = import ./plasmoid.nix { inherit pkgs; } {
    name = "cpu-heatmap";
    src = ./cpu-heatmap/applet;
  };
in {
  home-manager.users.niteris.home.file.".local/share/plasma/plasmoids/org.niteris.cpu-heatmap".source = applet;

  systemd.user.services.cpu-heatmap = {
    description = "Render the physical CPU core heatmap for Plasma";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    serviceConfig = {
      RuntimeDirectory = "cpu-heatmap";
      ExecStart = "${renderer}/bin/cpu-heatmap %t/cpu-heatmap";
      Restart = "on-failure";
      RestartSec = "2s";
      Nice = 10;
    };
  };
}
