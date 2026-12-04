# Browser-style desktop history for the mouse back/forward buttons (#61);
# system/desktop-history/contents/code/main.js explains the behaviour. Its
# tests run here, so a failing one fails the rebuild instead of reaching KWin.
{ pkgs, ... }:
let
  desktopHistory = pkgs.runCommand "kwin-script-desktop-history" {
    nativeBuildInputs = [ pkgs.nodejs ];
  } ''
    src=${./desktop-history}
    node --test $src/main.test.mjs
    mkdir -p $out
    cp -r $src/metadata.json $src/contents $out/
  '';
in {
  home-manager.users.niteris = {
    home.file.".local/share/kwin/scripts/desktop-history".source = desktopHistory;
    programs.plasma.configFile.kwinrc.Plugins.desktop-historyEnabled = true;
  };
}
