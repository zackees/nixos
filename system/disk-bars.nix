{ pkgs, ... }:
# Replaces Plasma's disk usage widget, which cannot label its bars. Its
# combined bar looked healthy next to a nearly full main disk once the empty
# /scratch drive was added, with nothing to say which bar was which.
let
  applet = import ./plasmoid.nix { inherit pkgs; } {
    name = "disk-bars";
    src = ./disk-bars;
    substitutions = { "@LSBLK@" = "${pkgs.util-linux}/bin/lsblk"; };
  };
in {
  home-manager.users.niteris.home.file.".local/share/plasma/plasmoids/org.niteris.disk-bars".source = applet;
}
